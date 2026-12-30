"use strict";
const categories = { income: ["Hizmet geliri", "Ürün satışı", "Diğer gelirler"], expense: ["Kira", "Faturalar", "Ulaşım", "Ekipman", "Personel", "Diğer giderler"] };
const storageKey = "hesap.transactions.v1";
const importDeclinedKey = "hesap.import-declined";
const reminderClosedKey = "hesap.recovery-reminder-closed";
const monthNames=["Ocak","Şubat","Mart","Nisan","Mayıs","Haziran","Temmuz","Ağustos","Eylül","Ekim","Kasım","Aralık"];
const $ = (id) => document.getElementById(id);
const currency = (cents) => new Intl.NumberFormat("tr-TR", { style: "currency", currency: "TRY" }).format(cents / 100);
const timeZone = "Europe/Istanbul";
const today = () => new Intl.DateTimeFormat("sv-SE", { timeZone, year: "numeric", month: "2-digit", day: "2-digit" }).format(new Date()); // sv-SE: YYYY-AA-GG
const validDate = (value) => typeof value === "string" && /^\d{4}-\d{2}-\d{2}$/.test(value) && !Number.isNaN(Date.parse(value)) && new Date(value).toISOString().slice(0,10) === value;
let records = [], customers = [], customersLoaded = false, editingId = null, editingCustomerId = null, deletingCustomer = null, activePaymentInvoice = null, editingInvoiceId = null, lastDashboard = null, toastTimer, announceTimer, currentRoute = null, dashboardRequest = null, invoiceRequest = null, invoiceFilterTimer = null;
const invoiceFilters = { q:"invoice-search", customer_id:"invoice-customer-filter", status:"invoice-status-filter", due_from:"invoice-due-from", due_to:"invoice-due-to" }; // API parametresi: alan
const themeButton = $("theme-toggle");
$("logout-button").addEventListener("click", async () => {
 const button = $("logout-button"); button.disabled = true;
 try { await api("/api/auth/logout", { method: "POST" }); sessionStorage.removeItem(reminderClosedKey); location.href = "/giris"; }
 catch (error) { button.disabled = false; notify(error.message); }
});
function setTheme(theme) {
 document.documentElement.dataset.theme = theme;
 if (lastDashboard && currentRoute === "dashboard") drawDashboardCharts();
 const dark = theme === "dark";
 themeButton.querySelector("span").textContent = dark ? "☀️" : "🌙";
 themeButton.setAttribute("aria-label", dark ? "Açık temaya geç" : "Koyu temaya geç");
 themeButton.title = dark ? "Açık temaya geç" : "Koyu temaya geç";
}
setTheme(localStorage.getItem("hesap.theme") === "dark" ? "dark" : "light");
themeButton.addEventListener("click", () => {
 const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
 localStorage.setItem("hesap.theme", next); setTheme(next);
});

async function api(path, options = {}) {
 const response = await fetch(path, { ...options, headers: { "Content-Type": "application/json", ...(options.headers || {}) } }).catch(error => { throw error.name === "AbortError" ? error : new Error("Sunucuya ulaşılamadı."); });
 if (response.status === 401) { location.href = "/giris"; throw new Error("Oturum süreniz doldu."); }
 if (!response.ok) { const result = await response.json().catch(() => ({})); throw Object.assign(new Error(result.error || "Sunucu isteği tamamlanamadı."), { status: response.status }); }
 return response.status === 204 ? null : response.json();
}
// showModal() ile açılan pencere üst katmandadır ve dışındaki her şeyi etkisiz kılar. Bu yüzden bildirim en üstteki
// açık pencereye taşınır; ekran okuyucu metni ise sayfada ve her pencerede hazır duran duyuru alanlarına yazılır.
const dialogs = [...document.querySelectorAll("dialog")], openDialogs = [];
const topLayer = () => openDialogs.at(-1) || document.body;
for (const host of [document.body, ...dialogs]) { const region = document.createElement("div"); region.className = "sr-only announcer"; region.setAttribute("role", "status"); host.append(region); }
const dialogObserver = new MutationObserver(changes => {
 for (const { target } of changes) { const index = openDialogs.indexOf(target); if (index >= 0) openDialogs.splice(index, 1); if (target.open) openDialogs.push(target); }
 topLayer().append($("toast"));
});
for (const dialog of dialogs) dialogObserver.observe(dialog, { attributes: true, attributeFilter: ["open"] });
const clearAnnouncements = () => document.querySelectorAll(".announcer").forEach(region => region.textContent = "");
function notify(message) {
 clearTimeout(toastTimer); clearTimeout(announceTimer); clearAnnouncements(); $("toast").textContent = message; $("toast").hidden = false;
 toastTimer = setTimeout(() => { $("toast").hidden = true; clearAnnouncements(); }, 4500);
 announceTimer = setTimeout(() => topLayer().querySelector(":scope > .announcer").textContent = message, 150);
}
function setCategories(selected) { $("category").replaceChildren(...categories[$("type").value].map(name => new Option(name, name))); if (selected) $("category").value = selected; }
function openForm(record) { $("transaction-form").reset(); editingId = record?.id || null; $("dialog-title").textContent = record ? "İşlemi düzenle" : "Yeni işlem ekle"; $("type").value = record?.type || "income"; setCategories(record?.category); $("amount").value = record ? (record.cents / 100).toFixed(2) : ""; $("date").value = record?.date || today(); $("description").value = record?.description || ""; $("form-error").textContent = ""; $("transaction-dialog").showModal(); }
function cell(text, className) { const td = document.createElement("td"); td.textContent = text; if (className) td.className = className; return td; }
// Dar ekranda satırlar CSS ile karta dönüşür; display değişince tablo anlamı kaybolmasın diye roller açıkça yazılır.
function prepareCardTable(table) {
 const labels = [...table.querySelectorAll("thead th")].map(th => th.textContent);
 for (const [selector, role] of [["thead,tbody", "rowgroup"], ["tr", "row"], ["th", "columnheader"], ["td", "cell"]]) table.querySelectorAll(selector).forEach(element => element.setAttribute("role", role));
 table.setAttribute("role", "table"); table.classList.add("card-table");
 for (const row of table.tBodies[0].rows) [...row.cells].forEach((td, index) => td.setAttribute("data-label", labels[index]));
}
function render() {
 const query = $("search").value.trim().toLocaleLowerCase("tr-TR"), type = $("type-filter").value, month = $("month-filter").value;
 const visible = records.filter(r => (!type || r.type === type) && (!month || r.date.startsWith(month)) && `${r.description} ${r.category}`.toLocaleLowerCase("tr-TR").includes(query)).sort((a,b) => b.date.localeCompare(a.date));
 $("count").textContent = visible.length; $("record-info").textContent = `${visible.length} kayıt görüntüleniyor`; $("rows").replaceChildren();
 for (const record of visible) {
  const tr = document.createElement("tr"), isIncome = record.type === "income";
  tr.append(cell(record.description),cell(record.category),cell(new Intl.DateTimeFormat("tr-TR").format(new Date(`${record.date}T12:00:00`))));
  const typeCell = cell(""), pill = document.createElement("span"); pill.className = `type-pill ${isIncome ? "income" : "expense"}`; pill.textContent = isIncome ? "↗ Gelir" : "↘ Gider"; typeCell.append(pill);
  tr.append(typeCell,cell(`${isIncome ? "+" : "−"}${currency(record.cents)}`,"amount-cell"));
  const actions = cell("");
  for (const [label,action] of (record.invoice_id ? [["Faturayı aç",()=>openInvoiceDetail(record.invoice_id)]] : [["Düzenle",()=>openForm(record)],["Sil",async()=>{ if (!confirm(`“${record.description}” kaydı silinsin mi?`)) return; try { await api(`/api/transactions/${record.id}`,{method:"DELETE"}); records=records.filter(r=>r.id!==record.id); render(); notify("İşlem silindi."); } catch(error) { notify(error.message); } }]]) ) {
   const button=document.createElement("button"); button.textContent=label; button.className=`row-action ${label==="Sil"?"delete":""}`; button.setAttribute("aria-label",`${record.description}: ${label}`); button.addEventListener("click",action); actions.append(button);
  }
  tr.append(actions); $("rows").append(tr);
 }
 prepareCardTable($("rows").closest("table"));
 $("empty").hidden=visible.length>0; $("empty").querySelector("h3").textContent=records.length?"Bu filtrelere uygun kayıt yok":"İlk kaydınızla başlayın"; $("empty").querySelector("p").textContent=records.length?"Aramanızı veya tarih ve tür filtrelerini değiştirin.":"Bir gelir veya gider ekleyerek işletmenizin mali hareketlerini takip etmeye başlayın."; $("empty-add").hidden=records.length>0;
}
async function refreshRecords() {
 try { records=await api("/api/transactions"); render(); } catch (error) { notify(error.message); }
}
async function loadProfile() {
 try {
  const me=await api("/api/auth/me"), name=(me.business_name||"İşletmem").trim()||"İşletmem";
  $("business-name").textContent=name; $("business-avatar").textContent=(Array.from(name)[0]||"İ").toLocaleUpperCase("tr-TR");
  $("password-username").defaultValue=$("recovery-username").defaultValue=me.username; // şifre yöneticisi hesabı tanısın; reset() bu değeri silmez
  setRecoveryState(me.has_recovery_code); $("recovery-reminder").hidden=me.has_recovery_code!==false||sessionStorage.getItem(reminderClosedKey)===me.username;
 } catch (error) { $("business-name").textContent="İşletmem"; $("business-avatar").textContent="İ"; }
}
function setRecoveryState(hasCode) {
 $("recovery-warning").hidden=!hasCode; $("recovery-open").textContent=hasCode?"Kodu yenile":"Kod oluştur"; $("recovery-dialog-title").textContent=hasCode?"Kurtarma kodunu yenile":"Kurtarma kodu oluştur";
 $("recovery-section-copy").textContent=hasCode?"Şifre değiştirmek kurtarma kodunuzu geçersiz kılmaz. Şifrenizi başkasının bildiğini düşünüyorsanız kodu da yenileyin.":"Şifrenizi unutursanız hesabınıza bu kodla dönersiniz.";
}
$("recovery-reminder-close").addEventListener("click",()=>{ sessionStorage.setItem(reminderClosedKey,$("password-username").defaultValue); $("recovery-reminder").hidden=true; $("password-button").focus(); });
function legacyRecords() {
 try { const saved=JSON.parse(localStorage.getItem(storageKey)); return Array.isArray(saved)?saved:[]; } catch (error) { return []; }
}
async function offerLegacyImport() {
 const legacy=legacyRecords(); if (!legacy.length) return;
 try {
  // Kayıtların kime ait olduğu bilinmez: onay yoksa aktarılmaz, silinmez ve bu hesaba aynı oturumda yeniden sorulmaz.
  const me=await api("/api/auth/me"); if (sessionStorage.getItem(importDeclinedKey)===me.username) return;
  if (!confirm(`Bu tarayıcıda eski sürümden kalan ${legacy.length} kayıt bulundu.\nKayıtlar “${me.business_name}” hesabına aktarılsın mı?\nVazgeçerseniz kayıtlar tarayıcıda kalır.`)) { sessionStorage.setItem(importDeclinedKey,me.username); return; }
  await api("/api/transactions/import",{method:"POST",body:JSON.stringify(legacy)});
  localStorage.removeItem(storageKey); records=await api("/api/transactions"); notify(`${legacy.length} eski kayıt hesabınıza aktarıldı.`);
  if(currentRoute==="dashboard")loadDashboard();
 } catch (error) { notify(`Eski kayıtlar aktarılamadı: ${error.message}`); }
}
async function loadRecords() {
 prepareCardTable($("rows").closest("table")); // yanıt beklenirken veya hata olursa da dar ekranda taşmasın
 try {
  records=await api("/api/transactions");
  if (records.length===0) await offerLegacyImport();
  render();
 } catch(error) { $("empty").hidden=false; $("empty").querySelector("h3").textContent="Sunucuya bağlanılamadı"; $("empty").querySelector("p").textContent="Uygulamayı README’deki komutla başlatıp sayfayı yenileyin."; notify(error.message); }
}
$("transaction-form").addEventListener("submit", async event => {
 event.preventDefault(); const amount=$("amount").value, description=$("description").value.trim(), cents=Math.round(Number(amount)*100);
 if (!description || !/^\d+(?:\.\d{1,2})?$/.test(amount) || !Number.isSafeInteger(cents) || cents<=0 || cents>99999999999 || !validDate($("date").value)) { $("form-error").textContent="Geçerli açıklama, tarih ve en fazla iki ondalık basamaklı pozitif tutar girin."; return; }
 const record={type:$("type").value,cents,date:$("date").value,category:$("category").value,description};
 try {
  const saved=await api(editingId?`/api/transactions/${editingId}`:"/api/transactions",{method:editingId?"PUT":"POST",body:JSON.stringify(record)});
  records=editingId?records.map(r=>r.id===saved.id?saved:r):[...records,saved]; $("transaction-dialog").close(); render(); notify(editingId?"İşlem güncellendi.":"İşlem kaydedildi."); if(currentRoute==="dashboard")loadDashboard();
 } catch(error) { $("form-error").textContent=error.message; }
});
$("type").addEventListener("change",()=>setCategories());
for (const id of ["add-button","empty-add"]) $(id).addEventListener("click",()=>openForm());
for (const id of ["close-dialog","cancel-dialog"]) $(id).addEventListener("click",()=>$ ("transaction-dialog").close());
for (const id of ["search","type-filter","month-filter"]) $(id).addEventListener("input",render);
$("clear-filters").addEventListener("click",()=>{ for (const id of ["search","type-filter","month-filter"]) $(id).value=""; render(); });

