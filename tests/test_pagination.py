"""Listelerde sayfalama, işlem filtreleri ve müşteri seçenekleri (#58)."""

from contextlib import closing
import csv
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

from database.init_db import migrate_schema
from hesap.invoices import INVOICE_SELECT
import server
from tests.helpers import sign_in

SCHEMA = (ROOT_DIR / "database" / "schema.sql").read_text(encoding="utf-8")
TRANSACTIONS, CUSTOMERS, INVOICES = "/api/transactions", "/api/customers", "/api/invoices"
LISTS = (TRANSACTIONS, CUSTOMERS, INVOICES)
OPTIONS = "/api/customers/options"
TRANSACTIONS_CSV, INVOICES_CSV = "/api/reports/transactions/export", "/api/reports/invoices/export"


def as_tl(cents):
    return f"{cents // 100},{cents % 100:02d}"


class PaginationCase(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.addCleanup(os.remove, self.path)
        patcher = mock.patch.object(server, "DB_PATH", Path(self.path))
        patcher.start()
        self.addCleanup(patcher.stop)

        with closing(sqlite3.connect(self.path)) as conn:
            conn.executescript(SCHEMA)
            for business in (1, 2):
                conn.execute("INSERT INTO businesses (id, name) VALUES (?, ?)", (business, f"İşletme {business}"))
                conn.execute("INSERT INTO users (username, password_hash, business_id) VALUES (?, 'x', ?)",
                             (f"kullanici{business}", business))
            conn.executemany("INSERT INTO categories (id, business_id, name, type) VALUES (?, ?, ?, ?)", [
                (1, 1, "Satış", "income"), (2, 1, "Kira", "expense"), (3, 1, "Işıklandırma", "expense"),
                (9, 2, "Satış", "income"),
            ])
            # Eşit tarih ve adlar bilerek var: sıra yalnızca id ile belirlenir.
            conn.executemany("""
                INSERT INTO transactions (id, business_id, category_id, type, amount_cents, transaction_date, description)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, [
                (1, 1, 1, "income", 10001, "2026-10-31", "IŞIK İnşaat ödemesi"),
                (2, 1, 1, "income", 10002, "2026-11-01", "%50 indirimli satış"),
                (3, 1, 2, "expense", 10003, "2026-11-01", "Kasım_kirası"),
                (4, 1, 3, "expense", 10004, "2026-11-01", "Lamba"),
                (5, 1, 1, "income", 10005, "2026-11-01", "=Formül"),
                (6, 1, 2, "expense", 10006, "2026-11-30", "Aralık peşinatı"),
                (7, 1, 1, "income", 10007, "2026-12-01", "Tahsilat"),
                (99, 2, 9, "income", 99999, "2026-11-01", "Yabancı ışık"),
            ])
            conn.executemany("INSERT INTO customers (id, business_id, name, email, phone) VALUES (?, ?, ?, ?, ?)", [
                (1, 1, "Zeta", None, None), (2, 1, "Aynı Ad", "bir@ornek.com", None), (3, 1, "aynı ad", None, "0212"),
                (4, 1, "Aynı Ad", None, None), (5, 1, "Beta", None, None), (99, 2, "Aynı Ad", None, None),
            ])
            conn.executemany("""
                INSERT INTO invoices (id, business_id, customer_id, invoice_number, issue_date, due_date)
                VALUES (?, ?, ?, ?, ?, '2026-12-31')
            """, [
                (1, 1, 2, "FTR-1", "2026-11-01"), (2, 1, 3, "FTR-2", "2026-11-01"), (3, 1, 2, "FTR-3", "2026-10-01"),
                (4, 1, 5, "FTR-4", "2026-11-01"), (5, 1, 1, "FTR-5", "2026-12-01"), (99, 2, 99, "FTR-99", "2026-11-01"),
            ])
            conn.execute("""
                INSERT INTO invoice_items (invoice_id, description, quantity_milli, unit_amount_cents, vat_rate)
                SELECT id, 'Hizmet', 2000, 5000 + id, 20 FROM invoices
            """)
            conn.execute("""
                INSERT INTO invoice_payments (business_id, invoice_id, amount_cents, payment_date, transaction_id)
                VALUES (1, 5, 10007, '2026-12-01', 7)
            """)
            conn.commit()
        self.client = server.app.test_client()
        sign_in(self.client, 1)

    def get(self, url, **query):
        res = self.client.get(url, query_string=query)
        self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
        return res.get_json()

    def assert_rejected(self, url, **query):
        with self.subTest(url=url, **query):
            res = self.client.get(url, query_string=query)
            self.assertEqual(res.status_code, 400)
            self.assertTrue(res.get_json()["error"])

    def assert_pages_match_full_list(self, url, **filters):
        """The pages put together must equal the plain list, for every page size."""
        full = self.get(url, **filters)
        self.assertIsInstance(full, list)
        for limit in range(1, len(full) + 2):
            with self.subTest(url=url, limit=limit, **filters):
                collected = []
                for page in range(1, len(full) // limit + 2):
                    body = self.get(url, limit=limit, page=page, **filters)
                    self.assertEqual({key: body[key] for key in body if key != "items"},
                                     {"total": len(full), "page": page, "limit": limit})
                    self.assertLessEqual(len(body["items"]), limit)
                    collected += body["items"]
                self.assertEqual(collected, full)
        return full


class PageTests(PaginationCase):
    def test_pages_together_equal_the_full_list(self):
        for url, ids in ((TRANSACTIONS, [7, 6, 5, 4, 3, 2, 1]), (CUSTOMERS, [2, 3, 4, 5, 1]), (INVOICES, [5, 4, 2, 1, 3])):
            self.assertEqual([row["id"] for row in self.assert_pages_match_full_list(url)], ids)

    def test_pages_of_a_filtered_list(self):
        for url, filters, ids in (
            (TRANSACTIONS, {"month": "2026-11", "type": "expense"}, [6, 4, 3]),
            (TRANSACTIONS, {"q": "ışık"}, [4, 1]),
            (CUSTOMERS, {"q": "AYNI"}, [2, 3, 4]),
            (INVOICES, {"month": "2026-11", "q": "aynı"}, [2, 1]),
            (INVOICES, {"q": "yok"}, []),
        ):
            self.assertEqual([row["id"] for row in self.assert_pages_match_full_list(url, **filters)], ids)

    def test_each_parameter_has_a_default(self):
        for url in LISTS:
            with self.subTest(url):
                full = self.get(url)
                self.assertEqual(self.get(url, page=1), {"items": full, "total": len(full), "page": 1, "limit": 50})
                self.assertEqual(self.get(url, limit=2), {"items": full[:2], "total": len(full), "page": 1, "limit": 2})

    def test_page_after_the_last_one_is_empty(self):
        for url in LISTS:
            total = len(self.get(url))
            for page in (total + 1, 2**63 - 1, 2**63, 10**30, int("9" * 4000)):
                with self.subTest(url=url, page=str(page)[:20]):
                    self.assertEqual(self.get(url, page=page, limit=1),
                                     {"items": [], "total": total, "page": page, "limit": 1})

    def test_limit_boundaries(self):
        for url in LISTS:
            for limit in (1, 200):
                self.assertEqual(self.get(url, limit=limit)["limit"], limit)
            for value in ("0", "-1", "201", "abc", "1.5", "", " ", "1e2", "²", "٣", "1_0", "+1", "9" * 5000):
                self.assert_rejected(url, limit=value)

    def test_invalid_page(self):
        for url in LISTS:
            for value in ("0", "-1", "abc", "1.5", "", "²", "1_0", "9" * 5000):
                self.assert_rejected(url, page=value)

    def test_other_business_is_never_counted(self):
        sign_in(self.client, 2)
        for url in LISTS:
            with self.subTest(url):
                body = self.get(url, limit=10)
                self.assertEqual(([row["id"] for row in body["items"]], body["total"]), ([99], 1))
        self.assertEqual(self.get(TRANSACTIONS, q="kira", page=1)["total"], 0)

    def test_session_is_required(self):
        client = server.app.test_client()
        for url in (*LISTS, OPTIONS):
            for query in ({}, {"page": 1}, {"limit": "abc"}):
                with self.subTest(url=url, **query):
                    self.assertEqual(client.get(url, query_string=query).status_code, 401)


class TransactionFilterTests(PaginationCase):
    def assert_found(self, expected_ids, **filters):
        """Check the list, and that the CSV holds the same records in the same order."""
        with self.subTest(**filters):
            rows = self.get(TRANSACTIONS, **filters)
            self.assertEqual([row["id"] for row in rows], expected_ids)
            res = self.client.get(TRANSACTIONS_CSV, query_string=filters)
            self.assertEqual(res.status_code, 200)
            lines = list(csv.reader(io.StringIO(res.data.decode("utf-8-sig"), newline=""), delimiter=";"))
            self.assertEqual(lines[1:], [[
                row["date"], {"income": "Gelir", "expense": "Gider"}[row["type"]], server.csv_text(row["category"]),
                server.csv_text(row["description"]), as_tl(row["cents"]), "TRY", "", "",
            ] for row in rows])

    def test_empty_parameters_are_ignored(self):
        for empty in ("", "  "):
            self.assert_found([7, 6, 5, 4, 3, 2, 1], q=empty, type=empty, month=empty)

    def test_type_and_month(self):
        self.assert_found([7, 5, 2, 1], type="income")
        self.assert_found([6, 4, 3], type="expense")
        self.assert_found([6, 5, 4, 3, 2], month="2026-11")
        self.assert_found([], month="2025-11")

    def test_search_in_description_and_category_with_turkish_letters(self):
        for text in ("ışık", "IŞIK", "işik", " İŞİK "):
            self.assert_found([4, 1], q=text)      # 4: kategori, 1: açıklama
        self.assert_found([1], q="INŞAAT")
        self.assert_found([3], q="kirası")
        self.assert_found([6, 3], q="KİRA")

    def test_search_treats_like_wildcards_as_text(self):
        self.assert_found([2], q="%")
        self.assert_found([3], q="_")
        self.assert_found([], q="L_mba")
        self.assert_found([], q="\\")
        self.assert_found([], q="' OR 1=1 --")

    def test_filters_are_combined(self):
        self.assert_found([4], q="ışık", type="expense")
        self.assert_found([1], q="ışık", month="2026-10")
        self.assert_found([], q="ışık", type="income", month="2026-11")

    def test_other_business_is_never_included(self):
        self.assert_found([], q="Yabancı")
        sign_in(self.client, 2)
        self.assert_found([99], q="ışık", type="income", month="2026-11")

    def test_invalid_type_is_rejected(self):
        for url in (TRANSACTIONS, TRANSACTIONS_CSV):
            for value in ("bogus", "INCOME", "income' OR '1'='1"):
                self.assert_rejected(url, type=value)

    def test_invalid_month_is_rejected_everywhere(self):
        for url in (TRANSACTIONS, TRANSACTIONS_CSV, INVOICES, INVOICES_CSV):
            for value in ("2026", "2026-1", "2026-13", "2026-00", "0000-01", "2026-11-01", "202611", "%", "2026-W1", "kasım"):
                self.assert_rejected(url, month=value)


class CustomerOptionTests(PaginationCase):
    def test_all_customers_in_list_order(self):
        self.assertEqual(self.get(OPTIONS), [{"id": row["id"], "name": row["name"]} for row in self.get(CUSTOMERS)])
        self.assertEqual([row["id"] for row in self.get(OPTIONS)], [2, 3, 4, 5, 1])

    def test_other_business_is_not_included(self):
        sign_in(self.client, 2)
        self.assertEqual(self.get(OPTIONS), [{"id": 99, "name": "Aynı Ad"}])


class InvoiceItemIndexTests(PaginationCase):
    """Dizin olmadan her faturanın toplamı için bütün kalemler taranır."""

    NAME = "idx_invoice_items_invoice"

    def dump(self):
        with closing(sqlite3.connect(self.path)) as conn:
            return sorted(" ".join(line.split()) for line in conn.iterdump())

    def test_old_database_gets_the_index_and_keeps_its_records(self):
        expected = self.dump()
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute(f"DROP INDEX {self.NAME}")
            conn.commit()
        self.assertEqual(len(self.dump()), len(expected) - 1)
        invoices = self.get(INVOICES)
        for _ in range(2):   # ikinci açılış bir şey değiştirmez
            server.ensure_database_schema()
            self.assertEqual(self.dump(), expected)
        self.assertEqual(self.get(INVOICES), invoices)

    def test_invoice_list_uses_the_index(self):
        with closing(sqlite3.connect(self.path)) as conn:
            plan = " ".join(row[3] for row in conn.execute(f"EXPLAIN QUERY PLAN {INVOICE_SELECT}"))
        self.assertIn(self.NAME, plan)
        self.assertNotIn("SCAN invoice_items", plan)

    def test_empty_file_is_left_alone(self):
        with closing(sqlite3.connect(":memory:")) as conn:
            migrate_schema(conn)
            self.assertEqual(list(conn.execute("SELECT name FROM sqlite_master")), [])


if __name__ == "__main__":
    unittest.main()
