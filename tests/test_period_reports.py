"""Tarih aralığı raporları ve özet kartlarının açtığı filtreler (#65)."""

import unittest
from unittest import mock

import server
from tests.test_line_vat import LineVatCase, line
from tests.test_reports import RecordingCanvas

RECORDS = [  # tür, tutar, tarih, kategori, açıklama
    ("income", 10000, "2025-12-31", "Hizmet geliri", "Eski yıl"),
    ("income", 20000, "2026-01-01", "Hizmet geliri", "Ocak başı"),
    ("expense", 5000, "2026-01-31", "Kira", "Ocak sonu"),
    ("expense", 2500, "2026-02-15", "Ulaşım", "Şubat"),
    ("income", 40000, "2026-03-01", "Hizmet geliri", "Mart"),
]


class PeriodCase(LineVatCase):
    def setUp(self):
        super().setUp()
        for kind, cents, date, category, description in RECORDS:
            self.ok(self.client.post("/api/transactions", json={
                "type": kind, "cents": cents, "date": date, "category": category, "description": description}), 201)

    def report(self, start, end):
        return self.ok(self.client.get("/api/reports/summary", query_string={"date_from": start, "date_to": end}))

    def pdf(self, **params):
        with mock.patch.object(server.canvas, "Canvas", RecordingCanvas):
            response = self.client.get("/api/reports/summary/pdf", query_string=params)
        self.assertEqual(response.status_code, 200)
        return response, [text[4] for text in RecordingCanvas.last.texts]


class SummaryTests(PeriodCase):
    def test_figures_cover_exactly_the_chosen_days(self):
        report = self.report("2026-01-01", "2026-02-15")
        self.assertEqual({key: report["cards"][key] for key in ("income_cents", "expense_cents", "net_cents")},
                         {"income_cents": 20000, "expense_cents": 7500, "net_cents": 12500})
        self.assertEqual(report["period"], {"date_from": "2026-01-01", "date_to": "2026-02-15",
                                            "title": "01.01.2026 – 15.02.2026", "transaction_count": 3})
        self.assertEqual([(row["category"], row["cents"], row["percentage"]) for row in
                          report["charts"]["categories_breakdown"]], [("Kira", 5000, 66.7), ("Ulaşım", 2500, 33.3)])
        self.assertEqual([(row["year"], row["month"], row["net_cents"]) for row in report["charts"]["monthly_series"]],
                         [(2026, "01", 15000), (2026, "02", -2500)])
        self.assertEqual(self.report("2026-01-02", "2026-01-30")["period"]["transaction_count"], 0)

    def test_range_over_two_years_keeps_the_months_apart(self):
        series = self.report("2025-12-31", "2026-12-01")["charts"]["monthly_series"]
        self.assertEqual([(row["year"], row["month_name"]) for row in (series[0], series[-1])],
                         [(2025, "Aralık"), (2026, "Aralık")])
        self.assertEqual((len(series), series[0]["income_cents"], series[-1]["income_cents"]), (13, 10000, 0))

    def test_whole_month_equals_the_dashboard(self):
        report = self.report("2026-02-01", "2026-02-28")
        dashboard = self.ok(self.client.get("/api/dashboard/summary?year=2026&month=2"))
        self.assertEqual(report["period"]["title"], "Şubat 2026")
        for part in ("cards", "charts", "lists"):
            self.assertEqual(report[part], dashboard[part])
        self.assertEqual(len(report["charts"]["monthly_series"]), 12)

    def test_invalid_ranges(self):
        for start, end in (("", "2026-01-01"), ("2026-01-01", ""), ("2026-02-01", "2026-01-31"), ("01.01.2026", "2026-02-01"),
                           ("2026-02-30", "2026-03-01"), ("2024-01-31", "2026-01-01"), ("1999-12-31", "2000-01-01")):
            for url in ("/api/reports/summary", "/api/reports/summary/pdf"):
                with self.subTest(url, start=start, end=end):
                    self.error(self.client.get(url, query_string={"date_from": start, "date_to": end}))
        self.report("2024-02-01", "2026-01-31")  # tam 24 ay
        self.error(server.app.test_client().get("/api/reports/summary?date_from=2026-01-01&date_to=2026-01-31"), 401)


