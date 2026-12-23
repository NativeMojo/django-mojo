"""A pay link opens one invoice, for as long as it should, and pays only that."""
import datetime
import hashlib

from testit import helpers as th
from tests.test_billing import _helpers as bt

LINK_PAGE = bt.PAGE       # stands in for our own page, whose address needs BASE_URL
GONE = (404, "not_found")
SHOWN = {"revision", "status", "can_pay", "pay_with", "balance_text", "back", "html"}


def _link(invoice, **values):
    """A link to an invoice, and its token."""
    from mojo.apps.billing.services import links
    link, url = links.make(bt.fresh(invoice), page=LINK_PAGE, **values)
    page, token = url.split("#")
    assert page == LINK_PAGE and len(token) > 40, f"the token comes after the #: {url}"
    return link, token


def _guest(opts, name, token, **body):
    """What someone who is not signed in gets."""
    return opts.client.post(f"/api/billing/guest/{name}", {"token": token, **body},
                            headers={"Authorization": ""})


def _pay(link, invoice, **values):
    from mojo.apps.billing.services import links
    return links.pay(link, values.pop("key", bt.new_key()), bt.fresh(invoice).revision, page=LINK_PAGE, **values)


def _look(attempt):
    """Forget the last read, or a page that polls is told what is stored."""
    type(attempt).objects.filter(pk=attempt.pk).update(checked_at=None)


@th.django_unit_test("pay link: only its hash is stored, and it opens its one invoice")
def test_one_invoice(opts):
    from mojo.apps.billing.models import GuestLink
    w = bt.World(opts, "link-one")
    account = w.account(name="Customer <b>& Co")
    bill, other = w.issued(account, 12000, reference="ORDER-7"), w.issued(account, 77)
    link, token = _link(bill)
    stored = GuestLink.objects.filter(pk=link.pk).values().get()
    assert token not in str(stored), f"the token itself is stored: {stored}"
    assert stored["token_hash"] == hashlib.sha256(token.encode()).hexdigest(), "its hash is what finds it"
    got = _guest(opts, "invoice", token)
    data = got.json["data"]
    assert set(data) == SHOWN and data["back"] is None, f"only these, and no way back was set: {data}"
    assert (data["revision"], data["status"], data["can_pay"], data["pay_with"], data["balance_text"]) == (
        bt.fresh(bill).revision, "open", False, [], "USD 120.00"), f"this business has no provider: {data}"
    assert set(data["html"]) == {"invoice", "receipt"} and data["html"]["receipt"] == "", "no receipt before money"
    page = data["html"]["invoice"]
    assert bill.number in page and "ORDER-7" in page and "Customer &lt;b&gt;&amp; Co" in page, "it is the bill"
    for private in (other.number, bill.uuid, account.uuid, account.email, bill.issued_by_profile["timezone"]):
        assert private not in str(got.response), f"a guest is told {private}"


@th.django_unit_test("pay link: the way back is the project's, on every link to the invoice")
def test_back(opts):
    from mojo.apps.billing.models import Invoice, IssuerProfile
    from mojo.apps.billing.services import invoices
    w = bt.World(opts, "link-back")
    IssuerProfile.objects.filter(pk=w.issuer.pk).update(return_origins=["https://shop.example.com"])
    w.issuer.refresh_from_db()
    group = w.group()
    account, back = w.account(group), "https://shop.example.com/?group=1&from=a%20b#/orders/27"
    key = bt.new_key()
    draft = w.draft(account, key=key, back_url=back, back_label="Back to <Shop>")
    assert w.draft(account, key=key, back_url=back, back_label="Back to <Shop>").pk == draft.pk, "a repeat"
    assert bt.refusal(w.draft, account, key=key, back_url=back) == "idempotency_conflict", "another label"
    bill, plain = invoices.issue(draft), w.issued(account, back_url=back)
    for name, values in (("for staff to pass on", {}), ("emailed", {"recipient": account.email}),
                         ("for printing", {"can_pay": False, "minutes": 15})):
        got = _guest(opts, "invoice", _link(bill, **values)[1]).json["data"]
        assert got["back"] == {"url": back, "label": "Back to <Shop>"}, f"{name}: {got['back']}"
        assert back not in got["html"]["invoice"], f"{name}: it is on the page, not on the bill"
    got = _guest(opts, "invoice", _link(plain)[1]).json["data"]
    assert got["back"] == {"url": back, "label": "Back"}, f"without a label: {got['back']}"

    for wrong in ("https://other.example.com/", "https://shop.example.com.other.example/", "javascript:alert(1)",
                  "//shop.example.com/", "/orders/27", f"{back}{'x' * 2000}"):
        assert bt.refusal(w.draft, account, back_url=wrong) == "invalid_field", f"not the issuer's own: {wrong[:60]}"
    assert bt.refusal(w.draft, account, back_url=back, back_label="x" * 41) == "invalid_field", "40 letters fit a button"
    staff, body = w.key(group, "manage_billing"), {"account": account.pk, "lines": bt.lines(5)}
    for name, value in (("back_url", back), ("back_label", "x")):
        got = staff.post("invoice", {**body, "idempotency_key": bt.new_key(), name: value})
        assert bt.answer(got) == (400, "invalid_field"), f"REST does not take {name}: {got.json}"
        open_draft = w.draft(account)
        staff.post(f"invoice/{open_draft.pk}", {name: value, "expected_revision": bt.fresh(open_draft).revision})
        assert getattr(bt.fresh(open_draft), name) == "", f"nor in an edit: {name}"
    assert Invoice.objects.filter(account=account).exclude(back_url="").count() == 2, "nothing else has one"


