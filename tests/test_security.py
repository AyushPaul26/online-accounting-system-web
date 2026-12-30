"""Automated security tests for Rate Limiting, Session Cookie Flags, and HTTP Security Headers."""

import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from database.init_db import hash_password, migrate_schema
import server


class SecurityHardeningTestCase(unittest.TestCase):
    def setUp(self):
        self.temp_db_fd, self.temp_db_path = tempfile.mkstemp(suffix=".db")
        os.close(self.temp_db_fd)
        server.DB_PATH = Path(self.temp_db_path)

        schema_path = ROOT_DIR / "database" / "schema.sql"
        conn = sqlite3.connect(self.temp_db_path)
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.executescript(schema_path.read_text(encoding="utf-8"))
            cur = conn.execute("INSERT INTO businesses (name) VALUES (?)", ("Güvenlik Test İşletmesi",))
            self.biz_id = cur.lastrowid
            conn.execute(
                "INSERT INTO users (username, password_hash, business_id) VALUES (?, ?, ?)",
                ("sec_user", hash_password("dogru_sifre_123"), self.biz_id),
            )
            server.starter_categories(conn, self.biz_id)
            conn.commit()
        finally:
            conn.close()

        server.app.config["TESTING"] = True
        server.clear_rate_limits()
        self.client = server.app.test_client()

    def tearDown(self):
        server.clear_rate_limits()
        try:
            if os.path.exists(self.temp_db_path):
                os.remove(self.temp_db_path)
        except OSError:
            pass

    def test_security_headers_and_session_cookie_flags(self):
        """Yanıt başlıkları ve oturum çerezi (HttpOnly, SameSite=Lax) güvenli olmalı."""
        self.assertTrue(server.app.config["SESSION_COOKIE_HTTPONLY"])
        self.assertEqual(server.app.config["SESSION_COOKIE_SAMESITE"], "Lax")

        res = self.client.post("/api/auth/login", json={"username": "sec_user", "password": "dogru_sifre_123"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(res.headers.get("X-Frame-Options"), "SAMEORIGIN")
        self.assertEqual(res.headers.get("Referrer-Policy"), "strict-origin-when-cross-origin")

        cookie_header = res.headers.get("Set-Cookie", "")
        self.assertIn("HttpOnly", cookie_header)
        self.assertIn("SameSite=Lax", cookie_header)

    def test_login_rate_limiting_blocks_brute_force(self):
        """Arka arkaya yapılan çok sayıda giriş denemesinde 429 Too Many Requests dönmeli."""
        max_attempts = server.AUTH_RATE_LIMIT_MAX_ATTEMPTS
        for _ in range(max_attempts):
            r = self.client.post("/api/auth/login", json={"username": "sec_user", "password": "yanlis"})
            self.assertEqual(r.status_code, 401)

        # Limit aşıldığında (11. deneme) doğru şifre bile olsa 429 dönmeli
        blocked_res = self.client.post("/api/auth/login", json={"username": "sec_user", "password": "dogru_sifre_123"})
        self.assertEqual(blocked_res.status_code, 429)
        self.assertIn("Retry-After", blocked_res.headers)
        self.assertIn("Çok fazla deneme", blocked_res.get_json().get("error", ""))


class SessionBindingTests(unittest.TestCase):
    """Oturum çerezi, veritabanındaki kullanıcıya ve işletmeye bağlı olmalı (#37)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        server.DB_PATH = Path(self.tmp.name) / "hesap.db"
        server.app.config["TESTING"] = True
        server.clear_rate_limits()
        self.create_database()

    def tearDown(self):
        server.clear_rate_limits()
        self.tmp.cleanup()

    def create_database(self):
        conn = sqlite3.connect(server.DB_PATH)
        conn.executescript((ROOT_DIR / "database" / "schema.sql").read_text(encoding="utf-8"))
        conn.close()

    def execute(self, sql, params=()):
        conn = sqlite3.connect(server.DB_PATH)
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            rows = conn.execute(sql, params).fetchall()
            conn.commit()
            return rows
        finally:
            conn.close()

    def register(self, username):
        client = server.app.test_client()
        res = client.post("/api/auth/register", json={"username": username, "password": "guclu_sifre_1"})
        self.assertEqual(res.status_code, 201)
        return client

    def assert_signed_out(self, client):
        res = client.get("/api/customers")
        self.assertEqual(res.status_code, 401)
        self.assertEqual(res.get_json()["error"], "Oturum açmanız gerekiyor.")
        with client.session_transaction() as sess:
            self.assertEqual(dict(sess), {})

    def test_cookie_of_deleted_business_cannot_reach_the_business_reusing_its_id(self):
        old = self.register("eski_kullanici")
        old_ids = self.execute("SELECT id, business_id FROM users")
        self.execute("DELETE FROM businesses")
        new = self.register("yeni_kullanici")
        self.assertEqual(self.execute("SELECT id, business_id FROM users"), old_ids, "senaryo kimliğin yeniden verilmesini gerektirir")
        self.assertEqual(new.post("/api/customers", json={"name": "Gizli Müşteri"}).status_code, 201)

        self.assert_signed_out(old)
        self.assertEqual(len(new.get("/api/customers").get_json()), 1)

    def test_cookie_of_deleted_user_gets_401_on_write(self):
        client = self.register("silinecek")
        self.execute("DELETE FROM businesses")
        self.assertEqual(client.post("/api/customers", json={"name": "Müşteri"}).status_code, 401)
        self.assert_signed_out(client)

    def test_cookie_is_rejected_after_database_reset_even_for_the_same_username(self):
        old = self.register("ayni_ad")
        server.DB_PATH = Path(self.tmp.name) / "sifirlanmis.db"
        self.create_database()
        self.register("ayni_ad")
        self.assert_signed_out(old)

    def test_cookie_with_mismatched_business_is_rejected(self):
        client = self.register("birinci")
        self.register("ikinci")
        with client.session_transaction() as sess:
            sess["business_id"] = self.execute("SELECT business_id FROM users WHERE username='ikinci'")[0][0]
        self.assert_signed_out(client)

    def test_cookie_without_session_key_is_rejected(self):
        client = self.register("eski_cerez")
        with client.session_transaction() as sess:
            sess.pop("session_key", None)
        self.assert_signed_out(client)

    def test_pages_do_not_loop_when_the_session_is_stale(self):
        client = self.register("dongu")
        self.execute("DELETE FROM businesses")
        home = client.get("/")
        self.assertEqual((home.status_code, home.headers.get("Location")), (302, "/giris"))
        login_page = client.get("/giris")
        self.assertEqual(login_page.status_code, 200)
        login_page.close()

    def test_old_database_is_migrated_without_losing_users(self):
        schema = (ROOT_DIR / "database" / "schema.sql").read_text(encoding="utf-8")
        self.assertIn("session_key", schema)
        old_schema = "\n".join(line for line in schema.splitlines() if "session_key" not in line)
        server.DB_PATH = Path(self.tmp.name) / "eski.db"
        conn = sqlite3.connect(server.DB_PATH)
        try:
            conn.executescript(old_schema)
            for number in (1, 2):
                conn.execute("INSERT INTO businesses (id, name) VALUES (?, ?)", (number, f"İşletme {number}"))
                conn.execute(
                    "INSERT INTO users (username, password_hash, business_id) VALUES (?, ?, ?)",
                    (f"eski{number}", hash_password("eski_sifre_1"), number),
                )
            conn.commit()
            migrate_schema(conn)
            keys = [row[0] for row in conn.execute("SELECT session_key FROM users ORDER BY id")]
            migrate_schema(conn)
            conn.commit()
            self.assertEqual([row[0] for row in conn.execute("SELECT session_key FROM users ORDER BY id")], keys)
        finally:
            conn.close()
        self.assertEqual(len(set(keys)), 2)
        self.assertTrue(all(len(key) >= 32 for key in keys))

        client = server.app.test_client()
        res = client.post("/api/auth/login", json={"username": "eski1", "password": "eski_sifre_1"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(client.get("/api/auth/me").get_json()["business_name"], "İşletme 1")
        # Geçirilmiş veritabanında açılan yeni hesap da çalışmalı
        self.assertEqual(self.register("yeni").get("/api/customers").status_code, 200)


if __name__ == "__main__":
    unittest.main()
