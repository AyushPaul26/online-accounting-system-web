"""Settings of the signed-in user's business."""

import re

from flask import Blueprint, jsonify, request, session

from hesap.billing import has_control_characters, validate_billing_details
from hesap.db import db
from hesap.security import admin_required, login_required


bp = Blueprint("business", __name__)


def validate_business(payload):
    if not isinstance(payload, dict):
        raise ValueError("İstek gövdesi geçersiz.")
    name = payload.get("name")
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 100:
        raise ValueError("İşletme adı 1–100 karakter arasında olmalıdır.")
    if has_control_characters(name):
        raise ValueError("İşletme adı satır sonu veya kontrol karakteri içeremez.")
    prefix = payload.get("invoice_prefix", "")  # önbellekteki eski form göndermez; kayıtlı ön ek kalır
    if "invoice_prefix" in payload:
        prefix = prefix.strip(" ") if isinstance(prefix, str) else ""
        if not re.fullmatch("[A-Za-z0-9ÇĞİÖŞÜçğıöşü]{1,10}", prefix):
            raise ValueError("Fatura ön eki 1–10 harf veya rakamdan oluşmalıdır.")
    return name.strip(), *validate_billing_details(payload), prefix


def load_business(connection):
    return dict(connection.execute(
        "SELECT name, address, tax_office, tax_number, invoice_prefix FROM businesses WHERE id = ?", (session["business_id"],)
    ).fetchone())


@bp.get("/api/business")
@login_required
def get_business():
    with db() as connection:
        return jsonify(load_business(connection))


@bp.put("/api/business")
@admin_required
def update_business():
    try:
        details = validate_business(request.get_json(silent=True))
    except ValueError as error:
        return jsonify(error=str(error)), 400
    with db() as connection:
        connection.execute(
            "UPDATE businesses SET name = ?, address = ?, tax_office = ?, tax_number = ?, "
            "invoice_prefix = COALESCE(NULLIF(?, ''), invoice_prefix) WHERE id = ?",
            (*details, session["business_id"]))
        return jsonify(load_business(connection))
