"""Health check for the process manager, the proxy or an uptime monitor; needs no account."""

import sqlite3

from flask import Blueprint, jsonify

from hesap.db import DB_PATH, db


bp = Blueprint("health", __name__)


@bp.get("/healthz")
def health():
    try:
        if not DB_PATH.exists():  # bağlanmak boş bir dosya oluştururdu
            raise sqlite3.OperationalError("no database file")
        with db() as connection:
            connection.execute("SELECT 1 FROM businesses LIMIT 1")
    except sqlite3.DatabaseError:
        return jsonify(error="Veritabanına ulaşılamıyor."), 503
    return jsonify(status="ok")
