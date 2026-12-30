"""İade ve tahsilatı olan faturanın iptali (#63)."""

from contextlib import closing
import csv
import io
import sqlite3
from unittest import mock
import unittest

import server
from tests.helpers import sign_in
from tests.test_line_vat import LineVatCase, line, old_schema
from tests.test_reports import RecordingCanvas

TODAY = "2026-03-15"


class RefundCase(LineVatCase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch("hesap.invoices.today_local", lambda: server.datetime.fromisoformat(TODAY).date())
        patcher.start()
        self.addCleanup(patcher.stop)
        self.invoice_id = self.create(line(10000, 20))["id"]  # 120,00 TL
        self.url = f"/api/invoices/{self.invoice_id}"

    def refund(self, cents, date="2026-02-01", status=201, **extra):
        response = self.client.post(f"{self.url}/refunds", json={"amount_cents": cents, "refund_date": date, **extra})
        self.assertEqual(response.status_code, status, response.get_json())
        return response.get_json()

    def cancel(self, status=200, **body):
        response = self.client.post(f"{self.url}/cancel", json=body)
        self.assertEqual(response.status_code, status, response.get_json())
        return response.get_json()

    def detail(self):
        return self.ok(self.client.get(self.url))

    def money(self):
        """(status, collected, refunded, remaining debt)"""
        detail = self.detail()
        return tuple(detail[key] for key in ("status", "paid_cents", "refunded_cents", "remaining_cents"))

    def expenses(self):
        return [(row["category"], row["cents"], row["date"]) for row in
                self.ok(self.client.get("/api/transactions?type=expense"))]


class RefundTests(RefundCase):
    def test_partial_refund_is_an_expense_and_keeps_the_payment(self):
        self.pay(self.invoice_id, 12000)
        result = self.refund(5000)
        self.assertEqual((result["amount_cents"], result["refund_date"]), (5000, "2026-02-01"))
        self.assertEqual(self.money(), ("paid", 12000, 5000, 0))
        self.assertEqual(self.expenses(), [("İadeler", 5000, "2026-02-01")])
        detail = self.detail()
        self.assertEqual(len(detail["payments"]), 1)
        self.assertEqual([{key: row[key] for key in ("id", "amount_cents", "refund_date", "transaction_id")}
                          for row in detail["refunds"]],
                         [{"id": result["refund_id"], "amount_cents": 5000, "refund_date": "2026-02-01",
                           "transaction_id": result["transaction_id"]}])
        record = self.ok(self.client.get("/api/transactions?type=expense"))[0]
        self.assertEqual((record["invoice_id"], record["description"]), (self.invoice_id, "İade: #FTR-2026-001 - Müşteri"))

    def test_refund_does_not_reopen_the_debt(self):
        self.pay(self.invoice_id, 5000)
        self.refund(5000)
        self.assertEqual(self.money(), ("partially_paid", 5000, 5000, 7000))
        self.pay(self.invoice_id, 7000)
        self.assertEqual(self.money(), ("paid", 12000, 5000, 0))
        cards = self.ok(self.client.get("/api/dashboard/summary?year=2026&month=2"))["cards"]
        self.assertEqual((cards["expense_cents"], cards["pending_receivables_cents"]), (5000, 0))

    def test_refunds_never_exceed_the_collected_amount(self):
        self.assertIn("iade edilecek tahsilat yok", self.refund(1, status=400)["error"])
        self.pay(self.invoice_id, 12000)
        self.assertEqual(self.refund(12001, status=400)["error"],
                         "İade tutarı iade edilebilir tahsilattan (120,00 TL) fazla olamaz.")
        self.refund(11000)
        self.assertIn("(10,00 TL)", self.refund(1001, status=400)["error"])
        self.refund(1000)
        self.refund(1, status=400)
        self.assertEqual(self.money(), ("paid", 12000, 12000, 0))

    def test_invalid_refunds(self):
        self.pay(self.invoice_id, 12000)
        for cents in (0, -1, 1.5, "100", None, True, 2**63):
            with self.subTest(cents):
                self.refund(cents, status=400)
        for date in ("2026-01-01", "2026-03-16", "01.02.2026", "2026-02-30", "", None, 5):  # tahsilat 2026-01-02
            with self.subTest(date):
                self.assertIn("İade tarihi", self.refund(100, date, status=400)["error"])
        for body in ([], "x", None):
            self.error(self.client.post(f"{self.url}/refunds", json=body))
        self.error(self.client.post("/api/invoices/99/refunds", json={"amount_cents": 1, "refund_date": TODAY}), 404)
        self.assertEqual(self.expenses(), [])
        self.assertEqual([row["name"] for row in self.ok(self.client.get("/api/categories")) if row["name"] == "İadeler"], [])

    def test_wrong_refund_can_be_deleted(self):
        self.pay(self.invoice_id, 12000)
        wrong, right = self.refund(5000), self.refund(500)
        url = f"{self.url}/refunds/{wrong['refund_id']}"
        self.assertIn("message", self.ok(self.client.delete(url)))
        self.error(self.client.delete(url), 404)
        self.assertEqual(self.money(), ("paid", 12000, 500, 0))
        self.assertEqual(self.expenses(), [("İadeler", 500, "2026-02-01")])
        self.assertEqual([row["id"] for row in self.detail()["refunds"]], [right["refund_id"]])

    def test_payment_behind_a_refund_cannot_be_deleted(self):
        first, second = self.pay(self.invoice_id, 5000), self.pay(self.invoice_id, 7000)
        refund = self.refund(6000)
        for payment, left in ((first, 5000), (second, 7000)):
            response = self.client.delete(f"{self.url}/payments/{payment['payment_id']}")
            if left == 5000:
                self.ok(response)  # kalan 70,00 TL iadeyi karşılar
            else:
                self.assertIn("Önce iadeyi silin", self.error(response, 409))
        self.ok(self.client.delete(f"{self.url}/refunds/{refund['refund_id']}"))
        self.ok(self.client.delete(f"{self.url}/payments/{second['payment_id']}"))
        self.assertEqual(self.money(), ("unpaid", 0, 0, 12000))

    def test_refund_records_are_managed_from_the_invoice(self):
        self.pay(self.invoice_id, 12000)
        record_id = self.refund(5000)["transaction_id"]
        change = {"type": "expense", "cents": 1, "date": TODAY, "category": "Kira", "description": "X"}
        for response in (self.client.put(f"/api/transactions/{record_id}", json=change),
                         self.client.delete(f"/api/transactions/{record_id}")):
            self.assertIn("fatura iadesinden", self.error(response, 409))
        self.assertEqual(self.expenses(), [("İadeler", 5000, "2026-02-01")])

    def test_existing_category_is_used_whatever_its_case(self):
        self.ok(self.client.post("/api/categories", json={"name": "iadeler", "type": "expense"}), 201)
        self.pay(self.invoice_id, 12000)
        self.refund(100)
        self.refund(200)
        self.assertEqual({row[0] for row in self.expenses()}, {"iadeler"})

    def test_other_business_cannot_see_or_change_refunds(self):
        self.pay(self.invoice_id, 12000)
        refund = self.refund(5000)
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute("INSERT INTO businesses (id, name) VALUES (2, 'Diğer')")
            connection.execute("INSERT INTO users (username, password_hash, business_id) VALUES ('diger', 'x', 2)")
            connection.commit()
        other = server.app.test_client()
        sign_in(other, 2)
        self.error(other.post(f"{self.url}/refunds", json={"amount_cents": 1, "refund_date": TODAY}), 404)
        self.error(other.delete(f"{self.url}/refunds/{refund['refund_id']}"), 404)
        self.error(server.app.test_client().post(f"{self.url}/refunds", json={}), 401)
        self.assertEqual(self.money(), ("paid", 12000, 5000, 0))

    def test_csv_and_pdf_show_the_refund(self):
        self.pay(self.invoice_id, 12000)

        def drawn_texts():
            with mock.patch.object(server.canvas, "Canvas", RecordingCanvas):
                self.assertEqual(self.client.get(f"/api/reports/invoices/{self.invoice_id}/pdf").status_code, 200)
            return [text[4] for text in RecordingCanvas.last.texts]

        self.assertNotIn("İADE EDİLEN:", drawn_texts())
        self.refund(5050)
        texts = drawn_texts()
        self.assertEqual(texts[texts.index("İADE EDİLEN:") + 1], "50,50 TL")
        text = self.client.get("/api/reports/invoices/export").get_data(as_text=True).lstrip("\ufeff")
        row = next(csv.DictReader(io.StringIO(text), delimiter=";"))
        self.assertEqual((row["Tahsil Edilen (TL)"], row["İade Edilen (TL)"], row["Kalan Bakiye (TL)"]),
                         ("120,00", "50,50", "0,00"))

    def test_payment_limit_message_uses_the_turkish_format(self):
        invoice = self.create(line(123456, 0))
        self.assertEqual(self.pay(invoice["id"], 123457, status=400)["error"],
                         "Tahsilat tutarı kalan bakiyeden (1.234,56 TL) fazla olamaz.")


class CancelTests(RefundCase):
    def test_paid_invoice_is_cancelled_with_a_confirmed_refund(self):
        self.pay(self.invoice_id, 12000)
        self.refund(2000)
        for body in ({}, {"refund_cents": 12000}, {"refund_cents": 0}, {"refund_cents": "10000"}):
            with self.subTest(body):
                answer = self.cancel(409, **body)
                self.assertIn("100,00 TL", answer["error"])
                self.assertEqual(answer["refund_cents"], 10000)
        self.assertEqual(self.client.post(f"{self.url}/cancel").status_code, 409)  # eski arayüz gövde göndermez
        self.assertEqual(self.money(), ("paid", 12000, 2000, 0))
        self.assertEqual(self.cancel(refund_cents=10000)["status"], "cancelled")
        self.assertEqual(self.money()[:3], ("cancelled", 12000, 12000))
        self.assertEqual(self.expenses(), [("İadeler", 10000, TODAY), ("İadeler", 2000, "2026-02-01")])
        self.assertEqual(len(self.detail()["payments"]), 1)

    def test_unpaid_invoice_needs_no_confirmation(self):
        self.assertIsNone(self.detail()["cancelled_at"])
        self.assertEqual(self.client.post(f"{self.url}/cancel").status_code, 200)
        self.assertRegex(self.detail()["cancelled_at"], r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d$")
        self.assertEqual(self.expenses(), [])

    def test_fully_refunded_invoice_is_cancelled_without_another_refund(self):
        self.pay(self.invoice_id, 12000)
        self.refund(12000)
        self.cancel()
        self.assertEqual(self.money()[:3], ("cancelled", 12000, 12000))

    def test_refund_of_a_cancelled_invoice_can_be_corrected(self):
        self.pay(self.invoice_id, 12000)
        self.cancel(refund_cents=12000)
        refund_id = self.detail()["refunds"][0]["id"]
        self.ok(self.client.delete(f"{self.url}/refunds/{refund_id}"))
        self.refund(12000, "2026-03-01")
        self.assertEqual(self.money()[:3], ("cancelled", 12000, 12000))
        self.assertEqual(self.expenses(), [("İadeler", 12000, "2026-03-01")])

    def test_payment_that_arrives_during_the_confirmation(self):
        self.pay(self.invoice_id, 5000)
        self.pay(self.invoice_id, 1000)  # kullanıcı 50,00 TL'yi görürken eklendi
        self.assertEqual(self.cancel(409, refund_cents=5000)["refund_cents"], 6000)


class MigrationTests(unittest.TestCase):
    setUp = LineVatCase.setUp

    def test_old_database_gets_the_refund_table(self):
        self.path.unlink()
        with closing(sqlite3.connect(self.path)) as connection:
            connection.executescript(old_schema(9))
            connection.executescript("""
                INSERT INTO businesses (id, name) VALUES (1, 'Eski');
                INSERT INTO customers (id, business_id, name) VALUES (1, 1, 'M');
                INSERT INTO invoices (id, business_id, customer_id, invoice_number, issue_date, due_date, status)
                VALUES (1, 1, 1, 'X', '2026-01-01', '2026-01-31', 'cancelled');
            """)
        server.ensure_database_schema()
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute("SELECT status, cancelled_at FROM invoices").fetchall(), [("cancelled", None)])
            self.assertEqual(connection.execute("SELECT * FROM invoice_refunds").fetchall(), [])


if __name__ == "__main__":
    unittest.main()
