"""Tax where nobody watches: the billing run, an outage of the tax service, sign-ups that
pay first, autopay, and a second person's approval."""
import datetime

from testit import helpers as th
from tests.test_billing import _helpers as bt
from tests.test_billing.notices import _forget, _reported
from tests.test_billing.tax import NORTH, SOUTH, STAND, VAT, _calls, _records, _tax_of

SWEEP = bt.JOBS + "tax_sweep"
ALERTS = ("tax_waiting", "tax_held", "tax_record_failed", "tax_record_stuck", "run_failed")


def _world(opts, name, tax="fake", **issuer):
    w = bt.World(opts, name, tax=tax, **{"auto_issue_days": 0, **issuer})
    for category in ALERTS:
        _forget(category, w.issuer.pk)
    return w


def _bill(account):
    from mojo.apps.billing.models import Invoice
    return Invoice.objects.filter(account=account).latest("pk")


def _sweep(w):
    from mojo.apps.billing import asyncjobs
    asyncjobs.tax_sweep(th.objict(payload={"issuer": w.issuer.pk}))


def _alerts(w):
    """{category: (count, ids)} of what staff were told about this business."""
    found = {}
    for category in ALERTS:
        rows = _reported(category, issuer=w.issuer.pk)
        assert len(rows) < 2, f"{category} was told {len(rows)} times"
        for row in rows:
            assert row.group_id is None, "a customer's group must not read it"
            found[category] = (row.metadata["count"], row.metadata["ids"])
    return found


def _older(rows, **ago):
    from mojo.helpers import dates
    rows.update(created=dates.utcnow() - datetime.timedelta(**ago))


@th.django_unit_test("tax run, case 7: in an outage every bill waits, staff hear once, and later each goes out once")
def test_outage_and_recovery(opts):
    from mojo.apps.billing.models import Invoice, TaxRecord
    from mojo.apps.billing.services import recurring
    w = _world(opts, "taxrun-out")
    accounts, plan = [w.account(mode="test", billing_address=NORTH) for _ in range(12)], w.plan(10000)
    noon = datetime.datetime(2037, 1, 10, 12, tzinfo=datetime.timezone.utc)
    w.tax.set_down()
    for account in accounts:
        w.subscribe(account, plan, "2037-01-10")
        w.run(account, "2037-01-10")
    bills = Invoice.objects.filter(account__in=accounts).order_by("pk")
    assert {(row.state, *_tax_of(row)) for row in bills} == {("draft", "waiting", "no_answer", 0, 10000)} and len(bills) == 12, \
        f"one draft for each, and none is issued without tax: {[(row.state, *_tax_of(row)) for row in bills]}"
    assert _calls(w) == ["calculate"], f"the first gets no answer, and the others are not tried: {_calls(w)}"
    _sweep(w)
    assert _alerts(w) == {}, "a few minutes are no news"
    _older(bills, minutes=16)
    for _ in range(2):
        _sweep(w)
    assert _alerts(w) == {"tax_waiting": (12, [row.pk for row in bills])}, f"one alert for all of them: {_alerts(w)}"
    assert _calls(w) == ["calculate"] * 4, f"and each sweep tries one: {_calls(w)}"

    w.tax.set_down(False)
    _sweep(w)
    assert {_tax_of(row) for row in bills.all()} == {("ready", "", 825, 10825)}, "it is back, so all have their tax"
    assert {account.pk for account in accounts} <= set(recurring.due_accounts(noon)), "the hourly run still wants them"
    assert {row.state for row in bills.all()} == {"draft"}, "and only the run issues them"
    bt.at_once(3, lambda index: w.run(accounts[0], "2037-01-10"))
    for account in accounts:
        w.run(account, "2037-01-10")
    assert {(row.state, row.issued_on, row.total_amount) for row in bills.all()} == {
        ("issued", w.issuer.local_day(), 10825)}, "dated the day they went out"
    assert len({row.number for row in bills.all()}) == bills.count() == 12, "each once"
    _sweep(w)
    assert set(TaxRecord.objects.filter(invoice__in=bills).values_list("kind", "status")) == {("sale", "recorded")}, \
        "every sale was sent"
    assert len(w.tax.records()) == 12, f"each once: {len(w.tax.records())}"
    assert _calls(w).count("calculate") == 4 + 12, "nothing was asked twice after the outage"
    for account in accounts:
        bt.assert_books(account)


