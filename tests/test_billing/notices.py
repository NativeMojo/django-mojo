"""Billing emails: each goes out once, to the right address, and says what is true now.

Email is off here, so an event has no job. A test sends its email itself, with a mail
service that keeps what it is given."""
import datetime
import html
import re

from testit import helpers as th
from tests.test_billing import _helpers as bt

day = datetime.date.fromisoformat
MAIN, BOSS = "ap@example.com", "boss@example.com"


def _world(opts, name, **issuer):
    """A business with a mailbox of its own that can send."""
    from mojo.apps.aws.models import EmailDomain, Mailbox
    place = f"{name}.example.com"
    w = bt.World(opts, name, **{"legal_name": "Acme Ltd", "email": f"billing@{place}", **issuer})
    EmailDomain.objects.filter(name=place).delete()
    w.domain = EmailDomain.objects.create(name=place, status="verified")
    w.mailbox = Mailbox.objects.create(domain=w.domain, email=f"billing@{place}")
    return w


def _forget(category, key):
    """A rebuilt test database uses the same ids again, and Redis still knows them."""
    from mojo.apps.incident.reporter import notice_key
    from mojo.helpers.redis import get_connection
    get_connection().delete(notice_key(f"billing:{category}", key))


def _reported(category, **ids):
    from mojo.apps.incident.models import Event
    return list(Event.objects.filter(category=f"billing:{category}",
                                     **{f"metadata__{name}": pk for name, pk in ids.items()}))


class Post:
    """The mail service. It keeps a copy of each email as the real one does. `answers` say
    how it goes for an address: `failed`, an error to raise, or a call to make first."""

    def __init__(self, **answers):
        self.sent, self.answers = [], {f"{name}@example.com": how for name, how in answers.items()}

    def __call__(self, mailbox, **message):
        from mojo.apps.aws.models import SentMessage
        from mojo.apps.billing.models import Notice
        for pk in Notice.objects.filter(recipient=message["to"], sent_at=None).values_list("pk", flat=True):
            _forget("email_unknown", pk)
        how = self.answers.pop(message["to"], None)
        kept = SentMessage.objects.create(
            mailbox=mailbox, to_addresses=[message["to"]], subject=message["subject"],
            body_text=message["body_text"], body_html=message["body_html"],
            status="failed" if how == "failed" else "sending",
            ses_message_id=None if how == "failed" else bt.new_key())
        self.sent.append(th.objict(message, kept=kept, mailbox=mailbox))
        if isinstance(how, Exception):
            raise how
        if callable(how):
            how()
        return kept


def _event(row, kind):
    """The last event of this kind about an invoice or an account."""
    from mojo.apps.billing.models import BillingEvent
    account = getattr(row, "account_id", None)
    about = {"invoice": row} if account else {"account": row}
    return BillingEvent.objects.filter(kind=kind, **about).order_by("-pk").first()


def _tell(event, post=None):
    """The emails that go out when this event is handled now."""
    from mojo.apps.billing.services import notices
    post = post or Post()
    before = len(post.sent)
    notices.on_event(event, mailer=post, page=bt.PAGE)
    return post.sent[before:]


def _waits(event, post):
    """Whether the event has to be looked at again."""
    try:
        _tell(event, post)
    except RuntimeError:
        return True
    return False


def _tokens(mail):
    """Of every link in an email, once. Both formats have the same ones."""
    page = re.escape(bt.PAGE)
    found = list(dict.fromkeys(re.findall(rf"{page}#(\S+)", mail.body_text)))
    in_page = re.findall(rf'href="{page}#([^"]+)"', mail.body_html)
    assert list(dict.fromkeys(in_page)) == found, f"the same links in both: {mail}"
    return found


def _says(mail, *words):
    """Both formats have the words."""
    text = " ".join(mail.body_text.split())
    page = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", mail.body_html)).split()).replace(" .", ".")
    for word in words:
        assert word in text, f"the text must say {word!r}: {text}"
        assert word in page, f"the page must say {word!r}: {page}"


def _notices(account):
    from mojo.apps.billing.models import Notice
    return list(Notice.objects.filter(account=account).order_by("pk"))


