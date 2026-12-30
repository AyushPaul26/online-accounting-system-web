"""Invoices, their lines and their payments."""

from datetime import date
import unicodedata

from flask import Blueprint, jsonify, request, session

from hesap.dates import today_local
from hesap.db import db, lock_for_write, search_pattern
from hesap.security import login_required


bp = Blueprint("invoices", __name__)

ALLOWED_VAT_RATES = (0, 1, 10, 20)
MAX_INVOICE_SUBTOTAL_CENTS = 9_999_999_999_999

# Fatura tutarları tek yerden hesaplanır: ara toplam + KDV (yarım yukarı yuvarlama, tam sayı kuruş).
_SUBTOTAL_SQL = "COALESCE((SELECT SUM(quantity * unit_amount_cents) FROM invoice_items WHERE invoice_id = i.id), 0)"
INVOICE_AMOUNTS_SQL = (
    f"i.vat_rate AS vat_rate, {_SUBTOTAL_SQL} AS subtotal_cents, "
    f"{_SUBTOTAL_SQL} + ({_SUBTOTAL_SQL} * i.vat_rate + 50) / 100 AS total_cents"
)


def as_invoice_summary(row):
    total_cents = row["total_cents"] or 0
    paid_cents = row["paid_cents"] or 0
    subtotal_cents = row["subtotal_cents"] if "subtotal_cents" in row.keys() else total_cents
    vat_rate = row["vat_rate"] if "vat_rate" in row.keys() else 0
    remaining_cents = max(0, total_cents - paid_cents)
    today_str = today_local().isoformat()
    is_overdue = (row["due_date"] < today_str) and (row["status"] in ("unpaid", "partially_paid"))
    return {
        "id": row["id"],
        "customer_id": row["customer_id"],
        "customer_name": row["customer_name"],
        "customer_email": row["customer_email"] or "",
        "invoice_number": row["invoice_number"],
        "issue_date": row["issue_date"],
        "due_date": row["due_date"],
        "status": row["status"],
        "subtotal_cents": subtotal_cents,
        "vat_rate": vat_rate,
        "vat_cents": total_cents - subtotal_cents,
        "total_cents": total_cents,
        "paid_cents": paid_cents,
        "remaining_cents": remaining_cents,
        "is_overdue": is_overdue,
        "created_at": row["created_at"],
    }


def as_invoice_detail(row, items, payments):
    summary = as_invoice_summary(row)
    summary["items"] = [
        {
            "id": it["id"],
            "description": it["description"],
            "quantity": it["quantity"],
            "unit_amount_cents": it["unit_amount_cents"],
            "total_cents": it["quantity"] * it["unit_amount_cents"],
        }
        for it in items
    ]
    summary["payments"] = [
        {
            "id": p["id"],
            "amount_cents": p["amount_cents"],
            "payment_date": p["payment_date"],
            "transaction_id": p["transaction_id"],
            "created_at": p["created_at"],
        }
        for p in payments
    ]
    return summary


def validate_invoice(payload):
    if not isinstance(payload, dict):
        raise ValueError("İstek gövdesi geçersiz.")
    customer_id = payload.get("customer_id")
    invoice_number = payload.get("invoice_number")
    issue_date = payload.get("issue_date")
    due_date = payload.get("due_date")
    items = payload.get("items")
    vat_rate = payload.get("vat_rate", 0)

    if type(customer_id) is not int or customer_id <= 0:
        raise ValueError("Geçerli bir müşteri seçilmelidir.")
    if not isinstance(invoice_number, str) or not invoice_number.strip() or len(invoice_number.strip()) > 50:
        raise ValueError("Fatura numarası 1–50 karakter arasında olmalıdır.")
    if any(unicodedata.category(char) in ("Cc", "Cs", "Zl", "Zp") for char in invoice_number):
        raise ValueError("Fatura numarası satır sonu veya kontrol karakteri içeremez.")

    try:
        if not isinstance(issue_date, str) or date.fromisoformat(issue_date).isoformat() != issue_date:
            raise ValueError
    except ValueError:
        raise ValueError("Düzenleme tarihi YYYY-AA-GG biçiminde olmalıdır.") from None

    try:
        if not isinstance(due_date, str) or date.fromisoformat(due_date).isoformat() != due_date:
            raise ValueError
    except ValueError:
        raise ValueError("Vade tarihi YYYY-AA-GG biçiminde olmalıdır.") from None

    if issue_date > due_date:
        raise ValueError("Vade tarihi düzenleme tarihinden önce olamaz.")

    if type(vat_rate) is not int or vat_rate not in ALLOWED_VAT_RATES:
        raise ValueError("KDV oranı %0, %1, %10 veya %20 olmalıdır.")

    if not isinstance(items, list) or len(items) == 0:
        raise ValueError("Faturada en az 1 kalem bulunmalıdır.")

    cleaned_items = []
    for idx, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"{idx}. kalem verisi geçersiz.")
        desc = item.get("description")
        qty = item.get("quantity", 1)
        unit_cents = item.get("unit_amount_cents")

        if not isinstance(desc, str) or not desc.strip() or len(desc.strip()) > 200:
            raise ValueError(f"{idx}. kalemin açıklaması 1–200 karakter olmalıdır.")
        if type(qty) is not int or qty <= 0 or qty > 100_000:
            raise ValueError(f"{idx}. kalemin miktarı 1 veya daha büyük bir tam sayı olmalıdır.")
        if type(unit_cents) is not int or unit_cents <= 0 or unit_cents > 99_999_999_999:
            raise ValueError(f"{idx}. kalemin birim fiyatı pozitif kuruş tutarı olmalıdır.")

        cleaned_items.append({
            "description": desc.strip(),
            "quantity": qty,
            "unit_amount_cents": unit_cents,
        })

    if sum(it["quantity"] * it["unit_amount_cents"] for it in cleaned_items) > MAX_INVOICE_SUBTOTAL_CENTS:
        raise ValueError("Fatura ara toplamı izin verilen üst sınırı aşıyor.")

    return customer_id, invoice_number.strip(), issue_date, due_date, cleaned_items, vat_rate


