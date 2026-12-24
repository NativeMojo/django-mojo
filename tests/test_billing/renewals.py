"""The notice before a yearly plan renews: what gets one, what it says, and what autopay
does when the customer was not told in time.

A plan that starts on 15 March 2037 renews on 15 March 2038. With 30 days, its notice goes
out on 13 February, and one that goes out after 28 February is too late."""
import datetime

from testit import helpers as th
from tests.test_billing import _helpers as bt
from tests.test_billing.notices import _event, _forget, _notices, _reported, _says, _tell, _world

day = datetime.date.fromisoformat
KIND = "subscription.renewal_notice"
START, RENEWS = "2037-03-15", "2038-03-15"


def _shop(opts, name, **issuer):
    return _world(opts, name, **{
        "renewal_notice_days": 30, "auto_issue_days": 0, "terms_days": 5000, "customer_can_cancel": True, **issuer})


def _yearly(w, *prices, **fields):
    return w.plan(*(prices or (12000,)), **{"interval": "year", "name": "Pro", **fields})


def _runs(w, account, *rows, start=START):
    """Subscriptions in their first year, billed and paid by hand."""
    made = [w.subscribe(account, plan, start, **fields) for plan, fields in rows]
    w.run(account, start)
    bill = _event(account, "invoice.issued").invoice
    w.pay(account, bill.balance_amount, bill)
    return [bt.fresh(row) for row in made]


def _announce(account, today, arrives=True):
    """What the run of that day records, when the project tells its customers itself.
    `arrives` is whether its handler is done that day. Returns the new event, or None."""
    from mojo.apps.billing.models import BillingEvent
    from mojo.apps.billing.services import events, renewals
    rows = BillingEvent.objects.filter(account=account, kind=KIND)
    before = list(rows.values_list("pk", flat=True))

    def handler(event):
        pass
    events.on(KIND, handler)
    try:
        renewals.announce(bt.fresh(account), day(today))
    finally:
        events.off(KIND, handler)
    made = rows.exclude(pk__in=before)
    assert len(made) < 2, f"one at a time: {[event.data for event in made]}"
    if arrives:
        made.update(sent_at=f"{today}T12:00Z")
    return made.first()


def _bill(w, account, on=RENEWS):
    """The bill of the renewal, and the reason why autopay waits, or None."""
    w.run(account, on)
    bill = _event(account, "invoice.issued").invoice
    held = _event(bill, "autopay.held")
    return bill, held and held.data["why"]


@th.django_unit_test("renewal: one notice, 30 days before, with the price of the next year")
def test_notice(opts):
    w = _shop(opts, "ren-one", tax="fixed", customer_url="https://shop.example.com/plans",
              return_origins=["https://shop.example.com"])
    account = w.account(billing_address={"country": "XA", "region": "NO"})
    row, = _runs(w, account, (_yearly(w), {"quantity": 5}))
    assert _announce(account, "2038-02-12") is None, "not 31 days before"
    event = _announce(account, "2038-02-13")
    assert (event.data["day"], event.data["amounts"], event.data["tax_amount"], event.data["total_amount"]) == (
        RENEWS, {str(row.pk): 60000}, 4950, 64950), f"{event.data}"
    assert bt.fresh(row).renewal_notice_id == event.pk, "the subscription names it"
    assert _announce(account, "2038-02-14") is None and _announce(account, "2038-03-14") is None, "and once"

    mail, = _tell(event)
    assert mail.subject == "Your yearly Acme Ltd plan renews on 15 March 2038", f"{mail.subject}"
    _says(mail, "Your plan renews for another year on 15 March 2038. We will send you a bill that day. "
                "Nothing is charged automatically.", "$649.50 for one year", "5 × Pro, yearly", "$120.00 each",
          "$600.00", "Tax", "$49.50", "Total", "See your subscriptions",
          "To stop or change it, sign in before 15 March 2038 or reply to this email.")
    assert w.issuer.customer_url in mail.body_text and w.issuer.customer_url in mail.body_html, "with the way there"
    assert [(row.invoice_id, row.shown_kind()) for row in _notices(account)] == [(None, "renewal")], "it is noted"
    type(w.issuer).objects.filter(pk=w.issuer.pk).update(customer_can_cancel=False)
    _notices(account)[0].delete()
    mail, = _tell(event)
    _says(mail, "To stop or change it, reply to this email before 15 March 2038.")
    assert "sign in" not in mail.body_text and w.issuer.customer_url not in mail.body_text, "they cannot do it there"


