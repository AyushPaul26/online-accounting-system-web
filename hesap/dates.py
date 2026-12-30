"""Today's date in Turkey."""

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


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
