"""Billing jobs. Each may run more than once, so each reads the row first."""
import datetime

from mojo.apps import jobs
from mojo.apps.incident import report_event_suppressed
from mojo.helpers import dates
from mojo.apps.billing.models import (
    AccountingConnection, AccountingLink, BillingEvent, BillingProvider, Invoice, IssuerProfile,
    ProviderEvent, Refund, TaxRecord)
from mojo.apps.billing.services import (
    accounting, attempts, events, reconcile, recurring, refunds, renewals, tax_records, taxes, webhooks)
from mojo.apps.billing.services.accounting import queue

WAIT = datetime.timedelta(minutes=5)
GIVE_UP = renewals.GIVE_UP
MAX_ROWS = 200
TAX_WAIT = datetime.timedelta(minutes=15)       # a short outage is no news


def handle_event(job):
    event = ProviderEvent.objects.select_related("provider").filter(pk=job.payload["event"]).first()
    if event is not None:
        webhooks.handle(event)


def send_event(job):
    event = BillingEvent.objects.filter(pk=job.payload["event"], sent_at=None).first()
    # Without its handler, as in a process still on the old code, it stays unsent.
    if event is not None and events.has_handler(event.kind):
        events.send(event)
        BillingEvent.objects.filter(pk=event.pk).update(sent_at=dates.utcnow())


def send_refund(job):
    refunds.send(Refund.objects.get(pk=job.payload["refund"]))


def run_due(job):
    """Once an hour: one job for each account with something to do."""
    now = dates.utcnow()
    for pk in recurring.due_accounts(now):
        jobs.publish("mojo.apps.billing.asyncjobs.run_account", {"account": pk}, max_retries=0,
                     idempotency_key=f"billing-run-{pk}-{now:%Y%m%d%H}")


def run_account(job):
    pk = job.payload["account"]
    try:
        recurring.run_account(pk)
    except Exception:
        report_event_suppressed("Billing an account failed. It is tried again every hour", key=pk,
                                category="billing:run_failed", level=6, group=None,
                                window=86400, account=pk)
        raise


def sync_accounting(job):
    row = AccountingConnection.objects.filter(pk=job.payload["connection"], is_active=True).first()
    if row is None or not accounting.is_on(row):
        return
    stopped = queue.run(row)
    if stopped:
        _tell_staff(row.issuer, "billing:accounting_stopped",
                    f"Nothing goes to accounting until somebody did this: {stopped}",
                    AccountingConnection.objects.filter(pk=row.pk))
    links, since = AccountingLink.objects.filter(connection=row), dates.utcnow() - GIVE_UP
    failed = links.filter(status="failed")
    _tell_staff(row.issuer, "billing:accounting_failed", "Documents for accounting wait for a person", failed)
    if not (stopped or failed.exists() or links.filter(status="sent", tried_at__gt=since).exists()):
        _tell_staff(row.issuer, "billing:accounting_stuck",
                    "The accounting system gives no answer, and documents have waited for 3 days",
                    queue.waiting(row).filter(created__lte=since))


def tax_sweep(job):
    """Go on with one business's drafts and records that wait for its tax service. Staff
    hear once a day of those that do not go on by themselves."""
    issuer, now = IssuerProfile.objects.get(pk=job.payload["issuer"]), dates.utcnow()
    unanswered = taxes.retry(issuer)
    tax_records.send(issuer)
    drafts = Invoice.objects.filter(issuer=issuer, state="draft")
    records = TaxRecord.objects.filter(invoice__issuer=issuer)
    if unanswered:
        _tell_staff(issuer, "billing:tax_waiting", "Invoices wait, because the tax service gives no answer",
                    drafts.filter(tax_status="waiting", created__lte=now - TAX_WAIT))
    _tell_staff(issuer, "billing:tax_held", "Invoices wait until someone corrects what their tax needs",
                drafts.filter(tax_status="held", recurring_on__isnull=False))
    _tell_staff(issuer, "billing:tax_record_failed", "The tax service refused a sale or a reversal",
                records.filter(status="failed"))
    _tell_staff(issuer, "billing:tax_record_stuck",
                "The tax service could not be told of a sale or a reversal for 3 days",
                records.filter(status="waiting", created__lte=now - GIVE_UP))


def _tell_staff(issuer, category, details, rows):
    """One incident a day for each business, however many rows it is about."""
    found = list(rows.order_by("pk").values_list("pk", flat=True))
    if found:
        report_event_suppressed(details, key=issuer.pk, category=category, level=6, group=None,
                                window=86400, issuer=issuer.pk, count=len(found), ids=found[:MAX_ROWS])


def check_providers(job):
    """Once a day: one job for each provider whose money can move."""
    for row in reconcile.due():
        jobs.publish("mojo.apps.billing.asyncjobs.check_provider", {"provider": row.pk},
                     max_retries=0, idempotency_key=f"billing-check-{row.pk}-{dates.utcnow():%Y%m%d}")


def check_provider(job):
    reconcile.run(BillingProvider.objects.get(pk=job.payload["provider"]))


def sweep(job):
    """What a webhook, a job or a time limit missed."""
    attempts.sweep(attempts.due())
    refunds.sweep(refunds.due())
    again(ProviderEvent.objects.filter(status="received"), "handle_event", "billing:webhook_stuck",
          "A payment webhook could not be handled for 3 days")
    again(BillingEvent.objects.filter(sent_at=None), "send_event", "billing:event_unsent",
          "A billing event could not be sent for 3 days")


def again(rows, name, category, details):
    """Publish each row's job again, once an hour for 3 days. Then one incident."""
    now = dates.utcnow()
    # In any order, so that rows which always fail cannot take every turn.
    waiting = rows.filter(created__lte=now - WAIT, created__gt=now - GIVE_UP).order_by("?")
    for pk in waiting.values_list("pk", flat=True)[:MAX_ROWS]:
        jobs.publish(f"mojo.apps.billing.asyncjobs.{name}", {"event": pk}, max_retries=0,
                     idempotency_key=f"billing-{name}-{pk}-{now:%Y%m%d%H}")
    given_up = rows.filter(created__lte=now - GIVE_UP,
                           created__gt=now - GIVE_UP - datetime.timedelta(days=1)).order_by("pk")
    for pk in given_up.values_list("pk", flat=True)[:MAX_ROWS]:
        report_event_suppressed(details, key=pk, category=category, level=6, group=None,
                                window=2 * 86400, event=pk)
