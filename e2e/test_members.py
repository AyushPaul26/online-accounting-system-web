"""Üyeler, davet kodu, roller ve işletme değiştirme (#66)."""

import re
import unittest

from browser_case import PASSWORD, BrowserTestCase, expect


class MemberCase(BrowserTestCase):
    def setUp(self):
        super().setUp()
        self.register()

    def guest(self, username="mehmet", role=None):
        """Başka bir tarayıcı oturumu; ``role`` verilirse kullanıcı ilk işletmeye bu rolle katılır."""
        context = self.browser.new_context(base_url=self.base_url)
        self.addCleanup(context.close)
        invite = {"invite_code": self.post("/api/invites", role=role)["code"]} if role else {}
        response = context.request.post("/api/auth/register", data={"username": username, "password": PASSWORD, **invite})
        self.assertTrue(response.ok, response.text())
        return context.request

    def become(self, role):
        """Tarayıcıdaki kullanıcı, başkasının işletmesinde bu role geçer."""
        owner = self.guest("patron")
        code = owner.post("/api/invites", data={"role": role}).json()["code"]
        self.post("/api/businesses/join", code=code)
        return owner

    @property
    def members(self):
        return self.page.get_by_role("region", name="Üyeler")


class InviteTests(MemberCase):
    def test_admin_invites_and_the_new_user_registers_with_the_code(self):
        self.open_page("settings")
        self.members.get_by_label("Davet edilecek kişinin rolü").select_option(label="Düzenleyici")
        self.members.get_by_role("button", name="Davet kodu oluştur").click()
        code = self.members.locator("#invite-code")
        expect(code).to_be_visible()
        text = code.inner_text()
        self.assertRegex(text, r"^[0-9A-Z-]{19}$")
        expect(self.members.locator("#invite-list li")).to_have_count(1)
        self.page.get_by_role("link", name="Raporlar").click()  # kod, kaydedilmemiş değişiklik sayılmaz
        self.expect_page("reports")
        self.log_out()

        self.page.get_by_role("button", name="Hesap oluştur").click()
        self.page.get_by_label("Kullanıcı adı").fill("mehmet")
        self.page.get_by_label("Şifre", exact=True).fill(PASSWORD)
        self.page.get_by_label("Davet kodu").fill(text)
        self.page.locator("#auth-submit").click()
        self.page.get_by_label("Kodu sakladım").check()
        self.page.get_by_role("button", name="Uygulamaya geç").click()
        self.expect_page("dashboard")
        expect(self.page.locator("#business-name")).to_have_text("ayse işletmesi")
        self.open_page("settings")
        expect(self.members.locator("#member-list li")).to_have_text(["ayseYönetici", "mehmet (siz)Düzenleyici"])

    def test_invite_field_is_only_for_registration(self):
        self.context.clear_cookies()
        self.page.goto("/giris")
        expect(self.page.get_by_label("Davet kodu")).to_be_hidden()
        self.log_in(PASSWORD)
        self.expect_page("dashboard")

    def test_unused_invite_is_revoked(self):
        self.post("/api/invites", role="viewer")
        self.open_page("settings")
        self.click_and_confirm(self.members.get_by_role("button", name="Daveti iptal et"), "iptal")
        self.expect_toast("Davet iptal edildi.")
        expect(self.members.locator("#invite-list li")).to_have_count(0)


class MemberListTests(MemberCase):
    def test_admin_changes_a_role_and_removes_the_member(self):
        guest = self.guest(role="viewer")
        self.open_page("settings")
        self.members.get_by_label("mehmet rolü").select_option(label="Düzenleyici")
        self.expect_toast("Rol değiştirildi.")
        self.assertEqual(guest.get("/api/auth/me").json()["role"], "editor")
        self.click_and_confirm(self.members.get_by_role("button", name="mehmet: Çıkar"), "mehmet")
        self.expect_toast("Üye işletmeden çıkarıldı.")
        expect(self.members.locator("#member-list li")).to_have_count(1)
        self.assertEqual(guest.get("/api/transactions").status, 401)

    def test_last_admin_keeps_the_role(self):
        self.guest(role="viewer")
        self.open_page("settings")
        self.expect_console_error("409")
        self.members.get_by_label("ayse rolü").select_option(label="Salt okunur")
        expect(self.members.locator("#members-error")).to_contain_text("son yönetici")
        expect(self.members.get_by_label("ayse rolü")).to_have_value("admin")

    def test_join_switch_and_leave(self):
        self.add_transaction("Kendi kaydım")
        owner = self.guest("patron")
        code = owner.post("/api/invites", data={"role": "editor"}).json()["code"]
        self.open_page("settings")
        switch = self.page.get_by_label("İşletme değiştir")
        expect(switch).to_be_hidden()
        self.page.get_by_label("Davet kodu", exact=True).fill(code)
        self.page.get_by_role("button", name="İşletmeye katıl").click()
        expect(self.page.locator("#business-name")).to_have_text("patron işletmesi")
        self.open_page("transactions")
        expect(self.page.locator("#empty")).to_be_visible()

        switch.select_option(label="ayse işletmesi")
        expect(self.page.locator("#business-name")).to_have_text("ayse işletmesi")
        self.open_page("transactions")
        expect(self.row("transactions", "Kendi kaydım")).to_be_visible()

        switch.select_option(label="patron işletmesi")
        expect(self.page.locator("#business-name")).to_have_text("patron işletmesi")
        self.open_page("settings")
        self.click_and_confirm(self.members.get_by_role("button", name="İşletmeden ayrıl"), "patron işletmesi")
        expect(self.page.locator("#business-name")).to_have_text("ayse işletmesi")
        expect(switch).to_be_hidden()

    def test_old_tab_does_not_write_into_the_other_business(self):
        owner = self.guest("patron")
        self.open_page("transactions")
        code = owner.post("/api/invites", data={"role": "admin"}).json()["code"]
        self.post("/api/businesses/join", code=code)  # başka sekmede işletme değişti
        self.expect_console_error("409")
        self.page.get_by_role("button", name="Yeni işlem").click()
        self.expect_toast("Kategoriler yüklenemedi: Başka bir sekmede işletme değiştirildi. Sayfayı yenileyin.")
        self.assertEqual(owner.get("/api/transactions").json(), [])


