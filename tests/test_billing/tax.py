"""Tax: every service passes the checks that each must pass, what is its own holds,
`connect` finds the right keys, and a draft gets its tax before it is issued."""
import datetime

from objict import objict

from testit import helpers as th
from tests.test_billing import _helpers as bt
from tests.test_billing import _stripe_tax as st
from tests.test_billing import _tax_suite as suite
from tests.test_billing._stripe_stand_in import KEY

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
        self.provider = _connect("fixed", bt.TAX_RATES)

    def problems(self):
        return ()


class FakeDriver(FixedDriver):
    def __init__(self):
        from mojo.apps.billing.services.providers import fake
        from mojo.apps.billing.services.tax.fake import TaxSandbox
        account = fake.new_account().account_ref
        self.sandbox = TaxSandbox(account)
        self.provider = _connect("fake", bt.TAX_RATES, account_ref=account)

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
    w = bt.World(opts, "tax-connect", tax_provider="stripe")
    issuer, other = w.issuer, w.new_issuer()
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


# ---- the tax of an invoice ----

NORTH, SOUTH = {"country": "XA", "region": "NO"}, {"country": "XA", "region": "SO"}
VAT, ELSEWHERE = {"country": "XB", "city": "Aston"}, {"country": "XC"}
STAND = {"description": "Stand", "quantity": 1, "unit_amount": 10000}
SOFTWARE = {"description": "Software", "kind": "charge", "quantity": 1, "unit_amount": 5000, "tax_category": "software"}
TEN_OFF = {"name": "Ten off", "fixed_amount": 1000, "covers": ["item", "charge"], "reason": "Fair"}


def _lines(invoice):
    return [(line.net_amount, line.tax_amount, line.zero_tax_reason, line.tax_part) for line in invoice.lines.all()]


def _records(invoice, *fields):
    from mojo.apps.billing.models import TaxRecord
    return list(TaxRecord.objects.filter(invoice=invoice).order_by("pk").values_list(*fields or ("reference", "status")))


def _calls(w):
    """What the tax service was asked, without what the payment side of its keys was."""
    return [name for name in w.tax.calls() if name != "check_connection"]


def _tax_of(invoice):
    return invoice.tax_status, invoice.tax_problem, invoice.tax_amount, invoice.total_amount


@th.django_unit_test("tax, case 1: goods and a service in two places are two calculations, on the discounted prices")
def test_two_places(opts):
    from mojo.apps.billing.services import invoices
    w = bt.World(opts, "tax-places", tax="fake")
    w.option(amount=1500)
    account = w.account(mode="test", billing_address=SOUTH, shipping_address=NORTH)
    sale = dict(lines=[STAND, SOFTWARE], discounts=[TEN_OFF], shipping={"option": "ground"})
    seen = invoices.preview(account, **sale)
    draft = invoices.create_invoice(account, **sale)
    assert _tax_of(draft) == ("needed", "", 0, 15500), f"a draft made in Python is before tax: {_tax_of(draft)}"
    bill = invoices.issue(draft)
    assert _lines(bill) == [(9333, 770, "", "goods"), (4667, 0, "product_exempt", "service"), (1500, 124, "", "goods")], \
        f"each line at its own place: {_lines(bill)}"
    assert _tax_of(bill) == ("ready", "", 894, 16394) and not bill.tax_warning, f"{_tax_of(bill)}"
    rows = [{"name": "Sales tax", "percent": "8.25", "taxable_amount": 10833, "amount": 894}]
    assert bill.tax_rows() == rows, f"one row for each rate: {bill.tax_rows()}"
    assert (seen["tax_status"], seen["tax_amount"], seen["total_amount"], seen["taxes"]) == ("ready", 894, 16394, rows), \
        f"the preview said the same: {seen}"
    assert [line["tax_amount"] for line in seen["lines"]] == [770, 0, 124], f"on each line too: {seen['lines']}"
    parts = bill.tax_facts["parts"]
    assert [(part["key"], part["region"], part["provider"]) for part in parts] == [
        ("goods", "XA-NO", w.tax.row.pk), ("service", "XA-SO", w.tax.row.pk)], f"what was asked: {parts}"
    assert _records(bill, "reference", "kind", "status", "calculation_ref") == [
        (f"{bill.uuid}-{part['key']}", "sale", "waiting", part["calculation_ref"]) for part in parts], \
        f"one record for each: {_records(bill)}"
    assert _calls(w) == ["calculate"] * 4 and not w.tax.records(), "issue calls no service, and records nothing yet"
    bt.assert_books(account)