class PdfTests(PeriodCase):
    def test_pdf_of_a_range(self):
        response, texts = self.pdf(date_from="2025-12-01", date_to="2026-01-31")
        self.assertIn("mali_ozet_2025-12-01_2026-01-31.pdf", response.headers["Content-Disposition"])
        for text in ("01.12.2025 – 31.01.2026", "AYLIK GELİR / GİDER (01.12.2025 – 31.01.2026)", "Aralık 2025", "Ocak 2026",
                     "300,00 TL", "SON İŞLEMLER (01.12.2025 – 31.01.2026)", "Eski yıl", "Ocak sonu"):
            self.assertIn(text, texts)
        self.assertNotIn("Şubat", texts)

    def test_pdf_of_a_whole_month_is_the_monthly_report(self):
        response, texts = self.pdf(date_from="2026-02-01", date_to="2026-02-28")
        self.assertIn("mali_ozet_2026_02.pdf", response.headers["Content-Disposition"])
        self.assertEqual(texts, self.pdf(year=2026, month=2)[1])
        self.assertIn("AYLIK GELİR / GİDER (2026)", texts)

    def test_long_range_with_many_categories_stays_on_the_pages(self):
        for number in range(70):
            name = f"Kategori {number:02}"
            self.ok(self.client.post("/api/categories", json={"name": name, "type": "expense"}), 201)
            self.ok(self.client.post("/api/transactions", json={
                "type": "expense", "cents": 100 + number, "date": "2025-05-05", "category": name, "description": "X"}), 201)
        _, texts = self.pdf(date_from="2024-04-01", date_to="2026-03-31")
        self.assertEqual(len([text for text in set(texts) if text.startswith("Kategori ")]), 70)
        self.assertTrue(all(text[2] >= 40 for text in RecordingCanvas.last.texts))
        rows = [(text[0], round(text[2])) for text in RecordingCanvas.last.texts if text[1] == 60]
        self.assertEqual(len(rows), len(set(rows)), "Üst üste yazılan satır var")
        labels = [text for text in RecordingCanvas.last.texts if text[4] in ("Oca", "Şub", "Mar", "Nis")]
        self.assertTrue(all(left[3] < right[1] for left, right in zip(labels, labels[1:]) if left[2] == right[2]))


class FilterTests(PeriodCase):
    def descriptions(self, **params):
        rows = self.ok(self.client.get("/api/transactions", query_string=params))
        text = self.client.get("/api/reports/transactions/export", query_string=params).get_data(as_text=True)
        self.assertEqual(text.count("\r\n"), len(rows) + 1)
        return [row["description"] for row in rows]

    def test_transactions_between_two_dates(self):
        self.assertEqual(self.descriptions(date_from="2026-01-31", date_to="2026-02-15"), ["Şubat", "Ocak sonu"])
        self.assertEqual(self.descriptions(date_from="2026-02-16"), ["Mart"])
        self.assertEqual(self.descriptions(date_to="2025-12-31", type="income"), ["Eski yıl"])
        for name in ("date_from", "date_to"):
            self.error(self.client.get("/api/transactions", query_string={name: "31.01.2026"}))
            self.error(self.client.get("/api/reports/transactions/export", query_string={name: "x"}))

    def test_invoices_by_issue_date_and_open_ones(self):
        numbers = [self.create(line(10000, 20), issue_date=day, due_date="2026-12-31")["id"]
                   for day in ("2026-01-10", "2026-02-10", "2026-03-10")]
        for invoice_id, cents in zip(numbers, (12000, 100)):
            self.ok(self.client.post(f"/api/invoices/{invoice_id}/payments", json={
                "amount_cents": cents, "payment_date": "2026-03-01"}), 201)

        def found(**params):
            return [row["id"] for row in self.ok(self.client.get("/api/invoices", query_string=params))]
        self.assertEqual(found(issued_from="2026-01-10", issued_to="2026-02-10"), numbers[1::-1])
        self.assertEqual(found(status="open"), numbers[:0:-1])
        self.error(self.client.get("/api/invoices?issued_from=x"))
        pending = self.ok(self.client.get("/api/dashboard/summary"))["cards"]["pending_receivables_cents"]
        self.assertEqual(sum(row["remaining_cents"] for row in self.ok(self.client.get("/api/invoices?status=open"))), pending)


if __name__ == "__main__":
    unittest.main()
