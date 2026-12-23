"""Stripe Tax itself: the shared suite, and the worked cases that only Stripe can prove.

The sandbox needs a head office, and registrations in Texas and California. The checks with
VAT are skipped until somebody adds one for the United Kingdom there. Each run leaves some
sales and reversals in the sandbox's tax reports."""
import uuid

import requests
from objict import objict

from testit import TestitSkip
from testit import helpers as th
from tests.test_billing import _tax_suite as suite
from tests.test_billing import tax as stand_in
from tests.test_billing_stripe_sandbox import sandbox_key


class Transport:
    """Calls Stripe, unless the test said that the next call of a route gets no answer."""

    def __init__(self):
        self.next = {}

    def __call__(self, method, url, **fields):
        from mojo.apps.billing.services.stripe_api import API_URL
        how = self.next.pop(f"{method} {url.removeprefix(API_URL)}", None)
        if how == "fail":
            raise requests.ReadTimeout("Told to fail")
        response = requests.request(method, url, **fields)
        if how == "lose":
            raise requests.ReadTimeout("Told to lose the answer")
        return response


class SandboxDriver(stand_in.StripeDriver):
    vat = None

    def __init__(self):
        from mojo.apps.billing.services import tax
        key = sandbox_key()
        row = objict(kind="stripe", mode="test", pk=None, keys_are_set=lambda: True, get_secret=lambda name: key)
        self.transport = Transport()
        self.provider = tax.connect(objict(tax_rates=[]), "test", row=row, transport=self.transport)

    def problems(self):
        """Only what was seen at Stripe. Its head office cannot be taken away for a test."""
        line = objict(ref=1, amount=100, category="txcd_12345678", is_shipping=False)
        # Without a street. With one, Stripe finds the place by it and passes over the postal code.
        place = {"country": "US", "region": "TX"}
        yield "address_unknown", {"address": {**place, "postal_code": "00000"}}
        yield "address_unknown", {"address": {"country": "KP"}}
        yield "place_mismatch", {"address": {**place, "postal_code": "90012"}}
        yield "tax_number_invalid", {"tax_number": "GB12", "address": stand_in.StripeDriver.vat}
        yield "category_unknown", {"lines": [line]}
        yield "refused", {"lines": [objict(line, ref=ref, category=self.goods) for ref in range(101)]}

    def fail(self, name):
        self.transport.next[stand_in.ROUTES[name]] = "fail"

    def lose(self, name):
        self.transport.next[stand_in.ROUTES[name]] = "lose"

    def read(self, ref):
        """A sale or a reversal as Stripe holds it."""
        return self.provider.api.get(f"tax/transactions/{ref}", expand=["line_items"])


def _amounts(held):
    """[amount, tax] of each line, and of the shipping at the end."""
    return [[row["amount"], row["amount_tax"]]
            for row in [*held["line_items"]["data"], held["shipping_cost"]] if row]


@th.django_unit_test("Stripe Tax: every shared check")
@th.requires_extra("stripe_sandbox")
def test_suite(opts):
    for check in suite.CHECKS:
        check(SandboxDriver())


@th.django_unit_test("Stripe Tax: goods and their shipping, 825 and 124")
@th.requires_extra("stripe_sandbox")
def test_goods_and_shipping(opts):
    driver = SandboxDriver()
    answer = suite._ask(driver, driver.taxed, ("goods", 10000), ("shipping", 1500))
    assert suite._figures(answer) == [(825, 10000, "8.25", ""), (124, 1500, "8.25", "")], f"{answer.lines}"


@th.django_unit_test("Stripe Tax, case 1: goods and a service in two places are two sales")
@th.requires_extra("stripe_sandbox")
def test_two_parts(opts):
    driver = SandboxDriver()
    goods = suite._ask(driver, driver.taxed, *suite.SALE)
    service = suite._ask(driver, driver.exempting, ("software", 4667), is_goods=False)
    assert suite._figures(goods) == [(770, 9333, "8.25", ""), (124, 1500, "8.25", "")], f"{goods.lines}"
    assert suite._figures(service) == [(0, 0, "0", "product_exempt")], f"{service.lines}"
    name = uuid.uuid4().hex
    for key, answer, expected in (("goods", goods, [[9333, 770], [1500, 124]]), ("service", service, [[4667, 0]])):
        held = driver.read(driver.provider.record(f"{name}-{key}", answer.ref, answer.at))
        assert (held["type"], held["reference"], held["posted_at"], _amounts(held)) == (
            "transaction", f"{name}-{key}", int(answer.at.timestamp()), expected), f"what Stripe holds: {held}"


@th.django_unit_test("Stripe Tax: a sale or a reversal whose answer was lost is found again, and is there once")
@th.requires_extra("stripe_sandbox")
def test_lost_answer(opts):
    driver, name = SandboxDriver(), uuid.uuid4().hex
    answer = suite._ask(driver, driver.taxed, *suite.SALE)
    calls = {"record": lambda: driver.provider.record(name, answer.ref, answer.at),
             "reverse": lambda: driver.provider.reverse(f"{name}-void", sale).ref}
    for call, work in calls.items():
        driver.lose(call)
        assert suite._error(work) == ("TaxUnavailable", "no_answer"), f"{call} was lost"
        found = work()
        assert found == work(), f"{call} makes one record, however often it is sent"
        if call == "record":
            sale = found
    assert driver.read(found)["reversal"]["original_transaction"] == sale, "the reversal is of that sale"


@th.django_unit_test("Stripe Tax, cases 3 and 8: a part, then the rest, and a void, all as billing worked them out")
@th.requires_extra("stripe_sandbox")
def test_reversals(opts):
    driver = SandboxDriver()
    answer, sale = suite._sold(driver)
    goods, shipping = answer.lines
    for lines, expected in (
            ([suite._back(goods, 3111, 257)], [[-3111, -257]]),
            ([suite._back(goods, 6222, 513), suite._back(shipping, 1500, 124, True)], [[-6222, -513], [-1500, -124]])):
        held = driver.read(driver.provider.reverse(uuid.uuid4().hex, sale, lines).ref)
        assert (held["type"], _amounts(held)) == ("reversal", expected), f"Stripe keeps our own split: {held}"
    answer, sale = suite._sold(driver, ("goods", 10000))
    back = driver.provider.reverse(uuid.uuid4().hex, sale)
    held = driver.read(back.ref)
    assert (_amounts(held), held["posted_at"]) == ([[-10000, -825]], int(back.posted_at.timestamp())), \
        f"all of it, on the day that Stripe got it: {held}"


@th.django_unit_test("Stripe Tax, case 9: a business customer with a number accounts for the VAT itself")
@th.requires_extra("stripe_sandbox")
def test_uk(opts):
    driver = SandboxDriver()
    if "GB" not in driver.provider.registrations():
        raise TestitSkip("the sandbox has no registration in the United Kingdom")
    driver.vat = stand_in.StripeDriver.vat
    suite.check_tax_number(driver)