@th.django_unit_test("renewal: what gets a notice, and what does not")
def test_which(opts):
    from mojo.apps.billing.models import SubscriptionChange
    from mojo.apps.billing.services import plan_changes, subscriptions
    w = _shop(opts, "ren-which")
    year, month = _yearly(w), w.plan(1000, name="Month")

    def told(plan, today="2038-02-13", start=START, act=None, **fields):
        account = w.account()
        row, = _runs(w, account, (plan, fields), start=start)
        if act:
            act(account, row)
        event = _announce(account, today)
        return event and list(event.data["amounts"].values())
    assert told(year) == [12000] and told(month, "2037-03-20") is None, "only a plan by the year"
    assert told(year, act=lambda _, row: subscriptions.cancel(row, today=day("2038-01-01"))) is None, "not one that ends"
    assert told(year, act=lambda _, row: subscriptions.cancel(
        row, ends_on="2038-05-01", today=day("2038-01-01"))) == [1545], "but one that ends later, for its part"

    def change(plan, by_customer=False, on="2038-03-01"):
        def act(account, row):
            made = plan_changes.start(account, [{"subscription": row.pk, "plan": plan.slug}], when="next_period",
                                      today=day("2038-03-01"), key=bt.new_key())
            SubscriptionChange.objects.filter(pk=made.pk).update(by_customer=by_customer, created=f"{on}T12:00Z")
        return act
    dear = _yearly(w, 20000, name="Large")
    assert told(year, act=change(month)) is None, "not one that goes on by the month"
    assert told(year, act=change(dear)) == [20000], "the price is that of the plan it moves to"
    assert told(year, act=change(dear, True)) is None, "a customer who chose it in these 30 days knows"
    assert told(year, act=change(dear, True, "2037-06-01")) == [20000], "who chose it long ago is told"
    # By then the first year of a plan that moves from monthly begins.
    assert told(month, "2038-02-20", "2038-02-15", change(year)) == [12000], "nor did they choose the first year"

    early = w.account()
    w.subscribe(early, year, "2039-01-01", today=day("2037-01-01"))
    assert _announce(early, "2038-12-02"), "one that was set up long before it starts is told too"
    off = _shop(opts, "ren-off", renewal_notice_days=None)
    account = off.account()
    _runs(off, account, (_yearly(off), {}))
    assert _announce(account, "2038-02-20") is None, "a business can turn it off"


