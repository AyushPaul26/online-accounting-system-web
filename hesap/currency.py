"""Currencies, exchange rates and the lira equivalent of an amount.

Rates are typed by the user and stored as whole ten-thousandths: 325000 means
that one unit costs 32,5000 TL. Reports add up lira equivalents only.
"""


BASE_CURRENCY = "TRY"
CURRENCIES = (BASE_CURRENCY, "USD", "EUR", "GBP")  # aynı liste schema.sql, init_db.py ve app.js içinde de vardır
RATE_ONE = 10_000
MAX_RATE_E4 = 10_000 * RATE_ONE
STALE_PAGE_ERROR = "Bu kayıt döviz cinsinden, ama para birimi gönderilmedi. Sayfayı yenileyip tekrar deneyin."


def to_try(cents, rate_e4):
    """Lira equivalent in kuruş, rounded half up."""
    return (cents * rate_e4 + RATE_ONE // 2) // RATE_ONE


def limited_try(cents, rate_e4, maximum):
    """``to_try`` that raises ValueError when the result cannot be stored."""
    result = to_try(cents, rate_e4)
    if result < 1:
        raise ValueError("Tutarın TL karşılığı en az 1 kuruş olmalıdır.")
    if result > maximum:
        raise ValueError("Tutarın TL karşılığı izin verilen üst sınırı aşıyor.")
    return result


def validate_rate(rate_e4, currency):
    """Return the rate; lira needs none, so only 1 is accepted for it."""
    if currency == BASE_CURRENCY:
        if rate_e4 is not None and (type(rate_e4) is not int or rate_e4 != RATE_ONE):
            raise ValueError("TL tutarlar için kur girilmez.")
        return RATE_ONE
    if type(rate_e4) is not int or not 0 < rate_e4 <= MAX_RATE_E4:
        raise ValueError(f"Kur, 1 {currency} için 0,0001 ile 10.000 TL arasında ve en fazla dört ondalıklı olmalıdır.")
    return rate_e4


def validate_currency(payload):
    """Return (currency, rate) of a record; without a currency it is in lira."""
    currency = payload.get("currency", BASE_CURRENCY)
    if not isinstance(currency, str) or currency not in CURRENCIES:
        raise ValueError("Para birimi TRY, USD, EUR veya GBP olmalıdır.")
    return currency, validate_rate(payload.get("exchange_rate_e4"), currency)


def fmt_rate(rate_e4):
    """Two to four decimals: 32,50 or 32,1234."""
    whole, rest = divmod(rate_e4, RATE_ONE)
    decimals = f"{rest:04}"
    return f"{whole:,}".replace(",", ".") + "," + decimals[:2] + decimals[2:].rstrip("0")
