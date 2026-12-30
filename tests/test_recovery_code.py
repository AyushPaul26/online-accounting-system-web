"""Tests for the one-time account recovery code (#55)."""

import contextlib
import logging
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

from database import seed_demo
from database.init_db import hash_password, migrate_schema
import server

CREATE_URL = "/api/auth/recovery-code"
RECOVER_URL = "/api/auth/recover"
OLD = "eski_sifre_123"
NEW = "yeni_sifre_456"
CODE_PATTERN = r"^[0-9A-HJKMNP-TV-Z]{4}(-[0-9A-HJKMNP-TV-Z]{4}){3}$"
WRONG_CODE = "0000-0000-0000-0000"
WRONG_MESSAGE = "Kullanıcı adı veya kurtarma kodu hatalı."


class RecoveryCodeTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        server.DB_PATH = Path(self.tmp.name) / "hesap.db"
        with self.connect() as conn:
            conn.executescript((ROOT_DIR / "database" / "schema.sql").read_text(encoding="utf-8"))
        server.app.config["TESTING"] = True
        server.clear_rate_limits()
        self.addCleanup(server.clear_rate_limits)
        self.client, self.code = self.register("ayse")

    @staticmethod
    def connect():
        return contextlib.closing(sqlite3.connect(server.DB_PATH))

    def register(self, username):
        client = server.app.test_client()
        res = client.post("/api/auth/register", json={"username": username, "password": OLD})
        self.assertEqual(res.status_code, 201)
        return client, res.get_json().get("recovery_code")

    def add_user(self, username, password=OLD):
        """An account from before recovery codes existed."""
        with self.connect() as conn:
            business_id = conn.execute("INSERT INTO businesses (name) VALUES (?)", (username,)).lastrowid
            conn.execute("INSERT INTO users (username, password_hash, business_id) VALUES (?, ?, ?)",
                         (username, hash_password(password), business_id))
            conn.commit()

    def login(self, username, password):
        client = server.app.test_client()
        return client, client.post("/api/auth/login", json={"username": username, "password": password}).status_code

    def create(self, client=None, password=OLD, **kwargs):
        return (client or self.client).post(CREATE_URL, json={"current_password": password}, **kwargs)

    def recover(self, code=None, username="ayse", new=NEW, client=None, **kwargs):
        body = {"username": username, "recovery_code": self.code if code is None else code, "new_password": new}
        return (client or server.app.test_client()).post(RECOVER_URL, json=body, **kwargs)

    def user(self, username="ayse"):
        with self.connect() as conn:
            conn.row_factory = sqlite3.Row
            return dict(conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone())

    def assert_error(self, res, status):
        self.assertEqual(res.status_code, status, res.get_data(as_text=True))
        self.assertEqual(list(res.get_json()), ["error"])
        return res.get_json()["error"]

    def run_together(self, sends):
        """Run the requests so that all of them verify the old secret before any of them writes."""
        verified = threading.Barrier(len(sends), timeout=30)
        real_check = server.check_password
        responses = [None] * len(sends)

        def check_then_wait(password_hash, password):
            result = real_check(password_hash, password)
            verified.wait()
            return result

        def run(index):
            responses[index] = sends[index]()

        threads = [threading.Thread(target=run, args=(index,)) for index in range(len(sends))]
        with patch.object(server, "check_password", check_then_wait):
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertNotIn(None, responses)
        return responses


