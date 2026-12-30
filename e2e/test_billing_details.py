"""İşletme ayarları, müşterinin fatura bilgileri ve faturanın kesildiği günkü bilgileri koruması."""

import re
import unittest

from browser_case import BrowserTestCase, expect

COMPANY = {"name": "Işık Yazılım A.Ş.", "address": "Atatürk Cad. No: 5\nKadıköy / İstanbul",
           "tax_office": "Kadıköy", "tax_number": "1234567890"}
CUSTOMER = {"name": "Demir Ltd.", "email": "bilgi@demir.com", "phone": "0212 000 00 00",
            "address": "Sanayi Mah.\nOstim / Ankara", "tax_office": "Ostim", "tax_number": "9876543210"}
LEAVE_QUESTION = "Kaydetmediğiniz değişiklikler var."


class BillingTestCase(BrowserTestCase):
    def setUp(self):
        super().setUp()
        self.register()
        self.form = self.page.locator("#company-form")
        self.name = self.form.get_by_label("İşletme adı")
        self.customer_form = self.page.locator("#customer-form")
        self.detail = self.page.locator("#invoice-detail-dialog")

    def save_company(self, **changes):
        response = self.context.request.put("/api/business", data={**COMPANY, **changes})
        self.assertTrue(response.ok, response.text())

    def company(self):
        """Kayıtlı işletme bilgileri; fatura ön eki kendi testindedir."""
        return {key: value for key, value in self.context.request.get("/api/business").json().items() if key in COMPANY}

    def open_settings(self):
        self.open_page("settings")
        expect(self.name).to_be_visible()

    def save(self):
        self.form.get_by_role("button", name="Değişiklikleri kaydet").click()

    def expect_field_error(self, form, label, text):
        """Hata alanın açıklamasıdır (ekran okuyucu okur) ve odak o alandadır."""
        field = form.get_by_label(label)
        expect(field).to_be_focused()
        expect(field).to_have_attribute("aria-invalid", "true")
        expect(field).to_have_accessible_description(re.compile(re.escape(text)))

    def open_invoice(self, number):
        self.open_page("invoices")
        self.row_button(self.row("invoices", number), "Detay").click()
        expect(self.page.locator("#invoice-detail-title")).to_have_text(number)

    def party(self, title):
        return self.detail.locator(".invoice-parties section").filter(has=self.page.get_by_role("heading", name=title))

    def answer_leave_question(self, accept, action):
        """Sayfadan ayrılmayı dener; uyarıyı onaylar veya geri çevirir."""
        self.page.once("dialog", lambda dialog: dialog.accept() if accept else dialog.dismiss())
        with self.page.expect_event("dialog") as question:  # adres değişince açılan soru, tıklama bittikten sonra gelir
            action()
        self.assertIn(LEAVE_QUESTION, question.value.message)


