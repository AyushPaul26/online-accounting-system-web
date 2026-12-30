"""Fatura listesi ile fatura CSV'sinin ortak filtreleri (#59)."""

from contextlib import closing
import csv
from datetime import date, timedelta
import io
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import server
from tests.helpers import sign_in

TODAY = date(2026, 11, 15)
LIST_URL, CSV_URL = "/api/invoices", "/api/reports/invoices/export"
STATUS_LABELS = {"unpaid": "Ödenmedi", "partially_paid": "Kısmi Ödendi", "paid": "Ödendi", "cancelled": "İptal Edildi"}


def as_tl(cents):
    return f"{cents // 100},{cents % 100:02d}"


class InvoiceFilterTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.addCleanup(os.remove, self.path)
        for name, value in (("DB_PATH", Path(self.path)), ("today_local", lambda: TODAY)):
            patcher = mock.patch.object(server, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

        with closing(sqlite3.connect(self.path)) as conn:
            conn.executescript((ROOT_DIR / "database" / "schema.sql").read_text(encoding="utf-8"))
            for business in (1, 2):
                conn.execute("INSERT INTO businesses (id, name) VALUES (?, ?)", (business, f"İşletme {business}"))
                conn.execute("INSERT INTO users (username, password_hash, business_id) VALUES (?, 'x', ?)",
                             (f"kullanici{business}", business))
            conn.executemany("INSERT INTO customers (id, business_id, name) VALUES (?, ?, ?)", [
                (1, 1, "IŞIK İnşaat"), (2, 1, "%50 İndirim_Market"), (3, 1, "=Formül Ltd."), (9, 2, "IŞIK Yabancı"),
            ])
            conn.executemany("""
                INSERT INTO invoices (id, business_id, customer_id, invoice_number, issue_date, due_date, status)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, [
                (1, 1, 1, "FTR-001", "2026-10-01", "2026-10-31", "unpaid"),
                (2, 1, 1, "FTR-002", "2026-10-01", "2026-11-01", "partially_paid"),
                (3, 1, 2, "ŞİŞLİ_3", "2026-11-02", "2026-11-14", "paid"),
                (4, 1, 2, "ŞİŞLİ-4", "2026-11-03", "2026-11-15", "unpaid"),
                (5, 1, 3, "%5", "2026-11-04", "2026-11-30", "cancelled"),
                (6, 1, 3, "FTR-006", "2026-09-04", "2026-12-01", "unpaid"),
                (9, 2, 9, "FTR-999", "2026-10-01", "2026-10-31", "unpaid"),
            ])
            conn.execute("""
                INSERT INTO invoice_items (invoice_id, description, quantity_milli, unit_amount_cents, vat_rate)
                SELECT id, 'Hizmet', 1000, 10000 + id, 20 FROM invoices
            """)
            conn.execute("""
                INSERT INTO invoice_payments (business_id, invoice_id, amount_cents, payment_date)
                VALUES (1, 2, 2500, '2026-11-05')
            """)
            conn.commit()
        self.client = server.app.test_client()
        sign_in(self.client, 1)

    def fetch(self, filters):
        """Invoices for ``filters``; also checks that the CSV holds the same ones in the same order."""
        res = self.client.get(LIST_URL, query_string=filters)
        self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
        rows = res.get_json()

        res = self.client.get(CSV_URL, query_string=filters)
        self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
        lines = list(csv.reader(io.StringIO(res.data.decode("utf-8-sig"), newline=""), delimiter=";"))
        self.assertEqual(lines[0][0], "Fatura No")
        self.assertEqual(lines[1:], [[
            server.csv_text(row["invoice_number"]), server.csv_text(row["customer_name"]),
            row["issue_date"], row["due_date"], STATUS_LABELS[row["status"]],
            as_tl(row["total_cents"]), as_tl(row["paid_cents"]), as_tl(row["refunded_cents"]),
            as_tl(row["remaining_cents"]), "TRY", "", "", "", "", "",
        ] for row in rows])
        return rows

    def assert_found(self, expected_ids, **filters):
        with self.subTest(**filters):
            self.assertEqual([row["id"] for row in self.fetch(filters)], expected_ids)

    def test_no_filter_returns_everything_newest_first(self):
        self.assert_found([5, 4, 3, 2, 1, 6])

    def test_empty_parameters_are_ignored(self):
        for empty in ("", "  "):
            self.assert_found([5, 4, 3, 2, 1, 6], q=empty, customer_id=empty, status=empty, month=empty,
                              due_from=empty, due_to=empty)

    def test_search_with_turkish_letters(self):
        for text in ("ışık", "IŞIK", "işik", "İnşaat", "INŞAAT"):
            self.assert_found([2, 1], q=text)
        for text in ("şişli", "ŞİŞLİ", "ŞIŞLI"):
            self.assert_found([4, 3], q=text)
        self.assert_found([2, 1, 6], q="ftr-00")
        self.assert_found([], q="yok böyle bir kayıt")

    def test_search_treats_like_wildcards_as_text(self):
        self.assert_found([5, 4, 3], q="%")
        self.assert_found([4, 3], q="%50")
        self.assert_found([4, 3], q="_")
        self.assert_found([3], q="ŞLİ_")
        self.assert_found([], q="F_R")
        self.assert_found([], q="\\")
        self.assert_found([], q="' OR 1=1 --")

    def test_customer(self):
        self.assert_found([2, 1], customer_id=1)
        self.assert_found([5, 6], customer_id=3)
        for unknown in (0, 12345, "9" * 30):
            self.assert_found([], customer_id=unknown)

    def test_status(self):
        self.assert_found([4, 1, 6], status="unpaid")
        self.assert_found([2], status="partially_paid")
        self.assert_found([3], status="paid")
        self.assert_found([5], status="cancelled")

    def test_overdue_means_open_and_past_due(self):
        """Ödenmiş (3) ve vadesi bugün olan (4) fatura gecikmiş sayılmaz."""
        self.assert_found([2, 1], status="overdue")
        self.assertEqual([row["id"] for row in self.fetch({}) if row["is_overdue"]], [2, 1])
        with mock.patch.object(server, "today_local", lambda: TODAY + timedelta(days=1)):
            self.assert_found([4, 2, 1], status="overdue")

    def test_month_filters_by_issue_date(self):
        self.assert_found([2, 1], month="2026-10")
        self.assert_found([], month="2025-10")

    def test_due_date_limits_are_inclusive(self):
        self.assert_found([5, 4, 3, 2, 6], due_from="2026-11-01")
        self.assert_found([5, 4, 3, 6], due_from="2026-11-02")
        self.assert_found([5, 4, 3, 2, 1], due_to="2026-11-30")
        self.assert_found([4, 3, 2, 1], due_to="2026-11-29")
        self.assert_found([5, 4, 3, 2], due_from="2026-11-01", due_to="2026-11-30")
        self.assert_found([4], due_from="2026-11-15", due_to="2026-11-15")
        self.assert_found([], due_from="2026-11-30", due_to="2026-11-01")

    def test_filters_are_combined(self):
        self.assert_found([1], q="ışık", customer_id=1, status="overdue", month="2026-10",
                          due_from="2026-10-31", due_to="2026-10-31")
        self.assert_found([4], q="şişli", status="unpaid")
        self.assert_found([], q="şişli", customer_id=1)
        # Aramadaki OR diğer koşulları devre dışı bırakmamalı.
        self.assert_found([6], q="ftr", customer_id=3)

    def test_other_business_is_never_included(self):
        self.assert_found([], customer_id=9)
        self.assert_found([], q="Yabancı")
        self.assert_found([], q="FTR-999")
        sign_in(self.client, 2)
        self.assert_found([9])
        self.assert_found([9], q="ftr", status="overdue", due_to="2026-10-31")
        self.assert_found([], customer_id=1)

    def test_invalid_filters_are_rejected_by_both_endpoints(self):
        cases = [("status", value, "durum") for value in ("bogus", "UNPAID", "paid' OR '1'='1")]
        cases += [("customer_id", value, "müşteri") for value in ("abc", "1abc", "1.5", "-1", "1 OR 1=1", "²", "1_0")]
        for name in ("due_from", "due_to"):
            cases += [(name, value, "YYYY-AA-GG") for value in
                      ("dün", "2026-02-30", "2026-13-01", "20261101", "2026-W45-1", "2026-11", "01.11.2026", "%")]
        for url in (LIST_URL, CSV_URL):
            for name, value, message in cases:
                with self.subTest(url=url, name=name, value=value):
                    res = self.client.get(url, query_string={name: value})
                    self.assertEqual(res.status_code, 400)
                    self.assertIn(message, res.get_json()["error"])

    def test_csv_still_neutralizes_formulas(self):
        text = self.client.get(CSV_URL, query_string={"customer_id": 3}).data.decode("utf-8-sig")
        self.assertIn(";'=Formül Ltd.;", text)

    def test_both_endpoints_need_a_session(self):
        for url in (LIST_URL, CSV_URL):
            self.assertEqual(server.app.test_client().get(url, query_string={"due_from": "x"}).status_code, 401)


if __name__ == "__main__":
    unittest.main()
