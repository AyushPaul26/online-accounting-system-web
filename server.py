"""Local Flask API for the Hesap income and expense screen."""

from contextlib import contextmanager
import csv
from datetime import date, datetime, timedelta, timezone
from functools import wraps
import hashlib
import io
import os
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time
import unicodedata
from urllib.parse import quote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from flask import Flask, Response, jsonify, redirect, request, send_from_directory, session
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.exceptions import HTTPException

from database.init_db import DEMO_PASSWORD, check_password, migrate_schema

try:
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas
    from reportlab.lib import colors
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    HAVE_REPORTLAB = True
except ImportError:
    HAVE_REPORTLAB = False


ROOT = Path(__file__).resolve().parent
DB_PATH = ROOT / "database" / "hesap.db"
FONT_DIR = ROOT / "vendor" / "fonts"
SECRET_KEY_FILE = ROOT / "database" / ".secret_key"
SECRET_KEY_PLACEHOLDER = "buraya-guclu-ve-rastgele-bir-anahtar-girin"


def load_dotenv(path=None):
    """Load KEY=VALUE lines from .env into os.environ (existing variables win)."""
    path = ROOT / ".env" if path is None else path
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def load_secret_key(environ=None, key_file=None):
    """Return the session signing key without ever shipping a known default.

    1. HESAP_SECRET_KEY (env or .env) wins; the .env.example placeholder is ignored.
    2. With HESAP_HTTPS=1 (production) the variable is mandatory.
    3. Otherwise a random key is generated once and kept in database/.secret_key,
       so local sessions survive restarts. If that file cannot be written the key
       stays in memory only.
    """
    environ = os.environ if environ is None else environ
    key_file = SECRET_KEY_FILE if key_file is None else key_file
    configured = environ.get("HESAP_SECRET_KEY", "").strip()
    if configured and configured != SECRET_KEY_PLACEHOLDER:
        return configured
    if environ.get("HESAP_HTTPS", "0") == "1":
        raise RuntimeError(
            "HESAP_HTTPS=1 iken HESAP_SECRET_KEY ortam değişkeni zorunludur. "
            "Örnek: python -c \"import secrets; print(secrets.token_hex(32))\""
        )
    try:
        stored = key_file.read_text(encoding="utf-8").strip()
        if len(stored) >= 32:
            return stored
    except OSError:
        pass
    generated = secrets.token_hex(32)
    try:
        key_file.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(generated)
    except OSError:
        pass
    return generated


def load_app_timezone():
    try:
        return ZoneInfo("Europe/Istanbul")
    except ZoneInfoNotFoundError:
        # Windows'ta tzdata paketi kurulu değilse; Türkiye 2016'dan beri sabit UTC+3 kullanıyor.
        return timezone(timedelta(hours=3), "Europe/Istanbul")


APP_TIMEZONE = load_app_timezone()


def today_local():
    """Today's date in Turkey, whatever time zone the server runs in."""
    return datetime.now(APP_TIMEZONE).date()


load_dotenv()
app = Flask(__name__, static_folder=None)
app.secret_key = load_secret_key()
app.config.update(
    HTTPS_MODE=os.environ.get("HESAP_HTTPS", "0") == "1",
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("HESAP_HTTPS", "0") == "1",
)

ALLOWED_VAT_RATES = (0, 1, 10, 20)
MAX_INVOICE_SUBTOTAL_CENTS = 9_999_999_999_999
LOCKED_TRANSACTION_MESSAGE = (
    "Bu gelir kaydı bir fatura tahsilatından oluşturuldu. "
    "Değiştirmek veya silmek için ilgili faturanın tahsilat geçmişini kullanın."
)

# Fatura tutarları tek yerden hesaplanır: ara toplam + KDV (yarım yukarı yuvarlama, tam sayı kuruş).
_SUBTOTAL_SQL = "COALESCE((SELECT SUM(quantity * unit_amount_cents) FROM invoice_items WHERE invoice_id = i.id), 0)"
INVOICE_AMOUNTS_SQL = (
    f"i.vat_rate AS vat_rate, {_SUBTOTAL_SQL} AS subtotal_cents, "
    f"{_SUBTOTAL_SQL} + ({_SUBTOTAL_SQL} * i.vat_rate + 50) / 100 AS total_cents"
)

AUTH_RATE_LIMIT_MAX_ATTEMPTS = 10
AUTH_RATE_LIMIT_MAX_PER_ADDRESS = 50  # bir adresin bütün kullanıcı adlarındaki toplam hatalı girişi
AUTH_RATE_LIMIT_WINDOW_SECONDS = 60
_AUTH_ATTEMPTS = {}
_AUTH_LOCK = threading.Lock()


def trusted_proxy_count(environ=None):
    """Number of reverse proxies in front of the app (0: ignore X-Forwarded-For)."""
    value = (os.environ if environ is None else environ).get("HESAP_PROXY_COUNT", "").strip() or "0"
    if not re.fullmatch(r"[0-9]{1,2}", value):
        raise RuntimeError("HESAP_PROXY_COUNT 0 veya daha büyük bir tam sayı olmalıdır.")
    return int(value)


def trust_proxies(count):
    """Take the visitor address from the last ``count`` X-Forwarded-For entries."""
    if count:
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=count, x_proto=0, x_host=0)


trust_proxies(trusted_proxy_count())


def clear_rate_limits():
    """Clear in-memory rate-limit counters (used by tests)."""
    with _AUTH_LOCK:
        _AUTH_ATTEMPTS.clear()


def _auth_limits():
    """Return the (counter key, limit) pairs that apply to the current request."""
    address = request.remote_addr or "127.0.0.1"
    if request.endpoint in ("change_password", "create_recovery_code"):
        # Hesaba bağlı ortak sayaç: çalınmış bir oturum adres veya uç değiştirerek sınırı aşamaz.
        return [(("current_password", session["user_id"]), AUTH_RATE_LIMIT_MAX_ATTEMPTS)]
    if request.endpoint not in ("login", "recover_account"):
        return [((request.endpoint, address), AUTH_RATE_LIMIT_MAX_ATTEMPTS)]
    data = request.get_json(silent=True)
    username = data.get("username") if isinstance(data, dict) else None
    username = username.strip().lower()[:40] if isinstance(username, str) else ""
    return [
        ((request.endpoint, address, username), AUTH_RATE_LIMIT_MAX_ATTEMPTS),
        ((request.endpoint, address), AUTH_RATE_LIMIT_MAX_PER_ADDRESS),
    ]


def _is_failed_attempt(status):
    """Whether a finished request stays in the count (``status`` is None if it raised)."""
    if request.endpoint == "login":
        return status is None or status >= 400
    if request.endpoint in ("change_password", "create_recovery_code", "recover_account"):
        return status == 403  # yalnızca hatalı şifre veya kurtarma kodu
    return True


def rate_limit_auth(function):
    """Sliding-window brute-force protection for authentication endpoints.

    Every attempt is counted before it runs, so parallel guesses cannot slip
    through; requests that were not a failed guess are then taken back out.
    Registrations always count, because mass sign-ups are successful requests.
    """
    @wraps(function)
    def wrapped(*args, **kwargs):
        now = time.monotonic()
        cutoff = now - AUTH_RATE_LIMIT_WINDOW_SECONDS
        limits = _auth_limits()
        with _AUTH_LOCK:
            for key in list(_AUTH_ATTEMPTS):
                recent = [ts for ts in _AUTH_ATTEMPTS[key] if ts > cutoff]
                if recent:
                    _AUTH_ATTEMPTS[key] = recent
                else:
                    del _AUTH_ATTEMPTS[key]
            blocked = any(len(_AUTH_ATTEMPTS.get(key, ())) >= limit for key, limit in limits)
            if not blocked:
                for key, _ in limits:
                    _AUTH_ATTEMPTS.setdefault(key, []).append(now)
        if blocked:
            resp = jsonify(error="Çok fazla deneme yapıldı. Lütfen 1 dakika bekleyip tekrar deneyin.")
            resp.status_code = 429
            resp.headers["Retry-After"] = str(AUTH_RATE_LIMIT_WINDOW_SECONDS)
            return resp
        status = None
        try:
            response = app.make_response(function(*args, **kwargs))
            status = response.status_code
            return response
        finally:
            if not _is_failed_attempt(status):
                with _AUTH_LOCK:
                    for key, _ in limits:
                        history = _AUTH_ATTEMPTS.get(key, [])
                        if now in history:
                            history.remove(now)
                        if not history:
                            _AUTH_ATTEMPTS.pop(key, None)
    return wrapped


# Bütün script ve stiller kendi dosyalarımızdan gelir; satır içi kod çalışmaz.
CONTENT_SECURITY_POLICY = "; ".join((
    "default-src 'self'",
    "script-src 'self'",
    "style-src 'self'",
    "object-src 'none'",
    "base-uri 'self'",
    "form-action 'self'",
    "frame-ancestors 'self'",
))


@app.after_request
def apply_security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Content-Security-Policy", CONTENT_SECURITY_POLICY)
    if app.config["HTTPS_MODE"]:
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    return response


def start_session(user):
    """Bind the cookie to one specific user row, not just to reusable numeric ids."""
    session.clear()
    for field in ("user_id", "username", "business_id", "session_key"):
        session[field] = user[field]


def has_valid_session():
    """True when the cookie still matches the user and business in the database.

    SQLite can hand out a deleted id again, so ids alone do not prove identity;
    the random ``users.session_key`` does.
    """
    user_id, business_id, session_key = (session.get(k) for k in ("user_id", "business_id", "session_key"))
    if not user_id or not business_id or not isinstance(session_key, str) or not session_key:
        return False
    with db() as connection:
        user = connection.execute(
            "SELECT session_key FROM users WHERE id = ? AND business_id = ?", (user_id, business_id)
        ).fetchone()
    return user is not None and secrets.compare_digest(user["session_key"].encode(), session_key.encode())


def login_required(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        if not has_valid_session():
            session.clear()
            return jsonify(error="Oturum açmanız gerekiyor."), 401
        return function(*args, **kwargs)
    return wrapped


def starter_categories(connection, business_id):
    names = [("Hizmet geliri", "income"), ("Ürün satışı", "income"),
             ("Diğer gelirler", "income"), ("Kira", "expense"),
             ("Faturalar", "expense"), ("Ulaşım", "expense"),
             ("Ekipman", "expense"), ("Personel", "expense"),
             ("Diğer giderler", "expense")]
    connection.executemany(
        "INSERT OR IGNORE INTO categories (business_id, name, type) VALUES (?, ?, ?)",
        [(business_id, name, kind) for name, kind in names],
    )


def hash_password(password):
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 260_000).hex()
    return f"pbkdf2_sha256$260000${salt}${digest}"


def password_rule_error(password):
    """Message for a password that breaks the rules for new passwords, else None."""
    if len(password) < 8:
        return "Şifre en az 8 karakter olmalıdır."
    if len(password) > 128:
        return "Şifre en fazla 128 karakter olabilir."
    try:
        password.encode()
    except UnicodeEncodeError:
        return "Şifre geçersiz bir karakter içeriyor."
    return None


RECOVERY_CODE_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"  # Crockford base32: I, L, O ve U yok
# Kodu olmayan veya bilinmeyen kullanıcıda da aynı süre hash hesaplansın diye; hiçbir kodla eşleşmez.
DUMMY_HASH = f"pbkdf2_sha256$260000${'0' * 32}${'0' * 64}"
DEMO_BLOCKED_MESSAGE = "Varsayılan şifreli demo hesabı üretim modunda kullanılamaz."


def new_recovery_code():
    """Random 80-bit code as shown to the user: XXXX-XXXX-XXXX-XXXX."""
    return "-".join("".join(secrets.choice(RECOVERY_CODE_ALPHABET) for _ in range(4)) for _ in range(4))


def normalize_recovery_code(text):
    """Form that is hashed: ignores case, spaces and dashes, and accepts O as 0 and I/L as 1."""
    return re.sub(r"[\s-]", "", text).upper().translate(str.maketrans("OIL", "011"))