class CompanySettingsTests(BillingTestCase):
    def test_saved_details_reach_the_sidebar_and_survive_a_reload(self):
        self.open_page("dashboard")
        self.page.get_by_role("link", name="İşletme Ayarları").click()
        self.expect_page("settings")
        expect(self.name).to_have_value("ayse işletmesi")
        self.name.fill("  işık <b>Yazılım</b>  ")
        self.form.get_by_label("Adres").fill(COMPANY["address"])
        self.form.get_by_label("Vergi dairesi").fill("Kadıköy")
        self.form.get_by_label("Vergi / T.C. kimlik no").fill("123 456 78 90")
        self.save()
        self.expect_toast("İşletme bilgileri kaydedildi.")
        expect(self.page.locator("#business-name")).to_have_text("işık <b>Yazılım</b>")
        expect(self.page.locator("#business-avatar")).to_have_text("İ")
        expect(self.form.get_by_role("button", name="Değişiklikleri kaydet")).to_be_focused()

        self.page.reload()
        expect(self.name).to_have_value("işık <b>Yazılım</b>")
        expect(self.form.get_by_label("Adres")).to_have_value(COMPANY["address"])
        expect(self.form.get_by_label("Vergi / T.C. kimlik no")).to_have_value("1234567890")
        expect(self.page.locator("#business-name")).to_have_text("işık <b>Yazılım</b>")

    def test_invoice_prefix_changes_the_next_number(self):
        customer = self.add_customer()
        self.assertEqual(self.add_invoice(customer)["invoice_number"], "FTR-2026-001")
        self.open_settings()
        prefix = self.form.get_by_label("Fatura numarası ön eki")
        expect(prefix).to_have_value("FTR")
        prefix.fill("A-B")
        self.save()
        self.expect_field_error(self.form, "Fatura numarası ön eki", "1–10 harf veya rakam")
        prefix.fill("ATÖLYE")
        self.save()
        self.expect_toast("İşletme bilgileri kaydedildi.")
        self.open_page("invoices")
        self.page.get_by_role("button", name="Yeni fatura").click()
        form = self.page.locator("#invoice-form")
        expect(form).to_contain_text("Fatura numarası kaydederken sıradan verilir.")
        form.get_by_label("Müşteri *").select_option(index=1)
        form.get_by_label("Açıklama").fill("Hizmet")
        form.get_by_label("Birim fiyat (TL)").fill("10")
        form.get_by_role("button", name="Faturayı kaydet").click()
        expect(self.page.locator("#invoice-detail-title")).to_have_text("ATÖLYE-2026-002")
        self.detail.get_by_role("button", name="Düzenle").click()
        expect(form.locator("#invoice-number-hint")).to_be_hidden()

    def test_wrong_values_are_reported_on_their_own_field(self):
        self.open_settings()
        before = self.company()
        self.form.get_by_label("Vergi / T.C. kimlik no").fill("123456789")
        self.save()
        self.expect_field_error(self.form, "Vergi / T.C. kimlik no", "Vergi numarası 10, T.C. kimlik numarası 11 rakam")
        self.page.keyboard.type("0")
        expect(self.form.get_by_label("Vergi / T.C. kimlik no")).not_to_have_attribute("aria-invalid", "true")
        self.form.get_by_label("Adres").fill("1\n2\n3\n4\n5\n6")
        self.save()
        self.expect_field_error(self.form, "Adres", "Adres en çok 5 satır olabilir.")
        self.form.get_by_label("Adres").fill("")
        self.name.fill("   ")
        self.name.press("Enter")
        self.expect_field_error(self.form, "İşletme adı", "İşletme adını girin.")
        self.assertEqual(self.company(), before)

    def test_server_errors_go_to_the_field_or_below_the_form(self):
        self.open_settings()
        self.page.route("**/api/business", lambda route: route.fulfill(status=400, json={"error": "Vergi dairesi geçersiz."}))
        self.expect_console_error("400")
        self.form.get_by_label("Vergi dairesi").fill("Kadıköy")
        self.save()
        self.expect_field_error(self.form, "Vergi dairesi", "Vergi dairesi geçersiz.")
        self.page.unroute("**/api/business")
        self.page.route("**/api/business", lambda route: route.fulfill(status=500, json={"error": "Sunucu hatası."}))
        self.expect_console_error("500")
        self.save()
        expect(self.form.get_by_role("alert")).to_have_text("Sunucu hatası.")
        expect(self.form.get_by_label("Vergi dairesi")).to_have_value("Kadıköy")

    def test_failed_load_never_shows_an_empty_form(self):
        self.save_company()
        self.page.route("**/api/business", lambda route: route.fulfill(status=500, json={"error": "Sunucu hatası."}))
        self.expect_console_error("500")
        self.open_page("settings")
        retry = self.page.locator("#view-settings").get_by_role("button", name="Tekrar dene")
        expect(self.page.locator("#company-feedback-text")).to_have_text("İşletme bilgileri yüklenemedi: Sunucu hatası.")
        expect(self.form).to_be_hidden()
        self.page.unroute("**/api/business")
        retry.click()
        expect(self.name).to_have_value(COMPANY["name"])
        expect(self.name).to_be_focused()
        expect(retry).to_be_hidden()
        self.assertEqual(self.company(), COMPANY)


