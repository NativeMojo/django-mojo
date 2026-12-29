import datetime

from django.db import transaction
from django.db.models import Exists, OuterRef, Subquery, Sum
from objict import objict

from mojo.db.pinning import use_primary
from mojo.helpers import dates
from mojo.apps.billing.errors import BillingError
from mojo.apps.billing.models import (
    AccountingCustomer, AccountingLink, Dispute, Invoice, Payment, PaymentAllocation)
from mojo.apps.billing.services import (
    attempts, autopay, changes, documents, drafts, inputs, ledger, pricing, replacements, schedule,
    taxes)
from mojo.apps.billing.services.tax.base import TaxProblem, TaxUnavailable


def _fields(account, reference="", po_number=None, due_on=None, supplied_on=None,
            customer_note="", internal_notes="", payment_instructions="", back_url="", back_label=""):
    return {"reference": reference, "customer_note": customer_note,
            "internal_notes": internal_notes, "payment_instructions": payment_instructions,
            "back_url": back_url and inputs.return_url(back_url, account.issuer, "back_url"),
            "back_label": back_label,
            "po_number": account.po_number if po_number is None else po_number,
            "due_on": None if due_on is None else inputs.day(due_on, "due_on"),
            "supplied_on": None if supplied_on is None else inputs.day(supplied_on, "supplied_on")}


def preview(account, lines=None, discounts=None, shipping=None, ship_to=None,
            include_pending=False):
    """What `create_invoice` would charge, with its tax. Takes no lock and saves nothing.

    When the tax cannot be worked out now, `tax_amount` is None and the total is before
    tax. Not inside a transaction, unless the business has tax rates of its own."""
    invoice, rows = drafts.build(account, lines, discounts, shipping, ship_to, include_pending)
    add_tax(invoice, rows, account.issuer.local_day())
    return {"currency": invoice.currency,
            **{name: getattr(invoice, name) for name in (
                "subtotal_amount", "discount_amount", "shipping_amount", "total_amount",
                "tax_status", "tax_problem", "tax_warning", "discounts", "shipping", "ship_to")},
            "tax_amount": None if invoice.tax_problem else invoice.tax_amount,
            "taxes": taxes.summary(rows),
            "lines": [line.to_dict("preview") for line in rows]}


def add_tax(invoice, rows, day):
    """Work out the tax of a bill that is not saved. Without an answer it has a `tax_problem`."""
    asked = taxes.question(invoice, rows, day)
    try:
        if asked:
            taxes.apply(invoice, rows, asked, taxes.ask(asked))
    except (TaxProblem, TaxUnavailable) as err:
        taxes.set_problem(invoice, asked, err.problem)


@transaction.atomic
def create_invoice(account, lines=None, discounts=None, shipping=None, ship_to=None,
                   include_pending=False, key=None, request=None, **fields):
    """Create a draft. It has no number and owes nothing yet. Its tax is worked out by
    `issue`, or before that by `taxes.prepare`.

    `fields` are `reference`, `po_number`, `due_on`, `supplied_on`, `customer_note`,
    `internal_notes`, `payment_instructions`, and `back_url` with `back_label`: the way
    back to the project from the page of a pay link."""
    account, event, fingerprint = ledger.begin(account.pk, "invoice.created", key, {
        "account": account.pk, "lines": lines, "discounts": discounts, "shipping": shipping,
        "ship_to": ship_to, "include_pending": include_pending, **fields})
    if event:
        return event.invoice
    invoice, rows = drafts.build(account, lines, discounts, shipping, ship_to, include_pending,
                                 **_fields(account, **fields))
    drafts.save_new(invoice, rows)
    ledger.finish(account, "invoice.created", fingerprint, key, request, invoice=invoice,
                  total_amount=invoice.total_amount)
    return invoice


def issue(invoice, due_on=None, key=None, expected_revision=None, request=None, tax=None,
          waive=False, reason=None):
    """Turn a draft into a bill: freeze both parties, date it and number it.
    Its amounts are the draft's. Nothing is priced again.

    Its tax is worked out first, when that was not done for today. If that changes the
    total and an `expected_revision` is given, the answer is `record_changed`. Inside a
    transaction it cannot ask, and raises `tax_needed`: call `taxes.prepare` before. For a
    draft made in that same transaction, `tax` is a question with its answers.

    A draft from `replacements.start` takes the place of the invoice it replaces, and needs
    a `reason`. With `waive` the customer does not pay what it costs more."""
    return attempts.run(lambda: _issue(
        invoice, due_on, key, expected_revision, request, tax, waive, reason))