@th.django_unit_test("pay link: it lasts 30 days from now, or from a later due date")
def test_how_long(opts):
    from mojo.apps.billing.models import Invoice
    from mojo.helpers import dates
    w = bt.World(opts, "link-long")
    bill, now = w.issued(w.account()), dates.utcnow()

    def days(**values):
        return round((_link(bill, **values)[0].expires_at - now).total_seconds() / 86400, 1)
    for due, expected in ((-10, 30), (0, 30), (20, 50)):
        Invoice.objects.filter(pk=bill.pk).update(due_on=now.date() + datetime.timedelta(days=due))
        assert days() == expected, f"due in {due} days, it lasts {days()} days and not {expected}"
    assert days(minutes=15) == 0, "one for printing does not"


@th.django_unit_test("pay link: one answer when it is expired, revoked, void, unknown or no longer theirs")
def test_dead_links(opts):
    from mojo.apps.billing.models import BillingAccount, GuestLink
    from mojo.apps.billing.services import invoices, links
    from mojo.helpers import dates
    w = bt.World(opts, "link-dead")
    account = w.account(email="AP@example.com", extra_emails=["boss@example.com"])
    bill, gone = w.issued(account), w.issued(account)
    late, late_token = _link(bill)
    GuestLink.objects.filter(pk=late.pk).update(expires_at=dates.utcnow())
    _, void_token = _link(gone)
    invoices.void(gone, "x")
    _, theirs = _link(bill, recipient="ap@EXAMPLE.com")
    _, boss = _link(bill, recipient="boss@example.com")
    for token in (theirs, boss):
        assert _guest(opts, "invoice", token).status_code == 200, "an address on the account, in any case"
    BillingAccount.objects.filter(pk=account.pk).update(extra_emails=[])
    answers = set()
    for name, token in (("expired", late_token), ("void", void_token), ("old address", boss),
                        ("unknown", "x" * 43)):
        got = _guest(opts, "invoice", token)
        assert bt.answer(got) == GONE, f"{name}: {got.status_code} {got.json}"
        answers.add(got.json["error"])
    links.revoke(bill)
    for path, body in (("invoice", {}), ("payment", {}),
                       ("pay", {"idempotency_key": bt.new_key(), "expected_revision": 1})):
        got = _guest(opts, path, theirs, **body)
        assert bt.answer(got) == GONE, f"revoked, {path}: {got.status_code} {got.json}"
        answers.add(got.json["error"])
    assert len(answers) == 1, f"the answer tells them apart: {answers}"
    assert _guest(opts, "invoice", None).status_code == 400, "a token is needed"
    assert _guest(opts, "invoice", _link(bill)[1]).status_code == 200, "a new link works again"


