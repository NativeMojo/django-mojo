"""Tax: every service passes the checks that each must pass, what is its own holds, and
`connect` finds the right keys."""
import datetime

from objict import objict

from testit import helpers as th
from tests.test_billing import _helpers as bt
from tests.test_billing import _stripe_tax as st
from tests.test_billing import _tax_suite as suite
from tests.test_billing._stripe_stand_in import KEY

RATES = [
    {"region": "XA-NO", "name": "Sales tax", "percent": "8.25"},
    {"region": "XA-SO", "name": "Sales tax", "percent": "10"},
    {"region": "XA-SO", "category": "software", "name": "Sales tax", "percent": "0", "zero_reason": "product_exempt"},
    {"region": "XA-ZE", "name": "Sales tax", "percent": "0", "zero_reason": "no_tax_here"},
    {"region": "XB", "name": "VAT", "percent": "20.00", "reverse_charge": True}]
ROUTES = {"calculate": "POST tax/calculations", "record": "POST tax/transactions/create_from_calculation",
          "reverse": "POST tax/transactions/create_reversal", "registrations": "GET tax/registrations"}
AUSTIN = {"line1": "1100 Congress Ave", "city": "Austin", "region": "TX", "postal_code": "78701", "country": "US"}


def _connect(kind, rates=(), transport=None, **row):
    from mojo.apps.billing.services import tax
    issuer = objict(pk=None, tax_provider=kind, tax_rates=list(rates))
    if row:
        row = objict(kind=kind, mode="test", keys_are_set=lambda: True, get_secret=lambda name: KEY, **row)
    return tax.connect(issuer, "test", row=row or None, transport=transport)


class FixedDriver:
    goods, software = "goods", "software"
    taxed, exempting = {"country": "XA", "region": "NO"}, {"country": "xa", "region": "so"}
    unregistered, untaxed = {"country": "XC"}, {"country": "XA", "region": "ZE"}
    vat, number = {"country": "XB", "region": "Anywhere"}, "XB123"
    regions = ["XA-NO", "XB"]

    def __init__(self):
        self.provider = _connect("fixed", RATES)

    def problems(self):
        return ()


class FakeDriver(FixedDriver):
    def __init__(self):
        from mojo.apps.billing.services.providers import fake
        from mojo.apps.billing.services.tax.fake import TaxSandbox
        account = fake.new_account().account_ref
        self.sandbox = TaxSandbox(account)
        self.provider = _connect("fake", RATES, account_ref=account)

    def problems(self):
        from mojo.apps.billing.services.tax.base import HELD
        for problem in HELD:
            self.sandbox.fail_next("calculate", problem)
            yield problem, {}

    def fail(self, name):
        self.sandbox.fail_next(name, "timeout_before")

    def lose(self, name):
        self.sandbox.fail_next(name, "timeout_after")


class StripeDriver:
    goods, software = st.GOODS, st.SOFTWARE
    taxed = AUSTIN
    exempting = {"region": "ca", "postal_code": "90012", "country": "US"}
    unregistered = {"region": "WA", "postal_code": "98104", "country": "US"}
    untaxed = {"region": "OR", "postal_code": "97204", "country": "US"}
    vat, number = {"postal_code": "EC1A 1BB", "country": "GB"}, "GB 123 4567 89"
    regions = ["US-CA", "US-TX"]

    def __init__(self):
        self.tax = st.TaxStandIn()
        self.tax.registered.append("GB")
        self.stripe = self.tax.stripe
        self.provider = _connect("stripe", transport=self.stripe, pk=1)

    def problems(self):
        for changed in ({"region": None}, {"region": "Texas"}, {"postal_code": ""}, {"country": ""}):
            yield "address_incomplete", {"address": {**AUSTIN, **changed}}
        yield "address_unknown", {"address": {**AUSTIN, "postal_code": "00000"}}
        yield "address_unknown", {"address": {"country": "KP"}}
        yield "place_mismatch", {"address": {**AUSTIN, "postal_code": "90012"}}
        yield "tax_number_invalid", {"tax_number": "GB12"}
        line = objict(ref=1, amount=100, category="txcd_12345678", is_shipping=False)
        yield "category_unknown", {"lines": [line]}
        yield "category_unknown", {"lines": [objict(line, category=st.GOODS),
                                             objict(line, ref=2, category=st.GOODS, is_shipping=True)]}
        yield "refused", {"lines": [objict(line, ref=ref, category=st.GOODS) for ref in range(101)]}
        self.tax.has_head_office = False
        yield "not_set_up", {}
        self.tax.has_head_office = True

    def fail(self, name):
        self.stripe.fail(on=ROUTES[name])

    def lose(self, name):
        self.stripe.lose(on=ROUTES[name])


