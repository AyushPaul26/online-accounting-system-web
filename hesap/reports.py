"""CSV and PDF downloads."""

import csv
import io
import re
import unicodedata
from urllib.parse import quote

from flask import Blueprint, Response, jsonify, request, session

from hesap.dates import today_local
from hesap.db import db
from hesap.invoices import INVOICE_AMOUNTS_SQL, as_invoice_summary
from hesap.pdf import HAVE_REPORTLAB, MONTH_NAMES_TR, generate_invoice_pdf, generate_summary_pdf
from hesap.security import login_required
from hesap.transactions import as_record


bp = Blueprint("reports", __name__)


def csv_text(value):
    """Neutralize user text that Excel would otherwise run as a formula (CSV injection)."""
    if value[:1] in ("\t", "\r", "\n") or value.lstrip()[:1] in tuple("=+-@＝＋－＠"):
        return "'" + value
    return value


def attachment_header(filename):
    """Content-Disposition with an ASCII name plus the real UTF-8 name (RFC 6266)."""
    filename = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "_", filename)
    ascii_name = filename.replace("ı", "i")
    ascii_name = "".join(c for c in unicodedata.normalize("NFKD", ascii_name) if not unicodedata.combining(c))
    ascii_name = re.sub(r"[^A-Za-z0-9._-]", "_", ascii_name)
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename, safe='')}"


@bp.get("/api/reports/transactions/export")
@login_required
def export_transactions_csv():
    kind = request.args.get("type", "").strip()
    month = request.args.get("month", "").strip()
    business_id = session["business_id"]

    sql = """
        SELECT t.transaction_date, t.type, c.name AS category, t.description, t.amount_cents
        FROM transactions t
        JOIN categories c ON c.id = t.category_id
        WHERE t.business_id = ?
    """
    params = [business_id]
    if kind in ("income", "expense"):
        sql += " AND t.type = ?"
        params.append(kind)
    if month:
        sql += " AND t.transaction_date LIKE ?"
        params.append(f"{month}%")

    sql += " ORDER BY t.transaction_date DESC, t.id DESC"

    with db() as connection:
        rows = connection.execute(sql, params).fetchall()

    output = io.StringIO()
    writer = csv.writer(output, delimiter=";")
    writer.writerow(["Tarih", "İşlem Türü", "Kategori", "Açıklama", "Tutar (TL)"])

    for r in rows:
        type_label = "Gelir" if r["type"] == "income" else "Gider"
        amount_tl = f"{r['amount_cents'] / 100:.2f}".replace(".", ",")
        writer.writerow([r["transaction_date"], type_label, csv_text(r["category"]), csv_text(r["description"]), amount_tl])

    csv_data = "\ufeff" + output.getvalue()
    filename = f"hesap_islemler_{today_local().isoformat()}.csv"

    return Response(
        csv_data.encode("utf-8"),
        mimetype="text/csv",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Content-Type": "text/csv; charset=utf-8"
        }
    )


@bp.get("/api/reports/invoices/export")
@login_required
def export_invoices_csv():
    business_id = session["business_id"]
    sql = f"""
        SELECT 
            i.invoice_number, c.name AS customer_name, i.issue_date, i.due_date, i.status,
            {INVOICE_AMOUNTS_SQL},
            COALESCE((SELECT SUM(amount_cents) FROM invoice_payments WHERE invoice_id = i.id), 0) AS paid_cents
        FROM invoices i
        JOIN customers c ON c.id = i.customer_id
        WHERE i.business_id = ?
        ORDER BY i.issue_date DESC, i.id DESC
    """
    with db() as connection:
        rows = connection.execute(sql, (business_id,)).fetchall()

    output = io.StringIO()
    writer = csv.writer(output, delimiter=";")
    writer.writerow([
        "Fatura No", "Müşteri", "Düzenleme Tarihi", "Vade Tarihi",
        "Durum", "Toplam Tutar (TL)", "Tahsil Edilen (TL)", "Kalan Bakiye (TL)"
    ])

    status_labels = {
        "unpaid": "Ödenmedi",
        "partially_paid": "Kısmi Ödendi",
        "paid": "Ödendi",
        "cancelled": "İptal Edildi"
    }

    for r in rows:
        rem_cents = max(0, r["total_cents"] - r["paid_cents"])
        total_tl = f"{r['total_cents'] / 100:.2f}".replace(".", ",")
        paid_tl = f"{r['paid_cents'] / 100:.2f}".replace(".", ",")
        rem_tl = f"{rem_cents / 100:.2f}".replace(".", ",")
        st = status_labels.get(r["status"], r["status"])

        writer.writerow([
            csv_text(r["invoice_number"]), csv_text(r["customer_name"]), r["issue_date"], r["due_date"],
            st, total_tl, paid_tl, rem_tl
        ])

    csv_data = "\ufeff" + output.getvalue()
    filename = f"hesap_faturalar_{today_local().isoformat()}.csv"

    return Response(
        csv_data.encode("utf-8"),
        mimetype="text/csv",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Content-Type": "text/csv; charset=utf-8"
        }
    )


@bp.get("/api/reports/invoices/<int:invoice_id>/pdf")
@login_required
def export_invoice_pdf(invoice_id):
    if not HAVE_REPORTLAB:
        return jsonify(error="PDF servisi için 'reportlab' kütüphanesi kurulu olmalıdır."), 501

    business_id = session["business_id"]
    with db() as connection:
        biz = connection.execute("SELECT name FROM businesses WHERE id = ?", (business_id,)).fetchone()
        biz_name = biz["name"] if biz else "İşletmem"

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

    inv_dict = as_invoice_summary(row)
    pdf_bytes = generate_invoice_pdf(biz_name, inv_dict, items, payments)
    filename = f"fatura_{inv_dict['invoice_number']}.pdf"

    return Response(
        pdf_bytes,
        mimetype="application/pdf",
        headers={"Content-Disposition": attachment_header(filename)}
    )