@th.django_unit_test("email: an issued invoice goes to each address once, with a link of its own")
def test_invoice(opts):
    from mojo.apps.billing.services import links
    w = _world(opts, "mail-bill", legal_name="Acme & Sons\nLtd", brand_color="#0f766e")
    account = w.account(name="Fish & <b>Chips</b>", extra_emails=[BOSS, "AP@example.com"])
    bill = w.issued(account, 12000)
    event, post = _event(bill, "invoice.issued"), Post()
    mails = _tell(event, post)
    assert [mail.to for mail in mails] == [MAIN, BOSS], f"each address once: {[mail.to for mail in mails]}"
    assert _tell(event, post) == [], "handled again, it sends nothing"
    opened = set()
    for mail in mails:
        assert (mail.subject, mail.reply_to, mail.mailbox.pk) == (
            "Your bill from Acme & Sons Ltd: $120.00", w.issuer.email, w.mailbox.pk), f"{mail.subject}"
        token, = _tokens(mail)
        link = links.find(token)
        assert (link.invoice_id, link.recipient, link.can_pay) == (bill.pk, mail.to, True), "it opens this bill"
        opened.add(token)
        _says(mail, f"Your invoice {bill.number} is ready.", "$120.00 due ", "Work", "Total", "See the invoice")
        assert "Fish & <b>Chips</b>" in mail.body_text, f"plain text is as typed: {mail.body_text}"
        assert "Fish &amp; &lt;b&gt;Chips&lt;/b&gt;" in mail.body_html, "and escaped on the page"
        assert "Acme & Sons" in mail.body_text and "Acme &amp; Sons" in mail.body_html, "so is the business"
        assert "#0f766e" in mail.body_html and "TEST" not in mail.body_html + mail.body_text, "real money, their color"
        kept = bt.fresh(mail.kept)
        assert f"{bt.PAGE}#..." in kept.body_text and f"{bt.PAGE}#..." in kept.body_html, "the copy has no token"
        assert token not in f"{kept.subject}{kept.body_text}{kept.body_html}{mail.subject}", "nor the subject"
    assert len(opened) == 2, "one link for each address"
    rows = _notices(account)
    assert [(row.recipient, row.invoice_id, row.event_id, row.shown_kind(), row.shown_status()) for row in rows] == [
        (MAIN, bill.pk, event.pk, "invoice", "sent"), (BOSS, bill.pk, event.pk, "invoice", "sent")], f"{rows}"
    assert _tell(_event(w.issued(w.account(email="")), "invoice.issued")) == [], "without an address nothing is sent"


@th.django_unit_test("email: the invoice says what happens next, as it is when it is sent")
def test_what_next(opts):
    from mojo.apps.billing.models import PaymentAttempt
    from mojo.apps.billing.services import attempts, autopay, notices
    w = _world(opts, "mail-next", terms_days=5000, auto_issue_days=0, payment_instructions="Bank: A & B\nNo: 77")
    sandbox = w.provider()
    link, how = "See the invoice", ["Bank: A & B", "will be charged", "over your limit", "nothing to pay",
                                    "being processed"]

    def check(bill, label, *words, kind="invoice.issued"):
        mail, = _tell(_event(bill, kind))
        text = mail.body_text
        assert [word for word in how if word in text] == list(words), f"it says only {words}: {text}"
        page = mail.body_html.replace("&amp;", "&").replace("<br>", "\n")
        assert [word for word in how if word in page] == list(words), f"and so does the page: {page}"
        assert label.lower() in text.lower() and label in page and len(_tokens(mail)) == 1, f"with the link: {text}"
        return mail
    live = w.issued(w.account(), 100)
    mail = check(live, link, "Bank: A & B")
    assert "Bank: A & B\nNo: 77" in mail.body_text and "Bank: A &amp; B<br>No: 77" in mail.body_html, "line by line"
    due = f"{live.due_on.day} {live.due_on:%B %Y}"
    _says(mail, f"$1.00 due {due}")

    account = w.account(mode="test")
    mail = check(w.issued(account), "See and pay")
    assert "TEST" in mail.body_text and "TEST" in mail.body_html, "test money is marked"
    paid = w.issued(account)
    w.pay(account, 100, paid)
    check(paid, link, "nothing to pay")
    slow = w.issued(account)
    attempt = w.start(slow)
    sandbox.complete(attempt.provider_ref, "submitted", method_kind="bank")
    attempts.sync(attempt)
    check(slow, link, "being processed")

    for limit, label, word in ((None, link, "will be charged"), (50, "Check the bill", "over your limit")):
        account = w.account(mode="test")
        w.save_method(sandbox, account)
        w.agree(account, max_amount=limit)
        w.subscribe(account, w.plan(), "2037-02-19")
        w.run(account, "2037-02-19")
        bill = _event(account, "invoice.issued").invoice
        if limit is None:
            mail = check(bill, label, word)
            on = autopay.will_charge(bill)
            _says(mail, f"Visa ending 4242 will be charged on {on.day} {on:%B %Y}. You do not need to do anything.")
            attempt = autopay._next_try(bill, on)       # the run charges it now, or got no answer
            for status in ("created", "unknown"):
                PaymentAttempt.objects.filter(pk=attempt.pk).update(status=status)
                notices.send_invoice(bill, enabled=True)
                check(bill, link, "being processed", kind="invoice.send_requested")
                assert not bt.fresh(bill).payable_online(own_page=True), f"{status}: nor does its page ask for money"
        else:
            mail = check(bill, label, word)
            assert mail.subject == "Your bill from Acme Ltd needs your OK", f"{mail.subject}"
            _says(mail, f"Your invoice {bill.number} is over your limit of $0.50. We have not charged Visa ending 4242.",
                  "Sign in to say OK, or pay it another way.")