def _run(driver):
    for check in suite.CHECKS:
        check(driver())


@th.django_unit_test("tax: every shared check, with rates of our own")
def test_suite_fixed(opts):
    _run(FixedDriver)


@th.django_unit_test("tax: every shared check, with the fake service")
def test_suite_fake(opts):
    _run(FakeDriver)


@th.django_unit_test("tax: every shared check, with Stripe Tax through the stand-in")
def test_suite_stripe(opts):
    _run(StripeDriver)


@th.django_unit_test("tax, own rates: a region before its country, then a category before any")
def test_category_order(opts):
    driver = FixedDriver()
    rows = [{"region": region, "category": category, "name": "Tax", "percent": percent}
            for region, category, percent in (("XA", "", "1"), ("XA", "software", "2"), ("XA-NO", "", "3"),
                                              ("XA-NO", "software", "4"))]
    for left, percents in ((4, ("4", "3")), (3, ("3", "3")), (2, ("2", "1")), (1, ("1", "1"))):
        driver.provider = _connect("fixed", rows[:left])
        found = [suite._ask(driver, driver.taxed, (kind, 1000)).lines[0].percent for kind in ("software", "goods")]
        assert tuple(found) == percents, f"with the first {left} rows software and goods have {found}"
    driver.provider = _connect("fixed", rows[2:])
    assert suite._ask(driver, driver.vat, ("goods", 1000)).lines[0].reason == "not_registered", "no row fits"
    assert suite._ask(driver, {"country": "XA", "region": "SO"}, ("goods", 1000)).lines[0].reason == \
        "not_registered", "nor one of another region"


@th.django_unit_test("tax, own rates: each rate is rounded once, and its odd cent goes where every other one does")
def test_rounding_by_rate(opts):
    driver = FixedDriver()
    driver.provider = _connect("fixed", [
        {"region": "XA", "name": "Sales tax", "percent": "8.2500"},
        {"region": "XA", "category": "software", "name": "Sales tax", "percent": "0.1234"}])
    answer = suite._ask(driver, driver.taxed, ("goods", 9333), ("software", 4667), ("shipping", 1500))
    assert [(line.tax, line.percent) for line in answer.lines] == [(770, "8.25"), (6, "0.1234"), (124, "8.25")], \
        f"894 over goods and shipping, and 5.76 on software: {answer.lines}"
    answer = suite._ask(driver, driver.taxed, *[("goods", 100)] * 3)
    assert [line.tax for line in answer.lines] == [9, 8, 8], f"the odd cent is on the first: {answer.lines}"
    answer = suite._ask(driver, driver.taxed, ("software", 400))
    assert suite._figures(answer) == [(0, 400, "0.1234", "too_small")], f"0.49 of a cent: {answer.lines}"


