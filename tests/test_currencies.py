"""Döviz: kur, TL karşılığı, faturada kendi para birimi ve TL raporlar (#67)."""

import csv
import io
import sqlite3
import unittest
from unittest import mock

from tests.test_line_vat import LineVatCase, line
from tests.test_reports import RecordingCanvas

USD = {"currency": "USD", "exchange_rate_e4": 325_000}  # 1 USD = 32,50 TL
RECORD = {"type": "expense", "date": "2026-01-05", "category": "Kira", "description": "Sunucu"}


class CurrencyCase(LineVatCase):
    def pay_with(self, invoice_id, cents, rate=None, status=201, kind="payments", date="2026-01-02"):
        body = {"amount_cents": cents, "payment_date" if kind == "payments" else "refund_date": date}
        if rate:
            body["exchange_rate_e4"] = rate
        response = self.client.post(f"/api/invoices/{invoice_id}/{kind}", json=body)
        return self.ok(response, status) if status == 201 else self.error(response, status)

    def report(self, month=1):
        return self.ok(self.client.get(f"/api/dashboard/summary?year=2026&month={month}"))

    def records(self):
        return self.ok(self.client.get("/api/transactions"))

    def table(self, url):
        text = self.client.get(url).get_data(as_text=True).removeprefix("\ufeff")
        return list(csv.DictReader(io.StringIO(text), delimiter=";"))


class TransactionTests(CurrencyCase):
    def add(self, status=201, **values):
        response = self.client.post("/api/transactions", json={**RECORD, **values})
        return self.ok(response, 201) if status == 201 else self.error(response, status)

    def test_foreign_expense_counts_in_lira(self):
        record = self.add(**USD, foreign_cents=10_050)
        self.assertEqual({key: record[key] for key in ("cents", "currency", "foreign_cents", "exchange_rate_e4")},
                         {"cents": 326_625, "currency": "USD", "foreign_cents": 10_050, "exchange_rate_e4": 325_000})
        self.add(cents=100)
        report = self.report()
        self.assertEqual(report["cards"]["expense_cents"], 326_725)
        self.assertEqual(report["charts"]["categories_breakdown"][0]["cents"], 326_725)
        self.assertEqual(self.records()[1], record)

    def test_lira_is_the_default_and_needs_no_rate(self):
        record = self.add(cents=100)
        self.assertEqual((record["currency"], record["foreign_cents"], record["exchange_rate_e4"]), ("TRY", None, 10_000))
        same = self.ok(self.client.put(f"/api/transactions/{record['id']}", json=record))  # yanıt olduğu gibi geri gönderilebilir
        self.assertEqual(same["cents"], 100)
        self.assertIn("kur", self.add(400, cents=100, exchange_rate_e4=20_000))
        self.assertIn("döviz tutarı", self.add(400, cents=100, foreign_cents=5))

    def test_half_kurus_rounds_up(self):
        for foreign, rate, cents in ((1, 15_000, 2), (1, 14_999, 1), (3, 5_000, 2), (1, 5_000, 1)):
            with self.subTest(foreign=foreign, rate=rate):
                self.assertEqual(self.add(currency="EUR", foreign_cents=foreign, exchange_rate_e4=rate)["cents"], cents)
        self.assertIn("1 kuruş", self.add(400, currency="EUR", foreign_cents=1, exchange_rate_e4=4_999))

    def test_invalid_values(self):
        for currency in ("JPY", "usd", "", 5, None, ["USD"]):
            with self.subTest(currency=currency):
                self.assertIn("TRY, USD, EUR veya GBP", self.add(400, currency=currency, foreign_cents=1, exchange_rate_e4=10_000))
        for rate in (0, -1, 1.5, "32,5", None, True, 100_000_001, 2**70):
            with self.subTest(rate=rate):
                self.assertIn("kur", self.add(400, currency="GBP", foreign_cents=100, exchange_rate_e4=rate).lower())
        for foreign in (0, -1, 1.5, "1", None, True, 100_000_000_000):
            with self.subTest(foreign=foreign):
                self.assertIn("utar", self.add(400, currency="GBP", foreign_cents=foreign, exchange_rate_e4=10_000))
        self.assertIn("üst sınır", self.add(400, currency="GBP", foreign_cents=99_999_999_999, exchange_rate_e4=20_000))
        self.assertEqual(self.records(), [])

    def test_editing_between_currencies(self):
        record = self.add(**USD, foreign_cents=100)
        url = f"/api/transactions/{record['id']}"
        changed = self.ok(self.client.put(url, json={**record, "exchange_rate_e4": 400_000}))
        self.assertEqual((changed["cents"], changed["foreign_cents"]), (4_000, 100))
        # Önbellekteki eski arayüz para birimini bilmez; döviz kaydı sessizce TL'ye dönmesin.
        self.assertIn("yenileyip", self.error(self.client.put(url, json={**RECORD, "cents": 5})))
        lira = self.ok(self.client.put(url, json={**RECORD, "cents": 5, "currency": "TRY"}))
        self.assertEqual((lira["cents"], lira["currency"], lira["foreign_cents"]), (5, "TRY", None))