@th.django_unit_test("renewal: all that renew on one day share a notice, and a dearer price makes a new one")
def test_price(opts):
    from mojo.apps.billing.services import plan_changes, plans
    w = _shop(opts, "ren-price")
    account, plan = w.account(), _yearly(w)
    first, second = _runs(w, account, (plan, {}), (plan, {"quantity": 2}))
    later = w.subscribe(account, plan, "2037-03-20")
    w.run(account, "2037-03-20")
    event = _announce(account, "2038-02-13")
    assert event.data["amounts"] == {str(first.pk): 12000, str(second.pk): 24000}, f"{event.data['amounts']}"
    other = _announce(account, "2038-02-18")
    assert (other.data["day"], other.data["amounts"]) == ("2038-03-20", {str(later.pk): 12000}), "another day, another one"

    plans.add_price(plan, "USD", 13000, "2038-03-01")
    from mojo.apps.billing.models import BillingEvent
    from mojo.apps.billing.services import events, renewals
    known = set(BillingEvent.objects.filter(account=account, kind=KIND).values_list("pk", flat=True))
    events.on(KIND, print)
    try:
        renewals.announce(bt.fresh(account), day("2038-02-19"))
        renewals.announce(bt.fresh(account), day("2038-02-20"))
    finally:
        events.off(KIND, print)
    new = list(BillingEvent.objects.filter(account=account, kind=KIND).exclude(pk__in=known).order_by("pk"))
    assert [(event.data["day"], sum(event.data["amounts"].values())) for event in new] == [
        (RENEWS, 39000), ("2038-03-20", 13000)], f"each once: {[event.data for event in new]}"
    assert _tell(event) == [], "the older one is not sent any more"
    mail, = _tell(new[0])
    assert mail.subject == "New price for your yearly Acme Ltd plan", f"{mail.subject}"
    _says(mail, "The price of your plan has changed since our last email. It renews on 15 March 2038. We will send "
                "you a bill that day.", "$390.00 for one year, was $360.00", "3 × Pro, yearly", "$130.00 each, was $120.00")

    BillingEvent.objects.filter(account=account, kind=KIND, sent_at=None).update(sent_at="2038-02-19T12:00Z")
    plan_changes.start(account, [{"subscription": first.pk, "quantity": 4}], when="next_period",
                       today=day("2038-02-21"), key=bt.new_key())
    more = _announce(account, "2038-02-21")
    assert more.data["amounts"][str(first.pk)] == 52000, "more seats after the notice"
    plans.add_price(plan, "USD", 14000, "2038-03-02")
    assert _announce(account, "2038-03-06") is None, "too late for another one"
    plans.add_price(plan, "USD", 9000, "2038-03-02")
    assert _announce(account, "2038-02-22") is None, "and a lower price needs none"


@th.django_unit_test("renewal: autopay charges only what the customer was told in time")
def test_autopay(opts):
    from mojo.apps.billing.services import autopay, plan_changes, plans
    w = _shop(opts, "ren-auto")
    sandbox = w.provider()

    def customer(limit=None, *rows):
        account = w.account(mode="test")
        w.save_method(sandbox, account)
        w.agree(account, max_amount=limit)
        plan = _yearly(w)
        return account, _runs(w, account, *(rows or ((plan, {}),)))[0], plan
    account, row, _ = customer()
    event = _announce(account, "2038-02-13")
    mail, = _tell(event)
    _says(mail, "Your plan renews for another year on 15 March 2038. Visa ending 4242 will be charged on")
    _notices(account)[0].delete()
    bill, why = _bill(w, account)
    assert why is None and autopay.will_charge(bill), f"told in time: it is charged, not {why}"

    account, row, _ = customer()
    bill, why = _bill(w, account)
    assert why == "renewal" and autopay.will_charge(bill) is None, f"nobody told them: {why}"
    mail, = _tell(_event(bill, "invoice.issued"))
    assert mail.subject == "Your bill from Acme Ltd needs your OK", f"{mail.subject}"
    _says(mail, f"Your invoice {bill.number} has a yearly renewal. We have not charged Visa ending 4242.")

    account, row, _ = customer()
    _announce(account, "2038-03-01")
    assert _bill(w, account)[1] == "renewal", "one that went out too late does not count"
    account, row, _ = customer()
    _announce(account, "2038-02-28")
    assert _bill(w, account)[1] is None, "the last day that does"
    account, row, _ = customer()
    event = _announce(account, "2038-02-13", arrives=False)
    assert _bill(w, account)[1] == "renewal", "nor one that never went out"

    account, row, plan = customer()
    _announce(account, "2038-02-13")
    plans.add_price(plan, "USD", 12001, "2038-03-05")
    assert _bill(w, account)[1] == "renewal", "nor one with a lower price than the bill"
    account, row, plan = customer()
    _announce(account, "2038-02-13")
    plans.add_price(plan, "USD", 11000, "2038-03-05")
    assert _bill(w, account)[1] is None, "less than they were told is fine"

    account, row, _ = customer(11999)
    mail, = _tell(_announce(account, "2038-02-13"))
    _says(mail, "We will send you a bill that day. Nothing is charged automatically.")
    assert _bill(w, account)[1] == "limit", "their own limit still counts"

    account, row, plan = customer(None, (_yearly(w), {"quantity": 5}))
    plan = row.plan
    _announce(account, "2038-02-13")
    made = plan_changes.start(account, [{"subscription": row.pk, "quantity": 6}], today=day("2038-02-20"),
                              key=bt.new_key())       # by staff, or it would wait to be paid
    type(made).objects.filter(pk=made.pk).update(by_customer=True, created="2038-02-20T12:00Z")
    assert _announce(account, "2038-02-21") is None, "they saw the price of their own change"
    plans.add_price(plan, "USD", 18000, "2038-03-01")
    plan.prices.filter(unit_amount=18000).update(created="2038-02-21T12:00Z")
    event = _announce(account, "2038-02-22")
    assert event and event.data["amounts"] == {str(row.pk): 108000}, "but not one that went up after it"
    type(event).objects.filter(pk=event.pk).update(sent_at="2038-03-10T12:00Z")
    assert _bill(w, account)[1] == "renewal", "and when they hear of that too late, the bill waits"

    month = w.plan(1000, name="Month")
    account, row, _ = customer(None, (month, {}))
    plan_changes.start(account, [{"subscription": row.pk, "plan": _yearly(w, 50000).slug}], when="next_period",
                       today=day("2037-03-16"), key=bt.new_key())
    assert _announce(account, "2037-03-16"), "a switch to yearly by staff is told"
    from mojo.apps.billing.models import BillingEvent
    BillingEvent.objects.filter(account=account, kind=KIND).update(sent_at="2037-03-17T12:00Z")
    assert _bill(w, account, "2037-04-15")[1] is None, "and is not too much then, though it is 50 times the usual"