@bp.get("/api/invoices")
@login_required
def list_invoices():
    status = request.args.get("status", "").strip()
    customer_id = request.args.get("customer_id", type=int)
    month = request.args.get("month", "").strip()
    query = request.args.get("q", "").strip()
    business_id = session["business_id"]

    sql = f"""
        SELECT 
            i.id, i.customer_id, c.name AS customer_name, c.email AS customer_email,
            i.invoice_number, i.issue_date, i.due_date, i.status, i.created_at,
            {INVOICE_AMOUNTS_SQL},
            COALESCE((SELECT SUM(amount_cents) FROM invoice_payments WHERE invoice_id = i.id), 0) AS paid_cents
        FROM invoices i
        JOIN customers c ON c.id = i.customer_id
        WHERE i.business_id = ?
    """
    params = [business_id]
    if status and status not in ("unpaid", "partially_paid", "paid", "cancelled", "overdue"):
        return jsonify(error="Geçersiz durum filtresi."), 400
    if status == "overdue":
        # Gecikmiş = ödenmemiş/kısmi ödenmiş ve vadesi geçmiş (arayüzdeki is_overdue ile aynı kural)
        sql += " AND i.status IN ('unpaid', 'partially_paid') AND i.due_date < ?"
        params.append(today_local().isoformat())
    elif status:
        sql += " AND i.status = ?"
        params.append(status)
    if customer_id:
        sql += " AND i.customer_id = ?"
        params.append(customer_id)
    if month:
        sql += " AND i.issue_date LIKE ?"
        params.append(f"{month}%")
    if query:
        sql += r" AND (search_key(i.invoice_number) LIKE ? ESCAPE '\' OR search_key(c.name) LIKE ? ESCAPE '\')"
        params.extend([search_pattern(query)] * 2)

    sql += " ORDER BY i.issue_date DESC, i.id DESC"

    with db() as connection:
        rows = connection.execute(sql, params).fetchall()
    return jsonify([as_invoice_summary(r) for r in rows])


@bp.get("/api/invoices/<int:invoice_id>")
@login_required
def get_invoice(invoice_id):
    business_id = session["business_id"]
    with db() as connection:
        row = connection.execute(f"""
            SELECT 
                i.id, i.customer_id, c.name AS customer_name, c.email AS customer_email,
                i.invoice_number, i.issue_date, i.due_date, i.status, i.created_at,
                {INVOICE_AMOUNTS_SQL},
                COALESCE((SELECT SUM(amount_cents) FROM invoice_payments WHERE invoice_id = i.id), 0) AS paid_cents
            FROM invoices i
            JOIN customers c ON c.id = i.customer_id
            WHERE i.id = ? AND i.business_id = ?
        """, (invoice_id, business_id)).fetchone()

        if row is None:
            return jsonify(error="Fatura bulunamadı."), 404

        items = connection.execute("""
            SELECT id, description, quantity, unit_amount_cents
            FROM invoice_items WHERE invoice_id = ? ORDER BY id ASC
        """, (invoice_id,)).fetchall()

        payments = connection.execute("""
            SELECT id, amount_cents, payment_date, transaction_id, created_at
            FROM invoice_payments WHERE invoice_id = ? ORDER BY payment_date ASC, id ASC
        """, (invoice_id,)).fetchall()

    return jsonify(as_invoice_detail(row, items, payments))


