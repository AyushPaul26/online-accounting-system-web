"""Gelir-gider kaydı ekleme, düzenleme ve silme akışları."""

import unittest

from browser_case import OTHER_INCOME_CATEGORY, TODAY, TODAY_TEXT, BrowserTestCase, expect


class TransactionTests(BrowserTestCase):
    def test_add_transaction(self):
        self.register()
        self.open_page("transactions")
        self.page.get_by_role("button", name="Yeni işlem").click()
        expect(self.page.get_by_label("İşlem tarihi")).to_have_value(TODAY)
        self.fill_transaction("Web tasarım", "1250.50")
        self.expect_toast("İşlem kaydedildi.")

        self.page.reload()  # kayıt yalnızca ekranda değil, sunucuda da olmalı
        row = self.row("transactions", "Web tasarım")
        expect(row).to_contain_text(TODAY_TEXT)
        expect(row).to_contain_text("+₺1.250,50")

    def test_edit_transaction(self):
        self.register()
        self.add_transaction("Web tasarım")
        self.open_page("transactions")
        self.row_button(self.row("transactions", "Web tasarım"), "Düzenle").click()
        self.fill_transaction("Logo tasarımı", "900", OTHER_INCOME_CATEGORY)
        self.expect_toast("İşlem güncellendi.")

        self.page.reload()
        row = self.row("transactions", "Logo tasarımı")
        expect(row).to_contain_text(OTHER_INCOME_CATEGORY)
        expect(row).to_contain_text("+₺900,00")
        expect(self.row("transactions", "Web tasarım")).to_have_count(0)

    def test_delete_transaction(self):
        self.register()
        self.add_transaction("Silinecek")
        self.add_transaction("Kalacak")
        self.open_page("transactions")
        delete = self.row_button(self.row("transactions", "Silinecek"), "Sil")
        self.click_and_confirm(delete, "“Silinecek” kaydı silinsin mi?")
        self.expect_toast("İşlem silindi.")

        self.page.reload()
        expect(self.row("transactions", "Kalacak")).to_have_count(1)
        expect(self.row("transactions", "Silinecek")).to_have_count(0)


if __name__ == "__main__":
    unittest.main()