def recovery_code_response(status=200, **fields):
    """JSON answer that contains a recovery code; browsers and proxies must not keep it."""
    response = jsonify(**fields)
    response.status_code = status
    response.headers["Cache-Control"] = "no-store"
    return response


def search_key(text):
    """Lowercase text for searching with Turkish letters.

    I, İ, ı and i share one key, so "ışık" finds "IŞIK" and "info" still finds "INFO".
    """
    if text is None:
        return None
    return str(text).replace("İ", "i").replace("ı", "i").lower()


def search_pattern(query):
    """LIKE pattern for a "contains" search; use with ESCAPE '\\'."""
    return "%" + re.sub(r"([\\%_])", r"\\\1", search_key(query)) + "%"


@contextmanager
def db():
    """Yield a connection; commit on success, roll back on error, always close."""
    connection = sqlite3.connect(DB_PATH)
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.create_function("search_key", 1, search_key, deterministic=True)
        with connection:
            yield connection
    finally:
        connection.close()


def lock_for_write(connection):
    """Take SQLite's write lock before reading, so checks cannot act on stale data."""
    connection.execute("BEGIN IMMEDIATE")


@app.errorhandler(sqlite3.OperationalError)
def handle_database_error(error):
    if "locked" not in str(error):
        return handle_unexpected_error(error)
    return jsonify(error="Veritabanı şu anda meşgul. Lütfen birkaç saniye sonra tekrar deneyin."), 409


API_ERROR_MESSAGES = {
    404: "İstenen adres bulunamadı.",
    405: "Bu adres için istek yöntemi desteklenmiyor.",
    500: "Sunucuda beklenmeyen bir hata oluştu.",
}


@app.errorhandler(HTTPException)
def handle_http_error(error):
    """Keep Flask's own errors (404, 405, ...) in JSON for API clients."""
    if not request.path.startswith("/api/"):
        return error
    response = error.get_response()
    response.data = jsonify(error=API_ERROR_MESSAGES.get(error.code, "İstek işlenemedi.")).data
    response.content_type = "application/json"
    return response


@app.errorhandler(Exception)
def handle_unexpected_error(error):
    """Log the traceback and answer API clients with JSON, also in debug mode."""
    if not request.path.startswith("/api/"):
        raise error
    app.logger.error("Beklenmeyen hata: %s %s", request.method, request.path, exc_info=error)
    return jsonify(error=API_ERROR_MESSAGES[500]), 500


def as_record(row):
    record = {
        "id": row["id"], "type": row["type"], "cents": row["amount_cents"],
        "date": row["transaction_date"], "category": row["category"],
        "description": row["description"],
    }
    if "invoice_id" in row.keys() and row["invoice_id"] is not None:
        record["invoice_id"] = row["invoice_id"]  # bu kayıt bir fatura tahsilatından doğdu
    return record


def as_customer(row):
    return {
        "id": row["id"],
        "name": row["name"],
        "email": row["email"] or "",
        "phone": row["phone"] or "",
        "created_at": row["created_at"],
    }


# ad@alan.uzantı: noktalar başta, sonda veya art arda olamaz; alan adı etiketleri tireyle başlayıp bitemez.
_EMAIL_LOCAL = r"[\w!#$%&'*+/=?^`{|}~-]+"
_EMAIL_LABEL = r"[^\W_](?:[\w-]*[^\W_])?"
EMAIL_PATTERN = re.compile(
    rf"{_EMAIL_LOCAL}(?:\.{_EMAIL_LOCAL})*@(?:{_EMAIL_LABEL}\.)+[^\W_][\w-]*[^\W_]"
)


def validate_customer(payload):
    if not isinstance(payload, dict):
        raise ValueError("İstek gövdesi geçersiz.")
    name = payload.get("name")
    email = payload.get("email")
    phone = payload.get("phone")
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 100:
        raise ValueError("Müşteri adı 1–100 karakter arasında olmalıdır.")
    cleaned_email = None
    if email is not None and email != "":
        if not isinstance(email, str):
            raise ValueError("E-posta adresi metin olmalıdır.")
        cleaned_email = email.strip() or None
        if cleaned_email and (len(cleaned_email) > 100 or not EMAIL_PATTERN.fullmatch(cleaned_email)):
            raise ValueError("Geçerli bir e-posta adresi girin.")
    cleaned_phone = None
    if phone is not None and phone != "":
        if not isinstance(phone, str):
            raise ValueError("Telefon numarası metin olmalıdır.")
        cleaned_phone = phone.strip() or None
        if cleaned_phone and len(cleaned_phone) > 30:
            raise ValueError("Telefon numarası en fazla 30 karakter olmalıdır.")
    return name.strip(), cleaned_email, cleaned_phone


def as_invoice_summary(row):
    total_cents = row["total_cents"] or 0
    paid_cents = row["paid_cents"] or 0
    subtotal_cents = row["subtotal_cents"] if "subtotal_cents" in row.keys() else total_cents
    vat_rate = row["vat_rate"] if "vat_rate" in row.keys() else 0
    remaining_cents = max(0, total_cents - paid_cents)
    today_str = today_local().isoformat()
    is_overdue = (row["due_date"] < today_str) and (row["status"] in ("unpaid", "partially_paid"))
    return {
        "id": row["id"],
        "customer_id": row["customer_id"],
        "customer_name": row["customer_name"],
        "customer_email": row["customer_email"] or "",
        "invoice_number": row["invoice_number"],
        "issue_date": row["issue_date"],
        "due_date": row["due_date"],
        "status": row["status"],
        "subtotal_cents": subtotal_cents,
        "vat_rate": vat_rate,
        "vat_cents": total_cents - subtotal_cents,
        "total_cents": total_cents,
        "paid_cents": paid_cents,
        "remaining_cents": remaining_cents,
        "is_overdue": is_overdue,
        "created_at": row["created_at"],
    }


def as_invoice_detail(row, items, payments):
    summary = as_invoice_summary(row)
    summary["items"] = [
        {
            "id": it["id"],
            "description": it["description"],
            "quantity": it["quantity"],
            "unit_amount_cents": it["unit_amount_cents"],
            "total_cents": it["quantity"] * it["unit_amount_cents"],
        }
        for it in items
    ]
    summary["payments"] = [
        {
            "id": p["id"],
            "amount_cents": p["amount_cents"],
            "payment_date": p["payment_date"],
            "transaction_id": p["transaction_id"],
            "created_at": p["created_at"],
        }
        for p in payments
    ]
    return summary


def validate_invoice(payload):
    if not isinstance(payload, dict):
        raise ValueError("İstek gövdesi geçersiz.")
    customer_id = payload.get("customer_id")
    invoice_number = payload.get("invoice_number")
    issue_date = payload.get("issue_date")
    due_date = payload.get("due_date")
    items = payload.get("items")
    vat_rate = payload.get("vat_rate", 0)

    if type(customer_id) is not int or customer_id <= 0:
        raise ValueError("Geçerli bir müşteri seçilmelidir.")
    if not isinstance(invoice_number, str) or not invoice_number.strip() or len(invoice_number.strip()) > 50:
        raise ValueError("Fatura numarası 1–50 karakter arasında olmalıdır.")
    if any(unicodedata.category(char) in ("Cc", "Cs", "Zl", "Zp") for char in invoice_number):
        raise ValueError("Fatura numarası satır sonu veya kontrol karakteri içeremez.")

    try:
        if not isinstance(issue_date, str) or date.fromisoformat(issue_date).isoformat() != issue_date:
            raise ValueError
    except ValueError:
        raise ValueError("Düzenleme tarihi YYYY-AA-GG biçiminde olmalıdır.") from None

    try:
        if not isinstance(due_date, str) or date.fromisoformat(due_date).isoformat() != due_date:
            raise ValueError
    except ValueError:
        raise ValueError("Vade tarihi YYYY-AA-GG biçiminde olmalıdır.") from None

    if issue_date > due_date:
        raise ValueError("Vade tarihi düzenleme tarihinden önce olamaz.")

    if type(vat_rate) is not int or vat_rate not in ALLOWED_VAT_RATES:
        raise ValueError("KDV oranı %0, %1, %10 veya %20 olmalıdır.")

    if not isinstance(items, list) or len(items) == 0:
        raise ValueError("Faturada en az 1 kalem bulunmalıdır.")

    cleaned_items = []
    for idx, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"{idx}. kalem verisi geçersiz.")
        desc = item.get("description")
        qty = item.get("quantity", 1)
        unit_cents = item.get("unit_amount_cents")

        if not isinstance(desc, str) or not desc.strip() or len(desc.strip()) > 200:
            raise ValueError(f"{idx}. kalemin açıklaması 1–200 karakter olmalıdır.")
        if type(qty) is not int or qty <= 0 or qty > 100_000:
            raise ValueError(f"{idx}. kalemin miktarı 1 veya daha büyük bir tam sayı olmalıdır.")
        if type(unit_cents) is not int or unit_cents <= 0 or unit_cents > 99_999_999_999:
            raise ValueError(f"{idx}. kalemin birim fiyatı pozitif kuruş tutarı olmalıdır.")

        cleaned_items.append({
            "description": desc.strip(),
            "quantity": qty,
            "unit_amount_cents": unit_cents,
        })

    if sum(it["quantity"] * it["unit_amount_cents"] for it in cleaned_items) > MAX_INVOICE_SUBTOTAL_CENTS:
        raise ValueError("Fatura ara toplamı izin verilen üst sınırı aşıyor.")

    return customer_id, invoice_number.strip(), issue_date, due_date, cleaned_items, vat_rate


def validate(payload):
    if not isinstance(payload, dict):
        raise ValueError("İstek gövdesi geçersiz.")
    kind = payload.get("type")
    description = payload.get("description")
    category = payload.get("category")
    cents = payload.get("cents")
    tx_date = payload.get("date")
    if kind not in ("income", "expense"):
        raise ValueError("İşlem türü geçersiz.")
    if not isinstance(description, str) or not description.strip() or len(description.strip()) > 150:
        raise ValueError("Açıklama 1–150 karakter olmalıdır.")
    if not isinstance(category, str) or not category.strip():
        raise ValueError("Kategori geçersiz.")
    if type(cents) is not int or not 0 < cents <= 99_999_999_999:
        raise ValueError("Tutar pozitif ve geçerli olmalıdır.")
    try:
        if not isinstance(tx_date, str) or date.fromisoformat(tx_date).isoformat() != tx_date:
            raise ValueError
    except ValueError:
        raise ValueError("Tarih YYYY-AA-GG biçiminde olmalıdır.") from None
    return kind, cents, tx_date, category.strip(), description.strip()


def category_id(connection, business_id, kind, category):
    row = connection.execute(
        "SELECT id FROM categories WHERE business_id=? AND type=? AND name=?",
        (business_id, kind, category),
    ).fetchone()
    if row is None:
        raise ValueError("Bu işlem türü için kategori bulunamadı.")
    return row["id"]


@app.get("/")
def index():
    if not has_valid_session():
        return redirect("/giris")
    return send_from_directory(ROOT, "index.html")


@app.get("/giris")
def login_page():
    if has_valid_session():
        return redirect("/")
    return send_from_directory(ROOT, "login.html")


@app.post("/api/auth/login")
@rate_limit_auth
def login():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="İstek gövdesi geçersiz."), 400
    username = data.get("username", "")
    password = data.get("password", "")
    if not isinstance(username, str) or not isinstance(password, str):
        return jsonify(error="Kullanıcı adı veya şifre hatalı."), 401
    with db() as connection:
        user = connection.execute(
            "SELECT id AS user_id, username, password_hash, business_id, session_key FROM users WHERE username=?",
            (username.strip(),),
        ).fetchone()
    if not user or not check_password(user["password_hash"], password):
        return jsonify(error="Kullanıcı adı veya şifre hatalı."), 401
    if app.config["HTTPS_MODE"] and password == DEMO_PASSWORD:
        return jsonify(error=DEMO_BLOCKED_MESSAGE), 403
    start_session(user)
    return jsonify(username=user["username"])


