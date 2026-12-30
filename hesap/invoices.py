"""Invoices, their lines and their payments."""

from datetime import date
import re
import unicodedata

from flask import Blueprint, jsonify, request, session

from hesap.billing import load_parties, store_parties
from hesap.dates import today_local, validate_month
from hesap.db import MAX_INTEGER, db, lock_for_write, search_pattern
from hesap.pagination import load_list, requested_page
from hesap.security import login_required


bp = Blueprint("invoices", __name__)

ALLOWED_VAT_RATES = (0, 1, 10, 20)
MAX_INVOICE_SUBTOTAL_CENTS = 9_999_999_999_999
# Miktar binde bir ölçeğinde tam sayıdır: 1500 = 1,5.
MAX_QUANTITY_MILLI = 100_000_000
# Aynı liste schema.sql, init_db.py ve app.js içinde de vardır.
QUANTITY_UNITS = ("adet", "saat", "gün", "ay", "kg", "gram", "litre", "metre", "m²", "paket")

# Fatura tutarları tek yerden hesaplanır. Önce her kalem tam kuruşa yarım yukarı yuvarlanır (tam ve küsurlu
# miktar ayrı çarpılır; büyük tutarlar bin katına çıkıp 64 biti aşmaz). Aynı orandaki kalemler toplanır, KDV her oran için bir kez
# yarım yukarı yuvarlanır (tam sayı kuruş); döküm de toplam da bu iki parçayı kullanır.
_LINE_SQL = "(quantity_milli / 1000 * unit_amount_cents + (quantity_milli % 1000 * unit_amount_cents + 500) / 1000)"
_SUBTOTAL_SQL = f"SUM({_LINE_SQL})"
_VAT_SQL = f"({_SUBTOTAL_SQL} * vat_rate + 50) / 100"
INVOICE_AMOUNTS_SQL = f"""
    COALESCE((SELECT {_SUBTOTAL_SQL} FROM invoice_items WHERE invoice_id = i.id), 0) AS subtotal_cents,
    COALESCE((SELECT SUM(with_vat) FROM (
        SELECT {_SUBTOTAL_SQL} + {_VAT_SQL} AS with_vat FROM invoice_items WHERE invoice_id = i.id GROUP BY vat_rate
    )), 0) AS total_cents"""
_VAT_BREAKDOWN_SELECT = f"""
    SELECT vat_rate, {_SUBTOTAL_SQL} AS subtotal_cents, {_VAT_SQL} AS vat_cents
    FROM invoice_items WHERE invoice_id = ? GROUP BY vat_rate ORDER BY vat_rate
"""
INVOICE_BALANCE_SQL = (
    f"{INVOICE_AMOUNTS_SQL}, "
    "COALESCE((SELECT SUM(amount_cents) FROM invoice_payments WHERE invoice_id = i.id), 0) AS paid_cents"
)
# as_invoice_summary bu sorgunun satırlarını bekler; WHERE ve sıralama kullanan yerde eklenir.
INVOICE_COLUMNS = f"""i.id, i.customer_id, c.name AS customer_name, c.email AS customer_email,
           i.invoice_number, i.issue_date, i.due_date, i.status, i.created_at, {INVOICE_BALANCE_SQL}"""
INVOICE_TABLES = """
    FROM invoices i
    JOIN customers c ON c.id = i.customer_id
"""
INVOICE_SELECT = f"SELECT {INVOICE_COLUMNS} {INVOICE_TABLES}"
INVOICE_ORDER = "ORDER BY i.issue_date DESC, i.id DESC"
INVOICE_STATUS_FILTERS = ("unpaid", "partially_paid", "paid", "cancelled", "overdue")


