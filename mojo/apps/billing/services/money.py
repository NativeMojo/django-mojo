"""A stored amount as text. Amounts are whole numbers of a currency's smallest unit."""
from decimal import ROUND_HALF_UP, Decimal

# ISO 4217. Every currency that is not listed has two.
DECIMALS = {
    0: "BIF CLP DJF GNF ISK JPY KMF KRW PYG RWF UGX UYI VND VUV XAF XOF XPF",
    3: "BHD IQD JOD KWD LYD OMR TND",
    4: "CLF UYW",
}
SIGNS = {"USD": "$", "EUR": "€", "GBP": "£"}     # other dollars and pounds show their code
_KNOWN = {code: places for places, codes in DECIMALS.items() for code in codes.split()}


def decimals(currency):
    return _KNOWN.get(currency, 2)


def convert(amount, currency, to, rate):
    """`amount` in the currency `to`. `rate` is text: what one of `currency` is worth."""
    found = Decimal(amount).scaleb(decimals(to) - decimals(currency)) * Decimal(rate)
    return int(found.quantize(Decimal(1), ROUND_HALF_UP))


def _format(amount, currency, comma=""):
    places = decimals(currency)
    return f"{Decimal(amount).scaleb(-places):{comma}.{places}f}"


def plain(amount, currency):
    """For a spreadsheet: `-35.00`."""
    return _format(amount, currency)


def cell(text):
    """Text for a spreadsheet, which would run one that starts like this as a formula."""
    return f"'{text}" if text.startswith(("=", "+", "-", "@", "\t", "\r", "\n")) else text


def short(amount, currency):
    """For people, in an email: `$1,234.50`, or `CAD 1,234.50`."""
    sign, amount = "−" if amount < 0 else "", abs(amount)
    return sign + (f"{SIGNS[currency]}{_format(amount, currency, ',')}" if currency in SIGNS
                   else text(amount, currency))


def text(amount, currency):
    """For people: `USD 1,234.50`."""
    return f"{currency} {_format(amount, currency, ',')}"