@app.post("/api/auth/register")
@rate_limit_auth
def register():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="İstek gövdesi geçersiz."), 400
    username, password = data.get("username", ""), data.get("password", "")
    if not isinstance(username, str) or not isinstance(password, str):
        return jsonify(error="Kullanıcı adı ve şifre gerekli."), 400
    username, password = username.strip(), password
    if not re.fullmatch(r"[A-Za-z0-9_]{3,40}", username):
        return jsonify(error="Kullanıcı adı 3–40 karakter olmalı; İngilizce harf, sayı veya _ kullanın."), 400
    rule_error = password_rule_error(password)
    if rule_error:
        return jsonify(error=rule_error), 400
    code = new_recovery_code()
    # Yavaş PBKDF2 hesapları yazma kilidi alınmadan önce yapılır.
    password_hash, code_hash = hash_password(password), hash_password(normalize_recovery_code(code))
    try:
        with db() as connection:
            cursor = connection.execute("INSERT INTO businesses (name) VALUES (?)", (f"{username} işletmesi",))
            business_id = cursor.lastrowid
            connection.execute(
                "INSERT INTO users (username, password_hash, business_id, session_key, recovery_code_hash) "
                "VALUES (?, ?, ?, ?, ?)",
                (username, password_hash, business_id, secrets.token_hex(16), code_hash),
            )
            starter_categories(connection, business_id)
            user = connection.execute(
                "SELECT id AS user_id, username, business_id, session_key FROM users WHERE business_id=?",
                (business_id,),
            ).fetchone()
    except sqlite3.IntegrityError:
        return jsonify(error="Bu kullanıcı adı zaten kullanılıyor."), 409
    start_session(user)
    return recovery_code_response(
        201, username=username, recovery_code=code, message="Kayıt başarılı. Hesabınız açılıyor…")


@app.post("/api/auth/password")
@login_required
@rate_limit_auth
def change_password():
    """Change the password and close every other session of this user."""
    data = request.get_json(silent=True)  # yalnızca application/json; HTML formu kabul edilmez
    if not isinstance(data, dict):
        return jsonify(error="İstek gövdesi geçersiz."), 400
    current, new = data.get("current_password"), data.get("new_password")
    if not isinstance(current, str) or not isinstance(new, str):
        return jsonify(error="Mevcut şifre ve yeni şifre gerekli."), 400
    rule_error = password_rule_error(new)
    if rule_error:
        return jsonify(error=rule_error), 400
    if new == current:
        return jsonify(error="Yeni şifre mevcut şifreden farklı olmalıdır."), 400
    owner = (session["user_id"], session["business_id"])
    with db() as connection:
        user = connection.execute(
            "SELECT password_hash FROM users WHERE id = ? AND business_id = ?", owner
        ).fetchone()
    # Yavaş PBKDF2 hesapları bağlantı kapalıyken yapılır; yazma kilidi tutulmaz.
    if not user or not check_password(user["password_hash"], current):
        return jsonify(error="Mevcut şifre hatalı."), 403
    new_hash, session_key = hash_password(new), secrets.token_hex(16)
    with db() as connection:
        # Eski hash koşulu: bu arada şifre değiştiyse doğrulanan şifre artık geçerli değildir.
        changed = connection.execute(
            "UPDATE users SET password_hash = ?, session_key = ? "
            "WHERE id = ? AND business_id = ? AND password_hash = ?",
            (new_hash, session_key, *owner, user["password_hash"]),
        ).rowcount
    if not changed:
        return jsonify(error="Mevcut şifre hatalı."), 403
    session["session_key"] = session_key
    return jsonify(message="Şifreniz değiştirildi. Diğer cihazlardaki oturumlar kapatıldı.")


@app.post("/api/auth/recovery-code")
@login_required
@rate_limit_auth
def create_recovery_code():
    """Create the user's recovery code, replacing the previous one."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="İstek gövdesi geçersiz."), 400
    current = data.get("current_password")
    if not isinstance(current, str):
        return jsonify(error="Mevcut şifre gerekli."), 400
    owner = (session["user_id"], session["business_id"])
    with db() as connection:
        user = connection.execute(
            "SELECT password_hash, recovery_code_hash FROM users WHERE id = ? AND business_id = ?", owner
        ).fetchone()
    if not user or not check_password(user["password_hash"], current):
        return jsonify(error="Mevcut şifre hatalı."), 403
    code = new_recovery_code()
    code_hash = hash_password(normalize_recovery_code(code))
    with db() as connection:
        # Eski değer koşulları: araya giren başka bir istek varsa geçersiz bir kod döndürülmez.
        changed = connection.execute(
            "UPDATE users SET recovery_code_hash = ? "
            "WHERE id = ? AND business_id = ? AND password_hash = ? AND recovery_code_hash IS ?",
            (code_hash, *owner, user["password_hash"], user["recovery_code_hash"]),
        ).rowcount
        password_is_current = changed or connection.execute(
            "SELECT 1 FROM users WHERE id = ? AND business_id = ? AND password_hash = ?",
            (*owner, user["password_hash"]),
        ).fetchone()
    if not password_is_current:
        return jsonify(error="Mevcut şifre hatalı."), 403
    if not changed:
        return jsonify(error="Kurtarma kodu aynı anda başka bir istekle yenilendi. Lütfen tekrar deneyin."), 409
    message = ("Yeni kurtarma kodunuz oluşturuldu. Eski kod artık geçersiz."
               if user["recovery_code_hash"] else "Kurtarma kodunuz oluşturuldu.")
    return recovery_code_response(recovery_code=code, message=message)


@app.post("/api/auth/recover")
@rate_limit_auth
def recover_account():
    """Set a new password with the one-time recovery code, without a session.

    An unknown user, a user without a code and a wrong code must be
    indistinguishable, in the answer and in the hashing work done.
    """
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="İstek gövdesi geçersiz."), 400
    username, code, new = (data.get(field) for field in ("username", "recovery_code", "new_password"))
    if not all(isinstance(value, str) for value in (username, code, new)):
        return jsonify(error="Kullanıcı adı, kurtarma kodu ve yeni şifre gerekli."), 400
    rule_error = password_rule_error(new)
    if rule_error:
        return jsonify(error=rule_error), 400
    wrong = jsonify(error="Kullanıcı adı veya kurtarma kodu hatalı."), 403
    with db() as connection:
        user = connection.execute(
            "SELECT id, username, business_id, password_hash, recovery_code_hash FROM users WHERE username = ?",
            (username.strip().encode(errors="replace").decode(),),  # SQLite'ın kabul etmediği karakterler
        ).fetchone()
    stored_hash = user["recovery_code_hash"] if user else None
    if not check_password(stored_hash or DUMMY_HASH, normalize_recovery_code(code)) or not stored_hash:
        return wrong
    if app.config["HTTPS_MODE"] and check_password(user["password_hash"], DEMO_PASSWORD):
        return jsonify(error=DEMO_BLOCKED_MESSAGE), 403
    next_code, session_key = new_recovery_code(), secrets.token_hex(16)
    new_hash, next_code_hash = hash_password(new), hash_password(normalize_recovery_code(next_code))
    with db() as connection:
        # Eski özet koşulu: aynı kod aynı anda ikinci kez kullanılamaz.
        changed = connection.execute(
            "UPDATE users SET password_hash = ?, recovery_code_hash = ?, session_key = ? "
            "WHERE id = ? AND business_id = ? AND recovery_code_hash = ?",
            (new_hash, next_code_hash, session_key, user["id"], user["business_id"], stored_hash),
        ).rowcount
    if not changed:
        return wrong
    start_session({"user_id": user["id"], "username": user["username"],
                   "business_id": user["business_id"], "session_key": session_key})
    return recovery_code_response(
        username=user["username"], recovery_code=next_code,
        message="Şifreniz yenilendi. Yeni kurtarma kodunuzu saklayın.")


@app.post("/api/auth/logout")
def logout():
    session.clear()
    return jsonify(ok=True)


@app.get("/api/auth/me")
@login_required
def current_user():
    """Signed-in user, their own business name (shown in the sidebar) and whether they have a recovery code."""
    with db() as connection:
        row = connection.execute(
            "SELECT b.name, u.recovery_code_hash IS NOT NULL AS has_recovery_code "
            "FROM businesses b JOIN users u ON u.business_id = b.id WHERE b.id = ? AND u.id = ?",
            (session["business_id"], session["user_id"]),
        ).fetchone()
    return jsonify(
        username=session.get("username", ""),
        business_name=row["name"] if row else "İşletmem",
        has_recovery_code=bool(row and row["has_recovery_code"]),
    )


@app.get("/styles.css")
def styles():
    return send_from_directory(ROOT, "styles.css")


@app.get("/app.js")
def script():
    return send_from_directory(ROOT, "app.js")


@app.get("/login.js")
def login_script():
    return send_from_directory(ROOT, "login.js")


@app.get("/favicon.svg")
@app.get("/favicon.ico")
def favicon():
    # Tarayıcılar /favicon.ico adresini kendiliğinden de ister; ikisi de aynı SVG simgeyi döner.
    return send_from_directory(ROOT, "favicon.svg", mimetype="image/svg+xml", max_age=86400)


@app.get("/vendor/chart.umd.js")
def chart_library():
    # Chart.js yerel olarak sunulur; sunum sırasında internet bağlantısı gerekmez.
    return send_from_directory(ROOT / "vendor", "chart.umd.js", max_age=86400)


@app.get("/back.jpg")
def login_background():
    # Dosya uzantısı .jpg olsa da içeriği AVIF olduğu için MIME türü açıkça verilir.
    return send_from_directory(ROOT, "back.jpg", mimetype="image/avif", max_age=86400)


def is_invoice_payment_transaction(connection, transaction_id, business_id):
    """True when the income record was generated by an invoice payment."""
    return connection.execute(
        "SELECT 1 FROM invoice_payments WHERE transaction_id = ? AND business_id = ? LIMIT 1",
        (transaction_id, business_id),
    ).fetchone() is not None


@app.get("/api/transactions")
@login_required
def list_transactions():
    with db() as connection:
        rows = connection.execute("""
            SELECT t.id, t.type, t.amount_cents, t.transaction_date,
                   t.description, c.name AS category, ip.invoice_id AS invoice_id
            FROM transactions t JOIN categories c ON c.id=t.category_id
            LEFT JOIN invoice_payments ip ON ip.transaction_id = t.id
            WHERE t.business_id=? ORDER BY t.transaction_date DESC, t.id DESC
        """, (session["business_id"],)).fetchall()
    return jsonify([as_record(row) for row in rows])


@app.post("/api/transactions")
@login_required
def create_transaction():
    try:
        kind, cents, tx_date, category, description = validate(request.get_json(silent=True))
        with db() as connection:
            business_id = session["business_id"]
            cat_id = category_id(connection, business_id, kind, category)
            cursor = connection.execute("""
                INSERT INTO transactions
                    (business_id, category_id, type, amount_cents, transaction_date, description)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (business_id, cat_id, kind, cents, tx_date, description))
            row = connection.execute("""
                SELECT t.id, t.type, t.amount_cents, t.transaction_date,
                       t.description, c.name AS category
                FROM transactions t JOIN categories c ON c.id=t.category_id WHERE t.id=?
            """, (cursor.lastrowid,)).fetchone()
        return jsonify(as_record(row)), 201
    except ValueError as error:
        return jsonify(error=str(error)), 400


@app.put("/api/transactions/<int:transaction_id>")
@login_required
def update_transaction(transaction_id):
    try:
        kind, cents, tx_date, category, description = validate(request.get_json(silent=True))
        with db() as connection:
            business_id = session["business_id"]
            if is_invoice_payment_transaction(connection, transaction_id, business_id):
                return jsonify(error=LOCKED_TRANSACTION_MESSAGE), 409
            cat_id = category_id(connection, business_id, kind, category)
            cursor = connection.execute("""
                UPDATE transactions SET category_id=?, type=?, amount_cents=?, transaction_date=?,
                    description=?, updated_at=CURRENT_TIMESTAMP
                WHERE id=? AND business_id=?
            """, (cat_id, kind, cents, tx_date, description, transaction_id, business_id))
            if cursor.rowcount == 0:
                return jsonify(error="İşlem bulunamadı."), 404
            row = connection.execute("""
                SELECT t.id, t.type, t.amount_cents, t.transaction_date,
                       t.description, c.name AS category
                FROM transactions t JOIN categories c ON c.id=t.category_id WHERE t.id=?
            """, (transaction_id,)).fetchone()
        return jsonify(as_record(row))
    except ValueError as error:
        return jsonify(error=str(error)), 400


