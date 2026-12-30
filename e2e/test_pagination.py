"""Üç listenin sayfalaması: sayfa geçişi, filtreler, kayıt değişiklikleri ve ilk açılıştaki istekler."""

import csv
import json
import unittest
from urllib.parse import parse_qs, urlsplit

from browser_case import TODAY, BrowserTestCase, expect


class PaginationTests(BrowserTestCase):
    def setUp(self):
        super().setUp()
        self.register()
        self.info = self.page.locator("#record-info")
        self.status = self.page.locator("#filter-status")
        self.previous = self.page.get_by_role("button", name="Önceki", exact=True)
        self.next = self.page.get_by_role("button", name="Sonraki", exact=True)
        self.list = self.page.get_by_role("region", name="İşlem listesi")

    def open_transactions(self, count):
        self.add_transactions(count)
        self.open_page("transactions")

    def descriptions(self):
        return self.page.locator("#rows td:first-child").all_text_contents()

    def test_page_buttons_move_through_the_list(self):
        self.open_transactions(120)
        self.expect_page_info("transactions", "1–50 / 120 kayıt")
        expect(self.page.locator("#count")).to_have_text("120")
        expect(self.previous).to_be_disabled()
        self.assertEqual(self.descriptions(), [f"Kayıt {number:03}" for number in range(120, 70, -1)])

        self.next.focus()
        self.page.keyboard.press("Enter")
        self.expect_page_info("transactions", "51–100 / 120 kayıt")
        expect(self.previous).to_be_enabled()
        expect(self.list).to_be_focused()
        expect(self.list).to_be_in_viewport()
        self.assertGreaterEqual(self.list.bounding_box()["y"], 0)
        expect(self.status).to_have_text("120 kayıt bulundu. 51–100 arası gösteriliyor, sayfa 2 / 3.")

        self.next.click()
        self.expect_page_info("transactions", "101–120 / 120 kayıt")
        expect(self.next).to_be_disabled()
        expect(self.list).to_be_focused()
        self.previous.click()
        self.expect_page_info("transactions", "51–100 / 120 kayıt")

    def test_filter_change_returns_to_the_first_page(self):
        self.open_transactions(120)
        for change in (
            lambda: self.page.get_by_label("İşlem ara").fill("kayıt"),
            lambda: self.page.locator("#type-filter").select_option("income"),
            lambda: self.page.get_by_label("Ay filtresi").fill(TODAY[:7]),
            lambda: self.page.get_by_role("button", name="Sıfırla").click(),
        ):
            self.expect_page_info("transactions", "1–50 / 120 kayıt")
            self.next.click()
            self.expect_page_info("transactions", "51–100 / 120 kayıt")
            change()
        self.expect_page_info("transactions", "1–50 / 120 kayıt")

        self.page.get_by_label("İşlem ara").fill("Kayıt 07")
        self.expect_page_info("transactions", "1–10 / 10 kayıt")
        expect(self.next).to_be_hidden()
        self.page.get_by_label("İşlem ara").fill("yok")
        expect(self.page.locator("#empty")).to_contain_text("Bu filtrelere uygun kayıt yok")
        expect(self.page.locator("#count")).to_have_text("0")

    def test_editing_keeps_the_page_and_the_focus(self):
        self.open_transactions(60)
        self.next.click()
        edit = self.row_button(self.row("transactions", "Kayıt 005"), "Düzenle")
        edit.click()
        self.fill_transaction("Yeni ad", "10")
        expect(self.row("transactions", "Yeni ad")).to_have_count(1)
        self.expect_page_info("transactions", "51–60 / 60 kayıt")
        expect(self.row_button(self.row("transactions", "Yeni ad"), "Düzenle")).to_be_focused()

    def test_deleting_the_only_record_of_the_last_page_opens_the_previous_page(self):
        self.open_transactions(51)
        self.next.click()
        self.expect_page_info("transactions", "51–51 / 51 kayıt")
        delete = self.row_button(self.row("transactions", "Kayıt 001"), "Sil")
        self.click_and_confirm(delete, "“Kayıt 001” kaydı silinsin mi?")
        self.expect_page_info("transactions", "1–50 / 50 kayıt")
        expect(self.next).to_be_hidden()
        expect(self.list).to_be_focused()
        expect(self.status).to_have_text("50 kayıt bulundu.")

    def test_search_and_csv_cover_the_same_records_on_all_pages(self):
        self.add_transactions(70, "Işık")
        self.add_transaction("Başka", kind="expense", category="Kira")
        self.open_page("transactions")
        self.expect_page_info("transactions", "1–50 / 71 kayıt")
        exports = []
        self.page.on("request", lambda request: exports.append(request.url) if "/export" in request.url else None)
        self.page.get_by_label("İşlem ara").fill("IŞIK 0")  # gecikme beklenmeden indirilir; liste de hemen yenilenir
        with self.page.expect_download() as download:
            self.page.locator("#transactions-csv-button").click()
        self.expect_page_info("transactions", "1–50 / 70 kayıt")
        listed = self.descriptions()
        self.next.click()
        self.expect_page_info("transactions", "51–70 / 70 kayıt")
        listed += self.descriptions()
        with open(download.value.path(), encoding="utf-8-sig", newline="") as file:
            exported = [row["Açıklama"] for row in csv.DictReader(file, delimiter=";")]
        self.assertEqual(len(exported), 70)
        self.assertEqual(exported, listed)
        self.assertEqual([parse_qs(urlsplit(url).query) for url in exports], [{"q": ["IŞIK 0"]}])

    def test_failed_page_change_hides_the_old_rows_and_can_be_retried(self):
        self.open_transactions(60)
        self.expect_page_info("transactions", "1–50 / 60 kayıt")
        self.page.route("**/api/transactions?*", lambda route: route.fulfill(status=500, json={"error": "Sunucu hatası."}))
        self.expect_console_error("500")
        self.next.click()
        empty = self.page.locator("#empty")
        expect(empty).to_contain_text("İşlemler yüklenemedi")
        expect(empty).to_be_focused()
        expect(self.status).to_have_text("İşlemler yüklenemedi: Sunucu hatası.")
        expect(self.page.locator("#rows tr")).to_have_count(0)
        expect(self.next).to_be_hidden()
        self.page.unroute("**/api/transactions?*")
        empty.get_by_role("button", name="Tekrar dene").click()
        self.expect_page_info("transactions", "51–60 / 60 kayıt")
        expect(self.list).to_be_focused()

    def test_first_visit_downloads_one_page_of_the_open_view(self):
        self.add_transactions(60)
        self.add_invoice(self.add_customer())
        ready = {"dashboard": "#dashboard-recent-rows tr", "transactions": "#rows tr", "invoices": "#invoice-rows tr",
                 "customers": "#customer-rows tr"}
        expected = {"dashboard": set(), "transactions": {"/api/transactions?limit=50&page=1"},
                    "invoices": {"/api/invoices?limit=50&page=1", "/api/customers/options"},
                    "customers": {"/api/customers?limit=50&page=1"}}
        for route, row in ready.items():
            with self.subTest(route):
                page = self.context.new_page()
                urls = []
                page.on("request", lambda request, urls=urls: urls.append(request.url.removeprefix(self.base_url)))
                page.goto(f"/#{route}")
                expect(page.locator(row).first).to_be_visible()
                page.wait_for_load_state("networkidle")
                lists = ("/api/transactions", "/api/invoices", "/api/customers")
                self.assertEqual({url for url in urls if url.startswith(lists)}, expected[route])
                page.close()

    def test_customer_pages_and_select_boxes(self):
        for number in range(1, 53):
            self.add_customer(f"Müşteri {number:02}")
        self.open_page("customers")
        self.expect_page_info("customers", "1–50 / 52 müşteri")
        expect(self.page.locator("#customer-count")).to_have_text("52")
        self.next.click()
        self.expect_page_info("customers", "51–52 / 52 müşteri")
        for name in ("Müşteri 51", "Müşteri 52"):
            self.row_button(self.row("customers", name), "Sil").click()
            self.page.get_by_role("button", name="Evet, sil").click()
            expect(self.row("customers", name)).to_have_count(0)
        self.expect_page_info("customers", "1–50 / 50 müşteri")
        self.page.get_by_label("Müşteri ara").fill("müşteri 0")
        self.expect_page_info("customers", "1–9 / 9 müşteri")
        expect(self.page.locator("#customer-count")).to_have_text("9")

        self.page.get_by_role("link", name="Faturalar", exact=True).click()
        self.page.get_by_role("button", name="Yeni fatura").click()
        for select in ("#invoice-customer", "#invoice-customer-filter"):  # müşteri araması seçenekleri daraltmaz
            expect(self.page.locator(f"{select} option")).to_have_count(51)

    def test_legacy_records_are_offered_only_to_an_empty_account(self):
        legacy = [{"type": "income", "cents": 100, "date": TODAY, "category": "Hizmet geliri", "description": "Eski kayıt"}]
        questions = []

        def accept(dialog):
            questions.append(dialog.message)
            dialog.accept()

        self.page.on("dialog", accept)
        self.open_page("dashboard")
        for _ in range(2):  # ikinci seferde hesapta kayıt vardır; sorulmaz
            self.page.evaluate("records => localStorage.setItem('hesap.transactions.v1', JSON.stringify(records))", legacy)
            self.page.reload()
            expect(self.page.locator("#dashboard-recent-rows")).to_contain_text("Eski kayıt")
            self.page.wait_for_load_state("networkidle")
        self.assertEqual(len(questions), 1)
        self.assertIn("1 kayıt bulundu", questions[0])
        self.assertEqual(json.loads(self.page.evaluate("localStorage.getItem('hesap.transactions.v1')")), legacy)


class MobilePaginationTests(BrowserTestCase):
    viewport = {"width": 320, "height": 700}

    def test_page_buttons_fit_narrow_screens(self):
        self.register()
        self.add_transactions(120)
        self.open_page("transactions")
        for width in (320, 375):
            self.page.set_viewport_size({**self.viewport, "width": width})
            with self.subTest(width=width):
                for label in ("Önceki", "Sonraki"):
                    self.assertGreaterEqual(
                        self.page.get_by_role("button", name=label, exact=True).bounding_box()["height"], 44)
                self.assertLessEqual(self.page.evaluate("document.documentElement.scrollWidth"), width)


if __name__ == "__main__":
    unittest.main()
