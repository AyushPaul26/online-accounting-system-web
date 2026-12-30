"""HTML pages and static files. Every file has its own route; nothing else can be downloaded."""

from flask import Blueprint, redirect, send_from_directory

from hesap.config import ROOT
from hesap.security import has_valid_session


bp = Blueprint("pages", __name__)


@bp.get("/")
def index():
    if not has_valid_session():
        return redirect("/giris")
    return send_from_directory(ROOT, "index.html")


@bp.get("/giris")
def login_page():
    if has_valid_session():
        return redirect("/")
    return send_from_directory(ROOT, "login.html")


@bp.get("/styles.css")
def styles():
    return send_from_directory(ROOT, "styles.css")


@bp.get("/app.js")
def script():
    return send_from_directory(ROOT, "app.js")


@bp.get("/login.js")
def login_script():
    return send_from_directory(ROOT, "login.js")


@bp.get("/favicon.svg")
@bp.get("/favicon.ico")
def favicon():
    # Tarayıcılar /favicon.ico adresini kendiliğinden de ister; ikisi de aynı SVG simgeyi döner.
    return send_from_directory(ROOT, "favicon.svg", mimetype="image/svg+xml", max_age=86400)


@bp.get("/vendor/chart.umd.js")
def chart_library():
    # Chart.js yerel olarak sunulur; sunum sırasında internet bağlantısı gerekmez.
    return send_from_directory(ROOT / "vendor", "chart.umd.js", max_age=86400)


@bp.get("/back.jpg")
def login_background():
    # Dosya uzantısı .jpg olsa da içeriği AVIF olduğu için MIME türü açıkça verilir.
    return send_from_directory(ROOT, "back.jpg", mimetype="image/avif", max_age=86400)