class RoleTests(MemberCase):
    def test_viewer_sees_records_without_edit_buttons(self):
        owner = self.become("viewer")
        customer = owner.post("/api/customers", data={"name": "Örnek Ltd."}).json()
        invoice = owner.post("/api/invoices", data={
            "customer_id": customer["id"], "issue_date": "2026-03-01", "due_date": "2026-03-31",
            "items": [{"description": "İş", "unit_amount_cents": 100, "vat_rate": 0}, ]}).json()
        owner.post(f"/api/invoices/{invoice['id']}/payments", data={"amount_cents": 40, "payment_date": "2026-03-02"})
        owner.post("/api/transactions", data={
            "type": "expense", "cents": 5, "date": "2026-03-02", "category": "Kira", "description": "Kira"})
        self.open_page("dashboard")
        expect(self.page.get_by_role("button", name="Gelir Ekle")).to_be_hidden()
        write = ("Yeni işlem", "CSV'den aktar", "Kategoriler", "Düzenle", re.compile(r"\bsil$", re.I), "Yeni fatura", "Tahsilat Ekle", "Yeni müşteri",
                 "İptal et", "İade et")
        for route, text in (("transactions", "Tahsilat"), ("customers", "Örnek Ltd."), ("invoices", "Örnek Ltd.")):
            self.open_page(route)
            expect(self.row(route, text)).to_be_visible()
            for name in write:
                expect(self.page.get_by_role("button", name=name)).to_have_count(0)
        self.row_button(self.row("invoices", "Örnek Ltd."), "Detay").click()
        expect(self.page.get_by_role("button", name="PDF indir")).to_be_visible()
        for name in write:
            expect(self.page.get_by_role("button", name=name)).to_have_count(0)
        self.page.keyboard.press("Escape")

        self.open_page("settings")
        expect(self.page.get_by_label("İşletme adı")).to_have_value("patron işletmesi")
        expect(self.page.get_by_label("İşletme adı")).not_to_be_editable()
        expect(self.page.get_by_role("button", name="Değişiklikleri kaydet")).to_be_hidden()
        expect(self.members.locator("#member-list li")).to_have_count(2)
        expect(self.members.get_by_role("button", name="Davet kodu oluştur")).to_be_hidden()

    def test_authors_are_shown_when_the_business_is_shared(self):
        record = self.add_transaction("Ortak kayıt")
        self.add_invoice(self.add_customer(), "FTR-A")
        self.open_page("transactions")
        expect(self.row("transactions", "Ortak kayıt")).to_be_visible()
        expect(self.page.get_by_text("Ekleyen:")).to_have_count(0)
        guest = self.guest(role="editor")
        self.assertTrue(guest.put(f"/api/transactions/{record['id']}", data={**record, "cents": 7}).ok)
        self.page.reload()
        expect(self.row("transactions", "Ortak kayıt")).to_contain_text("Ekleyen: ayse · Değiştiren: mehmet")
        self.open_page("customers")
        expect(self.row("customers", "Örnek Ltd.")).to_contain_text("Ekleyen: ayse")
        self.open_page("invoices")
        self.row_button(self.row("invoices", "FTR-A"), "Detay").click()
        expect(self.page.locator("#invoice-detail-body")).to_contain_text("Ekleyen: ayse")


class PhoneTests(MemberCase):
    viewport = {"width": 360, "height": 740}

    def test_member_section_fits(self):
        self.guest("cok_uzun_bir_kullanici_adi_1234567890_ab", role="viewer")
        self.post("/api/invites", role="editor")
        self.open_page("settings")
        expect(self.members.locator("#member-list li")).to_have_count(2)
        self.assertEqual(self.page.evaluate("document.documentElement.scrollWidth"), 360)


if __name__ == "__main__":
    unittest.main()
