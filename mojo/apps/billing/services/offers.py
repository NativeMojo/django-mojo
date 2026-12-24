"""A change of plan that starts when its bill is paid, and how that ends unpaid.

Until then nothing has changed for the subscriptions. The bill has a `pay_by`: only a card
can pay it, all at once, and before that moment. See attempts.allowed.
"""
from django.db import transaction

from mojo.apps.billing.models import Invoice, SubscriptionChange
from mojo.apps.billing.services import changes, invoices, ledger


@transaction.atomic
def end(change, reason="The change was not paid", request=None, tell=True):
    """Take an offer back and void its bill. The caller has the lock. Call it through
    `attempts.run`, because somebody may be paying it."""
    invoice = Invoice.objects.get(pk=change.invoice_id)
    changes.close_offer(invoice, request, tell)
    ledger.save(invoice)
    invoices.void(invoice, reason=reason, request=request)


def end_unpaid(change):
    """For the run: end one whose time is over, unless it was paid at the last moment."""
    with transaction.atomic():
        ledger.lock_account(change.account_id)
        row = SubscriptionChange.objects.get(pk=change.pk)
        if row.state == "unpaid":
            end(row)


def end_all(rows, request=None):
    """End the offers that these subscriptions are in. The caller has the lock."""
    for change in SubscriptionChange.objects.filter(
            state="unpaid", items__subscription__in=[row.pk for row in rows]).distinct():
        end(change, "Another change took its place", request)


def drop_all(rows, request=None):
    """Take these subscriptions out of all that waits, for payment or for a day. The caller
    has the lock, and saves them."""
    end_all(rows, request)
    return changes.take_out(rows, request)