@th.django_unit_test("pay link: a guest pays the full balance once, and the provider knows it is a guest")
def test_pay(opts):
    from mojo.apps.billing.models import PaymentAttempt
    from mojo.apps.billing.services import links
    w = bt.World(opts, "link-pay")
    sandbox, account = w.provider(), w.account(mode="test")
    w.save_method(sandbox, account)
    bill = w.issued(account, 12000)
    w.pay(account, 2000, bill)
    link, _ = _link(bill)
    shown, key = links.show(link), bt.new_key()
    assert (shown["can_pay"], shown["balance_text"], shown["status"]) == (True, "USD 100.00", "part_paid"), f"{shown}"
    assert bt.refusal(links.pay, link, key, bt.fresh(bill).revision - 1, page=LINK_PAGE) == "record_changed", \
        "the amount on their screen is an old one"
    first, again = _pay(link, bill, key=key), _pay(link, bill, key=key)
    assert first.pk == again.pk and again._redirect_url == first._redirect_url, "a repeat is the same payment"
    assert (first.amount, first.source, first.payment_method) == (10000, "guest", None), \
        f"all of it, and no saved card: {first.amount} {first.source}"
    assert sandbox.calls().count("start_payment") == 1, f"started twice: {sandbox.calls()}"
    assert sandbox.payment(first.provider_ref).guest is True, "the provider's page is for a guest"
    signed_in = w.start(bill)
    assert (signed_in.source, sandbox.payment(signed_in.provider_ref).guest) == ("", False), "and this one is not"
    assert bt.fresh(first).status == "canceled", "a new try closes the old one first"
    assert PaymentAttempt.objects.filter(invoice=bill).count() == 2, "nothing else was started"


@th.django_unit_test("pay link: it can pay without return_origins, a customer's own page cannot")
def test_needs_no_origins(opts):
    from mojo.apps.billing.models import IssuerProfile
    from mojo.apps.billing.services import links
    w = bt.World(opts, "link-origin")
    w.provider()
    bill = w.issued(w.account(mode="test"))
    IssuerProfile.objects.filter(pk=w.issuer.pk).update(return_origins=[])
    assert links.show(_link(bill)[0])["can_pay"] is True, "it comes back to our own page"
    assert bt.fresh(bill).payable_online() is False, "a portal has nowhere to come back to"


@th.django_unit_test("pay link: nothing to start when it is paid, on its way, held or only for printing")
def test_not_payable(opts):
    from mojo.apps.billing.models import PaymentAttempt
    from mojo.apps.billing.services import attempts, invoices, links
    w = bt.World(opts, "link-not", payment_instructions="Bank: 77", bank_transfer_min_amount=0)
    sandbox, account = w.provider(), w.account(mode="test")
    paid, moving, held, closed, print_only = (w.issued(account) for _ in range(5))
    w.pay(account, 100, paid)
    invoices.write_off(closed, "x")
    sandbox.complete(w.start(moving).provider_ref, "submitted")
    attempts.sync(PaymentAttempt.objects.get(invoice=moving))
    sandbox.change(w.start(held).provider_ref, amount=5)
    attempts.sync(PaymentAttempt.objects.get(invoice=held))
    before = sandbox.calls().count("start_payment")
    for bill, status, code in ((paid, "paid", "wrong_state"), (closed, "closed", "wrong_state"),
                               (moving, "processing", "payment_in_progress"),
                               (held, "processing", "payment_in_progress")):
        link, _ = _link(bill)
        shown = links.show(link)
        assert (shown["status"], shown["can_pay"], shown["pay_with"]) == (status, False, []), \
            f"{status}: {shown['status']} {shown['pay_with']}"
        assert bool(shown["html"]["receipt"]) == (status == "paid"), f"{status}: a receipt is for money"
        page = shown["html"]["invoice"]
        assert "Bank: 77" not in page, f"{status}: it asks for money that may be paid already"
        assert ("Payment on its way" in page) == (status == "processing"), f"{status}: the bill says something else"
        for transfer in (False, True):
            assert bt.refusal(_pay, link, bill, transfer=transfer) == code, f"a {status} bill"
    link, _ = _link(print_only, can_pay=False, minutes=15)
    shown = links.show(link)
    assert (shown["can_pay"], shown["pay_with"]) == (False, []), "a link for printing has no button"
    assert "Bank: 77" in shown["html"]["invoice"], "but it says how to pay"
    for transfer in (False, True):
        assert bt.refusal(_pay, link, print_only, transfer=transfer) == "wrong_state", "and cannot pay"
    assert sandbox.calls().count("start_payment") == before and "start_transfer" not in sandbox.calls(), \
        "nothing was started"