class UnsavedSettingsTests(BillingTestCase):
    def setUp(self):
        super().setUp()
        self.save_company()
        self.open_page("customers")
        self.page.get_by_role("link", name="İşletme Ayarları").click()
        expect(self.name).to_have_value(COMPANY["name"])

    def test_leaving_the_page_asks_first(self):
        self.name.fill("Yeni Ad")
        link = self.page.get_by_role("link", name="Müşteriler")
        self.answer_leave_question(False, link.click)
        self.expect_page("settings")
        self.assertTrue(self.page.url.endswith("#settings"))
        expect(self.name).to_have_value("Yeni Ad")
        # Geri çevrilen geçiş geçmişte ayarlar sayfası olarak kaldı; müşteriler ondan önceki kayıttadır.
        self.answer_leave_question(False, lambda: self.page.evaluate("history.go(-2)"))
        self.expect_page("settings")
        expect(self.name).to_have_value("Yeni Ad")

        self.answer_leave_question(True, link.click)
        self.expect_page("customers")
        self.page.get_by_role("link", name="İşletme Ayarları").click()
        expect(self.name).to_have_value(COMPANY["name"])
        self.assertEqual(self.company(), COMPANY)

    def test_reload_and_logout_ask_first(self):
        self.name.fill("Yeni Ad")
        self.page.once("dialog", lambda dialog: dialog.dismiss())
        with self.page.expect_event("dialog") as question:
            self.page.evaluate("location.reload()")
        self.assertEqual(question.value.type, "beforeunload")
        logout = self.page.get_by_role("button", name="Çıkış yap")
        self.answer_leave_question(False, logout.click)
        expect(self.name).to_have_value("Yeni Ad")
        self.assertTrue(self.context.request.get("/api/auth/me").ok)  # oturum hâlâ açık
        self.answer_leave_question(True, logout.click)
        expect(self.page.locator("#auth-title")).to_have_text("Hesabınıza giriş yapın")

    def test_nothing_is_asked_without_changes(self):
        dialogs = []
        self.page.on("dialog", lambda dialog: (dialogs.append(dialog.message), dialog.dismiss()))
        self.name.fill("Yeni Ad")
        self.name.fill(COMPANY["name"])
        self.page.get_by_role("link", name="Müşteriler").click()
        self.expect_page("customers")
        self.page.get_by_role("link", name="İşletme Ayarları").click()
        self.name.fill("Yeni Ad")
        self.save()
        self.expect_toast("İşletme bilgileri kaydedildi.")
        self.page.get_by_role("link", name="Müşteriler").click()
        self.expect_page("customers")
        self.assertEqual(dialogs, [])

    def test_a_slow_save_is_not_overwritten_by_the_next_load(self):
        held = []
        self.page.route("**/api/business", lambda route: held.append(route) if route.request.method == "PUT" else route.continue_())
        self.name.fill("Yeni Ad")
        self.save()
        self.answer_leave_question(True, self.page.get_by_role("link", name="Müşteriler").click)
        self.page.get_by_role("link", name="İşletme Ayarları").click()
        expect(self.form).to_be_hidden()
        held[0].continue_()
        expect(self.name).to_have_value("Yeni Ad")
        expect(self.name).to_be_editable()


class CustomerDetailsTests(BillingTestCase):
    def fill_customer(self, **values):
        labels = {"name": "Ad soyad / Ünvan", "email": "E-posta", "phone": "Telefon", "address": "Adres",
                  "tax_office": "Vergi dairesi", "tax_number": "Vergi / T.C. kimlik no"}
        for key, value in values.items():
            self.customer_form.get_by_label(labels[key]).fill(value)

    def customers(self):
        return [{key: item[key] for key in CUSTOMER} for item in self.context.request.get("/api/customers").json()]

    def test_details_are_added_edited_and_cleared(self):
        self.open_page("customers")
        self.page.get_by_role("button", name="Yeni müşteri").click()
        self.fill_customer(**CUSTOMER)
        self.customer_form.get_by_role("button", name="Müşteriyi kaydet").click()
        self.expect_toast("Müşteri eklendi.")
        self.assertEqual(self.customers(), [CUSTOMER])
        row = self.row("customers", "Demir Ltd.")
        expect(row).to_contain_text("bilgi@demir.com")
        expect(row).not_to_contain_text(CUSTOMER["tax_number"])

        self.row_button(row, "Düzenle").click()
        expect(self.customer_form.get_by_label("Adres")).to_have_value(CUSTOMER["address"])
        changes = {"tax_number": "12345678901", "tax_office": ""}
        self.fill_customer(**changes)
        self.customer_form.get_by_role("button", name="Değişiklikleri kaydet").click()
        self.expect_toast("Müşteri güncellendi.")
        self.assertEqual(self.customers(), [{**CUSTOMER, **changes}])

        self.page.get_by_role("button", name="Yeni müşteri").click()  # önceki müşterinin bilgileri kalmaz
        for label in ("Ad soyad / Ünvan", "Adres", "Vergi / T.C. kimlik no"):
            expect(self.customer_form.get_by_label(label)).to_have_value("")

    def test_errors_are_shown_on_the_field(self):
        self.open_page("customers")
        self.page.get_by_role("button", name="Yeni müşteri").click()
        save = self.customer_form.get_by_role("button", name="Müşteriyi kaydet")
        save.click()
        self.expect_field_error(self.customer_form, "Ad soyad / Ünvan", "Ad soyad veya ünvan alanı zorunludur.")
        self.fill_customer(name="Demir Ltd.", tax_number="12345")
        save.click()
        self.expect_field_error(self.customer_form, "Vergi / T.C. kimlik no", "11 rakamdan oluşmalı.")
        self.fill_customer(tax_number="", email="ad@alan")
        self.expect_console_error("400")
        save.click()
        self.expect_field_error(self.customer_form, "E-posta", "Geçerli bir e-posta adresi girin.")
        self.assertEqual(self.customers(), [])


