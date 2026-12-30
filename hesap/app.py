"""Builds the Flask application from the blueprints and the shared handlers."""

import os
import sqlite3

from flask import Flask
from werkzeug.exceptions import HTTPException

from hesap import auth, categories, customers, invoices, pages, reports, summary, transactions
from hesap.config import load_secret_key
from hesap.errors import handle_database_error, handle_http_error, handle_unexpected_error
from hesap.security import apply_security_headers


def create_app(import_name):
    app = Flask(import_name, static_folder=None)
    app.secret_key = load_secret_key()
    app.config.update(
        HTTPS_MODE=os.environ.get("HESAP_HTTPS", "0") == "1",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.environ.get("HESAP_HTTPS", "0") == "1",
    )
    app.after_request(apply_security_headers)
    app.register_error_handler(sqlite3.OperationalError, handle_database_error)
    app.register_error_handler(HTTPException, handle_http_error)
    app.register_error_handler(Exception, handle_unexpected_error)
    for module in (pages, auth, categories, transactions, customers, invoices, summary, reports):
        app.register_blueprint(module.bp)
    return app