@app.delete("/api/transactions/<int:transaction_id>")
@login_required
def delete_transaction(transaction_id):
    with db() as connection:
        if is_invoice_payment_transaction(connection, transaction_id, session["business_id"]):
            return jsonify(error=LOCKED_TRANSACTION_MESSAGE), 409
        cursor = connection.execute(
            "DELETE FROM transactions WHERE id=? AND business_id=?", (transaction_id, session["business_id"])
        )
    if cursor.rowcount == 0:
        return jsonify(error="İşlem bulunamadı."), 404
    return "", 204


@app.post("/api/transactions/import")
@login_required
def import_local_records():
    """One-time import for records already present in this browser's localStorage."""
    payload = request.get_json(silent=True)
    if not isinstance(payload, list):
        return jsonify(error="Kayıt listesi geçersiz."), 400
    try:
        with db() as connection:
            lock_for_write(connection)
            exists = connection.execute(
                "SELECT 1 FROM transactions WHERE business_id=? LIMIT 1", (session["business_id"],)
            ).fetchone()
            if exists:
                return jsonify(error="Veritabanında kayıt bulunduğu için içe aktarma yapılmadı."), 409
            for item in payload:
                kind, cents, tx_date, category, description = validate(item)
                business_id = session["business_id"]
                cat_id = category_id(connection, business_id, kind, category)
                connection.execute("""
                    INSERT INTO transactions
                        (business_id, category_id, type, amount_cents, transaction_date, description)
                    VALUES (?, ?, ?, ?, ?, ?)
                """, (business_id, cat_id, kind, cents, tx_date, description))
    except ValueError as error:
        return jsonify(error=str(error)), 400
    return jsonify(imported=len(payload)), 201


# --- Müşteri (Customer) API Uçları ---

@app.get("/api/customers")
@login_required
def list_customers():
    query = request.args.get("q", "").strip()
    business_id = session["business_id"]
    with db() as connection:
        if query:
            like_query = search_pattern(query)
            rows = connection.execute(r"""
                SELECT id, name, email, phone, created_at
                FROM customers
                WHERE business_id=? AND (search_key(name) LIKE ? ESCAPE '\'
                    OR search_key(email) LIKE ? ESCAPE '\' OR search_key(phone) LIKE ? ESCAPE '\')
                ORDER BY name COLLATE NOCASE ASC
            """, (business_id, like_query, like_query, like_query)).fetchall()
        else:
            rows = connection.execute("""
                SELECT id, name, email, phone, created_at
                FROM customers
                WHERE business_id=?
                ORDER BY name COLLATE NOCASE ASC
            """, (business_id,)).fetchall()
    return jsonify([as_customer(row) for row in rows])


@app.get("/api/customers/<int:customer_id>")
@login_required
def get_customer(customer_id):
    with db() as connection:
        row = connection.execute("""
            SELECT id, name, email, phone, created_at
            FROM customers WHERE id=? AND business_id=?
        """, (customer_id, session["business_id"])).fetchone()
    if row is None:
        return jsonify(error="Müşteri bulunamadı."), 404
    return jsonify(as_customer(row))


@app.post("/api/customers")
@login_required
def create_customer():
    try:
        name, email, phone = validate_customer(request.get_json(silent=True))
        business_id = session["business_id"]
        with db() as connection:
            cursor = connection.execute("""
                INSERT INTO customers (business_id, name, email, phone)
                VALUES (?, ?, ?, ?)
            """, (business_id, name, email, phone))
            row = connection.execute("""
                SELECT id, name, email, phone, created_at
                FROM customers WHERE id=?
            """, (cursor.lastrowid,)).fetchone()
        return jsonify(as_customer(row)), 201
    except ValueError as error:
        return jsonify(error=str(error)), 400


@app.put("/api/customers/<int:customer_id>")
@login_required
def update_customer(customer_id):
    try:
        name, email, phone = validate_customer(request.get_json(silent=True))
        business_id = session["business_id"]
        with db() as connection:
            cursor = connection.execute("""
                UPDATE customers
                SET name=?, email=?, phone=?
                WHERE id=? AND business_id=?
            """, (name, email, phone, customer_id, business_id))
            if cursor.rowcount == 0:
                return jsonify(error="Müşteri bulunamadı."), 404
            row = connection.execute("""
                SELECT id, name, email, phone, created_at
                FROM customers WHERE id=?
            """, (customer_id,)).fetchone()
        return jsonify(as_customer(row))
    except ValueError as error:
        return jsonify(error=str(error)), 400


@app.delete("/api/customers/<int:customer_id>")
@login_required
def delete_customer(customer_id):
    business_id = session["business_id"]
    with db() as connection:
        has_invoices = connection.execute("""
            SELECT 1 FROM invoices WHERE customer_id=? AND business_id=? LIMIT 1
        """, (customer_id, business_id)).fetchone()
        if has_invoices:
            return jsonify(error="Bu müşteriye ait kayıtlı faturalar bulunduğu için silinemez."), 409

        cursor = connection.execute("""
            DELETE FROM customers WHERE id=? AND business_id=?
        """, (customer_id, business_id))
    if cursor.rowcount == 0:
        return jsonify(error="Müşteri bulunamadı."), 404
    return "", 204


# --- Fatura (Invoice) ve Tahsilat (Payment) API Uçları ---

@app.get("/api/invoices")
@login_required
def list_invoices():
    status = request.args.get("status", "").strip()
    customer_id = request.args.get("customer_id", type=int)
    month = request.args.get("month", "").strip()
    query = request.args.get("q", "").strip()
    business_id = session["business_id"]

    sql = f"""
        SELECT 
            i.id, i.customer_id, c.name AS customer_name, c.email AS customer_email,
            i.invoice_number, i.issue_date, i.due_date, i.status, i.created_at,
            {INVOICE_AMOUNTS_SQL},
            COALESCE((SELECT SUM(amount_cents) FROM invoice_payments WHERE invoice_id = i.id), 0) AS paid_cents
        FROM invoices i
        JOIN customers c ON c.id = i.customer_id
        WHERE i.business_id = ?
    """
    params = [business_id]
    if status and status not in ("unpaid", "partially_paid", "paid", "cancelled", "overdue"):
        return jsonify(error="Geçersiz durum filtresi."), 400
    if status == "overdue":
        # Gecikmiş = ödenmemiş/kısmi ödenmiş ve vadesi geçmiş (arayüzdeki is_overdue ile aynı kural)
        sql += " AND i.status IN ('unpaid', 'partially_paid') AND i.due_date < ?"
        params.append(today_local().isoformat())
    elif status:
        sql += " AND i.status = ?"
        params.append(status)
    if customer_id:
        sql += " AND i.customer_id = ?"
        params.append(customer_id)
    if month:
        sql += " AND i.issue_date LIKE ?"
        params.append(f"{month}%")
    if query:
        sql += r" AND (search_key(i.invoice_number) LIKE ? ESCAPE '\' OR search_key(c.name) LIKE ? ESCAPE '\')"
        params.extend([search_pattern(query)] * 2)

    sql += " ORDER BY i.issue_date DESC, i.id DESC"

    with db() as connection:
        rows = connection.execute(sql, params).fetchall()
    return jsonify([as_invoice_summary(r) for r in rows])


@app.get("/api/invoices/<int:invoice_id>")
@login_required
def get_invoice(invoice_id):
    business_id = session["business_id"]
    with db() as connection:
        row = connection.execute(f"""
            SELECT 
                i.id, i.customer_id, c.name AS customer_name, c.email AS customer_email,
                i.invoice_number, i.issue_date, i.due_date, i.status, i.created_at,
                {INVOICE_AMOUNTS_SQL},
                COALESCE((SELECT SUM(amount_cents) FROM invoice_payments WHERE invoice_id = i.id), 0) AS paid_cents
            FROM invoices i
            JOIN customers c ON c.id = i.customer_id
            WHERE i.id = ? AND i.business_id = ?
        """, (invoice_id, business_id)).fetchone()

        if row is None:
            return jsonify(error="Fatura bulunamadı."), 404

        items = connection.execute("""
            SELECT id, description, quantity, unit_amount_cents
            FROM invoice_items WHERE invoice_id = ? ORDER BY id ASC
        """, (invoice_id,)).fetchall()

        payments = connection.execute("""
            SELECT id, amount_cents, payment_date, transaction_id, created_at
            FROM invoice_payments WHERE invoice_id = ? ORDER BY payment_date ASC, id ASC
        """, (invoice_id,)).fetchall()

    return jsonify(as_invoice_detail(row, items, payments))


@app.post("/api/invoices")
@login_required
def create_invoice():
    try:
        customer_id, inv_num, issue_date, due_date, items, vat_rate = validate_invoice(request.get_json(silent=True))
        business_id = session["business_id"]
        with db() as connection:
            lock_for_write(connection)
            # 1. Müşteri bu işletmeye mi ait?
            customer = connection.execute("""
                SELECT id, name, email FROM customers WHERE id = ? AND business_id = ?
            """, (customer_id, business_id)).fetchone()
            if customer is None:
                return jsonify(error="Seçilen müşteri bulunamadı."), 404

            # 2. Fatura numarası benzersiz mi?
            existing = connection.execute("""
                SELECT 1 FROM invoices WHERE business_id = ? AND invoice_number = ? LIMIT 1
            """, (business_id, inv_num)).fetchone()
            if existing:
                return jsonify(error=f"'{inv_num}' numaralı fatura zaten mevcut."), 409

            # 3. Fatura ve kalemlerini transaction içinde kaydet
            cursor = connection.execute("""
                INSERT INTO invoices (business_id, customer_id, invoice_number, issue_date, due_date, status, vat_rate)
                VALUES (?, ?, ?, ?, ?, 'unpaid', ?)
            """, (business_id, customer_id, inv_num, issue_date, due_date, vat_rate))
            invoice_id = cursor.lastrowid

            connection.executemany("""
                INSERT INTO invoice_items (invoice_id, description, quantity, unit_amount_cents)
                VALUES (?, ?, ?, ?)
            """, [(invoice_id, it["description"], it["quantity"], it["unit_amount_cents"]) for it in items])

            row = connection.execute(f"""
                SELECT 
                    i.id, i.customer_id, c.name AS customer_name, c.email AS customer_email,
                    i.invoice_number, i.issue_date, i.due_date, i.status, i.created_at,
                    {INVOICE_AMOUNTS_SQL},
                    0 AS paid_cents
                FROM invoices i
                JOIN customers c ON c.id = i.customer_id
                WHERE i.id = ?
            """, (invoice_id,)).fetchone()

            saved_items = connection.execute("""
                SELECT id, description, quantity, unit_amount_cents
                FROM invoice_items WHERE invoice_id = ? ORDER BY id ASC
            """, (invoice_id,)).fetchall()

        return jsonify(as_invoice_detail(row, saved_items, [])), 201
    except ValueError as error:
        return jsonify(error=str(error)), 400