@th.django_unit_test("tax, case 2: a discount is shared with a line that nobody taxes")
def test_discount_untaxed(opts):
    from mojo.apps.billing.services import invoices
    w = bt.World(opts, "tax-discount", tax="fake")
    account = w.account(mode="test", billing_address=NORTH)
    bill = invoices.issue(invoices.create_invoice(
        account, [STAND, {**SOFTWARE, "tax_category": "nontaxable"}], discounts=[TEN_OFF]))
    assert (_lines(bill), bill.total_amount) == ([(9333, 770, "", "goods"), (4667, 0, "nontaxable", "")], 14770), \
        f"{_lines(bill)}"
    assert [row[0] for row in _records(bill)] == [f"{bill.uuid}-goods"], "the same place is one record"
    free = invoices.issue(invoices.create_invoice(account, [{**STAND, "unit_amount": 0}]))
    assert (_lines(free), free.tax_status, _records(free)) == ([(0, 0, "no_amount", "")], "ready", []), \
        "nothing to ask about, and it is ready all the same"
    assert _calls(w) == ["calculate"], f"{_calls(w)}"
    bt.assert_books(account)


@th.django_unit_test("tax, case 4: a part month, in the category of its plan")
def test_part_month(opts):
    from mojo.apps.billing.models import Invoice
    from mojo.apps.billing.services import invoices, subscriptions, taxes
    w = bt.World(opts, "tax-month", tax="fixed")
    plan = w.plan(calendar_month=True, tax_category="software")
    for address, line, total in ((VAT, (7026, 1405, "", "service"), 8431),
                                 (SOUTH, (7026, 0, "product_exempt", "service"), 7026)):
        account = w.account(billing_address=address)
        row = w.subscribe(account, plan, "2037-01-10")
        subscriptions.cancel(row, ends_on="2037-02-01", today=datetime.date(2037, 1, 10))
        w.run(account, "2037-02-01")
        draft = taxes.prepare(Invoice.objects.get(account=account))
        assert (_lines(draft), draft.total_amount) == ([line], total), f"22 of 31 days: {_lines(draft)}"
        assert _records(invoices.issue(draft)) == [], "rates of its own report to nobody"
        bt.assert_books(account)


@th.django_unit_test("tax, case 5: where the business is not registered there is no tax, and staff are warned")
def test_not_registered_warns(opts):
    from mojo.apps.billing.models import Invoice
    from mojo.apps.billing.services import invoices
    w = bt.World(opts, "tax-warn", tax="fixed")
    group = w.group()
    account = w.account(group, billing_address=ELSEWHERE)
    bill = invoices.issue(invoices.create_invoice(account, [STAND]))
    assert (_lines(bill), bill.total_amount, bill.tax_warning) == ([(10000, 0, "not_registered", "goods")], 10000, True), \
        f"{_lines(bill)}"
    exempt = invoices.issue(invoices.create_invoice(w.account(group, issuer=w.issuer, currency="EUR",
                                                              billing_address=SOUTH), [SOFTWARE]))
    assert not exempt.tax_warning, "a zero that is right is no warning"
    staff = w.staff("view_billing").get("invoice", tax_warning="true", issuer=w.issuer.pk).json["data"]
    assert [row["id"] for row in staff] == [bill.pk], f"staff can list them: {staff}"
    caller = w.signed_in(w.member(group, "view_account_billing"))
    shown = [caller.get(f"my/invoice/{row.uuid}").json["data"]["lines"][0]["zero_tax_reason"] for row in (bill, exempt)]
    assert shown == ["", "product_exempt"], f"the customer is not told that nobody registered: {shown}"
    assert Invoice.objects.get(pk=bill.pk).tax_rows() == [], "no tax, no row"