@bp.post("/api/invoices")
@login_required
def create_invoice():
    try:
        customer_id, inv_num, issue_date, due_date, items, vat_rate = validate_invoice(request.get_json(silent=True))
        business_id = session["business_id"]
        with db() as connection:
            lock_for_write(connection)
            # 1. Müşteri bu işletmeye mi ait?
            customer = connection.execute("""
                SELECT id, name, email FROM customers WHERE id = ? AND business_id = ?
            """, (customer_id, business_id)).fetchone()
            if customer is None:
                return jsonify(error="Seçilen müşteri bulunamadı."), 404

            # 2. Fatura numarası benzersiz mi?
            existing = connection.execute("""
                SELECT 1 FROM invoices WHERE business_id = ? AND invoice_number = ? LIMIT 1
            """, (business_id, inv_num)).fetchone()
            if existing:
                return jsonify(error=f"'{inv_num}' numaralı fatura zaten mevcut."), 409

            # 3. Fatura ve kalemlerini transaction içinde kaydet
            cursor = connection.execute("""
                INSERT INTO invoices (business_id, customer_id, invoice_number, issue_date, due_date, status, vat_rate)
                VALUES (?, ?, ?, ?, ?, 'unpaid', ?)
            """, (business_id, customer_id, inv_num, issue_date, due_date, vat_rate))
            invoice_id = cursor.lastrowid

            connection.executemany("""
                INSERT INTO invoice_items (invoice_id, description, quantity, unit_amount_cents)
                VALUES (?, ?, ?, ?)
            """, [(invoice_id, it["description"], it["quantity"], it["unit_amount_cents"]) for it in items])

            row = connection.execute(f"""
                SELECT 
                    i.id, i.customer_id, c.name AS customer_name, c.email AS customer_email,
                    i.invoice_number, i.issue_date, i.due_date, i.status, i.created_at,
                    {INVOICE_AMOUNTS_SQL},
                    0 AS paid_cents
                FROM invoices i
                JOIN customers c ON c.id = i.customer_id
                WHERE i.id = ?
            """, (invoice_id,)).fetchone()

            saved_items = connection.execute("""
                SELECT id, description, quantity, unit_amount_cents
                FROM invoice_items WHERE invoice_id = ? ORDER BY id ASC
            """, (invoice_id,)).fetchall()

        return jsonify(as_invoice_detail(row, saved_items, [])), 201
    except ValueError as error:
        return jsonify(error=str(error)), 400


@bp.put("/api/invoices/<int:invoice_id>")
@login_required
def update_invoice(invoice_id):
    try:
        customer_id, inv_num, issue_date, due_date, items, vat_rate = validate_invoice(request.get_json(silent=True))
        business_id = session["business_id"]
        with db() as connection:
            lock_for_write(connection)
            invoice = connection.execute("""
                SELECT status FROM invoices WHERE id = ? AND business_id = ?
            """, (invoice_id, business_id)).fetchone()
            if invoice is None:
                return jsonify(error="Fatura bulunamadı."), 404
            if invoice["status"] == "cancelled":
                return jsonify(error="İptal edilmiş faturalar güncellenemez."), 400

            # Tahsilat yapılmış faturanın kalemleri değiştirilemez (muhasebe tutarlılığı)
            payment_count = connection.execute("""
                SELECT COUNT(*) AS cnt FROM invoice_payments WHERE invoice_id = ?
            """, (invoice_id,)).fetchone()["cnt"]
            if payment_count > 0:
                return jsonify(error="Tahsilat yapılmış faturanın kalemleri değiştirilemez."), 400

            # Müşteri kontrolü
            cust = connection.execute("""
                SELECT 1 FROM customers WHERE id = ? AND business_id = ?
            """, (customer_id, business_id)).fetchone()
            if not cust:
                return jsonify(error="Seçilen müşteri bulunamadı."), 404

            # Fatura no çakışması
            dup = connection.execute("""
                SELECT 1 FROM invoices WHERE business_id = ? AND invoice_number = ? AND id != ? LIMIT 1
            """, (business_id, inv_num, invoice_id)).fetchone()
            if dup:
                return jsonify(error=f"'{inv_num}' numaralı başka bir fatura mevcut."), 409

            # Güncelle
            connection.execute("""
                UPDATE invoices 
                SET customer_id = ?, invoice_number = ?, issue_date = ?, due_date = ?, vat_rate = ?
                WHERE id = ? AND business_id = ?
            """, (customer_id, inv_num, issue_date, due_date, vat_rate, invoice_id, business_id))

            # Kalemleri güncelle
            connection.execute("DELETE FROM invoice_items WHERE invoice_id = ?", (invoice_id,))
            connection.executemany("""
                INSERT INTO invoice_items (invoice_id, description, quantity, unit_amount_cents)
                VALUES (?, ?, ?, ?)
            """, [(invoice_id, it["description"], it["quantity"], it["unit_amount_cents"]) for it in items])

            row = connection.execute(f"""
                SELECT 
                    i.id, i.customer_id, c.name AS customer_name, c.email AS customer_email,
                    i.invoice_number, i.issue_date, i.due_date, i.status, i.created_at,
                    {INVOICE_AMOUNTS_SQL},
                    0 AS paid_cents
                FROM invoices i
                JOIN customers c ON c.id = i.customer_id
                WHERE i.id = ?
            """, (invoice_id,)).fetchone()

            saved_items = connection.execute("""
                SELECT id, description, quantity, unit_amount_cents
                FROM invoice_items WHERE invoice_id = ? ORDER BY id ASC
            """, (invoice_id,)).fetchall()

        return jsonify(as_invoice_detail(row, saved_items, []))
    except ValueError as error:
        return jsonify(error=str(error)), 400


