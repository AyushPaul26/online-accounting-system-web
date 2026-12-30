"""Billing details of the business and its customers, and the copy that every invoice keeps."""

import re
import unicodedata


MAX_ADDRESS_LENGTH = 300
MAX_ADDRESS_LINES = 5
MAX_TAX_OFFICE_LENGTH = 60


def has_control_characters(text):
    return any(unicodedata.category(char) in ("Cc", "Zl", "Zp") for char in text)


def validate_billing_details(payload):
    """Return (address, tax_office, tax_number); a missing field becomes ``""``."""
    def text_of(field, label):
        value = payload.get(field)
        if value is None:
            return ""
        if not isinstance(value, str):
            raise ValueError(f"{label} metin olmalıdır.")
        return value

    address = text_of("address", "Adres").replace("\r\n", "\n")
    if has_control_characters(address.replace("\n", "")):
        raise ValueError("Adres kontrol karakteri içeremez.")
    address = address.strip()
    if len(address) > MAX_ADDRESS_LENGTH:
        raise ValueError(f"Adres en fazla {MAX_ADDRESS_LENGTH} karakter olmalıdır.")
    if address.count("\n") >= MAX_ADDRESS_LINES:
        raise ValueError(f"Adres en fazla {MAX_ADDRESS_LINES} satır olmalıdır.")

    tax_office = text_of("tax_office", "Vergi dairesi")
    if has_control_characters(tax_office):
        raise ValueError("Vergi dairesi satır sonu veya kontrol karakteri içeremez.")
    tax_office = tax_office.strip()
    if len(tax_office) > MAX_TAX_OFFICE_LENGTH:
        raise ValueError(f"Vergi dairesi en fazla {MAX_TAX_OFFICE_LENGTH} karakter olmalıdır.")

    tax_number = "".join(text_of("tax_number", "Vergi veya T.C. kimlik numarası").split())
    if tax_number and not re.fullmatch("[0-9]{10,11}", tax_number):
        raise ValueError("Vergi numarası 10, T.C. kimlik numarası 11 haneli olmalıdır.")
    return address, tax_office, tax_number


SELLER_FIELDS = ("name", "address", "tax_office", "tax_number")
CUSTOMER_FIELDS = ("name", "email", "phone", "address", "tax_office", "tax_number")

# Faturanın güncel taraf bilgileri; sütunların adı ve sırası invoice_parties tablosuyla aynıdır.
_CURRENT_PARTIES_SQL = """
    SELECT i.id AS invoice_id,
           b.name AS seller_name, b.address AS seller_address,
           b.tax_office AS seller_tax_office, b.tax_number AS seller_tax_number,
           c.name AS customer_name, COALESCE(c.email, '') AS customer_email, COALESCE(c.phone, '') AS customer_phone,
           c.address AS customer_address, c.tax_office AS customer_tax_office, c.tax_number AS customer_tax_number
    FROM invoices i
    JOIN businesses b ON b.id = i.business_id
    JOIN customers c ON c.id = i.customer_id
    WHERE i.id = ?
"""


def store_parties(connection, invoice_id):
    """Keep the current details with the invoice; call it in the write that creates or edits the invoice."""
    connection.execute(f"""
        INSERT OR REPLACE INTO invoice_parties (
            invoice_id, seller_name, seller_address, seller_tax_office, seller_tax_number,
            customer_name, customer_email, customer_phone, customer_address, customer_tax_office, customer_tax_number
        ) {_CURRENT_PARTIES_SQL}
    """, (invoice_id,))


def load_parties(connection, invoice_id):
    """The stored seller and customer; invoices from before #56 have none and show the current details."""
    row = (connection.execute("SELECT * FROM invoice_parties WHERE invoice_id = ?", (invoice_id,)).fetchone()
           or connection.execute(_CURRENT_PARTIES_SQL, (invoice_id,)).fetchone())
    return {
        "seller": {field: row[f"seller_{field}"] for field in SELLER_FIELDS},
        "customer": {field: row[f"customer_{field}"] for field in CUSTOMER_FIELDS},
    }