@app.put("/api/invoices/<int:invoice_id>")
@login_required
def update_invoice(invoice_id):
    try:
        customer_id, inv_num, issue_date, due_date, items, vat_rate = validate_invoice(request.get_json(silent=True))
        business_id = session["business_id"]
        with db() as connection:
            lock_for_write(connection)
            invoice = connection.execute("""
                SELECT status FROM invoices WHERE id = ? AND business_id = ?
            """, (invoice_id, business_id)).fetchone()
            if invoice is None:
                return jsonify(error="Fatura bulunamadı."), 404
            if invoice["status"] == "cancelled":
                return jsonify(error="İptal edilmiş faturalar güncellenemez."), 400

            # Tahsilat yapılmış faturanın kalemleri değiştirilemez (muhasebe tutarlılığı)
            payment_count = connection.execute("""
                SELECT COUNT(*) AS cnt FROM invoice_payments WHERE invoice_id = ?
            """, (invoice_id,)).fetchone()["cnt"]
            if payment_count > 0:
                return jsonify(error="Tahsilat yapılmış faturanın kalemleri değiştirilemez."), 400

            # Müşteri kontrolü
            cust = connection.execute("""
                SELECT 1 FROM customers WHERE id = ? AND business_id = ?
            """, (customer_id, business_id)).fetchone()
            if not cust:
                return jsonify(error="Seçilen müşteri bulunamadı."), 404

            # Fatura no çakışması
            dup = connection.execute("""
                SELECT 1 FROM invoices WHERE business_id = ? AND invoice_number = ? AND id != ? LIMIT 1
            """, (business_id, inv_num, invoice_id)).fetchone()
            if dup:
                return jsonify(error=f"'{inv_num}' numaralı başka bir fatura mevcut."), 409

            # Güncelle
            connection.execute("""
                UPDATE invoices 
                SET customer_id = ?, invoice_number = ?, issue_date = ?, due_date = ?, vat_rate = ?
                WHERE id = ? AND business_id = ?
            """, (customer_id, inv_num, issue_date, due_date, vat_rate, invoice_id, business_id))

            # Kalemleri güncelle
            connection.execute("DELETE FROM invoice_items WHERE invoice_id = ?", (invoice_id,))
            connection.executemany("""
                INSERT INTO invoice_items (invoice_id, description, quantity, unit_amount_cents)
                VALUES (?, ?, ?, ?)
            """, [(invoice_id, it["description"], it["quantity"], it["unit_amount_cents"]) for it in items])

            row = connection.execute(f"""
                SELECT 
                    i.id, i.customer_id, c.name AS customer_name, c.email AS customer_email,
                    i.invoice_number, i.issue_date, i.due_date, i.status, i.created_at,
                    {INVOICE_AMOUNTS_SQL},
                    0 AS paid_cents
                FROM invoices i
                JOIN customers c ON c.id = i.customer_id
                WHERE i.id = ?
            """, (invoice_id,)).fetchone()

            saved_items = connection.execute("""
                SELECT id, description, quantity, unit_amount_cents
                FROM invoice_items WHERE invoice_id = ? ORDER BY id ASC
            """, (invoice_id,)).fetchall()

        return jsonify(as_invoice_detail(row, saved_items, []))
    except ValueError as error:
        return jsonify(error=str(error)), 400


@app.post("/api/invoices/<int:invoice_id>/cancel")
@login_required
def cancel_invoice(invoice_id):
    business_id = session["business_id"]
    with db() as connection:
        lock_for_write(connection)
        invoice = connection.execute("""
            SELECT status FROM invoices WHERE id = ? AND business_id = ?
        """, (invoice_id, business_id)).fetchone()
        if invoice is None:
            return jsonify(error="Fatura bulunamadı."), 404
        if invoice["status"] == "cancelled":
            return jsonify(error="Fatura zaten iptal edilmiş."), 400

        has_payments = connection.execute("""
            SELECT 1 FROM invoice_payments WHERE invoice_id = ? LIMIT 1
        """, (invoice_id,)).fetchone()
        if has_payments:
            return jsonify(error="Üzerinde tahsilat bulunan fatura iptal edilemez."), 409

        connection.execute("""
            UPDATE invoices SET status = 'cancelled' WHERE id = ? AND business_id = ?
        """, (invoice_id, business_id))
    return jsonify(id=invoice_id, status="cancelled", message="Fatura iptal edildi.")


@app.delete("/api/invoices/<int:invoice_id>")
@login_required
def delete_invoice(invoice_id):
    business_id = session["business_id"]
    with db() as connection:
        lock_for_write(connection)
        has_payments = connection.execute("""
            SELECT 1 FROM invoice_payments WHERE invoice_id = ? LIMIT 1
        """, (invoice_id,)).fetchone()
        if has_payments:
            return jsonify(error="Üzerinde tahsilat bulunan fatura silinemez."), 409

        cursor = connection.execute("""
            DELETE FROM invoices WHERE id = ? AND business_id = ?
        """, (invoice_id, business_id))
        if cursor.rowcount == 0:
            return jsonify(error="Fatura bulunamadı."), 404
    return "", 204


@app.post("/api/invoices/<int:invoice_id>/payments")
@login_required
def create_invoice_payment(invoice_id):
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error="İstek gövdesi geçersiz."), 400
    amount_cents = payload.get("amount_cents")
    payment_date = payload.get("payment_date")

    if type(amount_cents) is not int or amount_cents <= 0:
        return jsonify(error="Tahsilat tutarı pozitif tam sayı (kuruş) olmalıdır."), 400

    try:
        if not isinstance(payment_date, str) or date.fromisoformat(payment_date).isoformat() != payment_date:
            raise ValueError
    except (ValueError, TypeError):
        return jsonify(error="Tahsilat tarihi YYYY-AA-GG biçiminde olmalıdır."), 400
    if payment_date > today_local().isoformat():
        return jsonify(error="Tahsilat tarihi bugünden ileri olamaz."), 400

    business_id = session["business_id"]
    with db() as connection:
        lock_for_write(connection)
        inv = connection.execute(f"""
            SELECT i.id, i.customer_id, i.invoice_number, i.issue_date, i.status, c.name AS customer_name,
                   {INVOICE_AMOUNTS_SQL},
                   COALESCE((SELECT SUM(amount_cents) FROM invoice_payments WHERE invoice_id = i.id), 0) AS paid_cents
            FROM invoices i
            JOIN customers c ON c.id = i.customer_id
            WHERE i.id = ? AND i.business_id = ?
        """, (invoice_id, business_id)).fetchone()

        if inv is None:
            return jsonify(error="Fatura bulunamadı."), 404
        if inv["status"] == "cancelled":
            return jsonify(error="İptal edilmiş faturaya tahsilat eklenemez."), 400
        if inv["status"] == "paid":
            return jsonify(error="Bu fatura zaten tamamen ödenmiş."), 400
        if payment_date < inv["issue_date"]:
            return jsonify(error="Tahsilat tarihi fatura tarihinden önce olamaz."), 400

        remaining = inv["total_cents"] - inv["paid_cents"]
        if amount_cents > remaining:
            return jsonify(error=f"Tahsilat tutarı kalan bakiyeden (₺{remaining/100:.2f}) fazla olamaz."), 400

        # Varsayılan gelir kategorisini bul
        cat = connection.execute("""
            SELECT id FROM categories WHERE business_id = ? AND type = 'income' AND name = 'Hizmet geliri'
        """, (business_id,)).fetchone()
        if not cat:
            cat = connection.execute("""
                SELECT id FROM categories WHERE business_id = ? AND type = 'income' LIMIT 1
            """, (business_id,)).fetchone()

        tx_desc = f"Tahsilat: #{inv['invoice_number']} - {inv['customer_name']}"
        tx_cursor = connection.execute("""
            INSERT INTO transactions (business_id, category_id, type, amount_cents, transaction_date, description)
            VALUES (?, ?, 'income', ?, ?, ?)
        """, (business_id, cat["id"], amount_cents, payment_date, tx_desc))
        transaction_id = tx_cursor.lastrowid

        p_cursor = connection.execute("""
            INSERT INTO invoice_payments (business_id, invoice_id, amount_cents, payment_date, transaction_id)
            VALUES (?, ?, ?, ?, ?)
        """, (business_id, invoice_id, amount_cents, payment_date, transaction_id))
        payment_id = p_cursor.lastrowid

        new_paid_total = inv["paid_cents"] + amount_cents
        new_status = "paid" if new_paid_total >= inv["total_cents"] else "partially_paid"
        connection.execute("""
            UPDATE invoices SET status = ? WHERE id = ?
        """, (new_status, invoice_id))

    return jsonify({
        "payment_id": payment_id,
        "invoice_id": invoice_id,
        "amount_cents": amount_cents,
        "payment_date": payment_date,
        "transaction_id": transaction_id,
        "invoice_status": new_status,
        "message": "Tahsilat kaydedildi ve mali hareketlere gelir olarak işlendi."
    }), 201


@app.delete("/api/invoices/<int:invoice_id>/payments/<int:payment_id>")
@login_required
def delete_invoice_payment(invoice_id, payment_id):
    """Undo a payment: removes it, the income record it created, and fixes the invoice status."""
    business_id = session["business_id"]
    with db() as connection:
        lock_for_write(connection)
        payment = connection.execute("""
            SELECT id, transaction_id FROM invoice_payments
            WHERE id = ? AND invoice_id = ? AND business_id = ?
        """, (payment_id, invoice_id, business_id)).fetchone()
        if payment is None:
            return jsonify(error="Tahsilat kaydı bulunamadı."), 404

        connection.execute("DELETE FROM invoice_payments WHERE id = ?", (payment_id,))
        if payment["transaction_id"] is not None:
            connection.execute(
                "DELETE FROM transactions WHERE id = ? AND business_id = ?",
                (payment["transaction_id"], business_id),
            )

        inv = connection.execute(f"""
            SELECT i.status, {INVOICE_AMOUNTS_SQL},
                   COALESCE((SELECT SUM(amount_cents) FROM invoice_payments WHERE invoice_id = i.id), 0) AS paid_cents
            FROM invoices i WHERE i.id = ? AND i.business_id = ?
        """, (invoice_id, business_id)).fetchone()
        if inv["status"] == "cancelled":
            new_status = "cancelled"
        elif inv["paid_cents"] >= inv["total_cents"] and inv["total_cents"] > 0:
            new_status = "paid"
        elif inv["paid_cents"] > 0:
            new_status = "partially_paid"
        else:
            new_status = "unpaid"
        connection.execute("UPDATE invoices SET status = ? WHERE id = ?", (new_status, invoice_id))

    return jsonify({
        "invoice_id": invoice_id,
        "invoice_status": new_status,
        "message": "Tahsilat silindi; ilgili gelir kaydı da kaldırıldı.",
    })


# --- Özet Paneli ve Analitik (Dashboard & Charts) API Uçları ---

MONTH_NAMES_TR = [
    "Ocak", "Şubat", "Mart", "Nisan", "Mayıs", "Haziran",
    "Temmuz", "Ağustos", "Eylül", "Ekim", "Kasım", "Aralık"
]


