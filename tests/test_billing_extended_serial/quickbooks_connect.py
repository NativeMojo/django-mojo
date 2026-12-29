"""Staff begin at our page, sign in at QuickBooks and come back. BASE_URL says where to."""
from urllib.parse import parse_qs, urlsplit

from testit import helpers as th
from tests.test_billing import _helpers as bt

BASE = "https://bills.example.com"
PAGE = "https://shop.example.com/books"


@th.django_unit_test("quickbooks: over REST, from the page and back to it")
def test_connect(opts):
    from mojo.apps.billing.models import IssuerProfile
    w = bt.World(opts, "qbc")
    IssuerProfile.objects.filter(pk=w.issuer.pk).update(return_origins=["https://shop.example.com"])
    boss = w.staff("configure_billing")
    made = boss.post("accounting", {"issuer": w.issuer.slug, "kind": "quickbooks", "mode": "test",
                                    "starts_on": "2026-12-01"})
    path = f"accounting/{made.json['data']['id']}"
    with th.server_settings(BASE_URL=BASE):
        got = boss.post(path, {"connect": {"return_url": PAGE}})
        assert got.status_code == 200, f"the address to sign in at: {got.status_code} {got.json}"
        data = got.json["data"]
        assert set(data) == {"url", "expires_at"} and data["expires_at"], f"{data}"
        query = parse_qs(urlsplit(data["url"]).query)
        assert query["redirect_uri"] == [f"{BASE}/api/billing/accounting/callback"], f"{query}"
        for url in ("https://elsewhere.example.com/", None):
            assert bt.answer(boss.post(path, {"connect": {"return_url": url}})) == (400, "invalid_field"), \
                f"{url} is not a page of the issuer"
        back = opts.client.get("/api/billing/accounting/callback", allow_redirects=False,
                               params={"state": query["state"][0], "error": "access_denied"})
        where = {name.lower(): value for name, value in opts.client.last_response.headers.items()}["location"]
        assert (back.status_code, where) == (302, f"{PAGE}?accounting=declined"), f"{back.status_code} {where}"
    row = boss.get(path).json["data"]
    assert (row["revision"], row["is_connected"]) == (made.json["data"]["revision"], False), "nothing was saved"
