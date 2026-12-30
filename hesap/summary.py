"""Figures of a period and the dashboard endpoint."""

from calendar import monthrange

from flask import Blueprint, jsonify, request, session

from hesap.currency import to_try
from hesap.dates import MONTH_NAMES_TR, date_text, today_local
from hesap.db import db
from hesap.invoices import INVOICE_BALANCE_SQL, INVOICE_SELECT
from hesap.security import login_required
from hesap.transactions import TRANSACTION_COLUMNS, TRANSACTION_TABLES, as_record


bp = Blueprint("summary", __name__)


def month_range(year, month):
    """First and last day of a month as YYYY-MM-DD."""
    return f"{year}-{month:02d}-01", f"{year}-{month:02d}-{monthrange(year, month)[1]:02d}"


def load_monthly_series(connection, business_id, date_from, date_to):
    """Income and expense of every month from ``date_from`` to ``date_to``, also of the empty ones."""
    series = {}
    year, month = map(int, date_from[:7].split("-"))
    while f"{year}-{month:02d}" <= date_to[:7]:
        series[f"{year}-{month:02d}"] = {
            "year": year, "month": f"{month:02d}", "month_name": MONTH_NAMES_TR[month - 1],
            "income_cents": 0, "expense_cents": 0, "net_cents": 0,
        }
        year, month = (year, month + 1) if month < 12 else (year + 1, 1)
    for row in connection.execute("""
        SELECT substr(transaction_date, 1, 7) AS month, type, SUM(amount_cents) AS total
        FROM transactions
        WHERE business_id = ? AND transaction_date BETWEEN ? AND ?
        GROUP BY 1, 2
    """, (business_id, date_from, date_to)):
        entry = series[row["month"]]
        entry[f"{row['type']}_cents"] = row["total"]
        entry["net_cents"] = entry["income_cents"] - entry["expense_cents"]
    return list(series.values())


def load_report(connection, business_id, date_from, date_to, today):
    """Figures of a period, shared by the dashboard, the Reports page and the summary PDF.

    The monthly series covers the period; for one whole month it covers that year,
    so the month can be compared with the others.
    """
    today_iso = today.isoformat()
    year, month = int(date_from[:4]), int(date_from[5:7])
    whole_month = (date_from, date_to) == month_range(year, month)

    # 1. Dönemin toplam geliri ve gideri
    totals = {row["type"]: row for row in connection.execute("""
        SELECT type, SUM(amount_cents) AS cents, COUNT(*) AS count
        FROM transactions
        WHERE business_id = ? AND transaction_date BETWEEN ? AND ?
        GROUP BY type
    """, (business_id, date_from, date_to))}
    income_cents, expense_cents = (totals[kind]["cents"] if kind in totals else 0 for kind in ("income", "expense"))

    # 2. Bekleyen Tahsilatlar (Bugün itibarıyla tüm ödeme bekleyen faturaların toplam bakiyesi)
    pending_rows = connection.execute(f"""
        SELECT i.due_date, i.exchange_rate_e4, {INVOICE_BALANCE_SQL}
        FROM invoices i
        WHERE i.business_id = ? AND i.status IN ('unpaid', 'partially_paid')
    """, (business_id,)).fetchall()

    pending_receivables_cents = 0
    overdue_receivables_cents = 0
    for p in pending_rows:
        remaining = to_try(max(0, p["total_cents"] - p["paid_cents"]), p["exchange_rate_e4"])
        pending_receivables_cents += remaining
        if p["due_date"] < today_iso:
            overdue_receivables_cents += remaining

    # 3. Dönemin Gider Dağılımı (Kategori Bazında Halka / Pasta Grafiği İçin)
    cat_rows = connection.execute("""
        SELECT c.name AS category, SUM(t.amount_cents) AS total_cents
        FROM transactions t
        JOIN categories c ON c.id = t.category_id
        WHERE t.business_id = ? AND t.type = 'expense' AND t.transaction_date BETWEEN ? AND ?
        GROUP BY c.id
        ORDER BY total_cents DESC
    """, (business_id, date_from, date_to)).fetchall()

    categories_breakdown = []
    for cr in cat_rows:
        pct = round((cr["total_cents"] / expense_cents * 100), 1) if expense_cents > 0 else 0.0
        categories_breakdown.append({
            "category": cr["category"],
            "cents": cr["total_cents"],
            "percentage": pct,
        })

    # 4. Dönemin en son 5 finansal hareketi
    recent_tx_rows = connection.execute(f"""
        SELECT {TRANSACTION_COLUMNS} {TRANSACTION_TABLES}
        WHERE t.business_id = ? AND t.transaction_date BETWEEN ? AND ?
        ORDER BY t.transaction_date DESC, t.id DESC
        LIMIT 5
    """, (business_id, date_from, date_to)).fetchall()

    # 5. Tahsilat Bekleyen İlk 5 Fatura (Vadesi geçenler ve vadesi en yakın olanlar)
    pending_inv_rows = connection.execute(f"""
        {INVOICE_SELECT}
        WHERE i.business_id = ? AND i.status IN ('unpaid', 'partially_paid')
        ORDER BY i.due_date ASC, i.id ASC
        LIMIT 5
    """, (business_id,)).fetchall()

    pending_invoices_list = []
    for pir in pending_inv_rows:
        rem = max(0, pir["total_cents"] - pir["paid_cents"])
        pending_invoices_list.append({
            "id": pir["id"],
            "invoice_number": pir["invoice_number"],
            "customer_name": pir["customer_name"],
            "due_date": pir["due_date"],
            "status": pir["status"],
            "currency": pir["currency"],
            "remaining_cents": rem,
            "is_overdue": pir["due_date"] < today_iso,
        })

    series_range = (f"{year}-01-01", f"{year}-12-31") if whole_month else (date_from, date_to)
    return {
        "period": {
            "date_from": date_from,
            "date_to": date_to,
            "title": f"{MONTH_NAMES_TR[month - 1]} {year}" if whole_month else f"{date_text(date_from)} – {date_text(date_to)}",
            "transaction_count": sum(row["count"] for row in totals.values()),
        },
        "cards": {
            "income_cents": income_cents,
            "expense_cents": expense_cents,
            "net_cents": income_cents - expense_cents,
            "pending_receivables_cents": pending_receivables_cents,
            "overdue_receivables_cents": overdue_receivables_cents,
        },
        "charts": {
            "monthly_series": load_monthly_series(connection, business_id, *series_range),
            "categories_breakdown": categories_breakdown,
        },
        "lists": {
            "recent_transactions": [as_record(r) for r in recent_tx_rows],
            "pending_invoices": pending_invoices_list,
        }
    }


@bp.get("/api/dashboard/summary")
@login_required
def dashboard_summary():
    today = today_local()
    year = request.args.get("year", type=int) or today.year
    month = request.args.get("month", type=int) or today.month

    if not (2000 <= year <= 2100):
        return jsonify(error="Geçersiz yıl parametresi."), 400
    if not (1 <= month <= 12):
        return jsonify(error="Geçersiz ay parametresi."), 400

    with db() as connection:
        report = load_report(connection, session["business_id"], *month_range(year, month), today)
    report["period"] = {
        "year": year,
        "month": month,
        "month_name": MONTH_NAMES_TR[month - 1],
        "period_string": f"{year}-{month:02d}",
    }
    return jsonify(report)
