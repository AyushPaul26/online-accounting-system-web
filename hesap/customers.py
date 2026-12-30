"""Customer records."""

import re

from flask import Blueprint, jsonify, request, session

from hesap.billing import validate_billing_details
from hesap.db import author_columns, db, search_pattern
from hesap.pagination import load_list, requested_page
from hesap.security import login_required


bp = Blueprint("customers", __name__)

# as_customer bu sütunları bekler.
CUSTOMER_COLUMNS = f"""id, name, email, phone, address, tax_office, tax_number, created_at,
    {author_columns('customers')}"""
CUSTOMER_ORDER = "ORDER BY name COLLATE NOCASE ASC, id ASC"


def as_customer(row):
    return {
        "id": row["id"],
        "name": row["name"],
        "email": row["email"] or "",
        "phone": row["phone"] or "",
        "address": row["address"],
        "tax_office": row["tax_office"],
        "tax_number": row["tax_number"],
        "created_at": row["created_at"],
        "created_by": row["created_by"],
        "updated_by": row["updated_by"],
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
    return name.strip(), cleaned_email, cleaned_phone, *validate_billing_details(payload)


@bp.get("/api/customers")
@login_required
def list_customers():
    try:
        paging = requested_page(request.args)
    except ValueError as error:
        return jsonify(error=str(error)), 400
    source, params = "FROM customers WHERE business_id=?", [session["business_id"]]
    query = request.args.get("q", "").strip()
    if query:
        source += r""" AND (search_key(name) LIKE ? ESCAPE '\'
            OR search_key(email) LIKE ? ESCAPE '\' OR search_key(phone) LIKE ? ESCAPE '\')"""
        params.extend([search_pattern(query)] * 3)
    with db() as connection:
        return jsonify(load_list(connection, CUSTOMER_COLUMNS, source,
                                 CUSTOMER_ORDER, params, as_customer, paging))


@bp.get("/api/customers/options")
@login_required
def list_customer_options():
    """Every customer as id and name, for the select boxes; never paged."""
    with db() as connection:
        rows = connection.execute(
            f"SELECT id, name FROM customers WHERE business_id=? {CUSTOMER_ORDER}", (session["business_id"],)
        ).fetchall()
    return jsonify([{"id": row["id"], "name": row["name"]} for row in rows])


@bp.get("/api/customers/<int:customer_id>")
@login_required
def get_customer(customer_id):
    with db() as connection:
        row = connection.execute(f"""
            SELECT {CUSTOMER_COLUMNS}
            FROM customers WHERE id=? AND business_id=?
        """, (customer_id, session["business_id"])).fetchone()
    if row is None:
        return jsonify(error="Müşteri bulunamadı."), 404
    return jsonify(as_customer(row))


def insert_customer(connection, business_id, details):
    """Store what ``validate_customer`` returned; return the new id."""
    return connection.execute("""
        INSERT INTO customers (business_id, name, email, phone, address, tax_office, tax_number, created_by)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """, (business_id, *details, session["user_id"])).lastrowid


@bp.post("/api/customers")
@login_required
def create_customer():
    try:
        details = validate_customer(request.get_json(silent=True))
        business_id = session["business_id"]
        with db() as connection:
            customer_id = insert_customer(connection, business_id, details)
            row = connection.execute(f"""
                SELECT {CUSTOMER_COLUMNS}
                FROM customers WHERE id=?
            """, (customer_id,)).fetchone()
        return jsonify(as_customer(row)), 201
    except ValueError as error:
        return jsonify(error=str(error)), 400


@bp.put("/api/customers/<int:customer_id>")
@login_required
def update_customer(customer_id):
    try:
        details = validate_customer(request.get_json(silent=True))
        business_id = session["business_id"]
        with db() as connection:
            cursor = connection.execute("""
                UPDATE customers
                SET name=?, email=?, phone=?, address=?, tax_office=?, tax_number=?, updated_by=?
                WHERE id=? AND business_id=?
            """, (*details, session["user_id"], customer_id, business_id))
            if cursor.rowcount == 0:
                return jsonify(error="Müşteri bulunamadı."), 404
            row = connection.execute(f"""
                SELECT {CUSTOMER_COLUMNS}
                FROM customers WHERE id=?
            """, (customer_id,)).fetchone()
        return jsonify(as_customer(row))
    except ValueError as error:
        return jsonify(error=str(error)), 400


@bp.delete("/api/customers/<int:customer_id>")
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