const pages = {
 dashboard: { title:"Özet Paneli", eyebrow:"GENEL BAKIŞ", subtitle:"İşletmenizin mali durumunu tek ekranda görüntüleyin." },
 transactions: { title:"Gelir-Giderler", eyebrow:"MALİ HAREKETLER", subtitle:"İşletmenizin gelir ve gider kayıtlarını yönetin." },
 invoices: { title:"Faturalar", eyebrow:"SATIŞ VE TAHSİLAT", subtitle:"Fatura ve tahsilat işlemlerinizi takip edin." },
 customers: { title:"Müşteriler", eyebrow:"MÜŞTERİ YÖNETİMİ", subtitle:"Müşteri bilgilerinizi tek yerde düzenleyin." },
};
const sidebar = $("sidebar"), sidebarToggle = $("sidebar-toggle"), sidebarBackdrop = $("sidebar-backdrop");
function closeSidebar() { sidebar.classList.remove("open"); document.body.classList.remove("sidebar-open"); sidebarBackdrop.hidden=true; sidebarToggle.setAttribute("aria-expanded","false"); sidebarToggle.setAttribute("aria-label","Menüyü aç"); }
function openSidebar() { sidebar.classList.add("open"); document.body.classList.add("sidebar-open"); sidebarBackdrop.hidden=false; sidebarToggle.setAttribute("aria-expanded","true"); sidebarToggle.setAttribute("aria-label","Menüyü kapat"); }
function renderRoute() {
 let route=location.hash.slice(1);
 if (!pages[route]) { route="dashboard"; history.replaceState(null,"",`${location.pathname}${location.search}#${route}`); }
 const page=pages[route];
 document.querySelectorAll("[data-view]").forEach(view=>{view.hidden=view.dataset.view!==route;});
 document.querySelectorAll("[data-route]").forEach(link=>{const active=link.dataset.route===route;link.classList.toggle("active",active);if(active)link.setAttribute("aria-current","page");else link.removeAttribute("aria-current");});
 $("breadcrumb-current").textContent=page.title; $("page-title").textContent=page.title; $("page-eyebrow").textContent=page.eyebrow; $("page-subtitle").textContent=page.subtitle;
 $("add-button").hidden=route!=="transactions"; document.title=`${page.title} — Hesap`;
 if(route==="dashboard"&&currentRoute!=="dashboard")loadDashboard();
 if(route==="transactions"&&currentRoute!==null&&currentRoute!=="transactions")refreshRecords();
 if(route==="customers"&&currentRoute!=="customers")loadCustomers();
 if(route==="invoices"&&currentRoute!=="invoices"){loadCustomers();loadInvoices();}
 currentRoute=route;
 closeSidebar();
}
sidebarToggle.addEventListener("click",()=>sidebar.classList.contains("open")?closeSidebar():openSidebar());
sidebarBackdrop.addEventListener("click",closeSidebar);
document.querySelectorAll("[data-route]").forEach(link=>link.addEventListener("click",closeSidebar));
document.addEventListener("keydown",event=>{if(event.key==="Escape")closeSidebar();});
window.addEventListener("hashchange",renderRoute);
setupDashboardFilters();
$("dashboard-month").addEventListener("change",loadDashboard); $("dashboard-year").addEventListener("change",loadDashboard);
$("dashboard-retry").addEventListener("click",retryDashboard);
$("quick-income").addEventListener("click",()=>{openForm();$("type").value="income";setCategories();$("dialog-title").textContent="Yeni gelir ekle";});
$("quick-expense").addEventListener("click",()=>{openForm();$("type").value="expense";setCategories();$("dialog-title").textContent="Yeni gider ekle";});
$("quick-invoice").addEventListener("click",()=>{location.hash="invoices";});
$("dashboard-pdf-button").addEventListener("click",downloadDashboardPdf);
if(!location.hash)history.replaceState(null,"",`${location.pathname}${location.search}#dashboard`);
renderRoute();
loadRecords();
loadProfile();

