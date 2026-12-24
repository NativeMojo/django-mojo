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
from mojo.apps.billing.models import BillingEvent, Invoice, Notice
from mojo.apps.billing.models.notice import KINDS
from mojo.apps.billing.services import accounts, documents, emails, events, keys, ledger, links

ANSWERS = datetime.timedelta(minutes=10)    # after this, a send without an answer was lost


def _is_on(enabled=None):
    # Only the settings file counts, as for the providers.
    return settings.get_static("BILLING_EMAIL_ENABLED", False, kind="bool") if enabled is None else enabled


def listen():
    if _is_on():
        for kind in KINDS:
            events.on(kind, on_event)


def reaches(account, kind):
    """Whether this event is told to the customer: by an email, or by the project itself."""
    return bool(_is_on() and accounts.recipients(account)) or events.has_handler(kind, besides=on_event)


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
    letter, recipients = emails.write(event), accounts.recipients(event.account)
    if letter is None or not recipients:
        return
    page = page or links.own_page()
    mailbox, is_busy = _mailbox(event.account.issuer, page), False
    for email in recipients:
        notice, message, tokens = _prepare(event, email, letter, page)
        if message:
            _send(notice, message, tokens, mailbox, mailer or _mail)
        elif not notice.sent_at:
            if notice.created <= dates.utcnow() - ANSWERS:
                _report(notice)         # the process stopped before the answer
            else:
                is_busy = True
    if is_busy:
        raise RuntimeError("Another run may be sending this. Look again later")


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
def _prepare(event, email, letter, page):
    """Save the notice, then make the email with a link of its own to each invoice.
    Without an email when there is a notice already. Returns the links' tokens too."""
    notice, is_new = Notice.objects.get_or_create(event=event, recipient=email, defaults={
        "account": event.account, "invoice": letter.bills[0][0] if len(letter.bills) == 1 else None})
    if not is_new:
        return notice, None, []
    account, issuer, bills, tokens = event.account, event.account.issuer, [], []
    for invoice, shown in letter.bills:
        url = links.make(invoice, recipient=email, page=page)[1]
        tokens.append(url.partition("#")[2])
        bills.append({"number": invoice.number, "url": url, **shown})
    values = {
        "business": {"name": issuer.legal_name, "email": issuer.email, "logo_url": issuer.logo_url,
                     "brand_color": issuer.brand_color, "text_color": documents.text_on(issuer.brand_color)},
        "customer": account.name, "is_test": account.mode == "test", "currency": account.currency,
        "bills": bills, **letter.context}
    return notice, {
        "to": email, "reply_to": issuer.email, "subject": " ".join(letter.subject.split()),
        "body_text": render_to_string(f"billing/email/{letter.template}.txt", values),
        "body_html": render_to_string(f"billing/email/{letter.template}.html", values)}, tokens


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
