"""Giriş, kayıt, kurtarma kodu ve şifre değiştirme akışları."""

import re
import unittest

from browser_case import PASSWORD, USERNAME, BrowserTestCase, expect

NEW_PASSWORD = "yeni_sifre_456"
CODE_PATTERN = re.compile(r"^(?:[0-9A-Z]{4}-){3}[0-9A-Z]{4}$")
WRONG_LOGIN = "Kullanıcı adı veya şifre hatalı."


class LoginTests(BrowserTestCase):
    def test_wrong_password_is_rejected_and_correct_one_opens_the_app(self):
        self.register()
        self.context.clear_cookies()
        self.page.goto("/")
        self.log_in("yanlis_sifre")
        expect(self.page.locator("#auth-message")).to_have_text(WRONG_LOGIN)
        self.expect_console_error("401")

        self.log_in(PASSWORD)
        self.expect_page("dashboard")
        expect(self.page.locator("#business-name")).to_have_text(f"{USERNAME} işletmesi")

        self.log_out()
        self.page.goto("/")
        expect(self.page.get_by_role("button", name="Giriş yap", exact=True)).to_be_visible()

    def test_registration_shows_the_recovery_code_before_the_app(self):
        self.page.goto("/giris")
        self.page.get_by_role("button", name="Hesap oluştur").click()
        self.page.get_by_label("Kullanıcı adı").fill(USERNAME)
        self.page.get_by_label("Şifre", exact=True).fill(PASSWORD)
        self.page.locator("#auth-submit").click()
        self.save_recovery_code()

        self.expect_page("dashboard")
        expect(self.page.locator("#recovery-reminder")).to_be_hidden()

    def test_forgotten_password_is_replaced_with_the_recovery_code(self):
        code = self.register()
        self.context.clear_cookies()
        self.page.goto("/giris")
        self.page.get_by_role("button", name="Şifremi unuttum").click()
        self.page.get_by_label("Kullanıcı adı").fill(USERNAME)
        self.page.get_by_label("Kurtarma kodu", exact=True).fill(code)
        self.page.get_by_label("Yeni şifre", exact=True).fill(NEW_PASSWORD)
        self.page.get_by_label("Yeni şifre (tekrar)").fill(NEW_PASSWORD)
        self.page.get_by_role("button", name="Şifreyi yenile").click()
        self.assertNotEqual(self.save_recovery_code(), code)
        self.expect_page("dashboard")

        self.log_out()
        self.log_in(PASSWORD)
        expect(self.page.locator("#auth-message")).to_have_text(WRONG_LOGIN)
        self.expect_console_error("401")
        self.log_in(NEW_PASSWORD)
        self.expect_page("dashboard")

    def save_recovery_code(self):
        """Kod ekranını denetler, onaylayıp uygulamaya geçer ve gösterilen kodu döner."""
        value = self.page.get_by_role("textbox", name="Kurtarma kodunuz")
        expect(value).to_have_value(CODE_PATTERN)
        code = value.input_value()
        proceed = self.page.get_by_role("button", name="Uygulamaya geç")
        expect(proceed).to_be_disabled()
        self.page.get_by_label("Kodu sakladım").check()
        proceed.click()
        return code


class PasswordChangeTests(BrowserTestCase):
    def test_password_change_checks_the_current_password(self):
        self.register()
        self.open_page("dashboard")
        self.page.get_by_role("button", name="Hesap güvenliği").click()
        dialog = self.page.locator("#password-dialog")
        dialog.get_by_label("Mevcut şifre", exact=True).fill("yanlis_sifre")
        dialog.get_by_label("Yeni şifre", exact=True).fill(NEW_PASSWORD)
        dialog.get_by_label("Yeni şifre (tekrar)", exact=True).fill(NEW_PASSWORD)
        save = dialog.get_by_role("button", name="Şifreyi değiştir")
        save.click()
        expect(dialog.locator("#password-form-error")).to_contain_text("Mevcut şifre")
        self.expect_console_error("403")

        dialog.get_by_label("Mevcut şifre", exact=True).fill(PASSWORD)
        save.click()
        expect(dialog).to_be_hidden()
        expect(self.page.locator("#toast")).to_contain_text("Şifre")

        self.log_out()
        self.log_in(NEW_PASSWORD)
        self.expect_page("dashboard")


if __name__ == "__main__":
    unittest.main()
