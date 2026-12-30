"""Geçersiz istek gövdeleri ve /api/* hata yanıtlarının JSON olması."""

import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import server
from tests.helpers import sign_in

SCHEMA_PATH = ROOT_DIR / "database" / "schema.sql"


class ApiErrorTests(unittest.TestCase):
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
            conn.commit()
        finally:
            conn.close()
        server.app.config["TESTING"] = True
        self.client = server.app.test_client()
        sign_in(self.client, biz_id)

    def assert_json_error(self, response, status):
        self.assertEqual(response.status_code, status, response.data[:200])
        self.assertTrue(response.is_json, response.content_type)
        self.assertTrue(response.get_json()["error"])

    def test_non_object_bodies_return_400(self):
        endpoints = [
            ("POST", "/api/auth/login"), ("POST", "/api/auth/register"),
            ("POST", "/api/invoices/1/payments"),
            ("POST", "/api/transactions"), ("PUT", "/api/transactions/1"), ("POST", "/api/transactions/import"),
            ("POST", "/api/customers"), ("PUT", "/api/customers/1"),
            ("POST", "/api/invoices"), ("PUT", "/api/invoices/1"),
        ]
        for method, url in endpoints:
            for body in ('["x"]', '"metin"', "5", "true", "null", "{bozuk"):
                with self.subTest(url=url, method=method, body=body):
                    server.clear_rate_limits()
                    res = self.client.open(url, method=method, data=body, content_type="application/json")
                    self.assert_json_error(res, 400)
        for url in ("/api/auth/login", "/api/auth/register", "/api/invoices/1/payments"):
            with self.subTest(url=url, body="[]"):
                server.clear_rate_limits()
                self.assert_json_error(self.client.post(url, json=[]), 400)

    def test_unknown_api_path_and_wrong_method_return_json(self):
        self.assert_json_error(self.client.get("/api/yok"), 404)
        res = self.client.delete("/api/customers")
        self.assert_json_error(res, 405)
        self.assertIn("GET", res.headers["Allow"])

    def test_unexpected_error_returns_json_without_details(self):
        # Hata ayıklama kipinde (yerel çalıştırma) de HTML yerine JSON dönmeli.
        for debug in (False, True):
            for error in (RuntimeError("gizli ayrıntı"), sqlite3.OperationalError("no such table: gizli")):
                with self.subTest(debug=debug, error=error), \
                        mock.patch.dict(server.app.config, {"DEBUG": debug}), \
                        mock.patch.object(server, "as_customer", side_effect=error), \
                        self.assertLogs(server.app.logger, "ERROR"):
                    res = self.client.post("/api/customers", json={"name": "Deneme"})
                    self.assert_json_error(res, 500)
                    self.assertNotIn("gizli", res.get_data(as_text=True))

    def test_pages_outside_api_keep_html_errors(self):
        res = self.client.get("/yok")
        self.assertEqual(res.status_code, 404)
        self.assertEqual(res.mimetype, "text/html")


if __name__ == "__main__":
    unittest.main()