@th.django_unit_test("tax run: a draft gets its tax when it is made, and waiting for it is not a person's touch")
def test_waiting_draft_counts_as_untouched(opts):
    from mojo.apps.billing.models import BillingEvent, IssuerProfile
    w = _world(opts, "taxrun-touch", auto_issue_days=3)
    account, staff = w.account(mode="test", billing_address=NORTH), w.staff("manage_billing")
    w.subscribe(account, w.plan(10000), "2037-01-10")
    w.tax.set_down()
    w.run(account, "2037-01-10")
    draft = _bill(account)
    assert (draft.state, *_tax_of(draft)) == ("draft", "waiting", "no_answer", 0, 10000), f"{_tax_of(draft)}"
    w.tax.set_down(False)
    got = staff.post(f"invoice/{draft.pk}", {"calculate_tax": True})
    assert got.json["data"]["total_amount"] == 10825, f"staff try again: {got.json}"
    assert BillingEvent.objects.filter(invoice=draft).count() == 1, "which is no change of theirs"
    IssuerProfile.objects.filter(pk=w.issuer.pk).update(auto_issue_days=0)
    w.run(account, "2037-01-10")
    assert bt.fresh(draft).state == "issued", "so it goes out by itself"
    IssuerProfile.objects.filter(pk=w.issuer.pk).update(auto_issue_days=None)
    w.run(account, "2037-02-10")
    assert (_bill(account).state, *_tax_of(_bill(account))) == ("draft", "ready", "", 825, 10825), \
        "where staff issue, the draft they look at has its tax"


@th.django_unit_test("tax run: a held draft stops nothing, is told once, and goes out when it is corrected")
def test_held_draft(opts):
    from mojo.apps.billing.models import BillingAccount, Invoice
    from mojo.apps.billing.services import invoices, taxes
    w = _world(opts, "taxrun-held")
    account, plan = w.account(mode="test"), w.plan(10000)
    w.subscribe(account, plan, "2037-01-10")
    by_hand = taxes.prepare(invoices.create_invoice(account, [STAND]))
    for _ in range(2):
        w.run(account, "2037-01-10")
        _sweep(w)
    draft = _bill(account)
    assert (draft.state, *_tax_of(draft)[:2]) == ("draft", "held", "address_incomplete"), f"no address: {_tax_of(draft)}"
    assert by_hand.tax_status == "held" and _alerts(w) == {"tax_held": (1, [draft.pk])}, \
        f"whoever made a draft by hand saw it, so only the run's is told: {_alerts(w)}"
    assert _calls(w) == [], "no service was asked about that"
    BillingAccount.objects.filter(pk=account.pk).update(billing_address=NORTH)
    w.run(account, "2037-01-10")
    assert (bt.fresh(draft).state, bt.fresh(draft).total_amount) == ("issued", 10825), "with an address it goes out"
    assert Invoice.objects.filter(account=account).count() == 2, "and nothing was billed again"


@th.django_unit_test("tax run: a draft goes by the category its plan has today, so correcting the plan is enough")
def test_corrected_plan(opts):
    from mojo.apps.billing.models import Plan
    from mojo.apps.billing.services import invoices, taxes
    w = _world(opts, "taxrun-plan", auto_issue_days=None)
    account, plan = w.account(mode="test", billing_address=SOUTH), w.plan(10000, tax_category="hardwear")
    w.subscribe(account, plan, "2037-01-10")
    w.tax.fail_next("calculate", "category_unknown")
    w.run(account, "2037-01-10")
    draft = _bill(account)
    assert _tax_of(draft) == ("held", "category_unknown", 0, 10000), f"{_tax_of(draft)}"
    Plan.objects.filter(pk=plan.pk).update(tax_category="hardware")
    draft = taxes.prepare(draft)
    assert _tax_of(draft) == ("ready", "", 1000, 11000), f"it is another question now: {_tax_of(draft)}"
    Plan.objects.filter(pk=plan.pk).update(tax_category="software")
    bill = invoices.issue(draft)
    line = bill.lines.get()
    assert (bill.total_amount, line.zero_tax_reason, line.tax_category) == (10000, "product_exempt", "software"), \
        f"and one that was wrong is not issued either: {bill.total_amount} {line.zero_tax_reason!r} {line.tax_category!r}"


