"""Telefon genişliklerinde (375 ve 320 px) temel kontrol."""

import unittest

from browser_case import PAGES, BrowserTestCase, expect


class MobileTests(BrowserTestCase):
    viewport = {"width": 375, "height": 812}

    def test_pages_do_not_overflow_sideways(self):
        self.register()
        long_name = "Uzunİsimliİşletme" * 5
        self.add_invoice(self.add_customer(long_name), "FTR-2026-000000000001", cents=99_999_999_999)
        self.add_transaction("Ayrıntılı açıklama " * 7, cents=99_999_999_999)
        self.add_transaction("K" * 150, cents=99_999_999_999, category="Personel", kind="expense")
        rows = {"dashboard": "#dashboard-pending-rows tr", "transactions": "#rows tr",
                "invoices": "#invoice-rows tr", "customers": "#customer-rows tr",
                "reports": "#report-category-rows tr",
                "settings": "#company-form"}
        for width in (self.viewport["width"], 320):
            self.page.set_viewport_size({**self.viewport, "width": width})
            self.page.goto("/")
            self.expect_page("dashboard")
            for route, title in PAGES.items():
                with self.subTest(width=width, route=route):
                    self.page.get_by_role("button", name="Menüyü aç").click()
                    self.page.get_by_role("navigation", name="Ana menü").get_by_role("link", name=title).click()
                    self.expect_page(route)
                    expect(self.page.locator(rows[route]).first).to_be_visible()
                    content = self.page.evaluate("document.documentElement.scrollWidth")
                    self.assertLessEqual(content, width, f"{title} yana taşıyor")
                    cut_off = self.page.evaluate("""[...document.querySelectorAll(".dashboard-stats strong")]
                        .filter(amount => amount.scrollWidth > amount.clientWidth).map(amount => amount.textContent)""")
                    self.assertEqual(cut_off, [], "Kart tutarı kesik görünüyor")


if __name__ == "__main__":
    unittest.main()
