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


@th.django_unit_test("pay page: reading the bill again by itself is said, so it is no new view")
def test_refresh(opts):
    waiting = {"status": "awaiting_transfer", "transfer": {"url": "https://pay.example.com", "missing_text": "$1.00"}}
    for name, shown, expected in (
            ("opened", _press(opts), [False]),
            ("opened while a transfer is awaited", _press(opts, payment=waiting), [False, True]),
            ("the bill changed when Pay was pressed", _press_pay(opts, 409, "record_changed"), [False, True])):
        assert shown["read"] == [{"refresh": True} if refresh else {} for refresh in expected], \
            f"{name}: {shown['read']}"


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
    details = {"url": "https://pay.example.com/details", "waits_until": "2027-01-15", "missing_amount": 123450,
               "missing_text": "$1,234.50"}
    waiting = {"status": "awaiting_transfer", "amount": 123450, "currency": "USD", "transfer": details}
    started = [200, {"status": True, "data": {"payment": waiting, "redirect_url": None}}]
    for ways, before, after in ((["card", "bank_debit"], ["pay"], None), ([], [], None),
                                (["card", "bank_transfer"], ["pay", "transfer"], ["pay"]),
                                (["bank_transfer"], ["transfer"], [])):
        bill = {"pay_with": ways, "balance_text": "$1,234.50"}
        shown = _press(opts, bill=bill)
        assert (shown["buttons"], shown["says"]) == (before, ""), f"{ways}: {shown}"
        if after is None:
            continue
        for name, buttons in (("pressed", ["transfer"]), ("the link opened again", [])):
            shown = _press(opts, *buttons, bill=bill, reply=started, payment=waiting)
            assert shown["says"] == "Waiting for your bank transfer. Still missing: $1,234.50. See the bank details", \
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


def _lines(count, title="Pro"):
    return [{"name": f"{title} {number}", "title": title, "note": f"number {number}", "amount_text": "$12.00"}
            for number in range(1, count + 1)]


LIST = {"count": 14, "lines": 15, "period": "1 February 2037 to 28 February 2037", "titles": ["Pro", "Zoo"]}


@th.django_unit_test("pay page: the list of what is on the bill opens over it, in pages, and Back closes it")
def test_list(opts):
    lines = _lines(12) + _lines(3, "Zoo")
    shown = _press(opts, bill={"list": LIST})
    assert shown["list"] is None and shown["asked"] == [], f"nothing is asked before it opens: {shown}"
    shown = _press(opts, "all", bill={"list": LIST}, lines=lines)
    assert shown["asked"] == [{"search": "", "title": "", "start": 0, "size": 10}], f"{shown['asked']}"
    rows = shown["list"].pop("rows")
    assert (len(rows), rows[0]) == (10, ["Pro 1number 1", "$12.00"]), f"{rows}"
    assert shown["list"] == {
        "title": "14 subscriptions", "about": "Invoice INV-1, 1 February 2037 to 28 February 2037",
        "plans": ["All plans", "Pro", "Zoo"], "says": "", "typed": "", "range": "1 to 10 of 15 lines",
        "buttons": ["next"]}, f"{shown['list']}"
    assert shown["focus"] == "list_title", "a screen reader starts at the top of the list"
    shown = _press(opts, "all", "next", bill={"list": {**LIST, "lines": 14}}, lines=lines[:14])
    assert (shown["list"]["range"], len(shown["list"]["rows"]), shown["list"]["buttons"]) == (
        "11 to 14 of 14", 4, ["previous"]), f"the last page: {shown['list']}"
    for presses, expected in ((["next next"], ("11 to 14 of 14", ["previous"])),
                              (["next", "previous previous"], ("1 to 10 of 14", ["next"]))):
        shown = _press(opts, "all", *presses, bill={"list": {**LIST, "lines": 14}}, lines=lines[:14])["list"]
        assert (shown["range"], shown["buttons"]) == expected, f"pressed twice is once: {shown}"
    shown = _press(opts, "all", "next", "bill_back", bill={"list": LIST}, lines=lines)
    assert shown["list"] is None and shown["focus"] == "all", f"Back shows the bill, where they were: {shown}"
    assert shown["buttons"] == ["pay"], f"and they can still pay: {shown}"


@th.django_unit_test("pay page: the list can be searched, says when nothing matches, and can be downloaded")
def test_list_search(opts):
    values = {"bill": {"list": LIST}, "lines": _lines(12) + _lines(3, "Zoo")}
    shown = _press(opts, "all", "next", {"search": " zoo "}, **values)
    assert [row[1] for row in shown["list"]["rows"]] == ["$12.00"] * 3, f"{shown['list']}"
    assert shown["asked"][-1] == {"search": "zoo", "title": "", "start": 0, "size": 10}, "from the first page again"
    shown = _press(opts, "all", {"plan": "Pro"}, {"search": "zoo"}, **values)
    assert (shown["list"]["rows"], shown["list"]["says"], shown["list"]["range"]) == (
        [], "Nothing matches. Clear the search", ""), f"{shown['list']}"
    shown = _press(opts, "all", {"plan": "Pro"}, {"search": "zoo"}, "again", **values)
    assert (len(shown["list"]["rows"]), shown["list"]["says"], shown["list"]["typed"]) == (10, "", ""), \
        f"all of them again: {shown['list']}"
    shown = _press(opts, "all", lost=1, **values)
    assert shown["list"]["says"] == "There was no answer. Check your connection and try again. Try again", \
        f"{shown['list']}"
    assert len(_press(opts, "all", "again", lost=1, **values)["list"]["rows"]) == 10, "and it does"
    shown = _press(opts, "all", {"search": "zoo"}, "download", **values)
    assert (shown["went"], shown["asked"][-1]) == (["INV-1.csv"], {"download_format": "csv"}), f"all, as a file: {shown}"
