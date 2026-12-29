"""Sends each document to a connection once.

What waits is worked out from the events, never stored, so a business that connects
later catches up. A link is saved before anyone is called, and it is what makes it once.
"""
import datetime

from django.db.models import Count, Exists, OuterRef, Q, Subquery

from mojo.apps import jobs
from mojo.helpers import dates
from mojo.apps.billing.errors import BillingError
from mojo.apps.billing.models import AccountingLink, BillingEvent
from mojo.apps.billing.services import accounting
from . import documents
from .base import IMPORTED, AccountingRefused, AccountingUnavailable

WAIT = datetime.timedelta(minutes=10)
MAX_SENT = 200


def _links(connection, **match):
    return Exists(AccountingLink.objects.filter(
        connection=connection, event=OuterRef("pk"), **match))


def waiting(connection):
    """Every document that has not arrived, oldest first. An imported bill is only looked up
    there, so the first day of the connection does not count for it. One that was undone is
    left out."""
    rows = documents.events(connection.issuer, connection.mode, since=connection.starts_on)
    imported = documents.events(connection.issuer, connection.mode).filter(kind="invoice.imported")
    return (rows | imported).exclude(
        kind__in=("invoice.imported", "invoice.import_undone"), invoice__number=None).filter(
        ~_links(connection, status="sent"))


def counts(connection):
    """`waiting` was never tried, `unknown` has no answer yet, `failed` needs a person."""
    links = AccountingLink.objects.filter(connection=connection)
    found = dict(links.values_list("status").annotate(Count("pk")))
    return {"waiting": waiting(connection).filter(~_links(connection)).count(),
            "unknown": found.get("unknown", 0), "failed": found.get("failed", 0)}


def publish(connection_id):
    jobs.publish("mojo.apps.billing.asyncjobs.sync_accounting", {"connection": connection_id},
                 max_retries=0)


def run(connection, connector=None):
    """Send what waits, oldest first. A customer whose document could not go is skipped
    from there on, because a credit note cannot arrive before its bill."""
    connector = connector or accounting.connect(connection)
    held, sent, last = set(), 0, 0
    while True:
        page = list(waiting(connection).filter(pk__gt=last).exclude(
            account__in=held)[:documents.PAGE])
        if not page:
            return
        links = {link.event_id: link for link in AccountingLink.objects.filter(
            connection=connection, event__in=page)}
        for event, document in zip(page, documents.build(page, today=True)):
            if event.account_id in held:
                continue
            link = links.get(event.pk)
            mine = _add_refs(connection, document) and _take(connection, event, link)
            if not mine:
                _hold(held, event)
                continue
            try:
                if document.kind == IMPORTED:
                    remote = connector.match(document)
                else:
                    remote = connector.find(document.reference) if link else None
                    remote = remote or connector.send(document)
            except AccountingUnavailable:
                return
            except AccountingRefused as err:
                _close(mine, "failed", error=str(err)[:255])
                _hold(held, event)
                continue
            _close(mine, "sent", remote_ref=remote)
            sent += 1
            if sent == MAX_SENT:
                return
        last = page[-1].pk


def _hold(held, event):
    """The customer's later documents wait. An imported bill that is not found only holds
    what is about it."""
    if event.kind != "invoice.imported":
        held.add(event.account_id)


def _add_refs(connection, document):
    """Add what the records that a document is about are called there: `corrects_ref`, and
    `invoice_ref` of each invoice that a payment went to. False while one of them is an
    imported bill that was not found yet."""
    numbers = {line.invoice_number for line in document.lines if line.invoice_number}
    sent = AccountingLink.objects.filter(connection=connection, event=OuterRef("pk"), status="sent")
    about = BillingEvent.objects.none()
    if numbers or document.corrects:
        about = BillingEvent.objects.filter(
            Q(uuid=document.corrects) | Q(kind__in=documents.BILLED, account__mode=connection.mode,
                                          invoice__number__in=numbers),
            issuer=connection.issuer).select_related("invoice").annotate(
            remote_ref=Subquery(sent.values("remote_ref")))
    refs = {}
    for event in about:
        if event.kind == "invoice.imported" and event.remote_ref is None:
            return False
        refs[event.uuid] = event.remote_ref or ""
        if event.kind in documents.BILLED:
            refs[event.invoice.number] = event.remote_ref or ""
    document.corrects_ref = refs.get(document.corrects, "")
    for line in document.lines:
        line.invoice_ref = refs.get(line.invoice_number, "")
    return True


def _take(connection, event, link):
    """The link, when it is our turn to send this one. Another run may have it, or it
    waits for a person."""
    now = dates.utcnow()
    if link is None:
        link, created = AccountingLink.objects.get_or_create(
            connection=connection, event=event, defaults={"tried_at": now})
        return link if created else None
    taken = AccountingLink.objects.filter(
        Q(tried_at=None) | Q(tried_at__lt=now - WAIT), pk=link.pk, status="unknown").update(
        tried_at=now, modified=now)
    link.tried_at = now
    return link if taken else None


def _close(link, status, **values):
    """Save the answer, unless a later run took over."""
    now = dates.utcnow()
    AccountingLink.objects.filter(pk=link.pk, status="unknown", tried_at=link.tried_at).update(
        status=status, tried_at=now, modified=now, **values)


def retry(link):
    """Let a refused document go again. The run looks it up there first."""
    if not AccountingLink.objects.filter(pk=link.pk, status="failed").update(
            status="unknown", tried_at=None, error="", modified=dates.utcnow()):
        raise BillingError("wrong_state", "Only a failed document can be tried again")
    publish(link.connection_id)