@th.django_unit_test("tax run: a business that adds no tax pays nothing for it, and one that stopped has none on its drafts")
def test_run_without_tax(opts):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from mojo.apps.billing.models import IssuerProfile
    w = _world(opts, "taxrun-none", tax="fixed", auto_issue_days=None)
    stopped, account, plan = w.account(billing_address=NORTH), w.account(billing_address=NORTH), w.plan(10000)
    w.subscribe(stopped, plan, "2037-01-10")
    w.run(stopped, "2037-01-10")
    assert _bill(stopped).total_amount == 10825, f"{_tax_of(_bill(stopped))}"
    IssuerProfile.objects.filter(pk=w.issuer.pk).update(tax_provider="", auto_issue_days=0)
    w.subscribe(account, plan, "2037-01-10")
    with CaptureQueriesContext(connection) as queries:
        w.run(account, "2037-01-10")
    read = [query["sql"] for query in queries if query["sql"].startswith('SELECT "billing_invoiceline"')
            and "billing_plan" in query["sql"]]
    w.run(stopped, "2037-01-10")
    for row in (_bill(account), _bill(stopped)):
        assert (row.state, *_tax_of(row)) == ("issued", "", "", 0, 10000), f"{row.state} {_tax_of(row)}"
    assert not read, f"the lines were read {len(read)} times to find out that there is no tax"


@th.django_unit_test("tax run: staff hear of a refused record, and of one that waits for 3 days")
def test_record_alerts(opts):
    from mojo.apps.billing import cronjobs
    from mojo.apps.billing.models import TaxRecord
    from mojo.apps.billing.services import invoices

    def jobs():
        with th.capture_publishes(lambda call: call["func"] == SWEEP) as calls:
            cronjobs.sweep_tax()
        return [call for call in calls if call["payload"] == {"issuer": w.issuer.pk}]
    w = _world(opts, "taxrun-rec")
    account = w.account(mode="test", billing_address=NORTH)
    assert jobs() == [], "nothing waits"
    first, second = (invoices.issue(invoices.create_invoice(account, [STAND])) for _ in range(2))
    assert len(jobs()) == 1, "one job for the business"
    w.tax.fail_next("record", "refused")
    _sweep(w)
    records = TaxRecord.objects.filter(invoice__account=account).order_by("pk")
    assert list(records.values_list("status", flat=True)) == ["failed", "recorded"], "one was refused"
    assert _alerts(w) == {"tax_record_failed": (1, [records[0].pk])}, f"{_alerts(w)}"
    w.tax.set_down()
    invoices.void(second, "Mistake")
    _sweep(w)
    assert len(_alerts(w)) == 1, "one that waits is sent later"
    _older(records.filter(kind="reversal"), days=3, minutes=1)
    for _ in range(2):
        _sweep(w)
    assert _alerts(w) == {"tax_record_failed": (1, [records[0].pk]), "tax_record_stuck": (1, [records[2].pk])}, \
        f"after 3 days they hear of it: {_alerts(w)}"
    assert _records(first) and len(jobs()) == 1, "and it is still tried"


def _signups(account):
    from mojo.apps.billing.models import BillingEvent, Invoice, NumberSequence, Subscription
    return [model.objects.filter(account=account).count() for model in (Subscription, Invoice, BillingEvent)] + [
        NumberSequence.objects.filter(issuer=account.issuer_id).count()]


