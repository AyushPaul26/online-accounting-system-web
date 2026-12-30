"""Kategori yönetimi: ekleme, ad değiştirme, taşıyarak silme ve kategorinin form, filtre, CSV ve grafikte kullanımı."""

import csv
import unittest

from browser_case import INCOME_CATEGORY, OTHER_INCOME_CATEGORY, BrowserTestCase, expect

EXPENSE_NAMES = ["Kira", "Faturalar", "Ulaşım", "Ekipman", "Personel", "Diğer giderler"]


class CategoryTestCase(BrowserTestCase):
    def setUp(self):
        super().setUp()
        self.register()
        self.manager = self.page.locator("#category-dialog")
        self.form = self.page.locator("#category-form-dialog")
        self.deletion = self.page.locator("#category-delete-dialog")
        self.filter = self.page.get_by_label("Kategori filtresi")

    def categories(self):
        return self.context.request.get("/api/categories").json()

    def category(self, name):
        return next(item for item in self.categories() if item["name"] == name)

    def open_manager(self):
        self.open_page("transactions")
        self.page.get_by_role("button", name="Kategoriler", exact=True).click()
        expect(self.manager).to_be_visible()

    def item(self, name):
        return self.manager.get_by_role("listitem").filter(has=self.page.get_by_text(name, exact=True))

    def action(self, name, label):
        return self.manager.get_by_role("button", name=f"{name}: {label}", exact=True)

    def save_name(self, name):
        self.form.get_by_label("Kategori adı").fill(name)
        self.form.get_by_role("button", name="Kaydet").click()

    def close_manager(self):
        self.manager.get_by_role("button", name="Kapat").click()
        expect(self.manager).to_be_hidden()

    def descriptions(self):
        return self.page.locator("#rows td:first-child")

    def expense_total(self):
        return self.context.request.get("/api/dashboard/summary?year=2026&month=3").json()["cards"]["expense_cents"]


