"""The accounting queue: every document goes once, in order for each customer."""
import datetime

from objict import objict
from testit import helpers as th
from tests.test_billing import _helpers as bt

SYNC = bt.JOBS + "sync_accounting"


def _run(books):
    from mojo.apps.billing.services.accounting import queue
    queue.run(bt.fresh(books.row), connector=books.connector)


def _held(books):
    """(kind, amount) of every document there, in the order it arrived."""
    return [(row.kind, row.total_amount) for row in books.documents()]


def _waiting(books):
    from mojo.apps.billing.services.accounting import queue
    return list(queue.waiting(bt.fresh(books.row)))


def _link(books, **match):
    from mojo.apps.billing.models import AccountingLink
    return AccountingLink.objects.get(connection=books.row, **match)


def _later(books):
    """Eleven minutes pass."""
    from mojo.apps.billing.models import AccountingLink
    from mojo.helpers import dates
    AccountingLink.objects.filter(connection=books.row, status="unknown").update(
        tried_at=dates.utcnow() - datetime.timedelta(minutes=11))


@th.django_unit_test("accounting queue: a rolled back issue queues nothing")
def test_rollback_queues_nothing(opts):
    from django.db import transaction
    from mojo.apps.billing.services import invoices
    w = bt.World(opts, "que-roll")
    books, draft = w.books(), w.draft(w.account(mode="test"))
    try:
        with transaction.atomic():
            invoices.issue(draft)
            assert len(_waiting(books)) == 1, "it waits inside the transaction"
            raise ZeroDivisionError
    except ZeroDivisionError:
        pass
    assert _waiting(books) == [], "and is gone with it"


@th.django_unit_test("accounting queue: a bill and its place in the queue become visible together")
def test_issue_queues_in_same_transaction(opts):
    from django.db import transaction
    from mojo.apps.billing.services import invoices
    w = bt.World(opts, "que-same")
    books, draft = w.books(), w.draft(w.account(mode="test"))

    def outside(_):
        return bt.fresh(draft).state, len(_waiting(books))
    with transaction.atomic():
        invoices.issue(draft)
        assert bt.at_once(1, outside) == [("draft", 0)], "before the commit nobody sees either"
    assert bt.at_once(1, outside) == [("issued", 1)], "after it everybody sees both"


@th.django_unit_test("accounting queue: a document goes once, also with two runs at the same time")
def test_sent_once(opts):
    w = bt.World(opts, "que-once")
    books = w.books()
    w.issued(w.account(mode="test"), 100)
    _run(books)
    _run(books)
    assert (_held(books), books.calls()) == ([("invoice", 100)], ["send"]), f"sent once: {books.calls()}"
    link = _link(books)
    assert (link.status, link.remote_ref) == ("sent", f"fdoc_{link.event.uuid}") and link.tried_at, f"{link.__dict__}"
    customers = [w.account(mode="test") for _ in range(3)]
    for account in customers:
        for amount in (1, 2):
            w.issued(account, amount)
    bt.at_once(2, lambda _: _run(books))
    _run(books)
    assert sorted(_held(books)[1:]) == sorted([("invoice", 1), ("invoice", 2)] * 3), f"{_held(books)}"
    assert books.calls() == ["send"] * 7, f"each was sent once, and none looked up: {books.calls()}"


@th.django_unit_test("accounting queue: no answer, before or after it arrived, still makes one record")
def test_timeout_before_and_after(opts):
    for how, calls in (("before", ["send", "find", "send"]), ("after", ["send", "find"])):
        w = bt.World(opts, f"que-{how}")
        books = w.books()
        w.issued(w.account(mode="test"), 100)
        w.issued(w.account(mode="test"), 200)
        books.fail_next(how)
        _run(books)
        assert _link(books).status == "unknown", f"{how}: nobody knows, so nothing is said"
        assert books.calls() == ["send"], f"{how}: and the run stops, the system may be down: {books.calls()}"
        _run(books)
        assert [row.total_amount for row in books.documents() if row.total_amount == 200], f"{how}: others go on"
        assert _link(books, event__invoice__total_amount=100).status == "unknown", f"{how}: it waits ten minutes"
        _later(books)
        _run(books)
        link = _link(books, event__invoice__total_amount=100)
        assert link.status == "sent" and link.remote_ref, f"{how}: then it is settled"
        assert sorted(_held(books)) == [("invoice", 100), ("invoice", 200)], f"{how}: one record each"
        mine = books.calls()[:1] + books.calls()[2:]
        assert mine == calls, f"{how}: it is looked up first: {mine}"


