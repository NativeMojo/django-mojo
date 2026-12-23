"""invoices.status(): paid, cleared, and safe anywhere."""
import datetime

from testit import helpers as th
from tests.test_billing import _helpers as bt


@th.django_unit_test("status: every shown status")
def test_each_status(opts):
    from mojo.apps.billing.models import Invoice
    from mojo.apps.billing.services import invoices, payments
    w = bt.World(opts, "status")
    account = w.account()

    def shown(row):
        return invoices.status(row).status
    bill = w.draft(account)
    assert shown(bill) == "draft", "draft"
    invoices.issue(bill)
    assert shown(bill) == "open", "issued and not due"
    part = w.pay(account, 60, bill)
    assert shown(bill) == "part_paid", "some money has arrived"
    invoices.write_off(bill, "The rest is forgiven")
    assert shown(bill) == "written_off", "no balance, but not all of it was paid"
    payments.return_payment(part, "Bounced")
    assert shown(bill) == "open", "with nothing paid it is open, not part paid"
    late = w.issued(account)
    Invoice.objects.filter(pk=late.pk).update(due_on=late.issued_on - datetime.timedelta(days=2))
    assert shown(late) == "overdue", "past its due date"
    w.pay(account, 100, late)
    assert shown(late) == "paid", "a paid invoice is never overdue"
    gone = w.issued(account)
    invoices.void(gone, "Mistake")
    status = invoices.status(gone)
    assert status.status == status.state == "void" and not status.is_paid, "a void invoice is not paid"


@th.django_unit_test("status: dates follow the issuer's time zone")
def test_time_zone(opts):
    from mojo.apps.billing.models import Invoice
    from mojo.apps.billing.services import invoices
    w = bt.World(opts, "status-zone")
    east, west = (w.issued(w.account(issuer=w.new_issuer(timezone=zone)))
                  for zone in ("Pacific/Kiritimati", "Pacific/Pago_Pago"))
    assert east.issued_on > west.issued_on, "25 hours apart, so never the same date"
    due = east.issued_on - datetime.timedelta(days=1)
    Invoice.objects.filter(pk__in=(east.pk, west.pk)).update(due_on=due)
    assert [invoices.status(row).status for row in (east, west)] == ["overdue", "open"], \
        "overdue is judged by the issuer's date"


@th.django_unit_test("status: held money is paid but not cleared")
def test_hold(opts):
    from mojo.apps.billing.services import invoices, payments
    w = bt.World(opts, "hold")
    account = w.account()
    until = datetime.datetime(2099, 1, 1, tzinfo=datetime.timezone.utc)
    bill, other = w.issued(account, 100), w.issued(account, 50)
    held = w.pay(account, 150, bill, hold_until="2098-12-31T16:00:00-08:00")
    assert held.hold_until == until, "a hold is stored in UTC"
    status = invoices.status(bill)
    assert status.is_paid and not status.funds_cleared and status.hold_until == until, \
        f"held money must not release goods: {status}"
    payments.use_credit(other)
    status = invoices.status(other)
    assert status.is_paid and not status.funds_cleared, "credit from a held payment is held too"
    twice = w.issued(account, 20)
    w.pay(account, 10, twice, hold_until="2098-01-01T00:00:00Z")
    w.pay(account, 10, twice, hold_until="2099-01-01T00:00:00Z")
    assert invoices.status(twice).hold_until == until, "of two holds the later one is reported"
    payments.return_payment(held, "Bounced")
    w.pay(account, 100, bill, hold_until="2020-01-01T00:00:00Z")
    status = invoices.status(bill)
    assert status.funds_cleared and status.hold_until is None, \
        "a returned payment's hold is gone, and one in the past is over"
    for bad in (True, False, 0, 25, "25", "2099-01-01", "2099-01-01T10:00:00", "soon", "",
                "9999-12-31T23:59:59-08:00", datetime.datetime(2099, 1, 1)):
        assert bt.refusal(w.pay, account, 5, hold_until=bad) == "invalid_field", f"hold_until {bad!r} must be refused"
    assert w.pay(account, 5, hold_until=until).hold_until == until, "an aware datetime is accepted"


