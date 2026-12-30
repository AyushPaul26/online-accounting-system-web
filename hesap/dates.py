"""Today's date in Turkey and the Turkish month names."""

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


MONTH_NAMES_TR = [
    "Ocak", "Şubat", "Mart", "Nisan", "Mayıs", "Haziran",
    "Temmuz", "Ağustos", "Eylül", "Ekim", "Kasım", "Aralık"
]


def load_app_timezone():
    try:
        return ZoneInfo("Europe/Istanbul")
    except ZoneInfoNotFoundError:
        # Windows'ta tzdata paketi kurulu değilse; Türkiye 2016'dan beri sabit UTC+3 kullanıyor.
        return timezone(timedelta(hours=3), "Europe/Istanbul")


APP_TIMEZONE = load_app_timezone()


def today_local():
    """Today's date in Turkey, whatever time zone the server runs in."""
    return datetime.now(APP_TIMEZONE).date()


def validate_month(text):
    """Return ``text`` when it is a real month as YYYY-MM; raise ValueError otherwise."""
    try:
        if date.fromisoformat(f"{text}-01").isoformat() == f"{text}-01":
            return text
    except ValueError:
        pass
    raise ValueError("Ay YYYY-AA biçiminde olmalıdır.")


def validate_date(text, message):
    """Return ``text`` when it is a real date as YYYY-MM-DD; raise ValueError with ``message`` otherwise."""
    try:
        if date.fromisoformat(text).isoformat() == text:
            return text
    except ValueError:
        pass
    raise ValueError(message)


def date_text(iso_date):
    """2026-01-31 as 31.01.2026."""
    year, month, day = iso_date.split("-")
    return f"{day}.{month}.{year}"