@th.django_unit_test("accounting queue: a refused document waits for a person")
def test_refused_then_retry(opts):
    from mojo.apps.billing.services.accounting import queue
    from mojo.apps.jobs.models import Job
    w = bt.World(opts, "que-no")
    books = w.books()
    group = w.group()
    bill = w.issued(w.account(group, mode="test"), 100)
    books.fail_next("refused")
    _run(books)
    _later(books)
    _run(books)
    link = _link(books)
    assert (link.status, link.error) == ("failed", "The fake books refused this document"), f"{link.__dict__}"
    assert books.calls() == ["send"], "it is not tried again by itself"
    path, body = f"accounting_link/{link.pk}", {"retry": True}
    assert w.staff("view_billing").post(path, body).status_code == 403, "a viewer cannot"
    perms = [*bt.STAFF, "configure_billing"]
    for who, caller in (("a member", w.signed_in(w.member(group, *perms))), ("a group's key", w.key(group, *perms))):
        for got in (caller.get(path), caller.post(path, {**body, "group": group.pk}),
                    caller.get(f"accounting/{books.row.pk}")):
            assert got.status_code == 403, f"{who} of the customer's own group is refused: {got.status_code} {got.json}"
    boss = w.staff("manage_billing")
    data = boss.get("accounting_link", connection=books.row.pk, status="failed").json["data"]
    assert [(row["event"]["kind"], row["event"]["account"]["name"], row["event"]["invoice"]["number"])
            for row in data] == [("invoice.issued", "Customer", bill.number)], f"staff see what it is: {data}"
    got = boss.post(path, body)
    assert got.status_code == 200 and (got.json["data"]["status"], got.json["data"]["error"]) == ("unknown", ""), \
        f"it may go again: {got.json}"
    assert Job.objects.filter(func=SYNC, payload__connection=books.row.pk).count() == 1, "at once"
    assert bt.answer(boss.post(path, body)) == (409, "wrong_state"), "a repeat finds it is not failed any more"
    assert bt.refusal(queue.retry, link) == "wrong_state", "also from code"
    _run(books)
    assert (_link(books).status, books.calls()) == ("sent", ["send", "find", "send"]), f"{books.calls()}"


@th.django_unit_test("accounting queue: a credit note never arrives before its bill")
def test_order_per_customer(opts):
    from mojo.apps.billing.services import credits
    from mojo.apps.billing.services.accounting import queue
    w = bt.World(opts, "que-order")
    books, account = w.books(), w.account(mode="test")
    credits.credit(w.issued(account, 100), "x")
    for how in ("refused", "before"):
        books.fail_next(how)
        _run(books)
        _run(books)
        assert _held(books) == [], f"{how}: the credit note waits with it"
        if how == "refused":
            assert queue.counts(books.row) == {"waiting": 1, "unknown": 0, "failed": 1}, f"{queue.counts(books.row)}"
            queue.retry(_link(books))
    _later(books)
    _run(books)
    assert _held(books) == [("invoice", 100), ("credit_note", -100)], f"in order: {_held(books)}"
    assert queue.counts(books.row) == {"waiting": 0, "unknown": 0, "failed": 0}, "nothing is left"


@th.django_unit_test("accounting queue: one customer's trouble does not hold the others")
def test_one_customer_does_not_hold_another(opts):
    w = bt.World(opts, "que-other")
    books, one, two = w.books(), w.account(mode="test"), w.account(mode="test")
    for account, amount in ((one, 1), (two, 2), (one, 3), (two, 4)):
        w.issued(account, amount)
    books.fail_next("refused")
    _run(books)
    assert _held(books) == [("invoice", 2), ("invoice", 4)], f"only the first waits: {_held(books)}"


@th.django_unit_test("accounting queue: a payout goes too, and no customer's trouble holds it")
def test_payout(opts):
    from mojo.apps.billing.models import BillingEvent, Payout, PayoutItem
    from mojo.apps.billing.services import ledger
    w = bt.World(opts, "que-payout")
    books, provider = w.books(), w.provider().row
    w.issued(w.account(mode="test"), 100)

    def pay_out(amount):
        row = Payout.objects.create(provider=provider, provider_ref=str(amount), amount=amount, currency="USD",
                                    status="paid", contents="complete", arrives_on="2026-12-04")
        PayoutItem.objects.create(payout=row, provider_ref="x", kind="payment", gross_amount=amount, fee_amount=0,
                                  net_amount=amount)
        ledger.record(None, issuer_id=w.issuer.pk, kind="payout.paid", data={"payout": row.pk, "mode": "test"})
    pay_out(70)
    pay_out(80)
    books.fail_next("refused")
    _run(books)
    assert _held(books) == [("payout", 70), ("payout", 80)], f"the bill was refused: {_held(books)}"
    link = _link(books, event__data__payout=Payout.objects.get(provider=provider, amount=70).pk)
    boss = w.staff("view_billing")
    data = boss.get(f"accounting_link/{link.pk}").json["data"]
    assert (data["event"]["kind"], data["event"]["account"]) == ("payout.paid", None), f"it has no customer: {data}"
    event = BillingEvent.objects.get(pk=link.event_id)
    assert boss.get(f"event/{event.pk}").json["data"]["data"]["payout"], "global staff read its event"
    pay_out(90)
    pay_out(95)
    books.fail_next("refused")
    _run(books)
    _run(books)
    assert _held(books) == [("payout", 70), ("payout", 80)], "a later payout waits for one that was refused"