@th.django_unit_test("status, case 13: goods wait while money that paid for them was sent back")
def test_clear_to_ship(opts):
    from mojo.apps.billing.models import Payment
    from mojo.apps.billing.services import attempts, credits, invoices, payments
    w = bt.World(opts, "status-ship")
    sandbox = w.provider()

    def paid(*amounts):
        """One card payment that pays bills of these amounts."""
        account = w.account(mode="test")
        attempt = w.start(w.issued(account, sum(amounts)))
        sandbox.complete(attempt.provider_ref, "succeeded")
        payment = attempts.sync(attempt).payment
        if len(amounts) == 1:
            return attempt, payment.allocations.get().invoice
        whole = payment.allocations.get().invoice
        credits.credit(whole, "Billed apart", lines=[{"line": whole.lines.get().pk, "amount": sum(amounts)}])
        bills = [w.issued(account, amount) for amount in amounts]
        for bill in bills:
            payments.use_credit(bill)
        return attempt, *bills

    def refund(attempt, amount):
        sandbox.complete(attempt.provider_ref, "refunded", amount)
        attempts.sync(attempt)
        bt.assert_books(attempt.account)
        return Payment.objects.get(attempt=attempt)

    def credit(bill, amount):
        credits.credit(bt.fresh(bill), "Sent back", lines=[{"line": bill.lines.get().pk, "amount": amount}])

    def ship(bill):
        row = invoices.status(bill)
        assert not row.balance_amount, "the customer is never asked for it again"
        return row.is_paid, row.has_shortfall, row.is_disputed, row.funds_cleared
    clear, short, credited = (True, False, False, True), (True, True, False, False), (False, False, False, False)
    attempt, bill = paid(5000)
    assert ship(bill) == clear, f"paid by card: {ship(bill)}"
    refund(attempt, 2000)
    assert ship(bill) == short, f"a: a part was sent back at the provider: {ship(bill)}"
    credit(bill, 2000)
    assert ship(bill) == clear, f"a: the credit note says what for: {ship(bill)}"

    attempt, bill = paid(5000)
    back = refund(attempt, 5000).refunds.get()
    credit(bill, 2000)
    assert ship(bill) == short, f"b: all was sent back, and a part is no explanation: {ship(bill)}"
    credit(bill, 3000)
    assert ship(bill) == credited, f"b: nothing is sold any more: {ship(bill)}"
    attempt, bill = paid(5000)
    back = refund(attempt, 5000).refunds.get()
    sandbox.settle_refund(back.provider_ref, "failed")
    attempts.sync(attempt)
    assert ship(bill) == clear, f"c: it failed, so the money is here: {ship(bill)}"

    attempt, one, two = paid(5000, 5000)
    refund(attempt, 5000)
    assert (ship(one), ship(two)) == (short, short), "e: nobody knows for which goods"
    credit(one, 5000)
    assert (ship(one), ship(two)) == (credited, clear), "e: the credit note says it"

    attempt, bill = paid(5000)
    ref = sandbox.dispute(attempt.provider_ref, is_question=True)
    attempts.sync(attempt)
    assert ship(bill) == (True, False, True, False), f"f: the customer's bank asks: {ship(bill)}"
    sandbox.settle_dispute(ref, "won")
    attempts.sync(attempt)
    assert ship(bill) == clear, f"f: closed in our favour: {ship(bill)}"

    attempt, bill = paid(5000)
    credit(bill, 2000)
    assert ship(bill) == clear, "g: a credit note first"
    refund(attempt, 2000)
    assert ship(bill) == clear, f"g: then its money goes back: {ship(bill)}"


@th.django_unit_test("status: one query, no commit, and sees the caller's own changes")
def test_inside_a_transaction(opts):
    from django.db import connection, transaction
    from django.test.utils import CaptureQueriesContext
    from mojo.apps.billing.models import Payment
    from mojo.apps.billing.services import invoices
    w = bt.World(opts, "status-tx")
    account = w.account()
    bill = w.issued(account)
    try:
        with transaction.atomic():
            w.pay(account, 100, bill)
            connection.queries_log.clear()   # a full log (9000 queries) captures nothing
            with CaptureQueriesContext(connection) as queries:
                assert invoices.status(bill).is_paid, "it must see the caller's uncommitted payment"
            assert connection.in_atomic_block, "it must leave the caller's transaction open"
            assert len(queries) == 1, \
                f"a second query could report a returned payment as cleared: {len(queries)}"
            assert " UPDATE" not in queries[0]["sql"].upper(), "it must take no lock"
            raise RuntimeError("rolled back")
    except RuntimeError:
        pass
    assert not Payment.objects.filter(account=account).exists(), "it committed the caller's work"
    assert not invoices.status(bill).is_paid, "after the rollback the invoice is unpaid"


@th.django_unit_test("status: the same over REST, in the list and the record")
def test_status_over_rest(opts):
    from mojo.apps.billing.models import Invoice
    from mojo.apps.billing.services import invoices
    w = bt.World(opts, "status-rest")
    account, boss = w.account(), w.staff("view_billing")
    bills = {name: w.issued(account) for name in ("open", "part_paid", "overdue", "paid", "written_off", "void")}
    bills["draft"] = w.draft(account)
    w.pay(account, 40, bills["part_paid"])
    w.pay(account, 100, bills["paid"])
    invoices.write_off(bills["written_off"], "x")
    invoices.void(bills["void"], "x")
    Invoice.objects.filter(pk=bills["overdue"].pk).update(due_on="2020-01-01")
    listed = {row["id"]: row for row in boss.get("invoice", account=account.pk, size=100).json["data"]}
    for name, bill in bills.items():
        full = boss.get(f"invoice/{bill.pk}").json["data"]
        assert full["status"] == listed[bill.pk]["status"] == invoices.status(bill).status == name, \
            f"{name}: record {full['status']}, list {listed[bill.pk]['status']}"
        assert full["paid_amount"] == listed[bill.pk]["paid_amount"] == {"part_paid": 40, "paid": 100}.get(name, 0), \
            f"{name}: paid_amount is {full['paid_amount']}"
    for query in ({"status": "paid"}, {"paid_amount": 100}, {"is_paid": "true"}):
        assert boss.get("invoice", **query).status_code < 500, f"filtering by {query} must not be a server error"