@th.django_unit_test("email: what was handled too late says nothing")
def test_too_late(opts):
    from mojo.apps.billing.services import attempts, invoices, payments
    w = _world(opts, "mail-late")
    sandbox, account = w.provider(), w.account(mode="test")
    void, bill, refused, again = (w.issued(account) for _ in range(4))
    invoices.void(void, "x")
    assert _tell(_event(void, "invoice.issued")) == [], "the invoice is void"
    paid = w.pay(account, 100, bill)
    payments.return_payment(paid, "Bounced")
    assert _tell(_event(account, "payment.cleared")) == [], "the payment went back"
    attempt = w.start(refused)
    sandbox.complete(attempt.provider_ref, "failed")
    attempts.sync(attempt)
    w.pay(account, 100, refused)
    assert _tell(_event(refused, "payment.failed")) == [], "it is paid by now"
    for outcome in ("failed", "submitted"):
        attempt = w.start(again)
        sandbox.complete(attempt.provider_ref, outcome)
        attempts.sync(attempt)
    assert _tell(_event(again, "payment.failed")) == [], "a newer payment is at the bank"
    assert _notices(account) == [], "and nothing is noted"


@th.django_unit_test("email: a receipt for each payment, with a link for each invoice it paid")
def test_receipt(opts):
    from mojo.apps.billing.models.notice import KINDS
    from mojo.apps.billing.services import attempts, links
    w = _world(opts, "mail-paid")
    account = w.account()
    bill = w.issued(account)
    w.pay(account, 40, bill)
    mail, = _tell(_event(account, "payment.cleared"))
    assert mail.subject == "Receipt from Acme Ltd: $0.40", f"{mail.subject}"
    _says(mail, "Thank you. We received your payment. $0.40 paid on 1 December 2026", "For this invoice:",
          f"Invoice {bill.number}", "See the receipt")
    assert "Total" not in mail.body_text, "it paid a part, so it does not say what all of it was for"
    assert links.find(*_tokens(mail)).invoice_id == bill.pk, "the link opens it"

    three = [w.issued(account) for _ in range(3)]
    w.pay(account, 350, *three)
    event, post = _event(account, "payment.cleared"), Post()
    mail, = _tell(event, post)
    assert mail.subject == "Receipt from Acme Ltd: $3.50", f"{mail.subject}"
    assert [links.find(token).invoice_id for token in _tokens(mail)] == [row.pk for row in three], "a link for each"
    _says(mail, "For these invoices:", *(f"Invoice {row.number}" for row in three), "$1.00",
          "$0.50 of it is credit on your account.")
    assert not any(token in bt.fresh(mail.kept).body_html for token in _tokens(mail)), "the copy has none of them"
    assert _tell(event, post) == [], "one email for the payment"

    w.pay(account, 500)
    mail, = _tell(_event(account, "payment.cleared"))
    assert (mail.subject, _tokens(mail)) == ("Receipt from Acme Ltd: $5.00", []), "money without an invoice"
    _says(mail, "$5.00 of it is credit on your account.")
    assert [(row.invoice_id, row.shown_kind()) for row in _notices(account)] == [
        (bill.pk, "receipt"), (None, "receipt"), (None, "receipt")], "only one invoice is named"
    assert "credit.granted" not in KINDS and "autopay.held" not in KINDS, "goodwill and a bill that waits say nothing"

    sandbox, account = w.provider(), w.account(mode="test")
    attempt = w.start(w.issued(account))
    sandbox.complete(attempt.provider_ref, "succeeded")
    attempts.sync(attempt)
    mail, = _tell(_event(account, "payment.cleared"))
    _says(mail, "with Visa ending 4242", f"For invoice {attempt.invoice.number}", "Total", "$1.00", "See the receipt")