class CategoryManagerTests(CategoryTestCase):
    def test_new_category_is_used_in_the_form_filter_csv_and_chart(self):
        self.add_transaction("Ofis kirası", kind="expense", category="Kira")
        self.open_manager()
        self.manager.get_by_role("button", name="Gider kategorisi ekle").click()
        expect(self.form.get_by_role("heading")).to_have_text("Yeni gider kategorisi")
        expect(self.form.get_by_label("Kategori adı")).to_be_focused()
        self.save_name("  <b>Kargo</b>  ")
        self.expect_toast("“<b>Kargo</b>” kategorisi eklendi.")
        expect(self.item("<b>Kargo</b>")).to_contain_text("0 kayıt")
        expect(self.manager.get_by_role("button", name="Gider kategorisi ekle")).to_be_focused()
        self.close_manager()
        expect(self.page.get_by_role("button", name="Kategoriler", exact=True)).to_be_focused()

        self.page.get_by_role("button", name="Yeni işlem").click()
        self.fill_transaction("Koli gönderimi", "300", "<b>Kargo</b>", "expense")
        self.expect_toast("İşlem kaydedildi.")
        self.filter.select_option(label="<b>Kargo</b>")
        expect(self.descriptions()).to_have_text(["Koli gönderimi"])
        expect(self.page.locator("#filter-status")).to_have_text("1 kayıt bulundu.")
        with self.page.expect_download() as download:
            self.page.locator("#transactions-csv-button").click()
        with open(download.value.path(), encoding="utf-8-sig", newline="") as file:
            self.assertEqual([row["Açıklama"] for row in csv.DictReader(file, delimiter=";")], ["Koli gönderimi"])

        self.open_page("dashboard")
        legend = self.page.get_by_role("list", name="Kategorilere göre gider tutarları")
        expect(legend.get_by_role("listitem").filter(has_text="<b>Kargo</b>")).to_contain_text("₺300,00")

    def test_rename_updates_the_open_list_and_keeps_the_filter(self):
        self.add_transaction("Ofis kirası", kind="expense", category="Kira")
        self.add_transaction("Otobüs", kind="expense", category="Ulaşım")
        self.open_page("transactions")
        self.filter.select_option(label="Kira")
        expect(self.descriptions()).to_have_text(["Ofis kirası"])
        self.page.get_by_role("button", name="Kategoriler", exact=True).click()
        self.action("Kira", "Ad değiştir").click()
        expect(self.form.get_by_label("Kategori adı")).to_have_value("Kira")
        self.save_name("Ofis giderleri")
        self.expect_toast("Kategorinin adı değiştirildi.")
        expect(self.action("Ofis giderleri", "Ad değiştir")).to_be_focused()
        self.close_manager()
        expect(self.filter.locator("option:checked")).to_have_text("Ofis giderleri")
        expect(self.descriptions()).to_have_text(["Ofis kirası"])
        expect(self.row("transactions", "Ofis kirası")).to_contain_text("Ofis giderleri")

    def test_used_category_is_deleted_by_moving_its_records(self):
        for number in range(3):
            self.add_transaction(f"Kira {number}", cents=10_000, kind="expense", category="Kira")
        self.add_transaction("Otobüs", cents=5_000, kind="expense", category="Ulaşım")
        total = self.expense_total()
        self.open_page("transactions")
        self.filter.select_option(label="Kira")
        expect(self.descriptions()).to_have_count(3)
        self.page.get_by_role("button", name="Kategoriler", exact=True).click()
        self.action("Kira", "Sil").click()
        expect(self.deletion).to_contain_text("“Kira” kategorisinde 3 kayıt var.")
        target = self.deletion.get_by_label("Kayıtların taşınacağı kategori")
        expect(target.locator("option")).to_have_text(["Kategori seçin", *EXPENSE_NAMES[1:]])  # gelir kategorisi yok
        confirm = self.deletion.get_by_role("button", name="3 kaydı taşı ve sil")
        confirm.click()  # hedef seçilmeden silinmez
        expect(self.deletion).to_be_visible()
        self.assertEqual(self.category("Kira")["transaction_count"], 3)

        target.select_option(label="Ulaşım")
        confirm.click()
        self.expect_toast("“Kira” silindi; 3 kayıt “Ulaşım” kategorisine taşındı.")
        expect(self.item("Ulaşım")).to_contain_text("4 kayıt")
        expect(self.item("Kira")).to_have_count(0)
        expect(self.manager.get_by_role("button", name="Gider kategorisi ekle")).to_be_focused()
        self.close_manager()
        expect(self.filter).to_have_value("")  # silinen kategori filtrede kalmaz
        expect(self.descriptions()).to_have_count(4)
        self.assertEqual(self.expense_total(), total)

    def test_unused_category_is_deleted_without_a_target(self):
        self.open_manager()
        self.action("Kira", "Sil").click()
        expect(self.deletion).to_contain_text("“Kira” kategorisinde kayıt yok.")
        expect(self.deletion.get_by_label("Kayıtların taşınacağı kategori")).to_be_hidden()
        self.page.keyboard.press("Escape")
        expect(self.deletion).to_be_hidden()
        expect(self.action("Kira", "Sil")).to_be_focused()
        self.page.keyboard.press("Enter")
        self.deletion.get_by_role("button", name="Evet, sil").click()
        self.expect_toast("“Kira” kategorisi silindi.")
        self.assertEqual([item["name"] for item in self.categories() if item["type"] == "expense"], EXPENSE_NAMES[1:])

    def test_records_added_meanwhile_ask_for_a_target(self):
        self.open_manager()
        self.action("Kira", "Sil").click()
        self.add_transaction("Başka sekmede", kind="expense", category="Kira")
        self.expect_console_error("409")
        self.deletion.get_by_role("button", name="Evet, sil").click()
        expect(self.deletion.get_by_role("alert")).to_contain_text("1 kayıt var")
        self.deletion.get_by_label("Kayıtların taşınacağı kategori").select_option(label="Faturalar")
        self.deletion.get_by_role("button", name="1 kaydı taşı ve sil").click()
        self.expect_toast("“Kira” silindi; 1 kayıt “Faturalar” kategorisine taşındı.")

    def test_last_category_of_a_type_cannot_be_deleted(self):
        for name in (OTHER_INCOME_CATEGORY, "Diğer gelirler"):
            self.context.request.delete(f"/api/categories/{self.category(name)['id']}")
        self.open_manager()
        expect(self.action(INCOME_CATEGORY, "Sil")).to_be_disabled()
        expect(self.item(INCOME_CATEGORY)).to_contain_text("Tek gelir kategorisi olduğu için silinemez.")
        expect(self.action(INCOME_CATEGORY, "Ad değiştir")).to_be_enabled()
        expect(self.action("Kira", "Sil")).to_be_enabled()

    def test_duplicate_name_is_reported_and_the_text_is_kept(self):
        self.open_manager()
        self.manager.get_by_role("button", name="Gider kategorisi ekle").click()
        self.save_name("   ")
        expect(self.form.get_by_role("alert")).to_have_text("Kategori adını girin.")
        self.expect_console_error("409")
        self.save_name("Kira")
        expect(self.form.get_by_role("alert")).to_contain_text("zaten var")
        expect(self.form.get_by_label("Kategori adı")).to_have_value("Kira")
        expect(self.form.get_by_label("Kategori adı")).to_be_focused()
        self.form.get_by_role("button", name="Vazgeç").click()
        expect(self.manager.get_by_role("button", name="Gider kategorisi ekle")).to_be_focused()


