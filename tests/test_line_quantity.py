"""Fatura kalemlerinde ondalıklı miktar ve birim (#61). Miktar binde bir ölçeğinde tam sayıdır: 1500 = 1,5."""

import random
import sqlite3
import unittest

from tests.test_line_vat import LineVatCase

UNITS = ("adet", "saat", "gün", "ay", "kg", "gram", "litre", "metre", "m²", "paket")


def line(cents, milli, vat_rate=0, **extra):
    return {"description": "Hizmet", "quantity_milli": milli, "unit_amount_cents": cents, "vat_rate": vat_rate, **extra}


class QuantityTests(LineVatCase):
    def test_one_and_a_half_hours(self):
        invoice = self.create(line(10000, 1500, 20, unit="saat"))
        item = invoice["items"][0]
        self.assertEqual((item["quantity_milli"], item["unit"], item["total_cents"]), (1500, "saat", 15000))
        self.assertNotIn("quantity", item)
        self.assert_amounts(invoice, 15000, 3000)
        self.assertEqual(self.ok(self.client.get(f"/api/invoices/{invoice['id']}")), invoice)

    def test_line_is_rounded_half_up_to_whole_kurus(self):
        cases = ((333, 1500, 500), (1, 500, 1), (3, 333, 1), (1, 1499, 1), (1, 1500, 2), (100, 1234, 123),
                 (100, 1235, 124), (99_999_999, 1, 100_000), (100, 1000, 100))
        for number, (cents, milli, total) in enumerate(cases):
            with self.subTest(cents=cents, milli=milli):
                invoice = self.create(line(cents, milli), number=str(number))
                self.assertEqual(invoice["items"][0]["total_cents"], total)
                self.assert_amounts(invoice, total, 0)

    def test_each_line_is_rounded_before_the_sum(self):
        # Ayrı ayrı 0,5 → 1 + 1; önce toplansaydı 1 olurdu. KDV yuvarlanmış tutarların toplamından hesaplanır.
        self.assert_amounts(self.create(line(1, 500), line(1, 500)), 2, 0)
        invoice = self.create(line(333, 1500, 20), line(333, 1500, 20), number="FTR-2")  # 500 + 500, 499,5 + 499,5 değil
        self.assert_amounts(invoice, 1000, 200)

    def test_random_lines_add_up_everywhere(self):
        generator = random.Random(61)
        for number in range(30):
            items = [line(generator.randint(1000, 10**6), generator.randint(1, 50_000), generator.choice((0, 1, 10, 20)))
                     for _ in range(generator.randint(1, 5))]
            invoice = self.create(*items, number=f"R-{number}")
            totals = [(item["quantity_milli"] * item["unit_amount_cents"] * 2 + 1000) // 2000 for item in items]
            self.assertEqual([item["total_cents"] for item in invoice["items"]], totals)
            self.assertEqual(invoice["subtotal_cents"], sum(totals))
            self.assertEqual(sum(group["subtotal_cents"] for group in invoice["vat_breakdown"]), sum(totals))
        listed = {row["id"]: row["total_cents"] for row in self.ok(self.client.get("/api/invoices"))}
        for invoice_id, total in listed.items():
            self.assertEqual(self.ok(self.client.get(f"/api/invoices/{invoice_id}"))["total_cents"], total)

    def test_every_unit_and_the_defaults(self):
        for unit in UNITS:
            with self.subTest(unit):
                self.assertEqual(self.create(line(100, 1000, unit=unit), number=unit)["items"][0]["unit"], unit)
        item = self.create({"description": "Hizmet", "unit_amount_cents": 100, "vat_rate": 0})["items"][0]
        self.assertEqual((item["quantity_milli"], item["unit"]), (1000, "adet"))

    def test_update_replaces_quantity_and_unit(self):
        invoice = self.create(line(10000, 1500, unit="saat"))
        updated = self.ok(self.client.put(
            f"/api/invoices/{invoice['id']}", json=self.body([line(10000, 2750, unit="kg")])))
        self.assertEqual((updated["items"][0]["quantity_milli"], updated["items"][0]["unit"], updated["total_cents"]),
                         (2750, "kg", 27500))

    def test_largest_quantity(self):
        self.assert_amounts(self.create(line(1000, 100_000_000)), 100_000_000, 0)
        self.assertIn("üst sınırı", self.error(self.client.post(
            "/api/invoices", json=self.body([line(99_999_999_999, 100_000_000)], "X"))))


class ValidationTests(LineVatCase):
    def assert_rejected(self, item, *parts):
        for method, url in (("POST", "/api/invoices"), ("PUT", f"/api/invoices/{self.invoice['id']}")):
            message = self.error(self.client.open(url, method=method, json=self.body([line(100, 1000), item], "X")))
            for part in parts:
                self.assertIn(part, message)
        self.assertEqual(self.ok(self.client.get(f"/api/invoices/{self.invoice['id']}")), self.invoice)
        self.assertEqual(len(self.rows("SELECT * FROM invoices")), 1)

    def setUp(self):
        super().setUp()
        self.invoice = self.create(line(10000, 1500, unit="saat"))

    def test_bad_quantities(self):
        for milli in (0, -1, 100_000_001, 2**63, 1.5, 1000.0, "1000", "1,5", True, None, [1000]):
            with self.subTest(milli):
                self.assert_rejected(line(100, milli), "2. kalemin miktarı 0,001 ile 100.000 arasında")

    def test_bad_units(self):
        for unit in ("", "ton", "Adet", "adet ", "m2", 1, None, ["adet"], {}):
            with self.subTest(unit):
                self.assert_rejected(line(100, 1000, unit=unit), "2. kalemin birimi", "adet, saat")

    def test_line_worth_less_than_half_a_kurus(self):
        self.assert_rejected(line(1, 499), "2. kalemin tutarı en az 1 kuruş")

    def test_old_whole_quantity_field(self):
        """Önbellekteki eski arayüz ``quantity`` gönderir; yok sayılsaydı miktar 1 kaydedilirdi."""
        for item in ({"description": "Hizmet", "quantity": 3, "unit_amount_cents": 100, "vat_rate": 0},
                     line(100, 1000, quantity=1)):
            with self.subTest(item):
                self.assert_rejected(item, "Sayfayı yenileyip")

    def test_database_checks(self):
        for change in ("quantity_milli = 0", "unit = 'ton'"):
            with self.subTest(change), self.assertRaises(sqlite3.IntegrityError):
                self.rows(f"UPDATE invoice_items SET {change}")


if __name__ == "__main__":
    unittest.main()