class InvoicePartiesTests(BillingTestCase):
    def test_invoice_keeps_the_details_of_the_day_it_was_issued(self):
        self.save_company()
        customer = self.post("/api/customers", **CUSTOMER)
        self.add_invoice(customer)
        self.save_company(name="Yeni Ünvan A.Ş.", address="", tax_office="", tax_number="12345678901")
        response = self.context.request.put(f"/api/customers/{customer['id']}", data={"name": "Çelik Ltd."})
        self.assertTrue(response.ok, response.text())

        self.open_invoice("FTR-2026-001")
        expect(self.party("Satıcı")).to_have_text("SatıcıIşık Yazılım A.Ş." + COMPANY["address"] + "Vergi dairesiKadıköyVKN1234567890")
        self.assertIn(COMPANY["address"], self.party("Satıcı").inner_text())  # satır sonu ekranda da var
        for value in CUSTOMER.values():
            self.assertIn(value, self.party("Müşteri").inner_text())

        self.add_invoice(customer)
        self.page.reload()
        self.open_invoice("FTR-2026-002")  # boş alanların etiketi de yazılmaz
        expect(self.party("Satıcı")).to_have_text("SatıcıYeni Ünvan A.Ş.T.C. Kimlik No12345678901")
        expect(self.party("Müşteri")).to_have_text("MüşteriÇelik Ltd.")

    def test_editing_an_unpaid_invoice_renews_the_details(self):
        self.save_company()
        self.add_invoice(self.add_customer("Demir Ltd."))
        self.save_company(name="Yeni Ünvan A.Ş.")
        self.open_invoice("FTR-2026-001")
        expect(self.party("Satıcı")).to_contain_text("Işık Yazılım A.Ş.")
        self.detail.get_by_role("button", name="Düzenle").click()
        self.page.locator("#invoice-form").get_by_role("button", name="Değişiklikleri kaydet").click()
        self.expect_toast("Fatura güncellendi.")
        expect(self.party("Satıcı")).to_contain_text("Yeni Ünvan A.Ş.")


class BillingLayoutTests(BillingTestCase):
    def test_long_details_fit_every_width_and_theme(self):
        long = {"name": "Ü" * 100, "address": "\n".join(["A" * 59] * 5), "tax_office": "V" * 60}
        self.save_company(**long)
        self.add_invoice(self.post("/api/customers", **{**CUSTOMER, **long, "email": f"{'e' * 80}@ornek.com"}))
        self.page.goto("/")
        for theme in ("light", "dark"):
            self.page.evaluate("theme => localStorage.setItem('hesap.theme', theme)", theme)
            for width in (320, 375, 1280):
                with self.subTest(theme=theme, width=width):
                    self.page.set_viewport_size({"width": width, "height": 812})
                    self.page.goto("/")
                    self.open_settings()
                    self.expect_no_overflow("document.documentElement")
                    self.expect_no_overflow("document.getElementById('sidebar')")
                    self.open_invoice("FTR-2026-001")
                    self.expect_no_overflow("document.getElementById('invoice-detail-dialog')")
                    self.page.locator("#invoice-detail-close").click()
                    self.open_page("customers")
                    self.row_button(self.page.locator("#customer-rows tr"), "Düzenle").click()
                    self.expect_no_overflow("document.getElementById('customer-dialog')")

    def expect_no_overflow(self, element):
        content, visible = self.page.evaluate(f"[{element}.scrollWidth, {element}.clientWidth]")
        self.assertLessEqual(content, visible, element)


if __name__ == "__main__":
    unittest.main()
