"""Amounts as text, in each currency's own number of decimals."""
from testit import helpers as th


@th.django_unit_test("money: text for people and for spreadsheets")
def test_text(opts):
    from mojo.apps.billing.services import money
    for amount, currency, plain, text in (
            (123450, "USD", "1234.50", "USD 1,234.50"), (-3500, "USD", "-35.00", "USD -35.00"),
            (5, "EUR", "0.05", "EUR 0.05"), (0, "USD", "0.00", "USD 0.00"),
            (10 ** 12, "USD", "10000000000.00", "USD 10,000,000,000.00"),
            (3500, "JPY", "3500", "JPY 3,500"), (0, "JPY", "0", "JPY 0"),
            (1234567, "KWD", "1234.567", "KWD 1,234.567"), (-5, "KWD", "-0.005", "KWD -0.005"),
            (12345, "CLF", "1.2345", "CLF 1.2345")):
        got = money.plain(amount, currency), money.text(amount, currency)
        assert got == (plain, text), f"{amount} {currency}: expected {(plain, text)}, got {got}"
    found = [money.decimals(currency) for currency in ("USD", "HUF", "KRW", "TND", "UYW")]
    assert found == [2, 2, 0, 3, 4], f"decimals of USD, HUF, KRW, TND and UYW: {found}"