@th.django_unit_test("email: a refund that was sent says so, wherever it was made")
def test_refund(opts):
    from mojo.apps.billing.models.notice import KINDS
    from mojo.apps.billing.services import attempts, credits, invoices, links, refunds
    w = _world(opts, "mail-back")
    sandbox, account = w.provider(), w.account(mode="test")

    def check(bill, amount, subject, opens):
        mail, = _tell(_event(bill, "refund.succeeded"))
        assert mail.subject == subject, f"{mail.subject}"
        _says(mail, f"sent you {amount} back for invoice {bill.number}." if not opens else amount,
              f"back for invoice {bill.number}.", "The money goes back to your card or bank account.")
        assert [links.find(token).invoice_id for token in _tokens(mail)] == opens, "with the link, when it can be opened"
        assert (_notices(account)[-1].shown_kind(), _notices(account)[-1].to_dict("default")["kind"]) == ("refund",) * 2, \
            "and staff see which one it was"
    bill = w.issued(account, 10000)
    attempt = w.start(bill)
    sandbox.complete(attempt.provider_ref, "succeeded")
    attempt = attempts.sync(attempt)
    credits.credit(bill, "Late", lines=[{"line": bill.lines.get().pk, "amount": 4000}])
    refund = refunds.send(refunds.create(attempt.payment, "Late", bt.new_key()))
    check(bill, "$40.00", f"Refund for invoice {bill.number} from Acme Ltd", [bill.pk])
    assert _tell(_event(bill, "refund.succeeded")) == [], "one email for it"
    sandbox.settle_refund(refund.provider_ref, "failed")
    attempts.sync(attempt)
    assert not {"refund.started", "refund.failed"} & set(KINDS), "staff send it again, or talk to them"

    sandbox.complete(attempt.provider_ref, "refunded", 1000)
    attempts.sync(attempt)
    sandbox.settle_refund(attempt.payment.refunds.latest("pk").provider_ref, "failed")
    attempts.sync(attempt)
    assert _tell(_event(bill, "refund.succeeded")) == [], "it failed before the email went out"

    bill = w.issued(account)
    attempt = w.start(bill)
    attempts.run(lambda: invoices.void(bill, "Mistake"))
    sandbox.change(attempt.provider_ref, status="action_required")
    sandbox.complete(attempt.provider_ref, "succeeded")
    attempts.sync(attempt)
    sandbox.complete(attempt.provider_ref, "refunded")
    attempts.sync(attempt)
    assert bt.fresh(bill).state == "void", "its money came too late, and staff sent it back at the provider"
    check(bill, "$1.00", f"Refund for invoice {bill.number} from Acme Ltd", [])

    bill = w.imported(account, "1042")
    attempt = w.start(bill)
    sandbox.complete(attempt.provider_ref, "succeeded")
    attempt = attempts.sync(attempt)
    invoices.undo_import(bill, "Mistake")
    assert bt.fresh(bill).number is None, "its number is free"
    refunds.send(refunds.create(attempt.payment, "Mistake", bt.new_key()))
    check(bill, "$1.00", "Refund for invoice 1042 from Acme Ltd", [])