@th.django_unit_test("accounting queue: a bill without a code goes, and so do its payment and the next bill")
def test_empty_code_still_goes(opts):
    w = bt.World(opts, "que-empty")
    books, account = w.books(), w.account(mode="test")
    w.pay(account, 100, w.issued(account, 100))
    w.issued(account, 200)
    _run(books)
    assert _held(books) == [("invoice", 100), ("payment", -100), ("invoice", 200)], f"{_held(books)}"
    assert {line.accounting_code for row in books.documents() for line in row.lines} == {""}, "each without one"


@th.django_unit_test("accounting queue: a connection made later catches up")
def test_later_connection_catches_up(opts):
    from mojo.apps.billing.services import invoices
    w = bt.World(opts, "que-late")
    account = w.account(mode="test")
    invoices.void(w.issued(account, 100), "x")
    w.pay(account, 50, w.issued(account, 200))
    books = w.books()
    data = w.staff().get(f"accounting/{books.row.pk}").json["data"]
    assert data["queue"] == {"waiting": 4, "unknown": 0, "failed": 0}, f"staff see what waits: {data['queue']}"
    _run(books)
    assert _held(books) == [("invoice", 100), ("void", -100), ("invoice", 200), ("payment", -50)], f"{_held(books)}"


@th.django_unit_test("accounting queue: nothing from before its first day, until that is moved")
def test_starts_on(opts):
    from mojo.apps.billing.models import AccountingConnection, BillingEvent
    w = bt.World(opts, "que-start", timezone="America/Los_Angeles")
    account = w.account(mode="test")
    for amount, created in ((1, "2026-12-01T07:59Z"), (2, "2026-12-01T08:00Z")):    # midnight there
        bill = w.issued(account, amount)
        BillingEvent.objects.filter(invoice=bill).update(created=created)
    books = w.books(starts_on="2026-12-01")
    _run(books)
    assert _held(books) == [("invoice", 2)], f"from midnight at the business: {_held(books)}"
    AccountingConnection.objects.filter(pk=books.row.pk).update(starts_on="2026-11-30")
    _run(books)
    assert _held(books) == [("invoice", 2), ("invoice", 1)], f"an earlier day sends the older ones: {_held(books)}"


@th.django_unit_test("accounting queue: off and on again sends what is new, and nothing twice")
def test_off_and_on_sends_nothing_twice(opts):
    from mojo.apps.billing import asyncjobs, cronjobs
    from mojo.apps.billing.models import AccountingConnection
    w = bt.World(opts, "que-off")
    books, account = w.books(), w.account(mode="test")
    job = objict(payload={"connection": books.row.pk})

    def mine(call):
        return call["func"] == SYNC and call["payload"] == job.payload

    def switch(on):
        AccountingConnection.objects.filter(pk=books.row.pk).update(is_active=on)
    w.issued(account, 1)
    asyncjobs.sync_accounting(job)
    switch(False)
    w.issued(account, 2)
    asyncjobs.sync_accounting(job)
    with th.capture_publishes(mine) as calls:
        cronjobs.sync_accounting()
        assert not calls, "the schedule leaves it out"
        assert _held(books) == [("invoice", 1)], f"while it is off nothing goes: {_held(books)}"
        switch(True)
        cronjobs.sync_accounting()
        assert len(calls) == 1, "and takes it up again"
    asyncjobs.sync_accounting(job)
    assert (_held(books), books.calls()) == ([("invoice", 1), ("invoice", 2)], ["send", "send"]), f"{_held(books)}"


@th.django_unit_test("accounting queue: test records and live ones never meet")
def test_test_records_stay_out_of_live(opts):
    from mojo.apps.billing.models import AccountingConnection
    from mojo.apps.billing.services.accounting import queue
    w = bt.World(opts, "que-mode")
    books = w.books()
    w.issued(w.account(mode="live"), 1)
    w.issued(w.account(mode="test"), 2)
    w.issued(w.account(mode="test", issuer=w.new_issuer()), 3)
    _run(books)
    assert _held(books) == [("invoice", 2)], f"only its own issuer's test records: {_held(books)}"
    live = AccountingConnection(pk=0, issuer=w.issuer, kind="fake", mode="live", starts_on=books.row.starts_on)
    assert [event.invoice.total_amount for event in queue.waiting(live)] == [1], "and the other way round"
    assert bt.refusal(queue.run, live) == "not_supported", "the fake is never for live ones"


