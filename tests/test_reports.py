"""Automated integration tests for Excel (CSV) and PDF Report Export APIs."""

import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import unquote

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

import server
from tests.helpers import sign_in
from database.init_db import hash_password


class RecordingCanvas(server.canvas.Canvas):
    """Real PDF canvas that also remembers what was written where."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.texts = []  # (sayfa, sol, y, sağ, metin)
        RecordingCanvas.last = self

    def _record(self, left, y, text):
        width = self.stringWidth(text, self._fontname, self._fontsize)
        self.texts.append((self.getPageNumber(), left, y, left + width, text))
        return width

    def drawString(self, x, y, text, *args, **kwargs):
        self._record(x, y, text)
        super().drawString(x, y, text, *args, **kwargs)

    def drawRightString(self, x, y, text, *args, **kwargs):
        self._record(x - self.stringWidth(text, self._fontname, self._fontsize), y, text)
        super().drawRightString(x, y, text, *args, **kwargs)

    def on_page(self, page):
        return [t[4] for t in self.texts if t[0] == page]


class ReportsExportApiTestCase(unittest.TestCase):
    def setUp(self):
        self.temp_db_fd, self.temp_db_path = tempfile.mkstemp(suffix=".db")
        os.close(self.temp_db_fd)
        server.DB_PATH = Path(self.temp_db_path)

        schema_path = Path(__file__).resolve().parent.parent / "database" / "schema.sql"
        conn = sqlite3.connect(self.temp_db_path)
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.executescript(schema_path.read_text(encoding="utf-8"))
            cur = conn.execute("INSERT INTO businesses (name) VALUES (?)", ("Kuzey Bilişim A.Ş.",))
            self.biz_id = cur.lastrowid
            conn.execute(
                "INSERT INTO users (username, password_hash, business_id) VALUES (?, ?, ?)",
                ("report_user", hash_password("pass1234"), self.biz_id),
            )
            server.starter_categories(conn, self.biz_id)
            conn.commit()
        finally:
            conn.close()

        server.app.config["TESTING"] = True
        self.client = server.app.test_client()

    def tearDown(self):
        try:
            if os.path.exists(self.temp_db_path):
                os.remove(self.temp_db_path)
        except OSError:
            pass

    def login(self):
        sign_in(self.client, self.biz_id)

    def test_unauthorized_exports(self):
        """Oturumsuz rapor indirme istekleri 401 dönmeli."""
        self.assertEqual(self.client.get("/api/reports/transactions/export").status_code, 401)
        self.assertEqual(self.client.get("/api/reports/invoices/export").status_code, 401)
        self.assertEqual(self.client.get("/api/reports/invoices/1/pdf").status_code, 401)
        self.assertEqual(self.client.get("/api/reports/summary/pdf").status_code, 401)

    def test_export_transactions_csv(self):
        """İşlemler Excel uyumlu UTF-8 BOM ve noktalı virgüllü CSV olarak indirilebilmeli."""
        self.login()
        self.client.post("/api/transactions", json={
            "type": "income", "cents": 2500000, "date": "2026-11-01",
            "category": "Hizmet geliri", "description": "Kurumsal Yazılım Satışı"
        })

        res = self.client.get("/api/reports/transactions/export")
        self.assertEqual(res.status_code, 200)
        self.assertIn("text/csv", res.headers.get("Content-Type", ""))
        self.assertIn("attachment; filename=", res.headers.get("Content-Disposition", ""))

        text = res.data.decode("utf-8")
        # UTF-8 BOM kontrolü (\ufeff)
        self.assertTrue(text.startswith("\ufeff"))
        self.assertIn("Tarih;İşlem Türü;Kategori;Açıklama;Tutar (TL)", text)
        self.assertIn("Kurumsal Yazılım Satışı", text)
        self.assertIn("25000,00", text)

    def test_export_invoices_csv(self):
        """Fatura listesi Excel CSV olarak doğru başlıklarla indirilebilmeli."""
        self.login()
        cust_res = self.client.post("/api/customers", json={"name": "Yıldız Holding"})
        cust_id = cust_res.get_json()["id"]

        self.client.post("/api/invoices", json={
            "customer_id": cust_id, "invoice_number": "FTR-EXCEL-01",
            "issue_date": "2026-11-01", "due_date": "2026-11-25",
            "items": [{"description": "Sunucu Kurulumu", "quantity": 1, "unit_amount_cents": 1200000}]
        })

        res = self.client.get("/api/reports/invoices/export")
        self.assertEqual(res.status_code, 200)
        self.assertIn("text/csv", res.headers.get("Content-Type", ""))

        text = res.data.decode("utf-8")
        self.assertTrue(text.startswith("\ufeff"))
        self.assertIn("Fatura No;Müşteri;Düzenleme Tarihi;Vade Tarihi;Durum;Toplam Tutar (TL);Tahsil Edilen (TL);Kalan Bakiye (TL)", text)
        self.assertIn("FTR-EXCEL-01", text)
        self.assertIn("Yıldız Holding", text)

    def test_export_invoice_pdf(self):
        """Fatura için gerçek binary PDF çıktısı (%PDF-) üretilmeli."""
        self.login()
        cust_res = self.client.post("/api/customers", json={"name": "Demir Çelik Sanayi"})
        cust_id = cust_res.get_json()["id"]

        inv_res = self.client.post("/api/invoices", json={
            "customer_id": cust_id, "invoice_number": "FTR-PDF-99",
            "issue_date": "2026-11-01", "due_date": "2026-11-15",
            "items": [
                {"description": "ERP Entegrasyonu", "quantity": 1, "unit_amount_cents": 3500000},
                {"description": "Kullanıcı Eğitimi", "quantity": 3, "unit_amount_cents": 500000}
            ]
        })
        inv_id = inv_res.get_json()["id"]

        # Kısmi tahsilat yap
        self.client.post(f"/api/invoices/{inv_id}/payments", json={
            "amount_cents": 2000000, "payment_date": "2026-11-05"
        })

        res = self.client.get(f"/api/reports/invoices/{inv_id}/pdf")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.headers.get("Content-Type"), "application/pdf")
        self.assertIn("fatura_FTR-PDF-99.pdf", res.headers.get("Content-Disposition", ""))

        # Standart PDF dosya başlığı kontrolü
        self.assertTrue(res.data.startswith(b"%PDF-"))

    def create_invoice(self, number, items=None, customer_name="Şişli Ofis Ltd.", **extra):
        customer = self.client.post("/api/customers", json={"name": customer_name}).get_json()
        return self.client.post("/api/invoices", json={
            "customer_id": customer["id"], "invoice_number": number,
            "issue_date": "2026-11-01", "due_date": "2026-11-15",
            "items": items or [{"description": "Hizmet", "quantity": 1, "unit_amount_cents": 10000}], **extra,
        })

    def test_invoice_pdf_filename_is_a_safe_header(self):
        self.login()
        cases = {
            "ŞB-1": ("fatura_SB-1.pdf", "fatura_ŞB-1.pdf"),
            "ığİĞ 9": ("fatura_igIG_9.pdf", "fatura_ığİĞ 9.pdf"),
            'A"B/C\\D': ("fatura_A_B_C_D.pdf", "fatura_A_B_C_D.pdf"),
            "2026/11;x=1": ("fatura_2026_11_x_1.pdf", "fatura_2026_11;x=1.pdf"),
            "请求": ("fatura___.pdf", "fatura_请求.pdf"),
        }
        for number, (ascii_name, full_name) in cases.items():
            with self.subTest(number):
                invoice = self.create_invoice(number).get_json()
                res = self.client.get(f"/api/reports/invoices/{invoice['id']}/pdf")
                self.assertEqual(res.status_code, 200)
                header = res.headers["Content-Disposition"]
                header.encode("ascii")
                plain, encoded = header.split("; filename*=UTF-8''")
                self.assertEqual(plain, f'attachment; filename="{ascii_name}"')
                self.assertEqual(unquote(encoded), full_name)
                self.assertNotIn(";", encoded)

    def test_control_characters_in_invoice_number_are_rejected(self):
        self.login()
        for number in ("A\nB", "A\r\nX: 1", "FTR-1\n", "A\tB", "A\x00B", "A\x7fB", "A\u2028B"):
            with self.subTest(number=number):
                res = self.create_invoice(number)
                self.assertEqual(res.status_code, 400)
                self.assertIn("kontrol karakteri", res.get_json()["error"])

    def test_old_invoice_number_with_newline_can_still_be_downloaded(self):
        self.login()
        invoice = self.create_invoice("ESKI").get_json()
        conn = sqlite3.connect(self.temp_db_path)
        try:
            conn.execute("UPDATE invoices SET invoice_number = ? WHERE id = ?", ("ESKI\r\n1", invoice["id"]))
            conn.commit()
        finally:
            conn.close()
        res = self.client.get(f"/api/reports/invoices/{invoice['id']}/pdf")
        self.assertEqual(res.status_code, 200)
        self.assertIn('filename="fatura_ESKI__1.pdf"', res.headers["Content-Disposition"])

    def render_pdf(self, url):
        """Return the raw PDF and the canvas that recorded its texts."""
        with mock.patch.object(server.canvas, "Canvas", RecordingCanvas):
            res = self.client.get(url)
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.data.startswith(b"%PDF-"))
        return res.data, RecordingCanvas.last

    def assert_no_overlap(self, drawn):
        """Texts on the same line must not touch and must stay inside the page."""
        lines = {}
        for page, left, y, right, text in drawn.texts:
            if text:
                lines.setdefault((page, round(y, 1)), []).append((left, right, text))
        for entries in lines.values():
            entries.sort()
            self.assertGreaterEqual(entries[0][0], 30, entries[0])
            self.assertLessEqual(entries[-1][1], 566, entries[-1])
            for before, after in zip(entries, entries[1:]):
                self.assertLess(before[1], after[0], (before[2], after[2]))

    def test_invoice_pdf_keeps_turkish_letters(self):
        self.login()
        invoice = self.create_invoice(
            "ŞĞİ-9", [{"description": "Şişli ofis ığdır çözümü", "quantity": 1, "unit_amount_cents": 10000}],
            customer_name="Ağrı Çiğ Köfte İşletmesi", vat_rate=20).get_json()
        data, drawn = self.render_pdf(f"/api/reports/invoices/{invoice['id']}/pdf")
        texts = drawn.on_page(1)
        for expected in ("Kuzey Bilişim A.Ş.", "Ağrı Çiğ Köfte İşletmesi", "No: ŞĞİ-9", "Şişli ofis ığdır çözümü",
                         "MÜŞTERİ:", "Düzenleme Tarihi:", "ÖDENMEDİ", "AÇIKLAMA", "MİKTAR", "BİRİM FİYAT",
                         "TAHSİL EDİLEN:", "KALAN BAKİYE:"):
            self.assertIn(expected, texts)
        self.assertIn(b"DejaVuSans", data)
        self.assertNotIn(b"Helvetica", data)
        self.assert_no_overlap(drawn)

    def test_summary_pdf_keeps_turkish_letters(self):
        self.login()
        self.create_invoice("ŞĞİ-9", customer_name="W" * 100)
        self.client.post("/api/transactions", json={
            "type": "expense", "cents": 99_999_999_999, "date": "2026-11-05",
            "category": "Ulaşım", "description": "Şişli–Iğdır yolculuğu " + "W" * 100})
        data, drawn = self.render_pdf("/api/reports/summary/pdf?year=2026&month=11")
        texts = [t[4] for t in drawn.texts]
        for expected in ("Mali Durum Özet Raporu", "Kasım 2026", "DÖNEM MALİ GÖSTERGELERİ", "Toplam Ödenen Gider",
                         "AYLIK GELİR / GİDER (2026)", "Ağustos", "Ulaşım", "ŞĞİ-9",
                         "GİDERLERİN KATEGORİ DAĞILIMI (Kasım 2026)", "SON İŞLEMLER (Kasım 2026)",
                         "TAHSİLAT BEKLEYEN FATURALAR", "MÜŞTERİ"):
            self.assertIn(expected, texts)
        self.assertTrue(any(t.startswith("Şişli–Iğdır yolculuğu W") and t.endswith("…") for t in texts))
        self.assertNotIn(b"Helvetica", data)
        self.assert_no_overlap(drawn)

    def test_long_invoice_pdf_continues_on_new_pages(self):
        self.login()
        items = [{"description": f"Kalem {i}", "quantity": 1, "unit_amount_cents": 10000 + i} for i in range(1, 61)]
        invoice = self.create_invoice("FTR-60", items, vat_rate=20).get_json()
        _, drawn = self.render_pdf(f"/api/reports/invoices/{invoice['id']}/pdf")
        texts = [t[4] for t in drawn.texts]
        self.assertEqual([t for t in texts if t.startswith("Kalem ")], [f"Kalem {i}" for i in range(1, 61)])
        self.assertTrue(all(t[2] >= 40 for t in drawn.texts), "Sayfanın altına taşan metin var")
        pages = max(t[0] for t in drawn.texts)
        self.assertGreater(pages, 1)
        for page in range(1, pages + 1):
            on_page = drawn.on_page(page)
            self.assertIn(f"Sayfa {page}", on_page)
            if any(t.startswith("Kalem ") for t in on_page):
                self.assertIn("AÇIKLAMA", on_page)
                self.assertIn("BİRİM FİYAT", on_page)
        self.assert_no_overlap(drawn)

    def test_invoice_totals_stay_together_for_every_length(self):
        """Kalem sayısı ne olursa olsun toplamlar tek sayfada ve altbilginin üstünde kalmalı."""
        labels = ("ARA TOPLAM:", "KDV (%20):", "GENEL TOPLAM:", "TAHSİL EDİLEN:", "KALAN BAKİYE:")
        invoice = {
            "invoice_number": "FTR-1", "customer_name": "Müşteri", "customer_email": "", "issue_date": "2026-11-01",
            "due_date": "2026-11-15", "status": "unpaid", "vat_rate": 20, "subtotal_cents": 9_999_999_999_999,
            "vat_cents": 2_000_000_000_000, "total_cents": 11_999_999_999_999, "paid_cents": 0,
            "remaining_cents": 11_999_999_999_999,
        }
        item = {"description": "Hizmet", "quantity": 100_000, "unit_amount_cents": 99_999_999}
        for count in range(1, 75):
            with self.subTest(count=count), mock.patch.object(server.canvas, "Canvas", RecordingCanvas):
                server.generate_invoice_pdf("Güneş Ticaret", invoice, [item] * count, [])
                drawn = RecordingCanvas.last
                spots = [(t[0], t[2]) for t in drawn.texts if t[4] in labels]
                self.assertEqual(len(spots), len(labels))
                self.assertEqual(len({page for page, _ in spots}), 1)
                self.assertGreater(min(y for _, y in spots), 50)
                self.assertEqual(sum(t[4] == "Hizmet" for t in drawn.texts), count)
                self.assert_no_overlap(drawn)

    def test_invoice_pdf_uses_turkish_amount_format(self):
        invoice = {
            "invoice_number": "FTR-1", "customer_name": "Müşteri", "customer_email": "", "issue_date": "2026-11-01",
            "due_date": "2026-11-15", "status": "partially_paid", "vat_rate": 20, "subtotal_cents": 246900,
            "vat_cents": 49380, "total_cents": 296280, "paid_cents": 100000, "remaining_cents": 196280,
        }
        item = {"description": "Hizmet", "quantity": 2, "unit_amount_cents": 123450}
        with mock.patch.object(server.canvas, "Canvas", RecordingCanvas):
            server.generate_invoice_pdf("Güneş Ticaret", invoice, [item], [])
        amounts = [t[4] for t in RecordingCanvas.last.texts if t[4].endswith(" TL")]
        self.assertEqual(sorted(amounts), sorted([
            "1.234,50 TL", "2.469,00 TL", "2.469,00 TL", "493,80 TL", "2.962,80 TL", "1.000,00 TL", "1.962,80 TL",
        ]))

    def test_long_descriptions_wrap_instead_of_being_cut(self):
        self.login()
        sentence = "İstanbul Beyoğlu şubesi için yıllık bakım, güncelleme ve çağrı desteği hizmeti (üçüncü dönem)"
        solid = "Ğ" * 200
        items = [{"description": text, "quantity": 100_000, "unit_amount_cents": 10_000_000}
                 for text in (sentence, solid)]
        customer = "Müşteri Ünvanı Uzun Şirketler Grubu Sanayi ve Ticaret Anonim Şirketi İstanbul Avrupa Şubesi"
        invoice = self.create_invoice("Ş" * 50, items, customer_name=customer).get_json()
        _, drawn = self.render_pdf(f"/api/reports/invoices/{invoice['id']}/pdf")
        column = [t[4] for t in drawn.texts if t[1] == 60]
        self.assertIn(sentence, " ".join(column))
        self.assertIn(solid, "".join(column))
        self.assertIn(customer, " ".join(t[4] for t in drawn.texts if t[1] == 50))
        self.assert_no_overlap(drawn)

    def test_pdf_fonts_are_bundled_with_their_license(self):
        for name in ("DejaVuSans.ttf", "DejaVuSans-Bold.ttf", "LICENSE-dejavu.txt"):
            self.assertTrue((ROOT_DIR / "vendor" / "fonts" / name).is_file(), name)

    def test_export_summary_pdf(self):
        """Aylık mali özet için gerçek binary PDF çıktısı üretilmeli."""
        self.login()
        self.client.post("/api/transactions", json={
            "type": "income", "cents": 4000000, "date": "2026-11-02",
            "category": "Hizmet geliri", "description": "Aylık Bakım Bedeli"
        })

        res = self.client.get("/api/reports/summary/pdf?year=2026&month=11")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.headers.get("Content-Type"), "application/pdf")
        self.assertIn("mali_ozet_2026_11.pdf", res.headers.get("Content-Disposition", ""))
        self.assertTrue(res.data.startswith(b"%PDF-"))

    def test_export_summary_pdf_with_invoices_and_all_sections(self):
        """Faturalı/gecikmiş verilerle özet PDF'i hatasız üretilmeli (regresyon)."""
        self.login()
        cust = self.client.post("/api/customers", json={"name": "Ege Tasarım Stüdyosu"}).get_json()
        self.client.post("/api/invoices", json={
            "customer_id": cust["id"], "invoice_number": "FTR-OZET-1",
            "issue_date": "2026-01-05", "due_date": "2026-01-20",
            "items": [{"description": "Tasarım", "quantity": 2, "unit_amount_cents": 150000}],
        })
        self.client.post("/api/transactions", json={
            "type": "expense", "cents": 250000, "date": "2026-11-05",
            "category": "Kira", "description": "Ofis kirası"
        })
        for month in (1, 11):
            res = self.client.get(f"/api/reports/summary/pdf?year=2026&month={month}")
            self.assertEqual(res.status_code, 200)
            self.assertTrue(res.data.startswith(b"%PDF-"))

    def test_export_summary_pdf_empty_period_and_bad_params(self):
        self.login()
        self.assertEqual(self.client.get("/api/reports/summary/pdf?year=2024&month=2").status_code, 200)
        self.assertEqual(self.client.get("/api/reports/summary/pdf?year=1800&month=2").status_code, 400)
        self.assertEqual(self.client.get("/api/reports/summary/pdf?year=2026&month=13").status_code, 400)

    def test_fmt_tl_turkish_format(self):
        self.assertEqual(server.fmt_tl(123456789), "1.234.567,89 TL")
        self.assertEqual(server.fmt_tl(-5000), "-50,00 TL")
        self.assertEqual(server.fmt_tl(0), "0,00 TL")


if __name__ == "__main__":
    unittest.main()