@th.django_unit_test("tax run: a sign-up that pays first saves nothing in an outage, and the same request works later")
def test_signup_in_outage_saves_nothing(opts):
    from django.db import transaction
    from mojo.apps.billing.services import subscriptions
    w = _world(opts, "taxrun-sign")
    account, plan, staff = w.account(mode="test", billing_address=NORTH), w.plan(10000), w.staff()
    before, body = _signups(account), {"account": account.pk, "plan": plan.slug, "pay_first": True,
                                       "idempotency_key": bt.new_key()}
    w.tax.set_down()
    assert bt.answer(staff.post("subscription", body)) == (503, "tax_unavailable"), "nobody knows what it costs"
    assert _signups(account) == before, f"no subscription, no bill, no number: {_signups(account)}"
    with transaction.atomic():
        assert bt.refusal(w.subscribe, account, plan, pay_first=True) == "tax_needed", "nor inside a transaction"
    w.tax.set_down(False)
    made = [staff.post("subscription", body) for _ in range(2)]
    assert made[0].status_code == 200 and made[0].json["data"]["id"] == made[1].json["data"]["id"], \
        f"the same request again: {made[0].json}"
    bill = _bill(account)
    assert (bill.state, bill.number, *_tax_of(bill)) == ("issued", "TEST-INV-00001", "ready", "", 825, 10825), \
        f"one bill with its tax: {bill.state} {_tax_of(bill)}"
    assert _records(bill) == [(f"{bill.uuid}-service", "waiting")], f"and one sale to report: {_records(bill)}"
    assert (_signups(account)[:2], _calls(w)) == ([1, 1], ["calculate"] * 2), f"asked once each time: {_calls(w)}"
    bt.assert_books(account)

    nowhere = w.account(mode="test")
    before = _signups(nowhere)
    assert (bt.refusal(w.subscribe, nowhere, plan, pay_first=True), _signups(nowhere)) == ("tax_problem", before), \
        "without an address nothing is saved either"
    later = w.subscribe(nowhere, plan, pay_first=True, custom_unit_amount=0)
    assert (later.state, _tax_of(_bill(nowhere))) == ("active", ("ready", "", 0, 0)), "a free one needs no tax"

    late = w.account(mode="test", billing_address=NORTH)
    row = w.subscribe(late, plan, "2037-01-10", pay_first=True)
    w.run(late, "2037-01-13")
    assert (bt.fresh(row).state, [name for name, _ in _records(_bill(late), "kind", "status")]) == (
        "ended", ["sale", "reversal"]), "one that is never paid gives its tax back"

    w = _world(opts, "taxrun-sign", tax="fixed")
    with transaction.atomic():
        row = subscriptions.subscribe(w.account(billing_address=NORTH), w.plan(10000), pay_first=True)
        assert row.lines.get().invoice.total_amount == 10825, "rates of its own work inside a transaction"


@th.django_unit_test("tax run: autopay takes the total with tax")
def test_autopay_charges_with_tax(opts):
    from mojo.apps.billing.models import Invoice, PaymentAttempt
    w = _world(opts, "taxrun-auto", terms_days=5000)
    account = w.account(mode="test", billing_address=NORTH)
    w.save_method(w.tax, account)
    w.agree(account, max_amount=10825)
    w.subscribe(account, w.plan(10000), "2037-01-10")
    w.run(account, "2037-01-10")
    bill = _bill(account)
    assert (bill.total_amount, bill.autopay_state) == (10825, ""), "the limit is of what is really taken"
    Invoice.objects.filter(pk=bill.pk).update(due_on="2037-01-20")
    w.run(account, "2037-01-20")
    taken = PaymentAttempt.objects.get(invoice=bill)
    assert (taken.amount, taken.status, bt.fresh(bill).shown_status()) == (10825, "succeeded", "paid"), f"{taken.amount}"
    bt.assert_books(account)


@th.django_unit_test("tax run, case 11: what is unusual is compared before tax, the customer's limit with it")
def test_unusual_ignores_tax(opts):
    from mojo.apps.billing.models import BillingAccount, BillingEvent
    from mojo.apps.billing.services import pending
    w = _world(opts, "taxrun-usual", tax="fixed", terms_days=5000)
    sandbox, plan = w.provider(), w.plan(9900, calendar_month=True)

    def tax(account, is_on):
        """A confirmed number is a bill without tax here."""
        BillingAccount.objects.filter(pk=account.pk).update(tax_number_confirmed=not is_on)
    for why, first, then, extra, limit, total, waits in (
            ("twice as much, and tax is new", False, True, 9900, None, 23760, ""),
            ("a cent over twice as much, and tax is gone", True, False, 9901, None, 19801, "unusual"),
            ("a cent over the limit with its tax", True, True, 0, 11879, 11880, "limit"),
            ("at the limit with its tax", True, True, 0, 11880, 11880, "")):
        account = w.account(mode="test", billing_address=VAT, tax_number="XB1")
        w.save_method(sandbox, account)
        tax(account, first)
        w.subscribe(account, plan, "2037-02-01")
        w.run(account, "2037-02-01")
        w.agree(account, max_amount=limit)
        tax(account, then)
        if extra:
            pending.add_pending(account, "Repair", extra, reason="x")
        w.run(account, "2037-03-01")
        bill = _bill(account)
        assert (bill.total_amount, bill.autopay_state) == (total, "held" if waits else ""), \
            f"{why}: {bill.total_amount} {bill.autopay_state!r}"
        told = [event.data for event in BillingEvent.objects.filter(invoice=bill, kind="autopay.held")]
        assert told == ([{"amount": total, "why": waits}] if waits else []), f"{why}: {told}"


