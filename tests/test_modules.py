"""server.py ile hesap/ paketinin birbirine bağlanışı (#69)."""

from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import server


def hesap_modules():
    return {key: module for key, module in sys.modules.items() if key.startswith("hesap.")}


class ServerModuleTests(unittest.TestCase):
    """Testler ``server.X`` değerini değiştirir; bu, X'i kullanan her modülde etkili olmalıdır."""

    def users_of(self, name):
        return {key: vars(module)[name] for key, module in hesap_modules().items() if name in vars(module)}

    def test_replacing_a_name_reaches_every_module_that_uses_it(self):
        exported = [name for name in vars(server) if not name.startswith("__") and self.users_of(name)]
        for name in ("DB_PATH", "ROOT", "today_local", "datetime", "check_password", "hash_password", "as_customer"):
            self.assertIn(name, exported)
        self.assertGreater(len(self.users_of("today_local")), 3)
        for name in exported:
            with self.subTest(name):
                original, replacement = getattr(server, name), object()
                self.assertTrue(all(value is original for value in self.users_of(name).values()),
                                "aynı ad modüllerde farklı şeyler için kullanılıyor")
                with mock.patch.object(server, name, replacement):
                    self.assertTrue(all(value is replacement for value in self.users_of(name).values()))
                self.assertTrue(all(value is original for value in self.users_of(name).values()))

    def test_replacing_an_unused_name_fails_loudly(self):
        with self.assertRaises(AttributeError):
            server.DB_PAHT = "yazım hatası"

    def test_replaced_db_path_is_the_file_that_is_written(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "baska.db"
            with mock.patch.object(server, "DB_PATH", path), server.db() as connection:
                connection.execute("CREATE TABLE iz (id INTEGER)")
            with closing(sqlite3.connect(path)) as connection:
                self.assertEqual(connection.execute("SELECT name FROM sqlite_master").fetchall(), [("iz",)])


class PackageTests(unittest.TestCase):
    def run_python(self, code):
        result = subprocess.run(
            [sys.executable, "-c", code], check=False, cwd=ROOT_DIR, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_every_module_can_be_imported_first(self):
        """Dairesel içe aktarma, hangi modülün önce yüklendiğine göre hata verirdi."""
        names = [f"hesap.{path.stem}" for path in sorted((ROOT_DIR / "hesap").glob("*.py")) if path.stem != "__init__"]
        self.assertIn("hesap.invoices", names)
        self.run_python(
            "import importlib, sys\n"
            f"for name in {names!r}:\n"
            "    for loaded in [key for key in sys.modules if key.split('.')[0] == 'hesap']:\n"
            "        del sys.modules[loaded]\n"
            "    importlib.import_module(name)\n")

    def test_database_scripts_do_not_need_flask(self):
        self.run_python("import sys; sys.modules['flask'] = None; import database.init_db, database.seed_demo")

    def test_package_source_is_not_served(self):
        client = server.app.test_client()
        for url in ("/hesap/", "/hesap/db.py", "/hesap/config.py", "/server.py", "/database/init_db.py"):
            with self.subTest(url):
                self.assertEqual(client.get(url).status_code, 404)


if __name__ == "__main__":
    unittest.main()
