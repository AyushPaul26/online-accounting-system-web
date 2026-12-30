"""Müşteri, fatura ve tahsilat akışları."""

import unittest

from browser_case import TODAY, BrowserTestCase, expect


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
