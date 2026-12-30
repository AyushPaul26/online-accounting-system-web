"""Tarayıcı testlerinin ortak altyapısı: yalıtılmış sunucu, tarayıcı ve sayfa yardımcıları.

Uygulama depo klasöründen değil, geçici klasördeki bir kopyasından yüklenir. ``server.py`` import edilirken
yanındaki ``database/hesap.db`` dosyasını günceller, ``.env`` dosyasını okur ve ``.secret_key`` yazar; kopyada bu
dosyalar bulunmadığı için geliştiricinin gerçek veritabanına ve ayarlarına dokunulmaz.

Ortam değişkenleri:
  E2E_BROWSER_CHANNEL  Kurulu bir tarayıcıyı kullanır (ör. ``msedge``). Boşsa Playwright Chromium'u.
  E2E_ARTIFACTS        Düşen testlerin ekran görüntüsü ve izi bu klasöre yazılır. Boşsa kayıt tutulmaz.
"""

from contextlib import closing
from datetime import datetime
import logging
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest import mock

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

REPO = Path(__file__).resolve().parent.parent
# Sunucu ve tarayıcı bu ana sabitlenir. UTC'de hâlâ 14 Mart olduğu için UTC tarihi kullanan kod testte yakalanır.
NOW = datetime.fromisoformat("2026-03-15T01:30:00+03:00")
TODAY, TODAY_TEXT = "2026-03-15", "15.03.2026"
USERNAME, PASSWORD = "ayse", "ilk_sifre_123"
INCOME_CATEGORY, OTHER_INCOME_CATEGORY = "Hizmet geliri", "Ürün satışı"
PAGES = {
    "dashboard": "Özet Paneli",
    "transactions": "Gelir-Giderler",
    "invoices": "Faturalar",
    "customers": "Müşteriler",
    "reports": "Raporlar",
    "settings": "İşletme Ayarları",
}


def load_server():
    """Import ``server`` from a throwaway copy that has no database, key or .env file."""
    folder = tempfile.TemporaryDirectory(prefix="hesap-e2e-app-", ignore_cleanup_errors=True)
    copy = Path(folder.name).resolve()
    for name in ("database", "hesap"):
        (copy / name).mkdir()
    for pattern in ("*.py", "*.html", "*.js", "*.css", "*.svg", "*.jpg", "database/*.py", "database/*.sql",
                    "hesap/*.py"):
        for source in REPO.glob(pattern):
            shutil.copy2(source, copy / source.relative_to(REPO))
    shutil.copytree(REPO / "vendor", copy / "vendor")
    for name in [name for name in os.environ if name.startswith("HESAP_")]:
        del os.environ[name]
    sys.path.insert(0, str(copy))
    import server
    if server.ROOT != copy:
        raise RuntimeError(f"server.py kopyadan yüklenmedi: {server.ROOT}")
    server.today_local = NOW.date
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    return folder, server


_app_folder, server = load_server()