@th.django_unit_test("tax, Stripe: what is asked for goods, and for a service")
def test_stripe_request(opts):
    driver = StripeDriver()
    ships_from = {"city": "Sacramento", "region": "CA", "postal_code": "95814", "country": "US"}
    address = {"line1": "1100 Congress Ave", "city": "Austin", "state": "TX", "postal_code": "78701", "country": "US"}

    def asked(*lines, **values):
        suite._ask(driver, AUSTIN, *lines, ships_from=ships_from, **values)
        return driver.stripe.calls[-1]
    call = asked(*suite.SALE)
    assert call.params == {
        "currency": "usd", "customer_details": {"address": address, "address_source": "shipping"},
        "ship_from_details": {"address": {"city": "Sacramento", "state": "CA", "postal_code": "95814",
                                          "country": "US"}},
        "line_items": [{"reference": "1", "amount": "9333", "tax_code": st.GOODS, "tax_behavior": "exclusive"}],
        "shipping_cost": {"amount": "1500", "tax_behavior": "exclusive"},
        "expand": ["line_items.data.tax_breakdown", "shipping_cost.tax_breakdown"]}, f"goods: {call.params}"
    assert call.key is None, "a refusal would be kept under a key for a day"
    call = asked(("software", 4667), is_goods=False, is_exempt=True)
    assert call.params == {
        "currency": "usd", "customer_details": {
            "address": address, "address_source": "billing", "taxability_override": "customer_exempt"},
        "line_items": [{"reference": "1", "amount": "4667", "tax_code": st.SOFTWARE, "tax_behavior": "exclusive"}],
        "expand": ["line_items.data.tax_breakdown"]}, f"a service is not shipped from anywhere: {call.params}"
    for number, sent in (("gb 123456789", {"type": "gb_vat", "value": "GB123456789"}),
                         ("DE123456789", {"type": "eu_vat", "value": "DE123456789"}), ("CH123456", None), ("", None)):
        found = asked(("goods", 100), tax_number=number).params["customer_details"].get("tax_ids", [None])
        assert found == [sent], f"the number {number!r} is sent as {found}"


@th.django_unit_test("tax, Stripe: all the rates of a place are one rate, on the amount that is taxed")
def test_stripe_rates(opts):
    driver = StripeDriver()
    answer = suite._ask(driver, driver.exempting, ("goods", 10000), ("shipping", 1500))
    assert suite._figures(answer) == [(825, 10000, "8.25", ""), (0, 0, "0", "product_exempt")], \
        f"6 + 1.25 and twice 0.5, for the same district: {answer.lines}"
    answer = suite._ask(driver, AUSTIN, ("goods", 9333), ("software", 4667), ("shipping", 1500))
    assert suite._figures(answer) == [(770, 9333, "8.25", ""), (308, 3734, "8.25", ""), (124, 1500, "8.25", "")], \
        f"only 80% of software is taxed there: {answer.lines}"
    assert {line.name for line in answer.lines} == {"Sales Tax"}, f"one name: {answer.lines}"


@th.django_unit_test("tax, Stripe: the word that decides a zero, whatever level it is on")
def test_stripe_reasons(opts):
    from mojo.apps.billing.services.tax import stripe
    for words, reason in (
            (("not_subject_to_tax", "not_collecting"), "not_registered"),
            (("product_exempt", "not_collecting"), "product_exempt"),
            (("product_exempt_holiday", "standard_rated"), "product_exempt"),
            (("not_supported",), "not_supported"), (("zero_rated",), "zero_rated"),
            (("not_subject_to_tax", "standard_rated"), "too_small"), (("reduced_rated",), "too_small"),
            (("not_subject_to_tax", "not_subject_to_tax"), "no_tax_here")):
        found = stripe._reason([{"taxability_reason": word} for word in words])
        assert found == reason, f"{words} is {reason}, not {found}"


@th.django_unit_test("tax, Stripe: an incomplete address costs no call, and only one country needs a state")
def test_stripe_address(opts):
    driver = StripeDriver()
    for problem, changes in driver.problems():
        if problem != "address_incomplete":
            break
        suite._error(driver.provider.calculate, suite._part(driver, **changes))
    assert not driver.stripe.calls, f"nothing was asked: {driver.stripe.calls}"
    answer = suite._ask(driver, {"country": "GB"}, ("goods", 10000))
    assert suite._tax(answer) == 2000, f"a country alone is enough elsewhere: {answer.lines}"


