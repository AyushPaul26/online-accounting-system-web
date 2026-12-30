"""Veritabanı bağlantısı ve eşzamanlı istek testleri."""

import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import server
from tests.helpers import sign_in

SCHEMA_PATH = ROOT_DIR / "database" / "schema.sql"


class DatabaseCase(unittest.TestCase):
    def setUp(self):
        fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        server.DB_PATH = Path(self.db_path)
        conn = self.connect()
        try:
            conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
            self.biz_id = conn.execute("INSERT INTO businesses (name) VALUES ('Test İşletmesi')").lastrowid
            conn.execute(
                "INSERT INTO users (username, password_hash, business_id, session_key) VALUES ('test', 'x', ?, 'test-key')",
                (self.biz_id,),
            )
            server.starter_categories(conn, self.biz_id)
            self.customer_id = conn.execute(
                "INSERT INTO customers (business_id, name) VALUES (?, 'Müşteri A.Ş.')", (self.biz_id,)
            ).lastrowid
            conn.commit()
        finally:
            conn.close()
        server.app.config["TESTING"] = True

    def tearDown(self):
        # Açık kalan bağlantı varsa Windows dosyayı sildirmez; hata bilerek yutulmaz.
        os.remove(self.db_path)

    def connect(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("PRAGMA foreign_keys = ON")
        return conn


class ConnectionLifecycleTests(DatabaseCase):
    def count_customers(self):
        conn = self.connect()
        try:
            return conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0]
        finally:
            conn.close()

    def add_customer(self, connection, name="Yeni"):
        connection.execute("INSERT INTO customers (business_id, name) VALUES (?, ?)", (self.biz_id, name))

    def assert_closed(self, connection):
        with self.assertRaisesRegex(sqlite3.ProgrammingError, "closed"):
            connection.execute("SELECT 1")

    def test_success_commits_and_closes(self):
        with server.db() as connection:
            self.add_customer(connection)
        self.assert_closed(connection)
        self.assertEqual(self.count_customers(), 2)

    def test_error_rolls_back_and_closes(self):
        with self.assertRaises(ValueError):
            with server.db() as connection:
                self.add_customer(connection)
                raise ValueError("geri al")
        self.assert_closed(connection)
        self.assertEqual(self.count_customers(), 1)

    def test_return_inside_block_commits_and_closes(self):
        def write():
            with server.db() as connection:
                self.add_customer(connection)
                return connection
        self.assert_closed(write())
        self.assertEqual(self.count_customers(), 2)