class BrowserTestCase(unittest.TestCase):
    """Her test: boş veritabanı, boş portta kendi sunucusu ve yeni bir tarayıcı oturumu."""

    viewport = {"width": 1280, "height": 900}

    @classmethod
    def setUpClass(cls):
        playwright = sync_playwright().start()
        cls.addClassCleanup(playwright.stop)
        cls.browser = playwright.chromium.launch(channel=os.environ.get("E2E_BROWSER_CHANNEL") or None)
        cls.addClassCleanup(cls.browser.close)

    def run(self, result=None):
        # Testin düştüğü, tearDown bittikten sonra kesinleşir; ekran kaydı da bu yüzden burada alınır.
        result = self.defaultTestResult() if result is None else result
        self.context = None
        problems = len(result.failures) + len(result.errors)
        try:
            return super().run(result)
        finally:
            if self.context is not None:
                failed = len(result.failures) + len(result.errors) > problems
                self.close_browser_session(failed)

    def setUp(self):
        self.start_server()
        self.context = self.browser.new_context(
            base_url=self.base_url, viewport=self.viewport, locale="tr-TR", timezone_id="Europe/Istanbul")
        self.context.clock.install(time=NOW)
        if os.environ.get("E2E_ARTIFACTS"):
            self.context.tracing.start(screenshots=True, snapshots=True)
        self.problems, self.expected_problems = [], []
        self.page = self.context.new_page()
        self.page.on("console", self.record_console)
        self.page.on("pageerror", lambda error: self.problems.append(f"JavaScript hatası: {error}"))

    def tearDown(self):
        """Beklenmeyen her konsol hatası (CSP ihlali dahil) testi düşürür; beklenen de gerçekten görülmelidir."""
        self.page.evaluate("0")  # yoldaki konsol olayları da işlensin
        unexpected = list(self.problems)
        for expected in self.expected_problems:
            match = next((text for text in unexpected if expected in text), None)
            self.assertIsNotNone(match, f"Beklenen konsol hatası görülmedi: {expected}\n{self.problems}")
            unexpected.remove(match)
        self.assertEqual(unexpected, [], "Beklenmeyen konsol hatası")

    # --- Altyapı ---

    def start_server(self):
        folder = tempfile.TemporaryDirectory(prefix="hesap-e2e-db-", ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        patcher = mock.patch.object(server, "DB_PATH", Path(folder.name) / "hesap.db")
        patcher.start()
        self.addCleanup(patcher.stop)
        with closing(sqlite3.connect(server.DB_PATH)) as connection:
            connection.executescript((server.ROOT / "database" / "schema.sql").read_text(encoding="utf-8"))
        server.clear_rate_limits()
        http = make_server("127.0.0.1", 0, server.app, threaded=True)
        self.base_url = f"http://127.0.0.1:{http.server_port}"
        thread = threading.Thread(target=http.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        self.addCleanup(http.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(http.shutdown)

    def record_console(self, message):
        if message.type == "error":
            self.problems.append(message.text)

    def expect_console_error(self, text):
        """Bu testin bilerek yol açtığı tek bir konsol hatası (ör. hatalı girişteki 401)."""
        self.expected_problems.append(text)

    def close_browser_session(self, failed):
        folder = os.environ.get("E2E_ARTIFACTS")
        try:
            if folder and failed:
                target = Path(folder) / re.sub(r"[^\w.-]", "_", self.id())
                target.parent.mkdir(parents=True, exist_ok=True)
                self.page.screenshot(path=f"{target}.png", full_page=True)
                self.context.tracing.stop(path=f"{target}.zip")
        except Exception as error:  # kayıt alınamaması asıl hatayı gizlemesin
            print(f"Ekran kaydı alınamadı: {error}", file=sys.stderr)
        finally:
            self.context.close()

    # --- Veri hazırlığı (arayüzden geçmez; test yalnızca kendi akışını dener) ---

    def post(self, path, **data):
        response = self.context.request.post(path, data=data)
        self.assertTrue(response.ok, f"{path}: {response.status} {response.text()}")
        return response.json()

    def register(self, username=USERNAME, password=PASSWORD):
        """Hesap açar; tarayıcı bu hesapla oturum açmış olur. Kurtarma kodunu döner."""
        return self.post("/api/auth/register", username=username, password=password)["recovery_code"]

    def add_customer(self, name="Örnek Ltd."):
        return self.post("/api/customers", name=name, email="", phone="")

    def add_invoice(self, customer, number=None, cents=100_000, vat_rate=20, due_date=TODAY, items=None):
        """Tek kalemli fatura; birden çok kalem için ``items`` verilir.

        ``number`` verilirse fatura, numarasını kullanıcının yazdığı eski bir fatura gibi olur.
        """
        items = items or [{"description": "Danışmanlık", "quantity_milli": 1000, "unit_amount_cents": cents, "vat_rate": vat_rate}]
        invoice = self.post(
            "/api/invoices", customer_id=customer["id"], issue_date=TODAY, due_date=due_date, items=items)
        if number:
            with closing(sqlite3.connect(server.DB_PATH)) as connection:
                connection.execute("UPDATE invoices SET invoice_number = ? WHERE id = ?", (number, invoice["id"]))
                connection.commit()
            invoice["invoice_number"] = number
        return invoice

    def add_transaction(self, description="Web tasarım", cents=125_050, category=INCOME_CATEGORY, kind="income"):
        return self.post(
            "/api/transactions", type=kind, cents=cents, date=TODAY, category=category, description=description)

    def add_transactions(self, count, name="Kayıt", kind="income"):
        """Tek istekle ``count`` kayıt; adları sıra numaralıdır ve listede en büyük numara üsttedir. Yalnızca boş hesapta."""
        category = {"income": INCOME_CATEGORY, "expense": "Kira"}[kind]
        records = [{"type": kind, "cents": number * 100, "date": TODAY, "category": category,
                    "description": f"{name} {number:03}"} for number in range(1, count + 1)]
        response = self.context.request.post("/api/transactions/import", data=records)
        self.assertTrue(response.ok, response.text())

    # --- Arayüz yardımcıları: liste veya form değişirse seçiciler yalnızca burada güncellenir ---

    def open_page(self, route):
        self.page.goto(f"/#{route}")
        self.expect_page(route)

    def expect_page(self, route):
        """Sayfa açılmış, oturum bilgisi gelmiş olmalı. Liste satırları ayrıca ``row`` ile beklenir."""
        expect(self.page.locator("#page-title")).to_have_text(PAGES[route])
        expect(self.page.locator(f"#view-{route}")).to_be_visible()
        expect(self.page.locator("#business-name")).not_to_have_text("Yükleniyor…")
        if route == "dashboard":
            expect(self.page.locator("#dashboard-error")).to_be_hidden()
            expect(self.page.locator("#dashboard-content")).to_be_visible()

    def row(self, route, text):
        """Listede ``text`` geçen satır."""
        rows = {"transactions": "#rows", "invoices": "#invoice-rows", "customers": "#customer-rows"}[route]
        return self.page.locator(f"{rows} tr").filter(has_text=text)

    def row_button(self, row, label):
        """Satırdaki düğme; erişilebilir adlar kayıt metnini de içerdiği için görünen yazısıyla bulunur."""
        return row.locator("button").filter(has_text=re.compile(rf"^{re.escape(label)}$"))

    def invoice_filter(self, label):
        """Fatura listesinin üstündeki arama veya filtre alanı."""
        return self.page.get_by_role("search", name="Fatura filtreleri").get_by_label(label)

    def expect_invoices(self, *numbers):
        """Listede sırasıyla yalnızca bu faturalar olmalı (en yeni üstte)."""
        expect(self.page.locator("#invoice-rows .invoice-number-cell")).to_have_text(list(numbers))
        expect(self.page.locator("#invoice-count")).to_have_text(str(len(numbers)))
        expect(self.page.locator("#invoice-table-wrap")).to_be_visible(visible=bool(numbers))

    def expect_page_info(self, route, text):
        """Listenin altındaki kayıt aralığı, ör. ``51–100 / 120 kayıt``."""
        prefix = {"transactions": "", "invoices": "invoice-", "customers": "customer-"}[route]
        expect(self.page.locator(f"#{prefix}record-info")).to_have_text(text)

    def turn_page(self, label):
        self.page.get_by_role("button", name=label, exact=True).click()

    def expect_toast(self, text):
        expect(self.page.locator("#toast")).to_have_text(text)

    def click_and_confirm(self, button, question):
        """Tarayıcının onay penceresini açan düğmeye basar, soruyu denetler ve onaylar."""
        messages = []

        def accept(dialog):
            messages.append(dialog.message)
            dialog.accept()

        self.page.once("dialog", accept)
        button.click()
        self.assertEqual(len(messages), 1, "Onay penceresi açılmadı")
        self.assertIn(question, messages[0])

    def fill_transaction(self, description, amount, category=INCOME_CATEGORY, kind="income"):
        form = self.page.locator("#transaction-form")
        form.get_by_label("İşlem türü").select_option(kind)
        form.get_by_label("Tutar (TL)").fill(amount)
        form.get_by_label("Kategori").select_option(label=category)
        form.get_by_label("Açıklama").fill(description)
        form.get_by_role("button", name="İşlemi kaydet").click()

    def log_in(self, password, username=USERNAME):
        self.page.get_by_label("Kullanıcı adı").fill(username)
        self.page.get_by_label("Şifre", exact=True).fill(password)
        self.page.get_by_role("button", name="Giriş yap", exact=True).click()

    def log_out(self):
        self.page.get_by_role("button", name="Çıkış yap").click()
        expect(self.page.locator("#auth-title")).to_have_text("Hesabınıza giriş yapın")