function renderCustomers() {
 const query=$("customer-search").value.trim().toLocaleLowerCase("tr-TR");
 const visible=customers.filter(customer=>`${customer.name} ${customer.email} ${customer.phone}`.toLocaleLowerCase("tr-TR").includes(query));
 $("customer-count").textContent=customers.length;
 $("customer-record-info").textContent=`${visible.length} müşteri görüntüleniyor`;
 $("customer-rows").replaceChildren();
 for(const customer of visible){
  const row=document.createElement("tr");
  const name=cell(customer.name,"customer-name-cell");
  const email=cell(customer.email||"—");
  const phone=cell(customer.phone||"—");
  const added=cell(formatTimestamp(customer.created_at));
  const actions=cell(""); actions.className="customer-actions-cell";
  for(const [label,handler] of [["Düzenle",()=>openCustomerDialog(customer)],["Sil",()=>openCustomerDeleteDialog(customer)]]){
   const button=document.createElement("button"); button.type="button"; button.textContent=label; button.className=`row-action ${label==="Sil"?"delete":""}`; button.setAttribute("aria-label",`${customer.name}: ${label}`); button.addEventListener("click",handler); actions.append(button);
  }
  row.append(name,email,phone,added,actions); $("customer-rows").append(row);
 }
 prepareCardTable($("customer-rows").closest("table"));
 const hasMatches=visible.length>0;
 $("customer-table-wrap").hidden=!hasMatches; $("customer-empty").hidden=hasMatches;
 const noCustomers=customers.length===0;
 $("customer-empty-title").textContent=noCustomers?"Henüz müşteri yok":"Eşleşen müşteri bulunamadı";
 $("customer-empty-copy").textContent=noCustomers?"İlk müşterinizi ekleyerek müşteri listenizi oluşturmaya başlayın.":"Arama sözcüğünü değiştirmeyi deneyin.";
 $("customer-empty-add").hidden=!noCustomers;
}

function setCustomers(list) {
 customers=list; renderCustomers();
 const filter=$("invoice-customer-filter"),selected=filter.value;
 filter.replaceChildren(new Option("Tüm müşteriler",""),...customers.map(customer=>new Option(customer.name,String(customer.id))));
 filter.value=customers.some(customer=>String(customer.id)===selected)?selected:"";
 if(filter.value!==selected&&currentRoute==="invoices")loadInvoices(); // seçili müşteri silinmiş
}

async function loadCustomers() {
 $("customer-table-wrap").hidden=true; $("customer-empty").hidden=true;
 try { setCustomers(await api("/api/customers")); customersLoaded=true; return customers; }
 catch(error) { customersLoaded=false; $("customer-empty").hidden=false; $("customer-empty-title").textContent="Müşteriler yüklenemedi"; $("customer-empty-copy").textContent=error.message; $("customer-empty-add").hidden=true; return []; }
}

function openCustomerDialog(customer=null) {
 $("customer-form").reset(); editingCustomerId=customer?.id||null;
 $("customer-dialog-title").textContent=customer?"Müşteriyi düzenle":"Yeni müşteri ekle";
 $("customer-save-button").textContent=customer?"Değişiklikleri kaydet":"Müşteriyi kaydet";
 $("customer-name").value=customer?.name||""; $("customer-email").value=customer?.email||""; $("customer-phone").value=customer?.phone||"";
 $("customer-form-error").textContent=""; $("customer-dialog").showModal(); $("customer-name").focus();
}

function openCustomerDeleteDialog(customer) {
 deletingCustomer=customer; $("customer-delete-copy").textContent=`“${customer.name}” müşterisini silmek istediğinize emin misiniz? Bu müşteriye bağlı faturası varsa silme işlemi yapılmaz.`;
 $("customer-delete-error").textContent=""; $("customer-delete-dialog").showModal();
}

for(const id of ["customer-add-button","customer-empty-add"])$(id).addEventListener("click",()=>openCustomerDialog());
for(const id of ["customer-close-dialog","customer-cancel-dialog"])$(id).addEventListener("click",()=>$("customer-dialog").close());
$("customer-search").addEventListener("input",renderCustomers);
$("customer-form").addEventListener("submit",async event=>{
 event.preventDefault(); $("customer-form-error").textContent="";
 const payload={name:$("customer-name").value.trim(),email:$("customer-email").value.trim(),phone:$("customer-phone").value.trim()};
 if(!payload.name){$("customer-form-error").textContent="Ad soyad veya ünvan alanı zorunludur.";$("customer-name").focus();return;}
 const button=$("customer-save-button"); button.disabled=true; button.textContent="Kaydediliyor…";
 try{
  const saved=await api(editingCustomerId?`/api/customers/${editingCustomerId}`:"/api/customers",{method:editingCustomerId?"PUT":"POST",body:JSON.stringify(payload)});
  $("customer-dialog").close(); setCustomers(editingCustomerId?customers.map(customer=>customer.id===saved.id?saved:customer):[...customers,saved]); notify(editingCustomerId?"Müşteri güncellendi.":"Müşteri eklendi.");
 }catch(error){$("customer-form-error").textContent=error.message;}
 finally{button.disabled=false;button.textContent=editingCustomerId?"Değişiklikleri kaydet":"Müşteriyi kaydet";}
});
$("customer-delete-close").addEventListener("click",()=>$("customer-delete-dialog").close());
$("customer-delete-cancel").addEventListener("click",()=>$("customer-delete-dialog").close());
$("customer-delete-confirm").addEventListener("click",async()=>{
 if(!deletingCustomer)return; const button=$("customer-delete-confirm"); button.disabled=true; button.textContent="Siliniyor…"; $("customer-delete-error").textContent="";
 try{await api(`/api/customers/${deletingCustomer.id}`,{method:"DELETE"});$("customer-delete-dialog").close();setCustomers(customers.filter(customer=>customer.id!==deletingCustomer.id));notify("Müşteri silindi.");deletingCustomer=null;}
 catch(error){$("customer-delete-error").textContent=error.message;}
 finally{button.disabled=false;button.textContent="Evet, sil";}
});