class CategorySelectTests(CategoryTestCase):
    def test_type_filter_narrows_the_category_filter(self):
        self.add_transaction("Satış")
        self.add_transaction("Ofis kirası", kind="expense", category="Kira")
        self.open_page("transactions")
        expect(self.filter.locator("optgroup")).to_have_count(2)
        self.filter.select_option(label="Kira")
        expect(self.descriptions()).to_have_text(["Ofis kirası"])
        self.page.locator("#type-filter").select_option("expense")
        expect(self.filter.locator("option")).to_have_text(["Tüm kategoriler", *EXPENSE_NAMES])
        expect(self.filter.locator("option:checked")).to_have_text("Kira")
        self.page.locator("#type-filter").select_option("income")  # gider kategorisi seçili kalamaz
        expect(self.filter).to_have_value("")
        expect(self.descriptions()).to_have_text(["Satış"])
        self.page.get_by_role("button", name="Sıfırla").click()
        expect(self.filter.locator("optgroup")).to_have_count(2)
        expect(self.descriptions()).to_have_count(2)

    def test_category_deleted_elsewhere_keeps_the_typed_values(self):
        self.open_page("dashboard")
        self.page.get_by_role("button", name="Gider Ekle").click()
        expect(self.page.locator("#dialog-title")).to_have_text("Yeni gider ekle")
        expect(self.page.locator("#category option:checked")).to_have_text("Kira")
        self.context.request.delete(f"/api/categories/{self.category('Kira')['id']}")
        self.expect_console_error("400")
        self.fill_transaction("Ofis kirası", "1500", "Kira", "expense")
        form = self.page.locator("#transaction-form")
        expect(form.get_by_role("alert")).to_contain_text("kategori bulunamadı")
        expect(form.get_by_label("Kategori")).to_have_value("")  # yerine başka kategori sessizce seçilmez
        expect(form.get_by_label("Kategori")).to_be_focused()
        expect(form.get_by_label("Açıklama")).to_have_value("Ofis kirası")
        expect(form.get_by_label("Tutar (TL)")).to_have_value("1500")
        form.get_by_label("Kategori").select_option(label="Faturalar")
        form.get_by_role("button", name="İşlemi kaydet").click()
        self.expect_toast("İşlem kaydedildi.")
        expect(self.page.locator("#category-legend")).to_contain_text("Faturalar")

    def test_failed_category_request_is_reported(self):
        self.open_page("dashboard")
        self.page.route("**/api/categories", lambda route: route.fulfill(status=500, json={"error": "Sunucu hatası."}))
        self.expect_console_error("500")
        self.page.get_by_role("button", name="Gelir Ekle").click()
        self.expect_toast("Kategoriler yüklenemedi: Sunucu hatası.")
        expect(self.page.locator("#transaction-dialog")).to_be_hidden()

    def test_payment_is_written_to_the_chosen_category(self):
        self.add_invoice(self.add_customer())
        self.open_page("invoices")
        payment = self.page.locator("#invoice-payment-form")
        category = payment.get_by_label("Gelir kategorisi")
        self.row_button(self.row("invoices", "FTR-2026-001"), "Tahsilat Ekle").click()
        expect(category.locator("option:checked")).to_have_text(INCOME_CATEGORY)
        expect(category.locator("option")).to_have_text([INCOME_CATEGORY, OTHER_INCOME_CATEGORY, "Diğer gelirler"])
        category.select_option(label=OTHER_INCOME_CATEGORY)
        payment.get_by_label("Tahsilat tutarı").fill("200")
        payment.get_by_role("button", name="Tahsilatı kaydet").click()
        self.page.locator("#invoice-detail-close").click()
        self.context.request.put(f"/api/categories/{self.category(INCOME_CATEGORY)['id']}", data={"name": "Danışmanlık"})
        self.row_button(self.row("invoices", "FTR-2026-001"), "Tahsilat Ekle").click()
        expect(category.locator("option:checked")).to_have_text("Danışmanlık")  # "Hizmet geliri" yoksa ilk gelir kategorisi
        self.open_page("transactions")
        self.page.reload()
        expect(self.row("transactions", "FTR-2026-001")).to_contain_text(OTHER_INCOME_CATEGORY)