@transaction.atomic
def _issue(invoice, due_on, key, expected_revision, request, tax, waive, reason):
    account, event, fingerprint = ledger.begin(invoice.account_id, "invoice.issued", key, {
        "invoice": invoice.pk, "due_on": due_on,
        **({"waive": waive, "reason": reason} if waive or reason else {})})
    if event:
        return event.invoice
    row = Invoice.objects.select_related("issuer").get(pk=invoice.pk)
    ledger.check(row, expected_revision, "draft")
    if (inputs.flag(waive, "waive") or reason) and not row.replaces_id:
        raise BillingError("invalid_field", "waive and reason are for one that replaces another")
    if not row.lines.exclude(kind=pricing.SHIPPING).exists():
        raise BillingError("wrong_state", "This invoice has no lines")
    row.account, row.issued_on = account, row.issuer.local_day()
    taxes.check(row, row.issued_on, tax)
    drafts.keep_unused(row)
    if due_on is not None:
        row.due_on = inputs.day(due_on, "due_on")
    elif row.due_on is None:
        row.due_on = row.issued_on + datetime.timedelta(days=account.days_to_pay())
    _freeze(row)
    row.number = ledger.next_number(row.issuer, row.mode, "invoice")
    schedule.begin(row)
    ledger.recount_invoice(row)
    ledger.finish(account, "invoice.issued", fingerprint, key, request, invoice=row,
                  total_amount=row.total_amount)
    if row.replaces_id:
        row = replacements.settle(row, reason, waive, request)
    autopay.review(account, row)
    return row


def _freeze(row):
    """Make it a bill with these days: it keeps both parties, and how it prints, as they are
    now. The caller numbers and saves it."""
    if row.due_on < row.issued_on:
        raise BillingError("invalid_field", "due_on is before the issue date")
    issuer, account = row.issuer, row.account
    row.bill_to = {"name": account.name, "address": account.billing_address, "email": account.email}
    row.issued_by_profile = {"name": issuer.legal_name, "address": issuer.address,
                             "email": issuer.email, "timezone": issuer.timezone,
                             "logo_url": issuer.logo_url, "brand_color": issuer.brand_color,
                             "footer": issuer.footer}
    row.template_version = documents.VERSION
    row.payment_instructions = row.payment_instructions or issuer.payment_instructions
    row.state = "issued"
    taxes.freeze(row)


@transaction.atomic
def import_issued(account, number=None, issued_on=None, due_on=None, lines=None,
                  total_amount=None, shipping=None, ship_to=None, reference="", po_number="",
                  customer_note="", internal_notes="", key=None, request=None):
    """Add a bill that was sent from another system already, with its number and its days.

    `total_amount` is what that bill says, and another sum of the lines is refused. The
    customer gets no email and no reminder. Accounting has the bill, so it is looked up
    there and never sent. From then on it is paid and credited like any other."""
    account, event, fingerprint = ledger.begin(account.pk, "invoice.imported", key, {
        "number": number, "issued_on": issued_on, "due_on": due_on, "lines": lines,
        "total_amount": total_amount, "shipping": shipping, "ship_to": ship_to,
        "reference": reference, "po_number": po_number, "customer_note": customer_note,
        "internal_notes": internal_notes})
    if event:
        return event.invoice
    row, rows = drafts.build_imported(
        account, lines, shipping, ship_to, number=inputs.text(number, "number").strip(),
        issued_on=inputs.day(issued_on, "issued_on"), due_on=inputs.day(due_on, "due_on"),
        reference=reference, po_number=po_number, customer_note=customer_note,
        internal_notes=internal_notes)
    if row.total_amount != inputs.amount(total_amount, "total_amount"):
        raise BillingError("invalid_field", f"The lines and the shipping add up to "
                           f"{row.total_amount}, and total_amount is {total_amount}")
    ledger.claim_number(row.issuer, row.mode, row.number)
    drafts.save_new(row, rows)
    _freeze(row)
    ledger.recount_invoice(row)
    ledger.finish(account, "invoice.imported", fingerprint, key, request, invoice=row,
                  number=row.number, total_amount=row.total_amount)
    return row


def _forget_customers(account):
    """An import told accounting which customer this account is there. When it was a mistake that
    goes too, unless something else of the account is there."""
    sent = AccountingLink.objects.filter(
        connection=OuterRef("connection"), event__account=account, status__in=("sent", "unknown")).exclude(
        event__kind="invoice.imported", event__invoice__number=None)
    AccountingCustomer.objects.filter(~Exists(sent), account=account).delete()


@transaction.atomic
def undo_import(invoice, reason=None, key=None, expected_revision=None, request=None):
    """The import was a mistake. The invoice is void and its number is free, so the right one
    can be imported. What was paid on it is the account's credit again.

    Accounting hears nothing, because it has the bill from somewhere else."""
    account, event, fingerprint = ledger.begin(
        invoice.account_id, "invoice.import_undone", key, {"invoice": invoice.pk, "reason": reason})
    if event:
        return event.invoice
    reason = inputs.text(reason, "reason")
    row = Invoice.objects.get(pk=invoice.pk)
    ledger.check(row, expected_revision, "issued")
    number = row.imported_number()
    if not number:
        raise BillingError("wrong_state", "This invoice was not imported")
    if row.credited_amount:
        raise BillingError("wrong_state", "This invoice has a credit note. Credit the rest instead.")
    ledger.check_no_attempt(row)
    ledger.release(row, ledger.net(row))
    row.lines.update(is_void=True)
    row.state, row.number = "void", None
    AccountingLink.objects.filter(
        event__invoice=row, event__kind="invoice.imported").exclude(status="sent").delete()
    ledger.recount_invoice(row)
    _forget_customers(account)
    ledger.recount_account(account)
    ledger.finish(account, "invoice.import_undone", fingerprint, key, request, reason=reason,
                  invoice=row, number=number, total_amount=row.total_amount)
    return row


