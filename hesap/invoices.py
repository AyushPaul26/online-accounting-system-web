"""Invoices, their lines, payments and refunds."""

from datetime import date
import re

from flask import Blueprint, jsonify, request, session

from hesap.billing import load_parties, store_parties
from hesap.currency import BASE_CURRENCY, STALE_PAGE_ERROR, limited_try, to_try, validate_currency, validate_rate
from hesap.dates import today_local, validate_date, validate_month
from hesap.db import MAX_INTEGER, author_columns, db, lock_for_write, search_key, search_pattern
from hesap.pagination import load_list, requested_page
from hesap.pdf import fmt_money
from hesap.security import login_required


bp = Blueprint("invoices", __name__)

ALLOWED_VAT_RATES = (0, 1, 10, 20)
MAX_INVOICE_SUBTOTAL_CENTS = 9_999_999_999_999
MAX_ENTRY_TRY_CENTS = 99_999_999_999_999  # bir tahsilat veya iadenin TL karşılığı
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
    "COALESCE((SELECT SUM(amount_cents) FROM invoice_payments WHERE invoice_id = i.id), 0) AS paid_cents, "
    "COALESCE((SELECT SUM(amount_cents) FROM invoice_refunds WHERE invoice_id = i.id), 0) AS refunded_cents"
)
# as_invoice_summary bu sorgunun satırlarını bekler; WHERE ve sıralama kullanan yerde eklenir.
INVOICE_COLUMNS = f"""i.id, i.customer_id, c.name AS customer_name, c.email AS customer_email,
           i.invoice_number, i.issue_date, i.due_date, i.status, i.currency, i.exchange_rate_e4, i.created_at, i.cancelled_at, {author_columns('i')},
           {INVOICE_BALANCE_SQL}"""
INVOICE_TABLES = """
    FROM invoices i
    JOIN customers c ON c.id = i.customer_id
"""
INVOICE_SELECT = f"SELECT {INVOICE_COLUMNS} {INVOICE_TABLES}"
INVOICE_ORDER = "ORDER BY i.issue_date DESC, i.id DESC"
INVOICE_STATUS_FILTERS = ("unpaid", "partially_paid", "paid", "cancelled", "overdue", "open")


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
    elif status == "open":  # özet panelindeki bekleyen tahsilat ile aynı faturalar
        conditions.append("i.status IN ('unpaid', 'partially_paid')")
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

    for name, column, label, operator in (
            ("due_from", "due_date", "Vade aralığının başlangıcı", ">="), ("due_to", "due_date", "Vade aralığının bitişi", "<="),
            ("issued_from", "issue_date", "Düzenleme aralığının başlangıcı", ">="),
            ("issued_to", "issue_date", "Düzenleme aralığının bitişi", "<=")):
        limit = value_of(name)
        if limit:
            conditions.append(f"i.{column} {operator} ?")
            params.append(validate_date(limit, f"{label} YYYY-AA-GG biçiminde olmalıdır."))

    query = value_of("q")
    if query:
        conditions.append(
            r"(search_key(i.invoice_number) LIKE ? ESCAPE '\' OR search_key(c.name) LIKE ? ESCAPE '\')")
        params.extend([search_pattern(query)] * 2)

    return "WHERE " + " AND ".join(conditions), params