@th.django_unit_test("accounting queue: a draft that is thrown away is no document")
def test_voided_draft_is_no_document(opts):
    from mojo.apps.billing.services import invoices
    w = bt.World(opts, "que-draft")
    books = w.books()
    invoices.void(w.draft(w.account(mode="test")), "x")
    assert _waiting(books) == [], "it was never a bill"


@th.django_unit_test("accounting queue: an imported bill is looked up and never sent, and what follows goes after it")
def test_imported_is_matched(opts):
    from mojo.apps.billing.services import credits
    w = bt.World(opts, "que-imp")
    account, other = w.account(mode="test"), w.account(mode="test")
    books = w.books()
    bill = w.imported(account, "1042", 500)
    w.pay(account, 200, bill)
    credits.credit(bill, "Late", lines=[{"line": bill.lines.get().pk, "amount": 100}])
    w.issued(other, 30)
    _run(books)
    link = _link(books, event__kind="invoice.imported")
    assert (link.status, link.error) == ("failed", "There is no invoice 1042"), "it is not there"
    assert _held(books) == [("invoice", 30)], "what is about it waits, and other customers do not"
    books.add_older("1042", 500)
    from mojo.apps.billing.services.accounting import queue
    queue.retry(link)
    _run(books)
    link.refresh_from_db()
    assert (link.status, link.remote_ref) == ("sent", "fdoc_1042"), "found by its number"
    assert _held(books) == [("invoice", 30), ("payment", -200), ("credit_note", -100)], "and then the rest goes"
    payment, note = books.documents()[1:]
    assert (payment.lines[0].invoice_ref, note.corrects_ref) == ("fdoc_1042", "fdoc_1042"), \
        "both say which record there they are for"
    assert _waiting(books) == [], "nothing is left"
    assert books.calls().count("send") == 3, f"it was never sent: {books.calls()}"


@th.django_unit_test("accounting queue: no answer about an imported bill, and it is asked again")
def test_imported_without_an_answer(opts):
    w = bt.World(opts, "que-imp-out")
    books = w.books()
    w.imported(w.account(mode="test"), "1042", 500)
    books.add_older("1042", 500)
    books.fail_next("before")
    _run(books)
    assert _link(books).status == "unknown", "nobody knows yet"
    _later(books)
    _run(books)
    assert (_link(books).status, _held(books)) == ("sent", []), "found the next time, and nothing was made"


@th.django_unit_test("accounting queue: an imported bill is looked up whatever the first day is")
def test_imported_before_the_first_day(opts):
    from mojo.apps.billing.models import BillingEvent
    w = bt.World(opts, "que-imp-old")
    account = w.account(mode="test")
    bill = w.imported(account, "1042", 500)
    w.issued(account, 40)
    w.pay(account, 70, w.imported(account, "7", 70))
    BillingEvent.objects.filter(account=account).update(created="2026-02-01T12:00Z")
    books = w.books(starts_on="2026-03-01")
    books.add_older("1042", 500)
    w.issued(account, 20)
    w.pay(account, 500, bill)
    _run(books)
    assert (_link(books, event__invoice=bill).status, _held(books)) == (
        "sent", [("invoice", 20), ("payment", -500)]), "or its payment would have nothing to go to"
    assert _link(books, status="failed").event.data["number"] == "7", \
        "one that was settled before, in other books, stops nobody"


@th.django_unit_test("accounting queue: an import that was undone holds nothing up")
def test_imported_and_undone(opts):
    from mojo.apps.billing.services import invoices
    from mojo.apps.billing.services.accounting import queue
    w = bt.World(opts, "que-imp-void")
    account, books = w.account(mode="test"), w.books()
    typo = w.imported(account, "1024", 500)
    w.pay(account, 500, typo)
    _run(books)
    assert queue.counts(books.row) == {"waiting": 1, "unknown": 0, "failed": 1}, "there is no such number"
    invoices.undo_import(typo, "Typed wrong")
    assert queue.counts(books.row) == {"waiting": 1, "unknown": 0, "failed": 0}, "only the payment is left"
    books.add_older("1042", 500)
    right = w.imported(account, "1042", 500)
    _run(books)
    assert _link(books, event__invoice=right).status == "sent", "the right one is found"
    assert [(line.kind, line.invoice_ref) for line in books.documents()[0].lines] == [("credit", "")], \
        "and the payment goes out as credit"
    invoices.undo_import(right, "Wrong due date")
    w.imported(account, "1042", 500, due_on="2026-03-01")
    _run(books)
    assert (_waiting(books), _held(books)) == ([], [("payment", -500)]), "once more, and no bill was ever made there"
    bt.assert_books(account)
