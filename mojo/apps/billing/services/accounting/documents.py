"""What goes to accounting: one document for each event that changes what customers owe, and
one for each payout of the payment provider.

A document is plain data. An amount above zero means that the customer owes more, and
below zero less. A payout has no customer: above zero it reached the business's bank. Days
are ISO text. What does not apply is empty, or None for an amount.
"""
import datetime

import pytz
from django.db.models import Exists, OuterRef, Prefetch, Q, prefetch_related_objects
from objict import objict

from mojo.apps.billing.models import (
    BillingEvent, CreditNote, InvoiceLine, PaymentAllocation, Payout)
from mojo.apps.billing.services import taxes
from .base import IMPORTED, UNDONE

# event: the document it is, and which way its total goes
KINDS = {
    "invoice.issued": ("invoice", 1),
    "invoice.imported": (IMPORTED, 1),
    "invoice.import_undone": (UNDONE, -1),
    "invoice.voided": ("void", -1),
    "credit_note.issued": ("credit_note", -1),
    "payment.cleared": ("payment", -1),
    "payment.returned": ("payment_return", 1),
    "payment.return_reversed": ("payment_return_reversed", -1),
    "refund.started": ("refund", 1),
    "refund.failed": ("refund_failed", -1),
    "credit.granted": ("goodwill", -1),
    "credit.taken_back": ("goodwill_return", 1),
    "payout.paid": ("payout", 1),
}
BILLED = ("invoice.issued", "invoice.imported")
# What the one line says of money that went back, or came again after that
WENT_BACK = {"payment_return": ("returned", "Taken back"),
             "goodwill_return": ("returned", "Taken back"),
             "payment_return_reversed": ("returned", "No longer taken back"),
             "refund": ("refunded", "Refunded"),
             "refund_failed": ("refunded", "Refund that failed")}
# The lines of a payout. Its fees come after them, all in one.
PAID_OUT = (("payment", "Payments"), ("refund", "Refunds"), ("return", "Taken back"), ("other", "Other"))
PAGE = 200


def events(issuer, mode, since=None, until=None):
    """The events that are documents. `since` and `until` are days in the issuer's time
    zone, both included."""
    rows = BillingEvent.objects.filter(
        ~Q(kind="invoice.voided", invoice__number=None),        # a draft was never a bill
        Q(account__mode=mode) | Q(account=None, data__mode=mode), issuer=issuer, kind__in=KINDS)
    if since is not None:
        rows = rows.filter(created__gte=_midnight(issuer, since))
    if until is not None:
        rows = rows.filter(created__lt=_midnight(issuer, until + datetime.timedelta(days=1)))
    return rows.order_by("pk")


def _midnight(issuer, day):
    start = datetime.datetime.combine(day, datetime.time())
    return pytz.timezone(issuer.timezone).localize(start)


def read(rows):
    """Every event of a queryset as a document, oldest first."""
    last = 0
    while True:
        page = list(rows.filter(pk__gt=last)[:PAGE])
        if not page:
            return
        yield from build(page)
        last = page[-1].pk


def build(page, today=False):
    """A list of events as documents, in the same order. Each is as it was recorded, so it is
    the same every time. With `today`, money on an import that was undone since is credit."""
    prefetch_related_objects(
        page, "issuer", "account", "invoice__lines", Prefetch(
            # Without what a dispute that was won put back.
            "payment__allocations", to_attr="applied", queryset=PaymentAllocation.objects.filter(
                kind="payment", amount__gt=0, dispute=None).select_related("invoice").order_by("pk")))
    notes = CreditNote.objects.prefetch_related("lines__invoice_line").in_bulk(
        [event.data["credit_note"] for event in page if event.kind == "credit_note.issued"])
    payouts = Payout.objects.prefetch_related("items").in_bulk(
        [event.data["payout"] for event in page if event.kind == "payout.paid"])
    made = _made(page)
    return [_document(event, made, notes, payouts, today) for event in page]


def _made(page):
    """The reference of the document that each invoice or payment came with."""
    found = BillingEvent.objects.filter(
        Q(kind__in=BILLED, invoice__in=[event.invoice_id for event in page])
        | Q(kind__in=("payment.cleared", "credit.granted"),
            payment__in=[event.payment_id for event in page]))
    return {(("invoice", row.invoice_id) if row.kind in BILLED
             else ("payment", row.payment_id)): row.uuid for row in found}


def _document(event, made, notes, payouts, today):
    kind, sign = KINDS[event.kind]
    payout = payouts.get(event.data.get("payout"))
    account = event.account or objict(
        mode=event.data["mode"], currency=payout.currency, uuid="", name="")
    recorded_on = event.issuer.local_day(event.created).isoformat()
    document = objict(
        kind=kind, reference=event.uuid, mode=account.mode, currency=account.currency,
        recorded_on=recorded_on, date=recorded_on, number="", invoice_number="", corrects="",
        customer_ref=account.uuid, customer_name=account.name, due_on="", po_number="",
        project_reference="", method_kind="", payment_reference="", provider_ref="",
        reason=event.reason, total_amount=0, lines=[])
    if payout:
        _payout(document, payout)
    elif event.payment:
        # Until billing followed disputes, a payment was only returned whole.
        _money(document, event.payment, sign * event.data.get("amount", event.payment.amount), made,
               today)
    else:
        # An import that was undone has no number any more. Its events have it.
        _bill(document, event.invoice, event.invoice.number or event.data["number"], sign, made,
              notes.get(event.data.get("credit_note")))
    return document