@th.django_unit_test("pay link: only the provider says that it is paid")
def test_result(opts):
    from mojo.apps.billing.services import attempts, links
    w = bt.World(opts, "link-result")
    sandbox, account = w.provider(), w.account(mode="test")
    bill = w.issued(account)
    link, token = _link(bill)
    assert bt.answer(_guest(opts, "payment", token)) == GONE, "nothing was started"
    theirs = w.start(bill)
    assert bt.answer(_guest(opts, "payment", token)) == GONE, "a signed-in customer's payment is not shown"
    mine = _pay(link, bill)
    assert bt.fresh(theirs).status == "canceled", "one open payment at a time"

    def status():
        _look(mine)
        got = _guest(opts, "payment", token).json["data"]
        assert set(got) == {"status", "amount", "currency", "transfer"}, f"{sorted(got)}"
        assert (got["amount"], got["transfer"]) == (100, None), f"{got}"
        return got["status"], links.show(link)["status"], links.show(link)["can_pay"]
    assert bt.answer(_guest(opts, "payment", _link(bill, can_pay=False, minutes=15)[1])) == GONE, \
        "a link for printing shows no payment"
    link = links.find(token)
    assert status() == ("waiting", "open", True), f"coming back proves nothing: {status()}"
    for outcome, expected in (("submitted", ("pending", "processing", False)),
                              ("succeeded", ("cleared", "paid", False)), ("returned", ("returned", "open", True))):
        sandbox.complete(mine.provider_ref, outcome)
        attempts.sync(mine)
        link = links.find(token)
        assert status() == expected, f"{outcome}: {status()}"
    assert _pay(link, bill).status == "action_required", "payable again after the bank took it back"
    bt.assert_books(account)


@th.django_unit_test("pay link: a guest and a printed bill never show which card or bank account paid")
def test_paid_with_hidden(opts):
    from mojo.apps.billing.models import Payment
    from mojo.apps.billing.services import attempts, documents
    w = bt.World(opts, "link-paid-with")
    sandbox, group = w.provider(), w.group()
    account = w.account(group, mode="test")
    bill, see = w.issued(account), w.signed_in(w.member(group, "view_account_billing"))
    link, token = _link(bill)
    mine = _pay(link, bill)
    sandbox.complete(mine.provider_ref, "succeeded")
    mine = attempts.sync(mine)
    for row in (mine, mine.payment):
        assert (row.paid_with, row.brand, row.last4) == ("card", "visa", "4242"), f"it is kept: {row.brand}"
        type(row).objects.filter(pk=row.pk).update(brand="BRAND-MARK")
    assert Payment.objects.get(attempt=mine).brand == "BRAND-MARK", "easy to find in a page"
    _look(mine)
    replies = {name: _guest(opts, name, token) for name in ("invoice", "payment")}
    assert [got.status_code for got in replies.values()] == [200, 200], f"both answer: {replies}"
    texts = {**{name: str(got.response) for name, got in replies.items()}, "print": str(documents.render(bt.fresh(bill)))}
    for what, text in texts.items():
        found = [word for word in ("BRAND-MARK", "last4", "paid_with") if word in text]
        assert not found, f"{what} shows {found}"
    row = see.get(f"my/invoice/{bill.uuid}").json["data"]["payments"][0]
    assert (row["paid_with"], row["brand"], row["last4"]) == ("card", "BRAND-MARK", "4242"), \
        f"the signed-in customer sees it on their own bill: {row}"


