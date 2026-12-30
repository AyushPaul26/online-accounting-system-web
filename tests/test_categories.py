"""Gelir ve gider kategorilerinin yönetimi (#57)."""

from contextlib import closing
import csv
import io
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from database.init_db import STARTER_CATEGORIES
import server
from tests.helpers import sign_in

URL = "/api/categories"
HUGE_ID = 10 ** 30  # 64 bite sığmaz; SQLite'a parametre olarak verilirse hata oluşur


class CategoryCase(unittest.TestCase):
    """Two businesses with the starter categories; the client belongs to the first one."""

    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.addCleanup(os.remove, self.path)
        patcher = mock.patch.object(server, "DB_PATH", Path(self.path))
        patcher.start()
        self.addCleanup(patcher.stop)
        with closing(self.connect()) as conn:
            conn.executescript((ROOT_DIR / "database" / "schema.sql").read_text(encoding="utf-8"))
            for business in (1, 2):
                conn.execute("INSERT INTO businesses (id, name) VALUES (?, ?)", (business, f"İşletme {business}"))
                conn.execute("INSERT INTO users (username, password_hash, business_id) VALUES (?, 'x', ?)",
                             (f"kullanici{business}", business))
                conn.execute("INSERT INTO customers (id, business_id, name) VALUES (?, ?, 'Müşteri')",
                             (business, business))
                server.starter_categories(conn, business)
            conn.commit()
        self.client = self.client_of(1)

    def connect(self):
        conn = sqlite3.connect(self.path)
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def client_of(self, business_id):
        client = server.app.test_client()
        sign_in(client, business_id)
        return client

    def query(self, sql, *params):
        with closing(self.connect()) as conn:
            rows = conn.execute(sql, params).fetchall()
            conn.commit()
        return rows

    def category_id(self, name, business_id=1):
        return self.query("SELECT id FROM categories WHERE name = ? AND business_id = ?", name, business_id)[0][0]

    def names(self, kind, client=None):
        return [item["name"] for item in (client or self.client).get(f"{URL}?type={kind}").get_json()]

    def check(self, response, status):
        """Return the JSON body; an error must also carry a message."""
        self.assertEqual(response.status_code, status, response.get_data(as_text=True))
        body = response.get_json()
        if status >= 400:
            self.assertTrue(body["error"])
        return body

    def add(self, name, kind="income", client=None):
        return self.check((client or self.client).post(URL, json={"name": name, "type": kind}), 201)

    def add_transaction(self, category="Hizmet geliri", kind="income", cents=10_000, day="2026-11-05", client=None):
        return self.check((client or self.client).post("/api/transactions", json={
            "type": kind, "cents": cents, "date": day, "category": category, "description": "Kayıt"}), 201)

    def add_invoice(self, number="FTR-1", cents=10_000):
        return self.check(self.client.post("/api/invoices", json={
            "customer_id": 1, "invoice_number": number, "issue_date": "2026-11-01", "due_date": "2026-11-30",
            "items": [{"description": "Hizmet", "quantity_milli": 1000, "unit_amount_cents": cents, "vat_rate": 0}]}), 201)["id"]

    def pay(self, invoice_id, client=None, **fields):
        return (client or self.client).post(f"/api/invoices/{invoice_id}/payments", json={
            "amount_cents": 1_000, "payment_date": "2026-11-05", **fields})

    def delete(self, category_id, move_to=None, client=None):
        query = {} if move_to is None else {"move_to": move_to}
        return (client or self.client).delete(f"{URL}/{category_id}", query_string=query)

    def assert_no_orphans(self):
        self.assertEqual(self.query("PRAGMA foreign_key_check"), [])


