"""Emails about bills. Each event is told to each address once.

The `Notice` is saved before its email goes out. The mail service answers the same
for a refusal and for a lost answer, so without `sent_at` nobody knows whether it
arrived. A person is told, and it is never sent again by itself. Staff can do that.
"""
import datetime

from django.db import transaction
from django.template.loader import render_to_string

from mojo.apps.account.services.email_delivery import was_accepted
from mojo.apps.incident import report_event_suppressed
from mojo.helpers import dates, logit
from mojo.helpers.settings import settings
from mojo.apps.billing.errors import BillingError
from mojo.apps.billing.models import BillingEvent, Invoice, Notice, PaymentAttempt, Refund
from mojo.apps.billing.models.notice import KINDS
from mojo.apps.billing.models.payment_attempt import STAFF
from mojo.apps.billing.services import accounts, autopay, documents, events, keys, ledger, links
from mojo.apps.billing.services.providers.base import FAILURES

ANSWERS = datetime.timedelta(minutes=10)    # after this, a send without an answer was lost
SUBJECTS = {"invoice": "Invoice {number} from {business}",
            "receipt": "Receipt for invoice {number} from {business}",
            "payment_failed": "Payment failed for invoice {number} from {business}",
            "refund": "Refund for invoice {number} from {business}"}
REASONS = {"payment.action_required": "Your bank asks you to confirm this payment",
           "payment.returned": "Your bank took the payment back",
           "autopay.failed": "There was no card or bank account to charge"}


def _is_on(enabled=None):
    # Only the settings file counts, as for the providers.
    return settings.get_static("BILLING_EMAIL_ENABLED", False, kind="bool") if enabled is None else enabled


def listen():
    if _is_on():
        for kind in KINDS:
            events.on(kind, on_event)


@transaction.atomic
def send_invoice(invoice, key=None, expected_revision=None, request=None, enabled=None):
    """Email an issued invoice again, to every address of the account. `enabled` is
    for tests."""
    if not _is_on(enabled):
        raise BillingError("not_supported", "Email is switched off")
    account, event, fingerprint = ledger.begin(
        invoice.account_id, "invoice.send_requested", key, {"invoice": invoice.pk})
    if event:
        return event.invoice
    row = Invoice.objects.get(pk=invoice.pk)
    ledger.check(row, expected_revision, "issued")
    if not accounts.recipients(account):
        raise BillingError("invalid_field", "This account has no email address")
    ledger.finish(account, "invoice.send_requested", fingerprint, key, request, invoice=row)
    return row


def on_event(event, mailer=None, page=None):
    """Send what this event calls for. Safe to repeat. It raises when it has to be
    looked at again. `mailer` and `page` are for tests."""
    event = BillingEvent.objects.get(pk=event.pk)
    about, emails = _about(event), accounts.recipients(event.account)
    if about is None or not emails:
        return
    page = page or links.own_page()
    mailbox, is_busy = _mailbox(event.account.issuer, page), False
    for email in emails:
        notice, message, tokens = _prepare(event, email, *about, page)
        if message:
            _send(notice, message, tokens, mailbox, mailer or _mail)
        elif not notice.sent_at:
            if notice.created <= dates.utcnow() - ANSWERS:
                _report(notice)         # the process stopped before the answer
            else:
                is_busy = True
    if is_busy:
        raise RuntimeError("Another run may be sending this. Look again later")


# ---- what an email says ----

def _about(event):
    """The invoices an email is about, each with its values, and what else it says.
    None when there is nothing left to say."""
    invoice, payment = event.invoice, event.payment
    if KINDS[event.kind] == "invoice":
        return _bill(invoice) if invoice.state == "issued" else None
    if event.kind == "payment.cleared":
        return _receipt(payment) if payment.state == "cleared" else None
    if event.kind == "refund.succeeded":
        return _sent_back(Refund.objects.get(uuid=event.data["refund"]), invoice)
    if event.kind == "payment.returned":
        # By staff it is often to correct a mistake. In a dispute the customer asked for it.
        if "attempt" not in event.data or event.data.get("dispute_kind") == "dispute":
            return None
        # The bill it was for, or one that its money paid later, as credit.
        covered = payment.allocations.filter(invoice__balance_amount__gt=0).order_by("pk").first()
        if covered is None:
            return None
        invoice = covered.invoice
    if event.kind == "payment.failed" and PaymentAttempt.objects.filter(
            uuid=event.data["attempt"], source=STAFF).exists():
        return None                         # staff tried it, not the customer
    if event.kind == "autopay.failed" and event.data["failure_code"] != "no_method":
        return None                         # the payment's own event said it
    if not invoice.balance_amount or invoice.payment_on_its_way():
        return None
    reason = REASONS.get(event.kind) or FAILURES[event.data["failure_code"]]
    return [(invoice, {})], {"reason": reason, "amount": event.data["amount"],
                             "balance_amount": invoice.balance_amount}


