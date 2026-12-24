"""Credit notes: the only way to reduce an issued invoice."""
from django.db import transaction
from django.db.models import Sum

from mojo.helpers import dates
from mojo.apps.billing.errors import BillingError
from mojo.apps.billing.models import CreditNote, CreditNoteLine, Invoice
from mojo.apps.billing.services import changes, inputs, ledger, pricing, taxes


def _shares(invoice, lines):
    """{line id: (net, tax)}. The tax follows the net amount at the line's own rate, and the
    last credit takes all that is left of it."""
    rows = {line.pk: line for line in invoice.lines.annotate(
        net=Sum("credits__net_amount", default=0), tax=Sum("credits__tax_amount", default=0))}
    asked = _asked({pk: line.net_amount - line.net for pk, line in rows.items()}, lines)
    return {pk: pricing.credit_share(
        rows[pk].net_amount, rows[pk].tax_amount, rows[pk].net, rows[pk].tax, amount)
        for pk, amount in asked.items()}


def _asked(left, lines):
    """{line id: amount}. Without an amount, or without lines, all that is left."""
    if lines is None:
        return {pk: amount for pk, amount in left.items() if amount}
    asked = {}
    for values in inputs.rows(lines, "lines"):
        values = inputs.only(values, "line", "amount")
        pk = inputs.pk(values.get("line"), "line")
        if pk not in left:
            raise BillingError("not_found", "Line not found on this invoice")
        if pk in asked:
            raise BillingError("invalid_field", "Name each line once")
        amount = values.get("amount")
        amount = left[pk] if amount is None else inputs.amount(amount)
        if not 0 < amount <= left[pk]:
            raise BillingError("over_limit", "More than is left on this line")
        asked[pk] = amount
    return asked


@transaction.atomic
def credit(invoice, reason=None, lines=None, customer_note="", key=None, expected_revision=None,
           request=None):
    """Credit some lines, or all that is left. `lines` is [{"line": id, "amount": n}].
    An amount is before tax. The tax of it is given back too.

    It lowers what the invoice owes. If that was paid already, the money becomes
    the account's credit."""
    account, event, fingerprint = ledger.begin(invoice.account_id, "credit_note.issued", key, {
        "invoice": invoice.pk, "reason": reason, "lines": lines, "customer_note": customer_note})
    if event:
        return CreditNote.objects.get(pk=event.data["credit_note"])
    reason = inputs.text(reason, "reason")
    row = Invoice.objects.select_related("issuer").get(pk=invoice.pk)
    ledger.check(row, expected_revision, "issued")
    shares = _shares(row, lines)
    tax = sum(share[1] for share in shares.values())
    total = sum(share[0] for share in shares.values()) + tax
    if not total:
        raise BillingError("over_limit", "Nothing is left to credit")
    if row.pay_by and total < row.total_amount:
        raise BillingError("wrong_state", "A change of plan waits for this invoice. Credit all of "
                           "it, or void it")
    ledger.check_no_attempt(row)
    changes.close_offer(row, request)
    note = CreditNote(
        account=account, issuer=row.issuer, invoice=row, mode=row.mode, currency=row.currency,
        reason=reason, customer_note=customer_note, tax_amount=tax, total_amount=total,
        issued_on=dates.get_local_time(row.issuer.timezone).date(),
        number=ledger.next_number(row.issuer, row.mode, "credit_note"))
    inputs.clean(note)
    note.save()
    CreditNoteLine.objects.bulk_create([
        CreditNoteLine(credit_note=note, invoice_line_id=pk, net_amount=net, tax_amount=back)
        for pk, (net, back) in shares.items()])
    # What the invoice still owes takes the credit first. The rest was paid.
    paid = total - row.balance_amount - row.written_off_amount
    if paid > 0:
        ledger.release(row, paid)
        ledger.recount_account(account)
    ledger.recount_invoice(row)
    taxes.reversals(row, note)
    ledger.finish(account, "credit_note.issued", fingerprint, key, request, reason=reason,
                  invoice=row, credit_note=note.pk, amount=total)
    return note