class ListTests(CategoryCase):
    def test_income_comes_first_then_creation_order(self):
        self.add("Aidat", "expense")
        self.add("Abonelik")
        body = self.check(self.client.get(URL), 200)
        expected = [name for name, kind in STARTER_CATEGORIES if kind == "income"] + ["Abonelik"]
        expected += [name for name, kind in STARTER_CATEGORIES if kind == "expense"] + ["Aidat"]
        self.assertEqual([item["name"] for item in body], expected)
        self.assertEqual(set(body[0]), {"id", "name", "type", "transaction_count"})

    def test_counts_only_own_records_of_each_category(self):
        self.add_transaction()
        self.add_transaction()
        self.add_transaction("Kira", "expense")
        self.add_transaction(client=self.client_of(2))
        counts = {item["name"]: item["transaction_count"] for item in self.client.get(URL).get_json()}
        self.assertEqual({name: count for name, count in counts.items() if count}, {"Hizmet geliri": 2, "Kira": 1})

    def test_type_filter(self):
        self.assertEqual(self.names("income"), ["Hizmet geliri", "Ürün satışı", "Diğer gelirler"])
        self.assertEqual({item["type"] for item in self.client.get(f"{URL}?type=expense").get_json()}, {"expense"})
        self.assertEqual(len(self.client.get(f"{URL}?type=").get_json()), len(STARTER_CATEGORIES))
        self.check(self.client.get(f"{URL}?type=gelir"), 400)

    def test_every_endpoint_needs_a_session(self):
        guest = server.app.test_client()
        for method, url in (("get", URL), ("post", URL), ("put", f"{URL}/1"), ("delete", f"{URL}/1")):
            with self.subTest(method):
                self.check(getattr(guest, method)(url, json={"name": "X", "type": "income"}), 401)
        self.assertEqual(len(self.client.get(URL).get_json()), len(STARTER_CATEGORIES))


class SaveTests(CategoryCase):
    def test_new_category_is_usable(self):
        created = self.add("  Danışmanlık  ")
        self.assertEqual(created, {"id": created["id"], "name": "Danışmanlık", "type": "income", "transaction_count": 0})
        self.assertEqual(self.add_transaction("Danışmanlık")["category"], "Danışmanlık")
        listed = [item for item in self.client.get(URL).get_json() if item["id"] == created["id"]]
        self.assertEqual(listed, [{**created, "transaction_count": 1}])

    def test_name_rules(self):
        rent = self.category_id("Kira")
        invalid = [None, 5, [], "", "   ", "a" * 41, "a\nb", "a\tb", "a\x00b", "a\x7fb", "a\u2028b", "a\u2029b", "a\ud800b"]
        for name in invalid:
            with self.subTest(repr(name)):
                self.check(self.client.post(URL, json={"name": name, "type": "expense"}), 400)
                self.check(self.client.put(f"{URL}/{rent}", json={"name": name}), 400)
        for body in ([], "metin", None):
            with self.subTest(body):
                self.check(self.client.post(URL, json=body), 400)
                self.check(self.client.put(f"{URL}/{rent}", json=body), 400)
        self.assertEqual(self.names("expense").count("Kira"), 1)
        self.add("a")
        self.add(f" {'ş' * 40} ")

    def test_type_is_required_when_adding(self):
        for kind in (None, "", "gelir", 1, ["income"]):
            with self.subTest(kind):
                self.check(self.client.post(URL, json={"name": "Yeni", "type": kind}), 400)
        self.check(self.client.post(URL, json={"name": "Yeni"}), 400)

    def test_same_name_is_rejected_with_turkish_letters(self):
        self.add("Işık İŞLERİ", "expense")
        rent = self.category_id("Kira")
        for name in ("Işık İŞLERİ", "ışık işleri", "IŞIK İŞLERİ", " işik işlerı "):
            with self.subTest(name):
                self.check(self.client.post(URL, json={"name": name, "type": "expense"}), 409)
                self.check(self.client.put(f"{URL}/{rent}", json={"name": name}), 409)
        self.add("ışık işleri", "income")  # diğer türde serbest
        self.add("ışık işleri", "expense", self.client_of(2))  # başka işletmede serbest

    def test_rename_may_change_only_the_letter_case(self):
        rent = self.category_id("Kira")
        for name in ("KİRA", "KIRA", "Kira", "Kira"):
            body = self.check(self.client.put(f"{URL}/{rent}", json={"name": name}), 200)
            self.assertEqual(body, {"id": rent, "name": name, "type": "expense", "transaction_count": 0})

    def test_type_cannot_change(self):
        rent = self.category_id("Kira")
        for kind in ("income", "başka", None):
            with self.subTest(kind):
                self.check(self.client.put(f"{URL}/{rent}", json={"name": "Yeni", "type": kind}), 400)
        self.assertIn("Kira", self.names("expense"))
        self.check(self.client.put(f"{URL}/{rent}", json={"name": "Yeni", "type": "expense"}), 200)

    def test_new_name_shows_on_old_records_everywhere(self):
        record = self.add_transaction("Kira", "expense")
        self.check(self.client.put(f"{URL}/{self.category_id('Kira')}", json={"name": "=Ofis kirası"}), 200)

        (listed,) = self.client.get("/api/transactions?q=ofis").get_json()
        self.assertEqual(listed, {**record, "category": "=Ofis kirası"})
        summary = self.client.get("/api/dashboard/summary?year=2026&month=11").get_json()
        self.assertEqual([item["category"] for item in summary["charts"]["categories_breakdown"]], ["=Ofis kirası"])
        self.assertEqual(summary["lists"]["recent_transactions"][0]["category"], "=Ofis kirası")
        text = self.client.get("/api/reports/transactions/export").data.decode("utf-8-sig")
        self.assertEqual(list(csv.reader(io.StringIO(text), delimiter=";"))[1][2], "'=Ofis kirası")
        written = []
        draw = server.canvas.Canvas.drawString

        def recording_draw(canvas, x, y, text, *args, **kwargs):
            written.append(text)
            return draw(canvas, x, y, text, *args, **kwargs)

        with mock.patch.object(server.canvas.Canvas, "drawString", recording_draw):
            self.assertEqual(self.client.get("/api/reports/summary/pdf?year=2026&month=11").status_code, 200)
        self.assertEqual(written.count("=Ofis kirası"), 2)  # gider dağılımı ve son hareketler


