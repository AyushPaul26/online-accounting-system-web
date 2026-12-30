"""Account endpoints: login, registration, password change and recovery code."""

import re
import secrets
import sqlite3

from flask import Blueprint, current_app, jsonify, request, session

from database.init_db import DEMO_PASSWORD, check_password, hash_password
from hesap.db import db
from hesap.security import login_required, rate_limit_auth, start_session


bp = Blueprint("auth", __name__)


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


@bp.post("/api/auth/login")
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
    if current_app.config["HTTPS_MODE"] and password == DEMO_PASSWORD:
        return jsonify(error=DEMO_BLOCKED_MESSAGE), 403
    start_session(user)
    return jsonify(username=user["username"])


@bp.post("/api/auth/register")
@rate_limit_auth
def register():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="İstek gövdesi geçersiz."), 400
    username, password = data.get("username", ""), data.get("password", "")
    if not isinstance(username, str) or not isinstance(password, str):
        return jsonify(error="Kullanıcı adı ve şifre gerekli."), 400
    username = username.strip()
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


@bp.post("/api/auth/password")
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


@bp.post("/api/auth/recovery-code")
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


@bp.post("/api/auth/recover")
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
    if current_app.config["HTTPS_MODE"] and check_password(user["password_hash"], DEMO_PASSWORD):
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


@bp.post("/api/auth/logout")
def logout():
    session.clear()
    return jsonify(ok=True)


@bp.get("/api/auth/me")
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
