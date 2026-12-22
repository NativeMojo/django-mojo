"""Pay by link over HTTP: from the link staff make to the receipt, with nobody signed in."""
from testit import helpers as th
from tests.test_billing import _helpers as bt

BASE = "https://pay.testit.example"
PAGE = f"{BASE}/api/billing/pay"


@th.django_unit_test("pay by link: staff link, page, payment, receipt, print and revoke")
def test_whole_way(opts):
    from mojo.apps.billing.models import IssuerProfile, PaymentAttempt
    w = bt.World(opts, "way")
    sandbox, group = w.provider(), w.group()
    IssuerProfile.objects.filter(pk=w.issuer.pk).update(return_origins=[])      # it needs no portal
    bill = w.issued(w.account(group, mode="test"), 12000)
    staff = w.key(group, "manage_billing")
    customer = w.signed_in(w.member(group, "view_account_billing", "pay_account_billing"))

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
        assert (shown["can_pay"], shown["balance_text"]) == (True, "USD 120.00"), f"{shown}"
        got = try_to_pay(url).json["data"]
        assert set(got) == {"redirect_url", "payment"} and set(got["payment"]) == {
            "status", "amount", "currency"}, f"no id of anything: {got}"
        assert (got["payment"]["status"], got["payment"]["amount"]) == ("waiting", 12000), f"{got}"
        attempt = PaymentAttempt.objects.get(invoice=bill)
        assert got["redirect_url"].endswith(attempt.provider_ref) and attempt.source == "guest", "the provider's page"
        assert guest("payment", url).json["data"]["status"] == "waiting", "coming back proves nothing"
        sandbox.complete(attempt.provider_ref, "succeeded")
        PaymentAttempt.objects.filter(pk=attempt.pk).update(checked_at=None)
        assert guest("payment", url).json["data"] == {
            "status": "cleared", "amount": 12000, "currency": "USD"}, "until the provider says so"
        shown = guest("invoice", url).json["data"]
        assert (shown["status"], shown["can_pay"]) == ("paid", False) and "Receipt" in shown["html"]["receipt"], \
            f"then there is a receipt: {shown['status']}"
        assert bt.answer(try_to_pay(url)) == (409, "wrong_state"), "and nothing more to pay"

        printed = customer.post(f"my/print/{bill.uuid}", {"idempotency_key": bt.new_key()}).json["data"]
        assert set(printed) == {"url", "expires_at"} and printed["expires_at"] < made.json["data"]["expires_at"], \
            f"a customer's own link is shorter: {printed}"
        assert guest("invoice", printed["url"]).json["data"]["html"] == shown["html"], "it shows the same pages"
        assert bt.answer(try_to_pay(printed["url"])) == (409, "wrong_state"), "and never pays"

        other = w.issued(bill.account)
        for back, expected in ((PAGE, 200), (f"{PAGE}/x", 400), (f"{BASE}/", 400)):
            sent = customer.post(f"my/pay/{other.uuid}", {"return_url": back, "idempotency_key": bt.new_key()})
            assert sent.status_code == expected, f"coming back to {back}: {sent.status_code} {sent.json}"

        assert staff.post(f"invoice/{bill.pk}", {"revoke_links": bt.action(bill)}).status_code == 200, "revoked"
        for link in (url, printed["url"]):
            assert bt.answer(guest("invoice", link)) == (404, "not_found"), "every link to it is dead"
    bt.assert_books(bill.account)