class InvoiceTests(CurrencyCase):
    def test_invoice_is_in_its_own_currency_and_reports_in_lira(self):
        invoice = self.create(line(100_000, 20), **USD)
        self.assert_amounts(invoice, 100_000, 20_000)
        self.assertEqual((invoice["currency"], invoice["exchange_rate_e4"]), ("USD", 325_000))
        self.assertEqual((invoice["total_try_cents"], invoice["remaining_try_cents"]), (3_900_000, 3_900_000))
        self.create(line(1_000, 0))
        report = self.report()
        self.assertEqual(report["cards"]["pending_receivables_cents"], 3_901_000)
        self.assertEqual({(row["currency"], row["remaining_cents"]) for row in report["lists"]["pending_invoices"]},
                         {("USD", 120_000), ("TRY", 1_000)})

    def test_lira_invoice_is_unchanged(self):
        invoice = self.create(line(100, 0))
        self.assertEqual((invoice["currency"], invoice["exchange_rate_e4"], invoice["total_try_cents"]), ("TRY", 10_000, 100))

    def test_payment_has_its_own_rate(self):
        invoice = self.create(line(100_000, 0), **USD)
        self.assertIn("kur", self.pay_with(invoice["id"], 40_000, status=400).lower())
        payment = self.pay_with(invoice["id"], 40_000, 330_000)
        self.assertEqual((payment["exchange_rate_e4"], payment["try_cents"], payment["invoice_status"]), (330_000, 1_320_000, "partially_paid"))
        self.assertEqual(self.pay_with(invoice["id"], 60_000, 340_000)["invoice_status"], "paid")
        self.assertEqual(self.report()["cards"]["income_cents"], 1_320_000 + 2_040_000)
        detail = self.ok(self.client.get(f"/api/invoices/{invoice['id']}"))
        self.assertEqual((detail["paid_cents"], detail["remaining_cents"], detail["remaining_try_cents"]), (100_000, 0, 0))
        self.assertEqual([(row["amount_cents"], row["exchange_rate_e4"]) for row in detail["payments"]],
                         [(40_000, 330_000), (60_000, 340_000)])
        record = next(row for row in self.records() if row["foreign_cents"] == 40_000)
        self.assertEqual((record["currency"], record["cents"], record["exchange_rate_e4"]), ("USD", 1_320_000, 330_000))

    def test_refund_has_its_own_rate(self):
        invoice = self.create(line(100_000, 0), **USD)
        self.pay_with(invoice["id"], 100_000, 330_000)
        self.assertIn("kur", self.pay_with(invoice["id"], 100, status=400, kind="refunds").lower())
        refund = self.pay_with(invoice["id"], 50_000, 350_000, kind="refunds")
        self.assertEqual((refund["exchange_rate_e4"], refund["try_cents"]), (350_000, 1_750_000))
        self.assertEqual(self.report()["cards"]["expense_cents"], 1_750_000)
        message = self.pay_with(invoice["id"], 50_001, 350_000, status=400, kind="refunds")
        self.assertIn("500,00 USD", message)

    def test_cancelling_a_paid_invoice_needs_the_rate_of_the_refund(self):
        invoice = self.create(line(100_000, 0), **USD)
        self.pay_with(invoice["id"], 100_000, 330_000)
        url = f"/api/invoices/{invoice['id']}/cancel"
        self.assertIn("kur", self.error(self.client.post(url, json={"refund_cents": 100_000})).lower())
        answer = self.ok(self.client.post(url, json={"refund_cents": 100_000, "exchange_rate_e4": 360_000}))
        self.assertIn("1.000,00 USD", answer["message"])
        self.assertEqual([row["cents"] for row in self.records() if row["type"] == "expense"], [3_600_000])
        unpaid = self.create(line(100, 0), **USD)
        self.ok(self.client.post(f"/api/invoices/{unpaid['id']}/cancel", json={"refund_cents": 0}))

    def test_rate_on_a_lira_invoice_is_rejected(self):
        invoice = self.create(line(100_000, 0))
        self.assertIn("kur", self.pay_with(invoice["id"], 100, 330_000, status=400))
        self.assertEqual(self.pay_with(invoice["id"], 100, 10_000)["try_cents"], 100)

    def test_editing_currency_and_rate(self):
        invoice = self.create(line(100, 0), **USD)
        url = f"/api/invoices/{invoice['id']}"
        self.assertIn("yenileyip", self.error(self.client.put(url, json=self.body([line(100, 0)]))))
        changed = self.ok(self.client.put(url, json=self.body([line(100, 0)], currency="EUR", exchange_rate_e4=400_000)))
        self.assertEqual((changed["currency"], changed["total_try_cents"]), ("EUR", 4_000))
        changed = self.ok(self.client.put(url, json=self.body([line(100, 0)], currency="TRY")))
        self.assertEqual((changed["currency"], changed["exchange_rate_e4"]), ("TRY", 10_000))

    def test_limits(self):
        for extra in ({"currency": "JPY"}, {"currency": "USD"}, {"currency": "TRY", "exchange_rate_e4": 5}):
            with self.subTest(extra):
                self.error(self.client.post("/api/invoices", json=self.body([line(100, 0)], **extra)))
        big = self.body([line(99_999_999_999, 20)], currency="USD", exchange_rate_e4=100_000_000)
        self.assertIn("üst sınır", self.error(self.client.post("/api/invoices", json=big)))
        invoice = self.create(line(99_999_999_999, 0), **USD)
        self.assertIn("üst sınır", self.pay_with(invoice["id"], 99_999_999_999, 100_000_000, status=400))
        self.assertIn("1 kuruş", self.pay_with(invoice["id"], 1, 1, status=400))
        self.assertEqual(self.rows("SELECT COUNT(*) FROM transactions"), [(0,)])

    def test_pdf_shows_the_currency_and_the_lira_equivalent(self):
        invoice = self.create(line(100_000, 20), **USD)
        with mock.patch("hesap.pdf.canvas.Canvas", RecordingCanvas):
            self.assertEqual(self.client.get(f"/api/reports/invoices/{invoice['id']}/pdf").status_code, 200)
            texts = RecordingCanvas.last.on_page(1)
            self.assertIn("1.200,00 USD", texts)
            self.assertIn("39.000,00 TL", texts)
            self.assertIn("1 USD = 32,50 TL", " ".join(texts))
            self.assertFalse(any(text.endswith("1.200,00 TL") for text in texts))
            self.assertEqual(self.client.get("/api/reports/summary/pdf?year=2026&month=1").status_code, 200)
            self.assertIn("39.000,00 TL", RecordingCanvas.last.on_page(1))