class RecoveryFlowTests(RecoveryCodeTestCase):
    def test_registration_returns_a_code(self):
        self.assertRegex(self.code, CODE_PATTERN)
        self.assertNotEqual(self.register("mehmet")[1], self.code)
        self.assertIs(self.client.get("/api/auth/me").get_json()["has_recovery_code"], True)

    def test_code_resets_the_password_and_opens_a_session(self):
        browser = server.app.test_client()
        res = self.recover(client=browser)
        self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
        body = res.get_json()
        self.assertEqual(set(body), {"username", "recovery_code", "message"})
        self.assertEqual((body["username"], body["message"]),
                         ("ayse", "Şifreniz yenilendi. Yeni kurtarma kodunuzu saklayın."))
        self.assertRegex(body["recovery_code"], CODE_PATTERN)
        self.assertNotEqual(body["recovery_code"], self.code)
        self.assertEqual(browser.get("/api/auth/me").get_json()["username"], "ayse")
        self.assertEqual(self.login("ayse", OLD)[1], 401)
        self.assertEqual(self.login("ayse", NEW)[1], 200)

    def test_code_works_only_once_and_the_new_one_works(self):
        fresh = self.recover().get_json()["recovery_code"]
        self.assertEqual(self.assert_error(self.recover(new="baska_sifre_1"), 403), WRONG_MESSAGE)
        self.assertEqual(self.login("ayse", NEW)[1], 200)
        self.assertEqual(self.recover(fresh, new="baska_sifre_1").status_code, 200)

    def test_earlier_sessions_are_closed(self):
        other, _ = self.login("ayse", OLD)
        self.assertEqual(self.recover().status_code, 200)
        for client in (self.client, other):
            self.assertEqual(client.get("/api/customers").status_code, 401)

    def test_code_format_is_forgiving(self):
        self.assertEqual(server.normalize_recovery_code(" oO0-iIlL1 abcd "), "00011111ABCD")
        for write in (str.lower, lambda c: c.replace("-", ""), lambda c: f"  {c.replace('-', ' ')} ",
                      lambda c: c.replace("0", "o").replace("1", "l"), lambda c: c.replace("0", "O").replace("1", "I")):
            code = write(self.code)
            with self.subTest(code):
                res = self.recover(code)
                self.assertEqual(res.status_code, 200)
                self.code = res.get_json()["recovery_code"]

    def test_other_business_is_not_affected(self):
        other, other_code = self.register("mehmet")
        before = self.user("mehmet")
        self.assertEqual(self.recover(other_code).status_code, 403)
        self.assertEqual(self.recover().status_code, 200)
        self.assertEqual(self.user("mehmet"), before)
        self.assertEqual(other.get("/api/customers").status_code, 200)

    def test_changing_the_password_keeps_the_code(self):
        res = self.client.post("/api/auth/password", json={"current_password": OLD, "new_password": "ara_sifre_789"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self.recover().status_code, 200)

    def test_failures_look_the_same_and_do_the_same_work(self):
        """Yanıt da hash işi de kullanıcının veya kodunun olup olmadığını belli etmemeli."""
        self.add_user("kodsuz")
        before = self.user()
        real_check, seen = server.check_password, []
        for username, code in (("ayse", WRONG_CODE), ("kodsuz", WRONG_CODE), ("yok", WRONG_CODE), ("", WRONG_CODE),
                               ("\ud800", WRONG_CODE), ("ayse", ""), ("yok", ""), ("ayse", "\ud800"), ("yok", "\ud800")):
            rounds = []

            def check(password_hash, password):
                rounds.append(password_hash.split("$")[:2] + [len(part) for part in password_hash.split("$")[2:]])
                return real_check(password_hash, password)

            with self.subTest(username=repr(username), code=repr(code)), patch.object(server, "check_password", check):
                res = self.recover(code, username)
                self.assertEqual(self.assert_error(res, 403), WRONG_MESSAGE)
                self.assertNotIn("Set-Cookie", res.headers)
                seen.append((res.data, sorted(res.headers), rounds))
        self.assertTrue(all(item == seen[0] for item in seen), seen)
        self.assertEqual(len(seen[0][2]), 1)
        self.assertEqual(self.user(), before)

    def test_invalid_bodies_are_rejected_before_looking_up_the_user(self):
        valid = {"username": "ayse", "recovery_code": self.code, "new_password": NEW}
        before = self.user()
        for username in ("ayse", "yok"):
            bodies = [{k: v for k, v in valid.items() if k != missing} for missing in valid]
            bodies += [{**valid, field: bad} for field in valid for bad in (None, 5, ["a"])]
            bodies += [{**valid, "new_password": bad} for bad in ("a" * 7, "a" * 129, "gecersiz_\ud800")]
            for body in bodies:
                if body.get("username") == "ayse":
                    body["username"] = username
                with self.subTest(body):
                    self.assert_error(server.app.test_client().post(RECOVER_URL, json=body), 400)
        for url in (RECOVER_URL, CREATE_URL):
            for body in ([], "metin", 5):
                self.assert_error(self.client.post(url, json=body), 400)
            self.assert_error(self.client.post(url, data=valid), 400)
        for body in ({}, {"current_password": None}, {"current_password": 5}):
            self.assert_error(self.client.post(CREATE_URL, json=body), 400)
        self.assertEqual(self.user(), before)

    def test_production_rule_for_the_demo_password_cannot_be_bypassed(self):
        self.add_user("user", "user")
        demo, status = self.login("user", "user")
        self.assertEqual(status, 200)
        demo_code = self.create(demo, "user").get_json()["recovery_code"]
        before = self.user("user")
        with patch.dict(server.app.config, HTTPS_MODE=True):
            browser = server.app.test_client()
            res = self.recover(demo_code, "user", client=browser)
            self.assertIn("üretim", self.assert_error(res, 403))
            self.assertNotIn("Set-Cookie", res.headers)
            self.assertEqual(self.user("user"), before)
            self.assertEqual(self.recover().status_code, 200, "gerçek hesap etkilenmemeli")


class RecoveryCodeCreationTests(RecoveryCodeTestCase):
    def test_first_code_and_replacement(self):
        self.add_user("eski")
        client, _ = self.login("eski", OLD)
        self.assertIs(client.get("/api/auth/me").get_json()["has_recovery_code"], False)
        first = self.create(client)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.get_json()["message"], "Kurtarma kodunuz oluşturuldu.")
        self.assertIs(client.get("/api/auth/me").get_json()["has_recovery_code"], True)
        second = self.create(client)
        self.assertEqual(second.get_json()["message"], "Yeni kurtarma kodunuz oluşturuldu. Eski kod artık geçersiz.")
        self.assertRegex(second.get_json()["recovery_code"], CODE_PATTERN)
        self.assertEqual(self.recover(first.get_json()["recovery_code"], "eski").status_code, 403)
        self.assertEqual(self.recover(second.get_json()["recovery_code"], "eski").status_code, 200)

    def test_session_and_current_password_are_required(self):
        before = self.user()
        self.assertEqual(self.assert_error(self.create(server.app.test_client()), 401), "Oturum açmanız gerekiyor.")
        self.assertEqual(self.assert_error(self.create(password="yanlis"), 403), "Mevcut şifre hatalı.")
        self.assertEqual(self.user(), before)

    def test_codes_are_not_cached_stored_or_logged(self):
        records = []
        handler = logging.Handler()
        handler.emit = lambda record: records.append(record.getMessage() + str(record.exc_info))
        root = logging.getLogger()
        root.addHandler(handler)
        self.addCleanup(root.removeHandler, handler)

        registered = server.app.test_client().post("/api/auth/register", json={"username": "can", "password": OLD})
        self.assertEqual(self.recover(WRONG_CODE).status_code, 403)
        codes = [self.code]
        for res in (registered, self.create(), self.recover("yanlis"), None):
            res = res or self.recover(codes[-1])
            if res.status_code == 403:
                continue
            self.assertEqual(res.headers.get("Cache-Control"), "no-store")
            codes.append(res.get_json()["recovery_code"])
            self.assertNotIn("pbkdf2", res.get_data(as_text=True))
        self.assertEqual(len(codes), 4)
        with self.connect() as conn:
            dump = "\n".join(conn.iterdump())
        for code in codes:
            for text in (code, code.replace("-", "")):
                self.assertNotIn(text, dump)
                self.assertNotIn(text, "\n".join(records))
        self.assertTrue(self.user()["recovery_code_hash"].startswith("pbkdf2_sha256$"))

    def test_seeded_demo_account_has_no_code(self):
        with self.connect() as conn:
            conn.row_factory = sqlite3.Row
            seed_demo.ensure_demo_account(conn)
            conn.commit()
        self.assertIsNone(self.user("user")["recovery_code_hash"])