@th.django_unit_test("tax, Stripe: a refused key is not an outage, and a refusal keeps Stripe's words for staff")
def test_stripe_answers(opts):
    from mojo.apps.billing.services.tax.base import TaxProblem, TaxUnavailable
    driver = StripeDriver()
    part = suite._part(driver, AUSTIN, *suite.SALE)
    for status, problem in ((401, "not_set_up"), (403, "not_set_up"), (None, "no_answer"), (409, "no_answer"),
                            (429, "no_answer"), (500, "no_answer")):
        for call in (lambda: driver.provider.calculate(part), driver.provider.registrations,
                     lambda: driver.provider.reverse("a", "b")):
            driver.stripe.fail(status)
            found = suite._error(call)
            assert found == ("TaxUnavailable", problem), f"{status}: {found}"
    driver.stripe.fail(400)
    try:
        driver.provider.calculate(part)
        raise AssertionError("it must be refused")
    except TaxProblem as err:
        assert (err.problem, err.detail, err.error_code, err.status) == (
            "refused", "Told to fail", "tax_problem", 422), f"{vars(err)}"
        assert "Told to fail" not in str(err), f"a customer can read this one: {err}"
    assert driver.stripe.calls[-1].name == "GET tax/settings", "it has a head office, so that is not the reason"
    assert (TaxUnavailable().error_code, TaxUnavailable().status) == ("tax_unavailable", 503), "and nobody knows"


@th.django_unit_test("tax, Stripe: a tax that is in none of our lines is never left out of the bill")
def test_stripe_fee(opts):
    driver = StripeDriver()
    driver.tax.fee = 31
    found = suite._error(driver.provider.calculate, suite._part(driver, AUSTIN, ("goods", 10000)))
    assert found == ("TaxProblem", "refused"), f"the customer would pay less than Stripe reports: {found}"


@th.django_unit_test("tax, Stripe: one record whatever is lost, with the date of the sale and Stripe's for a reversal")
def test_stripe_records(opts):
    driver = StripeDriver()
    answer = suite._ask(driver, AUSTIN, *suite.SALE)
    later = answer.at + datetime.timedelta(seconds=90)
    assert suite._error(driver.provider.record, "sale", answer.ref, later) == ("TaxUnavailable", "no_answer"), \
        "our clock is ahead: it works later"
    assert suite._error(driver.provider.record, "sale", "taxcalc_x", later) == ("TaxProblem", "refused"), "never"
    driver.tax.clock = 86400
    driver.stripe.lose(on=ROUTES["record"])
    assert suite._error(driver.provider.record, "sale", answer.ref, later), "lost"
    sale = driver.provider.record("sale", answer.ref, later)
    assert [(row["id"], row["posted_at"]) for row in driver.tax.transactions] == [(sale, int(later.timestamp()))], \
        f"one sale, on its own day: {driver.tax.transactions}"
    back = driver.provider.reverse("void", sale)
    assert back.posted_at - answer.at > datetime.timedelta(hours=23), \
        f"the reversal counts on the day that Stripe got it: {back.posted_at}"
    assert all(call.key is None for call in driver.stripe.calls), "a refusal would be kept under a key for a day"


@th.django_unit_test("tax, fake: what it holds, and an outage that lasts")
def test_fake_sandbox(opts):
    driver = FakeDriver()
    answer, sale = suite._sold(driver)
    driver.sandbox.set_down()
    for _ in range(2):
        assert suite._error(driver.provider.reverse, "void", sale) == ("TaxUnavailable", "no_answer"), "it stays down"
    driver.sandbox.set_down(False)
    driver.provider.reverse("void", sale)
    rows = [(row.reference, sum(line.net for line in row.lines), sum(line.tax for line in row.lines))
            for row in driver.sandbox.records()]
    assert rows[0][1:] == (10833, 894) and rows[1:] == [("void", -10833, -894)], f"both, in order: {rows}"
    assert driver.sandbox.calls() == ["calculate", "record"] + ["reverse"] * 3, f"{driver.sandbox.calls()}"
    early = suite._ask(driver, driver.taxed, *suite.SALE)
    before = early.at - datetime.timedelta(seconds=1)
    assert suite._error(driver.provider.record, "early", early.ref, before) == ("TaxProblem", "refused"), \
        "as at Stripe, a sale is not older than its calculation"