def invoice_filter(args, business_id):
    """Return (WHERE clause, parameters) for the filters in the query string.

    Shared by the invoice list and its CSV export, so both hold the same invoices.
    Needs the tables ``invoices i`` and ``customers c``. Raises ValueError for an invalid filter.
    """
    def value_of(name):
        return args.get(name, "").strip()

    conditions, params = ["i.business_id = ?"], [business_id]

    status = value_of("status")
    if status and status not in INVOICE_STATUS_FILTERS:
        raise ValueError("Geçersiz durum filtresi.")
    if status == "overdue":
        # Gecikmiş = ödenmemiş/kısmi ödenmiş ve vadesi geçmiş (arayüzdeki is_overdue ile aynı kural)
        conditions.append("i.status IN ('unpaid', 'partially_paid') AND i.due_date < ?")
        params.append(today_local().isoformat())
    elif status:
        conditions.append("i.status = ?")
        params.append(status)

    customer_id = value_of("customer_id")
    if customer_id:
        if not re.fullmatch("[0-9]+", customer_id):
            raise ValueError("Geçersiz müşteri filtresi.")
        # Dönüşümü SQLite yapar: 64 bite sığmayan sayı hata vermez, hiçbir müşteriyle eşleşmez.
        conditions.append("i.customer_id = CAST(? AS INTEGER)")
        params.append(customer_id)

    month = value_of("month")
    if month:
        conditions.append("i.issue_date LIKE ?")
        params.append(f"{validate_month(month)}%")

    for name, label, operator in (("due_from", "başlangıcı", ">="), ("due_to", "bitişi", "<=")):
        due_date = value_of(name)
        if not due_date:
            continue
        try:
            if date.fromisoformat(due_date).isoformat() != due_date:
                raise ValueError
        except ValueError:
            raise ValueError(f"Vade aralığının {label} YYYY-AA-GG biçiminde olmalıdır.") from None
        conditions.append(f"i.due_date {operator} ?")
        params.append(due_date)

    query = value_of("q")
    if query:
        conditions.append(
            r"(search_key(i.invoice_number) LIKE ? ESCAPE '\' OR search_key(c.name) LIKE ? ESCAPE '\')")
        params.extend([search_pattern(query)] * 2)

    return "WHERE " + " AND ".join(conditions), params


def load_invoice(connection, invoice_id, business_id):
    """Return (invoice, items, VAT breakdown, payments, parties), or None when the business has no such invoice."""
    if not connection.in_transaction:
        connection.execute("BEGIN")  # sorgular arasında fatura değişirse döküm toplamı tutmazdı
    row = connection.execute(
        f"{INVOICE_SELECT} WHERE i.id = ? AND i.business_id = ?", (invoice_id, business_id)
    ).fetchone()
    if row is None:
        return None
    items = connection.execute(f"""
        SELECT id, description, quantity_milli, unit, unit_amount_cents, vat_rate, {_LINE_SQL} AS total_cents
        FROM invoice_items WHERE invoice_id = ? ORDER BY id ASC
    """, (invoice_id,)).fetchall()
    vat_groups = connection.execute(_VAT_BREAKDOWN_SELECT, (invoice_id,)).fetchall()
    payments = connection.execute("""
        SELECT id, amount_cents, payment_date, transaction_id, created_at
        FROM invoice_payments WHERE invoice_id = ? ORDER BY payment_date ASC, id ASC
    """, (invoice_id,)).fetchall()
    return row, items, vat_groups, payments, load_parties(connection, invoice_id)


def as_invoice_summary(row):
    total_cents = row["total_cents"] or 0
    paid_cents = row["paid_cents"] or 0
    subtotal_cents = row["subtotal_cents"] if "subtotal_cents" in row.keys() else total_cents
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
        "vat_cents": total_cents - subtotal_cents,
        "total_cents": total_cents,
        "paid_cents": paid_cents,
        "remaining_cents": remaining_cents,
        "is_overdue": is_overdue,
        "created_at": row["created_at"],
    }