@th.django_unit_test("tax, case 9: a tax number counts once staff confirmed it, and a new one is not confirmed")
def test_tax_number(opts):
    from mojo.apps.billing.models import BillingEvent
    from mojo.apps.billing.services import invoices
    w = bt.World(opts, "tax-number", tax="fixed", tax_ids=[{"name": "VAT", "value": "XB999"}])
    account, staff = w.account(billing_address=VAT), w.staff()
    path = f"account/{account.pk}"

    def bill():
        return invoices.issue(invoices.create_invoice(account, [{**SOFTWARE, "unit_amount": 10000}]))
    taxed = [(10000, 2000, "", "service")]
    assert _lines(bill()) == taxed, "without a number"
    got = staff.post(path, {"confirm_tax_number": bt.action(account, reason="x")})
    assert bt.answer(got) == (409, "wrong_state"), f"nothing to confirm: {got.json}"
    got = staff.post(path, {"tax_number": "XB123", "tax_number_confirmed": True, "expected_revision": bt.fresh(account).revision})
    assert got.json["data"]["tax_number_confirmed"] is False, f"it is not confirmed by typing it in: {got.json}"
    assert _lines(bill()) == taxed, "so it does not count yet"
    assert bt.answer(staff.post(path, {"confirm_tax_number": bt.action(account)}))[1] == "invalid_field", "say how"
    got = staff.post(path, {"confirm_tax_number": bt.action(account, reason="Looked it up")})
    assert got.status_code == 200 and bt.fresh(account).tax_number_confirmed, f"confirmed: {got.json}"
    event = BillingEvent.objects.get(account=account, kind="account.tax_number_confirmed")
    assert (event.reason, event.data["tax_number"]) == ("Looked it up", "XB123"), f"who and why is kept: {event.data}"
    free = bill()
    assert (_lines(free), free.total_amount) == ([(10000, 0, "reverse_charge", "service")], 10000), f"{_lines(free)}"
    assert (free.bill_to["tax_number"], free.issued_by_profile["tax_ids"], free.tax_words()) == (
        "XB123", [{"name": "VAT", "value": "XB999"}], ["Reverse charge: the customer accounts for the tax."]), \
        "both numbers and the note are on it"
    staff.post(path, {"name": "New name", "expected_revision": bt.fresh(account).revision})
    assert bt.fresh(account).tax_number_confirmed, "another change keeps it"
    staff.post(path, {"tax_number": "XB124", "expected_revision": bt.fresh(account).revision})
    last = bill()
    assert (_lines(last), last.tax_words(), last.bill_to["tax_number"]) == (taxed, [], "XB124"), \
        f"a new number must be confirmed again: {_lines(last)}"
    assert bt.fresh(free).bill_to["tax_number"] == "XB123", "an issued bill keeps what it was issued with"


@th.django_unit_test("tax: an exemption counts in its place, and the bill keeps which one it was")
def test_exemption_is_used(opts):
    from mojo.apps.billing.models import TaxExemption
    from mojo.apps.billing.services import invoices
    w = bt.World(opts, "tax-exempt", tax="fixed")
    account, today = w.account(), w.issuer.local_day()
    first, second = (TaxExemption.objects.create(
        account=account, region=region, reason="Reseller", certificate_number="C-SECRET", starts_on=today, expires_on=today)
        for region in ("XA-NO", "XB"))
    for place, exemption in ((NORTH, first), (SOUTH, None), (VAT, second)):
        bill = invoices.issue(invoices.create_invoice(account, [STAND], ship_to=place))
        assert (bill.lines.get().zero_tax_reason, bill.tax_facts["parts"][0]["exemption"]) == (
            ("customer_exempt", exemption.pk) if exemption else ("", None)), f"{place}: {bill.tax_facts}"
        assert "C-SECRET" not in str(bill.tax_facts), "never its number"


@th.django_unit_test("tax, case 12: the facts of a VAT invoice, with its tax in other currencies too")
def test_vat_facts(opts):
    from mojo.apps.billing.models import IssuerProfile
    from mojo.apps.billing.services import invoices
    rates = [{"country": "XB", "from": "USD", "to": "GBP", "rate": "0.8"},
             {"country": "XB", "from": "USD", "to": "JPY", "rate": "150"},
             {"country": "XB", "from": "EUR", "to": "GBP", "rate": "0.9"},
             {"country": "XA", "from": "USD", "to": "GBP", "rate": "0.7"}]
    w = bt.World(opts, "tax-facts", tax="fixed", tax_exchange_rates=rates)
    account = w.account(billing_address=VAT)
    bill = invoices.issue(invoices.create_invoice(account, [{**SOFTWARE, "unit_amount": 10000}], supplied_on="2026-11-30"))
    IssuerProfile.objects.filter(pk=w.issuer.pk).update(tax_exchange_rates=[], tax_provider="")
    bill = bt.fresh(bill)
    assert bill.tax_facts["converted"] == [
        {"country": "XB", "currency": "GBP", "rate": "0.8", "amount": 1600},
        {"country": "XB", "currency": "JPY", "rate": "150", "amount": 3000}], f"{bill.tax_facts}"
    assert (bill.total_amount, bill.balance_amount) == (12000, 12000), "it changes nothing that is owed"
    line = bill.lines.get()
    assert (line.tax_name, line.tax_percent, line.taxable_amount) == ("VAT", "20", 10000), "name, rate and base"
    assert bill.supplied_on.isoformat() == "2026-11-30", "the tax date that was given"
    other = invoices.issue(w.draft(account))
    assert other.supplied_on == other.issued_on, "else it is the day of issue"


