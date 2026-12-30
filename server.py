"""Hesap sunucusunun giriş dosyası: ``python server.py``. Uygulama kodu ``hesap/`` paketindedir."""

import os
import sys
from types import ModuleType

from werkzeug.middleware.proxy_fix import ProxyFix

from hesap.app import create_app
from hesap.config import load_dotenv, trusted_proxy_count
from hesap.db import ensure_database_schema

# Testlerin ve e2e altyapısının ``server.X`` olarak kullandığı adlar (bkz. _ServerModule).
from database.init_db import starter_categories  # noqa: F401
from hesap.auth import check_password, hash_password  # noqa: F401
from hesap.codes import normalize_code as normalize_recovery_code  # noqa: F401
from hesap.config import ROOT, SECRET_KEY_PLACEHOLDER, load_secret_key  # noqa: F401
from hesap.customers import as_customer  # noqa: F401
from hesap.dates import ZoneInfo, ZoneInfoNotFoundError, datetime, load_app_timezone, today_local  # noqa: F401
from hesap.db import DB_PATH, db, sqlite3  # noqa: F401
from hesap.pdf import canvas, fmt_tl, generate_invoice_pdf  # noqa: F401
from hesap.reports import csv_text  # noqa: F401
from hesap.security import (  # noqa: F401
    _AUTH_ATTEMPTS, AUTH_RATE_LIMIT_MAX_ATTEMPTS, AUTH_RATE_LIMIT_MAX_PER_ADDRESS, AUTH_RATE_LIMIT_WINDOW_SECONDS,
    clear_rate_limits, time,
)


class _ServerModule(ModuleType):
    """Pass ``server.X = ...`` on to every hesap module that uses the name X.

    The imports above are copies. Without this, a test that replaces
    ``server.DB_PATH`` would silently keep working on the real database.
    """

    def __setattr__(self, name, value):
        users = [module for key, module in list(sys.modules.items())
                 if key.startswith("hesap.") and name in vars(module)]
        if not users:
            raise AttributeError(f"server.{name} değiştirilemez: hesap paketinde bu adı kullanan modül yok.")
        for module in users:
            setattr(module, name, value)
        super().__setattr__(name, value)


sys.modules[__name__].__class__ = _ServerModule


load_dotenv()
app = create_app(__name__)


def trust_proxies(count):
    """Take the visitor address from the last ``count`` X-Forwarded-For entries."""
    if count:
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=count, x_proto=0, x_host=0)


trust_proxies(trusted_proxy_count())


ensure_database_schema()


if __name__ == "__main__":
    ensure_database_schema(create=True)
    # Üretimde (HESAP_HTTPS=1) Werkzeug hata ayıklayıcısı kapalı olmalıdır.
    app.run(host="127.0.0.1", port=5500, debug=os.environ.get("HESAP_HTTPS", "0") != "1")
