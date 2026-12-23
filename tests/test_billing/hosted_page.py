"""The page behind every link: the same for everyone, and it loads nothing from elsewhere."""
import json
import re
import shutil
import subprocess
from pathlib import Path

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


def _press(opts, *buttons, **values):
    """What the customer sees after they press these."""
    node = shutil.which("node")
    assert node, "Node.js is required to run the page's script"
    got = subprocess.run([node, str(Path(__file__).with_suffix(".js")), json.dumps({"press": buttons, **values})],
                         input=_page(opts)[0], capture_output=True, text=True, timeout=20)
    assert got.returncode == 0, f"the page's script failed: {got.stderr}"
    return json.loads(got.stdout)


def _press_pay(opts, status, code, **values):
    """The same after Pay, when the server refuses with this."""
    refused = [status, {"status": False, "error": "It says why", "error_code": code}]
    return _press(opts, "pay", reply=refused, **values)


@th.django_unit_test("pay page: an earlier payment without a result is explained when Pay is pressed")
def test_in_progress(opts):
    shown = _press_pay(opts, 409, "payment_in_progress")
    assert (shown["says"], shown["buttons"]) == (
        "An earlier payment has no result yet. Wait a while before you try again.", ["pay"]), \
        f"the button came back without a word: {shown}"


@th.django_unit_test("pay page: the way back stays, also when the link stops working")
def test_back(opts):
    back = {"url": "https://shop.example.com/?group=1#/orders/27", "label": "Back to <Shop>"}
    for name, answer, gone, buttons in (
            ("another payment", (409, "payment_in_progress"), False, ["pay", "transfer"]),
            ("no link any more", (404, "not_found"), True, []),
            ("no answer", (500, "x"), True, ["pay", "transfer"])):
        shown = _press_pay(opts, *answer, gone=gone, bill={"back": back, "pay_with": ["card", "bank_transfer"]})
        assert (shown["back"], shown["buttons"]) == ([back["url"], back["label"]], buttons), f"{name}: {shown}"
    shown = _press_pay(opts, 404, "not_found", gone=True)
    assert (shown["back"], shown["says"]) == (None, "It says why"), f"nowhere to go was set: {shown}"


@th.django_unit_test("pay page: a button for each way to pay, and a bank transfer stays on the page")
def test_transfer(opts):
    details = {"url": "https://pay.example.com/details", "waits_until": "2027-01-15", "missing_amount": 123450}
    waiting = {"status": "awaiting_transfer", "amount": 123450, "currency": "USD", "transfer": details}
    started = [200, {"status": True, "data": {"payment": waiting, "redirect_url": None}}]
    for ways, before, after in ((["card", "bank_debit"], ["pay"], None), ([], [], None),
                                (["card", "bank_transfer"], ["pay", "transfer"], ["pay"]),
                                (["bank_transfer"], ["transfer"], [])):
        bill = {"pay_with": ways, "balance_text": "USD 1,234.50"}
        shown = _press(opts, bill=bill)
        assert (shown["buttons"], shown["says"]) == (before, ""), f"{ways}: {shown}"
        if after is None:
            continue
        for name, buttons in (("pressed", ["transfer"]), ("the link opened again", [])):
            shown = _press(opts, *buttons, bill=bill, reply=started, payment=waiting)
            assert shown["says"] == "Waiting for your bank transfer. Still missing: USD 1,234.50. See the bank details", \
                f"{ways}, {name}: {shown}"
            assert shown["link"] == [details["url"], "_blank"], f"the details open beside this page: {shown}"
            assert shown["buttons"] == after and shown["went"] == [], \
                f"{ways}, {name}: they can still pay in another way: {shown}"
    for status in ("canceled", "failed", "cleared", "waiting"):
        shown = _press(opts, bill=bill, payment={**waiting, "status": status, "transfer": None})
        assert (shown["says"], shown["buttons"]) == ("", ["transfer"]), f"opened after one that is {status}: {shown}"
    lost = [500, {}]
    sent = _press(opts, "transfer", "transfer", "pay", "transfer", bill=bill | {"pay_with": ["card", "bank_transfer"]},
                  reply=lost)["sent"]
    assert [one["transfer"] for one in sent] == [True, True, False, True], f"each button asks for its own way: {sent}"
    keys = [one["idempotency_key"] for one in sent]
    assert keys[0] == keys[1] and len(set(keys)) == 3, f"without an answer the same try is sent again: {keys}"