@th.django_unit_test("tax: 150 lines are two calculations, because the service takes 100")
def test_150_lines(opts):
    from mojo.apps.billing.services import drafts, taxes
    w = bt.World(opts, "tax-lines", tax_provider="stripe", default_tax_category=st.GOODS)
    w.option(amount=1500)
    _row(w.issuer)
    account = w.account(mode="test", billing_address=AUSTIN)
    invoice, lines = drafts.build(account, [STAND] * 150, shipping={"option": "ground"})
    asked = taxes.question(invoice, lines, w.issuer.local_day())
    assert [(part.key, len(part.lines)) for part in asked.parts] == [("goods", 101), ("goods-2", 50)], \
        "shipping goes with the first 100"
    taxes.apply(invoice, lines, asked, taxes.ask(asked, transport=st.TaxStandIn().stripe))
    assert (invoice.tax_amount, invoice.total_amount) == (123874, 1501500 + 123874), \
        f"8.25% of 1001500 is 82624, and of 500000 it is 41250: {invoice.tax_amount}"
    assert len({line.tax_line_ref for line in lines}) == 151, "each line is found again, and shipping has no name"


@th.django_unit_test("tax: what a person must fix holds the draft, and is asked again once it is fixed")
def test_place_mismatch_holds(opts):
    from mojo.apps.billing.services import drafts, invoices, taxes
    w = bt.World(opts, "tax-held", tax="fake")
    account = w.account(mode="test", billing_address=NORTH)
    draft = invoices.create_invoice(account, [STAND])
    w.tax.fail_next("calculate", "place_mismatch")
    draft = taxes.prepare(draft)
    assert _tax_of(draft) == ("held", "place_mismatch", 0, 10000), f"held, with its reason: {_tax_of(draft)}"
    taxes.prepare(draft)
    assert _calls(w) == ["calculate"], "the same question is not asked again by itself"
    w.tax.fail_next("calculate", "place_mismatch")
    assert bt.refusal(invoices.issue, draft) == "tax_problem", "staff who try to issue it are told"
    assert bt.fresh(draft).state == "draft", "it is not issued"
    draft = taxes.prepare(drafts.set_shipping(draft, ship_to=SOUTH))
    assert _tax_of(draft) == ("ready", "", 1000, 11000), f"another place is another question: {_tax_of(draft)}"
    nowhere = taxes.prepare(invoices.create_invoice(w.account(mode="test"), [STAND]))
    assert _tax_of(nowhere)[:2] == ("held", "address_incomplete"), f"no country: {_tax_of(nowhere)}"
    assert _calls(w) == ["calculate"] * 3, "nobody was asked about that"


@th.django_unit_test("tax: with rates of its own, a business needs no state in the address")
def test_address_without_state_with_fixed_rates(opts):
    from mojo.apps.billing.services import invoices
    w = bt.World(opts, "tax-state", tax="fixed")
    for address, expected in ((VAT, (2000, "")), ({"country": "XA", "region": "Northern"}, (0, "not_registered"))):
        bill = invoices.issue(invoices.create_invoice(w.account(billing_address=address), [STAND]))
        assert _lines(bill)[0][1:3] == expected, f"{address}: {_lines(bill)}"


@th.django_unit_test("tax: a country that is written out holds the bill, and never takes the rates of another")
def test_country_in_words_holds(opts):
    from mojo.apps.billing.services import invoices, taxes
    w = bt.World(opts, "tax-words", tax="fixed")
    for address in ({"country": "XBland"}, {"country": "XAA", "region": "NO"}):
        draft = taxes.prepare(invoices.create_invoice(w.account(billing_address=address), [STAND]))
        assert _tax_of(draft) == ("held", "address_incomplete", 0, 10000), f"{address}: {_tax_of(draft)}"
        assert bt.refusal(invoices.issue, draft) == "tax_problem", f"{address} is not issued without its tax"