@transaction.atomic
def void(invoice, reason=None, key=None, expected_revision=None, request=None):
    """Cancel an invoice. It keeps its number. Credit used on it goes back, and
    so do charges and discounts that were waiting for the next invoice."""
    account, event, fingerprint = ledger.begin(
        invoice.account_id, "invoice.voided", key, {"invoice": invoice.pk, "reason": reason})
    if event:
        return event.invoice
    reason = inputs.text(reason, "reason")
    row = Invoice.objects.get(pk=invoice.pk)
    ledger.check(row, expected_revision, "draft", "issued")
    if row.imported_number():
        raise BillingError("wrong_state", "This invoice was imported. Credit it when it is not "
                           "owed any more, or undo the import when that was a mistake.")
    if row.credited_amount:
        # Voiding would free charges the credit note already settled.
        raise BillingError("wrong_state", "This invoice has a credit note. Credit the rest instead.")
    used = ledger.net_rows(row)
    # What an updated bill took over from the first one was paid as well.
    if used and (row.replaces_id or any(part["kind"] == "payment" for part in used)):
        raise BillingError("wrong_state", "Return the payment on this invoice first, or credit it")
    ledger.check_no_attempt(row)
    for part in used:
        payment = Payment.objects.get(pk=part["payment"])
        ledger.move(payment, row, -part["net"], "credit")
        ledger.recount_payment(payment)
    drafts.release(row)
    row.lines.update(is_void=True)
    row.state = "void"
    changes.close_offer(row, request)
    ledger.recount_invoice(row)
    if used:
        ledger.recount_account(account)
    taxes.reversals(row)
    ledger.finish(account, "invoice.voided", fingerprint, key, request, reason=reason, invoice=row)
    return row


@transaction.atomic
def write_off(invoice, reason=None, key=None, expected_revision=None, request=None):
    """Stop expecting the rest of the balance. The invoice never counts as paid."""
    account, event, fingerprint = ledger.begin(
        invoice.account_id, "invoice.written_off", key, {"invoice": invoice.pk, "reason": reason})
    if event:
        return event.invoice
    reason = inputs.text(reason, "reason")
    row = Invoice.objects.get(pk=invoice.pk)
    ledger.check(row, expected_revision, "issued")
    amount = row.balance_amount
    if not amount:
        raise BillingError("wrong_state", "This invoice has no balance")
    row.written_off_amount += amount
    ledger.recount_invoice(row)
    ledger.finish(account, "invoice.written_off", fingerprint, key, request, reason=reason,
                  invoice=row, amount=amount)
    return row


@use_primary()
def status(invoice):
    """Whether an invoice is paid, and whether goods may leave: `funds_cleared`. It is
    also yes for a paid test invoice, so check `mode` too.

    Only payments that still pay it count. It is no while one of them is held, is short
    of money that was sent back, has an open dispute, or may be the bank transfer that a
    bank took back and nobody has matched yet. That holds for every invoice such a payment
    pays. Money can go back at any time, so ask again right before the goods leave.

    Safe inside a transaction: no lock, no write, no commit. It must stay one
    query. With two, a payment returned between them would be reported as cleared.
    """
    def paying(*asked, **match):
        return (PaymentAllocation.objects.filter(*asked, invoice=OuterRef("pk"), **match)
                .values("payment", "payment__hold_until")
                .annotate(net=Sum("amount")).filter(net__gt=0))
    held = (paying(payment__hold_until__gt=dates.utcnow())
            .order_by("-payment__hold_until").values("payment__hold_until")[:1])
    unmatched = Dispute.objects.filter(account=OuterRef("payment__account"), payment=None)
    row = Invoice.objects.annotate(
        held_until=Subquery(held),
        has_shortfall=Exists(paying(payment__shortfall_amount__gt=0)),
        # Not the invoice's own is_disputed, which also marks what such a payment paid once.
        has_dispute=Exists(paying(payment__disputes__status="open")),
        has_unmatched=Exists(paying(
            Exists(unmatched), payment__method_kind="bank", payment__attempt__isnull=False)),
    ).get(pk=invoice.pk)
    paid, is_disputed = row.shown_status() == "paid", row.has_dispute or row.has_unmatched
    return objict(state=row.state, status=row.shown_status(), mode=row.mode,
                  currency=row.currency, total_amount=row.total_amount,
                  balance_amount=row.balance_amount, credited_amount=row.credited_amount,
                  pending_amount=row.pending_amount,
                  is_paid=paid,
                  funds_cleared=paid and not (
                      row.held_until or row.has_shortfall or is_disputed),
                  hold_until=row.held_until, has_shortfall=row.has_shortfall,
                  is_disputed=is_disputed)
