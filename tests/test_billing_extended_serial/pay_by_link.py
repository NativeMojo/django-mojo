"""Pay by link over HTTP: from the link staff make to the receipt, with nobody signed in."""
from testit import helpers as th
from tests.test_billing import _helpers as bt

BASE = "https://pay.testit.example"
PAGE = f"{BASE}/api/billing/pay"


@th.django_unit_test("pay by link: staff link, page, payment, receipt, print and revoke")
def test_whole_way(opts):
    from mojo.apps.billing.models import InvoiceView, IssuerProfile, PaymentAttempt
    w = bt.World(opts, "way")
    sandbox, group = w.provider(), w.group()
    IssuerProfile.objects.filter(pk=w.issuer.pk).update(return_origins=[])      # it needs no portal
    bill = w.issued(w.account(group, mode="test"), 12000)
    staff = w.key(group, "manage_billing")
    person = w.member(group, "view_account_billing", "pay_account_billing")
    customer = w.signed_in(person)

    def guest(name, url, **body):
        return opts.client.post(f"/api/billing/guest/{name}", {"token": url.split("#")[1], **body},
                                headers={"Authorization": ""})

    def try_to_pay(url):
        return guest("pay", url, idempotency_key=bt.new_key(), expected_revision=bt.fresh(bill).revision)
    with th.server_settings(BASE_URL=BASE):
        made = staff.post(f"invoice/{bill.pk}", {"create_link": bt.action(bill)})
        assert made.status_code == 200 and set(made.json["data"]) == {"url", "expires_at"}, f"{made.json}"
        url = made.json["data"]["url"]
        assert url.startswith(f"{PAGE}#"), f"the link is to this server, with the token after the #: {url}"
        assert opts.client.get("/api/billing/pay", headers={"Authorization": ""}).status_code == 200, "the page"
        shown = guest("invoice", url).json["data"]
        assert (shown["can_pay"], shown["balance_text"]) == (True, "$120.00"), f"{shown}"
        got = try_to_pay(url).json["data"]
        assert set(got) == {"redirect_url", "payment"} and set(got["payment"]) == {
            "status", "amount", "currency", "method_text", "transfer"}, f"no id of anything: {got}"
        assert (got["payment"]["status"], got["payment"]["amount"]) == ("waiting", 12000), f"{got}"
        attempt = PaymentAttempt.objects.get(invoice=bill)
        assert got["redirect_url"].endswith(attempt.provider_ref) and attempt.source == "guest", "the provider's page"
        assert guest("payment", url).json["data"]["status"] == "waiting", "coming back proves nothing"
        sandbox.complete(attempt.provider_ref, "succeeded")
        PaymentAttempt.objects.filter(pk=attempt.pk).update(checked_at=None)
        assert guest("payment", url).json["data"] == {
            "status": "cleared", "amount": 12000, "currency": "USD", "method_text": "Visa ending 4242",
            "transfer": None}, "until the provider says so"
        shown = guest("invoice", url).json["data"]
        assert (shown["status"], shown["can_pay"]) == ("paid", False) and "Receipt" in shown["html"]["receipt"], \
            f"then there is a receipt: {shown['status']}"
        assert bt.answer(try_to_pay(url)) == (409, "wrong_state"), "and nothing more to pay"

        printed = customer.post(f"my/print/{bill.uuid}", {"idempotency_key": bt.new_key()}).json["data"]
        assert set(printed) == {"url", "expires_at"} and printed["expires_at"] < made.json["data"]["expires_at"], \
            f"a customer's own link is shorter: {printed}"
        assert guest("invoice", printed["url"]).json["data"]["html"] == shown["html"], "it shows the same pages"
        assert bt.answer(try_to_pay(printed["url"])) == (409, "wrong_state"), "and never pays"
        views = InvoiceView.objects.filter(invoice=bill).order_by("pk")
        assert [(view.way, view.user_id) for view in views] == [
            ("link", None), ("link", None), ("print", person.pk)], "staff see each look, and who printed it"

        other = w.issued(bill.account)
        for back, expected in ((PAGE, 200), (f"{PAGE}/x", 400), (f"{BASE}/", 400)):
            sent = customer.post(f"my/pay/{other.uuid}", {"return_url": back, "idempotency_key": bt.new_key()})
            assert sent.status_code == expected, f"coming back to {back}: {sent.status_code} {sent.json}"

        assert staff.post(f"invoice/{bill.pk}", {"revoke_links": bt.action(bill)}).status_code == 200, "revoked"
        for link in (url, printed["url"]):
            assert bt.answer(guest("invoice", link)) == (404, "not_found"), "every link to it is dead"
    bt.assert_books(bill.account)


@th.django_unit_test("pay by link: with email on, the server listens, and staff can send an invoice again")
def test_send(opts):
    from mojo.apps.aws.models import EmailDomain, Mailbox, SentMessage
    from mojo.apps.jobs.models import Job
    from mojo.apps.billing.models import BillingEvent, Notice
    from mojo.apps.billing.services import links, notices
    w = bt.World(opts, "way-mail", email="billing@way-mail.example.com", legal_name="Acme Ltd")
    EmailDomain.objects.filter(name="way-mail.example.com").delete()
    domain = EmailDomain.objects.create(name="way-mail.example.com", status="verified")
    Mailbox.objects.create(domain=domain, email=w.issuer.email)
    group, sent = w.group(), []
    bill, nowhere = w.issued(w.account(group)), w.issued(w.account(w.group(group), email=""))
    old = BillingEvent.objects.get(invoice=bill, kind="invoice.issued")
    assert old.sent_at, "it was issued while email was off, so it is not sent later"
    staff, value = w.key(group, "manage_billing"), bt.action(bill)

    def mailer(mailbox, **message):
        sent.append(message)
        return SentMessage.objects.create(
            mailbox=mailbox, to_addresses=[message["to"]], subject=message["subject"],
            body_text=message["body_text"], body_html=message["body_html"], status="sending", ses_message_id="1")
    with th.server_settings(BASE_URL=BASE, BILLING_EMAIL_ENABLED=True):
        got = staff.post(f"invoice/{nowhere.pk}", {"send": bt.action(nowhere)})
        assert bt.answer(got) == (400, "invalid_field"), f"nobody to send it to: {got.json}"
        for _ in range(2):
            got = staff.post(f"invoice/{bill.pk}", {"send": value})
            assert (got.status_code, got.json["data"]["id"]) == (200, bill.pk), f"the invoice: {got.json}"
        event = BillingEvent.objects.get(invoice=bill, kind="invoice.send_requested")
        assert event.sent_at is None, "it waits for its job"
        assert Job.objects.filter(func=f"{bt.JOBS}send_event", payload__event=event.pk).count() == 1, "one job"
        notices.on_event(event, mailer=mailer, page=PAGE)      # what the job does
        assert [message["to"] for message in sent] == ["ap@example.com"], f"to the account's address: {sent}"
        token = sent[0]["body_text"].split(f"{PAGE}#")[1].split()[0]
        assert links.find(token).invoice_id == bill.pk, "the link in it is to this bill"
        opened = opts.client.post("/api/billing/guest/invoice", {"token": token}, headers={"Authorization": ""})
        assert opened.status_code == 200 and bill.number in opened.json["data"]["html"]["invoice"], f"{opened.json}"
        row = staff.get("notice", invoice=bill.pk).json["data"]
        assert [(one["kind"], one["status"]) for one in row] == [("invoice", "sent")], f"staff see it: {row}"
    assert Notice.objects.filter(account__issuer=w.issuer).count() == 1, "one email in all"