function formatDate(value){return value?new Intl.DateTimeFormat("tr-TR").format(new Date(`${value.slice(0,10)}T12:00:00`)):"—";}
// created_at sunucudan UTC gelir ("YYYY-MM-DD HH:MM:SS"); Türkiye tarihine çevrilir. Saatsiz tarihler formatDate ile kaydırılmadan yazılır.
function formatTimestamp(value){return value?new Intl.DateTimeFormat("tr-TR",{timeZone}).format(new Date(`${value.replace(" ","T")}Z`)):"—";}
function invoiceStatusLabel(status){return({unpaid:"Ödenmedi",partially_paid:"Kısmi ödendi",paid:"Ödendi",cancelled:"İptal"})[status]||status;}
function invoiceStatusClass(status){return({unpaid:"unpaid",partially_paid:"partial",paid:"paid",cancelled:"cancelled",overdue:"overdue"})[status]||"";}
function invoiceDisplayStatus(invoice){return invoice.is_overdue?"overdue":invoice.status;}
function invoiceDisplayStatusLabel(invoice){return invoice.is_overdue?"Gecikmiş":invoiceStatusLabel(invoice.status);}
// Listenin ve CSV'nin sorgusu buradan çıkar; ikisi hep aynı kayıtları verir.
function invoiceQuery(){
 const params=new URLSearchParams();
 for(const [name,id] of Object.entries(invoiceFilters)){const value=$(id).value.trim();if(value)params.set(name,value);}
 const query=params.toString(); return query?`?${query}`:"";
}
function renderInvoices(invoices,filtered){
 $("invoice-count").textContent=invoices.length; $("invoice-record-info").textContent=`${invoices.length} fatura görüntüleniyor`;
 $("invoice-rows").replaceChildren();
 for(const invoice of invoices){
  const row=document.createElement("tr");
  if(invoice.is_overdue)row.classList.add("invoice-overdue-row");
  row.append(cell(invoice.invoice_number,"invoice-number-cell"),cell(invoice.customer_name),cell(formatDate(invoice.due_date)),cell(currency(invoice.total_cents),"amount-cell"),cell(currency(invoice.remaining_cents),"amount-cell"));
  const statusCell=cell(""); const badge=document.createElement("span"); badge.className=`invoice-status ${invoiceStatusClass(invoiceDisplayStatus(invoice))}`; badge.textContent=invoiceDisplayStatusLabel(invoice); statusCell.append(badge); row.append(statusCell);
  const actionCell=cell(""); actionCell.className="invoice-actions-cell"; const detailButton=document.createElement("button"); detailButton.type="button"; detailButton.className="row-action"; detailButton.textContent="Detay"; detailButton.setAttribute("aria-label",`${invoice.invoice_number} faturasının detayını görüntüle`); detailButton.addEventListener("click",()=>openInvoiceDetail(invoice.id)); actionCell.append(detailButton);
  if(invoice.remaining_cents>0&&invoice.status!=="cancelled"){const paymentButton=document.createElement("button");paymentButton.type="button";paymentButton.className="row-action payment-action";paymentButton.textContent="Tahsilat Ekle";paymentButton.setAttribute("aria-label",`${invoice.invoice_number} için tahsilat ekle`);paymentButton.addEventListener("click",()=>openInvoicePayment(invoice));actionCell.append(paymentButton);}
  row.append(actionCell);
  $("invoice-rows").append(row);
 }
 prepareCardTable($("invoice-rows").closest("table"));
 const hasInvoices=invoices.length>0; $("invoice-table-wrap").hidden=!hasInvoices; $("invoice-empty").hidden=hasInvoices;
 $("invoice-empty-title").textContent=filtered?"Filtreye uygun fatura bulunamadı":"Henüz fatura yok"; $("invoice-empty-copy").textContent=filtered?"Arama metnini veya filtreleri değiştirmeyi deneyin.":"İlk faturayı oluşturarak müşteri ve hizmet kalemlerinizi kaydedin."; $("invoice-empty-add").hidden=filtered;
}
// Yanıt gelene kadar eldeki liste ekranda kalır. Yeni istek öncekini iptal eder; geç gelen eski yanıt yazılmaz.
async function loadInvoices(announce=false){
 clearTimeout(invoiceFilterTimer); invoiceFilterTimer=null; invoiceRequest?.abort();
 const request=new AbortController(),query=invoiceQuery(),status=$("invoice-filter-status"); invoiceRequest=request; status.textContent="";
 try{
  const invoices=await api(`/api/invoices${query}`,{signal:request.signal}); if(request.signal.aborted)return;
  renderInvoices(invoices,query!==""); if(announce)status.textContent=$(invoices.length?"invoice-record-info":"invoice-empty-title").textContent;
 }
 catch(error){if(request.signal.aborted)return;if(announce)status.textContent=`Faturalar yüklenemedi: ${error.message}`;$("invoice-count").textContent="–";$("invoice-record-info").textContent="";$("invoice-table-wrap").hidden=true;$("invoice-empty").hidden=false;$("invoice-empty-title").textContent="Faturalar yüklenemedi";$("invoice-empty-copy").textContent=error.message;$("invoice-empty-add").hidden=true;}
}
function addInvoiceItem(item={}){
 const row=document.createElement("div"); row.className="invoice-item-row";
 const descLabel=document.createElement("label"); descLabel.textContent="Açıklama";
 const description=document.createElement("input"); description.className="invoice-item-description"; description.type="text"; description.maxLength=200; description.placeholder="Ürün veya hizmet"; description.value=item.description||""; description.required=true; descLabel.append(description);
 const qtyLabel=document.createElement("label"); qtyLabel.textContent="Miktar";
 const quantity=document.createElement("input"); quantity.className="invoice-item-quantity"; quantity.type="number"; quantity.min="1"; quantity.max="100000"; quantity.step="1"; quantity.value=String(item.quantity||1); quantity.required=true; qtyLabel.append(quantity);
 const priceLabel=document.createElement("label"); priceLabel.textContent="Birim fiyat (TL)";
 const price=document.createElement("input"); price.className="invoice-item-price"; price.type="number"; price.min="0.01"; price.max="999999999.99"; price.step="0.01"; price.placeholder="0,00"; price.value=item.unit_amount_cents?(item.unit_amount_cents/100).toFixed(2):""; price.required=true; priceLabel.append(price);
 const sumBox=document.createElement("div"); sumBox.className="invoice-item-sum"; sumBox.innerHTML="<span>Satır toplamı</span><strong>₺0,00</strong>";
 const remove=document.createElement("button"); remove.type="button"; remove.className="remove-invoice-item"; remove.textContent="Sil"; remove.setAttribute("aria-label","Bu fatura kalemini kaldır");
 row.append(descLabel,qtyLabel,priceLabel,sumBox,remove); $("invoice-items").append(row);
 row.querySelectorAll("input").forEach(input=>input.addEventListener("input",updateInvoiceTotals));
 remove.addEventListener("click",()=>{row.remove();updateInvoiceTotals();}); updateInvoiceTotals();
}
function invoiceItemData(){
 const result=[];
 for(const row of $("invoice-items").querySelectorAll(".invoice-item-row")){
  const description=row.querySelector(".invoice-item-description").value.trim();
  const quantity=Number(row.querySelector(".invoice-item-quantity").value);
  const priceText=row.querySelector(".invoice-item-price").value;
  if(!description||description.length>200||!Number.isInteger(quantity)||quantity<1||quantity>100000||!/^\d+(?:\.\d{1,2})?$/.test(priceText))return null;
  const unitCents=Math.round(Number(priceText)*100), lineCents=unitCents*quantity;
  if(!Number.isSafeInteger(unitCents)||unitCents<1||unitCents>99999999999||!Number.isSafeInteger(lineCents))return null;
  result.push({description,quantity,unit_amount_cents:unitCents});
 }
 return result.length?result:null;
}
function updateInvoiceTotals(){
 let subtotal=0;
 for(const row of $("invoice-items").querySelectorAll(".invoice-item-row")){
  const qty=Number(row.querySelector(".invoice-item-quantity").value), price=Number(row.querySelector(".invoice-item-price").value);
  const line=Number.isInteger(qty)&&qty>0&&Number.isFinite(price)&&price>0?Math.round(price*100)*qty:0;
  row.querySelector(".invoice-item-sum strong").textContent=currency(Number.isSafeInteger(line)?line:0); if(Number.isSafeInteger(line))subtotal+=line;
 }
 const vatEnabled=$("invoice-vat-enabled").checked, rate=Number($("invoice-vat-rate").value), vat=vatEnabled?Math.round(subtotal*rate/100):0;
 $("invoice-subtotal").textContent=currency(subtotal); $("invoice-vat-total").textContent=currency(vat); $("invoice-vat-label").textContent=`KDV (%${rate})`;
 $("invoice-vat-row").hidden=!vatEnabled; $("invoice-grand-total").textContent=currency(subtotal+vat);
}
async function openInvoiceDialog(invoice=null){
 if(!customersLoaded)await loadCustomers();
 editingInvoiceId=invoice?invoice.id:null;
 $("invoice-form").reset(); $("vat-rate-wrap").hidden=true; $("invoice-items").replaceChildren();
 const select=$("invoice-customer"); select.replaceChildren(new Option("Müşteri seçin",""),...customers.map(customer=>new Option(customer.name,String(customer.id))));
 $("invoice-no-customer").hidden=customers.length>0; $("invoice-save-button").disabled=customers.length===0;
 if(invoice){
  for(const item of invoice.items)addInvoiceItem(item);
  select.value=String(invoice.customer_id); $("invoice-number").value=invoice.invoice_number;
  $("invoice-issue-date").value=invoice.issue_date; $("invoice-due-date").value=invoice.due_date; $("invoice-due-date").min=invoice.issue_date;
  if(invoice.vat_rate>0){$("invoice-vat-enabled").checked=true;$("vat-rate-wrap").hidden=false;$("invoice-vat-rate").value=String(invoice.vat_rate);}
  updateInvoiceTotals();
 }else{
  addInvoiceItem();
  $("invoice-issue-date").value=today(); $("invoice-due-date").value=today(); $("invoice-due-date").min=today();
  const stamp=`${today().replaceAll("-","")}-${Date.now().toString().slice(-6)}`; $("invoice-number").value=`FTR-${stamp}`;
 }
 $("invoice-dialog-eyebrow").textContent=invoice?"FATURA DÜZENLE":"FATURA OLUŞTUR";
 $("invoice-dialog-title").textContent=invoice?`${invoice.invoice_number} faturasını düzenle`:"Yeni fatura";
 $("invoice-save-button").textContent=invoice?"Değişiklikleri kaydet":"Faturayı kaydet";
 $("invoice-form-error").textContent=""; $("invoice-dialog").showModal();
}
async function openInvoiceDetail(invoiceId){
 $("invoice-detail-title").textContent="Fatura yükleniyor…"; $("invoice-detail-body").replaceChildren(); if(!$("invoice-detail-dialog").open)$("invoice-detail-dialog").showModal();
 try{
  const invoice=await api(`/api/invoices/${invoiceId}`); $("invoice-detail-title").textContent=invoice.invoice_number;
  const body=$("invoice-detail-body"), meta=document.createElement("div"); meta.className="invoice-detail-meta";
  for(const [label,value] of [["Müşteri",invoice.customer_name],["Düzenleme tarihi",formatDate(invoice.issue_date)],["Vade tarihi",formatDate(invoice.due_date)],["Durum",invoiceDisplayStatusLabel(invoice)]]){const item=document.createElement("div"),caption=document.createElement("small"),text=document.createElement("strong");caption.textContent=label;text.textContent=value;item.append(caption,text);meta.append(item);}
  body.append(meta); const tableWrap=document.createElement("div"); tableWrap.className="table-wrap invoice-detail-table-wrap"; const table=document.createElement("table"); table.innerHTML="<thead><tr><th>AÇIKLAMA</th><th class=amount-cell>MİKTAR</th><th class=amount-cell>BİRİM FİYAT</th><th class=amount-cell>TOPLAM</th></tr></thead>"; const tbody=document.createElement("tbody");
  const subtotal=invoice.subtotal_cents,vatCents=invoice.vat_cents,vatLabel=`KDV (%${invoice.vat_rate})`;
  for(const item of invoice.items){const row=document.createElement("tr");row.append(cell(item.description),cell(String(item.quantity),"amount-cell"),cell(currency(item.unit_amount_cents),"amount-cell"),cell(currency(item.total_cents),"amount-cell"));tbody.append(row);}
  table.append(tbody);prepareCardTable(table);tableWrap.append(table);body.append(tableWrap);
  const totals=document.createElement("div");totals.className="invoice-detail-totals";const addTotal=(label,value,emphasis=false)=>{const line=document.createElement("div");if(emphasis)line.className="invoice-grand-total";const name=document.createElement("span"),amount=document.createElement("strong");name.textContent=label;amount.textContent=currency(value);line.append(name,amount);totals.append(line);};
  addTotal("Ara toplam",subtotal);if(vatCents)addTotal(vatLabel,vatCents);addTotal("Genel toplam",invoice.total_cents,true);addTotal("Toplam tahsilat",invoice.paid_cents);addTotal("Kalan bakiye",invoice.remaining_cents);body.append(totals);
  const historyHeading=document.createElement("h3");historyHeading.className="payment-history-heading";historyHeading.textContent="Tahsilat geçmişi";body.append(historyHeading);
  if(invoice.payments.length){const history=document.createElement("div");history.className="table-wrap payment-history-wrap";const historyTable=document.createElement("table");historyTable.innerHTML="<thead><tr><th>TAHSİLAT TARİHİ</th><th class=amount-cell>TUTAR</th><th></th></tr></thead>";const historyBody=document.createElement("tbody");for(const payment of invoice.payments){const row=document.createElement("tr");row.append(cell(formatDate(payment.payment_date)),cell(currency(payment.amount_cents),"amount-cell"));const removeCell=cell(""),removeButton=document.createElement("button");removeButton.type="button";removeButton.className="row-action delete";removeButton.textContent="Sil";removeButton.setAttribute("aria-label",`${formatDate(payment.payment_date)} tarihli tahsilatı sil`);removeButton.addEventListener("click",()=>deleteInvoicePayment(invoice,payment));removeCell.append(removeButton);row.append(removeCell);historyBody.append(row);}historyTable.append(historyBody);history.append(historyTable);body.append(history);}else{const emptyHistory=document.createElement("p");emptyHistory.className="payment-history-empty";emptyHistory.textContent="Bu faturaya henüz tahsilat girilmedi.";body.append(emptyHistory);}
  const actionWrap=document.createElement("div");actionWrap.className="invoice-detail-actions";
  const addAction=(label,className,handler)=>{const button=document.createElement("button");button.type="button";button.className=className;button.textContent=label;button.addEventListener("click",()=>handler(button));actionWrap.append(button);};
  const hasPayments=invoice.payments.length>0,isCancelled=invoice.status==="cancelled",canModify=!hasPayments&&!isCancelled;
  if(!hasPayments)addAction("Sil","danger-button",()=>deleteInvoice(invoice));
  if(canModify)addAction("İptal et","secondary",()=>cancelInvoice(invoice));
  if(canModify)addAction("Düzenle","secondary",()=>openInvoiceDialog(invoice));
  addAction("⇩ PDF indir","secondary",button=>downloadReport(`/api/reports/invoices/${invoice.id}/pdf`,`fatura_${invoice.invoice_number.replace(/[^\w.-]+/g,"_")}.pdf`,button,"Hazırlanıyor…","Fatura PDF'i indirildi."));
  if(invoice.remaining_cents>0&&!isCancelled)addAction("＋ Tahsilat Ekle","primary",()=>openInvoicePayment(invoice));
  body.append(actionWrap);
 }catch(error){$("invoice-detail-title").textContent="Fatura ayrıntısı açılamadı";const note=document.createElement("p");note.className="form-error";note.textContent=error.message;$("invoice-detail-body").append(note);}
}

