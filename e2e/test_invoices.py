"""Müşteri, fatura ve tahsilat akışları."""

import csv
from datetime import timedelta
import unittest
from urllib.parse import parse_qs, urlsplit

from browser_case import NOW, TODAY, BrowserTestCase, expect

NO_INVOICES = {"items": [], "total": 0, "page": 1, "limit": 50}


class CustomerTests(BrowserTestCase):
    def test_add_customer(self):
        self.register()
        self.open_page("customers")
        self.page.get_by_role("button", name="Yeni müşteri").click()
        form = self.page.locator("#customer-form")
        form.get_by_label("Ad soyad / Ünvan").fill("Işık Ltd.")
        form.get_by_label("E-posta").fill("bilgi@ornek.com")
        form.get_by_role("button", name="Müşteriyi kaydet").click()
        self.expect_toast("Müşteri eklendi.")

        self.page.reload()
        expect(self.row("customers", "Işık Ltd.")).to_contain_text("bilgi@ornek.com")


class InvoiceTests(BrowserTestCase):
    def test_dashboard_button_leads_to_a_new_invoice(self):
        self.register()
        self.add_customer("Işık Ltd.")
        self.open_page("dashboard")
        self.page.get_by_role("button", name="Fatura Oluştur").click()
        self.expect_page("invoices")
        self.page.get_by_role("button", name="Yeni fatura").click()

        form = self.page.locator("#invoice-form")
        expect(form.get_by_label("Düzenleme tarihi")).to_have_value(TODAY)
        form.get_by_label("Müşteri *").select_option(label="Işık Ltd.")
        form.get_by_label("Fatura numarası").fill("FTR-E2E")
        form.get_by_label("Açıklama").fill("Danışmanlık")
        form.get_by_label("Miktar").fill("2")
        form.get_by_label("Birim fiyat (TL)").fill("500")
        form.get_by_label("KDV uygula").check()
        expect(form.locator("#invoice-grand-total")).to_have_text("₺1.200,00")
        form.get_by_role("button", name="Faturayı kaydet").click()
        self.expect_toast("Fatura oluşturuldu.")
        expect(self.page.locator("#invoice-detail-title")).to_have_text("FTR-E2E")

        self.page.reload()
        row = self.row("invoices", "FTR-E2E")
        expect(row).to_contain_text("Işık Ltd.")
        expect(row).to_contain_text("₺1.200,00")
        expect(row).to_contain_text("Ödenmedi")