@th.django_unit_test("email: a failed payment says why, and only once for one failure")
def test_failed(opts):
    from mojo.apps.billing.models import BillingEvent
    from mojo.apps.billing.services import attempts, credits, links, methods, payments
    w = _world(opts, "mail-fail", auto_issue_days=0, terms_days=5000)
    sandbox, account = w.provider(), w.account(mode="test")

    def check(event, bill, subject, *words):
        mail, = _tell(event)
        assert mail.subject == subject, f"{mail.subject}"
        _says(mail, *words)
        assert links.find(*_tokens(mail)).invoice_id == bill.pk, "with the link to pay it"
        assert [(row.invoice_id, row.shown_kind()) for row in _notices(event.account)][-1] == (
            bill.pk, "payment_failed"), "and it is noted"
    bill = w.issued(account)
    attempt = w.start(bill)
    sandbox.complete(attempt.provider_ref, "failed")
    attempts.sync(attempt)
    check(_event(bill, "payment.failed"), bill, "We couldn't charge Visa ending 4242",
          f"Your payment for invoice {bill.number} did not go through. The bank declined the card.",
          "$1.00 still to pay", "You can try again, or pay it another way.", "Pay now")
    attempt = w.start(bill)
    sandbox.complete(attempt.provider_ref, "succeeded")
    attempts.sync(attempt)
    sandbox.complete(attempt.provider_ref, "returned")
    attempts.sync(attempt)
    back = "Your bank returned a payment to Acme Ltd", "so this bill is open again.", "$1.00 to pay", "See and pay"
    check(_event(account, "payment.returned"), bill, *back, "Your bank took back the payment from Visa ending 4242")
    first, later = w.issued(account), w.issued(account)
    attempt = w.start(first)
    sandbox.complete(attempt.provider_ref, "succeeded")
    attempts.sync(attempt)
    credits.credit(first, "x")
    payments.use_credit(later)
    sandbox.complete(attempt.provider_ref, "returned")
    attempts.sync(attempt)
    check(_event(account, "payment.returned"), later, *back)
    account = w.account()
    bounced = w.pay(account, 100, w.issued(account))
    payments.return_payment(bounced, "Typed twice")
    assert _tell(_event(account, "payment.returned")) == [], "staff talk to the customer themselves"

    def due(**method):
        account = w.account(mode="test")
        w.save_method(sandbox, account, **method)
        w.agree(account)
        w.subscribe(account, w.plan(100), "2037-02-19")
        w.run(account, "2037-02-19")
        bill = _event(account, "invoice.issued").invoice
        type(bill).objects.filter(pk=bill.pk).update(due_on="2037-03-01")
        return bt.fresh(account), bill
    account, bill = due(confirm=True)
    w.run(account, "2037-03-01")
    check(_event(bill, "payment.action_required"), bill, "We couldn't charge Visa ending 4242",
          "did not go through. Your bank asks you to confirm it.", "Please pay now, or sign in to use another card.")
    assert not BillingEvent.objects.filter(invoice=bill, kind__in=("payment.failed", "autopay.failed")).exists(), \
        "nothing else says it again"
    account, bill = due()
    methods.remove(account.default_payment_method)
    w.run(account, "2037-03-01")
    event = _event(bill, "autopay.failed")
    check(event, bill, "We couldn't charge your Acme Ltd bill", "Please pay now, or sign in to add a card or bank account.",
          f"There was no card or bank account to charge for invoice {bill.number}.")
    for code in ("returned", "declined"):
        again = BillingEvent.objects.create(
            issuer=w.issuer, account=account, invoice=bill, kind="autopay.failed",
            data={**event.data, "failure_code": code})
        assert _tell(again) == [], f"{code}: the payment's own event said it"