@bp.get("/api/reports/summary/pdf")
@login_required
def export_summary_pdf():
    if not HAVE_REPORTLAB:
        return jsonify(error="PDF servisi için 'reportlab' kütüphanesi kurulu olmalıdır."), 501

    today = today_local()
    year = request.args.get("year", type=int) or today.year
    month = request.args.get("month", type=int) or today.month

    if not (2000 <= year <= 2100) or not (1 <= month <= 12):
        return jsonify(error="Geçersiz dönem parametreleri."), 400

    business_id = session["business_id"]
    month_str = f"{year}-{month:02d}"

    with db() as connection:
        biz = connection.execute("SELECT name FROM businesses WHERE id = ?", (business_id,)).fetchone()
        biz_name = biz["name"] if biz else "İşletmem"

        rows_m = connection.execute("""
            SELECT type, COALESCE(SUM(amount_cents), 0) AS total
            FROM transactions
            WHERE business_id = ? AND transaction_date LIKE ?
            GROUP BY type
        """, (business_id, f"{month_str}-%")).fetchall()

        m_inc = 0
        m_exp = 0
        for r in rows_m:
            if r["type"] == "income":
                m_inc = r["total"]
            elif r["type"] == "expense":
                m_exp = r["total"]

        pending_rows = connection.execute(f"""
            SELECT 
                i.id, i.due_date,
                {INVOICE_AMOUNTS_SQL},
                COALESCE((SELECT SUM(amount_cents) FROM invoice_payments WHERE invoice_id = i.id), 0) AS paid_cents
            FROM invoices i
            WHERE i.business_id = ? AND i.status IN ('unpaid', 'partially_paid')
        """, (business_id,)).fetchall()

        pending_tot = sum(max(0, p["total_cents"] - p["paid_cents"]) for p in pending_rows)

        cat_rows = connection.execute("""
            SELECT c.name AS category, SUM(t.amount_cents) AS total_cents
            FROM transactions t
            JOIN categories c ON c.id = t.category_id
            WHERE t.business_id = ? AND t.type = 'expense' AND t.transaction_date LIKE ?
            GROUP BY c.id
            ORDER BY total_cents DESC
        """, (business_id, f"{month_str}-%")).fetchall()

        categories_breakdown = []
        for cr in cat_rows:
            pct = round((cr["total_cents"] / m_exp * 100), 1) if m_exp > 0 else 0.0
            categories_breakdown.append({
                "category": cr["category"],
                "cents": cr["total_cents"],
                "percentage": pct,
            })

        today_iso = today.isoformat()
        overdue_tot = sum(
            max(0, p["total_cents"] - p["paid_cents"]) for p in pending_rows if p["due_date"] < today_iso
        )

        monthly_series = [
            {"month": f"{i:02d}", "month_name": MONTH_NAMES_TR[i - 1],
             "income_cents": 0, "expense_cents": 0, "net_cents": 0}
            for i in range(1, 13)
        ]
        for yr in connection.execute("""
            SELECT CAST(strftime('%m', transaction_date) AS INTEGER) AS m, type, SUM(amount_cents) AS total
            FROM transactions
            WHERE business_id = ? AND transaction_date LIKE ?
            GROUP BY m, type
        """, (business_id, f"{year}-%")).fetchall():
            if 1 <= yr["m"] <= 12:
                key = "income_cents" if yr["type"] == "income" else "expense_cents"
                monthly_series[yr["m"] - 1][key] = yr["total"]
        for item in monthly_series:
            item["net_cents"] = item["income_cents"] - item["expense_cents"]

        recent_rows = connection.execute("""
            SELECT t.id, t.type, t.amount_cents, t.transaction_date, t.description, c.name AS category
            FROM transactions t JOIN categories c ON c.id = t.category_id
            WHERE t.business_id = ? AND t.transaction_date LIKE ?
            ORDER BY t.transaction_date DESC, t.id DESC LIMIT 5
        """, (business_id, f"{month_str}-%")).fetchall()
        recent_transactions = [as_record(r) for r in recent_rows]

        pending_invoice_rows = connection.execute(f"""
            SELECT i.invoice_number, c.name AS customer_name, i.due_date,
                   {INVOICE_AMOUNTS_SQL},
                   COALESCE((SELECT SUM(amount_cents) FROM invoice_payments WHERE invoice_id = i.id), 0) AS paid_cents
            FROM invoices i JOIN customers c ON c.id = i.customer_id
            WHERE i.business_id = ? AND i.status IN ('unpaid', 'partially_paid')
            ORDER BY i.due_date ASC, i.id ASC LIMIT 5
        """, (business_id,)).fetchall()
        pending_invoices = [{
            "invoice_number": r["invoice_number"],
            "customer_name": r["customer_name"],
            "due_date": r["due_date"],
            "remaining_cents": max(0, r["total_cents"] - r["paid_cents"]),
            "is_overdue": r["due_date"] < today_iso,
        } for r in pending_invoice_rows]

    cards = {
        "income_cents": m_inc,
        "expense_cents": m_exp,
        "net_cents": m_inc - m_exp,
        "pending_receivables_cents": pending_tot,
        "overdue_receivables_cents": overdue_tot,
    }

    pdf_bytes = generate_summary_pdf(
        biz_name, year, month, cards, categories_breakdown,
        monthly_series=monthly_series,
        recent_transactions=recent_transactions,
        pending_invoices=pending_invoices,
    )
    filename = f"mali_ozet_{year}_{month:02d}.pdf"

    return Response(
        pdf_bytes,
        mimetype="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'}
    )