class ManyCategoriesTests(CategoryTestCase):
    def test_twenty_long_names_fit_every_width(self):
        names = [f"{number:02} " + ("Uzun kategori adı örneği birkaç sözcük" if number % 2 else "W" * 37)[:37]
                 for number in range(1, 21)]
        for number, name in enumerate(names, 1):
            self.post("/api/categories", name=name, type="expense")
            self.add_transaction(f"Gider {number}", cents=number * 1_000, kind="expense", category=name)
        no_overflow = "element => element.scrollWidth <= element.clientWidth"
        for width in (1280, 375, 320):
            self.page.set_viewport_size({"width": width, "height": 800})
            with self.subTest(width=width):
                self.open_page("dashboard")
                self.page.reload()
                legend = self.page.locator("#category-legend")
                expect(legend.locator("li")).to_have_count(20)
                self.assertTrue(legend.evaluate(no_overflow))
                self.assertLessEqual(legend.bounding_box()["height"], 300)
                expect(legend).to_have_attribute("tabindex", "0")  # kaydırılan liste klavyeyle de okunur
                colors = legend.locator("i").evaluate_all("items => items.map(item => getComputedStyle(item).backgroundColor)")
                self.assertEqual(len(set(colors)), 20)
                self.assertLessEqual(self.page.evaluate("document.documentElement.scrollWidth"), width)

                self.open_manager()
                expect(self.manager.get_by_role("listitem")).to_have_count(29)
                self.assertTrue(self.manager.evaluate(no_overflow))
                self.assertLessEqual(self.page.evaluate("document.documentElement.scrollWidth"), width)
                self.action(names[1], "Sil").click()
                self.assertTrue(self.deletion.evaluate(no_overflow))
                self.page.keyboard.press("Escape")
                self.close_manager()
                self.page.get_by_role("button", name="Yeni işlem").click()
                self.assertTrue(self.page.locator("#transaction-dialog").evaluate(no_overflow))
                self.page.locator("#cancel-dialog").click()


if __name__ == "__main__":
    unittest.main()