class RecoveryRateLimitTests(RecoveryCodeTestCase):
    def setUp(self):
        super().setUp()
        server.clear_rate_limits()

    def fast_check(self):
        """Counters are tested here, not the hash; skip the slow PBKDF2 step."""
        valid = (OLD, server.normalize_recovery_code(self.code))
        return patch.object(server, "check_password", lambda _hash, secret: secret in valid)

    def test_wrong_current_passwords_share_one_counter_with_password_change(self):
        limit = server.AUTH_RATE_LIMIT_MAX_ATTEMPTS
        with self.fast_check():
            for number in range(limit):
                address = {"REMOTE_ADDR": f"198.51.100.{number}"}
                if number % 2:
                    res = self.create(password="yanlis", environ_base=address)
                else:
                    res = self.client.post("/api/auth/password", environ_base=address,
                                           json={"current_password": "yanlis", "new_password": NEW})
                self.assertEqual(res.status_code, 403)
            blocked = self.create()
            self.assertIn("Çok fazla deneme", self.assert_error(blocked, 429))
            self.assertIn("Retry-After", blocked.headers)
            changed = self.client.post("/api/auth/password", json={"current_password": OLD, "new_password": NEW})
            self.assertEqual(changed.status_code, 429)
            self.assertEqual(self.recover().status_code, 200, "kurtarma ayrı sayılır")

    def test_wrong_codes_are_limited_per_address_and_username(self):
        with self.fast_check():
            for _ in range(server.AUTH_RATE_LIMIT_MAX_ATTEMPTS):
                self.assertEqual(self.recover(WRONG_CODE).status_code, 403)
            blocked = self.recover(username=" AYSE ")
            self.assertIn("Çok fazla deneme", self.assert_error(blocked, 429))
            self.assertEqual(blocked.headers["Retry-After"], str(server.AUTH_RATE_LIMIT_WINDOW_SECONDS))
            self.assertEqual(self.recover(WRONG_CODE, "yok").status_code, 403)
            self.assertEqual(self.login("ayse", OLD)[1], 200, "giriş sınırı ayrıdır")
            self.assertEqual(self.recover(environ_base={"REMOTE_ADDR": "203.0.113.1"}).status_code, 200)

    def test_trying_many_usernames_is_limited_per_address(self):
        with self.fast_check(), patch.object(server, "AUTH_RATE_LIMIT_MAX_PER_ADDRESS", 5):
            codes = [self.recover(WRONG_CODE, f"tahmin{n}").status_code for n in range(6)]
        self.assertEqual(codes, [403] * 5 + [429])

    def test_only_wrong_secrets_are_counted(self):
        with self.fast_check():
            for _ in range(server.AUTH_RATE_LIMIT_MAX_ATTEMPTS + 1):
                self.assertEqual(self.recover(new="kisa").status_code, 400)
                self.assertEqual(self.create(client=self.client).status_code, 200)
            self.assertEqual(self.recover().status_code, 200)
        self.assertEqual(server._AUTH_ATTEMPTS, {})


