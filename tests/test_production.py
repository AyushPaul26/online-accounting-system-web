"""Üretim ayarları: veritabanı yolu, ilk açılış, /healthz ve Gunicorn (#54)."""

from contextlib import closing
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
import urllib.error
import urllib.request

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from hesap import config
import server


class DatabasePathTests(unittest.TestCase):
    def test_path_comes_from_the_environment(self):
        default = config.ROOT / "database" / "hesap.db"
        absolute = Path(tempfile.gettempdir()).resolve() / "veri.db"
        for value, expected in ((None, default), ("", default), ("  ", default), (str(absolute), absolute),
                                ("veri/hesap.db", config.ROOT / "veri" / "hesap.db")):
            with self.subTest(value):
                environ = {} if value is None else {"HESAP_DB_PATH": value}
                self.assertEqual(config.database_path(environ), expected)

    def test_server_and_scripts_use_the_same_file(self):
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder).resolve() / "hesap.db")
            code = ("from database import backup, init_db, seed_demo; from hesap import db; "
                    "print(*{str(module.DB_PATH) for module in (backup, init_db, seed_demo, db)}, sep='\\n')")
            result = subprocess.run([sys.executable, "-c", code], check=False, cwd=ROOT_DIR, capture_output=True, text=True,
                                    encoding="utf-8", env={**os.environ, "HESAP_DB_PATH": path, "PYTHONUTF8": "1"}, timeout=60)
            self.assertEqual((result.stdout.splitlines(), result.stderr), ([path], ""))


class StartupCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "hesap.db"
        patcher = mock.patch.object(server, "DB_PATH", self.path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def execute(self, sql):
        with closing(sqlite3.connect(self.path)) as connection:
            rows = connection.execute(sql).fetchall()
            connection.commit()
            return rows


class FirstStartTests(StartupCase):
    def test_importing_the_server_never_creates_a_database(self):
        server.ensure_database_schema()
        self.assertFalse(self.path.exists())

    def test_first_start_creates_the_schema_and_later_starts_keep_records(self):
        server.ensure_database_schema(create=True)
        self.execute("INSERT INTO businesses (name) VALUES ('Test')")
        server.ensure_database_schema(create=True)
        self.assertEqual(self.execute("SELECT name FROM businesses"), [("Test",)])

    def test_interrupted_first_start_is_completed(self):
        self.path.touch()
        server.ensure_database_schema(create=True)
        self.assertEqual(self.execute("SELECT COUNT(*) FROM invoices"), [(0,)])

    def test_missing_folder_stops_the_start(self):
        # Klasörü sessizce oluşturmak, bağlanmamış bir kalıcı diski gizlerdi.
        missing = self.path.parent / "disk" / "hesap.db"
        with mock.patch.object(server, "DB_PATH", missing), self.assertRaisesRegex(RuntimeError, "HESAP_DB_PATH"):
            server.ensure_database_schema(create=True)
        self.assertFalse(missing.parent.exists())


class HealthTests(StartupCase):
    def get(self):
        response = server.app.test_client().get("/healthz")
        return response.status_code, response.get_json()

    def test_healthy_without_signing_in(self):
        server.ensure_database_schema(create=True)
        self.assertEqual(self.get(), (200, {"status": "ok"}))

    def test_missing_or_unusable_database(self):
        error = (503, {"error": "Veritabanına ulaşılamıyor."})
        self.assertEqual(self.get(), error)
        self.assertFalse(self.path.exists(), "kontrol boş bir veritabanı oluşturmamalı")
        self.path.touch()
        self.assertEqual(self.get(), error)
        self.path.write_bytes(b"bu bir SQLite dosyasi degil " * 100)
        self.assertEqual(self.get(), error)


class RequirementsTests(unittest.TestCase):
    def test_every_dependency_has_an_exact_version(self):
        for name in ("requirements.txt", "requirements-dev.txt"):
            for line in (ROOT_DIR / name).read_text(encoding="utf-8").splitlines():
                if line and not line.startswith(("#", "-r ")):
                    with self.subTest(line):
                        self.assertRegex(line, r"^[A-Za-z0-9_.-]+==[0-9][0-9.]*( ; .+)?$")


@unittest.skipIf(sys.platform == "win32", "Gunicorn Windows'ta çalışmaz")
class GunicornTests(unittest.TestCase):
    """README'deki komutla açılır; kayıtlar ve oturum yeniden başlatmada korunur."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "hesap.db"
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        self.cookie = ""

    def start(self):
        environ = {**os.environ, "HESAP_DB_PATH": str(self.path), "HESAP_SECRET_KEY": "k" * 64, "HESAP_HTTPS": "1",
                   "HESAP_PROXY_COUNT": "1"}
        process = subprocess.Popen([sys.executable, "-m", "gunicorn", "server:app", "-b", f"127.0.0.1:{self.port}"],
                                   cwd=ROOT_DIR, env=environ, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.wait, 15)
        self.addCleanup(process.terminate)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and process.poll() is None:
            try:
                self.assertEqual(self.request("/healthz"), (200, {"status": "ok"}))
                return process
            except urllib.error.URLError:
                time.sleep(0.1)
        process.terminate()
        self.fail(process.communicate(timeout=15)[0])

    def stop(self, process):
        process.terminate()
        output = process.communicate(timeout=15)[0]
        self.assertEqual(process.returncode, 0, output)
        self.assertEqual(len(re.findall("Booting worker", output)), 1, "giriş sınırı sayaçları tek işlem gerektirir")

    def request(self, path, body=None):
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", None if body is None else json.dumps(body).encode(),
            {"Content-Type": "application/json", "Cookie": self.cookie, "X-Forwarded-For": "203.0.113.5"})
        with urllib.request.urlopen(request, timeout=10) as response:
            cookie = response.headers.get("Set-Cookie", "")
            if cookie:
                self.assertIn("Secure", cookie)
                self.cookie = cookie.split(";")[0]
            return response.status, json.load(response)

    def test_records_and_session_survive_a_restart(self):
        process = self.start()
        self.request("/api/auth/register", {"username": "ayse", "password": "ilk_sifre_123"})
        self.assertEqual(self.request("/api/customers", {"name": "Işık Ltd."})[0], 201)
        self.stop(process)
        process = self.start()
        self.assertEqual([row["name"] for row in self.request("/api/customers")[1]], ["Işık Ltd."])
        self.stop(process)


if __name__ == "__main__":
    unittest.main()