@app.get("/api/dashboard/summary")
@login_required
def dashboard_summary():
    today = today_local()
    year_param = request.args.get("year", type=int) or today.year
    month_param = request.args.get("month", type=int) or today.month

    if not (2000 <= year_param <= 2100):
        return jsonify(error="Geçersiz yıl parametresi."), 400
    if not (1 <= month_param <= 12):
        return jsonify(error="Geçersiz ay parametresi."), 400

    month_str = f"{year_param}-{month_param:02d}"
    year_str = f"{year_param}"
    business_id = session["business_id"]
    today_iso = today.isoformat()

    with db() as connection:
        # 1. Seçilen Ay İçin Toplam Gelir ve Gider
        rows_month = connection.execute("""
            SELECT type, COALESCE(SUM(amount_cents), 0) AS total
            FROM transactions
            WHERE business_id = ? AND transaction_date LIKE ?
            GROUP BY type
        """, (business_id, f"{month_str}-%")).fetchall()

        month_income = 0
        month_expense = 0
        for r in rows_month:
            if r["type"] == "income":
                month_income = r["total"]
            elif r["type"] == "expense":
                month_expense = r["total"]
        month_net = month_income - month_expense

        # 2. Bekleyen Tahsilatlar (Bugün itibarıyla tüm ödeme bekleyen faturaların toplam bakiyesi)
        pending_rows = connection.execute(f"""
            SELECT 
                i.id, i.due_date,
                {INVOICE_AMOUNTS_SQL},
                COALESCE((SELECT SUM(amount_cents) FROM invoice_payments WHERE invoice_id = i.id), 0) AS paid_cents
            FROM invoices i
            WHERE i.business_id = ? AND i.status IN ('unpaid', 'partially_paid')
        """, (business_id,)).fetchall()

        pending_receivables_cents = 0
        overdue_receivables_cents = 0
        for p in pending_rows:
            remaining = max(0, p["total_cents"] - p["paid_cents"])
            pending_receivables_cents += remaining
            if p["due_date"] < today_iso:
                overdue_receivables_cents += remaining

        # 3. Yıllık 12 Ay Zaman Serisi (Chart.js için aylık gelir/gider/kar-zarar karşılaştırması)
        monthly_series = []
        for m_idx in range(1, 13):
            monthly_series.append({
                "month": f"{m_idx:02d}",
                "month_name": MONTH_NAMES_TR[m_idx - 1],
                "income_cents": 0,
                "expense_cents": 0,
                "net_cents": 0,
            })

        year_rows = connection.execute("""
            SELECT 
                CAST(strftime('%m', transaction_date) AS INTEGER) AS m,
                type,
                SUM(amount_cents) AS total
            FROM transactions
            WHERE business_id = ? AND transaction_date LIKE ?
            GROUP BY m, type
        """, (business_id, f"{year_str}-%")).fetchall()

        for yr in year_rows:
            m_num = yr["m"]
            if 1 <= m_num <= 12:
                if yr["type"] == "income":
                    monthly_series[m_num - 1]["income_cents"] = yr["total"]
                elif yr["type"] == "expense":
                    monthly_series[m_num - 1]["expense_cents"] = yr["total"]
                monthly_series[m_num - 1]["net_cents"] = (
                    monthly_series[m_num - 1]["income_cents"] - monthly_series[m_num - 1]["expense_cents"]
                )

        # 4. Seçilen Ayın Gider Dağılımı (Kategori Bazında Halka / Pasta Grafiği İçin)
        cat_rows = connection.execute("""
            SELECT c.name AS category, SUM(t.amount_cents) AS total_cents
            FROM transactions t
            JOIN categories c ON c.id = t.category_id
            WHERE t.business_id = ? AND t.type = 'expense' AND t.transaction_date LIKE ?
            GROUP BY c.id
            ORDER BY total_cents DESC
        """, (business_id, f"{month_str}-%")).fetchall()

        categories_breakdown = []
        for cr in cat_rows:
            pct = round((cr["total_cents"] / month_expense * 100), 1) if month_expense > 0 else 0.0
            categories_breakdown.append({
                "category": cr["category"],
                "cents": cr["total_cents"],
                "percentage": pct,
            })

        # 5. Seçilen ayın en son 5 finansal hareketi
        recent_tx_rows = connection.execute("""
            SELECT t.id, t.type, t.amount_cents, t.transaction_date,
                   t.description, c.name AS category
            FROM transactions t
            JOIN categories c ON c.id = t.category_id
            WHERE t.business_id = ? AND t.transaction_date LIKE ?
            ORDER BY t.transaction_date DESC, t.id DESC
            LIMIT 5
        """, (business_id, f"{month_str}-%")).fetchall()

        # 6. Tahsilat Bekleyen İlk 5 Fatura (Vadesi geçenler ve vadesi en yakın olanlar)
        pending_inv_rows = connection.execute(f"""
            SELECT 
                i.id, i.invoice_number, c.name AS customer_name, i.due_date, i.status,
                {INVOICE_AMOUNTS_SQL},
                COALESCE((SELECT SUM(amount_cents) FROM invoice_payments WHERE invoice_id = i.id), 0) AS paid_cents
            FROM invoices i
            JOIN customers c ON c.id = i.customer_id
            WHERE i.business_id = ? AND i.status IN ('unpaid', 'partially_paid')
            ORDER BY i.due_date ASC, i.id ASC
            LIMIT 5
        """, (business_id,)).fetchall()

        pending_invoices_list = []
        for pir in pending_inv_rows:
            rem = max(0, pir["total_cents"] - pir["paid_cents"])
            pending_invoices_list.append({
                "id": pir["id"],
                "invoice_number": pir["invoice_number"],
                "customer_name": pir["customer_name"],
                "due_date": pir["due_date"],
                "status": pir["status"],
                "remaining_cents": rem,
                "is_overdue": pir["due_date"] < today_iso,
            })

    return jsonify({
        "period": {
            "year": year_param,
            "month": month_param,
            "month_name": MONTH_NAMES_TR[month_param - 1],
            "period_string": month_str,
        },
        "cards": {
            "income_cents": month_income,
            "expense_cents": month_expense,
            "net_cents": month_net,
            "pending_receivables_cents": pending_receivables_cents,
            "overdue_receivables_cents": overdue_receivables_cents,
        },
        "charts": {
            "monthly_series": monthly_series,
            "categories_breakdown": categories_breakdown,
        },
        "lists": {
            "recent_transactions": [as_record(r) for r in recent_tx_rows],
            "pending_invoices": pending_invoices_list,
        }
    })


# --- Raporlama ve Dışa Aktarma (Export: CSV & PDF) API Uçları ---

PDF_FONT = "DejaVuSans"
PDF_FONT_BOLD = "DejaVuSans-Bold"
_PDF_FONT_LOCK = threading.Lock()


def load_pdf_fonts():
    """Register the bundled fonts on first use, so a missing font only affects PDFs."""
    with _PDF_FONT_LOCK:
        for name in (PDF_FONT, PDF_FONT_BOLD):
            if name not in pdfmetrics.getRegisteredFontNames():
                pdfmetrics.registerFont(TTFont(name, str(FONT_DIR / f"{name}.ttf")))


def pdf_text(value):
    """Single-line text: line breaks and repeated spaces become one space."""
    return " ".join(str(value or "").split())


def fit_text(value, font, size, max_width):
    """Shorten text with an ellipsis when it is wider than its column."""
    text = pdf_text(value)
    if pdfmetrics.stringWidth(text, font, size) <= max_width:
        return text
    while text and pdfmetrics.stringWidth(text + "…", font, size) > max_width:
        text = text[:-1]
    return text.rstrip() + "…"


def wrap_text(value, font, size, max_width):
    """Split text into lines that fit the column; words longer than a line are broken."""
    lines, line = [], ""
    for word in pdf_text(value).split(" "):
        joined = f"{line} {word}" if line else word
        if pdfmetrics.stringWidth(joined, font, size) <= max_width:
            line = joined
            continue
        if line:
            lines.append(line)
        line = ""
        for char in word:
            if line and pdfmetrics.stringWidth(line + char, font, size) > max_width:
                lines.append(line)
                line = ""
            line += char
    lines.append(line)
    return lines


def fit_size(text, font, size, max_width, smallest):
    """Largest font size (down to `smallest`) at which the text fits."""
    while size > smallest and pdfmetrics.stringWidth(text, font, size) > max_width:
        size -= 1
    return size


def draw_business_name(c, business_name, y, max_width):
    """Draw the heading, using a smaller font for long names."""
    name = pdf_text(business_name)
    size = fit_size(name, PDF_FONT_BOLD, 18, max_width, 9)
    c.setFont(PDF_FONT_BOLD, size)
    c.drawString(50, y, fit_text(name, PDF_FONT_BOLD, size, max_width))


def generate_invoice_pdf(business_name, invoice, items, payments):
    if not HAVE_REPORTLAB:
        raise RuntimeError("PDF oluşturucu kütüphane (reportlab) yüklü değil.")
    buf = io.BytesIO()
    load_pdf_fonts()
    c = canvas.Canvas(buf, pagesize=A4, initialFontName=PDF_FONT)
    width, height = A4
    page = 1

    def footer():
        c.setFont(PDF_FONT, 8)
        c.setFillColor(colors.HexColor("#777777"))
        c.drawString(50, 40, "Hesap Ön Muhasebe Sistemi tarafından otomatik oluşturulmuştur.")
        c.drawRightString(width - 50, 40, f"Sayfa {page}")

    def new_page():
        nonlocal page
        footer()
        c.showPage()
        page += 1
        c.setFont(PDF_FONT, 8)
        c.setFillColor(colors.HexColor("#777777"))
        heading = f"{business_name} - Fatura No: {invoice['invoice_number']}"
        c.drawString(50, height - 40, fit_text(heading, PDF_FONT, 8, width - 100))
        return height - 70

    def table_header(y):
        c.setFillColor(colors.HexColor("#f4f7f5"))
        c.rect(50, y - 5, width - 100, 20, fill=True, stroke=False)
        c.setFillColor(colors.HexColor("#1b3b2b"))
        c.setFont(PDF_FONT_BOLD, 8)
        c.drawString(60, y, "AÇIKLAMA")
        c.drawRightString(355, y, "MİKTAR")
        c.drawRightString(440, y, "BİRİM FİYAT")
        c.drawRightString(width - 60, y, "TUTAR")
        c.setFont(PDF_FONT, 8)
        c.setFillColor(colors.black)
        return y - 20

    # Header / Title
    draw_business_name(c, business_name, height - 60, width - 200)
    c.setFont(PDF_FONT, 9)
    c.drawString(50, height - 75, "Hesap — Ön Muhasebe ve Fatura Sistemi")

    c.setFont(PDF_FONT_BOLD, 16)
    c.drawRightString(width - 50, height - 60, "FATURA")
    number = pdf_text(f"No: {invoice['invoice_number']}")
    number_size = fit_size(number, PDF_FONT, 10, 300, 6)
    c.setFont(PDF_FONT, number_size)
    c.drawRightString(width - 50, height - 75, fit_text(number, PDF_FONT, number_size, 300))

    # Line separator
    c.setLineWidth(1)
    c.setStrokeColor(colors.HexColor("#24745b"))
    c.line(50, height - 85, width - 50, height - 85)

    # Info Grid: Customer & Invoice Details
    c.setFont(PDF_FONT_BOLD, 10)
    c.drawString(50, height - 110, "MÜŞTERİ:")
    c.setFont(PDF_FONT, 10)
    y = height - 125
    for value in (invoice["customer_name"], invoice.get("customer_email")):
        for line in wrap_text(value, PDF_FONT, 10, 270) if value else ():
            c.drawString(50, y, line)
            y -= 15

    c.setFont(PDF_FONT_BOLD, 10)
    c.drawRightString(width - 160, height - 110, "Düzenleme Tarihi:")
    c.drawRightString(width - 160, height - 125, "Vade Tarihi:")
    c.drawRightString(width - 160, height - 140, "Durum:")

    c.setFont(PDF_FONT, 10)
    c.drawString(width - 150, height - 110, invoice["issue_date"])
    c.drawString(width - 150, height - 125, invoice["due_date"])

    status_tr = {
        "unpaid": "ÖDENMEDİ",
        "partially_paid": "KISMİ ÖDENDİ",
        "paid": "ÖDENDİ",
        "cancelled": "İPTAL EDİLDİ"
    }.get(invoice["status"], invoice["status"].upper())
    c.drawString(width - 150, height - 140, status_tr)

    # Table: long descriptions wrap, the header repeats on every page
    y = table_header(min(height - 180, y - 25))
    for it in items:
        lines = wrap_text(it["description"], PDF_FONT, 8, 255)
        row_height = 7 + 11 * len(lines)
        if y - row_height < 55:
            y = table_header(new_page())
        for index, line in enumerate(lines):
            c.drawString(60, y - 11 * index, line)
        c.drawRightString(355, y, str(it["quantity"]))
        c.drawRightString(440, y, fmt_tl(it["unit_amount_cents"]))
        c.drawRightString(width - 60, y, fmt_tl(it["quantity"] * it["unit_amount_cents"]))
        y -= row_height

    # Totals Section: kept together, moved to a new page when it does not fit
    totals = []
    if invoice.get("vat_rate"):
        totals.append(("ARA TOPLAM:", invoice["subtotal_cents"]))
        totals.append((f"KDV (%{invoice['vat_rate']}):", invoice["vat_cents"]))
    totals.append(("GENEL TOPLAM:", invoice["total_cents"]))
    totals.append(("TAHSİL EDİLEN:", invoice["paid_cents"]))
    totals.append(("KALAN BAKİYE:", invoice["remaining_cents"]))
    totals = [(label, fmt_tl(cents)) for label, cents in totals]

    if y - 15 * len(totals) < 55:
        y = new_page()
    c.setStrokeColor(colors.HexColor("#dddddd"))
    c.line(50, y + 8, width - 50, y + 8)
    y -= 15

    widest = max(pdfmetrics.stringWidth(amount, PDF_FONT_BOLD, 11) for _, amount in totals)
    label_x = min(440, width - 60 - widest - 12)
    c.setFillColor(colors.black)
    for index, (label, amount) in enumerate(totals):
        is_last = index == len(totals) - 1
        c.setFont(PDF_FONT_BOLD, 11 if is_last else 10)
        if is_last:
            c.setFillColor(colors.HexColor("#b34e42" if invoice["remaining_cents"] > 0 else "#24745b"))
        c.drawRightString(label_x, y, label)
        c.drawRightString(width - 60, y, amount)
        y -= 15

    footer()
    c.showPage()
    c.save()
    buf.seek(0)
    return buf.getvalue()