@th.django_unit_test("renewal: what the customer changed last, at a price that was known, is not held")
def test_own_changes(opts):
    from mojo.apps.billing.services import plan_changes, plans
    w = _shop(opts, "ren-own")
    sandbox = w.provider()

    def seats(row, quantity, on):
        """A change by the customer. As theirs it would wait to be paid, so staff start it."""
        made = plan_changes.start(row.account, [{"subscription": row.pk, "quantity": quantity}], today=day(on),
                                  key=bt.new_key())
        type(made).objects.filter(pk=made.pk).update(by_customer=True, created=f"{on}T12:00Z")
    for name, price, changed, named in (
            ("seats added twice in one year", None, ("2037-06-10", "2038-03-03"), 72000),
            ("a higher price they knew of", 13000, ("2038-03-03",), 65000)):
        account = w.account(mode="test")
        w.save_method(sandbox, account)
        w.agree(account)
        plan = _yearly(w)
        row, = _runs(w, account, (plan, {"quantity": 5}))
        if price:
            plans.add_price(plan, "USD", price, "2038-01-01")
            plan.prices.filter(unit_amount=price).update(created="2037-12-01T12:00Z")
        *earlier, last = changed
        for number, on in enumerate(earlier, 6):
            seats(row, number, on)
        event = _announce(account, "2038-02-13")
        assert event.data["amounts"] == {str(row.pk): named}, f"{name}: {event.data['amounts']}"
        seats(row, 6 + len(earlier), last)
        assert _announce(account, last) is None, f"{name}: there is nothing they do not know"
        bill, why = _bill(w, account)
        assert why is None, f"{name}: they saw this price when they changed it, so it is charged: {why}"
        expected = (6 + len(earlier)) * (price or 12000)
        assert bill.lines.filter(period_start=RENEWS).get().net_amount == expected, f"{name}: {expected}"


