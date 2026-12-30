"""Income and expense categories."""

import unicodedata

from flask import Blueprint, jsonify, request, session

from hesap.db import db, lock_for_write, search_key
from hesap.security import login_required


bp = Blueprint("categories", __name__)

CATEGORY_TYPES = ("income", "expense")


def load_categories(connection, business_id):
    """Every category of the business: income first, then in the order they were added."""
    rows = connection.execute("""
        SELECT c.id, c.name, c.type, COALESCE(used.total, 0) AS transaction_count
        FROM categories c
        LEFT JOIN (
            SELECT category_id, COUNT(*) AS total FROM transactions WHERE business_id = ? GROUP BY category_id
        ) used ON used.category_id = c.id
        WHERE c.business_id = ?
        ORDER BY c.type = 'income' DESC, c.id
    """, (business_id, business_id)).fetchall()
    return [dict(row) for row in rows]


def find_category(categories, category_id):
    """The category with this id, else None; also safe for numbers that SQLite cannot hold."""
    return next((item for item in categories if item["id"] == category_id), None)


def validate_name(payload):
    if not isinstance(payload, dict):
        raise ValueError("İstek gövdesi geçersiz.")
    name = payload.get("name")
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 40:
        raise ValueError("Kategori adı 1–40 karakter olmalıdır.")
    if any(unicodedata.category(char) in ("Cc", "Zl", "Zp") for char in name):
        raise ValueError("Kategori adı satır sonu veya kontrol karakteri içeremez.")
    return name.strip()


def name_is_taken(categories, kind, name, own_id=None):
    return any(item["type"] == kind and item["id"] != own_id and search_key(item["name"]) == search_key(name)
               for item in categories)


NAME_TAKEN_MESSAGE = "Bu türde aynı adlı bir kategori zaten var."
NOT_FOUND_MESSAGE = "Kategori bulunamadı."


@bp.get("/api/categories")
@login_required
def list_categories():
    kind = request.args.get("type", "").strip()
    if kind and kind not in CATEGORY_TYPES:
        return jsonify(error="Geçersiz kategori türü filtresi."), 400
    with db() as connection:
        categories = load_categories(connection, session["business_id"])
    return jsonify([item for item in categories if not kind or item["type"] == kind])


@bp.post("/api/categories")
@login_required
def create_category():
    payload = request.get_json(silent=True)
    try:
        name = validate_name(payload)
    except ValueError as error:
        return jsonify(error=str(error)), 400
    kind = payload.get("type")
    if kind not in CATEGORY_TYPES:
        return jsonify(error="Kategori türü geçersiz."), 400
    business_id = session["business_id"]
    with db() as connection:
        lock_for_write(connection)
        if name_is_taken(load_categories(connection, business_id), kind, name):
            return jsonify(error=NAME_TAKEN_MESSAGE), 409
        category_id = connection.execute(
            "INSERT INTO categories (business_id, name, type) VALUES (?, ?, ?)", (business_id, name, kind)
        ).lastrowid
    return jsonify(id=category_id, name=name, type=kind, transaction_count=0), 201


@bp.put("/api/categories/<int:category_id>")
@login_required
def rename_category(category_id):
    payload = request.get_json(silent=True)
    try:
        name = validate_name(payload)
    except ValueError as error:
        return jsonify(error=str(error)), 400
    business_id = session["business_id"]
    with db() as connection:
        lock_for_write(connection)
        categories = load_categories(connection, business_id)
        category = find_category(categories, category_id)
        if category is None:
            return jsonify(error=NOT_FOUND_MESSAGE), 404
        if payload.get("type", category["type"]) != category["type"]:
            return jsonify(error="Kategorinin türü değiştirilemez."), 400
        if name_is_taken(categories, category["type"], name, own_id=category_id):
            return jsonify(error=NAME_TAKEN_MESSAGE), 409
        connection.execute(
            "UPDATE categories SET name = ? WHERE id = ? AND business_id = ?", (name, category_id, business_id))
    return jsonify({**category, "name": name})


@bp.delete("/api/categories/<int:category_id>")
@login_required
def delete_category(category_id):
    """Delete a category; its records, also those of invoice payments, move to ``move_to`` first."""
    move_to = request.args.get("move_to", "").strip()
    business_id = session["business_id"]
    with db() as connection:
        lock_for_write(connection)
        categories = load_categories(connection, business_id)
        category = find_category(categories, category_id)
        if category is None:
            return jsonify(error=NOT_FOUND_MESSAGE), 404
        targets = {str(item["id"]): item["id"] for item in categories
                   if item["type"] == category["type"] and item["id"] != category_id}
        if not targets:
            return jsonify(error="Bir türün son kategorisi silinemez."), 409
        if move_to and move_to not in targets:
            return jsonify(error="Kayıtlar aynı türdeki başka bir kategoriye taşınabilir."), 400
        count = category["transaction_count"]
        if count and not move_to:
            return jsonify(
                error=f"Bu kategoride {count} kayıt var. Silmek için kayıtların taşınacağı kategoriyi seçin.",
                transaction_count=count,
            ), 409
        if count:
            connection.execute("""
                UPDATE transactions SET category_id = ?, updated_at = CURRENT_TIMESTAMP, updated_by = ?
                WHERE category_id = ? AND business_id = ?
            """, (targets[move_to], session["user_id"], category_id, business_id))
        connection.execute("DELETE FROM categories WHERE id = ? AND business_id = ?", (category_id, business_id))
    return jsonify(moved=count)
