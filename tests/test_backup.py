"""Yedek alma ve geri yükleme komutları (#64)."""

import contextlib
from contextlib import closing
import io
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest import mock

from database import backup
from database.seed_demo import seed_demo_data
from tests.test_line_vat import old_schema


def dump(path):
    with closing(sqlite3.connect(path)) as connection:
        return list(connection.iterdump())


class BackupCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.db_path = self.folder / "hesap.db"
        seed_demo_data(self.db_path)
        self.records = dump(self.db_path)
        patcher = mock.patch.object(backup, "DB_PATH", self.db_path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_command(self, *args):
        """(exit code, standard output, error output)"""
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = backup.main([str(arg) for arg in args])
        return code, out.getvalue(), err.getvalue()

    def change(self, sql="UPDATE customers SET name = 'Değişti'"):
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute(sql)
            connection.commit()

    def backups(self):
        return sorted((self.folder / "backups").glob("*"))


class CreateTests(BackupCase):
    def test_backup_holds_every_record(self):
        code, output, _ = self.run_command("al")
        self.assertEqual(code, 0)
        (path,) = self.backups()
        self.assertIn(str(path), output)
        self.assertRegex(path.name, r"^hesap-\d{8}-\d{6}-\d{6}\.db$")
        self.assertEqual(dump(path), self.records)
        self.assertEqual(dump(self.db_path), self.records)

    def test_backup_while_a_write_is_open_leaves_the_unfinished_write_out(self):
        with closing(sqlite3.connect(self.db_path)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("UPDATE customers SET name = 'Yarım'")
            self.assertEqual(self.run_command("al")[0], 0)
        self.assertEqual(dump(self.backups()[0]), self.records)

    def test_target_can_be_chosen_but_an_existing_file_is_kept(self):
        target = self.folder / "disk" / "yedek.db"
        self.assertEqual(self.run_command("al", target)[0], 1)  # klasör yok
        target.parent.mkdir()
        self.assertEqual(self.run_command("al", target)[0], 0)
        self.assertEqual(dump(target), self.records)
        self.change()
        code, _, error = self.run_command("al", target)
        self.assertEqual((code, dump(target)), (1, self.records))
        self.assertIn("zaten var", error)
        self.assertEqual([path.name for path in target.parent.iterdir()], ["yedek.db"])

    def test_missing_or_damaged_database(self):
        self.db_path.write_bytes(b"SQLite format 3\0" + b"bozuk" * 500)
        self.assertEqual(self.run_command("al")[0], 1)
        self.db_path.unlink()
        self.assertIn("bulunamadı", self.run_command("al")[2])
        self.assertFalse(self.db_path.exists())
        self.assertEqual(self.backups(), [])


class RestoreTests(BackupCase):
    def test_every_record_comes_back_and_the_replaced_state_is_kept(self):
        self.run_command("al", self.folder / "yedek.db")
        self.change("DELETE FROM invoice_items")
        replaced = dump(self.db_path)
        code, output, error = self.run_command("yukle", self.folder / "yedek.db")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(dump(self.db_path), self.records)
        (safety,) = self.backups()
        self.assertIn(str(safety), output)
        self.assertEqual(dump(safety), replaced)
        self.assertEqual(dump(self.folder / "yedek.db"), self.records)

    def test_restore_when_the_database_is_lost(self):
        self.run_command("al", self.folder / "yedek.db")
        self.db_path.unlink()
        self.assertEqual(self.run_command("yukle", self.folder / "yedek.db")[0], 0)
        self.assertEqual(dump(self.db_path), self.records)
        self.assertEqual(self.backups(), [])

    def test_backup_of_an_older_version_is_upgraded(self):
        old = self.folder / "eski.db"
        with closing(sqlite3.connect(old)) as connection:
            connection.executescript(old_schema(4))
            connection.executescript("""
                INSERT INTO businesses (id, name) VALUES (1, 'Eski');
                INSERT INTO customers (id, business_id, name) VALUES (1, 1, 'Eski müşteri');
            """)
        before = old.read_bytes()
        self.assertEqual(self.run_command("yukle", old)[0], 0)
        with closing(sqlite3.connect(self.db_path)) as connection:
            self.assertEqual(connection.execute("SELECT name, address FROM customers").fetchall(), [("Eski müşteri", "")])
            self.assertEqual(connection.execute("SELECT invoice_prefix FROM businesses").fetchall(), [("FTR",)])
        self.assertEqual(old.read_bytes(), before)

    def test_unusable_files_change_nothing(self):
        other, newer, text, cut = (self.folder / name for name in ("baska.db", "yeni.db", "metin.db", "kesik.db"))
        with closing(sqlite3.connect(other)) as connection:
            connection.execute("CREATE TABLE notlar (id INTEGER)")
        self.run_command("al", newer)
        cut.write_bytes(newer.read_bytes()[:20000])
        with closing(sqlite3.connect(newer)) as connection:
            connection.execute("ALTER TABLE customers ADD COLUMN gelecek TEXT")
        text.write_text("yedek değil", encoding="utf-8")
        for path, message in ((other, "Hesap yedeği değil"), (newer, "daha yeni"), (text, "yedek"), (cut, "yedek"),
                              (self.folder / "yok.db", "bulunamadı"), (self.db_path, "kendisi")):
            with self.subTest(path.name):
                code, output, error = self.run_command("yukle", path)
                self.assertEqual((code, output), (1, ""))
                self.assertIn(message, error)
                self.assertEqual(dump(self.db_path), self.records)
        self.assertFalse((self.folder / "yok.db").exists())
        self.assertEqual(self.backups(), [])
        self.assertEqual({path.name for path in self.folder.iterdir()} - {"backups"},
                         {"hesap.db", "baska.db", "yeni.db", "metin.db", "kesik.db"})

    def test_nothing_is_restored_while_somebody_writes(self):
        self.run_command("al", self.folder / "yedek.db")
        self.change()
        changed = dump(self.db_path)
        with mock.patch.object(backup, "LOCK_TIMEOUT", 0.1), closing(sqlite3.connect(self.db_path)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            code, _, error = self.run_command("yukle", self.folder / "yedek.db")
        self.assertEqual(code, 1)
        self.assertIn("Sunucuyu durdur", error)
        self.assertEqual(dump(self.db_path), changed)


if __name__ == "__main__":
    unittest.main()
