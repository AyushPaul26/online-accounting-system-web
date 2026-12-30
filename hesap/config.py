"""Paths and settings read from the environment and the .env file."""

import os
from pathlib import Path
import re
import secrets


ROOT = Path(__file__).resolve().parent.parent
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


def database_path(environ=None):
    """The database file: HESAP_DB_PATH (env or .env; relative to the project folder) or database/hesap.db."""
    if environ is None:
        load_dotenv()
        environ = os.environ
    return ROOT / (environ.get("HESAP_DB_PATH", "").strip() or "database/hesap.db")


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


def trusted_proxy_count(environ=None):
    """Number of reverse proxies in front of the app (0: ignore X-Forwarded-For)."""
    value = (os.environ if environ is None else environ).get("HESAP_PROXY_COUNT", "").strip() or "0"
    if not re.fullmatch(r"[0-9]{1,2}", value):
        raise RuntimeError("HESAP_PROXY_COUNT 0 veya daha büyük bir tam sayı olmalıdır.")
    return int(value)
