"""A stored amount as text. Amounts are whole numbers of a currency's smallest unit."""
from decimal import Decimal

# ISO 4217. Every currency that is not listed has two.
DECIMALS = {
    0: "BIF CLP DJF GNF ISK JPY KMF KRW PYG RWF UGX UYI VND VUV XAF XOF XPF",
    3: "BHD IQD JOD KWD LYD OMR TND",
    4: "CLF UYW",
}
_KNOWN = {code: places for places, codes in DECIMALS.items() for code in codes.split()}


def decimals(currency):
    return _KNOWN.get(currency, 2)


def _format(amount, currency, comma=""):
    places = decimals(currency)
    return f"{Decimal(amount).scaleb(-places):{comma}.{places}f}"


def plain(amount, currency):
    """For a spreadsheet: `-35.00`."""
    return _format(amount, currency)


def text(amount, currency):
    """For people: `USD 1,234.50`."""
    return f"{currency} {_format(amount, currency, ',')}"