@th.django_unit_test("email: nobody knows whether it arrived, so a person is told and it is never sent again")
def test_unknown(opts):
    from mojo.helpers import dates
    from mojo.apps.billing.models import Notice
    w = _world(opts, "mail-lost")
    account = w.account(extra_emails=["b@example.com", "c@example.com"])
    event = _event(w.issued(account), "invoice.issued")
    post = Post(ap="failed", b=ValueError("no answer"))
    assert [mail.to for mail in _tell(event, post)] == [MAIN, "b@example.com", "c@example.com"], "the others get theirs"
    rows = _notices(account)
    assert [row.shown_status() for row in rows] == ["unknown", "unknown", "sent"], f"{rows}"
    for row in rows:
        found = _reported("email_unknown", notice=row.pk)
        assert [(one.group_id, one.metadata["account"], one.metadata["invoice"]) for one in found] == (
            [] if row.sent_at else [(None, account.pk, row.invoice_id)]), f"one alert for each: {found}"
        assert MAIN not in str([one.metadata for one in found]), "with ids only"
    assert _tokens(post.sent[0])[0] not in bt.fresh(post.sent[0].kept).body_text, "a refused copy has no token"
    Notice.objects.filter(account=account).update(created=dates.utcnow() - datetime.timedelta(minutes=11))
    assert _tell(event, post) == [], "handled again, it is not sent"
    assert len(_reported("email_unknown", notice=rows[0].pk)) == 1, "nor told again"

    lost = _event(w.issued(account), "invoice.issued")      # the process stopped before the answer
    row = Notice.objects.create(event=lost, account=account, invoice=lost.invoice, recipient=MAIN)
    _forget("email_unknown", row.pk)
    assert _waits(lost, post), "another run may be sending it now, so the event stays open"
    assert [mail.to for mail in post.sent[3:]] == ["b@example.com", "c@example.com"], "the others need not wait"
    assert not _reported("email_unknown", notice=row.pk), "and nobody is told yet"
    Notice.objects.filter(pk=row.pk).update(created=dates.utcnow() - datetime.timedelta(minutes=11))
    assert _tell(lost, post) == [], "after 10 minutes it is lost, and it is still not sent"
    assert len(_reported("email_unknown", notice=row.pk)) == 1, "a person is told"


@th.django_unit_test("email: two runs at once send each email once")
def test_at_once(opts):
    w = _world(opts, "mail-twice")
    account = w.account(extra_emails=[BOSS])
    event, post, waited = _event(w.issued(account), "invoice.issued"), Post(), []
    post.answers[MAIN] = lambda: waited.append(_waits(event, post))
    _tell(event, post)
    assert waited == [True], "the second run leaves the event open while the first one is sending"
    assert sorted(mail.to for mail in post.sent) == [MAIN, BOSS], f"each once: {[mail.to for mail in post.sent]}"
    event, post = _event(w.issued(account), "invoice.issued"), Post()
    bt.at_once(4, lambda _: _waits(event, post))
    assert sorted(mail.to for mail in post.sent) == [MAIN, BOSS], f"each once: {[mail.to for mail in post.sent]}"
    assert not _waits(event, post) and [row.shown_status() for row in _notices(account)] == ["sent"] * 4, "then it is done"


@th.django_unit_test("email: without a mailbox that can send it waits, and is sent later")
def test_mailbox(opts):
    from mojo.apps.aws.models import Mailbox
    from mojo.apps.billing.services import notices
    w = _world(opts, "mail-box")
    account, post = w.account(), Post()
    event = _event(w.issued(account), "invoice.issued")
    _forget("email_not_ready", w.issuer.pk)
    domains, boxes = type(w.domain).objects.filter(pk=w.domain.pk), Mailbox.objects.filter(pk=w.mailbox.pk)
    for rows, bad, good in ((domains, {"status": "pending"}, {"status": "verified"}),
                            (boxes, {"allow_outbound": False}, {"allow_outbound": True})):
        rows.update(**bad)
        assert _waits(event, post), f"it cannot send with {bad}"
        rows.update(**good)
    try:
        notices.on_event(event, mailer=post)
    except RuntimeError:
        pass
    else:
        raise AssertionError("without BASE_URL there is no page to link to")
    assert (post.sent, _notices(account)) == ([], []), "nothing is sent, and nothing is noted"
    found = _reported("email_not_ready", issuer=w.issuer.pk)
    assert len(found) == 1 and found[0].group_id is None, f"one alert a day for the business: {len(found)}"
    boxes.update(email=f"office@{w.domain.name}", is_domain_default=True)
    mail, = _tell(event, post)
    assert (mail.mailbox.pk, mail.reply_to) == (w.mailbox.pk, w.issuer.email), "the domain's default mailbox sends it"