@th.django_unit_test("tax: staff who registered in a place can ask again for a draft that warned, on the same day")
def test_new_registration_same_day(opts):
    from mojo.apps.billing.models import Invoice, IssuerProfile
    from mojo.apps.billing.services import invoices, taxes
    w = bt.World(opts, "tax-late", tax="fake")
    staff = w.staff()
    draft = taxes.prepare(invoices.create_invoice(w.account(mode="test", billing_address=ELSEWHERE), [STAND]))
    assert (_tax_of(draft), draft.tax_warning) == (("ready", "", 0, 10000), True), f"{_tax_of(draft)}"
    # The service has a registration more, and the question is the one that was asked before.
    IssuerProfile.objects.filter(pk=w.issuer.pk).update(
        tax_rates=[{"region": "XC", "name": "Sales tax", "percent": "10"}])
    Invoice.objects.filter(pk=draft.pk).update(tax_fingerprint=taxes._read(draft)[2].fingerprint)
    assert _tax_of(taxes.prepare(draft))[2] == 0 and _calls(w) == ["calculate"], "by itself nothing is asked twice"
    got = staff.post(f"invoice/{draft.pk}", {"calculate_tax": True}).json["data"]
    assert (got["tax_amount"], got["total_amount"], got["tax_warning"], got["revision"]) == (
        1000, 11000, False, draft.revision + 1), f"the business collects tax there now: {got}"
    staff.post(f"invoice/{draft.pk}", {"calculate_tax": True})
    assert _calls(w) == ["calculate"] * 2, "without a warning there is nothing to ask again"


def _built(w, mode="test"):
    from mojo.apps.billing.services import drafts, taxes
    invoice, lines = drafts.build(w.account(mode=mode, billing_address=AUSTIN), [STAND])
    return taxes.question(invoice, lines, w.issuer.local_day())


@th.django_unit_test("tax: a key that the service refuses is not set up, so the bills wait")
def test_refused_key_is_not_set_up(opts):
    from mojo.apps.billing.services import taxes
    w = bt.World(opts, "tax-key", tax_provider="stripe", default_tax_category=st.GOODS)
    _row(w.issuer)
    stripe = st.TaxStandIn().stripe
    stripe.fail(401)
    found = suite._error(taxes.ask, _built(w), stripe)
    assert found == ("TaxUnavailable", "not_set_up"), f"{found}"


@th.django_unit_test("tax: while the live switch is off, live bills wait and are not issued without tax")
def test_live_switch_off_is_not_set_up(opts):
    from mojo.apps.billing.services import invoices, taxes
    w = bt.World(opts, "tax-live", tax_provider="stripe", default_tax_category=st.GOODS)
    _row(w.issuer, mode="live")
    draft = taxes.prepare(invoices.create_invoice(w.account(billing_address=AUSTIN), [STAND]))
    assert _tax_of(draft) == ("waiting", "not_set_up", 0, 10000), f"{_tax_of(draft)}"
    assert bt.refusal(invoices.issue, draft) == "tax_unavailable", "it cannot be issued"
    w.issuer.default_tax_category = ""
    assert _built(w, "live").problem == "category_missing", "a line without a category is known without asking"


@th.django_unit_test("tax: a business that adds none bills as before")
def test_off_is_as_today(opts):
    from mojo.apps.billing.services import invoices
    w = bt.World(opts, "tax-off")
    account = w.account()
    seen = invoices.preview(account, [STAND])
    assert (seen["tax_status"], seen["tax_amount"], seen["total_amount"], seen["taxes"]) == ("", 0, 10000, []), f"{seen}"
    bill = invoices.issue(invoices.create_invoice(account, [STAND]))
    assert (_tax_of(bill), _lines(bill), bill.tax_facts, _records(bill)) == (
        ("", "", 0, 10000), [(10000, 0, "", "")], {}, []), f"no tax, and no reason: {_tax_of(bill)}"