class InvoiceFilterTests(BrowserTestCase):
    def setUp(self):
        super().setUp()
        self.register()
        self.isik, self.demir = self.add_customer("Işık Ltd."), self.add_customer("Demir A.Ş.")
        self.add_invoice(self.isik, "FTR-101")
        self.add_invoice(self.demir, "FTR-102", due_date="2026-04-10")
        self.add_invoice(self.isik, "FTR-203", due_date="2026-04-20")
        self.open_page("invoices")
        self.expect_invoices("FTR-203", "FTR-102", "FTR-101")
        self.search = self.invoice_filter("Fatura ara")
        self.empty = self.page.locator("#invoice-empty")

    def download_csv(self):
        """CSV'deki fatura numaraları, dosyadaki sırayla."""
        with self.page.expect_download() as download:
            self.page.locator("#invoices-csv-button").click()
        with open(download.value.path(), encoding="utf-8-sig", newline="") as file:
            return [row["Fatura No"] for row in csv.DictReader(file, delimiter=";")]

    def test_search_by_number_or_customer_name(self):
        self.search.press_sequentially("ftr-10")
        self.expect_invoices("FTR-102", "FTR-101")
        expect(self.search).to_be_focused()
        expect(self.page.locator("#invoice-filter-status")).to_have_text("2 fatura bulundu.")

        self.search.fill("IŞIK")
        self.expect_invoices("FTR-203", "FTR-101")

        self.search.fill("yok böyle bir fatura")
        self.expect_invoices()
        expect(self.empty).to_contain_text("Filtreye uygun fatura bulunamadı")
        expect(self.empty.get_by_role("button")).to_be_hidden()
        expect(self.page.locator("#invoice-filter-status")).to_have_text("Filtreye uygun fatura bulunamadı")

    def test_customer_filter_follows_customer_changes(self):
        customer = self.page.locator("#invoice-customer-filter")  # başka sayfadayken de okunur
        self.add_customer("Boş Ltd.")
        self.page.reload()
        customer.select_option(label="Işık Ltd.")
        self.expect_invoices("FTR-203", "FTR-101")
        self.search.fill("101")
        self.expect_invoices("FTR-101")
        self.search.fill("")
        customer.select_option(label="Boş Ltd.")
        self.expect_invoices()

        self.page.get_by_role("link", name="Müşteriler").click()
        self.row_button(self.row("customers", "Boş Ltd."), "Düzenle").click()
        self.page.locator("#customer-form").get_by_label("Ad soyad / Ünvan").fill("Yeni Ad Ltd.")
        self.page.get_by_role("button", name="Değişiklikleri kaydet").click()
        self.expect_toast("Müşteri güncellendi.")
        expect(customer.locator("option:checked")).to_have_text("Yeni Ad Ltd.")

        self.row_button(self.row("customers", "Yeni Ad Ltd."), "Sil").click()
        self.page.get_by_role("button", name="Evet, sil").click()
        self.expect_toast("Müşteri silindi.")
        self.page.get_by_role("link", name="Faturalar", exact=True).click()
        self.expect_invoices("FTR-203", "FTR-102", "FTR-101")
        expect(customer.locator("option")).to_have_text(["Tüm müşteriler", "Demir A.Ş.", "Işık Ltd."])
        expect(customer).to_have_value("")

    def test_clear_button_resets_every_filter(self):
        fields = {"Fatura ara": "FTR", "Vade başlangıcı": "2026-04-01", "Vade bitişi": "2026-04-30"}
        for label, value in fields.items():
            self.invoice_filter(label).fill(value)
        self.invoice_filter("Müşteri").select_option(label="Demir A.Ş.")
        self.invoice_filter("Durum").select_option("paid")
        self.expect_invoices()
        self.page.get_by_role("button", name="Filtreleri temizle").click()
        self.expect_invoices("FTR-203", "FTR-102", "FTR-101")
        for label in (*fields, "Müşteri", "Durum"):
            expect(self.invoice_filter(label)).to_have_value("")

    def test_new_invoice_outside_the_filter_is_not_listed(self):
        self.invoice_filter("Müşteri").select_option(label="Işık Ltd.")
        self.expect_invoices("FTR-203", "FTR-101")
        for number, customer in (("FTR-301", "Demir A.Ş."), ("FTR-302", "Işık Ltd.")):
            self.page.get_by_role("button", name="Yeni fatura").click()
            form = self.page.locator("#invoice-form")
            form.get_by_label("Müşteri *").select_option(label=customer)
            form.get_by_label("Fatura numarası").fill(number)
            form.get_by_label("Açıklama").fill("Danışmanlık")
            form.get_by_label("Birim fiyat (TL)").fill("500")
            form.get_by_role("button", name="Faturayı kaydet").click()
            expect(self.page.locator("#invoice-detail-title")).to_have_text(number)
            self.page.locator("#invoice-detail-close").click()
        self.expect_invoices("FTR-302", "FTR-203", "FTR-101")

    def test_due_date_range_includes_both_ends(self):
        self.invoice_filter("Vade başlangıcı").fill("2026-04-10")
        self.expect_invoices("FTR-203", "FTR-102")
        self.invoice_filter("Vade bitişi").fill("2026-04-10")
        self.expect_invoices("FTR-102")

    def test_csv_contains_the_listed_invoices(self):
        self.assertEqual(self.download_csv(), ["FTR-203", "FTR-102", "FTR-101"])
        self.invoice_filter("Müşteri").select_option(label="Işık Ltd.")
        self.expect_invoices("FTR-203", "FTR-101")
        self.assertEqual(self.download_csv(), ["FTR-203", "FTR-101"])
        self.search.fill("101")  # aramanın gecikmesi beklenmeden indirilir
        self.assertEqual(self.download_csv(), ["FTR-101"])
        self.expect_invoices("FTR-101")

    def test_list_and_csv_send_the_same_parameters(self):
        requests = []

        def answer(route):
            requests.append(urlsplit(route.request.url))
            route.fulfill(json=NO_INVOICES)

        self.page.route("**/api/invoices?*", answer)
        self.page.route("**/api/reports/invoices/export*", answer)
        self.invoice_filter("Müşteri").select_option(label="Işık Ltd.")
        self.invoice_filter("Durum").select_option("overdue")
        self.expect_invoices()
        self.search.fill(" A&B %1 ")
        self.invoice_filter("Vade başlangıcı").fill("2026-04-01")
        self.invoice_filter("Vade bitişi").fill("2026-04-30")
        self.page.locator("#invoices-csv-button").click()
        self.expect_toast("Faturalar CSV olarak indirildi.")
        latest = {request.path: parse_qs(request.query) for request in requests}
        expected = {"q": ["A&B %1"], "customer_id": [str(self.isik["id"])], "status": ["overdue"],
                    "due_from": ["2026-04-01"], "due_to": ["2026-04-30"]}
        self.assertEqual(latest, {"/api/invoices": {**expected, "limit": ["50"], "page": ["1"]},
                                  "/api/reports/invoices/export": expected})

    def test_typing_sends_one_request_and_a_late_answer_is_ignored(self):
        queries, held = [], []

        def handle(route):
            query = parse_qs(urlsplit(route.request.url).query)["q"][0]
            queries.append(query)
            if query == "101":
                held.append(route)
            else:
                route.continue_()

        self.page.route("**/api/invoices?*", handle)
        self.page.clock.pause_at(NOW + timedelta(hours=1))  # tuşlar arası süre bilgisayarın hızına bağlı olmasın
        self.search.press_sequentially("101")
        with self.page.expect_request("**/api/invoices?*"):
            self.page.clock.run_for(250)
        self.page.clock.resume()
        self.expect_invoices("FTR-203", "FTR-102", "FTR-101")  # yanıt beklenirken liste ekranda kalır
        self.search.fill("203")
        self.expect_invoices("FTR-203")
        held[0].fulfill(json=NO_INVOICES)
        self.page.wait_for_timeout(200)
        self.expect_invoices("FTR-203")
        self.assertEqual(queries, ["101", "203"])

    def test_empty_account_and_failed_request_messages(self):
        self.page.route("**/api/invoices*", lambda route: route.fulfill(json=NO_INVOICES))
        self.page.reload()
        expect(self.empty).to_contain_text("Henüz fatura yok")
        expect(self.empty.get_by_role("button", name="İlk faturayı oluştur")).to_be_visible()

        self.page.unroute("**/api/invoices*")
        self.page.route("**/api/invoices?*", lambda route: route.fulfill(status=400, json={"error": "Geçersiz tarih."}))
        self.expect_console_error("400")
        self.search.fill("101")
        expect(self.empty).to_contain_text("Geçersiz tarih.")
        expect(self.page.locator("#invoice-filter-status")).to_have_text("Faturalar yüklenemedi: Geçersiz tarih.")
        self.page.unroute("**/api/invoices?*")
        self.page.get_by_role("button", name="Filtreleri temizle").click()
        self.expect_invoices("FTR-203", "FTR-102", "FTR-101")


