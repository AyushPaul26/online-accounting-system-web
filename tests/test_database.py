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
            "items": [{"description": "Hizmet", "quantity_milli": 1000, "unit_amount_cents": cents, "vat_rate": 0}],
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

    def send_together(self, sends):
        """Send all requests at the same moment and return their responses."""
        barrier = threading.Barrier(len(sends))
        responses = []

        def run(send):
            client = self.client()
            barrier.wait()
            responses.append(send(client))

        threads = [threading.Thread(target=run, args=(send,)) for send in sends]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(responses), len(sends))
        return responses

    def send_during_write(self, sql, params, send):
        """Send a request while another connection holds the given uncommitted write."""
        other = self.connect()
        result = []
        thread = threading.Thread(target=lambda: result.append(send(self.client())))
        try:
            other.execute("BEGIN IMMEDIATE")
            other.execute(sql, params)
            thread.start()
            time.sleep(0.4)  # istek, yazma kesinleşmeden önce okuma noktasına varsın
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

    IMPORT_RECORDS = [
        {"type": "income", "cents": 10000, "date": "2026-11-01", "category": "Ürün satışı", "description": "Bir"},
        {"type": "income", "cents": 20000, "date": "2026-11-02", "category": "Ürün satışı", "description": "İki"},
        {"type": "income", "cents": 30000, "date": "2026-11-03", "category": "Ürün satışı", "description": "Üç"},
    ]

    def test_parallel_imports_add_records_once(self):
        for round_no in range(5):
            responses = self.send_together(
                [lambda client: client.post("/api/transactions/import", json=self.IMPORT_RECORDS)] * 6)
            self.assertEqual(sorted(res.status_code for res in responses), [201] + [409] * 5)
            self.assertEqual(self.query("SELECT COUNT(*) FROM transactions")[0][0], 3)
            conn = self.connect()
            try:
                conn.execute("DELETE FROM transactions")
                conn.commit()
            finally:
                conn.close()

    def test_import_is_rejected_when_a_record_arrives_first(self):
        res = self.send_during_write(
            "INSERT INTO transactions (business_id, category_id, type, amount_cents, transaction_date, description) "
            "SELECT business_id, id, type, 500, '2026-11-01', 'Önce gelen' FROM categories "
            "WHERE business_id = ? AND type = 'income' LIMIT 1", (self.biz_id,),
            lambda client: client.post("/api/transactions/import", json=self.IMPORT_RECORDS))
        self.assertEqual(res.status_code, 409)
        self.assertIn("içe aktarma yapılmadı", res.get_json()["error"])
        self.assertEqual(self.query("SELECT description FROM transactions"), [("Önce gelen",)])

    def test_import_with_an_invalid_record_adds_nothing(self):
        records = self.IMPORT_RECORDS + [{**self.IMPORT_RECORDS[0], "cents": -1}]
        res = self.client().post("/api/transactions/import", json=records)
        self.assertEqual(res.status_code, 400)
        self.assertIn("Tutar", res.get_json()["error"])
        self.assertEqual(self.query("SELECT COUNT(*) FROM transactions")[0][0], 0)

    def test_parallel_invoices_with_the_same_number_get_a_clear_conflict(self):
        for round_no in range(5):
            number = f"FTR-{round_no}"
            responses = self.send_together(
                [lambda client: client.post("/api/invoices", json=self.invoice_payload(number))] * 6)
            self.assertEqual(sorted(res.status_code for res in responses), [201] + [409] * 5)
            for res in responses:
                if res.status_code == 409:
                    self.assertEqual(res.get_json()["error"], f"'{number}' numaralı fatura zaten mevcut.")
            count = self.query("SELECT COUNT(*) FROM invoices WHERE invoice_number = ?", number)
            self.assertEqual(count, [(1,)])

    def test_invoice_is_rejected_when_the_same_number_arrives_first(self):
        res = self.send_during_write(
            "INSERT INTO invoices (business_id, customer_id, invoice_number, issue_date, due_date, status) "
            "VALUES (?, ?, 'FTR-1', '2026-11-01', '2026-11-30', 'unpaid')", (self.biz_id, self.customer_id),
            lambda client: client.post("/api/invoices", json=self.invoice_payload("FTR-1")))
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.get_json()["error"], "'FTR-1' numaralı fatura zaten mevcut.")

    def test_parallel_renames_to_the_same_number_get_a_clear_conflict(self):
        invoice_ids = [self.make_invoice(f"FTR-{index}") for index in range(6)]
        for round_no in range(5):
            number = f"YENI-{round_no}"
            responses = self.send_together([
                lambda client, invoice_id=invoice_id: client.put(
                    f"/api/invoices/{invoice_id}", json=self.invoice_payload(number))
                for invoice_id in invoice_ids])
            self.assertEqual(sorted(res.status_code for res in responses), [200] + [409] * 5)
            for res in responses:
                if res.status_code == 409:
                    self.assertEqual(res.get_json()["error"], f"'{number}' numaralı başka bir fatura mevcut.")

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
