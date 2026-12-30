"""Tarih hesapları sunucunun saat diliminden bağımsız, Türkiye saatine göre yapılmalı."""

import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import server
from tests.helpers import sign_in

SCHEMA_PATH = ROOT_DIR / "database" / "schema.sql"


def freeze(utc_now):
    """Make server.py see this UTC instant as the current time."""
    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return utc_now.astimezone(tz)
    return mock.patch.object(server, "datetime", FrozenDatetime)


class TurkeyDateTests(unittest.TestCase):
    def setUp(self):
        fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.addCleanup(os.remove, self.db_path)
        server.DB_PATH = Path(self.db_path)
        conn = sqlite3.connect(self.db_path)
        try:
            conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
            biz_id = conn.execute("INSERT INTO businesses (name) VALUES ('Test')").lastrowid
            conn.execute(
                "INSERT INTO users (username, password_hash, business_id, session_key) VALUES ('test', 'x', ?, 'test-key')",
                (biz_id,),
            )
            server.starter_categories(conn, biz_id)
            customer_id = conn.execute(
                "INSERT INTO customers (business_id, name) VALUES (?, 'Müşteri')", (biz_id,)).lastrowid
            conn.commit()
        finally:
            conn.close()
        server.app.config["TESTING"] = True
        self.client = server.app.test_client()
        sign_in(self.client, biz_id)
        res = self.client.post("/api/invoices", json={
            "customer_id": customer_id, "invoice_number": "FTR-1",
            "issue_date": "2026-03-01", "due_date": "2026-03-31",
            "items": [{"description": "Hizmet", "quantity_milli": 1000, "unit_amount_cents": 10000, "vat_rate": 0}],
        })
        self.invoice_url = f"/api/invoices/{res.get_json()['id']}"

    def test_day_changes_at_midnight_in_turkey(self):
        with freeze(datetime(2026, 3, 31, 20, 59, tzinfo=timezone.utc)):
            self.assertEqual(server.today_local(), date(2026, 3, 31))
        with freeze(datetime(2026, 3, 31, 21, 0, tzinfo=timezone.utc)):
            self.assertEqual(server.today_local(), date(2026, 4, 1))

    def test_overdue_and_default_period_follow_turkey_date(self):
        # UTC'de hâlâ 31 Mart, Türkiye'de 1 Nisan 00.30
        with freeze(datetime(2026, 3, 31, 21, 30, tzinfo=timezone.utc)):
            self.assertTrue(self.client.get(self.invoice_url).get_json()["is_overdue"])
            self.assertEqual(len(self.client.get("/api/invoices?status=overdue").get_json()), 1)
            summary = self.client.get("/api/dashboard/summary").get_json()
            self.assertEqual(summary["period"]["period_string"], "2026-04")
            self.assertEqual(summary["cards"]["overdue_receivables_cents"], 10000)
            pdf = self.client.get("/api/reports/summary/pdf")
            self.assertIn("mali_ozet_2026_04.pdf", pdf.headers["Content-Disposition"])
            csv_file = self.client.get("/api/reports/invoices/export")
            self.assertIn("2026-04-01", csv_file.headers["Content-Disposition"])
        with freeze(datetime(2026, 3, 31, 20, 30, tzinfo=timezone.utc)):
            self.assertFalse(self.client.get(self.invoice_url).get_json()["is_overdue"])

    def test_missing_timezone_database_falls_back_to_utc_plus_3(self):
        with mock.patch.object(server, "ZoneInfo", side_effect=server.ZoneInfoNotFoundError("yok")):
            zone = server.load_app_timezone()
        self.assertEqual(datetime(2026, 7, 1, tzinfo=zone).utcoffset(), timedelta(hours=3))

    def test_future_payment_is_rejected(self):
        def pay(day):
            return self.client.post(f"{self.invoice_url}/payments", json={"amount_cents": 100, "payment_date": day})
        # Türkiye'de 1 Nisan, UTC'de 31 Mart
        with freeze(datetime(2026, 3, 31, 21, 30, tzinfo=timezone.utc)):
            for day in ("2026-04-02", "2099-01-01"):
                res = pay(day)
                self.assertEqual(res.status_code, 400)
                self.assertIn("ileri", res.get_json()["error"])
            self.assertEqual(self.client.get("/api/transactions").get_json(), [])
            self.assertEqual(pay("2026-04-01").status_code, 201)

    def test_payment_before_issue_date_is_rejected(self):
        def pay(day):
            return self.client.post(f"{self.invoice_url}/payments", json={"amount_cents": 100, "payment_date": day})
        for day in ("2026-02-28", "1999-01-01"):
            res = pay(day)
            self.assertEqual(res.status_code, 400)
            self.assertIn("fatura tarihinden", res.get_json()["error"])
        self.assertEqual(self.client.get("/api/transactions").get_json(), [])
        self.assertEqual(self.client.get(self.invoice_url).get_json()["status"], "unpaid")
        self.assertEqual(pay("2026-03-01").status_code, 201)


if __name__ == "__main__":
    unittest.main()
