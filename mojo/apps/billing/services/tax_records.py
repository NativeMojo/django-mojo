"""Tells the tax services about sales and reversals, each once.

A record can be sent twice, but its reference works only once there, so the second
answer is the first record again.
"""
from django.db.models import Exists, F, OuterRef
from objict import objict

from mojo.helpers import dates, logit
from mojo.apps.billing.errors import BillingError
from mojo.apps.billing.models import BillingProvider, TaxRecord
from mojo.apps.billing.services import pricing, tax
from mojo.apps.billing.services.tax.base import TaxProblem, TaxUnavailable

MAX_SENT = 200


def _sale(**match):
    return TaxRecord.objects.filter(kind="sale", status="recorded", **match)


def _waiting(issuer, provider):
    """The longest untried first. The sales come before the reversals, and a reversal only
    once its sale is recorded, which may have happened a moment ago."""
    rows = TaxRecord.objects.filter(
        invoice__issuer=issuer, provider=provider, status="waiting").select_related(
        "invoice__issuer", "provider", "credit_note").order_by(
        F("tried_at").asc(nulls_first=True), "pk")
    yield from rows.filter(kind="sale")[:MAX_SENT]
    yield from rows.filter(Exists(_sale(invoice=OuterRef("invoice"), part=OuterRef("part"))),
                           kind="reversal")[:MAX_SENT]


def send(issuer):
    """Send what waits. A service that does not answer is left for the next run."""
    providers = TaxRecord.objects.filter(invoice__issuer=issuer, status="waiting").values("provider")
    for provider in BillingProvider.objects.filter(pk__in=providers):
        for record in _waiting(issuer, provider):
            # First, so a record that always fails goes to the back of the line.
            TaxRecord.objects.filter(pk=record.pk).update(tried_at=dates.utcnow())
            try:
                _send(record)
            except TaxUnavailable:
                break
            except Exception:
                logit.exception(f"billing: tax record {record.pk} could not be sent")


def _send(record):
    invoice = record.invoice
    service = tax.connect(invoice.issuer, invoice.mode, row=record.provider)
    try:
        if record.kind == "sale":
            found = {"remote_ref": service.record(
                record.reference, record.calculation_ref, record.posted_at)}
        else:
            sale = _sale(invoice=invoice, part=record.part).get()
            answer = service.reverse(record.reference, sale.remote_ref, _lines(record))
            found = {"remote_ref": answer.ref, "posted_at": answer.posted_at}
    except TaxProblem as err:
        # Unless another job, which sent it at the same time, was told yes.
        TaxRecord.objects.filter(pk=record.pk, status="waiting").update(
            status="failed", error=(err.detail or err.reason)[:255], modified=dates.utcnow())
        return
    TaxRecord.objects.filter(pk=record.pk).update(
        status="recorded", error="", modified=dates.utcnow(), **found)


def _lines(record):
    """What a credit note takes back, with the tax it gave. None for a void: all of it."""
    if record.credit_note is None:
        return None
    rows = record.credit_note.lines.filter(
        invoice_line__tax_part=record.part).select_related("invoice_line")
    return [objict(line_ref=row.invoice_line.tax_line_ref, net=row.net_amount, tax=row.tax_amount,
                   is_shipping=row.invoice_line.kind == pricing.SHIPPING) for row in rows]


def retry(record):
    """Let a refused record go again."""
    if not TaxRecord.objects.filter(pk=record.pk, status="failed").update(
            status="waiting", error="", tried_at=None, modified=dates.utcnow()):
        raise BillingError("wrong_state", "Only a failed record can be sent again")