def load_invoice(connection, invoice_id, business_id):
    """Return (invoice, items, VAT breakdown, payments, refunds, parties), or None when the business has no such invoice."""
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
        SELECT id, amount_cents, exchange_rate_e4, payment_date, transaction_id, created_at,
               (SELECT username FROM users WHERE id = created_by) AS created_by
        FROM invoice_payments WHERE invoice_id = ? ORDER BY payment_date ASC, id ASC
    """, (invoice_id,)).fetchall()
    refunds = connection.execute("""
        SELECT id, amount_cents, exchange_rate_e4, refund_date, transaction_id, created_at,
               (SELECT username FROM users WHERE id = created_by) AS created_by
        FROM invoice_refunds WHERE invoice_id = ? ORDER BY refund_date ASC, id ASC
    """, (invoice_id,)).fetchall()
    return row, items, vat_groups, payments, refunds, load_parties(connection, invoice_id)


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
        "currency": row["currency"],
        "exchange_rate_e4": row["exchange_rate_e4"],
        "subtotal_cents": subtotal_cents,
        "vat_cents": total_cents - subtotal_cents,
        "total_cents": total_cents,
        "paid_cents": paid_cents,
        "refunded_cents": row["refunded_cents"],
        "remaining_cents": remaining_cents,
        "total_try_cents": to_try(total_cents, row["exchange_rate_e4"]),
        "remaining_try_cents": to_try(remaining_cents, row["exchange_rate_e4"]),
        "is_overdue": is_overdue,
        "created_at": row["created_at"],
        "created_by": row["created_by"],
        "updated_by": row["updated_by"],
        "cancelled_at": row["cancelled_at"],
    }


def as_invoice_detail(row, items, vat_groups, payments, refunds, parties):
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
            "exchange_rate_e4": p["exchange_rate_e4"],
            "payment_date": p["payment_date"],
            "transaction_id": p["transaction_id"],
            "created_at": p["created_at"],
            "created_by": p["created_by"],
        }
        for p in payments
    ]
    summary["refunds"] = [dict(refund) for refund in refunds]
    return {**summary, **parties}


def validate_invoice(payload):
    if not isinstance(payload, dict):
        raise ValueError("İstek gövdesi geçersiz.")
    if "vat_rate" in payload:
        # Önbellekteki eski arayüz böyle gönderir; yok sayılsaydı fatura yanlış KDV ile kaydedilirdi.
        raise ValueError("KDV oranı artık her kalem için ayrı gönderilir. Sayfayı yenileyip tekrar deneyin.")
    if "invoice_number" in payload:
        # Önbellekteki eski arayüz gönderir; yok sayılsaydı fatura kullanıcının gördüğünden başka numara alırdı.
        raise ValueError("Fatura numarası otomatik verilir. Sayfayı yenileyip tekrar deneyin.")
    customer_id = payload.get("customer_id")
    issue_date = payload.get("issue_date")
    due_date = payload.get("due_date")
    items = payload.get("items")

    currency, rate = validate_currency(payload)
    if type(customer_id) is not int or not 0 < customer_id <= MAX_INTEGER:
        raise ValueError("Geçerli bir müşteri seçilmelidir.")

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
    limited_try(subtotal_cents, rate, MAX_INVOICE_SUBTOTAL_CENTS)

    return customer_id, issue_date, due_date, currency, rate, cleaned_items


def next_invoice_number(connection, business_id, issue_date):
    """Take the next number of the business in the year of ``issue_date``.

    Call it in the write that adds the invoice: a failed write then leaves no gap,
    and parallel requests wait for each other.
    """
    year = issue_date[:4]
    number = connection.execute("""
        INSERT INTO invoice_counters (business_id, year, last_number) VALUES (?, ?, 1)
        ON CONFLICT (business_id, year) DO UPDATE SET last_number = last_number + 1
        RETURNING last_number
    """, (business_id, int(year))).fetchone()[0]
    prefix = connection.execute("SELECT invoice_prefix FROM businesses WHERE id = ?", (business_id,)).fetchone()[0]
    return f"{prefix}-{year}-{number:03}"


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
        payload = request.get_json(silent=True)
        customer_id, issue_date, due_date, currency, rate, items = validate_invoice(payload)
        business_id = session["business_id"]
        with db() as connection:
            lock_for_write(connection)
            # 1. Müşteri bu işletmeye mi ait?
            customer = connection.execute("""
                SELECT id, name, email FROM customers WHERE id = ? AND business_id = ?
            """, (customer_id, business_id)).fetchone()
            if customer is None:
                return jsonify(error="Seçilen müşteri bulunamadı."), 404

            # 2. Fatura ve kalemlerini transaction içinde kaydet
            inv_num = next_invoice_number(connection, business_id, issue_date)
            cursor = connection.execute("""
                INSERT INTO invoices (business_id, customer_id, invoice_number, issue_date, due_date, status,
                                      currency, exchange_rate_e4, created_by)
                VALUES (?, ?, ?, ?, ?, 'unpaid', ?, ?, ?)
            """, (business_id, customer_id, inv_num, issue_date, due_date, currency, rate, session["user_id"]))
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
        payload = request.get_json(silent=True)
        customer_id, issue_date, due_date, currency, rate, items = validate_invoice(payload)
        business_id = session["business_id"]
        with db() as connection:
            lock_for_write(connection)
            invoice = connection.execute("""
                SELECT status, currency FROM invoices WHERE id = ? AND business_id = ?
            """, (invoice_id, business_id)).fetchone()
            if invoice is None:
                return jsonify(error="Fatura bulunamadı."), 404
            if invoice["status"] == "cancelled":
                return jsonify(error="İptal edilmiş faturalar güncellenemez."), 400

            if invoice["currency"] != BASE_CURRENCY and "currency" not in payload:
                return jsonify(error=STALE_PAGE_ERROR), 400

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

            # Güncelle (numara, düzenleme yılı değişse de aynı kalır)
            connection.execute("""
                UPDATE invoices
                SET customer_id = ?, issue_date = ?, due_date = ?, currency = ?, exchange_rate_e4 = ?, updated_by = ?
                WHERE id = ? AND business_id = ?
            """, (customer_id, issue_date, due_date, currency, rate, session["user_id"], invoice_id, business_id))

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
    """Cancel an invoice; money that was collected is refunded today, after the client confirms the amount."""
    payload = request.get_json(silent=True) if request.get_data() else {}
    if not isinstance(payload, dict):
        return jsonify(error="İstek gövdesi geçersiz."), 400
    business_id = session["business_id"]
    with db() as connection:
        lock_for_write(connection)
        invoice = connection.execute(
            f"{INVOICE_SELECT} WHERE i.id = ? AND i.business_id = ?", (invoice_id, business_id)
        ).fetchone()
        if invoice is None:
            return jsonify(error="Fatura bulunamadı."), 404
        if invoice["status"] == "cancelled":
            return jsonify(error="Fatura zaten iptal edilmiş."), 400

        refundable = invoice["paid_cents"] - invoice["refunded_cents"]
        confirmed = payload.get("refund_cents", 0)
        if type(confirmed) is not int or confirmed != refundable:
            return jsonify(
                error=f"Bu faturada iade edilmemiş {fmt_money(refundable, invoice['currency'])} tahsilat var. "
                      "İptal etmek için bu tutarın iade edileceğini onaylayın.",
                refund_cents=refundable,
            ), 409
        if refundable:
            try:
                rate, try_cents = entry_rate(payload, refundable, invoice["currency"])
            except ValueError as error:
                return jsonify(error=str(error)), 400
            add_refund(connection, invoice, business_id, refundable, today_local().isoformat(), rate, try_cents)
        connection.execute("""
            UPDATE invoices SET status = 'cancelled', cancelled_at = CURRENT_TIMESTAMP, updated_by = ?
            WHERE id = ? AND business_id = ?
        """, (session["user_id"], invoice_id, business_id))
    message = "Fatura iptal edildi."
    if refundable:
        message = f"Fatura iptal edildi; {fmt_money(refundable, invoice['currency'])} iade gider olarak işlendi."
    return jsonify(id=invoice_id, status="cancelled", refund_cents=refundable, message=message)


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


def validate_money_entry(payload, label, date_field):
    """Return (amount in kuruş, date) of a payment or refund; ``label`` starts the error messages."""
    if not isinstance(payload, dict):
        raise ValueError("İstek gövdesi geçersiz.")
    amount_cents, entry_date = payload.get("amount_cents"), payload.get(date_field)
    if type(amount_cents) is not int or amount_cents <= 0:
        raise ValueError(f"{label} tutarı pozitif tam sayı (kuruş) olmalıdır.")
    try:
        if not isinstance(entry_date, str) or date.fromisoformat(entry_date).isoformat() != entry_date:
            raise ValueError
    except ValueError:
        raise ValueError(f"{label} tarihi YYYY-AA-GG biçiminde olmalıdır.") from None
    if entry_date > today_local().isoformat():
        raise ValueError(f"{label} tarihi bugünden ileri olamaz.")
    return amount_cents, entry_date


def entry_rate(payload, amount_cents, currency):
    """Return (rate, lira equivalent) of a payment or refund, which has the rate of its own day."""
    rate = validate_rate(payload.get("exchange_rate_e4"), currency)
    return rate, limited_try(amount_cents, rate, MAX_ENTRY_TRY_CENTS)


def insert_entry_transaction(connection, business_id, kind, category_id, currency, amount_cents, rate, try_cents, day, text):
    """Add the income or expense record of a payment or refund; return its id."""
    return connection.execute("""
        INSERT INTO transactions (business_id, category_id, type, amount_cents, currency, foreign_cents, exchange_rate_e4,
                                  transaction_date, description, created_by)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (business_id, category_id, kind, try_cents, currency, None if currency == BASE_CURRENCY else amount_cents, rate,
          day, text, session["user_id"])).lastrowid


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
    try:
        amount_cents, payment_date = validate_money_entry(payload, "Tahsilat", "payment_date")
    except ValueError as error:
        return jsonify(error=str(error)), 400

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
            return jsonify(error=f"Tahsilat tutarı kalan bakiyeden ({fmt_money(remaining, inv['currency'])}) fazla olamaz."), 400

        try:
            rate, try_cents = entry_rate(payload, amount_cents, inv["currency"])
            income_category_id = payment_category(connection, business_id, payload.get("category_id"))
        except ValueError as error:
            return jsonify(error=str(error)), 400

        tx_desc = f"Tahsilat: #{inv['invoice_number']} - {inv['customer_name']}"
        transaction_id = insert_entry_transaction(
            connection, business_id, "income", income_category_id, inv["currency"], amount_cents, rate, try_cents,
            payment_date, tx_desc)

        p_cursor = connection.execute("""
            INSERT INTO invoice_payments (business_id, invoice_id, amount_cents, exchange_rate_e4, payment_date,
                                          transaction_id, created_by)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (business_id, invoice_id, amount_cents, rate, payment_date, transaction_id, session["user_id"]))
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
        "exchange_rate_e4": rate,
        "try_cents": try_cents,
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

        left = connection.execute("""
            SELECT COALESCE(SUM(amount_cents), 0) AS cents, MIN(payment_date) AS first_date
            FROM invoice_payments WHERE invoice_id = ? AND id != ?
        """, (invoice_id, payment_id)).fetchone()
        refunded = connection.execute("""
            SELECT SUM(amount_cents) AS cents, MIN(refund_date) AS first_date FROM invoice_refunds WHERE invoice_id = ?
        """, (invoice_id,)).fetchone()
        if refunded["cents"] and (refunded["cents"] > left["cents"] or refunded["first_date"] < left["first_date"]):
            return jsonify(error="Bu tahsilat iade edilmiş görünüyor. Önce iadeyi silin."), 409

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


REFUND_CATEGORY = "İadeler"


def refund_category(connection, business_id):
    """Id of the expense category for refunds, which is added when the business does not have it."""
    for row in connection.execute(
            "SELECT id, name FROM categories WHERE business_id = ? AND type = 'expense' ORDER BY id", (business_id,)):
        if search_key(row["name"]) == search_key(REFUND_CATEGORY):
            return row["id"]
    return connection.execute(
        "INSERT INTO categories (business_id, name, type) VALUES (?, ?, 'expense')", (business_id, REFUND_CATEGORY)
    ).lastrowid


def add_refund(connection, invoice, business_id, amount_cents, refund_date, rate, try_cents):
    """Store a refund and its expense record; return (refund id, transaction id)."""
    transaction_id = insert_entry_transaction(
        connection, business_id, "expense", refund_category(connection, business_id), invoice["currency"], amount_cents,
        rate, try_cents, refund_date, f"İade: #{invoice['invoice_number']} - {invoice['customer_name']}")
    refund_id = connection.execute("""
        INSERT INTO invoice_refunds (business_id, invoice_id, amount_cents, exchange_rate_e4, refund_date,
                                     transaction_id, created_by)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    """, (business_id, invoice["id"], amount_cents, rate, refund_date, transaction_id, session["user_id"])).lastrowid
    return refund_id, transaction_id


@bp.post("/api/invoices/<int:invoice_id>/refunds")
@login_required
def create_invoice_refund(invoice_id):
    """Give back all or part of the collected money; the debt and the status of the invoice stay the same."""
    payload = request.get_json(silent=True)
    try:
        amount_cents, refund_date = validate_money_entry(payload, "İade", "refund_date")
    except ValueError as error:
        return jsonify(error=str(error)), 400

    business_id = session["business_id"]
    with db() as connection:
        lock_for_write(connection)
        invoice = connection.execute(
            f"{INVOICE_SELECT} WHERE i.id = ? AND i.business_id = ?", (invoice_id, business_id)
        ).fetchone()
        if invoice is None:
            return jsonify(error="Fatura bulunamadı."), 404
        refundable = invoice["paid_cents"] - invoice["refunded_cents"]
        if refundable <= 0:
            return jsonify(error="Bu faturada iade edilecek tahsilat yok."), 400
        if amount_cents > refundable:
            return jsonify(error=f"İade tutarı iade edilebilir tahsilattan ({fmt_money(refundable, invoice['currency'])}) fazla olamaz."), 400
        first_payment = connection.execute(
            "SELECT MIN(payment_date) FROM invoice_payments WHERE invoice_id = ?", (invoice_id,)).fetchone()[0]
        if refund_date < first_payment:
            return jsonify(error="İade tarihi ilk tahsilat tarihinden önce olamaz."), 400
        try:
            rate, try_cents = entry_rate(payload, amount_cents, invoice["currency"])
        except ValueError as error:
            return jsonify(error=str(error)), 400
        refund_id, transaction_id = add_refund(
            connection, invoice, business_id, amount_cents, refund_date, rate, try_cents)

    return jsonify({
        "refund_id": refund_id,
        "invoice_id": invoice_id,
        "amount_cents": amount_cents,
        "exchange_rate_e4": rate,
        "try_cents": try_cents,
        "refund_date": refund_date,
        "transaction_id": transaction_id,
        "message": "İade kaydedildi ve mali hareketlere gider olarak işlendi.",
    }), 201


@bp.delete("/api/invoices/<int:invoice_id>/refunds/<int:refund_id>")
@login_required
def delete_invoice_refund(invoice_id, refund_id):
    """Undo a wrong refund together with its expense record."""
    business_id = session["business_id"]
    with db() as connection:
        lock_for_write(connection)
        refund = connection.execute("""
            SELECT transaction_id FROM invoice_refunds WHERE id = ? AND invoice_id = ? AND business_id = ?
        """, (refund_id, invoice_id, business_id)).fetchone()
        if refund is None:
            return jsonify(error="İade kaydı bulunamadı."), 404
        connection.execute("DELETE FROM invoice_refunds WHERE id = ?", (refund_id,))
        connection.execute(
            "DELETE FROM transactions WHERE id = ? AND business_id = ?", (refund["transaction_id"], business_id))
    return jsonify(invoice_id=invoice_id, message="İade silindi; ilgili gider kaydı da kaldırıldı.")