@th.django_unit_test("renewal: the notice names the day of the charge, which is when the bill is due")
def test_charge_day(opts):
    from mojo.apps.billing.services import accounts
    w = _shop(opts, "ren-day")
    sandbox, issuers = w.provider(), type(w.issuer).objects.filter(pk=w.issuer.pk)
    account = w.account(mode="test")
    w.save_method(sandbox, account)
    w.agree(account)
    _runs(w, account, (_yearly(w), {}))
    event = _announce(account, "2038-02-13")

    def says(text, **issuer):
        issuers.update(**issuer)
        for row in _notices(account):
            row.delete()
        mail, = _tell(bt.fresh(event))
        _says(mail, f"Your plan renews for another year on 15 March 2038. {text}")
    says("Visa ending 4242 will be charged that day.", terms_days=0)
    says("Visa ending 4242 will be charged on 14 April 2038.", terms_days=30)
    says("Visa ending 4242 will be charged on 16 April 2038.", auto_issue_days=2)
    says("Visa ending 4242 will be charged when the bill is due.", auto_issue_days=None)
    w.agree(account, max_amount=1)
    says("We will send you a bill. Nothing is charged automatically.")
    says("We will send you a bill that day. Nothing is charged automatically.", auto_issue_days=0)
    w.agree(account)
    accounts.hold(bt.fresh(account), "Promised", "2038-04-20")
    says("Visa ending 4242 will be charged on 21 April 2038.")


@th.django_unit_test("renewal: a first year does not renew, and one that ends soon is not for a year")
def test_words(opts):
    from mojo.apps.billing.services import plan_changes, subscriptions
    w = _shop(opts, "ren-words")
    account = w.account()
    row, = _runs(w, account, (w.plan(1000, name="Month"), {}))
    plan_changes.start(account, [{"subscription": row.pk, "plan": _yearly(w, 50000).slug}], when="next_period",
                       today=day("2037-03-16"), key=bt.new_key())
    mail, = _tell(_announce(account, "2037-03-16"))
    assert mail.subject == "Your yearly Acme Ltd plan starts on 15 April 2037", f"{mail.subject}"
    _says(mail, "Your yearly plan starts on 15 April 2037. We will send you a bill that day.", "$500.00 for one year")
    assert "renew" not in mail.body_text, f"it is their first year: {mail.body_text}"

    account = w.account()
    row, = _runs(w, account, (_yearly(w), {}))
    subscriptions.cancel(row, ends_on="2038-05-01", today=day("2038-01-01"))
    mail, = _tell(_announce(account, "2038-02-13"))
    _says(mail, "Your plan renews on 15 March 2038 and ends after 30 April 2038.", "$15.45 until 30 April 2038")
    assert "another year" not in mail.body_text and "one year" not in mail.body_text, f"{mail.body_text}"


@th.django_unit_test("renewal: one plan with two prices names the right old one, or none")
def test_two_prices(opts):
    from mojo.apps.billing.services import plans
    w = _shop(opts, "ren-two")
    for number, fields in enumerate(({"quantity": 5}, {"custom_unit_amount": 10000}), 1):
        account, plan = w.account(), _yearly(w)
        both = [(plan, {"quantity": 5}), (plan, {"custom_unit_amount": 10000})]
        _runs(w, account, *both[::1 if number == 1 else -1])
        _announce(account, "2038-02-13")
        plans.add_price(plan, "USD", 13000, "2038-03-01")
        mail, = _tell(_announce(account, "2038-02-14"))
        _says(mail, "$130.00 each", "$750.00 for one year, was $700.00")
        assert "each, was" not in mail.body_text and "$100.00, was" not in mail.body_text, f"{mail.body_text}"


@th.django_unit_test("renewal: a notice that never went out is made again")
def test_lost(opts):
    w = _shop(opts, "ren-lost")
    account = w.account()
    _runs(w, account, (_yearly(w), {}))
    event = _announce(account, "2038-02-13", arrives=False)
    assert _announce(account, "2038-02-14", arrives=False) is None, "it is still tried"
    type(event).objects.filter(pk=event.pk).update(created="2026-01-01T08:00Z")
    assert _announce(account, "2038-02-17", arrives=False), "nobody was told in 3 days, so there is a new one"


