"""Dövizle gider, fatura, tahsilat, iade ve iptal; raporlar TL (#67)."""

import unittest

from browser_case import TODAY, BrowserTestCase, expect


class CurrencyCase(BrowserTestCase):
    def setUp(self):
        super().setUp()
        self.register()
        self.dialog = self.page.locator("#invoice-detail-dialog")

    def add_usd_invoice(self, cents=100_000, paid=False):
        customer = self.add_customer()
        invoice = self.post("/api/invoices", customer_id=customer["id"], issue_date=TODAY, due_date=TODAY, currency="USD",
                            exchange_rate_e4=325_000, items=[{"description": "İş", "unit_amount_cents": cents, "vat_rate": 0}])
        if paid:
            self.post(f"/api/invoices/{invoice['id']}/payments", amount_cents=cents, payment_date=TODAY, exchange_rate_e4=330_000)
        self.open_page("invoices")
        self.row_button(self.row("invoices", "FTR-2026-001"), "Detay").click()
        expect(self.page.locator("#invoice-detail-title")).to_have_text("FTR-2026-001")
        return invoice

    def records(self):
        return self.context.request.get("/api/transactions").json()


class TransactionTests(CurrencyCase):
    def test_foreign_expense(self):
        self.open_page("transactions")
        self.page.get_by_role("button", name="Yeni işlem").click()
        form = self.page.locator("#transaction-form")
        expect(form.get_by_label("Kur")).to_be_hidden()
        form.get_by_label("İşlem türü").select_option("expense")
        form.get_by_label("Kategori").select_option(label="Kira")
        form.get_by_label("Açıklama").fill("Sunucu")
        form.get_by_label("Para birimi").select_option("USD")
        form.get_by_label("Tutar (USD)").fill("100.50")
        form.get_by_role("button", name="İşlemi kaydet").click()
        expect(self.page.locator("#form-error")).to_contain_text("kur")
        form.get_by_label("Kur").fill("32,5")
        expect(form.get_by_text("TL karşılığı: ₺3.266,25")).to_be_visible()
        form.get_by_role("button", name="İşlemi kaydet").click()
        self.expect_toast("İşlem kaydedildi.")
        row = self.row("transactions", "Sunucu")
        expect(row).to_contain_text("−₺3.266,25")
        expect(row).to_contain_text("$100,50 · kur 32,50")

        self.row_button(row, "Düzenle").click()
        expect(form.get_by_label("Tutar (USD)")).to_have_value("100.50")
        expect(form.get_by_label("Kur")).to_have_value("32,50")
        form.get_by_label("Para birimi").select_option("TRY")
        expect(form.get_by_label("Kur")).to_be_hidden()
        form.get_by_role("button", name="İşlemi kaydet").click()
        self.expect_toast("İşlem güncellendi.")
        expect(row).to_contain_text("−₺100,50")
        expect(row).not_to_contain_text("$")