@bp.post("/api/invoices/<int:invoice_id>/cancel")
@login_required
def cancel_invoice(invoice_id):
    business_id = session["business_id"]
    with db() as connection:
        lock_for_write(connection)
        invoice = connection.execute("""
            SELECT status FROM invoices WHERE id = ? AND business_id = ?
        """, (invoice_id, business_id)).fetchone()
        if invoice is None:
            return jsonify(error="Fatura bulunamadı."), 404
        if invoice["status"] == "cancelled":
            return jsonify(error="Fatura zaten iptal edilmiş."), 400

        has_payments = connection.execute("""
            SELECT 1 FROM invoice_payments WHERE invoice_id = ? LIMIT 1
        """, (invoice_id,)).fetchone()
        if has_payments:
            return jsonify(error="Üzerinde tahsilat bulunan fatura iptal edilemez."), 409

        connection.execute("""
            UPDATE invoices SET status = 'cancelled' WHERE id = ? AND business_id = ?
        """, (invoice_id, business_id))
    return jsonify(id=invoice_id, status="cancelled", message="Fatura iptal edildi.")


@bp.delete("/api/invoices/<int:invoice_id>")
@login_required
def delete_invoice(invoice_id):
    business_id = session["business_id"]
    with db() as connection:
        lock_for_write(connection)
        has_payments = connection.execute("""
            SELECT 1 FROM invoice_payments WHERE invoice_id = ? LIMIT 1
        """, (invoice_id,)).fetchone()
        if has_payments:
            return jsonify(error="Üzerinde tahsilat bulunan fatura silinemez."), 409

        cursor = connection.execute("""
            DELETE FROM invoices WHERE id = ? AND business_id = ?
        """, (invoice_id, business_id))
        if cursor.rowcount == 0:
            return jsonify(error="Fatura bulunamadı."), 404
    return "", 204


