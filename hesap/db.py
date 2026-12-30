"""SQLite connection, search helpers and the schema upgrade at startup."""

from contextlib import contextmanager
import re
import sqlite3

from database.init_db import migrate_schema
from hesap.config import ROOT


DB_PATH = ROOT / "database" / "hesap.db"
MAX_INTEGER = 2**63 - 1  # SQLite'ın saklayabildiği en büyük tam sayı
MAX_SEARCH_LENGTH = 1000  # aranan alanların hepsinden uzun; SQLite 50.000 bayttan uzun LIKE kalıbında hata verir


def search_key(text):
    """Lowercase text for searching with Turkish letters.

    I, İ, ı and i share one key, so "ışık" finds "IŞIK" and "info" still finds "INFO".
    """
    if text is None:
        return None
    return str(text).replace("İ", "i").replace("ı", "i").lower()


def search_pattern(query):
    """LIKE pattern for a "contains" search; use with ESCAPE '\\'."""
    # LIKE kalıbı U+0000'da biter ve bütün kayıtlarla eşleşirdi; çözülemeyen baytlar da U+FFFD olarak gelir.
    key = search_key(query[:MAX_SEARCH_LENGTH]).replace("\0", "\ufffd")
    return "%" + re.sub(r"([\\%_])", r"\\\1", key) + "%"


def author_columns(table):
    """SELECT expressions for the names of the users who added and last changed a record."""
    return ", ".join(f"(SELECT username FROM users WHERE id = {table}.{column}) AS {column}"
                     for column in ("created_by", "updated_by"))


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