class InvoiceTests(CurrencyCase):
    def test_invoice_payment_and_report(self):
        self.add_customer("Işık Ltd.")
        self.open_page("invoices")
        self.page.get_by_role("button", name="Yeni fatura").click()
        form = self.page.locator("#invoice-form")
        form.get_by_label("Müşteri *").select_option(label="Işık Ltd.")
        form.get_by_label("Açıklama").fill("Danışmanlık")
        form.get_by_label("Para birimi").select_option("USD")
        form.get_by_label("Birim fiyat (USD)").fill("1000")
        form.get_by_label("KDV oranı").select_option("20")
        form.get_by_label("Kur").fill("32,5")
        expect(form.locator(".invoice-grand-total strong")).to_have_text("$1.200,00")
        expect(form.locator("#invoice-totals")).to_contain_text("TL karşılığı₺39.000,00")
        form.get_by_role("button", name="Kalem ekle").click()
        expect(form.get_by_label("Birim fiyat (USD)")).to_have_count(2)
        form.get_by_role("button", name="Bu fatura kalemini kaldır").last.click()
        form.get_by_role("button", name="Faturayı kaydet").click()
        expect(self.dialog).to_contain_text("1 USD = 32,50 TL")
        expect(self.dialog).to_contain_text("₺39.000,00")

        self.dialog.get_by_role("button", name="Tahsilat Ekle").click()
        payment = self.page.locator("#invoice-payment-form")
        expect(payment).to_contain_text("Kalan bakiye: $1.200,00")
        payment.get_by_label("Tahsilat tutarı (USD)").fill("200")
        payment.get_by_role("button", name="Tahsilatı kaydet").click()
        expect(payment.get_by_role("alert")).to_contain_text("kur")
        payment.get_by_label("Kur").fill("33")
        expect(payment.get_by_text("TL karşılığı: ₺6.600,00")).to_be_visible()
        payment.get_by_role("button", name="Tahsilatı kaydet").click()
        expect(self.dialog).to_contain_text("$200,00")
        expect(self.dialog).to_contain_text("₺6.600,00 · kur 33,00")
        self.page.keyboard.press("Escape")
        expect(self.row("invoices", "Işık Ltd.")).to_contain_text("$1.000,00")
        self.open_page("dashboard")
        expect(self.page.locator("#dashboard-income")).to_have_text("₺6.600,00")
        expect(self.page.locator("#dashboard-pending")).to_have_text("₺32.500,00")
        expect(self.page.locator("#dashboard-pending-rows")).to_contain_text("$1.000,00")

    def test_editing_keeps_the_currency(self):
        self.add_usd_invoice()
        self.dialog.get_by_role("button", name="Düzenle").click()
        form = self.page.locator("#invoice-form")
        expect(form.get_by_label("Para birimi")).to_have_value("USD")
        expect(form.get_by_label("Kur")).to_have_value("32,50")
        form.get_by_label("Kur").fill("40")
        form.get_by_role("button", name="Değişiklikleri kaydet").click()
        self.expect_toast("Fatura güncellendi.")
        expect(self.dialog).to_contain_text("₺40.000,00")

    def test_refund_with_its_own_rate(self):
        self.add_usd_invoice(paid=True)
        self.dialog.get_by_role("button", name="İade et").click()
        form = self.page.locator("#invoice-refund-form")
        form.get_by_label("İade tutarı (USD)").fill("100")
        form.get_by_label("Kur").fill("35")
        form.get_by_role("button", name="İadeyi kaydet").click()
        expect(self.dialog).to_contain_text("₺3.500,00 · kur 35,00")
        self.assertEqual([row["cents"] for row in self.records() if row["type"] == "expense"], [350_000])

    def test_cancelling_a_paid_invoice_asks_for_the_rate(self):
        self.add_usd_invoice(paid=True)
        messages = []

        def answer(dialog):
            messages.append(dialog.message)
            dialog.accept("34,5") if dialog.type == "prompt" else dialog.accept()

        self.page.on("dialog", answer)
        self.dialog.get_by_role("button", name="İptal et").click()
        expect(self.dialog).to_contain_text("Fatura iptal edildi")
        self.assertEqual(len(messages), 2)
        self.assertIn("$1.000,00", messages[0])
        self.assertEqual([row["cents"] for row in self.records() if row["type"] == "expense"], [3_450_000])

    def test_lira_invoice_has_no_rate_fields(self):
        self.add_invoice(self.add_customer(), "FTR-A")
        self.open_page("invoices")
        self.row_button(self.row("invoices", "FTR-A"), "Detay").click()
        expect(self.dialog).to_contain_text("₺1.200,00")
        expect(self.dialog).not_to_contain_text("TL karşılığı")
        self.dialog.get_by_role("button", name="Tahsilat Ekle").click()
        payment = self.page.locator("#invoice-payment-form")
        expect(payment.get_by_label("Kur")).to_be_hidden()
        payment.get_by_role("button", name="Tahsilatı kaydet").click()
        expect(self.dialog).to_contain_text("Ödendi")


class PhoneTests(CurrencyCase):
    viewport = {"width": 360, "height": 740}

    def test_forms_fit(self):
        self.add_customer()
        self.open_page("invoices")
        self.page.get_by_role("button", name="Yeni fatura").click()
        form = self.page.locator("#invoice-form")
        form.get_by_label("Para birimi").select_option("EUR")
        expect(form.get_by_label("Kur")).to_be_visible()
        self.assertTrue(self.page.evaluate("(e => e.scrollWidth <= e.clientWidth)(document.getElementById('invoice-dialog'))"))


if __name__ == "__main__":
    unittest.main()