class DeleteTests(CategoryCase):
    def test_unused_category_needs_no_target(self):
        self.assertEqual(self.check(self.delete(self.category_id("Kira")), 200), {"moved": 0})
        self.assertNotIn("Kira", self.names("expense"))
        self.assertIn("Kira", self.names("expense", self.client_of(2)))

    def test_used_category_without_target_changes_nothing(self):
        self.add_transaction("Kira", "expense")
        for move_to in (None, ""):
            body = self.check(self.delete(self.category_id("Kira"), move_to), 409)
            self.assertEqual(body["transaction_count"], 1)
        self.assertEqual(self.client.get("/api/transactions").get_json()[0]["category"], "Kira")

    def test_records_move_and_totals_stay(self):
        source, target = self.category_id("Hizmet geliri"), self.category_id("Ürün satışı")
        invoice_id = self.add_invoice()
        self.check(self.pay(invoice_id), 201)
        self.add_transaction(cents=333)
        self.add_transaction("Ürün satışı", cents=444)
        self.add_transaction("Kira", "expense", cents=555)
        other = self.client_of(2)
        self.add_transaction(client=other)

        def state():
            summary = self.client.get("/api/dashboard/summary?year=2026&month=11").get_json()
            records = [{key: value for key, value in record.items() if key != "category"}
                       for record in self.client.get("/api/transactions").get_json()]
            return (summary["cards"], summary["charts"], records, self.client.get(f"/api/invoices/{invoice_id}").get_json(),
                    self.query("SELECT * FROM invoice_payments"), other.get("/api/transactions").get_json())

        before = state()
        self.assertEqual(self.check(self.delete(source, target), 200), {"moved": 2})
        self.assertEqual(state(), before)
        self.assertEqual({record["category"] for record in self.client.get("/api/transactions?type=income").get_json()},
                         {"Ürün satışı"})
        self.assertEqual(self.names("income"), ["Ürün satışı", "Diğer gelirler"])
        self.assert_no_orphans()

    def test_target_must_be_another_own_category_of_the_same_type(self):
        rent = self.category_id("Kira")
        self.add_transaction("Kira", "expense")
        targets = [rent, self.category_id("Hizmet geliri"), self.category_id("Ulaşım", 2), 999, HUGE_ID, "abc", "-1", "1.5", "²"]
        for move_to in targets:
            with self.subTest(move_to):
                self.check(self.delete(rent, move_to), 400)
        self.assertEqual(self.client.get("/api/transactions").get_json()[0]["category"], "Kira")
        self.check(self.delete(self.category_id("Personel"), 999), 400)  # kaydı olmasa da geçersiz hedef

    def test_last_category_of_a_type_stays(self):
        for name in ("Ürün satışı", "Diğer gelirler"):
            self.check(self.delete(self.category_id(name)), 200)
        last = self.category_id("Hizmet geliri")
        self.assertNotIn("transaction_count", self.check(self.delete(last), 409))
        self.add_transaction()
        self.assertNotIn("transaction_count", self.check(self.delete(last), 409))
        self.assertEqual(self.names("income"), ["Hizmet geliri"])

    def test_foreign_and_unknown_categories_are_not_found(self):
        for category_id in (self.category_id("Kira", 2), 999, HUGE_ID):
            with self.subTest(category_id):
                self.check(self.client.put(f"{URL}/{category_id}", json={"name": "Ele geçirildi"}), 404)
                self.check(self.delete(category_id), 404)
                self.check(self.delete(category_id, self.category_id("Ulaşım")), 404)
        self.assertEqual(self.names("expense", self.client_of(2)), self.names("expense"))