class CsvTests(CurrencyCase):
    def test_exports_hold_both_amounts(self):
        invoice = self.create(line(100_000, 0), **USD)
        self.pay_with(invoice["id"], 40_000, 330_000)
        self.create(line(500, 0))
        lira, foreign = self.table("/api/reports/invoices/export")
        self.assertEqual((foreign["Toplam Tutar (TL)"], foreign["Kalan Bakiye (TL)"]), ("32500,00", "19500,00"))
        self.assertEqual([foreign[name] for name in ("Para Birimi", "Kur", "Toplam Tutar (Döviz)", "Kalan Bakiye (Döviz)")],
                         ["USD", "32,5000", "1000,00", "600,00"])
        self.assertEqual([lira[name] for name in ("Toplam Tutar (TL)", "Para Birimi", "Kur", "Toplam Tutar (Döviz)")], ["5,00", "TRY", "", ""])
        (record,) = self.table("/api/reports/transactions/export")
        self.assertEqual([record[name] for name in ("Tutar (TL)", "Para Birimi", "Tutar (Döviz)", "Kur")],
                         ["13200,00", "USD", "400,00", "33,0000"])

    def test_exported_file_can_be_imported_again(self):
        self.ok(self.client.post("/api/transactions", json={**RECORD, **USD, "foreign_cents": 10_050}), 201)
        self.ok(self.client.post("/api/transactions", json={**RECORD, "cents": 100}), 201)
        text = self.client.get("/api/reports/transactions/export").get_data(as_text=True)
        rows = self.ok(self.client.post("/api/imports/transactions/preview", json={"csv": text}))["rows"]
        self.assertEqual([(row["error"], row["duplicate"]) for row in rows], [(None, True)] * 2)
        records = [row["record"] for row in rows]
        self.ok(self.client.post("/api/imports/transactions", json={"records": records}), 201)
        found = sorted((row["currency"], row["cents"], row["foreign_cents"] or 0) for row in self.records())
        self.assertEqual(found, [("TRY", 100, 0)] * 2 + [("USD", 326_625, 10_050)] * 2)

    def test_import_errors(self):
        header = "Tarih;Tür;Kategori;Açıklama;Tutar (TL);Para Birimi;Tutar (Döviz);Kur\n2026-01-01;Gider;Kira;X;"
        for cells, word in ((";JPY;1;1", "Para birimi"), (";USD;1;", "Kur"), (";USD;;32,5", "utar"), (";USD;1;32,12345", "Kur"),
                            ("5;TRY;1;", "döviz")):
            with self.subTest(cells):
                (row,) = self.ok(self.client.post("/api/imports/transactions/preview", json={"csv": header + cells}))["rows"]
                self.assertIn(word, row["error"] or "")
        (row,) = self.ok(self.client.post("/api/imports/transactions/preview", json={"csv": header + ";usd;1.000,50;32,5"}))["rows"]
        self.assertEqual((row["error"], row["record"]["cents"], row["record"]["currency"]), (None, 3_251_625, "USD"))


class StoredValueTests(CurrencyCase):
    def test_database_refuses_mixed_values(self):
        category = self.rows("SELECT id FROM categories WHERE type = 'expense'")[0][0]
        insert = ("INSERT INTO transactions (business_id, category_id, type, amount_cents, transaction_date, description, "
                  "currency, foreign_cents) VALUES (1, ?, 'expense', 1, '2026-01-01', 'X', ?, ?)")
        for currency, foreign in (("USD", None), ("TRY", 5), ("JPY", 5), ("USD", 0)):
            with self.subTest(currency=currency, foreign=foreign), self.assertRaises(sqlite3.IntegrityError):
                self.rows(insert, category, currency, foreign)


if __name__ == "__main__":
    unittest.main()