@th.django_unit_test("pay link: an expected bank transfer shows a guest only their own details")
def test_transfer(opts):
    from mojo.apps.billing.models import PaymentAttempt
    from mojo.apps.billing.services import attempts, links
    w = bt.World(opts, "link-transfer", bank_transfer_min_amount=0)
    sandbox, account = w.provider(), w.account(mode="test")
    bill, words = w.issued(account, 5000), "A bank transfer is expected for this invoice"
    link, token = _link(bill)
    assert words not in links.show(link)["html"]["invoice"], "nobody chose one yet"
    theirs = w.start(bill, transfer=True)
    transfer = theirs.waiting_transfer()
    shown = _guest(opts, "invoice", token)
    data = shown.json["data"]
    assert data["html"]["invoice"].index(words) < data["html"]["invoice"].index("<article"), "before the bill"
    assert set(data) == SHOWN, f"the same fields: {sorted(data)}"
    assert (data["status"], data["can_pay"]) == ("open", True), "they may still pay"
    assert data["pay_with"] == ["card", "bank_debit", "bank_transfer"], f"in each way: {data['pay_with']}"
    assert transfer["url"] not in str(shown.response), "the details are the signed-in customer's"
    assert bt.answer(_guest(opts, "payment", token)) == GONE, "and so is the payment"

    _pay(link, bill)
    assert words not in links.show(links.find(token))["html"]["invoice"], "a new try closes the other one"
    asked = {"idempotency_key": bt.new_key(), "expected_revision": bt.fresh(bill).revision, "transfer": True}
    got = _guest(opts, "pay", token, **asked).json["data"]
    assert (got["redirect_url"], got["payment"]["status"]) == (None, "awaiting_transfer"), f"sent nowhere: {got}"
    assert _guest(opts, "pay", token, **asked).json["data"] == got, "a double click gets the same"
    mine = PaymentAttempt.objects.get(invoice=bill, status="action_required")
    assert got["payment"]["transfer"] == mine.waiting_transfer(), f"and told where the details are: {got}"
    sandbox.fund(mine.customer.provider_ref, 2000)
    attempts.sync(mine)
    got = _guest(opts, "payment", token).json["data"]
    assert (got["status"], got["transfer"]["missing_amount"]) == ("awaiting_transfer", 3000), f"{got}"
    assert got["transfer"]["url"].startswith("https://") and set(got["transfer"]) == {
        "url", "waits_until", "missing_amount"}, f"their own has the details: {got}"
    assert (mine.customer.is_guest, theirs.customer.is_guest) == (True, False), "each has its own"
    assert [sandbox.payment(one.provider_ref).guest for one in (mine, theirs)] == [True, False], \
        "and the provider is told who is a guest"
    sandbox.fund(mine.customer.provider_ref, 3000)
    _look(mine)
    assert _guest(opts, "payment", token).json["data"]["status"] == "cleared", "then all of it is there"
    bt.assert_books(account)


@th.django_unit_test("pay link: 10 tries an hour for each link")
def test_tries(opts):
    w = bt.World(opts, "link-tries")
    bill = w.issued(w.account())
    (_, token), (_, other) = _link(bill), _link(bill)
    body = {"idempotency_key": bt.new_key(), "expected_revision": bt.fresh(bill).revision}
    codes = [_guest(opts, "pay", token, **body).status_code for _ in range(11)]
    assert codes == [400] * 10 + [429], f"this business has no provider, and the 11th try is stopped: {codes}"
    assert _guest(opts, "pay", other, **body).status_code == 400, "another link has its own count"
    for wrong in ({}, {"idempotency_key": bt.new_key()}, {"expected_revision": 1},
                  {**body, "amount": 5}, {**body, "method": "x"}, {**body, "return_url": bt.PAGE},
                  {**body, "embedded": True}):
        got = _guest(opts, "pay", other, **wrong)
        assert got.status_code == 400 and bt.answer(got)[1] != "not_supported", f"{wrong}: {got.json}"


@th.django_unit_test("pay link: its token is in no log and no incident, also when a request fails")
def test_never_logged(opts):
    from django.db.models import Q
    from mojo.apps.billing.models import Invoice
    from mojo.apps.incident.models import Event
    from mojo.apps.logit.models import Log
    w = bt.World(opts, "link-log")
    bill = w.issued(w.account())
    _, token = _link(bill)
    before = Event.objects.order_by("-pk").values_list("pk", flat=True).first() or 0
    Invoice.objects.filter(pk=bill.pk).update(template_version=99)      # there is no such page
    got = _guest(opts, "invoice", token)
    assert got.status_code == 500 and token not in str(got.response), f"a failure: {got.status_code}"
    _guest(opts, "pay", token)
    events = [str(row) for row in Event.objects.filter(pk__gt=before).values()]
    assert any("TemplateDoesNotExist" in row for row in events), "the failure is reported, or this proves nothing"
    assert not [row for row in events if token in row], "the token is in an incident"
    found = Log.objects.filter(Q(log__contains=token) | Q(payload__contains=token) | Q(path__contains=token))
    assert not found.exists(), f"the token is in the log: {list(found.values_list('path', 'kind'))[:3]}"
    assert Log.objects.filter(path="/api/billing/guest/invoice").exists(), "or this proves nothing"