def fmt_tl(cents):
    """Format kuruş as Turkish-style currency text, e.g. 1.234,50 TL."""
    value = f"{abs(cents) / 100:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"{'-' if cents < 0 else ''}{value} TL"


def generate_summary_pdf(business_name, year, month, cards, categories_breakdown,
                         monthly_series=None, recent_transactions=None, pending_invoices=None):
    """Render the dashboard (cards, 12-month chart, tables, lists) as an A4 PDF."""
    if not HAVE_REPORTLAB:
        raise RuntimeError("PDF oluşturucu kütüphane (reportlab) yüklü değil.")
    monthly_series = monthly_series or []
    recent_transactions = recent_transactions or []
    pending_invoices = pending_invoices or []

    buf = io.BytesIO()
    load_pdf_fonts()
    c = canvas.Canvas(buf, pagesize=A4, initialFontName=PDF_FONT)
    width, height = A4
    month_name = MONTH_NAMES_TR[month - 1] if 1 <= month <= 12 else str(month)
    state = {"page": 1}
    green, dark, soft = colors.HexColor("#24745b"), colors.HexColor("#1b3b2b"), colors.HexColor("#f4f7f5")
    income_color, expense_color = colors.HexColor("#24745b"), colors.HexColor("#c0574b")

    def footer():
        c.setFont(PDF_FONT, 8)
        c.setFillColor(colors.HexColor("#777777"))
        c.drawString(50, 40, "Hesap Ön Muhasebe Sistemi tarafından otomatik oluşturulmuştur.")
        c.drawRightString(width - 50, 40, f"Sayfa {state['page']}")

    def ensure_space(y, needed):
        """Start a new page when fewer than `needed` points remain above the footer."""
        if y - needed >= 65:
            return y
        footer()
        c.showPage()
        state["page"] += 1
        c.setFont(PDF_FONT, 8)
        c.setFillColor(colors.HexColor("#777777"))
        c.drawString(50, height - 40, fit_text(f"{business_name} - Mali Durum Özet Raporu - {month_name} {year}", PDF_FONT, 8, width - 100))
        return height - 70

    def section_title(y, text):
        c.setFont(PDF_FONT_BOLD, 11)
        c.setFillColor(dark)
        c.drawString(50, y, text)
        return y - 20

    def table_header(y, columns):
        c.setFillColor(soft)
        c.rect(50, y - 5, width - 100, 18, fill=True, stroke=False)
        c.setFillColor(dark)
        c.setFont(PDF_FONT_BOLD, 8.5)
        for x, label, align in columns:
            (c.drawRightString if align == "r" else c.drawString)(x, y, label)
        c.setFillColor(colors.black)
        return y - 18

    # ---- Header ----
    c.setFillColor(colors.black)
    draw_business_name(c, business_name, height - 60, width - 240)
    c.setFont(PDF_FONT, 9)
    c.drawString(50, height - 75, "Mali Durum Özet Raporu")
    c.setFont(PDF_FONT_BOLD, 14)
    c.drawRightString(width - 50, height - 60, f"{month_name} {year}")
    c.setFont(PDF_FONT, 8)
    c.drawRightString(width - 50, height - 75, f"Oluşturulma: {today_local().strftime('%d.%m.%Y')}")
    c.setLineWidth(1)
    c.setStrokeColor(green)
    c.line(50, height - 85, width - 50, height - 85)

    # ---- Key figures ----
    y = section_title(height - 115, "DÖNEM MALİ GÖSTERGELERİ")
    metrics = [
        ("Toplam Tahsil Edilen Gelir", fmt_tl(cards["income_cents"])),
        ("Toplam Ödenen Gider", fmt_tl(cards["expense_cents"])),
        ("Dönem Farkı (Net Kâr/Zarar)", fmt_tl(cards["net_cents"])),
        ("Bekleyen Toplam Alacaklar (Faturalar)", fmt_tl(cards["pending_receivables_cents"])),
    ]
    if cards.get("overdue_receivables_cents"):
        metrics.append(("  Bunun vadesi geçmiş kısmı", fmt_tl(cards["overdue_receivables_cents"])))
    for label, val in metrics:
        c.setFont(PDF_FONT, 9)
        c.setFillColor(colors.black)
        c.drawString(60, y, label)
        c.setFont(PDF_FONT_BOLD, 9)
        c.drawRightString(width - 60, y, val)
        y -= 16

    # ---- 12-month bar chart ----
    y = ensure_space(y - 14, 190)
    y = section_title(y, f"AYLIK GELİR / GİDER ({year})")
    if monthly_series and any(m["income_cents"] or m["expense_cents"] for m in monthly_series):
        chart_h, base_y = 105, y - 118
        max_val = max(max(m["income_cents"], m["expense_cents"]) for m in monthly_series) or 1
        max_label = fmt_tl(max_val).replace(" TL", "")
        left = max(75, 55 + pdfmetrics.stringWidth(max_label, PDF_FONT, 7))
        chart_w = width - 45 - left
        c.setStrokeColor(colors.HexColor("#cccccc"))
        c.setLineWidth(0.5)
        c.line(left, base_y, left + chart_w, base_y)
        c.setFont(PDF_FONT, 7)
        c.setFillColor(colors.HexColor("#777777"))
        c.drawRightString(left - 5, base_y + chart_h - 3, max_label)
        c.drawRightString(left - 5, base_y - 3, "0")
        group = chart_w / len(monthly_series)
        bar_w = min(12, group * 0.32)
        for i, m in enumerate(monthly_series):
            cx = left + group * (i + 0.5)
            for offset, key, col in ((-bar_w - 1, "income_cents", income_color), (1, "expense_cents", expense_color)):
                h = m[key] / max_val * chart_h
                if m[key] > 0:
                    c.setFillColor(col)
                    c.rect(cx + offset, base_y, bar_w, max(h, 0.8), fill=True, stroke=False)
            c.setFillColor(colors.HexColor("#555555"))
            c.drawCentredString(cx, base_y - 11, m["month_name"][:3])
        c.setFillColor(income_color)
        c.rect(width - 150, y + 2, 8, 8, fill=True, stroke=False)
        c.setFillColor(expense_color)
        c.rect(width - 95, y + 2, 8, 8, fill=True, stroke=False)
        c.setFillColor(colors.black)
        c.setFont(PDF_FONT, 8)
        c.drawString(width - 139, y + 3, "Gelir")
        c.drawString(width - 84, y + 3, "Gider")
        y = base_y - 36
    else:
        c.setFont(PDF_FONT, 9)
        c.setFillColor(colors.black)
        c.drawString(60, y, f"{year} yılı için kayıtlı gelir veya gider bulunmamaktadır.")
        y -= 24

    # ---- Monthly table ----
    if monthly_series:
        y = ensure_space(y, 18 + 14 * (len(monthly_series) + 1))
        y = section_title(y, f"AYLIK ÖZET TABLOSU ({year})")
        y = table_header(y, [(60, "AY", "l"), (260, "GELİR", "r"), (370, "GİDER", "r"), (width - 60, "NET", "r")])
        c.setFont(PDF_FONT, 8.5)
        for m in monthly_series:
            selected = m["month"] == f"{month:02d}"
            c.setFont(PDF_FONT_BOLD if selected else PDF_FONT, 8.5)
            c.setFillColor(colors.black)
            c.drawString(60, y, m["month_name"])
            c.drawRightString(260, y, fmt_tl(m["income_cents"]))
            c.drawRightString(370, y, fmt_tl(m["expense_cents"]))
            c.setFillColor(expense_color if m["net_cents"] < 0 else colors.black)
            c.drawRightString(width - 60, y, fmt_tl(m["net_cents"]))
            y -= 14
        y -= 10

    # ---- Expense breakdown ----
    y = ensure_space(y, 60 + 14 * max(len(categories_breakdown), 1))
    y = section_title(y, f"GİDERLERİN KATEGORİ DAĞILIMI ({month_name} {year})")
    y = table_header(y, [(60, "KATEGORİ", "l"), (380, "TUTAR", "r"), (width - 60, "ORAN", "r")])
    c.setFont(PDF_FONT, 8.5)
    if not categories_breakdown:
        c.drawString(60, y, "Bu dönemde kayıtlı gider bulunmamaktadır.")
        y -= 14
    else:
        for cat in categories_breakdown:
            c.drawString(60, y, fit_text(cat["category"], PDF_FONT, 8.5, 230))
            c.drawRightString(380, y, fmt_tl(cat["cents"]))
            c.drawRightString(width - 60, y, f"%{cat['percentage']:.1f}")
            y -= 14
    y -= 10

    # ---- Recent transactions ----
    y = ensure_space(y, 60 + 14 * max(len(recent_transactions), 1))
    y = section_title(y, f"SON İŞLEMLER ({month_name} {year})")
    y = table_header(y, [(60, "TARİH", "l"), (125, "AÇIKLAMA", "l"), (355, "KATEGORİ", "l"), (width - 60, "TUTAR", "r")])
    c.setFont(PDF_FONT, 8.5)
    if not recent_transactions:
        c.drawString(60, y, "Bu ay için işlem kaydı bulunmamaktadır.")
        y -= 14
    else:
        for tx in recent_transactions:
            y_m_d = tx["date"].split("-")
            c.setFillColor(colors.black)
            c.drawString(60, y, f"{y_m_d[2]}.{y_m_d[1]}.{y_m_d[0]}")
            c.drawString(125, y, fit_text(tx["description"], PDF_FONT, 8.5, 222))
            c.drawString(355, y, fit_text(tx["category"], PDF_FONT, 8.5, 85))
            sign = "+" if tx["type"] == "income" else "-"
            c.setFillColor(income_color if tx["type"] == "income" else expense_color)
            c.drawRightString(width - 60, y, f"{sign}{fmt_tl(tx['cents'])}")
            y -= 14
    y -= 10

    # ---- Pending invoices ----
    y = ensure_space(y, 60 + 14 * max(len(pending_invoices), 1))
    y = section_title(y, "TAHSİLAT BEKLEYEN FATURALAR")
    y = table_header(y, [(60, "MÜŞTERİ", "l"), (230, "FATURA NO", "l"), (330, "VADE", "l"), (width - 60, "KALAN", "r")])
    c.setFont(PDF_FONT, 8.5)
    if not pending_invoices:
        c.setFillColor(colors.black)
        c.drawString(60, y, "Tahsilat bekleyen fatura bulunmamaktadır.")
        y -= 14
    else:
        for inv in pending_invoices:
            y_m_d = inv["due_date"].split("-")
            c.setFillColor(colors.black)
            c.drawString(60, y, fit_text(inv["customer_name"], PDF_FONT, 8.5, 160))
            c.drawString(230, y, fit_text(inv["invoice_number"], PDF_FONT, 8.5, 95))
            due_text = f"{y_m_d[2]}.{y_m_d[1]}.{y_m_d[0]}" + (" (GECİKMİŞ)" if inv["is_overdue"] else "")
            c.setFillColor(expense_color if inv["is_overdue"] else colors.black)
            c.drawString(330, y, due_text)
            c.setFillColor(colors.black)
            c.drawRightString(width - 60, y, fmt_tl(inv["remaining_cents"]))
            y -= 14

    footer()
    c.showPage()
    c.save()
    buf.seek(0)
    return buf.getvalue()


def csv_text(value):
    """Neutralize user text that Excel would otherwise run as a formula (CSV injection)."""
    if value[:1] in ("\t", "\r", "\n") or value.lstrip()[:1] in tuple("=+-@＝＋－＠"):
        return "'" + value
    return value