def _bill(document, invoice, number, sign, made, note):
    """An invoice, or what takes all or a part of it away."""
    document.update(customer_name=invoice.bill_to["name"], po_number=invoice.po_number,
                    project_reference=invoice.reference)
    if document.kind in ("invoice", IMPORTED):
        document.update(number=number, date=invoice.issued_on.isoformat(),
                        due_on=invoice.due_on.isoformat())
    else:
        document.update(invoice_number=number, corrects=made["invoice", invoice.pk])
    if note is not None:
        document.update(
            number=note.number, date=note.issued_on.isoformat(),
            total_amount=sign * note.total_amount,
            lines=[_line(row.invoice_line, sign * row.net_amount) for row in note.lines.all()]
            + [_tax(row, sign * row["amount"])
               for row in taxes.summary(map(_credited, note.lines.all()))])
    else:
        rows = list(invoice.lines.all())
        document.update(
            total_amount=sign * invoice.total_amount,
            lines=[_line(row, sign * row.net_amount, sign) for row in rows]
            + [_tax(row, sign * row["amount"], sign * row["taxable_amount"])
               for row in taxes.summary(rows)])


def _money(document, payment, amount, made, today):
    document.update(method_kind=payment.method_kind, payment_reference=payment.reference,
                    provider_ref=payment.provider_ref, total_amount=amount)
    if document.kind in WENT_BACK:
        document.update(corrects=made["payment", payment.pk],
                        lines=[_part(*WENT_BACK[document.kind], amount)])
        return
    applied = [(row.amount, row.invoice.number or row.invoice.imported_number())
               for row in payment.applied if row.invoice.number or not today]
    left = payment.amount - sum(part for part, _ in applied)
    document.update(date=payment.received_on.isoformat(), lines=[
        _part("applied", f"Applied to {number}", -part, number) for part, number in applied])
    if left > 0:
        document.lines.append(_part("credit", "Kept as credit", -left))


def _payout(document, payout):
    """What was in it, before fees, and then every fee of it."""
    items = payout.items.all()
    document.update(date=payout.arrives_on.isoformat(), provider_ref=payout.provider_ref,
                    total_amount=payout.amount)
    for kind, text in PAID_OUT:
        amounts = [item.gross_amount for item in items if item.kind == kind]
        if amounts:
            document.lines.append(_part(kind, text, sum(amounts)))
    fees = -sum(item.fee_amount for item in items) + sum(
        item.gross_amount for item in items if item.kind == "fee")
    if fees:
        document.lines.append(_part("fee", "Fees", fees))


def _part(kind, description, amount, invoice_number=""):
    """A line of money. It never has an accounting code."""
    return objict(
        kind=kind, description=description, amount=amount, invoice_number=invoice_number,
        accounting_code="", period_start="", period_end="", quantity="", unit_amount=None,
        list_amount=None, discount_amount=None, waived_amount=None, discounts=[], tax_name="",
        tax_percent="", taxable_amount=None, zero_tax_reason="")


def _credited(row):
    """The rate of the line on the bill, with the tax that a credit note gives back."""
    line = row.invoice_line
    return objict(tax_name=line.tax_name, tax_percent=line.tax_percent, tax_amount=row.tax_amount,
                  taxable_amount=line.taxable_amount)


def _tax(row, amount, taxable=None):
    """The tax of one name and percent. What a credit note takes from the taxed amount is
    not stored, so that is empty there."""
    line = _part("tax", f"{row['name'] or 'Tax'} {row['percent']}%", amount)
    line.update(tax_name=row["name"], tax_percent=row["percent"], taxable_amount=taxable)
    return line


def _line(row, amount, sign=None):
    """A line of a bill, before tax. With `sign` also how its amount was made."""
    line = _part(row.kind, row.description, amount)
    line.update(accounting_code=row.accounting_code, zero_tax_reason=row.zero_tax_reason)
    if row.period_start:
        line.update(period_start=row.period_start.isoformat(),
                    period_end=row.period_end.isoformat())
    if sign is not None:
        line.update(
            quantity=f"{(sign * row.quantity).normalize():f}", unit_amount=row.unit_amount,
            list_amount=sign * row.list_amount, discount_amount=sign * row.discount_amount,
            waived_amount=sign * row.waived_amount,
            discounts=[each["name"] for each in row.discounts])
    return line


def missing(issuer, mode):
    """Lines of bills that went out without an accounting code, oldest first. An imported bill
    is booked already."""
    imported = BillingEvent.objects.filter(kind="invoice.imported", invoice=OuterRef("invoice"))
    return InvoiceLine.objects.filter(
        ~Exists(imported), invoice__issuer=issuer, invoice__mode=mode,
        invoice__number__isnull=False, net_amount__gt=0, accounting_code="").order_by(
        "invoice__issued_on", "pk")
