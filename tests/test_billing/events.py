"""Billing events reach a project's own code: after the commit, and at least once."""
import datetime

from testit import helpers as th
from tests.test_billing import _helpers as bt

SEND = bt.JOBS + "send_event"


def _event(account, kind):
    from mojo.apps.billing.models import BillingEvent
    return BillingEvent.objects.filter(account=account, kind=kind).order_by("-pk").first()


class _Listening:
    """Handlers on one kind, for one account, taken off again afterwards."""

    def __init__(self, kind, account, *handlers):
        self.kind = kind
        self.handlers = [self._only(account, handler) for handler in handlers]

    @staticmethod
    def _only(account, handler):
        def run(event):
            if event.account_id == account.pk:
                handler(event)
        return run

    def __enter__(self):
        from mojo.apps import billing
        for handler in self.handlers:
            billing.on(self.kind, handler)

    def __exit__(self, *args):
        from mojo.apps.billing.services import events
        for handler in self.handlers:
            events.off(self.kind, handler)


@th.django_unit_test("events: sent after the commit, all handlers again after a failure")
def test_delivery(opts):
    from django.db import transaction
    from mojo.apps.jobs.models import Job
    from mojo.apps.billing.services import invoices
    w = bt.World(opts, "ev-send")
    account, seen, broken = w.account(), [], [True]

    def first(event):
        seen.append(("first", event.invoice_id, event.kind))
        if broken[0]:
            raise ValueError("not now")

    def second(event):
        seen.append(("second", event.invoice_id, event.kind))
    draft = w.draft(account)
    with _Listening("invoice.issued", account, first, second):
        try:
            with transaction.atomic():
                invoices.issue(draft)
                lost = _event(account, "invoice.issued").pk
                raise ZeroDivisionError
        except ZeroDivisionError:
            pass
        assert not Job.objects.filter(func=SEND, payload__event=lost).exists(), "a rollback sends nothing"
        invoices.issue(draft)
        event = _event(account, "invoice.issued")
        assert event.sent_at is None and not seen, "the call itself runs no handler"
        mine = {"func": SEND, "payload": {"event": event.pk}}
        assert th.run_pending_jobs(**mine) == 1, "one job is queued"
        told = [("first", draft.pk, "invoice.issued"), ("second", draft.pk, "invoice.issued")]
        assert seen == told, f"one failing handler does not stop the next: {seen}"
        assert bt.fresh(event).sent_at is None, "and the event is not sent yet"
        broken[0] = False
        assert th.run_pending_jobs(status="failed", **mine) == 1, "it runs again"
        assert seen == told * 2 and bt.fresh(event).sent_at, "for all of them, and then it is sent"
        from mojo.apps.billing import asyncjobs
        asyncjobs.send_event(th.objict(payload={"event": event.pk}))
        assert seen == told * 2, "a job that runs twice sends once"


@th.django_unit_test("events: nobody listens, nothing is queued")
def test_no_listener(opts):
    from mojo.apps.jobs.models import Job
    w = bt.World(opts, "ev-none")
    account = w.account()
    w.pay(account, 5)
    event = _event(account, "payment.cleared")
    assert event.sent_at is not None, "it counts as sent, so the sweep does not see it"
    assert not Job.objects.filter(func=SEND, payload__event=event.pk).exists(), "and there is no job"
    from mojo.apps.billing import asyncjobs
    type(event).objects.filter(pk=event.pk).update(sent_at=None)
    asyncjobs.send_event(th.objict(payload={"event": event.pk}))
    assert bt.fresh(event).sent_at is None, "a job process without the handler must not count it as sent"


@th.django_unit_test("events: an unknown kind is refused, to listen to and to write")
def test_unknown_kind(opts):
    from mojo.apps import billing
    from mojo.apps.billing.services import events, ledger
    w = bt.World(opts, "ev-kind")
    for call in (lambda: billing.on("invoice.payed", print),
                 lambda: ledger.record(None, issuer_id=w.issuer.pk, kind="invoice.payed")):
        try:
            call()
        except ValueError:
            continue
        raise AssertionError("a misspelled kind would never be sent, so it must be refused")
    assert not events.has_handler("discount.ended"), "nothing listens by itself"


@th.django_unit_test("events: paid and reopened are told once, whatever made it so")
def test_paid_and_reopened(opts):
    from mojo.apps.billing.models import BillingEvent
    from mojo.apps.billing.services import credits, invoices, payments
    w = bt.World(opts, "ev-paid")
    account = w.account()

    def told(invoice):
        return list(BillingEvent.objects.filter(
            invoice=invoice, kind__in=("invoice.paid", "invoice.reopened")).order_by("pk").values_list("kind", flat=True))
    assert told(w.issued(account, 0)) == ["invoice.paid"], "a zero invoice is paid when it is issued"
    bill = w.issued(account)
    assert told(bill) == [], "issuing is not reopening"
    w.pay(account, 40, bill)
    assert told(bill) == [], "a part is not paid"
    rest = w.pay(account, 60, bill)
    assert told(bill) == ["invoice.paid"], "now it is"
    payments.return_payment(rest, "Bounced")
    assert told(bill) == ["invoice.paid", "invoice.reopened"], "and now it is not"
    event = _event(account, "invoice.reopened")
    assert (event.actor, event.user_id) == ({"credential_kind": "system"}, None), f"nobody did it: {event.actor}"
    assert event.data["balance_amount"] == 60, f"with what is owed: {event.data}"
    both = w.issued(account)
    mixed = w.pay(account, 100, (both, 40))
    payments.use_credit(both, 60)
    payments.return_payment(mixed, "Bounced")
    assert told(both) == ["invoice.paid", "invoice.reopened"], f"once, though it paid in two parts: {told(both)}"
    assert _event(account, "invoice.reopened").data["balance_amount"] == 100, "with all of what is owed"
    forgiven = w.issued(account)
    invoices.write_off(forgiven, "x")
    assert told(forgiven) == [], "a debt that is forgiven is not paid"
    credited = w.issued(account)
    credits.credit(credited, "x")
    assert told(credited) == [], "and neither is one that was credited in full"


@th.django_unit_test("events: a stuck one is tried hourly for 3 days")
def test_again(opts):
    from mojo.apps.billing import asyncjobs
    from mojo.apps.billing.models import BillingEvent
    from mojo.helpers import dates
    w = bt.World(opts, "ev-again")
    account = w.account()
    mine = BillingEvent.objects.filter(pk=_event(account, "account.created").pk)
    for age, count in (({"minutes": 1}, 0), ({"minutes": 6}, 1), ({"days": 2}, 1), ({"days": 5}, 0)):
        mine.update(sent_at=None, created=dates.utcnow() - datetime.timedelta(**age))
        with th.capture_publishes(lambda c: c["func"] == SEND and c["payload"]["event"] == mine[0].pk) as calls:
            asyncjobs.again(mine.filter(sent_at=None), "send_event", "billing:event_unsent", "unsent")
        assert len(calls) == count, f"after {age}: {len(calls)} jobs"
