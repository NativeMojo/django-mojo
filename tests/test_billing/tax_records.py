"""What the tax service is told: each sale once, and the tax of a credit or a void given
back once, at the rate it was charged at."""
from testit import helpers as th
from tests.test_billing import _helpers as bt
from tests.test_billing.tax import NORTH, SOFTWARE, SOUTH, STAND, TEN_OFF, _calls, _records


def _world(opts, name):
    w = bt.World(opts, name, tax="fake")
    return w, w.account(mode="test", billing_address=NORTH)


def _issue(account, *lines, **values):
    from mojo.apps.billing.services import invoices
    return invoices.issue(invoices.create_invoice(account, list(lines) or [STAND], **values))


def _send(w):
    from mojo.apps.billing.services import tax_records
    tax_records.send(w.issuer)


def _record(invoice, kind="sale"):
    from mojo.apps.billing.models import TaxRecord
    return TaxRecord.objects.get(invoice=invoice, kind=kind)


def _told(w):
    """What the service holds: (reference, net, tax), oldest first."""
    return [(row.reference, sum(line.net for line in row.lines), sum(line.tax for line in row.lines))
            for row in w.tax.records()]


@th.django_unit_test("tax records, cases 3 and 10: a part of a line, then the rest, with the tax of each")
def test_credit_part_then_rest(opts):
    from mojo.apps.billing.services import credits
    w = bt.World(opts, "taxrec-credit", tax="fake")
    w.option(amount=1500)
    account = w.account(mode="test", billing_address=SOUTH, shipping_address=NORTH)
    bill = _issue(account, STAND, SOFTWARE, discounts=[TEN_OFF], shipping={"option": "ground"})
    stand = bill.lines.get(position=1)
    assert bt.refusal(credits.credit, bill, "x", [{"line": stand.pk, "amount": 9334}]) == "over_limit", \
        "an amount is before tax, as the line shows it"
    part = credits.credit(bill, "Damaged", [{"line": stand.pk, "amount": 3111}])
    assert (part.tax_amount, part.total_amount) == (257, 3368), f"{part.tax_amount}, {part.total_amount}"
    assert bt.fresh(bill).balance_amount == 16394 - 3368, "it owes less by the whole note"
    bt.assert_books(account)
    rest = credits.credit(bill, "All of it", [{"line": stand.pk}])
    assert (rest.tax_amount, rest.total_amount) == (513, 6735), f"all the tax that is left: {rest.tax_amount}"
    _send(w)
    assert _records(bill, "reference", "kind", "status", "credit_note") == [
        (f"{bill.uuid}-goods", "sale", "recorded", None), (f"{bill.uuid}-service", "sale", "recorded", None),
        (f"{part.uuid}-goods", "reversal", "recorded", part.pk), (f"{rest.uuid}-goods", "reversal", "recorded", rest.pk)], \
        f"two sales, and one reversal for each note: {_records(bill)}"
    assert _told(w) == [(f"{bill.uuid}-goods", 10833, 894), (f"{bill.uuid}-service", 4667, 0),
                        (f"{part.uuid}-goods", -3111, -257), (f"{rest.uuid}-goods", -6222, -513)], f"{_told(w)}"
    last = credits.credit(bill, "Everything")
    assert (last.tax_amount, last.total_amount) == (124, 4667 + 1500 + 124), f"{last.total_amount}"
    _send(w)
    assert _told(w)[4:] == [(f"{last.uuid}-goods", -1500, -124), (f"{last.uuid}-service", -4667, 0)], \
        f"a note for two places is two reversals, and shipping is found without a name: {_told(w)}"
    assert (bt.fresh(bill).shown_status(), bt.fresh(bill).balance_amount) == ("credited", 0), "nothing is left"
    bt.assert_books(account)


@th.django_unit_test("tax records, case 8: a void gives everything back, on the day the service gets it")
def test_void_next_day(opts):
    from mojo.apps.billing.services import invoices
    w, account = _world(opts, "taxrec-void")
    bill = _issue(account)
    sale = _record(bill)
    assert bill.total_amount == 10825 and abs((sale.posted_at - bill.modified).total_seconds()) < 60, "posted when issued"
    _send(w)
    assert w.tax.records()[0].posted_at == sale.posted_at.isoformat(), "the service got that moment"
    invoices.void(bill, "Mistake")
    back = _record(bill, "reversal")
    assert (back.reference, back.status, back.posted_at) == (f"{bill.uuid}-goods-void", "waiting", None), \
        "its day is not known until it is sent"
    _send(w)
    back = bt.fresh(back)
    assert (back.status, back.posted_at.isoformat(), back.remote_ref) == (
        "recorded", w.tax.records()[1].posted_at, w.tax.records()[1].ref), "it is what the service answered"
    assert _told(w) == [(sale.reference, 10000, 825), (back.reference, -10000, -825)], f"{_told(w)}"
    _send(w)
    assert _calls(w) == ["calculate", "record", "reverse"], f"each was sent once: {_calls(w)}"
    draft = invoices.void(w.draft(account), "x")
    assert _records(draft) == [], "a draft was never a sale"
    bt.assert_books(account)


@th.django_unit_test("tax records: a void before the sale was sent sends both, the sale first and on its own day")
def test_void_before_the_sale_was_sent(opts):
    from mojo.apps.billing.services import invoices
    w, account = _world(opts, "taxrec-both")
    bill = _issue(account)
    posted_at = _record(bill).posted_at
    invoices.void(bill, "Mistake")
    _send(w)
    assert _told(w) == [(f"{bill.uuid}-goods", 10000, 825), (f"{bill.uuid}-goods-void", -10000, -825)], f"{_told(w)}"
    assert w.tax.records()[0].posted_at == posted_at.isoformat(), "the sale keeps the moment of issue"