class PaymentTests(BrowserTestCase):
    def setUp(self):
        super().setUp()
        self.register()
        self.add_invoice(self.add_customer(), "FTR-1")  # 1.000 TL + %20 KDV
        self.detail = self.page.locator("#invoice-detail-dialog")

    def add_payment(self, amount):
        self.open_page("invoices")
        self.row_button(self.row("invoices", "FTR-1"), "Tahsilat Ekle").click()
        form = self.page.locator("#invoice-payment-form")
        expect(form.get_by_label("Tahsilat tarihi")).to_have_value(TODAY)
        form.get_by_label("Tahsilat tutarı").fill(amount)
        form.get_by_role("button", name="Tahsilatı kaydet").click()
        self.expect_toast("Tahsilat kaydedildi ve mali hareketlere gelir olarak işlendi.")

    def test_payment_updates_the_status_and_adds_an_income_record(self):
        self.add_payment("450")
        expect(self.detail).to_contain_text("Kısmi ödendi")
        self.detail.get_by_role("button", name="Kapat").click()
        expect(self.row("invoices", "FTR-1")).to_contain_text("₺750,00")

        self.open_page("transactions")
        income = self.row("transactions", "FTR-1")
        expect(income).to_contain_text("+₺450,00")
        expect(self.row_button(income, "Sil")).to_have_count(0)  # yalnızca faturadan yönetilir

        self.add_payment("750")
        expect(self.detail.locator(".invoice-detail-meta")).to_contain_text("Ödendi")
        self.detail.get_by_role("button", name="Kapat").click()
        expect(self.row_button(self.row("invoices", "FTR-1"), "Tahsilat Ekle")).to_have_count(0)

    def test_deleting_a_payment_removes_its_income_record(self):
        self.add_transaction("Kalacak")
        self.add_payment("1200")
        delete = self.detail.get_by_role("button", name="tahsilatı sil")
        self.click_and_confirm(delete, "tutarındaki tahsilat silinsin mi?")
        self.expect_toast("Tahsilat silindi; ilgili gelir kaydı da kaldırıldı.")
        expect(self.detail).to_contain_text("Bu faturaya henüz tahsilat girilmedi.")
        expect(self.detail.locator(".invoice-detail-meta")).to_contain_text("Ödenmedi")
        self.detail.get_by_role("button", name="Kapat").click()
        expect(self.row("invoices", "FTR-1")).to_contain_text("Ödenmedi")

        self.open_page("transactions")
        self.page.reload()
        expect(self.row("transactions", "Kalacak")).to_have_count(1)  # liste sunucudan geldi
        expect(self.row("transactions", "FTR-1")).to_have_count(0)


if __name__ == "__main__":
    unittest.main()
