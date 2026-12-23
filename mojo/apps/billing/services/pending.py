"""Charges that wait for the account's next invoice."""
from django.db import transaction

from mojo.apps.billing.errors import BillingError
from mojo.apps.billing.models import PendingItem
from mojo.apps.billing.models.revisioned import MAX_AMOUNT
from mojo.apps.billing.services import inputs, ledger, pricing


def amount(row):
    return pricing.line_amount(row.quantity, row.unit_amount)


def waiting(account):
    return list(PendingItem.objects.filter(
        account=account, is_active=True, line=None).order_by("pk"))


@transaction.atomic
def add_pending(account, description=None, unit_amount=None, quantity=1, tax_category="",
                accounting_code="", detail=None, reason=None, key=None, request=None):
    """Put a charge on the next invoice made with `include_pending`."""
    account, event, fingerprint = ledger.begin(account.pk, "pending_item.created", key, {
        "account": account.pk, "description": description, "unit_amount": unit_amount,
        "quantity": quantity, "tax_category": tax_category, "accounting_code": accounting_code,
        "detail": detail, "reason": reason})
    if event:
        return PendingItem.objects.get(pk=event.data["pending_item"])
    row = PendingItem(
        account=account, description=inputs.text(description, "description"),
        quantity=str(quantity), unit_amount=inputs.amount(unit_amount, "unit_amount"),
        tax_category=tax_category, accounting_code=accounting_code, detail=detail,
        reason=inputs.text(reason, "reason"))
    inputs.clean(row)
    if amount(row) > MAX_AMOUNT:
        raise BillingError("invalid_field", "The charge is too large")
    row.save()
    ledger.finish(account, "pending_item.created", fingerprint, key, request, reason=row.reason,
                  pending_item=row.pk, amount=amount(row))
    return row


@transaction.atomic
def remove_pending(item, reason=None, key=None, expected_revision=None, request=None):
    """Take a charge off before it is billed."""
    account, event, fingerprint = ledger.begin(
        item.account_id, "pending_item.removed", key, {"item": item.pk, "reason": reason})
    if event:
        return PendingItem.objects.get(pk=event.data["pending_item"])
    reason = inputs.text(reason, "reason")
    row = PendingItem.objects.get(pk=item.pk)
    ledger.check(row, expected_revision)
    if row.line_id or not row.is_active:
        raise BillingError("wrong_state", "This charge is on an invoice, or was removed already")
    row.is_active = False
    ledger.save(row)
    ledger.finish(account, "pending_item.removed", fingerprint, key, request, reason=reason,
                  pending_item=row.pk)
    return row