@th.django_unit_test("tax: turned off after the draft was made, its tax goes, and who saw the old total is told")
def test_tax_turned_off_after_the_draft(opts):
    from mojo.apps.billing.models import IssuerProfile
    from mojo.apps.billing.services import invoices, taxes
    w = bt.World(opts, "tax-turned", tax="fixed")
    draft = taxes.prepare(invoices.create_invoice(w.account(billing_address=NORTH), [STAND]))
    assert _tax_of(draft) == ("ready", "", 825, 10825), f"{_tax_of(draft)}"
    IssuerProfile.objects.filter(pk=w.issuer.pk).update(tax_provider="")
    assert bt.refusal(invoices.issue, draft, expected_revision=draft.revision) == "record_changed", "10825 is not right"
    bill = invoices.issue(draft)
    assert (_tax_of(bill), _lines(bill), _records(bill)) == (("", "", 0, 10000), [(10000, 0, "", "")], []), \
        f"no trace of it: {_tax_of(bill)}"


@th.django_unit_test("tax: a draft of another day is asked about again, one of today is not")
def test_stale_draft_asks_again(opts):
    from mojo.apps.billing.models import Invoice
    from mojo.apps.billing.services import drafts, invoices, taxes
    w = bt.World(opts, "tax-stale", tax="fake")
    account = w.account(mode="test", billing_address=NORTH)
    draft = taxes.prepare(invoices.create_invoice(account, [STAND]))
    invoice, lines = drafts.build(account, [STAND])
    today, other = (taxes.question(invoice, lines, day).fingerprint
                    for day in (w.issuer.local_day(), datetime.date(2030, 1, 1)))
    assert draft.tax_fingerprint == today != other, "the day is a part of the question"
    revision = draft.revision
    for _ in range(2):
        draft = taxes.prepare(draft)
    assert (_calls(w), draft.revision) == (["calculate"], revision), "asked once"
    Invoice.objects.filter(pk=draft.pk).update(tax_fingerprint=other)
    before = draft.tax_facts["parts"][0]["calculation_ref"]
    bill = invoices.issue(draft, expected_revision=revision)
    assert _calls(w) == ["calculate"] * 2, "issue asked again"
    assert _records(bill, "calculation_ref") != [(before,)], "and records the new calculation"
    assert bill.total_amount == 10825, "the same total, so the staff who saw it could go on"


@th.django_unit_test("tax: a total that changed since staff saw it is shown to them first")
def test_changed_total_is_refused(opts):
    from mojo.apps.billing.models import IssuerProfile
    from mojo.apps.billing.services import invoices, taxes
    w = bt.World(opts, "tax-changed", tax="fixed")
    draft = taxes.prepare(invoices.create_invoice(w.account(billing_address=NORTH), [STAND]))
    rates = [{"region": "XA-NO", "name": "Sales tax", "percent": "10"}]
    IssuerProfile.objects.filter(pk=w.issuer.pk).update(tax_rates=rates)
    seen = dict(expected_revision=draft.revision, key=bt.new_key())
    assert bt.refusal(invoices.issue, draft, **seen) == "record_changed", "they saw 10825"
    draft = bt.fresh(draft)
    assert (_tax_of(draft), draft.state, draft.revision) == (("ready", "", 1000, 11000), "draft", seen["expected_revision"] + 1), \
        f"the new total is on the draft: {_tax_of(draft)}"
    seen["expected_revision"] = draft.revision
    assert invoices.issue(draft, **seen).total_amount == 11000, "they press again"
    assert invoices.issue(draft, **seen).total_amount == 11000, "and the same request again answers the same"


@th.django_unit_test("tax: in a project's own transaction it is worked out before, or with rates of its own")
def test_own_transaction(opts):
    from django.db import transaction
    from mojo.apps.billing.services import invoices, taxes
    w = bt.World(opts, "tax-atomic", tax="fake")
    draft = invoices.create_invoice(w.account(mode="test", billing_address=NORTH), [STAND])
    with transaction.atomic():
        assert bt.refusal(invoices.issue, draft) == "tax_needed", "no service is called with the account locked"
        try:
            taxes.prepare(draft)
            raise AssertionError("not by mistake either")
        except RuntimeError:
            pass
    taxes.prepare(draft)
    with transaction.atomic():
        assert invoices.issue(draft).total_amount == 10825, "prepared before, it works"
    w = bt.World(opts, "tax-atomic", tax="fixed")
    with transaction.atomic():
        draft = taxes.prepare(invoices.create_invoice(w.account(billing_address=NORTH), [STAND]))
        assert invoices.issue(draft).total_amount == 10825, "its own rates need no call"