function openInvoicePayment(invoice){
 activePaymentInvoice=invoice; $("invoice-payment-form").reset(); $("invoice-payment-title").textContent=`Tahsilat ekle · ${invoice.invoice_number}`;
 $("invoice-payment-balance").textContent=`Kalan bakiye: ${currency(invoice.remaining_cents)}`;
 const amount=$("invoice-payment-amount"); amount.min="0.01"; amount.max=(invoice.remaining_cents/100).toFixed(2); amount.value=(invoice.remaining_cents/100).toFixed(2);
 const paymentDate=$("invoice-payment-date"); paymentDate.value=today(); paymentDate.min=invoice.issue_date; paymentDate.max=today(); $("invoice-payment-error").textContent=""; $("invoice-payment-dialog").showModal(); amount.focus();
}

for(const id of ["invoice-add-button","invoice-empty-add"])$(id).addEventListener("click",()=>openInvoiceDialog());
for(const id of ["invoice-close-dialog","invoice-cancel-dialog"])$(id).addEventListener("click",()=>$("invoice-dialog").close());
$("invoice-add-item").addEventListener("click",()=>addInvoiceItem());
$("invoice-add-customer").addEventListener("click",event=>{
 event.preventDefault(); $("invoice-dialog").close(); location.hash="customers"; renderRoute();
 $("customer-add-button").focus(); openCustomerDialog();
});
$("invoice-vat-enabled").addEventListener("change",()=>{$("vat-rate-wrap").hidden=!$("invoice-vat-enabled").checked;updateInvoiceTotals();});
$("invoice-vat-rate").addEventListener("change",updateInvoiceTotals);
$("invoice-issue-date").addEventListener("change",()=>{$("invoice-due-date").min=$("invoice-issue-date").value;if($("invoice-due-date").value<$("invoice-issue-date").value)$("invoice-due-date").value=$("invoice-issue-date").value;});
$("invoice-detail-close").addEventListener("click",()=>$("invoice-detail-dialog").close());
for(const id of ["invoice-customer-filter","invoice-status-filter"])$(id).addEventListener("change",()=>loadInvoices(true));
for(const id of ["invoice-search","invoice-due-from","invoice-due-to"])$(id).addEventListener("input",()=>{clearTimeout(invoiceFilterTimer);invoiceFilterTimer=setTimeout(()=>loadInvoices(true),250);});
$("invoice-clear-filters").addEventListener("click",()=>{for(const id of Object.values(invoiceFilters))$(id).value="";loadInvoices(true);});
for(const id of ["invoice-payment-close","invoice-payment-cancel"])$(id).addEventListener("click",()=>$("invoice-payment-dialog").close());
$("invoice-payment-form").addEventListener("submit",async event=>{
 event.preventDefault(); $("invoice-payment-error").textContent="";
 const amountText=$("invoice-payment-amount").value, paymentDate=$("invoice-payment-date").value;
 if(!/^\d+(?:\.\d{1,2})?$/.test(amountText)){ $("invoice-payment-error").textContent="Geçerli bir tahsilat tutarı girin (en fazla iki ondalık basamak).";return; }
 const amountCents=Math.round(Number(amountText)*100);
 if(!Number.isSafeInteger(amountCents)||amountCents<=0||amountCents>activePaymentInvoice.remaining_cents){$("invoice-payment-error").textContent=`Tahsilat tutarı kalan bakiyeyi (${currency(activePaymentInvoice.remaining_cents)}) aşamaz.`;return;}
 if(!validDate(paymentDate)||paymentDate>today()){$("invoice-payment-error").textContent="Geçerli bir tahsilat tarihi girin; ileri tarih seçilemez.";return;}
 if(paymentDate<activePaymentInvoice.issue_date){$("invoice-payment-error").textContent="Tahsilat tarihi fatura tarihinden önce olamaz.";return;}
 const button=$("invoice-payment-save");button.disabled=true;button.textContent="Kaydediliyor…";
 try{const result=await api(`/api/invoices/${activePaymentInvoice.id}/payments`,{method:"POST",body:JSON.stringify({amount_cents:amountCents,payment_date:paymentDate})});const invoiceId=activePaymentInvoice.id;$("invoice-payment-dialog").close();notify(result.message||"Tahsilat kaydedildi.");await loadInvoices();if(currentRoute==="dashboard")loadDashboard();if(currentRoute==="transactions")refreshRecords();openInvoiceDetail(invoiceId);}
 catch(error){$("invoice-payment-error").textContent=error.message;}
 finally{button.disabled=false;button.textContent="Tahsilatı kaydet";}
});
$("invoice-form").addEventListener("submit",async event=>{
 event.preventDefault(); $("invoice-form-error").textContent="";
 const items=invoiceItemData();
 if(!$("invoice-customer").value){$("invoice-form-error").textContent="Lütfen bir müşteri seçin.";$("invoice-customer").focus();return;}
 if(!items){$("invoice-form-error").textContent="Her kalem için açıklama, pozitif tam sayı miktar ve geçerli birim fiyat girin.";return;}
 const subtotal=items.reduce((sum,item)=>sum+item.quantity*item.unit_amount_cents,0);
 if(!Number.isSafeInteger(subtotal)){ $("invoice-form-error").textContent="Fatura toplamı izin verilen tutarı aşıyor.";return; }
 const issueDate=$("invoice-issue-date").value,dueDate=$("invoice-due-date").value;
 if(!issueDate||!dueDate||dueDate<issueDate){$("invoice-form-error").textContent="Vade tarihi düzenleme tarihinden önce olamaz.";return;}
 const vatRate=$("invoice-vat-enabled").checked?Number($("invoice-vat-rate").value):0;
 const payload={customer_id:Number($("invoice-customer").value),invoice_number:$("invoice-number").value.trim(),issue_date:issueDate,due_date:dueDate,items,vat_rate:vatRate};
 const button=$("invoice-save-button");button.disabled=true;button.textContent="Kaydediliyor…";
 const editing=editingInvoiceId;
 try{
  if(editing){await api(`/api/invoices/${editing}`,{method:"PUT",body:JSON.stringify(payload)});await loadInvoices();$("invoice-dialog").close();notify("Fatura güncellendi.");if(currentRoute==="dashboard")loadDashboard();openInvoiceDetail(editing);}
  else{const saved=await api("/api/invoices",{method:"POST",body:JSON.stringify(payload)});await loadInvoices();$("invoice-dialog").close();notify("Fatura oluşturuldu.");if(currentRoute==="dashboard")loadDashboard();openInvoiceDetail(saved.id);}
 }
 catch(error){$("invoice-form-error").textContent=error.message;}
 finally{button.disabled=customers.length===0;button.textContent=editing?"Değişiklikleri kaydet":"Faturayı kaydet";}
});