@th.django_unit_test("pay link: staff make one and stop them all, within their own groups")
def test_staff(opts):
    from mojo.apps.billing.models import BillingEvent, GuestLink
    from mojo.apps.billing.services import links
    w = bt.World(opts, "link-staff")
    own, other = w.group(), w.group()
    bill, draft = w.issued(w.account(own)), w.draft(w.account(own))
    key, revision = bt.new_key(), bt.fresh(bill).revision
    made = [links.create(bill, key=key, expected_revision=revision, page=LINK_PAGE) for _ in range(2)]
    assert made[0][1] != made[1][1], "the first address cannot be shown again"
    assert all(links.find(url.split("#")[1]).can_pay for _, url in made), "both work"
    assert bt.refusal(links.create, bill, expected_revision=revision + 1, page=LINK_PAGE) == "record_changed", "old copy"
    assert bt.refusal(links.create, draft, page=LINK_PAGE) == "wrong_state", "a draft has no page"
    callers = {"another group's staff": w.signed_in(w.member(other, *bt.STAFF)),
               "another group's key": w.key(other, *bt.STAFF),
               "who may only look": w.signed_in(w.member(own, "view_billing"))}
    for who, caller in callers.items():
        for action in ("create_link", "revoke_links"):
            got = caller.post(f"invoice/{bill.pk}", {action: bt.action(bill)})
            assert got.status_code in (403, 404), f"{who} must not {action}: {got.status_code} {got.json}"
    for caller in (w.signed_in(w.member(own, "manage_billing")), w.key(own, "manage_billing")):
        got = caller.post(f"invoice/{bill.pk}", {"create_link": bt.action(bill)})
        assert bt.answer(got) == (400, "not_supported"), f"this server has no BASE_URL: {got.json}"
        got = caller.post(f"invoice/{draft.pk}", {"revoke_links": bt.action(draft)})
        assert bt.answer(got) == (409, "wrong_state"), f"a draft has no links: {got.json}"
    assert GuestLink.objects.filter(invoice=bill, revoked_at=None).count() == 2, "nobody changed anything"
    got = w.key(own, "manage_billing").post(f"invoice/{bill.pk}", {"revoke_links": bt.action(bill)})
    assert (got.status_code, got.json["data"]["revision"]) == (200, revision), f"the bill itself is the same: {got.json}"
    assert not GuestLink.objects.filter(invoice=bill, revoked_at=None).exists(), "every link stopped"
    kinds = sorted(BillingEvent.objects.filter(invoice=bill, kind__startswith="link.").values_list("kind", flat=True))
    assert kinds == ["link.created", "link.revoked"], f"one event for each request: {kinds}"


@th.django_unit_test("print: a customer gets a page for their own invoice only")
def test_print(opts):
    from mojo.apps.billing.models import GuestLink
    from mojo.apps.billing.services import invoices
    w = bt.World(opts, "link-print")
    group = w.group()
    bill, void, draft = w.issued(w.account(group)), w.issued(w.account(group)), w.draft(w.account(group))
    theirs = w.issued(w.account())
    invoices.void(void, "x")
    see = w.signed_in(w.member(group, "view_account_billing"))
    for who, caller, row, expected in (
            ("their own", see, bill, (400, "not_supported")),       # this server has no BASE_URL
            ("a group's key", w.key(group, "view_account_billing"), bill, (400, "not_supported")),
            ("another customer's", see, theirs, GONE), ("a draft", see, draft, GONE),
            ("a void one", see, void, (409, "wrong_state")),
            ("staff permissions", w.staff(), bill, GONE)):
        got = caller.post(f"my/print/{row.uuid}", {"idempotency_key": bt.new_key()})
        assert bt.answer(got) == expected, f"{who}: {got.status_code} {got.json}"
    got = see.post(f"my/print/{bill.uuid}", {"minutes": 9999})
    assert bt.answer(got) == (400, "invalid_field"), f"nothing about it can be chosen: {got.json}"
    nobody = bt.Caller(opts.client, "nope").post(f"my/print/{bill.uuid}", {})
    assert nobody.status_code in (401, 403), f"signed in only: {nobody.status_code}"
    assert not GuestLink.objects.filter(invoice__account__issuer=w.issuer).exists(), "a refusal leaves no link"
