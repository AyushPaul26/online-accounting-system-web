"""Sunucunun verdiği sıralı fatura numarası: FTR-2026-001 (#62)."""

from contextlib import closing
import sqlite3
import unittest

import server
from tests.helpers import renumber, sign_in
from tests.test_line_vat import LineVatCase, line, old_schema


class NumberCase(LineVatCase):
    def add(self, year=2026, client=None, customer_id=1):
        body = {"customer_id": customer_id, "issue_date": f"{year}-01-01", "due_date": f"{year}-12-31", "items": [line(100, 0)]}
        return self.ok((client or self.client).post("/api/invoices", json=body), 201)

    def number(self, **options):
        return self.add(**options)["invoice_number"]

    def set_prefix(self, prefix):
        return self.client.put("/api/business", json={"name": "Test", "invoice_prefix": prefix})


class InvoiceNumberTests(NumberCase):
    def test_consecutive_invoices_get_consecutive_numbers(self):
        self.assertEqual([self.number() for _ in range(3)], ["FTR-2026-001", "FTR-2026-002", "FTR-2026-003"])
        self.assertEqual([row["invoice_number"] for row in self.ok(self.client.get("/api/invoices"))],
                         ["FTR-2026-003", "FTR-2026-002", "FTR-2026-001"])

    def test_every_year_has_its_own_sequence(self):
        self.assertEqual([self.number(year=year) for year in (2026, 2025, 2026, 2027, 2025)],
                         ["FTR-2026-001", "FTR-2025-001", "FTR-2026-002", "FTR-2027-001", "FTR-2025-002"])

    def test_every_business_has_its_own_sequence(self):
        self.number()
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute("INSERT INTO businesses (id, name) VALUES (2, 'Diğer')")
            connection.execute("INSERT INTO users (username, password_hash, business_id) VALUES ('diger', 'x', 2)")
            connection.execute("INSERT INTO customers (id, business_id, name) VALUES (2, 2, 'Müşteri')")
            connection.commit()
        other = server.app.test_client()
        sign_in(other, 2)
        self.assertEqual(self.number(client=other, customer_id=2), "FTR-2026-001")
        self.assertEqual(self.number(), "FTR-2026-002")

    def test_deleted_number_is_not_used_again(self):
        first, last = self.add(), self.add()
        for invoice in (last, first):
            self.assertEqual(self.client.delete(f"/api/invoices/{invoice['id']}").status_code, 204)
        self.assertEqual(self.number(), "FTR-2026-003")

    def test_rejected_invoice_leaves_no_gap(self):
        self.number()
        body = {"customer_id": 99, "issue_date": "2026-01-01", "due_date": "2026-01-31", "items": [line(100, 0)]}
        self.error(self.client.post("/api/invoices", json=body), 404)
        self.error(self.client.post("/api/invoices", json={**body, "customer_id": 1, "items": []}))
        self.assertEqual(self.number(), "FTR-2026-002")

    def test_number_grows_past_three_digits(self):
        self.number()
        self.set_counter(998)
        self.assertEqual([self.number() for _ in range(3)], ["FTR-2026-999", "FTR-2026-1000", "FTR-2026-1001"])

    def set_counter(self, value):
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute("UPDATE invoice_counters SET last_number = ?", (value,))
            connection.commit()

    def test_number_cannot_be_typed(self):
        invoice = self.add()
        body = {"customer_id": 1, "issue_date": "2026-01-01", "due_date": "2026-01-31", "items": [line(200, 0)]}
        for number in ("X-1", invoice["invoice_number"], "", None):
            for method, url in (("POST", "/api/invoices"), ("PUT", f"/api/invoices/{invoice['id']}")):
                with self.subTest(number=number, method=method):
                    message = self.error(self.client.open(url, method=method, json={**body, "invoice_number": number}))
                    self.assertIn("Fatura numarası otomatik verilir", message)
                    self.assertIn("Sayfayı yenileyip", message)
        self.assertEqual(self.ok(self.client.get("/api/invoices")), [
            {key: invoice[key] for key in self.ok(self.client.get("/api/invoices"))[0]}])

    def test_editing_never_changes_the_number(self):
        invoice = self.add()
        renumber(invoice["id"], "ESKİ/7")
        for issue_date in ("2026-02-01", "2025-02-01"):
            updated = self.ok(self.client.put(f"/api/invoices/{invoice['id']}", json={
                "customer_id": 1, "issue_date": issue_date, "due_date": "2026-12-31", "items": [line(200, 0)]}))
            self.assertEqual((updated["invoice_number"], updated["issue_date"]), ("ESKİ/7", issue_date))
        self.assertEqual((self.number(), self.number(year=2025)), ("FTR-2026-002", "FTR-2025-001"))


