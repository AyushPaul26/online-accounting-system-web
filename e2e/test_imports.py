"""CSV dosyasından işlem ve müşteri aktarma (#64)."""

import unittest

from browser_case import BrowserTestCase, expect

HEADER = "Tarih;İşlem Türü;Kategori;Açıklama;Tutar (TL)\n"


class ImportTests(BrowserTestCase):
    def setUp(self):
        super().setUp()
        self.register()
        self.dialog = self.page.locator("#import-dialog")

    def choose(self, route, text, encoding="utf-8"):
        self.open_page(route)
        self.page.locator(f"#view-{route}").get_by_role("button", name="CSV'den aktar").click()
        self.choose_file(text, encoding)

    def choose_file(self, text, encoding="utf-8"):
        self.dialog.get_by_label("CSV dosyası").set_input_files(
            {"name": "kayitlar.csv", "mimeType": "text/csv", "buffer": text.encode(encoding)})

    def test_transactions_are_previewed_and_the_selected_ones_imported(self):
        self.post("/api/transactions", type="income", cents=5000, date="2026-02-01", category="Hizmet geliri",
                  description="Var olan")
        self.choose("transactions", HEADER + "01.02.2026;Gelir;Hizmet geliri;Var olan;50,00\n"
                    "02.02.2026;Gider;Kira;<b>Şubat</b> kirası;10.000,00\n03.02.2026;Gelir;Olmayan;X;1\n"
                    "04.02.2026;Gelir;Hizmet geliri;Vazgeçilen;1\n", "windows-1254")  # Türkçe Excel'in kaydettiği gibi
        expect(self.dialog.locator("#import-summary")).to_have_text(
            "4 satır okundu. 1 satır hatalı, aktarılamaz. 1 satır olası tekrar; aktarmak isterseniz seçin.")
        rows = self.dialog.locator("#import-rows tr")
        expect(rows.nth(0)).to_contain_text("“Olmayan” adlı gelir kategorisi yok.")
        expect(rows.nth(0).locator("input")).to_have_count(0)
        expect(rows.nth(1)).to_contain_text("Olası tekrar")
        expect(self.dialog.get_by_label("2. satırı aktar")).not_to_be_checked()
        expect(rows.nth(2)).to_contain_text("<b>Şubat</b> kirası")
        self.dialog.get_by_label("5. satırı aktar").uncheck()
        self.dialog.get_by_role("button", name="1 kaydı aktar").click()
        self.expect_toast("1 işlem aktarıldı.")
        expect(self.dialog).to_be_hidden()
        expect(self.row("transactions", "Şubat")).to_contain_text("₺10.000,00")
        expect(self.page.locator("#count")).to_have_text("2")

    def test_select_all_and_bad_files(self):
        self.choose("transactions", "Tarih;Tutar\n")
        self.expect_console_error("400")
        expect(self.dialog.get_by_role("alert")).to_contain_text("İşlem Türü, Kategori, Açıklama")
        save = self.dialog.locator("#import-save")
        expect(save).to_be_disabled()
        self.choose_file(HEADER + "2026-02-01;Gelir;Hizmet geliri;Aynı;1\n" * 3)
        expect(self.dialog.get_by_role("alert")).to_have_text("")
        expect(save).to_have_text("1 kaydı aktar")
        select_all = self.dialog.get_by_label("Hatasız satırların tümünü seç")
        select_all.check()
        expect(save).to_have_text("3 kaydı aktar")
        select_all.uncheck()
        expect(save).to_be_disabled()

    def test_customers_from_the_sample_file(self):
        self.open_page("customers")
        self.page.get_by_role("button", name="CSV'den aktar").click()
        with self.page.expect_download() as download:
            self.dialog.get_by_role("button", name="Örnek dosya indir").click()
        self.assertEqual(download.value.suggested_filename, "ornek_musteriler.csv")
        self.dialog.get_by_label("CSV dosyası").set_input_files(download.value.path())
        self.dialog.get_by_role("button", name="1 kaydı aktar").click()
        self.expect_toast("1 müşteri aktarıldı.")
        expect(self.row("customers", "Örnek Ltd.")).to_contain_text("bilgi@example.com")


if __name__ == "__main__":
    unittest.main()