@th.django_unit_test("tax records: a reversal that waited for the service counts when it arrives")
def test_reversal_after_an_outage_counts_later(opts):
    from mojo.helpers import dates
    from mojo.apps.billing.models import TaxRecord
    from mojo.apps.billing.services import invoices
    w, account = _world(opts, "taxrec-later")
    first, second = _issue(account), _issue(account)
    _send(w)
    w.tax.set_down()
    for bill in (first, second):
        invoices.void(bill, "Mistake")
    _send(w)
    backs = TaxRecord.objects.filter(invoice__in=(first, second), kind="reversal")
    assert set(backs.values_list("status", "posted_at")) == {("waiting", None)}, "both wait"
    assert _calls(w).count("reverse") == 1, "without an answer the rest is not tried"
    assert backs.filter(tried_at=None).count() == 1, "the untried one is first the next time"
    back_up = dates.utcnow()
    w.tax.set_down(False)
    _send(w)
    assert all(row.status == "recorded" and row.posted_at >= back_up for row in backs.all()), \
        "they count from when the service got them"


@th.django_unit_test("tax records: two jobs at once, or a lost answer, make one record")
def test_two_jobs_one_record(opts):
    w, account = _world(opts, "taxrec-jobs")
    bill = _issue(account)
    w.tax.fail_next("record", "timeout_after")
    _send(w)
    assert (_record(bill).status, len(_told(w))) == ("waiting", 1), "the service has it, and billing does not know"
    bt.at_once(2, lambda index: _send(w))
    row = _record(bill)
    assert (_told(w), row.status, row.remote_ref) == (
        [(row.reference, 10000, 825)], "recorded", w.tax.records()[0].ref), f"one sale: {_told(w)}"


@th.django_unit_test("tax records: a credit and a void use the rate of the invoice, not today's")
def test_original_rate_after_a_change(opts):
    from mojo.apps.billing.models import IssuerProfile
    from mojo.apps.billing.services import credits, invoices
    w, account = _world(opts, "taxrec-rate")
    first, second = _issue(account), _issue(account)
    IssuerProfile.objects.filter(pk=w.issuer.pk).update(
        tax_rates=[{"region": "XA-NO", "name": "Sales tax", "percent": "20"}])
    note = credits.credit(first, "Half", [{"line": first.lines.get().pk, "amount": 4000}])
    assert (note.tax_amount, note.total_amount) == (330, 4330), f"8.25% of 4000: {note.tax_amount}"
    invoices.void(second, "Mistake")
    _send(w)
    assert [row[1:] for row in _told(w)] == [(10000, 825)] * 2 + [(-4000, -330), (-10000, -825)], f"{_told(w)}"
    assert _issue(account).tax_amount == 2000, "a new invoice has the new rate"
    bt.assert_books(account)


@th.django_unit_test("tax records: a sale is given back where it was recorded, whatever the business uses now")
def test_reversal_after_provider_switch(opts):
    from mojo.apps.billing.models import BillingProvider, IssuerProfile
    from mojo.apps.billing.services import invoices
    w, account = _world(opts, "taxrec-switch")
    bill, old = _issue(account), w.tax
    _send(w)
    BillingProvider.objects.filter(pk=old.row.pk).update(is_active=False)
    w.provider()
    IssuerProfile.objects.filter(pk=w.issuer.pk).update(tax_provider="fixed")
    invoices.void(bill, "Mistake")
    _send(w)
    assert _record(bill, "reversal").provider_id == old.row.pk, "through the same keys"
    assert [row[1:] for row in _told(w)] == [(10000, 825), (-10000, -825)], f"{_told(w)}"
    assert _records(_issue(account)) == [], "a new invoice is reported to nobody"


@th.django_unit_test("tax records: a refused one stops until staff send it again, and its reversal waits for it")
def test_failed_and_retry(opts):
    from mojo.apps.billing.services import invoices, tax_records
    w, account = _world(opts, "taxrec-failed")
    bill = _issue(account)
    assert bt.refusal(tax_records.retry, _record(bill)) == "wrong_state", "it is not refused"
    w.tax.fail_next("record", "refused")
    _send(w)
    sale = _record(bill)
    assert (sale.status, sale.error) == ("failed", "Told to fail"), f"with what the service said: {sale.error}"
    invoices.void(bill, "Mistake")
    for _ in range(2):
        _send(w)
    assert (_calls(w).count("record"), _record(bill, "reversal").status) == (1, "waiting"), "nothing goes by itself"
    tax_records.retry(sale)
    _send(w)
    assert [status for _, status in _records(bill)] == ["recorded"] * 2 and _record(bill).error == "", f"{_records(bill)}"
    assert [row[1:] for row in _told(w)] == [(10000, 825), (-10000, -825)], f"in order: {_told(w)}"


@th.django_unit_test("tax records: an issue that is rolled back reports no sale")
def test_rollback_leaves_no_record(opts):
    from django.db import transaction
    from mojo.apps.billing.services import invoices, taxes
    w, account = _world(opts, "taxrec-back")
    draft = taxes.prepare(invoices.create_invoice(account, [STAND]))
    try:
        with transaction.atomic():
            assert _records(invoices.issue(draft)), "there is one inside"
            raise ValueError("the project's own work failed")
    except ValueError:
        pass
    _send(w)
    assert (_records(draft), _told(w), bt.fresh(draft).state) == ([], [], "draft"), "as if nothing happened"
    assert len(_records(invoices.issue(draft))) == 1, "issued later, it is one sale"