def as_invoice_detail(row, items, vat_groups, payments, parties):
    summary = as_invoice_summary(row)
    summary["items"] = [
        {
            "id": it["id"],
            "description": it["description"],
            "quantity_milli": it["quantity_milli"],
            "unit": it["unit"],
            "unit_amount_cents": it["unit_amount_cents"],
            "vat_rate": it["vat_rate"],
            "total_cents": it["total_cents"],
        }
        for it in items
    ]
    summary["vat_breakdown"] = [
        {"vat_rate": group["vat_rate"], "subtotal_cents": group["subtotal_cents"], "vat_cents": group["vat_cents"]}
        for group in vat_groups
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
    return {**summary, **parties}


def validate_invoice(payload):
    if not isinstance(payload, dict):
        raise ValueError("İstek gövdesi geçersiz.")
    if "vat_rate" in payload:
        # Önbellekteki eski arayüz böyle gönderir; yok sayılsaydı fatura yanlış KDV ile kaydedilirdi.
        raise ValueError("KDV oranı artık her kalem için ayrı gönderilir. Sayfayı yenileyip tekrar deneyin.")
    customer_id = payload.get("customer_id")
    invoice_number = payload.get("invoice_number")
    issue_date = payload.get("issue_date")
    due_date = payload.get("due_date")
    items = payload.get("items")

    if type(customer_id) is not int or not 0 < customer_id <= MAX_INTEGER:
        raise ValueError("Geçerli bir müşteri seçilmelidir.")
    if not isinstance(invoice_number, str) or not invoice_number.strip() or len(invoice_number.strip()) > 50:
        raise ValueError("Fatura numarası 1–50 karakter arasında olmalıdır.")
    if any(unicodedata.category(char) in ("Cc", "Zl", "Zp") for char in invoice_number):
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

    if not isinstance(items, list) or len(items) == 0:
        raise ValueError("Faturada en az 1 kalem bulunmalıdır.")

    cleaned_items, subtotal_cents = [], 0
    for idx, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"{idx}. kalem verisi geçersiz.")
        desc = item.get("description")
        quantity_milli = item.get("quantity_milli", 1000)
        unit = item.get("unit", "adet")
        unit_cents = item.get("unit_amount_cents")
        vat_rate = item.get("vat_rate")

        if not isinstance(desc, str) or not desc.strip() or len(desc.strip()) > 200:
            raise ValueError(f"{idx}. kalemin açıklaması 1–200 karakter olmalıdır.")
        if "quantity" in item:
            # Önbellekteki eski arayüz böyle gönderir; yok sayılsaydı miktar 1 olarak kaydedilirdi.
            raise ValueError("Miktar artık ondalıklı ve birimiyle gönderilir. Sayfayı yenileyip tekrar deneyin.")
        if type(quantity_milli) is not int or not 0 < quantity_milli <= MAX_QUANTITY_MILLI:
            raise ValueError(f"{idx}. kalemin miktarı 0,001 ile 100.000 arasında olmalıdır.")
        if not isinstance(unit, str) or unit not in QUANTITY_UNITS:
            raise ValueError(f"{idx}. kalemin birimi şunlardan biri olmalıdır: {', '.join(QUANTITY_UNITS)}.")
        if type(unit_cents) is not int or unit_cents <= 0 or unit_cents > 99_999_999_999:
            raise ValueError(f"{idx}. kalemin birim fiyatı pozitif kuruş tutarı olmalıdır.")
        if type(vat_rate) is not int or vat_rate not in ALLOWED_VAT_RATES:
            raise ValueError(f"{idx}. kalemin KDV oranı %0, %1, %10 veya %20 olmalıdır.")

        line_cents = (quantity_milli * unit_cents + 500) // 1000
        if not line_cents:
            raise ValueError(f"{idx}. kalemin tutarı en az 1 kuruş olmalıdır.")
        subtotal_cents += line_cents
        cleaned_items.append({
            "description": desc.strip(),
            "quantity_milli": quantity_milli,
            "unit": unit,
            "unit_amount_cents": unit_cents,
            "vat_rate": vat_rate,
        })

    if subtotal_cents > MAX_INVOICE_SUBTOTAL_CENTS:
        raise ValueError("Fatura ara toplamı izin verilen üst sınırı aşıyor.")

    return customer_id, invoice_number.strip(), issue_date, due_date, cleaned_items


@bp.get("/api/invoices")
@login_required
def list_invoices():
    try:
        where, params = invoice_filter(request.args, session["business_id"])
        paging = requested_page(request.args)
    except ValueError as error:
        return jsonify(error=str(error)), 400
    with db() as connection:
        return jsonify(load_list(connection, INVOICE_COLUMNS, f"{INVOICE_TABLES} {where}",
                                 INVOICE_ORDER, params, as_invoice_summary, paging))