class RecoveryConcurrencyTests(RecoveryCodeTestCase):
    def test_one_code_cannot_be_used_twice_at_the_same_time(self):
        passwords = ("birinci_sifre", "ikinci_sifre")
        browsers = [server.app.test_client() for _ in passwords]
        results = self.run_together([
            lambda new=new, client=client: self.recover(new=new, client=client)
            for new, client in zip(passwords, browsers)])
        self.assertEqual(sorted(res.status_code for res in results), [200, 403])
        winner = 0 if results[0].status_code == 200 else 1
        self.assertEqual(self.assert_error(results[1 - winner], 403), WRONG_MESSAGE)
        self.assertEqual(self.login("ayse", passwords[winner])[1], 200)
        self.assertEqual(self.login("ayse", passwords[1 - winner])[1], 401)
        self.assertEqual(browsers[winner].get("/api/customers").status_code, 200)
        self.assertEqual(browsers[1 - winner].get("/api/customers").status_code, 401)
        self.assertEqual(self.recover(results[winner].get_json()["recovery_code"]).status_code, 200)

    def test_only_the_stored_code_is_returned_when_two_are_created_together(self):
        second, _ = self.login("ayse", OLD)
        results = self.run_together([lambda: self.create(self.client), lambda: self.create(second)])
        self.assertEqual(sorted(res.status_code for res in results), [200, 409])
        winner, loser = sorted(results, key=lambda res: res.status_code)
        self.assertIn("tekrar deneyin", self.assert_error(loser, 409))
        self.assertEqual(self.recover(winner.get_json()["recovery_code"]).status_code, 200)

    def test_code_is_not_created_when_the_password_changed_meanwhile(self):
        change = {"current_password": OLD, "new_password": NEW}
        create_hash = server.hash_password

        def change_first(secret):
            with patch.object(server, "hash_password", create_hash):
                self.assertEqual(self.client.post("/api/auth/password", json=change).status_code, 200)
            return create_hash(secret)

        second, _ = self.login("ayse", OLD)
        with patch.object(server, "hash_password", change_first):
            res = self.create(second)
        self.assertEqual(self.assert_error(res, 403), "Mevcut şifre hatalı.")
        self.assertEqual(self.recover().status_code, 200, "önceki kod geçerli kalmalı")

    def test_hashing_does_not_hold_the_write_lock(self):
        calls = []

        def writable_during(function):
            def wrapped(*args):
                with contextlib.closing(sqlite3.connect(server.DB_PATH, timeout=0)) as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    conn.rollback()
                calls.append(function.__name__)
                return function(*args)
            return wrapped

        with patch.object(server, "check_password", writable_during(server.check_password)), \
                patch.object(server, "hash_password", writable_during(server.hash_password)):
            _, code = self.register("mehmet")
            self.assertEqual(self.create().status_code, 200)
            self.assertEqual(self.recover(code, "mehmet").status_code, 200)
        self.assertEqual(calls, ["hash_password"] * 2 + ["check_password", "hash_password"]
                         + ["check_password"] + ["hash_password"] * 2)


class RecoveryMigrationTests(RecoveryCodeTestCase):
    def test_old_database_gets_an_empty_column_and_keeps_its_users(self):
        schema = (ROOT_DIR / "database" / "schema.sql").read_text(encoding="utf-8")
        self.assertIn("recovery_code_hash", schema)
        old_schema = "\n".join(line for line in schema.splitlines() if "recovery_code_hash" not in line)
        server.DB_PATH = Path(self.tmp.name) / "eski.db"
        with self.connect() as conn:
            conn.executescript(old_schema)
        self.add_user("eski")
        before = self.user("eski")
        self.assertNotIn("recovery_code_hash", before)
        server.ensure_database_schema()
        self.assertEqual(self.user("eski"), {**before, "recovery_code_hash": None})

        client, status = self.login("eski", OLD)
        self.assertEqual(status, 200)
        code = self.create(client).get_json()["recovery_code"]
        stored = self.user("eski")
        with self.connect() as conn:
            migrate_schema(conn)
            conn.commit()
        self.assertEqual(self.user("eski"), stored, "ikinci geçiş kodu silmemeli")
        self.assertEqual(self.recover(code, "eski").status_code, 200)


if __name__ == "__main__":
    unittest.main()
