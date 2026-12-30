"""Veritabanı bağlantısı ve eşzamanlı istek testleri."""

import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import server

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


if __name__ == "__main__":
    unittest.main()