@th.django_unit_test("tax: the database itself refuses an issued invoice whose tax is not known")
def test_database_refuses_untaxed_issue(opts):
    from django.db import IntegrityError, transaction
    from mojo.apps.billing.models import Invoice
    from mojo.apps.billing.services import invoices
    w = bt.World(opts, "tax-check", tax="fixed")
    draft = invoices.create_invoice(w.account(billing_address=NORTH), [STAND])
    bill = Invoice.objects.filter(pk=invoices.issue(draft).pk)
    for status in ("needed", "waiting", "held"):
        try:
            with transaction.atomic():
                bill.update(tax_status=status)
            raise AssertionError(f"an issued invoice was stored as {status}")
        except IntegrityError as err:
            assert "billing_invoice_tax_ready" in str(err), f"another rule stopped it: {err}"


@th.django_unit_test("tax: in an outage a preview and a draft work, and nothing is issued")
def test_preview_in_outage(opts):
    from mojo.apps.billing.models import Invoice
    w = bt.World(opts, "tax-down", tax="fake")
    account, staff = w.account(mode="test", billing_address=NORTH), w.staff()
    w.tax.set_down()
    body = {"account": account.pk, "lines": [STAND]}
    seen = staff.post("preview", body).json["data"]
    assert [seen[name] for name in ("tax_status", "tax_problem", "tax_amount", "total_amount", "taxes")] == [
        "waiting", "no_answer", None, 10000, []], f"the total is before tax, and it says so: {seen}"
    got = staff.post("invoice", {**body, "idempotency_key": bt.new_key()})
    draft = got.json["data"]
    assert (got.status_code, draft["tax_status"], draft["tax_problem"], draft["total_amount"]) == (
        200, "waiting", "no_answer", 10000), f"the draft is saved: {got.json}"
    path, bill = f"invoice/{draft['id']}", Invoice.objects.get(pk=draft["id"])
    for body in ({"issue": bt.action(bill)}, {"calculate_tax": True}):
        assert bt.answer(staff.post(path, body)) == (503, "tax_unavailable"), f"{body}: nobody knows the tax"
    w.tax.set_down(False)
    got = staff.post(path, {"calculate_tax": True}).json["data"]
    assert (got["tax_status"], got["tax_problem"], got["tax_amount"], got["total_amount"]) == ("ready", "", 825, 10825), \
        f"try again: {got}"
    assert staff.post(path, {"issue": bt.action(bill)}).json["data"]["state"] == "issued", "and now it can be issued"
    assert bt.answer(staff.post(path, {"calculate_tax": True})) == (409, "wrong_state"), "its tax is final"


@th.django_unit_test("tax: a job asks about one draft in an outage, and all are ready after it")
def test_outage_waits_and_retries(opts):
    from mojo.apps.billing.models import Invoice
    from mojo.apps.billing.services import invoices, taxes
    w = bt.World(opts, "tax-retry", tax="fake")
    account = w.account(mode="test", billing_address=NORTH)
    drafts = [invoices.create_invoice(account, [STAND]) for _ in range(3)]
    w.tax.set_down()
    rows = [taxes.prepare(draft, quick=True) for draft in drafts]
    assert [(row.tax_status, row.tax_problem) for row in rows] == [("waiting", "no_answer")] * 3, "all wait"
    assert _calls(w) == ["calculate"], "only the first was asked about"
    assert [row.tax_tried_at is None for row in rows] == [False, True, True], "and only that one was tried"
    assert taxes.retry(w.issuer) is True, "still no answer"
    assert _calls(w) == ["calculate"] * 2, "it stops at the first"
    assert bt.fresh(rows[1]).tax_tried_at, "which was one that was never tried"
    w.tax.set_down(False)
    assert taxes.retry(w.issuer) is False, "the service is back"
    found = [_tax_of(row) for row in Invoice.objects.filter(account=account)]
    assert found == [("ready", "", 825, 10825)] * 3, f"{found}"


