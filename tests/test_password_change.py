"""Tests for changing the password while signed in (#55)."""

import contextlib
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import server

URL = "/api/auth/password"
OLD = "eski_sifre_123"
NEW = "yeni_sifre_456"


class PasswordChangeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        server.DB_PATH = Path(self.tmp.name) / "hesap.db"
        with contextlib.closing(sqlite3.connect(server.DB_PATH)) as conn:
            conn.executescript((ROOT_DIR / "database" / "schema.sql").read_text(encoding="utf-8"))
        server.app.config["TESTING"] = True
        server.clear_rate_limits()
        self.addCleanup(server.clear_rate_limits)
        self.client = self.register("ayse")

    def register(self, username):
        client = server.app.test_client()
        res = client.post("/api/auth/register", json={"username": username, "password": OLD})
        self.assertEqual(res.status_code, 201)
        return client

    def login(self, username, password):
        client = server.app.test_client()
        return client, client.post("/api/auth/login", json={"username": username, "password": password}).status_code

    def change(self, client=None, current=OLD, new=NEW, **kwargs):
        return (client or self.client).post(URL, json={"current_password": current, "new_password": new}, **kwargs)

    def user(self, username="ayse"):
        with contextlib.closing(sqlite3.connect(server.DB_PATH)) as conn:
            return conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()

    def assert_error(self, res, status):
        self.assertEqual(res.status_code, status, res.get_data(as_text=True))
        self.assertEqual(list(res.get_json()), ["error"])
        return res.get_json()["error"]

    def fast_check(self):
        """Counters are tested here, not the hash; skip the slow PBKDF2 step."""
        return patch.object(server, "check_password", lambda _hash, password: password == OLD)

    def run_together(self, sends):
        barrier = threading.Barrier(len(sends))
        responses = []

        def run(send):
            barrier.wait()
            responses.append(send())

        threads = [threading.Thread(target=run, args=(send,)) for send in sends]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(responses), len(sends))
        return responses

    def test_new_password_replaces_the_old_one(self):
        res = self.change()
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.get_json(), {
            "message": "Şifreniz değiştirildi. Diğer cihazlardaki oturumlar kapatıldı."})
        self.assertEqual(self.login("ayse", OLD)[1], 401)
        self.assertEqual(self.login("ayse", NEW)[1], 200)

    def test_only_the_requesting_session_stays_open(self):
        other, status = self.login("ayse", OLD)
        self.assertEqual(status, 200)
        self.assertEqual(self.change().status_code, 200)
        self.assertEqual(self.client.get("/api/customers").status_code, 200)
        self.assertEqual(self.client.get("/api/auth/me").get_json()["username"], "ayse")
        self.assertEqual(self.assert_error(other.get("/api/customers"), 401), "Oturum açmanız gerekiyor.")

    def test_session_is_required(self):
        before = self.user()
        res = self.change(server.app.test_client())
        self.assertEqual(self.assert_error(res, 401), "Oturum açmanız gerekiyor.")
        self.assertEqual(self.user(), before)

    def test_wrong_current_password_changes_nothing(self):
        other, _ = self.login("ayse", OLD)
        before = self.user()
        for wrong in ("yanlis_sifre", "", OLD + " ", "\ud800"):
            with self.subTest(repr(wrong)):
                self.assertEqual(self.assert_error(self.change(current=wrong), 403), "Mevcut şifre hatalı.")
        self.assertEqual(self.user(), before)
        for client in (self.client, other):
            self.assertEqual(client.get("/api/customers").status_code, 200)

    def test_invalid_bodies_are_rejected(self):
        before = self.user()
        bodies = [
            [], "metin", 5, None, {},
            {"current_password": OLD}, {"new_password": NEW},
            {"current_password": None, "new_password": NEW},
            {"current_password": OLD, "new_password": 12345678},
            {"current_password": OLD, "new_password": [NEW]},
            {"current_password": OLD, "new_password": "a" * 7},
            {"current_password": OLD, "new_password": "a" * 129},
            {"current_password": OLD, "new_password": "gecersiz_\ud800"},
            {"current_password": OLD, "new_password": OLD},
        ]
        for body in bodies:
            with self.subTest(body):
                self.assert_error(self.client.post(URL, json=body), 400)
        self.assert_error(self.client.post(URL, data="{bozuk", content_type="application/json"), 400)
        self.assertEqual(self.user(), before)
        self.assertEqual(server._AUTH_ATTEMPTS.keys() & {("current_password", before[0])}, set(),
                         "geçersiz gövde deneme sayılmamalı")

    def test_only_json_bodies_are_accepted(self):
        before = self.user()
        form = {"current_password": OLD, "new_password": NEW}
        self.assert_error(self.client.post(URL, data=form), 400)
        text = '{"current_password": "%s", "new_password": "%s"}' % (OLD, NEW)
        self.assert_error(self.client.post(URL, data=text, content_type="text/plain"), 400)
        self.assertEqual(self.user(), before)

    def test_length_limits_match_registration(self):
        for number, (password, valid) in enumerate((("a" * 7, False), ("b" * 8, True), ("c" * 128, True), ("d" * 129, False))):
            with self.subTest(length=len(password)):
                registered = server.app.test_client().post(
                    "/api/auth/register", json={"username": f"yeni_{number}", "password": password})
                client = self.register(f"var_{number}")
                changed = self.change(client, new=password)
                self.assertEqual((registered.status_code, changed.status_code), (201, 200) if valid else (400, 400))
                if not valid:
                    self.assertEqual(registered.get_json(), changed.get_json())

    def test_other_business_is_not_affected(self):
        other = self.register("mehmet")
        before = self.user("mehmet")
        self.assertEqual(self.change().status_code, 200)
        self.assertEqual(self.user("mehmet"), before)
        self.assertEqual(other.get("/api/customers").status_code, 200)
        self.assertEqual(self.login("mehmet", OLD)[1], 200)

    def test_response_does_not_reveal_passwords_or_hashes(self):
        for res in (self.change(current="yanlis_sifre"), self.change()):
            text = res.get_data(as_text=True)
            for secret in (OLD, NEW, "yanlis_sifre", "pbkdf2", self.user()[2]):
                self.assertNotIn(secret, text)

    def test_wrong_passwords_are_limited_per_account_from_any_address(self):
        other = self.register("mehmet")
        second_session, _ = self.login("ayse", OLD)
        before = self.user()
        with self.fast_check():
            for number in range(server.AUTH_RATE_LIMIT_MAX_ATTEMPTS):
                client = (self.client, second_session)[number % 2]
                res = self.change(client, current="yanlis", environ_base={"REMOTE_ADDR": f"198.51.100.{number}"})
                self.assertEqual(res.status_code, 403)
            blocked = self.change(environ_base={"REMOTE_ADDR": "203.0.113.1"})
            self.assertEqual(self.assert_error(blocked, 429),
                             "Çok fazla deneme yapıldı. Lütfen 1 dakika bekleyip tekrar deneyin.")
            self.assertEqual(blocked.headers["Retry-After"], str(server.AUTH_RATE_LIMIT_WINDOW_SECONDS))
            self.assertEqual(self.user(), before)
            # Aynı adresten başka bir kullanıcı etkilenmez; giriş sınırı da ayrıdır
            self.assertEqual(self.change(other).status_code, 200)
            self.assertEqual(self.login("ayse", OLD)[1], 200)

    def test_only_wrong_passwords_are_counted(self):
        limit = server.AUTH_RATE_LIMIT_MAX_ATTEMPTS
        key = ("current_password", self.user()[0])
        with self.fast_check():
            for _ in range(limit + 2):
                self.assertEqual(self.change(new="kisa").status_code, 400)
                self.assertEqual(self.change().status_code, 200)
            self.assertNotIn(key, server._AUTH_ATTEMPTS)
            with patch.object(server, "hash_password", side_effect=sqlite3.OperationalError("database is locked")):
                self.assertEqual(self.change().status_code, 409)
            self.assertNotIn(key, server._AUTH_ATTEMPTS)
            self.assertEqual(self.change(current="yanlis").status_code, 403)
            self.assertEqual(self.change().status_code, 200)
            self.assertEqual(len(server._AUTH_ATTEMPTS[key]), 1, "başarı önceki hataları silmemeli")

    def test_parallel_guesses_cannot_exceed_the_limit(self):
        limit = server.AUTH_RATE_LIMIT_MAX_ATTEMPTS
        cookie = self.client.get_cookie("session").value

        def guess():
            client = server.app.test_client()
            client.set_cookie("session", cookie)
            return self.change(client, current="yanlis").status_code

        with self.fast_check():
            codes = self.run_together([guess] * (limit * 2))
        self.assertEqual((codes.count(403), codes.count(429)), (limit, limit), codes)

    def test_two_simultaneous_changes_cannot_both_succeed(self):
        """İki istek de eski şifreyi doğruladıktan sonra yazmaya geçer; yalnızca biri kazanır."""
        second, _ = self.login("ayse", OLD)
        verified = threading.Barrier(2, timeout=30)
        real_check = server.check_password

        def check_then_wait(password_hash, password):
            result = real_check(password_hash, password)
            verified.wait()
            return result

        attempts = {"birinci_sifre": self.client, "ikinci_sifre": second}
        with patch.object(server, "check_password", check_then_wait):
            results = self.run_together([
                lambda new=new, client=client: (new, self.change(client, new=new)) for new, client in attempts.items()])
        results.sort(key=lambda item: item[1].status_code)
        (winner, ok), (loser, rejected) = results
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(self.assert_error(rejected, 403), "Mevcut şifre hatalı.")
        self.assertEqual(self.login("ayse", winner)[1], 200)
        self.assertEqual(self.login("ayse", loser)[1], 401)
        self.assertEqual(self.login("ayse", OLD)[1], 401)
        self.assertEqual(attempts[winner].get("/api/customers").status_code, 200)
        self.assertEqual(attempts[loser].get("/api/customers").status_code, 401)

    def test_hashing_does_not_hold_the_write_lock(self):
        def writable_during(function):
            def wrapped(*args):
                with contextlib.closing(sqlite3.connect(server.DB_PATH, timeout=0)) as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    conn.rollback()
                calls.append(function.__name__)
                return function(*args)
            return wrapped

        calls = []
        with patch.object(server, "check_password", writable_during(server.check_password)), \
                patch.object(server, "hash_password", writable_during(server.hash_password)):
            self.assertEqual(self.change().status_code, 200)
        self.assertEqual(calls, ["check_password", "hash_password"])


if __name__ == "__main__":
    unittest.main()