function setupDashboardFilters(){
 const monthSelect=$("dashboard-month"),yearSelect=$("dashboard-year"),[currentYear,currentMonth]=today().split("-").map(Number);
 monthSelect.replaceChildren(...monthNames.map((name,index)=>new Option(name,String(index+1))));
 yearSelect.replaceChildren(...Array.from({length:7},(_,index)=>currentYear+1-index).map(year=>new Option(String(year),String(year))));
 monthSelect.value=String(currentMonth);yearSelect.value=String(currentYear);
}
function compactMoney(cents){return new Intl.NumberFormat("tr-TR",{notation:"compact",maximumFractionDigits:1}).format(cents/100);}
const charts={};
function chartTheme(){
 const css=getComputedStyle(document.documentElement),read=name=>css.getPropertyValue(name).trim();
 return {income:read("--chart-income"),expense:read("--chart-expense"),net:read("--chart-net"),grid:read("--chart-grid"),label:read("--chart-label"),text:read("--text"),textSoft:read("--text-soft"),font:getComputedStyle(document.body).fontFamily,slices:[1,2,3,4,5,6].map(index=>read(`--chart-${index}`))};
}
function dropChart(key){if(charts[key]){charts[key].destroy();delete charts[key];}}
function mountChart(key,canvasId,config,theme){
 dropChart(key);
 if(typeof Chart==="undefined"){notify("Grafik kütüphanesi yüklenemedi.");return null;}
 Chart.defaults.font.family=theme.font;Chart.defaults.color=theme.label;
 charts[key]=new Chart($(canvasId),config);return charts[key];
}
function drawMonthlyChart(series,theme){
 const empty=$("monthly-chart-empty"),wrap=$("monthly-chart-wrap");
 if(!series.some(item=>item.income_cents||item.expense_cents)){dropChart("monthly");wrap.hidden=true;empty.hidden=false;return;}
 wrap.hidden=false;empty.hidden=true;
 mountChart("monthly","monthly-chart",{type:"bar",
  data:{labels:series.map(item=>item.month_name.slice(0,3)),datasets:[
   {label:"Gelir",data:series.map(item=>item.income_cents),backgroundColor:theme.income,borderRadius:3,maxBarThickness:16},
   {label:"Gider",data:series.map(item=>item.expense_cents),backgroundColor:theme.expense,borderRadius:3,maxBarThickness:16}]},
  options:{responsive:true,maintainAspectRatio:false,animation:{duration:350},
   plugins:{legend:{display:false},tooltip:{callbacks:{title:items=>series[items[0].dataIndex].month_name,label:item=>`${item.dataset.label}: ${currency(item.parsed.y)}`}}},
   scales:{x:{grid:{display:false},ticks:{color:theme.label}},y:{beginAtZero:true,border:{display:false},grid:{color:theme.grid},ticks:{color:theme.label,maxTicksLimit:5,callback:value=>compactMoney(value)}}}}},theme);
}
function drawNetChart(series,theme){
 const empty=$("net-chart-empty"),wrap=$("net-chart-wrap");
 if(!series.some(item=>item.income_cents||item.expense_cents)){dropChart("net");wrap.hidden=true;empty.hidden=false;return;}
 wrap.hidden=false;empty.hidden=true;
 const pointColors=series.map(item=>item.net_cents<0?theme.expense:theme.net);
 mountChart("net","net-chart",{type:"line",
  data:{labels:series.map(item=>item.month_name.slice(0,3)),datasets:[{label:"Kâr / zarar",data:series.map(item=>item.net_cents),borderColor:theme.net,borderWidth:2.5,pointRadius:4,pointHoverRadius:6,pointBackgroundColor:pointColors,pointBorderColor:pointColors,tension:0}]},
  options:{responsive:true,maintainAspectRatio:false,animation:{duration:350},
   plugins:{legend:{display:false},tooltip:{callbacks:{title:items=>series[items[0].dataIndex].month_name,label:item=>`${item.parsed.y<0?"Zarar":"Kâr"}: ${currency(Math.abs(item.parsed.y))}`}}},
   scales:{x:{grid:{display:false},ticks:{color:theme.label}},y:{border:{display:false},grid:{color:context=>context.tick.value===0?theme.label:theme.grid},ticks:{color:theme.label,maxTicksLimit:5,callback:value=>compactMoney(value)}}}}},theme);
}
function drawCategoryChart(breakdown,totalCents,theme){
 const wrap=$("category-chart-wrap"),empty=$("category-chart-empty"),legend=$("category-legend");legend.replaceChildren();
 if(!breakdown.length||totalCents<=0){dropChart("category");wrap.hidden=true;empty.hidden=false;return;}
 wrap.hidden=false;empty.hidden=true;
 const colors=breakdown.map((item,index)=>theme.slices[index%theme.slices.length]);
 const centerText={id:"donutCenter",afterDraw(chart){const {ctx,chartArea}=chart,x=(chartArea.left+chartArea.right)/2,y=(chartArea.top+chartArea.bottom)/2;ctx.save();ctx.textAlign="center";ctx.fillStyle=theme.text;const total=currency(totalCents),room=(chartArea.right-chartArea.left)*.72-14;ctx.font=`700 16px ${theme.font}`;const size=Math.min(16,16*room/ctx.measureText(total).width);ctx.font=`700 ${size}px ${theme.font}`;ctx.fillText(total,x,y-1);ctx.fillStyle=theme.textSoft;ctx.font=`10px ${theme.font}`;ctx.fillText("Toplam gider",x,y+17);ctx.restore();}};
 mountChart("category","category-chart",{type:"doughnut",
  data:{labels:breakdown.map(item=>item.category),datasets:[{data:breakdown.map(item=>item.cents),backgroundColor:colors,borderWidth:0,hoverOffset:4}]},
  options:{responsive:true,maintainAspectRatio:false,cutout:"72%",animation:{duration:350},
   plugins:{legend:{display:false},tooltip:{callbacks:{label:item=>`${breakdown[item.dataIndex].category}: ${currency(item.parsed)} (${breakdown[item.dataIndex].percentage}%)`}}}},
  plugins:[centerText]},theme);
 breakdown.forEach((item,index)=>{
  const line=document.createElement("div");line.className="category-legend-item";const swatch=document.createElement("i");swatch.style.setProperty("--slice-color",colors[index]);const name=document.createElement("span");name.textContent=item.category;const amount=document.createElement("strong");amount.textContent=`${currency(item.cents)} · ${item.percentage}%`;line.append(swatch,name,amount);legend.append(line);
 });
}
function renderChartTables(series,year){
 const hasData=series.some(item=>item.income_cents||item.expense_cents);
 const fill=(rowsId,cellsOf)=>$(rowsId).replaceChildren(...series.map(item=>{const row=document.createElement("tr"),month=document.createElement("th");month.scope="row";month.textContent=item.month_name;row.append(month,...cellsOf(item));return row;}));
 $("monthly-chart-data").hidden=!hasData;$("net-chart-data").hidden=!hasData;
 $("monthly-chart-data-caption").textContent=`${year} yılı aylık gelir ve gider tutarları`;$("net-chart-data-caption").textContent=`${year} yılı aylık kâr ve zarar tutarları`;
 fill("monthly-chart-rows",item=>[cell(currency(item.income_cents),"amount-cell"),cell(currency(item.expense_cents),"amount-cell")]);
 fill("net-chart-rows",item=>[cell(currency(item.net_cents),"amount-cell"),cell(item.net_cents<0?"Zarar":item.net_cents>0?"Kâr":"—")]);
}
function drawDashboardCharts(){
 if(!lastDashboard)return;
 const theme=chartTheme();
 drawMonthlyChart(lastDashboard.series,theme);drawNetChart(lastDashboard.series,theme);drawCategoryChart(lastDashboard.breakdown,lastDashboard.totalCents,theme);
}
function renderDashboardTables(lists){
 const recent=$("dashboard-recent-rows");recent.replaceChildren();
 for(const record of lists.recent_transactions){const row=document.createElement("tr"),description=cell("");const title=document.createElement("strong"),sub=document.createElement("small");title.textContent=record.description;sub.textContent=record.category;description.append(title,sub);const dateCell=cell(formatDate(record.date));const amountCell=cell(`${record.type==="income"?"+":"−"}${currency(record.cents)}`,`amount-cell ${record.type==="income"?"dashboard-income-text":"dashboard-expense-text"}`);row.append(description,dateCell,amountCell);recent.append(row);}
 $("dashboard-recent-empty").hidden=lists.recent_transactions.length>0;
 const pending=$("dashboard-pending-rows");pending.replaceChildren();
 for(const invoice of lists.pending_invoices){const row=document.createElement("tr"),name=cell("");name.className="pending-invoice-name";const customer=document.createElement("strong"),number=document.createElement("small");customer.textContent=invoice.customer_name;number.textContent=invoice.invoice_number;name.append(customer,number);const due=cell("");const dueLabel=document.createElement("span");dueLabel.textContent=formatDate(invoice.due_date);if(invoice.is_overdue){due.className="overdue-date-cell";const late=document.createElement("small");late.textContent="Gecikmiş";due.append(dueLabel," ",late);}else due.append(dueLabel);const remaining=cell(currency(invoice.remaining_cents),"amount-cell");row.append(name,due,remaining);row.tabIndex=0;row.setAttribute("role","button");row.setAttribute("aria-label",`${invoice.invoice_number}, ${invoice.customer_name}, vade ${formatDate(invoice.due_date)}${invoice.is_overdue?", gecikmiş":""}, kalan ${currency(invoice.remaining_cents)}, ayrıntıyı aç`);row.addEventListener("click",()=>openInvoiceDetail(invoice.id));row.addEventListener("keydown",event=>{if(event.key==="Enter"||event.key===" "){event.preventDefault();openInvoiceDetail(invoice.id);}});pending.append(row);}
 $("dashboard-pending-empty").hidden=lists.pending_invoices.length>0;
}
async function loadDashboard(){
 const year=$("dashboard-year").value,month=$("dashboard-month").value,feedback=$("dashboard-error"),request=new AbortController();
 dashboardRequest?.abort();dashboardRequest=request;
 feedback.hidden=false;feedback.className="dashboard-feedback is-loading";$("dashboard-error-text").textContent="Özet yükleniyor…";$("dashboard-retry").hidden=true;
 try{
  const data=await api(`/api/dashboard/summary?year=${encodeURIComponent(year)}&month=${encodeURIComponent(month)}`,{signal:request.signal}),cards=data.cards,period=data.period,series=data.charts.monthly_series;
  $("dashboard-content").hidden=false;
  $("dashboard-income").textContent=currency(cards.income_cents);$("dashboard-expense").textContent=currency(cards.expense_cents);$("dashboard-net").textContent=currency(cards.net_cents);$("dashboard-pending").textContent=currency(cards.pending_receivables_cents);
  $("dashboard-net").classList.toggle("negative-total",cards.net_cents<0);$("dashboard-net-caption").textContent=cards.net_cents<0?"Negatif dönem farkı · zarar":cards.net_cents>0?"Pozitif dönem farkı · kâr":"Gelir ve gider dengede";
  $("dashboard-pending-caption").textContent=cards.overdue_receivables_cents>0?`${currency(cards.overdue_receivables_cents)} vadesi geçmiş`:"Ay filtresinden bağımsız tüm açık faturalar";
  $("monthly-chart-caption").textContent=`${period.year} yılının 12 aylık görünümü`;$("net-chart-caption").textContent=`${period.year} · aylık gelir eksi gider`;$("category-chart-caption").textContent=`${period.month_name} ${period.year} giderleri`;
  $("dashboard-recent-caption").textContent=`${period.month_name} ${period.year} içindeki son beş kayıt`;
  lastDashboard={series,breakdown:data.charts.categories_breakdown,totalCents:cards.expense_cents};renderChartTables(series,period.year);drawDashboardCharts();renderDashboardTables(data.lists);
  feedback.hidden=true;
 }catch(error){if(request.signal.aborted)return;
  // Eski ayın tutarları seçili ayın verisi sanılmasın: başarılı bir yanıt gelene kadar içerik gizli kalır.
  $("dashboard-content").hidden=true;lastDashboard=null;
  feedback.className="dashboard-feedback is-error";$("dashboard-error-text").textContent=`Özet paneli yüklenemedi: ${error.message}`;$("dashboard-retry").hidden=false;
 }
}
async function retryDashboard(){
 await loadDashboard();
 if(document.activeElement===document.body)($("dashboard-retry").hidden?$("dashboard-month"):$("dashboard-retry")).focus();
}