@th.django_unit_test("email: staff send an invoice again, within their own groups")
def test_send_again(opts):
    from mojo.apps.billing.models import BillingEvent
    from mojo.apps.billing.services import notices
    w = _world(opts, "mail-again")
    own, other = w.group(), w.group()
    account = w.account(own)
    bill, draft = w.issued(account), w.draft(account)
    nowhere = w.issued(w.account(w.group(own), email=""))
    revision, key, post = bt.fresh(bill).revision, bt.new_key(), Post()
    _tell(_event(bill, "invoice.issued"), post)
    for expected, row, values in (("not_supported", bill, {}), ("wrong_state", draft, {"enabled": True}),
                                  ("invalid_field", nowhere, {"enabled": True}),
                                  ("record_changed", bill, {"enabled": True, "expected_revision": revision + 1})):
        assert bt.refusal(notices.send_invoice, row, **values) == expected, f"{values} must be {expected}"
    assert _event(bill, "invoice.send_requested") is None, "a refusal asks for nothing"
    for _ in range(2):
        row = notices.send_invoice(bill, key=key, expected_revision=revision, enabled=True)
        assert (row.pk, row.revision) == (bill.pk, revision), "the bill itself is the same"
    found = BillingEvent.objects.filter(invoice=bill, kind="invoice.send_requested")
    assert found.count() == 1, f"a repeated request asks once: {found.count()}"
    mail, = _tell(found.get(), post)
    assert mail.subject == post.sent[0].subject and _tokens(mail) != _tokens(post.sent[0]), "the same email, a new link"
    assert _tell(found.get(), post) == [], "once"

    for who, caller, expected in (
            ("another group's staff", w.signed_in(w.member(other, *bt.STAFF)), (403, 404)),
            ("another group's key", w.key(other, *bt.STAFF), (403, 404)),
            ("who may only look", w.signed_in(w.member(own, "view_billing")), (403, 404)),
            ("their own staff", w.signed_in(w.member(own, "manage_billing")), (400,)),
            ("their own key", w.key(own, "manage_billing"), (400,))):
        got = caller.post(f"invoice/{bill.pk}", {"send": bt.action(bill)})
        assert got.status_code in expected, f"{who}: {got.status_code} {got.json}"
        assert got.status_code != 400 or bt.answer(got)[1] == "not_supported", f"email is off here: {got.json}"
    assert found.count() == 1, "nobody asked for anything"


@th.django_unit_test("email: staff see each email and whether it arrived")
def test_read(opts):
    from mojo.apps.billing.models import Notice
    w = _world(opts, "mail-list")
    group = w.group()
    bill = w.issued(w.account(group, name="Bluebird Cafe", extra_emails=[BOSS]))
    _tell(_event(bill, "invoice.issued"), Post(boss="failed"))
    caller = w.key(group, "view_billing")
    rows = caller.get("notice", sort="id").json["data"]
    assert [(row["kind"], row["recipient"], row["status"], row["invoice_number"]) for row in rows] == [
        ("invoice", MAIN, "sent", bill.number), ("invoice", BOSS, "unknown", bill.number)], f"{rows}"
    assert set(rows[0]) == {"id", "created", "kind", "recipient", "status", "sent_at", "account_id", "account",
                            "invoice_id", "invoice_number"}, f"no more than this: {sorted(rows[0])}"
    assert rows[0]["account"]["name"] == "Bluebird Cafe", f"whose it is: {rows[0]}"
    for asked, expected in (({"sent_at__isnull": "true"}, [BOSS]), ({"search": "boss@"}, [BOSS]),
                            ({"search": "bluebird"}, [MAIN, BOSS]), ({"invoice": bill.pk, "sent_at__isnull": "false"}, [MAIN])):
        found = caller.get("notice", sort="id", **asked).json["data"]
        assert [row["recipient"] for row in found] == expected, f"{asked}: {found}"
    one = caller.get(f"notice/{rows[0]['id']}").json["data"]
    assert one == rows[0], f"one reads the same as in the list: {one}"
    assert Notice.objects.filter(account=bill.account).count() == 2, "reading changes nothing"


@th.django_unit_test("email: off until it is turned on")
def test_off(opts):
    from mojo.apps.billing.models.notice import KINDS
    from mojo.apps.billing.services import events, notices
    assert set(KINDS) <= events.KINDS, f"no such event: {set(KINDS) - events.KINDS}"
    notices.listen()
    listening = [kind for kind in KINDS if notices.on_event in events._handlers.get(kind, [])]
    assert listening == [], f"without the setting billing listens to nothing: {listening}"