@th.django_unit_test("renewal: a customer who cannot be told is told later, and a wrong notice is made again")
def test_reach(opts):
    from mojo.apps.billing.models import BillingEvent
    from mojo.apps.billing.services import renewals, subscriptions
    w = _shop(opts, "ren-reach")
    account, plan = w.account(), _yearly(w)
    first, second = _runs(w, account, (plan, {}), (plan, {"quantity": 2}))
    renewals.announce(account, day("2038-02-13"))
    assert _event(account, KIND) is None, "with email off and nobody listening there is no event"
    event = _announce(account, "2038-02-15", arrives=False)
    assert event, "a later run does it"
    subscriptions.cancel(second, today=day("2038-02-15"))
    assert _tell(event) == [], "one of them ends by now, so it is not right"
    assert bt.fresh(first).renewal_notice_id is None, "and does not count"
    again = _announce(account, "2038-02-16")
    assert again.data["amounts"] == {str(first.pk): 12000}, "the next run tells the rest"
    mail, = _tell(again)
    _says(mail, "$120.00 for one year")
    subscriptions.cancel(first, today=day("2038-02-17"))
    subscriptions.undo_cancel(first)
    assert _announce(account, "2038-02-18") is None, "taken back, it was told already"
    assert BillingEvent.objects.filter(account=account, kind=KIND).count() == 2, "and nothing else is written"


@th.django_unit_test("renewal: a tax service that is down delays the notice for 3 days, and then it goes without")
def test_tax(opts):
    w = _shop(opts, "ren-tax", tax="fake")
    _forget("tax_held", w.issuer.pk)
    north = {"country": "XA", "region": "NO"}
    plan = _yearly(w)

    def customer(**fields):
        account = w.account(mode="test", billing_address=north, **fields)
        _runs(w, account, (plan, {}))
        _forget("tax_held", account.pk)
        return account
    down, back = customer(), customer()
    w.tax.set_down()
    assert [_announce(account, on) for account in (down, back) for on in ("2038-02-13", "2038-02-15")] == [None] * 4, \
        "it waits for the tax"
    event = _announce(down, "2038-02-16")
    assert (event.data["tax_amount"], event.data["total_amount"]) == (None, 12000), f"then it goes out: {event.data}"
    assert len(_reported("tax_held", account=down.pk)) == 1, "and staff are told"
    mail, = _tell(event)
    _says(mail, "$120.00 plus tax, for one year")
    assert "Total" not in mail.body_text and "Tax:" not in mail.body_text, f"{mail.body_text}"
    w.tax.set_down(False)
    event = _announce(back, "2038-02-16")
    assert (event.data["tax_amount"], event.data["total_amount"]) == (990, 12990), f"with an answer: {event.data}"
    wrong = customer()
    w.tax.fail_next("calculate", "address_unknown")
    event = _announce(wrong, "2038-02-13")
    assert event.data["tax_amount"] is None, "an address that a person must correct is not waited for"
    assert _bill(w, back)[0].tax_amount == 990, "and nothing of it is saved for the bill"


@th.django_unit_test("renewal: 500 subscriptions make one notice with one line")
def test_many(opts):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from mojo.apps.billing.models import Subscription
    w = _shop(opts, "ren-many")
    account = w.account()
    row, = _runs(w, account, (_yearly(w), {}))
    copies = [bt.fresh(row) for _ in range(499)]
    for number, copy in enumerate(copies):
        copy.pk, copy.uuid, copy.reference = None, bt.new_key().replace("-", ""), f"K-{number}"
    Subscription.objects.bulk_create(copies)
    with CaptureQueriesContext(connection) as queries:
        event = _announce(account, "2038-02-13")
    assert len(event.data["amounts"]) == 500 and len(event.data["lines"]) == 1, f"{event.data['lines']}"
    assert len(queries) < 60, f"not one query for each: {len(queries)}"
    mail, = _tell(event)
    _says(mail, "500 × Pro, yearly", "$120.00 each", "$60,000.00")
    assert len(mail.body_html) < 6000, f"a short email: {len(mail.body_html)}"
    w.run(account, RENEWS)
    bill = _event(account, "invoice.issued").invoice
    assert bill.lines.count() == 500 and bill.total_amount == 500 * 12000, "one bill for all of them"
    mail, = _tell(_event(bill, "invoice.issued"))
    _says(mail, "500 × Pro, yearly", "$60,000.00")