def _asked(opts, name):
    """A draft with a charge typed in by hand, which waits for a second person."""
    from mojo.apps.billing.models import ApprovalRequest, Invoice
    w = _world(opts, name, second_approval_amount=1000)
    account, asker = w.account(mode="test", billing_address=NORTH), w.staff(*bt.STAFF)
    got = asker.post("invoice", {"account": account.pk, "idempotency_key": bt.new_key(), "lines": [
        STAND, {**STAND, "kind": "charge", "unit_amount": 1000}]}).json["data"]
    draft = Invoice.objects.get(pk=got["id"])
    assert draft.total_amount == 11908, f"8.25% of 11000 is 908: {draft.total_amount}"
    got = asker.post(f"invoice/{draft.pk}", {"issue": bt.action(draft)}).json["data"]
    row = ApprovalRequest.objects.get(pk=got["approval"]["id"])
    assert (row.amount, row.state) == (1000, "waiting"), "the charge by hand counts, without tax"
    boss = w.staff(*bt.STAFF, "approve_money")
    return w, draft, row, lambda: boss.post(f"approval/{row.pk}", {"approve": bt.action(row)})


@th.django_unit_test("tax run: an approval in an outage keeps waiting, and works when the service is back")
def test_approval_waits_in_outage(opts):
    from mojo.apps.billing.models import Invoice
    w, draft, row, approve = _asked(opts, "taxrun-wait")
    Invoice.objects.filter(pk=draft.pk).update(tax_fingerprint="of-yesterday")
    w.tax.set_down()
    assert bt.answer(approve()) == (503, "tax_unavailable"), "a day later its tax must be asked again"
    assert (bt.fresh(row).state, bt.fresh(draft).state) == ("waiting", "draft"), "nothing is decided"
    w.tax.set_down(False)
    assert approve().json["data"]["status"] == "approved", "the same total is still what was asked for"
    assert (bt.fresh(draft).state, bt.fresh(draft).total_amount) == ("issued", 11908), f"{_tax_of(bt.fresh(draft))}"


@th.django_unit_test("tax run: an approval fails when the tax moved since it was asked for")
def test_approval_fails_when_tax_moved(opts):
    from mojo.apps.billing.models import IssuerProfile
    w, draft, row, approve = _asked(opts, "taxrun-moved")
    IssuerProfile.objects.filter(pk=w.issuer.pk).update(
        tax_rates=[{"region": "XA-NO", "name": "Sales tax", "percent": "10"}])
    done = approve().json["data"]
    assert done["status"] == "failed" and "changed" in done["error"], f"nobody approved that total: {done}"
    assert (bt.fresh(draft).state, *_tax_of(bt.fresh(draft))) == ("draft", "ready", "", 1100, 12100), \
        f"the draft shows the new one: {_tax_of(bt.fresh(draft))}"


@th.django_unit_test("tax run: the estimate of the next invoice asks nobody, and says that tax comes on top")
def test_upcoming_makes_no_call(opts):
    w = _world(opts, "taxrun-next")
    group = w.group()
    account = w.account(group, mode="test", billing_address=NORTH)
    w.subscribe(account, w.plan(10000), "2037-01-10")
    caller = w.signed_in(w.member(group, "view_account_billing"))
    seen = caller.get("my/overview", account=account.uuid).json["data"]["next_invoice"]
    assert seen == {"date": "2037-01-10", "estimated_amount": 10000, "plus_tax": True}, f"{seen}"
    assert _calls(w) == [], "a page view is no question to a tax service"