class PaymentCategoryTests(CategoryCase):
    def paid_into(self, response):
        """Name of the category that holds the income record of the payment."""
        transaction_id = self.check(response, 201)["transaction_id"]
        return self.query("SELECT c.name FROM transactions t JOIN categories c ON c.id = t.category_id "
                          "WHERE t.id = ?", transaction_id)[0][0]

    def test_chosen_category_is_used(self):
        invoice_id = self.add_invoice()
        self.assertEqual(self.paid_into(self.pay(invoice_id, category_id=self.category_id("Ürün satışı"))), "Ürün satışı")

    def test_invalid_category_saves_nothing(self):
        invoice_id = self.add_invoice()
        own = self.category_id("Hizmet geliri")
        for value in (self.category_id("Kira"), self.category_id("Hizmet geliri", 2), 999, HUGE_ID, 0, -1,
                      True, str(own), float(own), [own], ""):
            with self.subTest(repr(value)):
                self.check(self.pay(invoice_id, category_id=value), 400)
        self.assertEqual(self.query("SELECT COUNT(*) FROM transactions"), [(0,)])
        self.assertEqual(self.client.get(f"/api/invoices/{invoice_id}").get_json()["status"], "unpaid")

    def test_default_category(self):
        invoice_id = self.add_invoice()
        self.assertEqual(self.paid_into(self.pay(invoice_id)), "Hizmet geliri")
        self.assertEqual(self.paid_into(self.pay(invoice_id, category_id=None)), "Hizmet geliri")
        # Ad aramasının sırası değil, oluşturulma sırası geçerlidir ("Abonelik" alfabede önce gelir).
        self.add("Abonelik")
        self.check(self.delete(self.category_id("Hizmet geliri"), self.category_id("Diğer gelirler")), 200)
        self.assertEqual(self.paid_into(self.pay(invoice_id)), "Ürün satışı")

    def test_business_without_income_category_gets_an_explanation(self):
        invoice_id = self.add_invoice()
        self.query("DELETE FROM categories WHERE business_id = 1 AND type = 'income'")
        self.check(self.pay(invoice_id), 400)
        self.assertEqual(self.query("SELECT COUNT(*) FROM invoice_payments"), [(0,)])


class TransactionFilterTests(CategoryCase):
    def found(self, **filters):
        """Descriptions in the list; the CSV must hold the same records."""
        records = self.check(self.client.get("/api/transactions", query_string=filters), 200)
        res = self.client.get("/api/reports/transactions/export", query_string=filters)
        self.assertEqual(res.status_code, 200)
        rows = list(csv.reader(io.StringIO(res.data.decode("utf-8-sig")), delimiter=";"))[1:]
        self.assertEqual([row[2] for row in rows], [record["category"] for record in records])
        return [record["category"] for record in records]

    def test_category_filter(self):
        self.add_transaction()
        self.add_transaction("Kira", "expense")
        self.add_transaction("Kira", "expense", day="2026-10-05")
        self.add_transaction("Kira", "expense", client=self.client_of(2))
        rent = self.category_id("Kira")
        self.assertEqual(self.found(category_id=rent), ["Kira", "Kira"])
        self.assertEqual(self.found(category_id=f" {rent} ", month="2026-10"), ["Kira"])
        self.assertEqual(self.found(category_id=rent, type="income"), [])
        self.assertEqual(len(self.found(category_id="")), 3)
        for unknown in (self.category_id("Kira", 2), 999, HUGE_ID):
            self.assertEqual(self.found(category_id=unknown), [])
        page = self.client.get(f"/api/transactions?category_id={rent}&limit=1").get_json()
        self.assertEqual((page["total"], len(page["items"])), (2, 1))

    def test_invalid_category_filter(self):
        for value in ("abc", "1abc", "1.5", "-1", "1 OR 1=1", "²", "1_0"):
            for url in ("/api/transactions", "/api/reports/transactions/export"):
                with self.subTest(url=url, value=value):
                    self.check(self.client.get(url, query_string={"category_id": value}), 400)


