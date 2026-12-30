"""Automated tests for the demo seed script (database/seed_demo.py)."""

import contextlib
import io
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from database import seed_demo
from database.init_db import hash_password
from database.seed_demo import seed_demo_data
import server
from tests.helpers import sign_in


class SeedDemoTestCase(unittest.TestCase):
    def setUp(self):
        # Yedek, veritabanının yanına yazılır; ikisi de geçici klasörde kalır.
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.temp_db_path = os.path.join(self.tmp.name, "hesap.db")
        server.DB_PATH = Path(self.temp_db_path)
        server.app.config["TESTING"] = True
        self.client = server.app.test_client()

    def tearDown(self):
        self.tmp.cleanup()

    def test_seed_demo_populates_all_modules_and_is_idempotent(self):
        """Seed scripti tüm tabloları doldurmalı ve tekrar çalıştırıldığında verileri temizleyip kurmalı."""
        stats1 = seed_demo_data(Path(self.temp_db_path))
        self.assertEqual(stats1["customers"], 6)
        self.assertEqual(stats1["invoices"], 6)
        self.assertGreaterEqual(stats1["transactions"], 70)

        # İkinci kez çalıştırıldığında (idempotency kontrolü) sayı ikiye katlanmamalı
        stats2 = seed_demo_data(Path(self.temp_db_path), reset=True)
        self.assertEqual(stats2["customers"], 6)
        self.assertEqual(stats2["invoices"], 6)
        self.assertEqual(stats2["transactions"], stats1["transactions"])

        # Oturum açıp Dashboard API'den tüm 12 ayın dolu geldiğini doğrula
        sign_in(self.client, stats2["business_id"])

        res = self.client.get("/api/dashboard/summary")
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertEqual(len(data["charts"]["monthly_series"]), 12)
        self.assertTrue(all(m["income_cents"] > 0 for m in data["charts"]["monthly_series"]))
        self.assertGreater(data["cards"]["pending_receivables_cents"], 0)

        # Karışık oranlı faturalar vardır ve her faturanın durumu KDV'li toplamıyla tutar (#60)
        details = [self.client.get(f"/api/invoices/{row['id']}").get_json()
                   for row in self.client.get("/api/invoices").get_json()]
        self.assertGreaterEqual(sum(len(invoice["vat_breakdown"]) > 1 for invoice in details), 2)
        for invoice in details:
            expected = ("unpaid" if not invoice["paid_cents"]
                        else "partially_paid" if invoice["remaining_cents"] else "paid")
            self.assertEqual(invoice["status"], expected, invoice["invoice_number"])
            self.assertLessEqual(invoice["paid_cents"], invoice["total_cents"])

        # Yeni fatura örnek numaralardan sonra gelir (#62)
        invoice = {**details[0], "items": [{"description": "Hizmet", "unit_amount_cents": 100, "vat_rate": 0}]}
        res = self.client.post("/api/invoices", json={
            key: invoice[key] for key in ("customer_id", "issue_date", "due_date", "items")})
        self.assertEqual(res.get_json()["invoice_number"], f"FTR-{invoice['issue_date'][:4]}-007")


