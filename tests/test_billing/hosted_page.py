"""The page behind every link: the same for everyone, and it loads nothing from elsewhere."""
import re

from testit import helpers as th
from tests.test_billing import _helpers as bt


def _page(opts, **headers):
    got = opts.client.get("/api/billing/pay", headers={"Authorization": "", **headers})
    assert got.status_code == 200, f"the page: {got.status_code} {got.response}"
    return got.text, {name.lower(): value for name, value in opts.client.last_response.headers.items()}


@th.django_unit_test("pay page: its headers keep it private, unframed and to its own script")
def test_headers(opts):
    html, headers = _page(opts)
    for name, expected in (("referrer-policy", "no-referrer"), ("x-frame-options", "DENY"),
                           ("x-robots-tag", "noindex")):
        assert headers.get(name) == expected, f"{name} is {headers.get(name)}"
    assert "no-store" in headers.get("cache-control", ""), f"cache-control is {headers.get('cache-control')}"
    assert headers["content-type"].startswith("text/html"), f"{headers['content-type']}"
    rules = dict(rule.strip().split(" ", 1) for rule in headers["content-security-policy"].split(";"))
    nonce = re.search(r'<script nonce="([\w-]{20,})">', html).group(1)
    assert rules == {
        "default-src": "'none'", "script-src": f"'nonce-{nonce}'", "style-src": "'unsafe-inline'",
        "img-src": "https:", "connect-src": "'self'", "base-uri": "'none'", "form-action": "'none'",
        "frame-ancestors": "'none'"}, f"{rules}"


@th.django_unit_test("pay page: the same page for everyone, with nothing from elsewhere")
def test_nothing_private(opts):
    w = bt.World(opts, "page-same")
    person = w.signed_in(w.member(w.group(), "view_account_billing"))
    pages = [_page(opts)[0], _page(opts, **person.headers)[0]]
    nonces = [re.search(r'nonce="([^"]+)"', html).group(1) for html in pages]
    assert nonces[0] != nonces[1], "a new nonce every time"
    one, two = (html.replace(nonce, "") for html, nonce in zip(pages, nonces))
    assert one == two, "it differs between a guest and a signed-in customer"
    assert not re.findall(r"\b(?:src|href|action)\s*=|https?:|url\(|@import", one), "it loads something from elsewhere"
    assert '{"invoice": "/api/billing/guest/invoice"' in one, "it asks this server"
