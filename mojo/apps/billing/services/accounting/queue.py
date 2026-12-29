"""Sends each document to a connection once.

What waits is worked out from the events, never stored, so a business that connects
later catches up. A link is saved before anyone is called, and it is what makes it once.
"""
import datetime

from django.db import IntegrityError, transaction
from django.db.models import Count, Exists, F, OuterRef, Q, Subquery

from mojo.apps import jobs
from mojo.helpers import dates
from mojo.apps.billing.errors import BillingError
from mojo.apps.billing.models import AccountingCustomer, AccountingLink, BillingEvent
from mojo.apps.billing.services import accounting, inputs, invoices, ledger
from . import documents
from .base import AccountingRefused, AccountingUnavailable

WAIT = datetime.timedelta(minutes=10)
IS_IMPORT = Q(kind="invoice.imported")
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


def unanswered(connection, since):
    """What waits since then, and not behind a document that waits for a person."""
    behind = set(AccountingLink.objects.filter(connection=connection, status="failed").values_list(
        "event__account", flat=True))
    rows = waiting(connection).filter(created__lte=since).exclude(account__in=behind - {None})
    return rows.exclude(account=None) if None in behind else rows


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
    """Look up the imported bills, then send what waits, oldest first. A customer whose
    document could not go is skipped from there on, because a credit note cannot arrive
    before its bill.

    Returns what staff must do first when nothing can go at all, else None."""
    connector = connector or accounting.connect(connection)
    try:
        connector.open()
    except AccountingRefused as err:
        return str(err)
    except AccountingUnavailable:
        return
    held, sent, last, imports = set(), 0, 0, True
    while True:
        rows = waiting(connection).filter(pk__gt=last)
        rows = rows.filter(IS_IMPORT) if imports else rows.exclude(IS_IMPORT)
        page = list(rows.exclude(account__in=held)[:documents.PAGE])
        if not page:
            if not imports:
                return
            imports, last = False, 0
            if connector.makes_customers:
                held.update(_not_known_yet(connection))
            continue
        links = {link.event_id: link for link in AccountingLink.objects.filter(
            connection=connection, event__in=page)}
        for event, document in zip(page, documents.build(page, today=True)):
            if event.account_id in held:
                continue
            link = links.get(event.pk)
            mine = _add_refs(connection, document) and _take(connection, event, link)
            if not mine:
                if not imports:
                    held.add(event.account_id)
                continue
            document.attempt = mine.retries
            try:
                if imports:
                    remote = connector.match(document)
                else:
                    remote = connector.find(document) if link else None
                    remote = remote or connector.send(document)
                found = {"status": "sent", "remote_ref": remote}
            except AccountingUnavailable:
                return
            except AccountingRefused as err:
                found = {"status": "failed", "error": str(err)[:255]}
                if not imports:         # one that is not found only holds what is about it
                    held.add(event.account_id)
            if imports and _undone(connection, event, mine):
                continue
            _close(mine, **found)
            sent += found["status"] == "sent"
            if sent == MAX_SENT:
                return
        last = page[-1].pk


def _not_known_yet(connection):
    """Accounts with an imported bill that was not found, so nobody knows which customer they
    are there. Another document would make a second one."""
    known = AccountingCustomer.objects.filter(connection=connection).values("account")
    return waiting(connection).filter(IS_IMPORT).exclude(account__in=known).values_list(
        "account_id", flat=True)


def _undone(connection, event, link):
    """An import can be undone while it is looked up. Then nothing of that stays."""
    with transaction.atomic():
        account = ledger.lock_account(event.account_id)
        if waiting(connection).filter(pk=event.pk).exists():
            return False
        link.delete()
        invoices.forget_customers(account)
        return True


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
    # Read again, because a person may have let it go again since the page was read
    return AccountingLink.objects.get(pk=link.pk) if taken else None


def _close(link, status, **values):
    """Save the answer, unless a later run took over."""
    now = dates.utcnow()
    AccountingLink.objects.filter(pk=link.pk, status="unknown", tried_at=link.tried_at).update(
        status=status, tried_at=now, modified=now, **values)


def _again(rows):
    """Let refused documents go again, and say how many. The run looks each up there first.
    `retries` rises, because an accounting system can repeat its old answer to the same call."""
    return rows.filter(status="failed").update(
        status="unknown", tried_at=None, error="", retries=F("retries") + 1, modified=dates.utcnow())


def retry(link):
    if not _again(AccountingLink.objects.filter(pk=link.pk)):
        raise BillingError("wrong_state", "Only a failed document can be tried again")
    publish(link.connection_id)


def retry_all(link):
    """Every refused document of the connection, for example after a product was made there."""
    if not _again(AccountingLink.objects.filter(connection=link.connection_id)):
        raise BillingError("wrong_state", "No document of this connection has failed")
    publish(link.connection_id)


def set_customer(link, name, request=None, transport=None):
    """Say which customer there this account is. What was sent already is not moved."""
    account, name = link.event.account, inputs.text(name, "name").strip()
    if account is None:
        raise BillingError("wrong_state", "This document has no customer")
    with accounting.asking("invalid_field"):
        remote_ref = accounting.connect(link.connection, transport).customer_named(name)
    try:
        with transaction.atomic():
            ledger.lock_account(account.pk)
            mine = AccountingLink.objects.filter(connection=link.connection_id, event__account=account)
            if mine.filter(status="unknown").exclude(tried_at=None).exists():
                raise BillingError("wrong_state", "A document of this customer has no answer yet")
            AccountingCustomer.objects.update_or_create(
                connection=link.connection, account=account, defaults={"remote_ref": remote_ref})
            _again(mine)
            ledger.record(request, issuer_id=account.issuer_id, account=account,
                          kind="accounting.customer_set",
                          data={"accounting": link.connection_id, "remote_ref": remote_ref})
    except IntegrityError:
        raise BillingError("already_exists", "Another account of billing is this customer") from None
    publish(link.connection_id)


def booked(link, remote_ref="", request=None, transport=None):
    """A person entered a refused document there, so what comes after it can go. Without its
    reference there, nothing is linked to it later. That of an invoice also says which
    customer the account is."""
    if not isinstance(remote_ref, str) or len(remote_ref) > 255:
        raise BillingError("invalid_field", "remote_ref must be text of at most 255 characters")
    event, remote_ref, customer = link.event, remote_ref.strip(), None
    if remote_ref and event.kind in documents.BILLED:
        with accounting.asking("invalid_field"):
            customer = accounting.connect(link.connection, transport).customer_of(
                remote_ref, event.invoice.number)
    now = dates.utcnow()
    try:
        with transaction.atomic():
            if not AccountingLink.objects.filter(pk=link.pk, status="failed").update(
                    status="sent", remote_ref=remote_ref, error="", tried_at=now, modified=now):
                raise BillingError("wrong_state", "Only a failed document can be entered by hand")
            if customer:
                known, _ = AccountingCustomer.objects.get_or_create(
                    connection=link.connection, account=event.account, defaults={"remote_ref": customer})
                if known.remote_ref != customer:
                    raise BillingError("wrong_state", "This invoice is on another customer there")
            ledger.record(request, issuer_id=event.issuer_id, account=event.account,
                          kind="accounting.booked",
                          data={"accounting": link.connection_id, "document": event.uuid,
                                "remote_ref": remote_ref})
    except IntegrityError:
        raise BillingError("already_exists", "Another account of billing is this customer") from None
    publish(link.connection_id)