@bp.post("/api/invoices/<int:invoice_id>/payments")
@login_required
def create_invoice_payment(invoice_id):
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error="İstek gövdesi geçersiz."), 400
    amount_cents = payload.get("amount_cents")
    payment_date = payload.get("payment_date")

    if type(amount_cents) is not int or amount_cents <= 0:
        return jsonify(error="Tahsilat tutarı pozitif tam sayı (kuruş) olmalıdır."), 400

    try:
        if not isinstance(payment_date, str) or date.fromisoformat(payment_date).isoformat() != payment_date:
            raise ValueError
    except (ValueError, TypeError):
        return jsonify(error="Tahsilat tarihi YYYY-AA-GG biçiminde olmalıdır."), 400
    if payment_date > today_local().isoformat():
        return jsonify(error="Tahsilat tarihi bugünden ileri olamaz."), 400

    business_id = session["business_id"]
    with db() as connection:
        lock_for_write(connection)
        inv = connection.execute(f"""
            SELECT i.id, i.customer_id, i.invoice_number, i.issue_date, i.status, c.name AS customer_name,
                   {INVOICE_AMOUNTS_SQL},
                   COALESCE((SELECT SUM(amount_cents) FROM invoice_payments WHERE invoice_id = i.id), 0) AS paid_cents
            FROM invoices i
            JOIN customers c ON c.id = i.customer_id
            WHERE i.id = ? AND i.business_id = ?
        """, (invoice_id, business_id)).fetchone()

        if inv is None:
            return jsonify(error="Fatura bulunamadı."), 404
        if inv["status"] == "cancelled":
            return jsonify(error="İptal edilmiş faturaya tahsilat eklenemez."), 400
        if inv["status"] == "paid":
            return jsonify(error="Bu fatura zaten tamamen ödenmiş."), 400
        if payment_date < inv["issue_date"]:
            return jsonify(error="Tahsilat tarihi fatura tarihinden önce olamaz."), 400

        remaining = inv["total_cents"] - inv["paid_cents"]
        if amount_cents > remaining:
            return jsonify(error=f"Tahsilat tutarı kalan bakiyeden (₺{remaining/100:.2f}) fazla olamaz."), 400

        # Varsayılan gelir kategorisini bul
        cat = connection.execute("""
            SELECT id FROM categories WHERE business_id = ? AND type = 'income' AND name = 'Hizmet geliri'
        """, (business_id,)).fetchone()
        if not cat:
            cat = connection.execute("""
                SELECT id FROM categories WHERE business_id = ? AND type = 'income' LIMIT 1
            """, (business_id,)).fetchone()

        tx_desc = f"Tahsilat: #{inv['invoice_number']} - {inv['customer_name']}"
        tx_cursor = connection.execute("""
            INSERT INTO transactions (business_id, category_id, type, amount_cents, transaction_date, description)
            VALUES (?, ?, 'income', ?, ?, ?)
        """, (business_id, cat["id"], amount_cents, payment_date, tx_desc))
        transaction_id = tx_cursor.lastrowid

        p_cursor = connection.execute("""
            INSERT INTO invoice_payments (business_id, invoice_id, amount_cents, payment_date, transaction_id)
            VALUES (?, ?, ?, ?, ?)
        """, (business_id, invoice_id, amount_cents, payment_date, transaction_id))
        payment_id = p_cursor.lastrowid

        new_paid_total = inv["paid_cents"] + amount_cents
        new_status = "paid" if new_paid_total >= inv["total_cents"] else "partially_paid"
        connection.execute("""
            UPDATE invoices SET status = ? WHERE id = ?
        """, (new_status, invoice_id))

    return jsonify({
        "payment_id": payment_id,
        "invoice_id": invoice_id,
        "amount_cents": amount_cents,
        "payment_date": payment_date,
        "transaction_id": transaction_id,
        "invoice_status": new_status,
        "message": "Tahsilat kaydedildi ve mali hareketlere gelir olarak işlendi."
    }), 201


@bp.delete("/api/invoices/<int:invoice_id>/payments/<int:payment_id>")
@login_required
def delete_invoice_payment(invoice_id, payment_id):
    """Undo a payment: removes it, the income record it created, and fixes the invoice status."""
    business_id = session["business_id"]
    with db() as connection:
        lock_for_write(connection)
        payment = connection.execute("""
            SELECT id, transaction_id FROM invoice_payments
            WHERE id = ? AND invoice_id = ? AND business_id = ?
        """, (payment_id, invoice_id, business_id)).fetchone()
        if payment is None:
            return jsonify(error="Tahsilat kaydı bulunamadı."), 404

        connection.execute("DELETE FROM invoice_payments WHERE id = ?", (payment_id,))
        if payment["transaction_id"] is not None:
            connection.execute(
                "DELETE FROM transactions WHERE id = ? AND business_id = ?",
                (payment["transaction_id"], business_id),
            )

        inv = connection.execute(f"""
            SELECT i.status, {INVOICE_AMOUNTS_SQL},
                   COALESCE((SELECT SUM(amount_cents) FROM invoice_payments WHERE invoice_id = i.id), 0) AS paid_cents
            FROM invoices i WHERE i.id = ? AND i.business_id = ?
        """, (invoice_id, business_id)).fetchone()
        if inv["status"] == "cancelled":
            new_status = "cancelled"
        elif inv["paid_cents"] >= inv["total_cents"] and inv["total_cents"] > 0:
            new_status = "paid"
        elif inv["paid_cents"] > 0:
            new_status = "partially_paid"
        else:
            new_status = "unpaid"
        connection.execute("UPDATE invoices SET status = ? WHERE id = ?", (new_status, invoice_id))

    return jsonify({
        "invoice_id": invoice_id,
        "invoice_status": new_status,
        "message": "Tahsilat silindi; ilgili gelir kaydı da kaldırıldı.",
    })