@th.django_unit_test("tax: an answer for what the draft was before is not used")
def test_late_answer(opts):
    from mojo.helpers import dates
    from mojo.apps.billing.services import drafts, invoices, taxes
    w = bt.World(opts, "tax-late", tax="fixed")
    draft = invoices.create_invoice(w.account(billing_address=NORTH), [STAND])
    row, _, asked = taxes._read(draft)
    answers = taxes.ask(asked)
    drafts.add_line(draft, "Rush", description="Rush", quantity=1, unit_amount=1000)
    row = taxes._save(row, asked, answers, None, dates.utcnow())
    assert _tax_of(row) == ("needed", "", 0, 11000), f"it still needs its tax: {_tax_of(row)}"
    assert taxes.prepare(row).total_amount == 11908, "8.25% of 11000 is 908"


@th.django_unit_test("tax: over REST a change of a draft answers with its new tax")
def test_rest(opts):
    from mojo.apps.billing.models import Invoice
    w = bt.World(opts, "tax-rest", tax="fixed")
    group = w.group()
    account, staff = w.account(group, billing_address=VAT, tax_number="XB1"), w.staff()
    got = staff.post("invoice", {"account": account.pk, "lines": [STAND], "supplied_on": "2026-11-30",
                                 "idempotency_key": bt.new_key()}).json["data"]
    assert (got["total_amount"], got["supplied_on"]) == (12000, "2026-11-30"), f"{got}"
    bill = Invoice.objects.get(pk=got["id"])
    path, body = f"invoice/{bill.pk}", dict(description="Rush", quantity=1, unit_amount=1000, reason="Rush")
    got = staff.post(path, {"add_line": bt.action(bill, **body)}).json["data"]
    assert (got["total_amount"], got["revision"]) == (13200, bt.fresh(bill).revision), f"one reply with the tax: {got}"
    issued = staff.post(path, {"issue": bt.action(bill)})
    assert issued.status_code == 200 and issued.json["data"]["taxes"] == [
        {"name": "VAT", "percent": "20", "taxable_amount": 11000, "amount": 2200}], f"{issued.json}"
    seen = w.signed_in(w.member(group, "view_account_billing")).get(f"my/invoice/{bill.uuid}").json["data"]
    assert (seen["tax_amount"], seen["taxes"], seen["tax_notes"], seen["bill_to"]["tax_number"]) == (
        2200, issued.json["data"]["taxes"], [], "XB1"), f"the customer sees it too: {seen}"
    assert [line["tax_percent"] for line in seen["lines"]] == ["20", "20"], f"{seen['lines']}"


@th.django_unit_test("tax: the settings of a business are checked before they are saved")
def test_business_settings(opts):
    w = bt.World(opts, "tax-issuer")
    staff, path = w.staff("manage_billing", "configure_billing"), f"issuer/{w.issuer.pk}"
    rate = {"region": "XA", "name": "Tax", "percent": "8.25"}
    exchange = {"country": "XB", "from": "USD", "to": "GBP", "rate": "0.8"}
    for name, value in (
            ("tax_provider", "nobody"), ("tax_rates", {}), ("tax_rates", [rate] * 301),
            ("tax_rates", [{**rate, "region": "Texas"}]), ("tax_rates", [{**rate, "percent": 8.25}]),
            ("tax_rates", [{**rate, "percent": "101"}]), ("tax_rates", [{**rate, "percent": "0"}]),
            ("tax_rates", [{**rate, "name": ""}]), ("tax_rates", [{**rate, "precent": "8"}]),
            ("tax_ids", [{"name": "VAT"}]), ("tax_ids", [{"name": "VAT", "value": "1"}] * 6),
            ("tax_exchange_rates", [{**exchange, "rate": "0"}]), ("tax_exchange_rates", [{**exchange, "to": "pounds"}]),
            ("ships_from", {"country": "XA", "planet": "Earth"})):
        got = staff.post(path, {name: value, "expected_revision": bt.fresh(w.issuer).revision})
        assert bt.answer(got)[1] == "invalid_field", f"{name} {value}: {got.json}"
    good = {"tax_provider": "fixed", "tax_rates": bt.TAX_RATES, "tax_ids": [{"name": "VAT", "value": "XB9"}],
            "tax_exchange_rates": [exchange], "ships_from": NORTH, "default_tax_category": "software",
            "reverse_charge_note": "Note"}
    got = staff.post(path, {**good, "expected_revision": bt.fresh(w.issuer).revision})
    row = bt.fresh(w.issuer)
    assert got.status_code == 200 and {name: getattr(row, name) for name in good} == good, f"{got.json}"
