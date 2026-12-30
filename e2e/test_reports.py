"""Özet kartlarından filtreli listeye geçiş ve Raporlar sayfası (#65)."""

import unittest

from browser_case import TODAY, BrowserTestCase, expect


class ReportCase(BrowserTestCase):
    def setUp(self):
        super().setUp()
        self.register()
        for kind, cents, date, category, description in (
                ("income", 100_000, "2026-03-02", "Hizmet geliri", "Mart satışı"),
                ("expense", 30_000, "2026-03-05", "Kira", "Mart kirası"),
                ("expense", 20_000, "2026-02-05", "Kira", "Şubat kirası")):
            self.post("/api/transactions", type=kind, cents=cents, date=date, category=category, description=description)

    def card(self, name):
        return self.page.get_by_role("region", name="Seçili ayın mali özeti").locator("article").filter(has_text=name)


class CardTests(ReportCase):
    def test_expense_card_lists_the_expenses_of_the_selected_month(self):
        self.open_page("transactions")
        self.page.locator("#search").fill("eski arama")
        self.open_page("dashboard")
        self.page.locator("#dashboard-month").select_option(label="Şubat")
        expect(self.card("Toplam gider")).to_contain_text("₺200,00")
        self.card("Toplam gider").click(position={"x": 8, "y": 8})  # yalnızca yazıya değil, kartın her yerine tıklanabilir
        self.expect_page("transactions")
        expect(self.row("transactions", "Şubat kirası")).to_be_visible()
        expect(self.page.locator("#rows tr")).to_have_count(1)
        expect(self.page.locator("#type-filter")).to_have_value("expense")
        expect(self.page.locator("#month-filter")).to_have_value("2026-02")
        expect(self.page.locator("#search")).to_have_value("")

        self.page.go_back()
        self.expect_page("dashboard")
        expect(self.page.locator("#dashboard-month")).to_have_value("2")

    def test_income_and_net_cards(self):
        self.open_page("dashboard")
        self.page.get_by_role("link", name="Toplam gelir").press("Enter")
        expect(self.page.locator("#rows tr")).to_have_count(1)
        expect(self.row("transactions", "Mart satışı")).to_be_visible()
        self.open_page("dashboard")
        self.card("Dönem farkı").click()
        expect(self.page.locator("#rows tr")).to_have_count(2)

    def test_pending_card_lists_every_open_invoice(self):
        customer = self.add_customer()
        for number in ("FTR-A", "FTR-B", "FTR-C"):
            invoice = self.add_invoice(customer, number)
            if number != "FTR-A":
                self.post(f"/api/invoices/{invoice['id']}/payments", payment_date=TODAY,
                          amount_cents=100 if number == "FTR-B" else invoice["total_cents"])
        self.open_page("dashboard")
        self.card("Bekleyen tahsilat").click()
        self.expect_page("invoices")
        self.expect_invoices("FTR-B", "FTR-A")
        expect(self.invoice_filter("Durum")).to_have_value("open")

    def test_recent_amounts_are_not_cut_off(self):
        self.add_transaction("Uzun açıklama " * 10, cents=99_999_999_999)
        self.page.set_viewport_size({"width": 1280, "height": 800})
        self.open_page("dashboard")
        amount = self.page.locator("#dashboard-recent-rows .amount-cell").first
        expect(amount).to_contain_text("₺999.999.999,99")
        inside = amount.evaluate(
            "cell => cell.getBoundingClientRect().right <= cell.closest('.table-wrap').getBoundingClientRect().right + 1")
        self.assertTrue(inside, "Tutar tablonun dışında kalıyor")


class ReportPageTests(ReportCase):
    def figures(self, *values):
        for name, value in zip(("income", "expense", "net", "count"), values, strict=True):
            expect(self.page.locator(f"#report-{name}")).to_have_text(value)

    def test_dashboard_hands_over_the_selected_month(self):
        self.open_page("dashboard")
        self.page.locator("#dashboard-month").select_option(label="Şubat")
        self.page.get_by_role("button", name="Raporlar").click()
        self.expect_page("reports")
        expect(self.page.get_by_label("Başlangıç", exact=True)).to_have_value("2026-02-01")
        expect(self.page.get_by_label("Bitiş", exact=True)).to_have_value("2026-02-28")
        self.figures("₺0,00", "₺200,00", "-₺200,00", "1")

    def test_range_and_shortcuts(self):
        self.open_page("reports")
        self.figures("₺1.000,00", "₺300,00", "₺700,00", "2")  # başlangıçta bu ay
        self.page.get_by_label("Başlangıç", exact=True).fill("2026-02-05")
        self.figures("₺1.000,00", "₺500,00", "₺500,00", "3")
        expect(self.page.locator("#report-month-rows tr")).to_have_count(2)
        expect(self.page.locator("#report-category-rows tr")).to_have_text(["Kira₺500,00%100"])
        self.page.get_by_label("Bitiş", exact=True).fill("2026-02-04")
        self.expect_console_error("400")
        expect(self.page.locator("#report-error")).to_contain_text("Başlangıç tarihi bitiş tarihinden sonra olamaz")
        expect(self.page.locator("#report-content")).to_be_hidden()
        expect(self.page.get_by_role("button", name="Özet raporu")).to_be_disabled()
        for name, dates in (("Geçen ay", ("2026-02-01", "2026-02-28")), ("Bu yıl", ("2026-01-01", "2026-12-31")),
                            ("Bu ay", ("2026-03-01", "2026-03-31"))):
            self.page.get_by_role("button", name=name).click()
            expect(self.page.get_by_label("Başlangıç", exact=True)).to_have_value(dates[0])
            expect(self.page.get_by_label("Bitiş", exact=True)).to_have_value(dates[1])
        self.figures("₺1.000,00", "₺300,00", "₺700,00", "2")

    def test_downloads_use_the_range(self):
        self.add_invoice(self.add_customer())
        self.open_page("reports")
        self.figures("₺1.000,00", "₺300,00", "₺700,00", "2")
        for name, file_name, query in (
                ("Özet raporu", "mali_ozet_2026_03.pdf", "date_from=2026-03-01&date_to=2026-03-31"),
                ("İşlemler", "hesap_islemler_2026-03-15.csv", "date_from=2026-03-01&date_to=2026-03-31"),
                ("Faturalar", "hesap_faturalar_2026-03-15.csv", "issued_from=2026-03-01&issued_to=2026-03-31")):
            with self.subTest(name), self.page.expect_request(f"**?{query}"), self.page.expect_download() as download:
                self.page.locator("#view-reports").get_by_role("button", name=name).click()
            self.assertEqual(download.value.suggested_filename, file_name)


if __name__ == "__main__":
    unittest.main()