class ConcurrentWriteTests(DatabaseCase):
    """Bakiyeyi etkileyen yazma istekleri birbirinin eski verisiyle karar vermemeli."""

    def client(self):
        client = server.app.test_client()
        sign_in(client, self.biz_id)
        return client

    def invoice_payload(self, number="FTR-1", cents=10000):
        return {
            "customer_id": self.customer_id, "invoice_number": number,
            "issue_date": "2026-11-01", "due_date": "2026-11-30",
            "items": [{"description": "Hizmet", "quantity": 1, "unit_amount_cents": cents}],
        }

    def make_invoice(self, number="FTR-1"):
        res = self.client().post("/api/invoices", json=self.invoice_payload(number))
        self.assertEqual(res.status_code, 201)
        return res.get_json()["id"]

    def query(self, sql, *params):
        conn = self.connect()
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    def run_while_payment_is_uncommitted(self, invoice_id, send):
        """Send a request while another connection holds an uncommitted 40 TL payment."""
        other = self.connect()
        result = []
        thread = threading.Thread(target=lambda: result.append(send(self.client())))
        try:
            other.execute("BEGIN IMMEDIATE")
            other.execute(
                "INSERT INTO invoice_payments (business_id, invoice_id, amount_cents, payment_date) "
                "VALUES (?, ?, 4000, '2026-11-05')", (self.biz_id, invoice_id))
            other.execute("UPDATE invoices SET status = 'partially_paid' WHERE id = ?", (invoice_id,))
            thread.start()
            time.sleep(0.4)  # istek, tahsilat kesinleşmeden önce okuma noktasına varsın
            other.commit()
            thread.join()
        finally:
            other.close()
        return result[0]

    def test_parallel_payments_never_exceed_invoice_total(self):
        workers = 6
        for round_no in range(5):
            invoice_id = self.make_invoice(f"FTR-{round_no}")
            barrier = threading.Barrier(workers)
            statuses = []

            def pay():
                client = self.client()
                barrier.wait()
                res = client.post(f"/api/invoices/{invoice_id}/payments",
                                  json={"amount_cents": 10000, "payment_date": "2026-11-05"})
                statuses.append(res.status_code)

            threads = [threading.Thread(target=pay) for _ in range(workers)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

            paid = self.query("SELECT SUM(amount_cents) FROM invoice_payments WHERE invoice_id = ?", invoice_id)
            self.assertEqual(paid[0][0], 10000)
            self.assertEqual(statuses.count(201), 1, statuses)
            self.assertTrue(all(code in (201, 400, 409) for code in statuses), statuses)
            self.assertEqual(self.query("SELECT COUNT(*) FROM transactions")[0][0], round_no + 1)

    def test_payment_sees_a_concurrent_payment(self):
        invoice_id = self.make_invoice()
        res = self.run_while_payment_is_uncommitted(invoice_id, lambda client: client.post(
            f"/api/invoices/{invoice_id}/payments", json={"amount_cents": 10000, "payment_date": "2026-11-05"}))
        self.assertEqual(res.status_code, 400)

    def test_edit_is_rejected_when_a_payment_arrives_first(self):
        invoice_id = self.make_invoice()
        res = self.run_while_payment_is_uncommitted(invoice_id, lambda client: client.put(
            f"/api/invoices/{invoice_id}", json=self.invoice_payload(cents=100)))
        self.assertEqual(res.status_code, 400)
        items = self.query("SELECT unit_amount_cents FROM invoice_items WHERE invoice_id = ?", invoice_id)
        self.assertEqual(items, [(10000,)])

    def test_cancel_is_rejected_when_a_payment_arrives_first(self):
        invoice_id = self.make_invoice()
        res = self.run_while_payment_is_uncommitted(
            invoice_id, lambda client: client.post(f"/api/invoices/{invoice_id}/cancel"))
        self.assertEqual(res.status_code, 409)
        self.assertEqual(self.query("SELECT status FROM invoices WHERE id = ?", invoice_id), [("partially_paid",)])

    def test_delete_is_rejected_when_a_payment_arrives_first(self):
        invoice_id = self.make_invoice()
        res = self.run_while_payment_is_uncommitted(
            invoice_id, lambda client: client.delete(f"/api/invoices/{invoice_id}"))
        self.assertEqual(res.status_code, 409)

    def test_same_payment_cannot_be_deleted_twice(self):
        invoice_id = self.make_invoice()
        payment_id = self.client().post(
            f"/api/invoices/{invoice_id}/payments", json={"amount_cents": 10000, "payment_date": "2026-11-05"}
        ).get_json()["payment_id"]
        other = self.connect()
        result = []
        thread = threading.Thread(target=lambda: result.append(
            self.client().delete(f"/api/invoices/{invoice_id}/payments/{payment_id}")))
        try:
            other.execute("BEGIN IMMEDIATE")
            other.execute("DELETE FROM invoice_payments WHERE id = ?", (payment_id,))
            thread.start()
            time.sleep(0.4)
            other.commit()
            thread.join()
        finally:
            other.close()
        self.assertEqual(result[0].status_code, 404)

    def test_lock_timeout_returns_clear_json_error(self):
        invoice_id = self.make_invoice()
        other = self.connect()
        original = sqlite3.connect
        try:
            other.execute("BEGIN IMMEDIATE")
            with mock.patch.object(server.sqlite3, "connect", lambda path: original(path, timeout=0.05)):
                res = self.client().post(f"/api/invoices/{invoice_id}/payments",
                                         json={"amount_cents": 10000, "payment_date": "2026-11-05"})
        finally:
            other.close()
        self.assertEqual(res.status_code, 409)
        self.assertIn("meşgul", res.get_json()["error"])


if __name__ == "__main__":
    unittest.main()