class ConcurrentCategoryTests(CategoryCase):
    def send_together(self, sends):
        """Send all requests at the same moment and return their responses."""
        barrier = threading.Barrier(len(sends), timeout=30)
        responses = [None] * len(sends)

        def run(index):
            client = self.client_of(1)
            barrier.wait()
            responses[index] = sends[index](client)

        threads = [threading.Thread(target=run, args=(index,)) for index in range(len(sends))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        return responses

    def send_while_deleting(self, category_id, send):
        """Send a request while another connection holds the uncommitted deletion of a category."""
        result = []
        thread = threading.Thread(target=lambda: result.append(send(self.client_of(1))))
        with closing(self.connect()) as other:
            other.execute("BEGIN IMMEDIATE")
            other.execute("DELETE FROM categories WHERE id = ?", (category_id,))
            thread.start()
            time.sleep(0.4)  # istek, silme kesinleşmeden önce okuma noktasına varsın
            other.commit()
            thread.join()
        return result[0]

    def record(self, category="Kira"):
        return {"type": "expense", "cents": 100, "date": "2026-11-05", "category": category, "description": "Kayıt"}

    def test_new_record_does_not_use_a_category_that_is_being_deleted(self):
        res = self.send_while_deleting(
            self.category_id("Kira"), lambda client: client.post("/api/transactions", json=self.record()))
        self.check(res, 400)
        self.assertEqual(self.query("SELECT COUNT(*) FROM transactions"), [(0,)])

    def test_edited_record_does_not_use_a_category_that_is_being_deleted(self):
        saved = self.add_transaction("Ulaşım", "expense")
        res = self.send_while_deleting(self.category_id("Kira"), lambda client: client.put(
            f"/api/transactions/{saved['id']}", json=self.record()))
        self.check(res, 400)
        self.assertEqual(self.client.get("/api/transactions").get_json(), [saved])

    def test_payment_does_not_use_a_category_that_is_being_deleted(self):
        invoice_id, category_id = self.add_invoice(), self.category_id("Ürün satışı")
        res = self.send_while_deleting(category_id, lambda client: self.pay(invoice_id, client, category_id=category_id))
        self.check(res, 400)

    def test_parallel_delete_and_new_records(self):
        target = self.category_id("Ulaşım")
        for round_no in range(5):
            name = f"Geçici {round_no}"
            category_id = self.add(name, "expense")["id"]
            kept = self.query("SELECT COUNT(*) FROM transactions")[0][0]
            responses = self.send_together(
                [lambda client: self.delete(category_id, target, client)]
                + [lambda client: client.post("/api/transactions", json=self.record(name))] * 5)
            moved = self.check(responses[0], 200)["moved"]
            statuses = [res.status_code for res in responses[1:]]
            self.assertTrue(all(status in (201, 400) for status in statuses), statuses)
            self.assertEqual(statuses.count(201), moved)
            self.assertEqual(self.query("SELECT COUNT(*) FROM transactions WHERE category_id = ?", target)[0][0],
                             kept + moved)
            self.assert_no_orphans()

    def test_parallel_requests_add_one_category(self):
        names = ["Işık", "IŞIK", "ışık", "Işık", "İşık", "işık"]
        for round_no in range(5):
            responses = self.send_together([
                lambda client, name=f"{name} {round_no}": client.post(URL, json={"name": name, "type": "income"})
                for name in names])
            self.assertEqual(sorted(res.status_code for res in responses), [201] + [409] * 5)
            self.assertEqual(len(self.names("income")), 4 + round_no)

    def test_parallel_renames_to_one_name(self):
        ids = [item["id"] for item in self.client.get(f"{URL}?type=income").get_json()]
        responses = self.send_together([
            lambda client, category_id=category_id: client.put(f"{URL}/{category_id}", json={"name": "Ortak"})
            for category_id in ids])
        self.assertEqual(sorted(res.status_code for res in responses), [200, 409, 409])

    def test_parallel_deletes_keep_the_last_category(self):
        for _ in range(5):
            self.query("DELETE FROM transactions")
            self.query("DELETE FROM categories WHERE business_id = 1 AND type = 'income'")
            first, second = self.add("Bir")["id"], self.add("İki")["id"]
            self.add_transaction("Bir")
            self.add_transaction("İki")
            responses = self.send_together([lambda client: self.delete(first, second, client),
                                            lambda client: self.delete(second, first, client)])
            self.assertEqual(sorted(res.status_code for res in responses), [200, 409])
            self.assertEqual(self.client.get(f"{URL}?type=income").get_json()[0]["transaction_count"], 2)
            self.assertEqual(len(self.names("income")), 1)
            self.assert_no_orphans()


if __name__ == "__main__":
    unittest.main()