def _row(issuer, kind="stripe", mode="test", key=KEY, **fields):
    from mojo.apps.billing.models import BillingProvider
    row = BillingProvider(issuer=issuer, kind=kind, mode=mode, **fields)
    if key:
        row.set_secret("api_key", key)
    row.save()
    return row


def _problem(*args, **kwargs):
    from mojo.apps.billing.services import tax
    return suite._error(lambda: tax.connect(*args, **kwargs))


@th.django_unit_test("tax: connect takes the business's own keys of that kind, the active ones first")
def test_connect_row(opts):
    from mojo.apps.billing.services import tax
    w = bt.World(opts, "tax-connect")
    issuer, other = w.issuer, w.new_issuer()
    issuer.tax_provider, issuer.tax_rates = "stripe", []
    _row(other)
    assert _problem(issuer, "test") == ("TaxUnavailable", "not_set_up"), "another business's keys are not ours"
    w.provider()        # pays through the fake one, which stays the active provider
    _row(issuer, key=None, is_active=False)
    assert _problem(issuer, "test") == ("TaxUnavailable", "not_set_up"), "no keys yet"
    first, second = _row(issuer, is_active=False), _row(issuer, is_active=False)
    _row(issuer, key=None, is_active=False)
    assert tax.connect(issuer, "test").row == second, "the newest with keys, also when it takes no payments"
    first.kind = "fake"
    assert tax.connect(issuer, "test", row=first).__class__.__name__ == "FakeTax", \
        "an earlier sale goes through its own keys, whatever the business uses today"
    for provider in tax.BillingProvider.objects.filter(issuer=issuer, is_active=True):
        provider.is_active = False
        provider.save()
    active = _row(issuer)
    _row(issuer, is_active=False)
    assert tax.connect(issuer, "test").row == active, "the active one is first"
    issuer.tax_provider = "nobody"
    assert bt.refusal(tax.connect, issuer, "test") == "invalid_field", "an unknown service"
    issuer.tax_provider = "fixed"
    assert tax.connect(issuer, "live").row is None, "rates of its own need no keys"


@th.django_unit_test("tax: live needs the live switch, and the fake one its own and test money")
def test_connect_switches(opts):
    from mojo.apps.billing.services import tax
    w = bt.World(opts, "tax-switch")
    w.issuer.tax_provider, w.issuer.tax_rates = "stripe", []
    live = _row(w.issuer, mode="live")
    for switch, expected in ((None, ("TaxUnavailable", "not_set_up")), (False, ("TaxUnavailable", "not_set_up")),
                             (True, None)):
        for row in (None, live):
            found = _problem(w.issuer, "live", row=row, live_enabled=switch)
            assert found == expected, f"live with the switch {switch}: {found}"
    _row(w.issuer)
    assert _problem(w.issuer, "test", live_enabled=False) is None, "test money does not need it"
    w.issuer.tax_provider = "fake"
    w.provider(issuer=w.new_issuer())
    fake = _row(w.issuer, kind="fake", is_active=False, account_ref="facct_x")
    assert _problem(w.issuer, "test") is None, "the test project allows the fake one"
    assert _problem(w.issuer, "test", fake_allowed=False) == ("TaxUnavailable", "not_set_up"), "its switch is off"
    fake.mode = "live"
    assert _problem(w.issuer, "live", row=fake, live_enabled=True) == ("TaxUnavailable", "not_set_up"), \
        "never live money"


@th.django_unit_test("tax: every service writes every call it has")
def test_interface(opts):
    from mojo.apps.billing.services import tax
    from mojo.apps.billing.services.tax.base import TaxProvider
    calls = ("_calculate", "_registrations", "_record", "_reverse")
    for kind in tax.TAX_PROVIDERS:
        cls = tax.find_class(kind)
        missing = [name for name in calls[:4 if cls.is_remote else 2]
                   if getattr(cls, name) is getattr(TaxProvider, name)]
        assert not missing, f"{kind} does not write {missing}"
