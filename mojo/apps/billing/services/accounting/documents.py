"""What goes to accounting: one document for each event that changes what customers owe.

A document is plain data. An amount above zero means that the customer owes more, and
below zero less. Days are ISO text. What does not apply is empty, or None for an amount.
"""
import datetime

import pytz
from django.db.models import Prefetch, Q, prefetch_related_objects
from objict import objict

from mojo.apps.billing.models import BillingEvent, CreditNote, InvoiceLine, PaymentAllocation
from mojo.apps.billing.services import taxes

# event: the document it is, and which way its total goes
KINDS = {
    "invoice.issued": ("invoice", 1),
    "invoice.voided": ("void", -1),
    "credit_note.issued": ("credit_note", -1),
    "payment.cleared": ("payment", -1),
    "payment.returned": ("payment_return", 1),
    "credit.granted": ("goodwill", -1),
    "credit.taken_back": ("goodwill_return", 1),
}
PAGE = 200


def events(issuer, mode, since=None, until=None):
    """The events that are documents. `since` and `until` are days in the issuer's time
    zone, both included."""
    rows = BillingEvent.objects.filter(
        ~Q(kind="invoice.voided", invoice__number=None),        # a draft was never a bill
        issuer=issuer, account__mode=mode, kind__in=KINDS)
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


def build(page):
    """A list of events as documents, in the same order."""
    prefetch_related_objects(
        page, "issuer", "account", "invoice__lines", Prefetch(
            "payment__allocations", to_attr="applied", queryset=PaymentAllocation.objects.filter(
                kind="payment", amount__gt=0).select_related("invoice").order_by("pk")))
    notes = CreditNote.objects.prefetch_related("lines__invoice_line").in_bulk(
        [event.data["credit_note"] for event in page if event.kind == "credit_note.issued"])
    made = _made(page)
    return [_document(event, made, notes) for event in page]


def _made(page):
    """The reference of the document that each invoice or payment came with."""
    found = BillingEvent.objects.filter(
        Q(kind="invoice.issued", invoice__in=[event.invoice_id for event in page])
        | Q(kind__in=("payment.cleared", "credit.granted"),
            payment__in=[event.payment_id for event in page]))
    return {(("invoice", row.invoice_id) if row.kind == "invoice.issued"
             else ("payment", row.payment_id)): row.uuid for row in found}


def _document(event, made, notes):
    kind, sign = KINDS[event.kind]
    account, recorded_on = event.account, event.issuer.local_day(event.created).isoformat()
    document = objict(
        kind=kind, reference=event.uuid, mode=account.mode, currency=account.currency,
        recorded_on=recorded_on, date=recorded_on, number="", invoice_number="", corrects="",
        customer_ref=account.uuid, customer_name=account.name, due_on="", po_number="",
        project_reference="", method_kind="", payment_reference="", provider_ref="",
        reason=event.reason, total_amount=0, lines=[])
    if event.payment:
        _money(document, event.payment, sign, made)
    else:
        _bill(document, event.invoice, sign, made, notes.get(event.data.get("credit_note")))
    return document


def _bill(document, invoice, sign, made, note):
    """An invoice, or what takes all or a part of it away."""
    document.update(customer_name=invoice.bill_to["name"], po_number=invoice.po_number,
                    project_reference=invoice.reference)
    if document.kind == "invoice":
        document.update(number=invoice.number, date=invoice.issued_on.isoformat(),
                        due_on=invoice.due_on.isoformat())
    else:
        document.update(invoice_number=invoice.number, corrects=made["invoice", invoice.pk])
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


def _money(document, payment, sign, made):
    document.update(method_kind=payment.method_kind, payment_reference=payment.reference,
                    provider_ref=payment.provider_ref, total_amount=sign * payment.amount)
    if sign > 0:
        document.update(corrects=made["payment", payment.pk],
                        lines=[_part("returned", "Taken back", payment.amount)])
        return
    left = payment.amount - sum(row.amount for row in payment.applied)
    document.update(date=payment.received_on.isoformat(), lines=[
        _part("applied", f"Applied to {row.invoice.number}", -row.amount, row.invoice.number)
        for row in payment.applied])
    if left > 0:
        document.lines.append(_part("credit", "Kept as credit", -left))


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
    """Lines of bills that went out without an accounting code, oldest first."""
    return InvoiceLine.objects.filter(
        invoice__issuer=issuer, invoice__mode=mode, invoice__number__isnull=False,
        net_amount__gt=0, accounting_code="").order_by("invoice__issued_on", "pk")