@bp.get("/api/invoices/<int:invoice_id>")
@login_required
def get_invoice(invoice_id):
    with db() as connection:
        invoice = load_invoice(connection, invoice_id, session["business_id"])
    if invoice is None:
        return jsonify(error="Fatura bulunamadı."), 404
    return jsonify(as_invoice_detail(*invoice))


@bp.post("/api/invoices")
@login_required
def create_invoice():
    try:
        customer_id, inv_num, issue_date, due_date, items = validate_invoice(request.get_json(silent=True))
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
                INSERT INTO invoices (business_id, customer_id, invoice_number, issue_date, due_date, status)
                VALUES (?, ?, ?, ?, ?, 'unpaid')
            """, (business_id, customer_id, inv_num, issue_date, due_date))
            invoice_id = cursor.lastrowid

            connection.executemany("""
                INSERT INTO invoice_items (invoice_id, description, quantity_milli, unit, unit_amount_cents, vat_rate)
                VALUES (:invoice_id, :description, :quantity_milli, :unit, :unit_amount_cents, :vat_rate)
            """, [{**it, "invoice_id": invoice_id} for it in items])

            store_parties(connection, invoice_id)
            invoice = load_invoice(connection, invoice_id, business_id)

        return jsonify(as_invoice_detail(*invoice)), 201
    except ValueError as error:
        return jsonify(error=str(error)), 400


@bp.put("/api/invoices/<int:invoice_id>")
@login_required
def update_invoice(invoice_id):
    try:
        customer_id, inv_num, issue_date, due_date, items = validate_invoice(request.get_json(silent=True))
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
                SET customer_id = ?, invoice_number = ?, issue_date = ?, due_date = ?
                WHERE id = ? AND business_id = ?
            """, (customer_id, inv_num, issue_date, due_date, invoice_id, business_id))

            # Kalemleri güncelle
            connection.execute("DELETE FROM invoice_items WHERE invoice_id = ?", (invoice_id,))
            connection.executemany("""
                INSERT INTO invoice_items (invoice_id, description, quantity_milli, unit, unit_amount_cents, vat_rate)
                VALUES (:invoice_id, :description, :quantity_milli, :unit, :unit_amount_cents, :vat_rate)
            """, [{**it, "invoice_id": invoice_id} for it in items])

            store_parties(connection, invoice_id)
            invoice = load_invoice(connection, invoice_id, business_id)

        return jsonify(as_invoice_detail(*invoice))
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


def payment_category(connection, business_id, chosen_id):
    """Id of the income category for a payment; without a choice "Hizmet geliri", else the oldest one."""
    names = {row["id"]: row["name"] for row in connection.execute(
        "SELECT id, name FROM categories WHERE business_id = ? AND type = 'income' ORDER BY id", (business_id,))}
    if chosen_id is not None:
        if type(chosen_id) is not int or chosen_id not in names:
            raise ValueError("Tahsilat için geçerli bir gelir kategorisi seçin.")
        return chosen_id
    if not names:
        raise ValueError("Tahsilat kaydetmek için önce bir gelir kategorisi ekleyin.")
    return next((category_id for category_id, name in names.items() if name == "Hizmet geliri"), next(iter(names)))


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
        inv = connection.execute(
            f"{INVOICE_SELECT} WHERE i.id = ? AND i.business_id = ?", (invoice_id, business_id)
        ).fetchone()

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

        try:
            income_category_id = payment_category(connection, business_id, payload.get("category_id"))
        except ValueError as error:
            return jsonify(error=str(error)), 400

        tx_desc = f"Tahsilat: #{inv['invoice_number']} - {inv['customer_name']}"
        tx_cursor = connection.execute("""
            INSERT INTO transactions (business_id, category_id, type, amount_cents, transaction_date, description)
            VALUES (?, ?, 'income', ?, ?, ?)
        """, (business_id, income_category_id, amount_cents, payment_date, tx_desc))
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
            SELECT i.status, {INVOICE_BALANCE_SQL}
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
