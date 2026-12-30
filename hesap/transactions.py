"""Income and expense records."""

from datetime import date
import re

from flask import Blueprint, jsonify, request, session

from hesap.dates import validate_date, validate_month
from hesap.db import db, lock_for_write, search_pattern
from hesap.pagination import load_list, requested_page
from hesap.security import login_required


bp = Blueprint("transactions", __name__)

LOCKED_TRANSACTION_MESSAGES = {
    "payment": "Bu gelir kaydı bir fatura tahsilatından oluşturuldu. "
               "Değiştirmek veya silmek için ilgili faturanın tahsilat geçmişini kullanın.",
    "refund": "Bu gider kaydı bir fatura iadesinden oluşturuldu. "
              "Değiştirmek veya silmek için ilgili faturanın tahsilat ve iade geçmişini kullanın.",
}

# as_record bu sütunları bekler; liste ve CSV aynı tabloları, filtreyi ve sırayı kullanır.
TRANSACTION_COLUMNS = """t.id, t.type, t.amount_cents, t.transaction_date,
           t.description, c.name AS category, COALESCE(ip.invoice_id, ir.invoice_id) AS invoice_id"""
TRANSACTION_TABLES = """
    FROM transactions t JOIN categories c ON c.id = t.category_id
    LEFT JOIN invoice_payments ip ON ip.transaction_id = t.id
    LEFT JOIN invoice_refunds ir ON ir.transaction_id = t.id
"""
TRANSACTION_ORDER = "ORDER BY t.transaction_date DESC, t.id DESC"


def transaction_filter(args, business_id):
    """Return (WHERE clause, parameters) for the filters in the query string.

    Shared by the transaction list and its CSV export, so both hold the same records.
    Needs ``TRANSACTION_TABLES``. Raises ValueError for an invalid filter.
    """
    def value_of(name):
        return args.get(name, "").strip()

    conditions, params = ["t.business_id = ?"], [business_id]

    kind = value_of("type")
    if kind:
        if kind not in ("income", "expense"):
            raise ValueError("Geçersiz işlem türü filtresi.")
        conditions.append("t.type = ?")
        params.append(kind)

    category = value_of("category_id")
    if category:
        if not re.fullmatch("[0-9]+", category):
            raise ValueError("Geçersiz kategori filtresi.")
        # Dönüşümü SQLite yapar: 64 bite sığmayan sayı hata vermez, hiçbir kategoriyle eşleşmez.
        conditions.append("t.category_id = CAST(? AS INTEGER)")
        params.append(category)

    month = value_of("month")
    if month:
        conditions.append("t.transaction_date LIKE ?")
        params.append(f"{validate_month(month)}%")

    for name, label, operator in (("date_from", "başlangıcı", ">="), ("date_to", "bitişi", "<=")):
        limit = value_of(name)
        if limit:
            conditions.append(f"t.transaction_date {operator} ?")
            params.append(validate_date(limit, f"Tarih aralığının {label} YYYY-AA-GG biçiminde olmalıdır."))

    query = value_of("q")
    if query:
        conditions.append(r"(search_key(t.description) LIKE ? ESCAPE '\' OR search_key(c.name) LIKE ? ESCAPE '\')")
        params.extend([search_pattern(query)] * 2)

    return "WHERE " + " AND ".join(conditions), params


def as_record(row):
    record = {
        "id": row["id"], "type": row["type"], "cents": row["amount_cents"],
        "date": row["transaction_date"], "category": row["category"],
        "description": row["description"],
    }
    if "invoice_id" in row.keys() and row["invoice_id"] is not None:
        record["invoice_id"] = row["invoice_id"]  # bu kayıt bir fatura tahsilatından veya iadesinden doğdu
    return record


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


def insert_transaction(connection, business_id, values):
    """Store what ``validate`` returned; return the new id. Raises ValueError for an unknown category."""
    kind, cents, tx_date, category, description = values
    return connection.execute("""
        INSERT INTO transactions
            (business_id, category_id, type, amount_cents, transaction_date, description)
        VALUES (?, ?, ?, ?, ?, ?)
    """, (business_id, category_id(connection, business_id, kind, category), kind, cents, tx_date, description)).lastrowid


def locked_message(connection, transaction_id, business_id):
    """Why the record cannot be changed here: an invoice payment or refund made it. None when it can."""
    row = connection.execute("""
        SELECT 'payment' FROM invoice_payments WHERE transaction_id = :id AND business_id = :business_id
        UNION ALL
        SELECT 'refund' FROM invoice_refunds WHERE transaction_id = :id AND business_id = :business_id
    """, {"id": transaction_id, "business_id": business_id}).fetchone()
    return LOCKED_TRANSACTION_MESSAGES[row[0]] if row else None


@bp.get("/api/transactions")
@login_required
def list_transactions():
    try:
        where, params = transaction_filter(request.args, session["business_id"])
        paging = requested_page(request.args)
    except ValueError as error:
        return jsonify(error=str(error)), 400
    with db() as connection:
        return jsonify(load_list(connection, TRANSACTION_COLUMNS, f"{TRANSACTION_TABLES} {where}",
                                 TRANSACTION_ORDER, params, as_record, paging))


@bp.post("/api/transactions")
@login_required
def create_transaction():
    try:
        values = validate(request.get_json(silent=True))
        with db() as connection:
            lock_for_write(connection)  # kategori, kayıt yazılana kadar silinemesin
            record_id = insert_transaction(connection, session["business_id"], values)
            row = connection.execute("""
                SELECT t.id, t.type, t.amount_cents, t.transaction_date,
                       t.description, c.name AS category
                FROM transactions t JOIN categories c ON c.id=t.category_id WHERE t.id=?
            """, (record_id,)).fetchone()
        return jsonify(as_record(row)), 201
    except ValueError as error:
        return jsonify(error=str(error)), 400


@bp.put("/api/transactions/<int:transaction_id>")
@login_required
def update_transaction(transaction_id):
    try:
        kind, cents, tx_date, category, description = validate(request.get_json(silent=True))
        with db() as connection:
            lock_for_write(connection)  # kategori, kayıt yazılana kadar silinemesin
            business_id = session["business_id"]
            locked = locked_message(connection, transaction_id, business_id)
            if locked:
                return jsonify(error=locked), 409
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


@bp.delete("/api/transactions/<int:transaction_id>")
@login_required
def delete_transaction(transaction_id):
    with db() as connection:
        locked = locked_message(connection, transaction_id, session["business_id"])
        if locked:
            return jsonify(error=locked), 409
        cursor = connection.execute(
            "DELETE FROM transactions WHERE id=? AND business_id=?", (transaction_id, session["business_id"])
        )
    if cursor.rowcount == 0:
        return jsonify(error="İşlem bulunamadı."), 404
    return "", 204


@bp.post("/api/transactions/import")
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
                insert_transaction(connection, session["business_id"], validate(item))
    except ValueError as error:
        return jsonify(error=str(error)), 400
    return jsonify(imported=len(payload)), 201
