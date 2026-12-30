"""Arayüz (app.js / index.html) ile backend API'sinin birbirine bağlı olduğunu doğrular."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_JS = (ROOT / "app.js").read_text(encoding="utf-8")
INDEX_HTML = (ROOT / "index.html").read_text(encoding="utf-8")
LOGIN_HTML = (ROOT / "login.html").read_text(encoding="utf-8")
LOGIN_JS = (ROOT / "login.js").read_text(encoding="utf-8")
STYLES_CSS = (ROOT / "styles.css").read_text(encoding="utf-8")


class FrontendWiringTests(unittest.TestCase):
    def test_every_element_id_used_by_app_js_exists_in_index_html(self):
        used = set(re.findall(r'\$\("([A-Za-z0-9_-]+)"\)', APP_JS))
        defined = set(re.findall(r'\bid="([A-Za-z0-9_-]+)"', INDEX_HTML))
        self.assertEqual(sorted(used - defined), [])

    def test_invoice_management_endpoints_are_reachable_from_the_ui(self):
        expected = {
            "fatura düzenleme (PUT)": r'/api/invoices/\$\{editing\}`,\{method:"PUT"',
            "fatura iptali": r"/api/invoices/\$\{invoice\.id\}/cancel",
            "fatura silme": r'/api/invoices/\$\{invoice\.id\}`,\{method:"DELETE"',
            "fatura PDF": r"/api/reports/invoices/\$\{invoice\.id\}/pdf",
            "fatura CSV": r"/api/reports/invoices/export",
            "işlem CSV": r"/api/reports/transactions/export",
            "özet PDF": r"/api/reports/summary/pdf",
        }
        for label, pattern in expected.items():
            with self.subTest(label):
                self.assertRegex(APP_JS, pattern)

    def test_new_invoice_buttons_do_not_pass_click_event_as_invoice(self):
        self.assertIn('addEventListener("click",()=>openInvoiceDialog())', APP_JS)
        self.assertNotIn('addEventListener("click",openInvoiceDialog)', APP_JS)

    def test_dashboard_invoice_button_navigates_to_invoices(self):
        self.assertIn('$("quick-invoice").addEventListener("click",()=>{location.hash="invoices";})', APP_JS)

    def test_dashboard_charts_use_chartjs(self):
        for canvas_id in ("monthly-chart", "net-chart", "category-chart"):
            with self.subTest(canvas_id):
                self.assertRegex(INDEX_HTML, rf'<canvas id="{canvas_id}"')
                self.assertIn(f'"{canvas_id}"', APP_JS)
        self.assertNotIn("<svg id=", INDEX_HTML)
        self.assertEqual(len(re.findall(r"new Chart\(", APP_JS)), 1)
        for chart_type in ("bar", "line", "doughnut"):
            self.assertIn(f'type:"{chart_type}"', APP_JS)

    def test_chartjs_is_loaded_before_app_js(self):
        library = INDEX_HTML.index('src="/vendor/chart.umd.js"')
        script = INDEX_HTML.index('src="app.js"')
        self.assertLess(library, script)
        self.assertTrue((ROOT / "vendor" / "chart.umd.js").is_file())
        self.assertTrue((ROOT / "vendor" / "LICENSE-chartjs.md").is_file())


    def test_payment_changes_refresh_the_transactions_list(self):
        refresh = 'if(currentRoute==="transactions")refreshRecords();'
        add_flow = APP_JS[APP_JS.index('$("invoice-payment-form").addEventListener("submit"'):]
        add_flow = add_flow[:add_flow.index("\n});")]
        delete_flow = APP_JS[APP_JS.index("async function deleteInvoicePayment("):]
        delete_flow = delete_flow[:delete_flow.index("\n}")]
        for label, source in (("ekleme", add_flow), ("silme", delete_flow)):
            with self.subTest(label):
                self.assertIn(refresh, source)


    def test_invoice_list_and_csv_share_the_server_side_filters(self):
        fields = re.search(r"const invoiceFilters = \{(.+?)\};", APP_JS).group(1)
        self.assertEqual(re.findall(r"(\w+):", fields), ["q", "customer_id", "status", "due_from", "due_to"])
        for element_id in re.findall(r'"([\w-]+)"', fields):
            with self.subTest(element_id):
                self.assertRegex(INDEX_HTML, rf'<label[^>]*>[^<]+<(input|select) id="{element_id}"')
        self.assertIn("query=invoiceQuery()", APP_JS)
        self.assertIn("api(`/api/invoices${query}`,{signal:request.signal})", APP_JS)
        self.assertIn("`/api/reports/invoices/export${invoiceQuery()}`", APP_JS)
        self.assertNotIn("invoices.filter(", APP_JS)

    def test_new_invoice_request_aborts_the_previous_one(self):
        source = APP_JS[APP_JS.index("async function loadInvoices("):]
        source = source[:source.index("\n}")]
        self.assertIn("invoiceRequest?.abort();", source)
        self.assertEqual(source.count("if(request.signal.aborted)return;"), 2)
        self.assertRegex(INDEX_HTML, r'<p id="invoice-filter-status" class="sr-only" role="status">')

    def test_customer_changes_refresh_the_invoice_customer_filter(self):
        # customers yalnızca setCustomers içinde değişir; seçenekler de orada yenilenir.
        self.assertEqual(len(re.findall(r"\bcustomers\s*=(?!=)", APP_JS)), 2)
        source = APP_JS[APP_JS.index("function setCustomers(list)"):]
        self.assertIn("customers=list;", source)
        self.assertIn("new Option(customer.name,String(customer.id))", source[:source.index("\n}")])


    def test_new_dashboard_request_aborts_the_previous_one(self):
        source = APP_JS[APP_JS.index("async function loadDashboard()"):]
        source = source[:source.index("\n}")]
        self.assertIn("dashboardRequest?.abort();dashboardRequest=request;", source)
        self.assertIn("{signal:request.signal}", source)
        self.assertIn("if(request.signal.aborted)return;", source)


    def test_add_customer_link_closes_the_invoice_dialog(self):
        self.assertIn('id="invoice-add-customer"', INDEX_HTML)
        source = APP_JS[APP_JS.index('$("invoice-add-customer").addEventListener("click"'):]
        source = source[:source.index("\n});")]
        self.assertLess(source.index('$("invoice-dialog").close()'), source.index("openCustomerDialog()"))


    def test_legacy_records_are_imported_only_after_confirmation(self):
        source = APP_JS[APP_JS.index("async function offerLegacyImport()"):]
        source = source[:source.index("\n}")]
        asked = source.index("if (!confirm(")
        self.assertIn("${legacy.length} kayıt", source[asked:])
        self.assertLess(asked, source.index("/api/transactions/import"))
        self.assertLess(asked, source.index("localStorage.removeItem(storageKey)"))
        self.assertIn("sessionStorage.setItem(importDeclinedKey", source)
        self.assertEqual(APP_JS.count("/api/transactions/import"), 1)
        self.assertEqual(APP_JS.count("localStorage.removeItem(storageKey)"), 1)


    def test_dates_follow_turkey_time(self):
        self.assertIn('const timeZone = "Europe/Istanbul";', APP_JS)
        self.assertIn("formatTimestamp(customer.created_at)", APP_JS)
        self.assertNotIn("created_at?.slice", APP_JS)
        # "Bugün" yalnızca today() ile alınır; tarayıcının saat dilimine göre gün/ay/yıl okunmaz.
        self.assertNotRegex(APP_JS, r"\.get(FullYear|Month|Date)\(\)")


    def test_toast_moves_into_the_open_dialog_and_is_announced(self):
        self.assertIn('topLayer().append($("toast"))', APP_JS)
        self.assertIn('region.setAttribute("role", "status")', APP_JS)
        self.assertIn('attributeFilter: ["open"]', APP_JS)
        # Görünen kutu taşındığı için duyuruyu ayrı alan yapar; metin iki kez okunmamalı.
        self.assertRegex(INDEX_HTML, r'<div id="toast" aria-hidden="true" hidden>')


    def test_monthly_charts_have_a_text_table(self):
        for key in ("monthly-chart", "net-chart"):
            with self.subTest(key):
                self.assertRegex(INDEX_HTML, rf'<canvas id="{key}"[^>]*aria-describedby="{key}-data-summary"')
                self.assertRegex(INDEX_HTML, rf'<details class="chart-data" id="{key}-data"><summary id="{key}-data-summary">')
                self.assertIn(f'fill("{key}-rows"', APP_JS)
        self.assertIn("renderChartTables(series,period.year);", APP_JS)


    def test_failed_dashboard_request_hides_stale_data_and_offers_retry(self):
        source = APP_JS[APP_JS.index("async function loadDashboard()"):]
        source = source[:source.index("\n}")]
        failure = source[source.index("}catch(error){"):]
        self.assertLess(failure.index("if(request.signal.aborted)return;"), failure.index('$("dashboard-content").hidden=true;'))
        self.assertIn('$("dashboard-retry").hidden=false;', failure)
        # İçerik, grafikler çizilmeden önce görünür olmalı; gizli alanda çizilen grafik sıfır boyutlu kalır.
        self.assertLess(source.index('$("dashboard-content").hidden=false;'), source.index("drawDashboardCharts();"))
        content = INDEX_HTML[INDEX_HTML.index('id="dashboard-content"'):INDEX_HTML.index('id="view-transactions"')]
        for element_id in ("dashboard-income", "monthly-chart", "monthly-chart-data", "net-chart-data", "dashboard-recent-rows"):
            self.assertIn(f'id="{element_id}"', content)


    def test_overdue_label_is_separate_from_the_due_date(self):
        self.assertIn('due.append(dueLabel," ",late);', APP_JS)
        self.assertIn('invoice.is_overdue?", gecikmiş":""', APP_JS)
        self.assertRegex(STYLES_CSS, r"\.overdue-date-cell small \{\s*display: block;")


    def test_chart_grid_has_no_half_empty_row(self):
        grid = INDEX_HTML[INDEX_HTML.index('class="dashboard-chart-grid"'):INDEX_HTML.index('class="dashboard-widget-grid"')]
        panels = re.findall(r'<article class="(chart-panel[^"]*)"', grid)
        self.assertEqual(panels, ["chart-panel chart-panel-wide", "chart-panel", "chart-panel"])


    def test_pages_declare_the_favicon(self):
        for page in ("index.html", "login.html"):
            with self.subTest(page):
                self.assertIn('<link rel="icon" href="/favicon.svg"', (ROOT / page).read_text(encoding="utf-8"))


    def test_invoice_tables_become_cards_without_losing_table_roles(self):
        self.assertIn('prepareCardTable($("invoice-rows").closest("table"));', APP_JS)
        self.assertIn("table.append(tbody);prepareCardTable(table);", APP_JS)
        helper = APP_JS[APP_JS.index("function prepareCardTable(table)"):]
        helper = helper[:helper.index("\n}")]
        for role in ("table", "rowgroup", "row", "columnheader", "cell"):
            with self.subTest(role):
                self.assertIn(f'"{role}"', helper)
        self.assertIn(".card-table td::before", STYLES_CSS)


    def test_transaction_and_customer_tables_become_cards_on_narrow_screens(self):
        for rows, function in (("rows", "function render()"), ("rows", "async function loadRecords()"), ("customer-rows", "function renderCustomers()")):
            with self.subTest(function):
                body = APP_JS[APP_JS.index(function):]
                self.assertIn(f'prepareCardTable($("{rows}").closest("table"));', body[:body.index("\n}")])
        mobile = STYLES_CSS[STYLES_CSS.index("/* Dar ekranda fatura, işlem ve müşteri tabloları"):]
        for table in ("transaction-table", "customer-table"):
            with self.subTest(table):
                self.assertIn(f'<table class="{table}">', INDEX_HTML)
                self.assertIn(f".{table}.card-table tbody tr {{", mobile)
        self.assertEqual(STYLES_CSS.count("min-width: 760px"), 1)
        self.assertRegex(STYLES_CSS, r"\.table-wrap \{\s*position: relative;")

    def test_payment_date_is_limited_like_the_api(self):
        self.assertIn("paymentDate.min=invoice.issue_date; paymentDate.max=today();", APP_JS)
        self.assertIn("if(paymentDate<activePaymentInvoice.issue_date)", APP_JS)

    def test_password_dialog_uses_password_manager_fields(self):
        dialog = INDEX_HTML[INDEX_HTML.index('<dialog id="password-dialog"'):]
        dialog = dialog[:dialog.index("</dialog>")]
        self.assertRegex(dialog, r'<input id="password-username" type="text" autocomplete="username" readonly hidden>')
        for field, autocomplete in (("current", "current-password"), ("new", "new-password"), ("repeat", "new-password")):
            with self.subTest(field):
                self.assertRegex(dialog, rf'<input id="password-{field}" type="password" autocomplete="{autocomplete}"')
        self.assertRegex(dialog, r'<p id="password-form-error"[^>]*role="alert"')
        # Alanların adı yoktur; form yanlışlıkla gönderilse bile şifre URL'ye yazılamaz.
        self.assertNotIn(" name=", dialog)
        topbar = INDEX_HTML[INDEX_HTML.index('<div class="topbar-actions">'):INDEX_HTML.index("</header>")]
        self.assertRegex(topbar, r'id="password-button" aria-label="Hesap güvenliği"')

    def test_password_change_matches_the_api_contract(self):
        source = APP_JS[APP_JS.index('$("password-form").addEventListener("submit"'):]
        source = source[:source.index("\n});")]
        self.assertIn('api("/api/auth/password",{method:"POST",body:JSON.stringify({current_password:current,new_password:next})})', source)
        self.assertLess(source.index("if(button.disabled)return;"), source.index("/api/auth/password"))
        self.assertLess(source.index("button.disabled=true;"), source.index("/api/auth/password"))
        self.assertIn('failure.status===403?"password-current"', source)
        self.assertIn("{ status: response.status }", APP_JS)

    def test_password_fields_are_cleared_whenever_the_dialog_closes(self):
        source = APP_JS[APP_JS.index('$("password-dialog").addEventListener("close"'):]
        source = source[:source.index("\n});")]
        for step in ('$("password-form").reset();', "setPasswordVisible(toggle,false)", '$("password-button").focus();'):
            with self.subTest(step):
                self.assertIn(step, source)
        section = APP_JS[APP_JS.index("// Şifre değiştirme."):]
        self.assertNotRegex(section, r"localStorage|sessionStorage|console\.")

    def test_every_element_id_used_by_login_js_exists_in_login_html(self):
        used = set(re.findall(r"\$\('([A-Za-z0-9_-]+)'\)", LOGIN_JS))
        defined = set(re.findall(r'\bid="([A-Za-z0-9_-]+)"', LOGIN_HTML))
        self.assertTrue(used)
        self.assertEqual(sorted(used - defined), [])

    def test_recovery_screens_match_the_api_contract(self):
        self.assertIn("url:'/api/auth/recover'", LOGIN_JS)
        self.assertIn("body.recovery_code=recoveryCode.value;body.new_password=password.value;", LOGIN_JS)
        self.assertIn("if(data.recovery_code)showCode(", LOGIN_JS)
        self.assertIn('api("/api/auth/recovery-code",{method:"POST",body:JSON.stringify({current_password:current})})', APP_JS)
        self.assertIn("me.has_recovery_code!==false", APP_JS)
        self.assertRegex(LOGIN_HTML, r'<input id="recovery-code" type="text" autocomplete="off"[^>]* disabled>')
        # Hata metinleri sunucudan gelir (ör. demo hesabı için farklı bir 403); istemcide sabitlenmez.
        for source in (LOGIN_JS, APP_JS):
            self.assertNotIn("kurtarma kodu hatalı", source)
            self.assertNotIn("Mevcut şifre hatalı", source)

    def test_recovery_code_is_kept_until_the_user_confirms_and_then_removed(self):
        for html, prefix in ((LOGIN_HTML, "code"), (INDEX_HTML, "recovery-code")):
            with self.subTest(prefix):
                self.assertRegex(html, rf'<input class="code-value" id="{prefix}-value" type="text" readonly autocomplete="off"')
                self.assertRegex(html, rf'<button[^>]* id="{"code-continue" if prefix == "code" else "recovery-code-done"}"[^>]* disabled>')
        for source, start, clear in (
            (LOGIN_JS, "$('code-continue').addEventListener", "codeValue.value='';"),
            (APP_JS, '$("recovery-code-done").addEventListener', '$("recovery-code-value").value="";'),
        ):
            with self.subTest(start):
                self.assertRegex(source, r"addEventListener\(['\"]beforeunload['\"],warnBeforeLeaving\)")
                self.assertIn(clear, source[source.index(start):])
        close = APP_JS[APP_JS.index('$("recovery-dialog").addEventListener("cancel"'):]
        close = close[:close.index("\n});")]
        self.assertIn("event.preventDefault();", close)
        self.assertIn('if(!$("recovery-dialog").open)$("recovery-dialog").showModal();', close)

    def test_recovery_code_is_never_stored_or_logged(self):
        section = APP_JS[APP_JS.index("// Kurtarma kodu."):]
        self.assertNotRegex(section, r"localStorage|sessionStorage|console\.")
        self.assertNotRegex(LOGIN_JS, r"localStorage\.setItem|sessionStorage|console\.")


if __name__ == "__main__":
    unittest.main()