class SeedSafetyTests(unittest.TestCase):
    """Demo scripti mevcut kayıtları habersiz veya yedeksiz silmemeli (#45)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "hesap.db"

    def execute(self, sql, params=(), path=None):
        with contextlib.closing(sqlite3.connect(path or self.db_path)) as conn:
            conn.execute("PRAGMA foreign_keys = ON")
            rows = conn.execute(sql, params).fetchall()
            conn.commit()
            return rows

    def snapshot(self, path=None):
        tables = ("businesses", "users", "customers", "invoices", "invoice_items", "invoice_payments", "transactions")
        return {table: self.execute(f"SELECT * FROM {table} ORDER BY id", path=path) for table in tables}

    def backups(self):
        return sorted((self.db_path.parent / "backups").glob("*.db"))

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with patch.object(seed_demo, "DB_PATH", self.db_path), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = seed_demo.main(args)
        return code, out.getvalue() + err.getvalue()

    def test_demo_invoices_keep_the_parties_and_own_details_are_not_overwritten(self):
        seed_demo_data(self.db_path)
        self.assertEqual(self.execute("""
            SELECT COUNT(*) FROM invoices i
            JOIN invoice_parties p ON p.invoice_id = i.id
            JOIN customers c ON c.id = i.customer_id AND c.name = p.customer_name AND c.tax_number = p.customer_tax_number
            JOIN businesses b ON b.id = i.business_id AND b.address = p.seller_address
            WHERE c.address != '' AND b.address != ''
        """), [(6,)])
        self.execute("UPDATE businesses SET address = '', tax_number = '9999999999'")
        seed_demo_data(self.db_path, reset=True)
        self.assertEqual(self.execute("SELECT address, tax_number FROM businesses"), [("", "9999999999")])
        self.assertEqual(self.execute("SELECT DISTINCT seller_tax_number FROM invoice_parties"), [("9999999999",)])
        self.assertEqual(self.execute("SELECT COUNT(*) FROM invoice_parties"), [(6,)])

    def test_second_run_without_reset_changes_nothing(self):
        self.assertEqual(self.run_cli()[0], 0)
        self.execute("INSERT INTO customers (business_id, name) SELECT id, 'Gerçek Müşteri' FROM businesses")
        before = self.snapshot()
        code, output = self.run_cli()
        self.assertEqual(code, 1)
        self.assertIn("--reset", output)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.backups(), [])

    def test_a_single_record_of_any_kind_is_enough_to_stop(self):
        inserts = {
            "customers": "INSERT INTO customers (business_id, name) SELECT id, 'M' FROM businesses",
            "transactions": "INSERT INTO transactions (business_id, category_id, type, amount_cents, "
                            "transaction_date, description) SELECT business_id, id, type, 100, '2026-01-01', 'X' "
                            "FROM categories LIMIT 1",
        }
        for table, sql in inserts.items():
            with self.subTest(table):
                self.db_path = Path(self.tmp.name) / f"{table}.db"
                seed_demo_data(self.db_path)
                for name in ("invoice_payments", "invoices", "customers", "transactions"):
                    self.execute(f"DELETE FROM {name}")
                self.execute(sql)
                with self.assertRaises(seed_demo.SeedError):
                    seed_demo_data(self.db_path)
                self.assertEqual(self.execute(f"SELECT COUNT(*) FROM {table}"), [(1,)])

    def test_reset_backs_up_the_database_before_deleting(self):
        self.run_cli()
        self.execute("INSERT INTO customers (business_id, name) SELECT id, 'Gerçek Müşteri' FROM businesses")
        before = self.snapshot()
        code, output = self.run_cli("--reset")
        self.assertEqual(code, 0)
        self.assertEqual(self.execute("SELECT COUNT(*) FROM customers"), [(6,)])
        (backup,) = self.backups()
        self.assertIn(str(backup), output)
        self.assertEqual(self.snapshot(path=backup), before)

    def test_nothing_is_deleted_when_the_backup_fails(self):
        self.run_cli()
        before = self.snapshot()
        with patch.object(seed_demo, "backup_database", side_effect=OSError("disk dolu")):
            code, _ = self.run_cli("--reset")
        self.assertEqual(code, 1)
        self.assertEqual(self.snapshot(), before)

    def add_account(self, username, password):
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            conn.executescript(seed_demo.SCHEMA_PATH.read_text(encoding="utf-8"))
            business_id = conn.execute("INSERT INTO businesses (name) VALUES (?)", (username,)).lastrowid
            conn.execute("INSERT INTO users (username, password_hash, business_id) VALUES (?, ?, ?)",
                         (username, hash_password(password), business_id))
            conn.execute("INSERT INTO customers (business_id, name) VALUES (?, 'Gerçek Müşteri')", (business_id,))
            conn.commit()
        return business_id

    def test_real_accounts_are_untouched_and_demo_gets_its_own_business(self):
        real_id = self.add_account("gercek", "guclu_sifre_1")
        for args in ((), ("--reset",)):
            self.assertEqual(self.run_cli(*args)[0], 0)
            self.assertEqual(
                self.execute("SELECT name FROM customers WHERE business_id = ?", (real_id,)), [("Gerçek Müşteri",)])
            self.assertEqual(self.execute("SELECT COUNT(*) FROM transactions WHERE business_id = ?", (real_id,)), [(0,)])

    def test_reset_never_reaches_a_business_shared_with_others(self):
        """Demo kullanıcı başka bir işletmeye katılıp onu açık bırakabilir (#66)."""
        path = self.db_path
        demo_business = seed_demo_data(path)["business_id"]
        with contextlib.closing(sqlite3.connect(path)) as connection:
            connection.executescript("""
                INSERT INTO businesses (id, name) VALUES (50, 'Gerçek İşletme');
                INSERT INTO users (id, username, password_hash, business_id) VALUES (50, 'sahip', 'x', 50);
                INSERT INTO business_members (business_id, user_id, role) VALUES (50, 50, 'admin');
                INSERT INTO business_members (business_id, user_id, role) SELECT 50, id, 'admin' FROM users WHERE username = 'user';
                INSERT INTO customers (business_id, name) VALUES (50, 'Gerçek Müşteri');
                UPDATE users SET business_id = 50 WHERE username = 'user';
            """)
        self.assertEqual(seed_demo_data(path, reset=True)["business_id"], demo_business)
        with contextlib.closing(sqlite3.connect(path)) as connection:
            self.assertEqual(connection.execute("SELECT name FROM customers WHERE business_id = 50").fetchall(), [("Gerçek Müşteri",)])
            # Demo işletmesine başkası da katılmışsa orası da artık gerçek kayıt taşıyor olabilir.
            connection.execute("INSERT INTO business_members (business_id, user_id, role) VALUES (?, 50, 'editor')", (demo_business,))
            connection.commit()
        self.assertNotIn(seed_demo_data(path, reset=True)["business_id"], (50, demo_business))
        with contextlib.closing(sqlite3.connect(path)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM customers WHERE business_id = ?", (demo_business,)).fetchone(), (6,))

    def test_demo_user_signs_in_to_the_seeded_records(self):
        server.DB_PATH = self.db_path
        seed_demo_data(self.db_path)
        server.clear_rate_limits()
        client = server.app.test_client()
        res = client.post("/api/auth/login", json={"username": seed_demo.DEMO_USERNAME, "password": seed_demo.DEMO_PASSWORD})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(client.get("/api/customers").get_json()), 6)

    def test_personal_account_named_like_the_demo_user_is_never_reset(self):
        self.add_account("user", "guclu_sifre_1")
        before = self.snapshot()
        code, output = self.run_cli("--reset")
        self.assertEqual(code, 1)
        self.assertIn("demo", output)
        self.assertEqual(self.snapshot(), before)


if __name__ == "__main__":
    unittest.main()
