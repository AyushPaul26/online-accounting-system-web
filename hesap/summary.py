"""Dashboard figures."""

from flask import Blueprint, jsonify, request, session

from hesap.dates import today_local
from hesap.db import db
from hesap.invoices import INVOICE_AMOUNTS_SQL
from hesap.pdf import MONTH_NAMES_TR
from hesap.security import login_required
from hesap.transactions import as_record


bp = Blueprint("summary", __name__)


@bp.get("/api/dashboard/summary")
@login_required
def dashboard_summary():
    today = today_local()
    year_param = request.args.get("year", type=int) or today.year
    month_param = request.args.get("month", type=int) or today.month

    if not (2000 <= year_param <= 2100):
        return jsonify(error="Geçersiz yıl parametresi."), 400
    if not (1 <= month_param <= 12):
        return jsonify(error="Geçersiz ay parametresi."), 400

    month_str = f"{year_param}-{month_param:02d}"
    year_str = f"{year_param}"
    business_id = session["business_id"]
    today_iso = today.isoformat()

    with db() as connection:
        # 1. Seçilen Ay İçin Toplam Gelir ve Gider
        rows_month = connection.execute("""
            SELECT type, COALESCE(SUM(amount_cents), 0) AS total
            FROM transactions
            WHERE business_id = ? AND transaction_date LIKE ?
            GROUP BY type
        """, (business_id, f"{month_str}-%")).fetchall()

        month_income = 0
        month_expense = 0
        for r in rows_month:
            if r["type"] == "income":
                month_income = r["total"]
            elif r["type"] == "expense":
                month_expense = r["total"]
        month_net = month_income - month_expense

        # 2. Bekleyen Tahsilatlar (Bugün itibarıyla tüm ödeme bekleyen faturaların toplam bakiyesi)
        pending_rows = connection.execute(f"""
            SELECT 
                i.id, i.due_date,
                {INVOICE_AMOUNTS_SQL},
                COALESCE((SELECT SUM(amount_cents) FROM invoice_payments WHERE invoice_id = i.id), 0) AS paid_cents
            FROM invoices i
            WHERE i.business_id = ? AND i.status IN ('unpaid', 'partially_paid')
        """, (business_id,)).fetchall()

        pending_receivables_cents = 0
        overdue_receivables_cents = 0
        for p in pending_rows:
            remaining = max(0, p["total_cents"] - p["paid_cents"])
            pending_receivables_cents += remaining
            if p["due_date"] < today_iso:
                overdue_receivables_cents += remaining

        # 3. Yıllık 12 Ay Zaman Serisi (Chart.js için aylık gelir/gider/kar-zarar karşılaştırması)
        monthly_series = []
        for m_idx in range(1, 13):
            monthly_series.append({
                "month": f"{m_idx:02d}",
                "month_name": MONTH_NAMES_TR[m_idx - 1],
                "income_cents": 0,
                "expense_cents": 0,
                "net_cents": 0,
            })

        year_rows = connection.execute("""
            SELECT 
                CAST(strftime('%m', transaction_date) AS INTEGER) AS m,
                type,
                SUM(amount_cents) AS total
            FROM transactions
            WHERE business_id = ? AND transaction_date LIKE ?
            GROUP BY m, type
        """, (business_id, f"{year_str}-%")).fetchall()

        for yr in year_rows:
            m_num = yr["m"]
            if 1 <= m_num <= 12:
                if yr["type"] == "income":
                    monthly_series[m_num - 1]["income_cents"] = yr["total"]
                elif yr["type"] == "expense":
                    monthly_series[m_num - 1]["expense_cents"] = yr["total"]
                monthly_series[m_num - 1]["net_cents"] = (
                    monthly_series[m_num - 1]["income_cents"] - monthly_series[m_num - 1]["expense_cents"]
                )

        # 4. Seçilen Ayın Gider Dağılımı (Kategori Bazında Halka / Pasta Grafiği İçin)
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
            pct = round((cr["total_cents"] / month_expense * 100), 1) if month_expense > 0 else 0.0
            categories_breakdown.append({
                "category": cr["category"],
                "cents": cr["total_cents"],
                "percentage": pct,
            })

        # 5. Seçilen ayın en son 5 finansal hareketi
        recent_tx_rows = connection.execute("""
            SELECT t.id, t.type, t.amount_cents, t.transaction_date,
                   t.description, c.name AS category
            FROM transactions t
            JOIN categories c ON c.id = t.category_id
            WHERE t.business_id = ? AND t.transaction_date LIKE ?
            ORDER BY t.transaction_date DESC, t.id DESC
            LIMIT 5
        """, (business_id, f"{month_str}-%")).fetchall()

        # 6. Tahsilat Bekleyen İlk 5 Fatura (Vadesi geçenler ve vadesi en yakın olanlar)
        pending_inv_rows = connection.execute(f"""
            SELECT 
                i.id, i.invoice_number, c.name AS customer_name, i.due_date, i.status,
                {INVOICE_AMOUNTS_SQL},
                COALESCE((SELECT SUM(amount_cents) FROM invoice_payments WHERE invoice_id = i.id), 0) AS paid_cents
            FROM invoices i
            JOIN customers c ON c.id = i.customer_id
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
                "remaining_cents": rem,
                "is_overdue": pir["due_date"] < today_iso,
            })

    return jsonify({
        "period": {
            "year": year_param,
            "month": month_param,
            "month_name": MONTH_NAMES_TR[month_param - 1],
            "period_string": month_str,
        },
        "cards": {
            "income_cents": month_income,
            "expense_cents": month_expense,
            "net_cents": month_net,
            "pending_receivables_cents": pending_receivables_cents,
            "overdue_receivables_cents": overdue_receivables_cents,
        },
        "charts": {
            "monthly_series": monthly_series,
            "categories_breakdown": categories_breakdown,
        },
        "lists": {
            "recent_transactions": [as_record(r) for r in recent_tx_rows],
            "pending_invoices": pending_invoices_list,
        }
    })