async function downloadDashboardPdf(){
 const button=$("dashboard-pdf-button"),label=button.textContent,year=$("dashboard-year").value,month=$("dashboard-month").value;
 button.disabled=true;button.textContent="PDF hazırlanıyor…";
 try{
  const response=await fetch(`/api/reports/summary/pdf?year=${encodeURIComponent(year)}&month=${encodeURIComponent(month)}`);
  if(response.status===401){location.href="/giris";return;}
  if(!response.ok){const result=await response.json().catch(()=>({}));throw new Error(result.error||"PDF raporu oluşturulamadı.");}
  const blob=await response.blob(),url=URL.createObjectURL(blob),link=document.createElement("a");
  link.href=url;link.download=`mali_ozet_${year}_${String(month).padStart(2,"0")}.pdf`;
  document.body.append(link);link.click();link.remove();
  setTimeout(()=>URL.revokeObjectURL(url),1500);
  notify("PDF raporu indirildi.");
 }catch(error){notify(error.message);}
 finally{button.disabled=false;button.textContent=label;}
}

async function downloadReport(path,fallbackName,button,busyLabel,doneMessage){
 const label=button?button.textContent:"";
 if(button){button.disabled=true;button.textContent=busyLabel;}
 try{
  const response=await fetch(path);
  if(response.status===401){location.href="/giris";return;}
  if(!response.ok){const result=await response.json().catch(()=>({}));throw new Error(result.error||"Dosya oluşturulamadı.");}
  const match=/filename="?([^";]+)"?/i.exec(response.headers.get("Content-Disposition")||"");
  const blob=await response.blob(),url=URL.createObjectURL(blob),link=document.createElement("a");
  link.href=url;link.download=match?match[1]:fallbackName;
  document.body.append(link);link.click();link.remove();
  setTimeout(()=>URL.revokeObjectURL(url),1500);
  notify(doneMessage);
 }catch(error){notify(error.message);}
 finally{if(button){button.disabled=false;button.textContent=label;}}
}
$("transactions-csv-button").addEventListener("click",event=>{
 const params=new URLSearchParams(),type=$("type-filter").value,month=$("month-filter").value;
 if(type)params.set("type",type); if(month)params.set("month",month);
 const query=params.toString();
 downloadReport(`/api/reports/transactions/export${query?`?${query}`:""}`,"hesap_islemler.csv",event.currentTarget,"Hazırlanıyor…","İşlemler CSV olarak indirildi.");
});
$("invoices-csv-button").addEventListener("click",event=>{
 if(invoiceFilterTimer)loadInvoices(true); // gecikmesi dolmamış arama listeye de hemen uygulansın
 downloadReport(`/api/reports/invoices/export${invoiceQuery()}`,"hesap_faturalar.csv",event.currentTarget,"Hazırlanıyor…","Faturalar CSV olarak indirildi.");
});