def attachment_header(filename):
    """Content-Disposition with an ASCII name plus the real UTF-8 name (RFC 6266)."""
    filename = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "_", filename)
    ascii_name = filename.replace("ı", "i")
    ascii_name = "".join(c for c in unicodedata.normalize("NFKD", ascii_name) if not unicodedata.combining(c))
    ascii_name = re.sub(r"[^A-Za-z0-9._-]", "_", ascii_name)
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename, safe='')}"


@app.get("/api/reports/transactions/export")
@login_required
def export_transactions_csv():
    kind = request.args.get("type", "").strip()
    month = request.args.get("month", "").strip()
    business_id = session["business_id"]

    sql = """
        SELECT t.transaction_date, t.type, c.name AS category, t.description, t.amount_cents
        FROM transactions t
        JOIN categories c ON c.id = t.category_id
        WHERE t.business_id = ?
    """
    params = [business_id]
    if kind in ("income", "expense"):
        sql += " AND t.type = ?"
        params.append(kind)
    if month:
        sql += " AND t.transaction_date LIKE ?"
        params.append(f"{month}%")

    sql += " ORDER BY t.transaction_date DESC, t.id DESC"

    with db() as connection:
        rows = connection.execute(sql, params).fetchall()

    output = io.StringIO()
    writer = csv.writer(output, delimiter=";")
    writer.writerow(["Tarih", "İşlem Türü", "Kategori", "Açıklama", "Tutar (TL)"])

    for r in rows:
        type_label = "Gelir" if r["type"] == "income" else "Gider"
        amount_tl = f"{r['amount_cents'] / 100:.2f}".replace(".", ",")
        writer.writerow([r["transaction_date"], type_label, csv_text(r["category"]), csv_text(r["description"]), amount_tl])

    csv_data = "\ufeff" + output.getvalue()
    filename = f"hesap_islemler_{today_local().isoformat()}.csv"

    return Response(
        csv_data.encode("utf-8"),
        mimetype="text/csv",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Content-Type": "text/csv; charset=utf-8"
        }
    )


@app.get("/api/reports/invoices/export")
@login_required
def export_invoices_csv():
    business_id = session["business_id"]
    sql = f"""
        SELECT 
            i.invoice_number, c.name AS customer_name, i.issue_date, i.due_date, i.status,
            {INVOICE_AMOUNTS_SQL},
            COALESCE((SELECT SUM(amount_cents) FROM invoice_payments WHERE invoice_id = i.id), 0) AS paid_cents
        FROM invoices i
        JOIN customers c ON c.id = i.customer_id
        WHERE i.business_id = ?
        ORDER BY i.issue_date DESC, i.id DESC
    """
    with db() as connection:
        rows = connection.execute(sql, (business_id,)).fetchall()

    output = io.StringIO()
    writer = csv.writer(output, delimiter=";")
    writer.writerow([
        "Fatura No", "Müşteri", "Düzenleme Tarihi", "Vade Tarihi",
        "Durum", "Toplam Tutar (TL)", "Tahsil Edilen (TL)", "Kalan Bakiye (TL)"
    ])

    status_labels = {
        "unpaid": "Ödenmedi",
        "partially_paid": "Kısmi Ödendi",
        "paid": "Ödendi",
        "cancelled": "İptal Edildi"
    }

    for r in rows:
        rem_cents = max(0, r["total_cents"] - r["paid_cents"])
        total_tl = f"{r['total_cents'] / 100:.2f}".replace(".", ",")
        paid_tl = f"{r['paid_cents'] / 100:.2f}".replace(".", ",")
        rem_tl = f"{rem_cents / 100:.2f}".replace(".", ",")
        st = status_labels.get(r["status"], r["status"])

        writer.writerow([
            csv_text(r["invoice_number"]), csv_text(r["customer_name"]), r["issue_date"], r["due_date"],
            st, total_tl, paid_tl, rem_tl
        ])

    csv_data = "\ufeff" + output.getvalue()
    filename = f"hesap_faturalar_{today_local().isoformat()}.csv"

    return Response(
        csv_data.encode("utf-8"),
        mimetype="text/csv",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Content-Type": "text/csv; charset=utf-8"
        }
    )


@app.get("/api/reports/invoices/<int:invoice_id>/pdf")
@login_required
def export_invoice_pdf(invoice_id):
    if not HAVE_REPORTLAB:
        return jsonify(error="PDF servisi için 'reportlab' kütüphanesi kurulu olmalıdır."), 501

    business_id = session["business_id"]
    with db() as connection:
        biz = connection.execute("SELECT name FROM businesses WHERE id = ?", (business_id,)).fetchone()
        biz_name = biz["name"] if biz else "İşletmem"

        row = connection.execute(f"""
            SELECT 
                i.id, i.customer_id, c.name AS customer_name, c.email AS customer_email,
                i.invoice_number, i.issue_date, i.due_date, i.status, i.created_at,
                {INVOICE_AMOUNTS_SQL},
                COALESCE((SELECT SUM(amount_cents) FROM invoice_payments WHERE invoice_id = i.id), 0) AS paid_cents
            FROM invoices i
            JOIN customers c ON c.id = i.customer_id
            WHERE i.id = ? AND i.business_id = ?
        """, (invoice_id, business_id)).fetchone()

        if row is None:
            return jsonify(error="Fatura bulunamadı."), 404

        items = connection.execute("""
            SELECT id, description, quantity, unit_amount_cents
            FROM invoice_items WHERE invoice_id = ? ORDER BY id ASC
        """, (invoice_id,)).fetchall()

        payments = connection.execute("""
            SELECT id, amount_cents, payment_date, transaction_id, created_at
            FROM invoice_payments WHERE invoice_id = ? ORDER BY payment_date ASC, id ASC
        """, (invoice_id,)).fetchall()

    inv_dict = as_invoice_summary(row)
    pdf_bytes = generate_invoice_pdf(biz_name, inv_dict, items, payments)
    filename = f"fatura_{inv_dict['invoice_number']}.pdf"

    return Response(
        pdf_bytes,
        mimetype="application/pdf",
        headers={"Content-Disposition": attachment_header(filename)}
    )


@app.get("/api/reports/summary/pdf")
@login_required
def export_summary_pdf():
    if not HAVE_REPORTLAB:
        return jsonify(error="PDF servisi için 'reportlab' kütüphanesi kurulu olmalıdır."), 501

    today = today_local()
    year = request.args.get("year", type=int) or today.year
    month = request.args.get("month", type=int) or today.month

    if not (2000 <= year <= 2100) or not (1 <= month <= 12):
        return jsonify(error="Geçersiz dönem parametreleri."), 400

    business_id = session["business_id"]
    month_str = f"{year}-{month:02d}"

    with db() as connection:
        biz = connection.execute("SELECT name FROM businesses WHERE id = ?", (business_id,)).fetchone()
        biz_name = biz["name"] if biz else "İşletmem"

        rows_m = connection.execute("""
            SELECT type, COALESCE(SUM(amount_cents), 0) AS total
            FROM transactions
            WHERE business_id = ? AND transaction_date LIKE ?
            GROUP BY type
        """, (business_id, f"{month_str}-%")).fetchall()

        m_inc = 0
        m_exp = 0
        for r in rows_m:
            if r["type"] == "income":
                m_inc = r["total"]
            elif r["type"] == "expense":
                m_exp = r["total"]

        pending_rows = connection.execute(f"""
            SELECT 
                i.id, i.due_date,
                {INVOICE_AMOUNTS_SQL},
                COALESCE((SELECT SUM(amount_cents) FROM invoice_payments WHERE invoice_id = i.id), 0) AS paid_cents
            FROM invoices i
            WHERE i.business_id = ? AND i.status IN ('unpaid', 'partially_paid')
        """, (business_id,)).fetchall()

        pending_tot = sum(max(0, p["total_cents"] - p["paid_cents"]) for p in pending_rows)

        cat_rows = connection.execute("""
            SELECT c.name AS category, SUM(t.amount_cents) AS total_cents
            FROM transactions t
            JOIN categories c ON c.id = t.category_id
            WHERE t.business_id = ? AND t.type = 'expense' AND t.transaction_date LIKE ?
            GROUP BY c.id
            ORDER BY total_cents DESC
        """, (business_id, f"{month_str}-%")).fetchall()

        categories_breakdown = []
        for cr in cat_rows:
            pct = round((cr["total_cents"] / m_exp * 100), 1) if m_exp > 0 else 0.0
            categories_breakdown.append({
                "category": cr["category"],
                "cents": cr["total_cents"],
                "percentage": pct,
            })

        today_iso = today.isoformat()
        overdue_tot = sum(
            max(0, p["total_cents"] - p["paid_cents"]) for p in pending_rows if p["due_date"] < today_iso
        )

        monthly_series = [
            {"month": f"{i:02d}", "month_name": MONTH_NAMES_TR[i - 1],
             "income_cents": 0, "expense_cents": 0, "net_cents": 0}
            for i in range(1, 13)
        ]
        for yr in connection.execute("""
            SELECT CAST(strftime('%m', transaction_date) AS INTEGER) AS m, type, SUM(amount_cents) AS total
            FROM transactions
            WHERE business_id = ? AND transaction_date LIKE ?
            GROUP BY m, type
        """, (business_id, f"{year}-%")).fetchall():
            if 1 <= yr["m"] <= 12:
                key = "income_cents" if yr["type"] == "income" else "expense_cents"
                monthly_series[yr["m"] - 1][key] = yr["total"]
        for item in monthly_series:
            item["net_cents"] = item["income_cents"] - item["expense_cents"]

        recent_rows = connection.execute("""
            SELECT t.id, t.type, t.amount_cents, t.transaction_date, t.description, c.name AS category
            FROM transactions t JOIN categories c ON c.id = t.category_id
            WHERE t.business_id = ? AND t.transaction_date LIKE ?
            ORDER BY t.transaction_date DESC, t.id DESC LIMIT 5
        """, (business_id, f"{month_str}-%")).fetchall()
        recent_transactions = [as_record(r) for r in recent_rows]

        pending_invoice_rows = connection.execute(f"""
            SELECT i.invoice_number, c.name AS customer_name, i.due_date,
                   {INVOICE_AMOUNTS_SQL},
                   COALESCE((SELECT SUM(amount_cents) FROM invoice_payments WHERE invoice_id = i.id), 0) AS paid_cents
            FROM invoices i JOIN customers c ON c.id = i.customer_id
            WHERE i.business_id = ? AND i.status IN ('unpaid', 'partially_paid')
            ORDER BY i.due_date ASC, i.id ASC LIMIT 5
        """, (business_id,)).fetchall()
        pending_invoices = [{
            "invoice_number": r["invoice_number"],
            "customer_name": r["customer_name"],
            "due_date": r["due_date"],
            "remaining_cents": max(0, r["total_cents"] - r["paid_cents"]),
            "is_overdue": r["due_date"] < today_iso,
        } for r in pending_invoice_rows]

    cards = {
        "income_cents": m_inc,
        "expense_cents": m_exp,
        "net_cents": m_inc - m_exp,
        "pending_receivables_cents": pending_tot,
        "overdue_receivables_cents": overdue_tot,
    }

    pdf_bytes = generate_summary_pdf(
        biz_name, year, month, cards, categories_breakdown,
        monthly_series=monthly_series,
        recent_transactions=recent_transactions,
        pending_invoices=pending_invoices,
    )
    filename = f"mali_ozet_{year}_{month:02d}.pdf"

    return Response(
        pdf_bytes,
        mimetype="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'}
    )


def ensure_database_schema():
    """Upgrade an existing database file in place (no-op for new/up-to-date ones)."""
    if not DB_PATH.exists():
        return
    connection = sqlite3.connect(DB_PATH)
    try:
        migrate_schema(connection)
        connection.commit()
    finally:
        connection.close()


ensure_database_schema()


if __name__ == "__main__":
    # Üretimde (HESAP_HTTPS=1) Werkzeug hata ayıklayıcısı kapalı olmalıdır.
    app.run(host="127.0.0.1", port=5500, debug=os.environ.get("HESAP_HTTPS", "0") != "1")
