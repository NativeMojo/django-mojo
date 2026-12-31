"""Links that show one invoice to whoever holds them, and let them pay it.

The token is after the `#` of the address, so no server log has it, and only its
hash is stored. What a link may do is decided when it is used.
"""
import datetime
import secrets

from django.db import transaction

from mojo.apps.account.utils import webapp_url
from mojo.helpers import dates
from mojo.helpers.crypto.hash import hash_to_hex
from mojo.helpers.request import API_ROOT
from mojo.models.rest import _resolve_stamp_actor
from mojo.apps.billing.errors import BillingError
from mojo.apps.billing.models import GuestLink, Invoice, PaymentAttempt
from mojo.apps.billing.models.payment_attempt import GUEST
from mojo.apps.billing.services import accounts, attempts, documents, inputs, keys, ledger, money

LASTS = datetime.timedelta(days=30)
# For anybody with a link, so it says neither who sends it nor how much.
EXPECTED = """<style>@media print{.expected{display:none}}</style>
<p class="expected" style="margin:0 0 12px;padding:12px 16px;background:#fff">A bank transfer is \
expected for this invoice. If you have sent it, do not pay again.</p>
"""


def own_page():
    """The address of the page behind every link, or "" while BASE_URL is not set."""
    base = webapp_url.get_api_base_url()
    return f"{base}{API_ROOT}/billing/pay" if base else ""


def make(invoice, recipient="", can_pay=True, minutes=None, page=None, request=None):
    """A new link and its address. The token is in this answer and nowhere else.

    `recipient` is the address it is emailed to. Without `minutes` it lasts 30 days
    from now, or from the due date when that is later. `request` is who asked for a link
    to print, so that staff see who opened the page."""
    ledger.check(invoice, None, "issued")
    page = page or own_page()
    if not page:
        raise BillingError("not_supported", "Set BASE_URL first, the address of this server")
    keys.require_private_bodies()
    if minutes is None:
        early = invoice.due_on - invoice.issuer.local_day()
        lasts = LASTS + max(early, datetime.timedelta(0))
    else:
        lasts = datetime.timedelta(minutes=minutes)
    token = secrets.token_urlsafe(32)
    link = GuestLink.objects.create(
        invoice=invoice, recipient=recipient, can_pay=can_pay, token_hash=hash_to_hex(token),
        expires_at=dates.utcnow() + lasts, user=_resolve_stamp_actor(request),
        actor=ledger.actor_of(request))
    return link, f"{page}#{token}"


def find(token):
    """The link, or one answer for every reason why it does not work."""
    link = GuestLink.objects.select_related("invoice__account__issuer").filter(
        token_hash=hash_to_hex(inputs.text(token, "token")), revoked_at=None,
        expires_at__gt=dates.utcnow(), invoice__state="issued").first()
    if link is None or (link.recipient and link.recipient.lower() not in {
            email.lower() for email in accounts.recipients(link.invoice.account)}):
        raise BillingError("not_found", "This link no longer works. Ask the sender for a new one.")
    return link


def show(link):
    """Everything the page needs, and nothing that names a record."""
    invoice = link.invoice
    html = documents.render(invoice)
    if PaymentAttempt.objects.filter(PaymentAttempt.WAITS_FOR_TRANSFER, invoice=invoice).exists():
        html["invoice"] = EXPECTED + html["invoice"]
    pay_with = invoice.ways_to_pay(own_page=True) if link.can_pay else []
    return {"revision": invoice.revision, "status": invoice.page_status(),
            "can_pay": bool(pay_with), "pay_with": pay_with,
            "balance_text": money.short(invoice.balance_amount, invoice.currency),
            "number": invoice.number, "list": documents.listed(invoice),
            "back": {"url": invoice.back_url, "label": invoice.back_label or "Back"}
            if invoice.back_url else None,
            "html": html}


def pay(link, key, expected_revision, request=None, page=None, transfer=False):
    """Start paying the whole balance, as `attempts.start_payment` does."""
    if not link.can_pay:
        raise BillingError("wrong_state", "This link cannot pay")
    return attempts.start_payment(
        link.invoice, page or own_page(), key=key, expected_revision=expected_revision,
        request=request, source=GUEST, transfer=transfer)


def payment(link):
    """The last payment started from a link to this invoice, read again. A link that
    only prints shows none."""
    attempt = PaymentAttempt.objects.filter(
        invoice=link.invoice_id, source=GUEST).order_by("-pk").first()
    if attempt is None or not link.can_pay:
        raise BillingError("not_found", "No payment was started here")
    return attempts.refresh(attempt)


@transaction.atomic
def create(invoice, key=None, expected_revision=None, request=None, page=None):
    """A link for staff to pass on, and its address. The address cannot be shown
    again, so a repeated request gets another link."""
    account, event, fingerprint = ledger.begin(
        invoice.account_id, "link.created", key, {"invoice": invoice.pk})
    row = Invoice.objects.select_related("issuer").get(pk=invoice.pk)
    if event is None:
        ledger.check(row, expected_revision)
    link, url = make(row, page=page, request=request)
    if event is None:
        ledger.finish(account, "link.created", fingerprint, key, request, invoice=row, link=link.pk)
    return link, url


@transaction.atomic
def revoke(invoice, key=None, expected_revision=None, request=None):
    """Stop every link to this invoice, also the ones that were emailed."""
    account, event, fingerprint = ledger.begin(
        invoice.account_id, "link.revoked", key, {"invoice": invoice.pk})
    if event:
        return event.invoice
    row = Invoice.objects.get(pk=invoice.pk)
    ledger.check(row, expected_revision, "issued")
    GuestLink.objects.filter(invoice=row, revoked_at=None).update(revoked_at=dates.utcnow())
    ledger.finish(account, "link.revoked", fingerprint, key, request, invoice=row)
    return row