async function cancelInvoice(invoice){
 if(!confirm(`${invoice.invoice_number} numaralı fatura iptal edilsin mi?\nİptal edilen fatura düzenlenemez ve tahsilat alınamaz.`))return;
 try{
  const result=await api(`/api/invoices/${invoice.id}/cancel`,{method:"POST"});
  notify(result.message||"Fatura iptal edildi.");
  await loadInvoices();
  if(currentRoute==="dashboard")loadDashboard();
  openInvoiceDetail(invoice.id);
 }catch(error){notify(error.message);}
}
async function deleteInvoice(invoice){
 if(!confirm(`${invoice.invoice_number} numaralı fatura kalıcı olarak silinsin mi?\nBu işlem geri alınamaz.`))return;
 try{
  await api(`/api/invoices/${invoice.id}`,{method:"DELETE"});
  $("invoice-detail-dialog").close();
  notify("Fatura silindi.");
  await loadInvoices();
  if(currentRoute==="dashboard")loadDashboard();
 }catch(error){notify(error.message);}
}

async function deleteInvoicePayment(invoice,payment){
 if(!confirm(`${formatDate(payment.payment_date)} tarihli ${currency(payment.amount_cents)} tutarındaki tahsilat silinsin mi?\nİlgili gelir kaydı da kaldırılır ve fatura bakiyesi güncellenir.`))return;
 try{
  const result=await api(`/api/invoices/${invoice.id}/payments/${payment.id}`,{method:"DELETE"});
  notify(result.message||"Tahsilat silindi.");
  await loadInvoices();
  if(currentRoute==="dashboard")loadDashboard();
  if(currentRoute==="transactions")refreshRecords();
  openInvoiceDetail(invoice.id);
 }catch(error){notify(error.message);}
}

// Şifre değiştirme. Pencere her kapandığında alanlar temizlenir ve şifreler yeniden gizlenir.
let passwordVisit=0; // yanıt beklenirken pencere kapanırsa sonuç, sonradan açılan pencereye yazılmaz
function setPasswordVisible(toggle,visible){
 toggle.previousElementSibling.type=visible?"text":"password"; toggle.textContent=visible?"Gizle":"Göster";
 toggle.setAttribute("aria-label",`${toggle.dataset.field} ${visible?"gizle":"göster"}`);
}
const passwordToggles=document.querySelectorAll(".password-toggle");
passwordToggles.forEach(toggle=>toggle.addEventListener("click",()=>setPasswordVisible(toggle,toggle.previousElementSibling.type==="password")));
function showPasswordError(message,focusId){$("password-form-error").textContent=message;$(focusId).focus();}
$("password-button").addEventListener("click",()=>{$("password-dialog").showModal();$("password-current").focus();});
for(const id of ["password-close-dialog","password-cancel-dialog"])$(id).addEventListener("click",()=>$("password-dialog").close());
$("password-dialog").addEventListener("close",()=>{
 passwordVisit++; $("password-form").reset(); $("password-form-error").textContent="";
 passwordToggles.forEach(toggle=>setPasswordVisible(toggle,false)); $("password-button").focus();
});
$("password-form").addEventListener("submit",async event=>{
 event.preventDefault(); const button=$("password-save-button"); if(button.disabled)return;
 const current=$("password-current").value,next=$("password-new").value,visit=passwordVisit; $("password-form-error").textContent="";
 if(!current){showPasswordError("Mevcut şifrenizi girin.","password-current");return;}
 if([...next].length<8||next.length>128){showPasswordError("Yeni şifre 8-128 karakter olmalı.","password-new");return;}
 if(next===current){showPasswordError("Yeni şifre mevcut şifreyle aynı olamaz.","password-new");return;}
 if(next!==$("password-repeat").value){showPasswordError("Yeni şifreler eşleşmiyor.","password-repeat");return;}
 let result,failure; button.disabled=true; button.textContent="Kaydediliyor…";
 try{result=await api("/api/auth/password",{method:"POST",body:JSON.stringify({current_password:current,new_password:next})});}
 catch(error){failure=error;}
 finally{button.disabled=false;button.textContent="Şifreyi değiştir";}
 const waiting=visit===passwordVisit&&$("password-dialog").open;
 if(failure&&waiting){showPasswordError(failure.message,failure.status===403?"password-current":failure.status===400?"password-new":"password-save-button");return;}
 if(waiting)$("password-dialog").close();
 notify(failure?`Şifre değiştirilemedi: ${failure.message}`:result.message);
});

// Kurtarma kodu. Kod yalnızca pencerede durur; "Kodu sakladım" onayı verilmeden pencere kapanmaz.
const warnBeforeLeaving=event=>{event.preventDefault();event.returnValue="";};
function openRecoveryDialog(){$("recovery-dialog").showModal();$("recovery-password").focus();}
function showRecoveryCode(code){
 if(!$("recovery-dialog").open)$("recovery-dialog").showModal(); // beklerken kapatıldıysa: eski kod artık geçersiz, yenisi görülmeli
 $("recovery-form").reset(); $("recovery-form").hidden=$("recovery-close-dialog").hidden=true; $("recovery-code-panel").hidden=false;
 $("recovery-dialog-title").textContent="Kurtarma kodunuzu saklayın"; $("recovery-code-value").value=code;
 window.addEventListener("beforeunload",warnBeforeLeaving); $("recovery-code-value").focus(); $("recovery-code-value").select();
}
$("recovery-open").addEventListener("click",()=>{$("password-dialog").close();openRecoveryDialog();});
$("recovery-reminder-open").addEventListener("click",openRecoveryDialog);
for(const id of ["recovery-close-dialog","recovery-cancel-dialog"])$(id).addEventListener("click",()=>$("recovery-dialog").close());
function askToConfirmCode(){$("recovery-code-status").textContent="Kapatmadan önce kodu saklayıp “Kodu sakladım” kutusunu işaretleyin.";}
$("recovery-dialog").addEventListener("cancel",event=>{if($("recovery-code-value").value){event.preventDefault();askToConfirmCode();}});
$("recovery-dialog").addEventListener("close",()=>{
 // Tarayıcı ikinci Esc'de cancel olayını atlayabilir; kod onaylanmadıysa pencere geri açılır.
 if($("recovery-code-value").value){if(!$("recovery-dialog").open)$("recovery-dialog").showModal();$("recovery-code-value").focus();askToConfirmCode();return;}
 $("recovery-form").reset(); $("recovery-form-error").textContent=""; passwordToggles.forEach(toggle=>setPasswordVisible(toggle,false));
 $("recovery-form").hidden=$("recovery-close-dialog").hidden=false; $("recovery-code-panel").hidden=true;
 ($("recovery-reminder").hidden?$("password-button"):$("recovery-reminder-open")).focus();
});
$("recovery-form").addEventListener("submit",async event=>{
 event.preventDefault(); const button=$("recovery-save-button"),current=$("recovery-password").value; if(button.disabled)return;
 $("recovery-form-error").textContent="";
 if(!current){$("recovery-form-error").textContent="Mevcut şifrenizi girin.";$("recovery-password").focus();return;}
 let result,failure; button.disabled=true; button.textContent="Oluşturuluyor…";
 try{result=await api("/api/auth/recovery-code",{method:"POST",body:JSON.stringify({current_password:current})});}
 catch(error){failure=error;}
 finally{button.disabled=false;button.textContent="Kod oluştur";}
 if(!failure){setRecoveryState(true);$("recovery-reminder").hidden=true;showRecoveryCode(result.recovery_code);return;}
 if(!$("recovery-dialog").open){notify(`Kurtarma kodu oluşturulamadı: ${failure.message}`);return;}
 $("recovery-form-error").textContent=failure.message; (failure.status===403||failure.status===400?$("recovery-password"):button).focus();
});
$("recovery-code-copy").addEventListener("click",async()=>{
 try{await navigator.clipboard.writeText($("recovery-code-value").value);$("recovery-code-status").textContent="Kod kopyalandı.";}
 catch(error){$("recovery-code-status").textContent="Kod kopyalanamadı. Seçili kodu elle kopyalayın veya bir yere yazın.";$("recovery-code-value").focus();$("recovery-code-value").select();}
});
$("recovery-code-saved").addEventListener("change",event=>{$("recovery-code-done").disabled=!event.target.checked;});
$("recovery-code-done").addEventListener("click",()=>{
 $("recovery-code-value").value=""; $("recovery-code-status").textContent=""; $("recovery-code-saved").checked=false; $("recovery-code-done").disabled=true;
 window.removeEventListener("beforeunload",warnBeforeLeaving); setRecoveryState(true); $("recovery-dialog").close();
});