def _bill(invoice):
    day = autopay.will_charge(invoice)
    if not invoice.balance_amount:
        how = "nothing"
    elif invoice.payment_on_its_way():
        how = "on_its_way"
    elif day:
        how = "autopay"
    elif invoice.is_held():
        how = "approval"
    else:
        how = "online" if invoice.payable_online(own_page=True) else "instructions"
    return [(invoice, {})], {
        "how": how, "charge_on": day, "due_on": invoice.due_on,
        "total_amount": invoice.total_amount, "balance_amount": invoice.balance_amount,
        "payment_instructions": invoice.payment_instructions}


def _receipt(payment):
    paid = {}
    for row in ledger.net_rows(payment):
        paid[row["invoice"]] = paid.get(row["invoice"], 0) + row["net"]
    invoices = Invoice.objects.filter(pk__in=paid).select_related("issuer").order_by("pk")
    return [(row, {"amount": paid[row.pk]}) for row in invoices], {
        "amount": payment.amount, "received_on": payment.received_on,
        "credit_amount": payment.unused_amount}


def _sent_back(refund, invoice):
    if refund.status != "succeeded":
        return None                         # it failed after all
    # The money of an invoice that is void can go back too, but nobody can open that one.
    return [(invoice, {})] if invoice.state == "issued" else [], {
        "amount": refund.amount, "number": invoice.number}


# ---- sending ----

def _mailbox(issuer, page):
    """The mailbox to send from: the business's own, or the default one."""
    from mojo.apps.aws.models import Mailbox
    found = (Mailbox.objects.filter(email__iexact=issuer.email).first()
             or Mailbox.get_default(issuer.email.rpartition("@")[2]))
    if page and keys.bodies_are_private() and found and found.allow_outbound \
            and found.domain.is_verified:
        return found
    report_event_suppressed(
        "Billing email waits. It needs a mailbox that can send, BASE_URL and MOJO_SENSITIVE_BODY_PATHS",
        key=issuer.pk, category="billing:email_not_ready", level=6, group=None, window=86400,
        issuer=issuer.pk)
    raise RuntimeError(f"No billing email can be sent for issuer {issuer.pk}")


@transaction.atomic
def _prepare(event, email, invoices, values, page):
    """Save the notice, then make the email with a link of its own to each invoice.
    Without an email when there is a notice already. Returns the links' tokens too."""
    notice, is_new = Notice.objects.get_or_create(event=event, recipient=email, defaults={
        "account": event.account, "invoice": invoices[0][0] if len(invoices) == 1 else None})
    if not is_new:
        return notice, None, []
    account, issuer, bills, tokens = event.account, event.account.issuer, [], []
    for invoice, shown in invoices:
        url = links.make(invoice, recipient=email, page=page)[1]
        tokens.append(url.partition("#")[2])
        bills.append({"number": invoice.number, "url": url, **shown})
    name = notice.shown_kind()
    # Only a receipt and a refund can have none, and only a receipt several.
    subject = SUBJECTS[name] if len(bills) == 1 else f"{name.capitalize()} from {{business}}"
    values = {
        "business": {"name": issuer.legal_name, "email": issuer.email, "logo_url": issuer.logo_url,
                     "brand_color": issuer.brand_color, "text_color": documents.text_on(issuer.brand_color)},
        "customer": account.name, "is_test": account.mode == "test", "currency": account.currency,
        "bills": bills, **values}
    return notice, {
        "to": email, "reply_to": issuer.email,
        "subject": " ".join(subject.format(
            number=bills[0]["number"] if bills else "", business=issuer.legal_name).split()),
        "body_text": render_to_string(f"billing/email/{name}.txt", values),
        "body_html": render_to_string(f"billing/email/{name}.html", values)}, tokens


def _mail(mailbox, **message):
    return mailbox.send_email(**message)


def _send(notice, message, tokens, mailbox, mailer):
    try:
        sent = mailer(mailbox, **message)
    except Exception:
        logit.exception(f"billing: the email of notice {notice.pk} failed")
        sent = None
    if was_accepted(sent):
        notice.sent_at = dates.utcnow()
        notice.save()
    else:
        _report(notice)
    if sent is not None:
        _hide(sent, tokens)


def _hide(sent, tokens):
    """The mail app keeps a copy. Only the hash of a link's token may be stored."""
    for token in tokens:
        sent.body_text = sent.body_text.replace(token, "...")
        sent.body_html = sent.body_html.replace(token, "...")
    sent.save(update_fields=["body_text", "body_html", "modified"])


def _report(notice):
    """Once for each notice: the event itself is tried for 3 days."""
    report_event_suppressed(
        "Nobody knows whether a billing email arrived. It is not sent again by itself",
        key=notice.pk, category="billing:email_unknown", level=6, group=None, window=4 * 86400,
        notice=notice.pk, account=notice.account_id, invoice=notice.invoice_id)