class PrefixTests(NumberCase):
    def test_new_prefix_continues_the_sequence(self):
        self.assertEqual(self.ok(self.client.get("/api/business"))["invoice_prefix"], "FTR")
        self.number()
        for prefix, number in ((" ABC ", "ABC-2026-002"), ("Şb1", "Şb1-2026-003"), ("2026", "2026-2026-004")):
            with self.subTest(prefix):
                self.assertEqual(self.ok(self.set_prefix(prefix))["invoice_prefix"], prefix.strip())
                self.assertEqual(self.number(), number)
        self.assertEqual(self.rows("SELECT invoice_number FROM invoices WHERE id = 1"), [("FTR-2026-001",)])

    def test_missing_prefix_keeps_the_saved_one(self):
        """Önbellekteki eski ayar formu ön eki göndermez."""
        self.ok(self.set_prefix("ABC"))
        self.assertEqual(self.ok(self.client.put("/api/business", json={"name": "Yeni"}))["invoice_prefix"], "ABC")

    def test_invalid_prefixes(self):
        for prefix in ("", "  ", "A" * 11, "A-B", "A B", "A/B", "=A", "A\nB", "A\n", "é", "١", 1, None, ["A"]):
            with self.subTest(prefix):
                self.assertIn("Fatura ön eki", self.error(self.set_prefix(prefix)))
        self.assertEqual(self.ok(self.client.get("/api/business"))["invoice_prefix"], "FTR")


class MigrationTests(NumberCase):
    def old_database(self, *numbers):
        """The database before #62, with one invoice for every number."""
        self.path.unlink()
        with closing(sqlite3.connect(self.path)) as connection:
            connection.executescript(old_schema(8))
            for business_id in (1, 2):
                connection.execute("INSERT INTO businesses (id, name) VALUES (?, 'Eski')", (business_id,))
                connection.execute("INSERT INTO users (username, password_hash, business_id) VALUES (?, 'x', ?)",
                                   (f"eski{business_id}", business_id))
                connection.execute("INSERT INTO customers (id, business_id, name) VALUES (?, ?, 'M')", (business_id,) * 2)
            connection.executemany(
                "INSERT INTO invoices (business_id, customer_id, invoice_number, issue_date, due_date) "
                "VALUES (?, ?, ?, '2026-01-01', '2026-01-31')", [(business, business, number) for business, number in numbers])
            connection.commit()
        server.ensure_database_schema()
        sign_in(self.client, 1)

    def test_sequence_continues_from_the_old_numbers(self):
        numbers = [(1, "FTR-2026-002"), (1, "FTR-2026-7"), (1, "ABC-2025-0041"), (1, "FTR-20261225-662449"),
                   (1, "FTR-2024-12x"), (1, "2024-9"), (1, "FTR-2023-1234567"), (2, "FTR-2026-050"), (1, "FTR-2026-٩٩")]
        self.old_database(*numbers)
        self.assertEqual(self.rows("SELECT business_id, invoice_number FROM invoices ORDER BY id"), numbers)
        self.assertEqual([self.number(year=year) for year in (2026, 2026, 2025, 2024, 2023)],
                         ["FTR-2026-008", "FTR-2026-009", "FTR-2025-042", "FTR-2024-001", "FTR-2023-001"])

    def test_old_invoice_deleted_after_the_upgrade(self):
        self.old_database((1, "FTR-2026-001"), (1, "FTR-2026-002"))
        self.assertEqual(self.client.delete("/api/invoices/2").status_code, 204)
        server.ensure_database_schema()  # ikinci açılış sayacı geri almaz
        self.assertEqual(self.number(), "FTR-2026-003")


if __name__ == "__main__":
    unittest.main()
