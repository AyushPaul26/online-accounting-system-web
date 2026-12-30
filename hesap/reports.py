"""CSV and PDF downloads."""

import csv
import io
import re
import unicodedata
from urllib.parse import quote

from flask import Blueprint, Response, jsonify, request, session

from hesap.currency import BASE_CURRENCY, RATE_ONE, to_try
from hesap.dates import today_local, validate_date
from hesap.db import db
from hesap.invoices import (
    INVOICE_ORDER, INVOICE_SELECT, as_invoice_detail, invoice_filter, load_invoice,
)
from hesap.pdf import HAVE_REPORTLAB, generate_invoice_pdf, generate_summary_pdf
from hesap.security import login_required
from hesap.summary import load_report, month_range
from hesap.transactions import TRANSACTION_COLUMNS, TRANSACTION_ORDER, TRANSACTION_TABLES, transaction_filter


bp = Blueprint("reports", __name__)


def csv_text(value):
    """Neutralize user text that Excel would otherwise run as a formula (CSV injection)."""
    if value[:1] in ("\t", "\r", "\n") or value.lstrip()[:1] in tuple("=+-@＝＋－＠"):
        return "'" + value
    return value


def csv_amount(cents):
    return f"{cents // 100},{cents % 100:02}"


def csv_foreign(row, *amounts):
    """Cells for currency, rate and foreign amounts; only the currency is filled for lira."""
    if row["currency"] == BASE_CURRENCY:
        return [BASE_CURRENCY, "", *[""] * len(amounts)]
    rate = row["exchange_rate_e4"]
    return [row["currency"], f"{rate // RATE_ONE},{rate % RATE_ONE:04}", *map(csv_amount, amounts)]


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
    try:
        where, params = transaction_filter(request.args, session["business_id"])
    except ValueError as error:
        return jsonify(error=str(error)), 400
    with db() as connection:
        rows = connection.execute(
            f"SELECT {TRANSACTION_COLUMNS} {TRANSACTION_TABLES} {where} {TRANSACTION_ORDER}", params).fetchall()

    output = io.StringIO()
    writer = csv.writer(output, delimiter=";")
    writer.writerow(["Tarih", "İşlem Türü", "Kategori", "Açıklama", "Tutar (TL)", "Para Birimi", "Kur", "Tutar (Döviz)"])

    for r in rows:
        type_label = "Gelir" if r["type"] == "income" else "Gider"
        writer.writerow([r["transaction_date"], type_label, csv_text(r["category"]), csv_text(r["description"]),
                         csv_amount(r["amount_cents"]), *csv_foreign(r, r["foreign_cents"])])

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
    try:
        where, params = invoice_filter(request.args, session["business_id"])
    except ValueError as error:
        return jsonify(error=str(error)), 400
    with db() as connection:
        rows = connection.execute(f"{INVOICE_SELECT} {where} {INVOICE_ORDER}", params).fetchall()

    output = io.StringIO()
    writer = csv.writer(output, delimiter=";")
    writer.writerow([
        "Fatura No", "Müşteri", "Düzenleme Tarihi", "Vade Tarihi",
        "Durum", "Toplam Tutar (TL)", "Tahsil Edilen (TL)", "İade Edilen (TL)", "Kalan Bakiye (TL)",
        "Para Birimi", "Kur", "Toplam Tutar (Döviz)", "Tahsil Edilen (Döviz)", "İade Edilen (Döviz)", "Kalan Bakiye (Döviz)"
    ])

    status_labels = {
        "unpaid": "Ödenmedi",
        "partially_paid": "Kısmi Ödendi",
        "paid": "Ödendi",
        "cancelled": "İptal Edildi"
    }

    for r in rows:
        amounts = (r["total_cents"], r["paid_cents"], r["refunded_cents"], max(0, r["total_cents"] - r["paid_cents"]))
        writer.writerow([
            csv_text(r["invoice_number"]), csv_text(r["customer_name"]), r["issue_date"], r["due_date"],
            status_labels.get(r["status"], r["status"]),
            *[csv_amount(to_try(cents, r["exchange_rate_e4"])) for cents in amounts], *csv_foreign(r, *amounts)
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

    with db() as connection:
        invoice = load_invoice(connection, invoice_id, session["business_id"])

    if invoice is None:
        return jsonify(error="Fatura bulunamadı."), 404
    detail = as_invoice_detail(*invoice)
    pdf_bytes = generate_invoice_pdf(detail)
    filename = f"fatura_{detail['invoice_number']}.pdf"

    return Response(
        pdf_bytes,
        mimetype="application/pdf",
        headers={"Content-Disposition": attachment_header(filename)}
    )


MAX_REPORT_MONTHS = 24


def report_range(args):
    """Return (first day, last day) from ``date_from`` and ``date_to``, or from ``year`` and ``month``."""
    if "date_from" not in args and "date_to" not in args:
        today = today_local()
        year = args.get("year", type=int) or today.year
        month = args.get("month", type=int) or today.month
        if not (2000 <= year <= 2100) or not (1 <= month <= 12):
            raise ValueError("Geçersiz dönem parametreleri.")
        return month_range(year, month)

    date_from = validate_date(args.get("date_from", ""), "Başlangıç tarihi YYYY-AA-GG biçiminde olmalıdır.")
    date_to = validate_date(args.get("date_to", ""), "Bitiş tarihi YYYY-AA-GG biçiminde olmalıdır.")
    if not "2000" <= date_from[:4] <= date_to[:4] <= "2100" or date_from > date_to:
        raise ValueError("Başlangıç tarihi bitiş tarihinden sonra olamaz ve yıllar 2000–2100 arasında olmalıdır.")
    months = (int(date_to[:4]) - int(date_from[:4])) * 12 + int(date_to[5:7]) - int(date_from[5:7]) + 1
    if months > MAX_REPORT_MONTHS:
        raise ValueError(f"Rapor en fazla {MAX_REPORT_MONTHS} aylık bir dönem için hazırlanabilir.")
    return date_from, date_to


@bp.get("/api/reports/summary")
@login_required
def period_summary():
    try:
        date_from, date_to = report_range(request.args)
    except ValueError as error:
        return jsonify(error=str(error)), 400
    with db() as connection:
        return jsonify(load_report(connection, session["business_id"], date_from, date_to, today_local()))


@bp.get("/api/reports/summary/pdf")
@login_required
def export_summary_pdf():
    if not HAVE_REPORTLAB:
        return jsonify(error="PDF servisi için 'reportlab' kütüphanesi kurulu olmalıdır."), 501
    try:
        date_from, date_to = report_range(request.args)
    except ValueError as error:
        return jsonify(error=str(error)), 400

    business_id = session["business_id"]
    with db() as connection:
        business = connection.execute("SELECT name FROM businesses WHERE id = ?", (business_id,)).fetchone()
        report = load_report(connection, business_id, date_from, date_to, today_local())

    whole_month = (date_from, date_to) == month_range(int(date_from[:4]), int(date_from[5:7]))
    period = date_from[:7].replace("-", "_") if whole_month else f"{date_from}_{date_to}"
    return Response(
        generate_summary_pdf(business["name"] if business else "İşletmem", report, date_from[:7] if whole_month else None),
        mimetype="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="mali_ozet_{period}.pdf"'}
    )
