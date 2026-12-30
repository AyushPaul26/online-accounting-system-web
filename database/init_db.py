"""Create the local SQLite database schema (no accounts or records)."""

import re
import sqlite3
import hashlib
import secrets
from pathlib import Path


HERE = Path(__file__).resolve().parent
DB_PATH = HERE / "hesap.db"
SCHEMA_PATH = HERE / "schema.sql"

# Herkesin bildiği demo hesabı: yalnızca seed_demo.py oluşturur, HESAP_HTTPS=1 iken giriş yapamaz.
DEMO_USERNAME = "user"
DEMO_PASSWORD = "user"

# Yeni işletmenin ilk kategorileri; kullanıcı sonradan değiştirebilir (hesap/categories.py).
STARTER_CATEGORIES = [
    ("Hizmet geliri", "income"),
    ("Ürün satışı", "income"),
    ("Diğer gelirler", "income"),
    ("Kira", "expense"),
    ("Faturalar", "expense"),
    ("Ulaşım", "expense"),
    ("Ekipman", "expense"),
    ("Personel", "expense"),
    ("Diğer giderler", "expense"),
]


def starter_categories(connection: sqlite3.Connection, business_id: int) -> None:
    """Add the starter categories that the business does not have."""
    connection.executemany(
        "INSERT OR IGNORE INTO categories (business_id, name, type) VALUES (?, ?, ?)",
        [(business_id, name, kind) for name, kind in STARTER_CATEGORIES],
    )


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 260_000).hex()
    return f"pbkdf2_sha256$260000${salt}${digest}"


def check_password(password_hash: str, password: str) -> bool:
    try:
        algorithm, rounds, salt, expected = password_hash.split("$", 3)
        if algorithm != "pbkdf2_sha256":
            return False
        actual = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), int(rounds)).hex()
        return secrets.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


_LEGACY_VAT_ITEM = re.compile(r"^KDV \(%(1|10|20)\)$")


def _add_session_keys(connection: sqlite3.Connection) -> None:
    """Give every user a random key that ties session cookies to that exact user."""
    columns = {row[1] for row in connection.execute("PRAGMA table_info(users)")}
    if not columns:
        return
    if "session_key" not in columns:
        # ALTER TABLE rastgele bir varsayılana izin vermez; değerler aşağıda doldurulur.
        connection.execute("ALTER TABLE users ADD COLUMN session_key TEXT NOT NULL DEFAULT ''")
    connection.execute("UPDATE users SET session_key = lower(hex(randomblob(16))) WHERE session_key = ''")


def _add_recovery_codes(connection: sqlite3.Connection) -> None:
    """Add the empty recovery code column; existing users create a code themselves."""
    columns = {row[1] for row in connection.execute("PRAGMA table_info(users)")}
    if columns and "recovery_code_hash" not in columns:
        connection.execute("ALTER TABLE users ADD COLUMN recovery_code_hash TEXT")


def _add_invoice_item_index(connection: sqlite3.Connection) -> None:
    """Without this index every invoice total scans the lines of all invoices."""
    if connection.execute("PRAGMA table_info(invoice_items)").fetchone():
        connection.execute("CREATE INDEX IF NOT EXISTS idx_invoice_items_invoice ON invoice_items (invoice_id)")


def _add_billing_details(connection: sqlite3.Connection) -> None:
    """Add empty address and tax fields, and the table with the parties of each new invoice."""
    for table in ("businesses", "customers"):
        columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
        for column in ("address", "tax_office", "tax_number"):
            if columns and column not in columns:
                connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
    if connection.execute("PRAGMA table_info(invoices)").fetchone():
        connection.execute("""
            CREATE TABLE IF NOT EXISTS invoice_parties (
                invoice_id INTEGER PRIMARY KEY REFERENCES invoices(id) ON DELETE CASCADE,
                seller_name TEXT NOT NULL,
                seller_address TEXT NOT NULL,
                seller_tax_office TEXT NOT NULL,
                seller_tax_number TEXT NOT NULL,
                customer_name TEXT NOT NULL,
                customer_email TEXT NOT NULL,
                customer_phone TEXT NOT NULL,
                customer_address TEXT NOT NULL,
                customer_tax_office TEXT NOT NULL,
                customer_tax_number TEXT NOT NULL
            )
        """)


def migrate_schema(connection: sqlite3.Connection) -> None:
    """Bring an older database up to date (idempotent).

    v6: address and tax fields of businesses and customers, and ``invoice_parties``.
    Existing invoices get no row there; they keep showing the current details.

    v5: index on ``invoice_items.invoice_id``; no record changes.

    v4: ``users.recovery_code_hash`` (NULL until the user creates a code).

    v3: ``users.session_key`` (see ``_add_session_keys``).

    v2: ``invoices.vat_rate``. Earlier versions stored VAT as an invoice line
    named ``KDV (%20)``; those lines are converted to the new column, but only
    when the amount matches exactly, so invoice totals never change.
    """
    _add_session_keys(connection)
    _add_recovery_codes(connection)
    _add_invoice_item_index(connection)
    _add_billing_details(connection)
    columns = {row[1] for row in connection.execute("PRAGMA table_info(invoices)")}
    if not columns or "vat_rate" in columns:
        return
    connection.execute(
        "ALTER TABLE invoices ADD COLUMN vat_rate INTEGER NOT NULL DEFAULT 0 "
        "CHECK (vat_rate IN (0, 1, 10, 20))"
    )
    candidates = connection.execute(
        "SELECT DISTINCT invoice_id FROM invoice_items WHERE description LIKE 'KDV (%)'"
    ).fetchall()
    for (invoice_id,) in candidates:
        items = connection.execute(
            "SELECT id, description, quantity, unit_amount_cents FROM invoice_items "
            "WHERE invoice_id = ? ORDER BY id",
            (invoice_id,),
        ).fetchall()
        vat_items = [it for it in items if _LEGACY_VAT_ITEM.match(it[1]) and it[2] == 1]
        if len(vat_items) != 1:
            continue
        vat_item = vat_items[0]
        rate = int(_LEGACY_VAT_ITEM.match(vat_item[1]).group(1))
        subtotal = sum(it[2] * it[3] for it in items if it[0] != vat_item[0])
        if subtotal <= 0 or (subtotal * rate + 50) // 100 != vat_item[3]:
            continue
        connection.execute("UPDATE invoices SET vat_rate = ? WHERE id = ?", (rate, invoice_id))
        connection.execute("DELETE FROM invoice_items WHERE id = ?", (vat_item[0],))


def initialize() -> None:
    """Create or upgrade the schema; existing accounts and records are kept."""
    connection = sqlite3.connect(DB_PATH)
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
        migrate_schema(connection)
        connection.commit()
    finally:
        connection.close()
    print(f"Veritabanı hazır: {DB_PATH}")


if __name__ == "__main__":
    initialize()
