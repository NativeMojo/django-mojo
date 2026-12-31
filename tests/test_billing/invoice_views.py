"""Staff see who opened an invoice: every look, in each of the four ways, and nobody else does."""
import datetime

from objict import objict

from testit import helpers as th
from tests.test_billing import _helpers as bt

BROWSER = "Mozilla/5.0 (Test) Billing/1.0"
IP = "203.0.113.9"
# Longer than the column, so the database refuses it.
BAD_IP = "fe80::1%" + "a" * 60
SHOWN = {"id", "created", "invoice_id", "way", "user_id", "recipient", "ip", "user_agent", "actor_name",
         "actor"}


def _from(caller, ip=IP):
    """The same caller, from a known place."""
    caller.headers = {**caller.headers, "X-Real-IP": ip, "User-Agent": BROWSER}
    return caller


def _link(invoice, **values):
    from mojo.apps.billing.services import links
    link, url = links.make(bt.fresh(invoice), page=bt.PAGE, **values)
    return link, url.split("#")[1]


def _open(opts, token, ip=IP, **body):
    return opts.client.post("/api/billing/guest/invoice", {"token": token, **body},
                            headers={"Authorization": "", "X-Real-IP": ip, "User-Agent": BROWSER})


def _asks(user):
    """The request of a signed-in person, for a call in this process."""
    return objict(user=user, acting_user=None, ip=IP, user_agent=BROWSER)


def _views(invoice):
    from mojo.apps.billing.models import InvoiceView
    return list(InvoiceView.objects.filter(invoice=invoice).order_by("pk"))


def _ways(invoice):
    return [view.way for view in _views(invoice)]


@th.django_unit_test("invoice views: each way of opening one is kept, with who, when and from where")
def test_four_ways(opts):
    w = bt.World(opts, "view-ways")
    group = w.group()
    bill = w.issued(w.account(group, email="ap@example.com"))
    person = w.member(group, "view_account_billing")
    clerk = w.user("view_billing")
    assert _from(w.signed_in(person)).get(f"my/invoice/{bill.uuid}").status_code == 200, "the customer"
    tokens = [_link(bill, **values)[1] for values in (
        {"recipient": "ap@example.com"}, {}, {"can_pay": False, "minutes": 15, "request": _asks(person)},
        {"can_pay": False, "minutes": 15})]
    for token in tokens:
        got = _open(opts, token)
        assert got.status_code == 200 and bill.number in got.json["data"]["html"]["invoice"], f"{got.json}"
        assert token not in str(_views(bill)[-1].__dict__), "the token is never kept"
    assert _from(w.signed_in(clerk)).get(f"invoice/{bill.pk}").status_code == 200, "staff"
    assert _from(w.key(group, "view_billing")).get(f"invoice/{bill.pk}").status_code == 200, "an integration"

    rows = w.staff("view_billing").get("invoice_view", invoice=bill.pk, sort="id").json["data"]
    key = rows[-1]["actor_name"]
    assert [(row["way"], row["actor_name"], row["user_id"], row["recipient"]) for row in rows] == [
        ("customer", person.display_name, person.pk, ""),
        ("link", "ap@example.com", None, "ap@example.com"), ("link", None, None, ""),
        ("print", person.display_name, person.pk, ""), ("print", None, None, ""),
        ("staff", clerk.display_name, clerk.pk, ""), ("staff", key, None, "")], f"{rows}"
    assert key.startswith("API key "), f"a key is named as in the history: {key}"
    assert rows[1]["actor"] == {} and rows[-1]["actor"]["api_key_id"], f"and how they signed in: {rows}"
    for row in rows:
        assert set(row) == SHOWN, f"only these: {set(row) ^ SHOWN}"
        assert (row["ip"], row["user_agent"], row["invoice_id"]) == (IP, BROWSER, bill.pk), f"{row}"
        assert row["created"], "and when"


@th.django_unit_test("invoice views: a key that is linked to a person can be told from that person")
def test_linked_key(opts):
    w = bt.World(opts, "view-key")
    group = w.group()
    bill, person = w.issued(w.account(group)), w.member(group, "view_billing")
    for caller in (w.signed_in(person), w.key(group, "view_billing", user=person)):
        assert caller.get(f"invoice/{bill.pk}").status_code == 200, "both see it"
    key, session = w.staff("view_billing").get("invoice_view", invoice=bill.pk).json["data"]
    assert key["actor_name"] == session["actor_name"] == person.display_name, f"named alike: {key} {session}"
    assert key["actor"].get("api_key_id") and not session["actor"].get("api_key_id"), \
        f"but only one of them was a key: {key} {session}"


@th.django_unit_test("invoice views: every look is a row, unless an open page only reads it again")
def test_every_look(opts):
    from mojo.apps.billing.models import InvoiceView
    from mojo.helpers import dates
    w = bt.World(opts, "view-every")
    group = w.group()
    bill, other = w.issued(w.account(group)), w.issued(w.account(group))
    see = w.signed_in(w.member(group, "view_account_billing"))
    colleague = w.signed_in(w.member(group, "view_account_billing"))
    office, key = w.staff("view_billing"), w.key(group, "view_billing")
    (_, one), (_, two) = _link(bill), _link(bill)
    looks = {
        "a customer": lambda **said: see.get(f"my/invoice/{bill.uuid}", **said),
        "their colleague": lambda **said: colleague.get(f"my/invoice/{bill.uuid}", **said),
        "staff": lambda **said: office.get(f"invoice/{bill.pk}", **said),
        "a key": lambda **said: key.get(f"invoice/{bill.pk}", **said),
        "a link": lambda **said: _open(opts, one, **said), "another link": lambda **said: _open(opts, two, **said)}
    count = 0
    for who, look in looks.items():
        # Nobody has seen it yet, whatever the page says, so the first one always counts.
        for said, more in (({"refresh": True}, 1), ({}, 1), ({}, 1), ({"refresh": True}, 0), ({"refresh": False}, 1)):
            assert look(**said).status_code == 200, f"{who} {said}: they see the invoice either way"
            count += more
            assert len(_views(bill)) == count, f"{who} {said}: {len(_views(bill))} rows, not {count}"
    see.get(f"my/invoice/{other.uuid}", refresh=1)
    assert len(_views(other)) == 1, "another invoice is another look"
    seen = InvoiceView.objects.filter(invoice=bill)
    seen.update(created=dates.utcnow() - datetime.timedelta(hours=23))
    for who, look in looks.items():
        look(refresh=True)
        assert len(_views(bill)) == count, f"{who}: a page that stays open all day is one look"
    seen.update(created=dates.utcnow() - datetime.timedelta(hours=25))
    for who, look in looks.items():
        look(refresh=True)
        count += 1
        assert len(_views(bill)) == count, f"{who}: a page left open until the next day is a new look"
    got = _open(opts, one, refresh="yes")
    assert bt.answer(got) == (400, "invalid_field"), f"it is true or false: {got.json}"


@th.django_unit_test("invoice views: lists, searches, changes and refusals are no view")
def test_not_a_view(opts):
    from mojo.apps.billing.models import GuestLink, Invoice
    from mojo.apps.billing.services import invoices, links
    from mojo.helpers import dates
    w = bt.World(opts, "view-not")
    group = w.group()
    account = w.account(group, email="ap@example.com")
    bill, void, draft = w.issued(account), w.issued(account), w.draft(account)
    theirs = w.issued(w.account())
    office = w.staff("view_billing", "manage_billing")
    see = w.signed_in(w.member(group, "view_account_billing"))
    outsider = w.key(w.group(), "view_billing")
    for got, expected in (
            (office.get("invoice", search=bill.number), 200), (office.get("invoice", account=account.pk), 200),
            (office.get("invoice", download_format="csv"), 200), (office.get(f"invoice_lines/{bill.pk}"), 200),
            (office.post(f"invoice/{draft.pk}", {"internal_notes": "x", "expected_revision": draft.revision}), 200),
            (office.post(f"invoice/{bill.pk}", {"use_credit": bt.action(bill)}), 422),
            (office.post(f"invoice/{draft.pk}", {"calculate_tax": True}), 200),
            (see.get("my/invoices"), 200), (see.get(f"my/invoice_lines/{bill.uuid}"), 200),
            (see.get(f"my/invoice/{theirs.uuid}"), 404), (see.get(f"my/invoice/{draft.uuid}"), 404),
            (see.get(f"invoice/{bill.pk}"), 403), (outsider.get(f"invoice/{bill.pk}"), 403),
            (bt.Caller(opts.client, "nope").get(f"invoice/{bill.pk}"), 401)):
        assert got.status_code == expected, f"{got.status_code} instead of {expected}: {got.json}"
    found = office.get("invoice", id=bill.pk).json["data"]
    assert [row["number"] for row in found] == [bill.number], f"a page that only needs its number: {found}"
    dead = {name: _link(row, **values) for name, row, values in (
        ("expired", bill, {}), ("stopped", bill, {}), ("to a former address", bill, {"recipient": "old@example.com"}),
        ("to a void invoice", void, {}))}
    GuestLink.objects.filter(pk=dead["expired"][0].pk).update(expires_at=dates.utcnow())
    GuestLink.objects.filter(pk=dead["stopped"][0].pk).update(revoked_at=dates.utcnow())
    invoices.void(void, "x")
    for name, token in [*((name, token) for name, (_, token) in dead.items()), ("made up", "x" * 43)]:
        assert bt.answer(_open(opts, token)) == (404, "not_found"), f"a link that is {name}"
    _, token = _link(bill)
    for name in ("lines", "payment"):
        opts.client.post(f"/api/billing/guest/{name}", {"token": token}, headers={"Authorization": ""})
    assert links.create(bill, page=bt.PAGE)[0].pk, "making a link"
    seen = {row.pk: _ways(row) for row in Invoice.objects.filter(account__issuer=w.issuer) if _views(row)}
    assert not seen, f"nobody opened an invoice here: {seen}"


@th.django_unit_test("invoice views: when one cannot be saved the invoice is still shown, and can be paid")
def test_failure(opts):
    from django.db import transaction
    from mojo.apps.billing.models import BillingAccount
    from mojo.apps.billing.services import views
    w = bt.World(opts, "view-fail")
    group = w.group()
    w.provider()
    account = w.account(group)
    bill = w.issued(account)
    _, token = _link(bill)
    clerk = w.staff("view_billing")
    see = w.signed_in(w.member(group, "view_account_billing"))
    for who, got in (("staff", _from(clerk, BAD_IP).get(f"invoice/{bill.pk}")),
                     ("a customer", _from(see, BAD_IP).get(f"my/invoice/{bill.uuid}")),
                     ("a guest", _open(opts, token, BAD_IP))):
        data = got.json["data"]
        assert got.status_code == 200 and data["number"] == bill.number, f"{who} is kept out: {got.json}"
    assert not _views(bill), f"nothing could be saved: {_views(bill)}"
    # In a project's own transaction, what it did before and after stays.
    with transaction.atomic():
        BillingAccount.objects.filter(pk=account.pk).update(name="Before")
        for bad in (objict(user=None, ip=BAD_IP, user_agent=""), None):
            assert views.record(bill, bad) is None, "it never raises"
        assert views.record(bill, _asks(None), way="fax") is None, "also when the way is wrong"
        BillingAccount.objects.filter(pk=account.pk).update(email="after@example.com")
    stored = bt.fresh(account)
    assert (stored.name, stored.email) == ("Before", "after@example.com"), "the project's transaction was lost"
    assert not _views(bill), f"and none of it was kept: {_views(bill)}"


@th.django_unit_test("invoice views: a project with its own page for a bill keeps one with a single call")
def test_own_page(opts):
    from mojo.apps.billing.services import links, views
    w = bt.World(opts, "view-own")
    bill, person = w.issued(w.account()), w.user()
    views.record(bill, _asks(person))
    views.record(bill, _asks(person), way="staff")
    views.record(bill, _asks(person), refresh=True)
    assert [(view.way, view.user_id, view.done_by()) for view in _views(bill)] == [
        ("customer", person.pk, person.display_name), ("staff", person.pk, person.display_name)], \
        f"{[view.__dict__ for view in _views(bill)]}"
    views.record(bill, objict(_asks(person), user_agent="x" * 5000))
    assert len(_views(bill)[-1].user_agent) == 500, "a long browser text is cut, not lost"
    link, _ = links.create(bill, page=bt.PAGE, request=_asks(person))
    assert link.user_id == person.pk, f"the link says who made it: {link.__dict__}"
    views.record(bill, _asks(None), link=link)
    view = _views(bill)[-1]
    assert (view.way, view.user_id, view.done_by()) == ("link", None, None), \
        f"who made a pay link is not who opened it: {view.__dict__}"
    person.display_name = ""
    person.save()
    assert _views(bill)[0].done_by() is None, "an erased person has no name here either"


@th.django_unit_test("invoice views: only who may see billing reads them, for their own accounts, and nobody writes")
def test_who_reads(opts):
    from mojo.apps.billing.models import GuestLink
    w = bt.World(opts, "view-who")
    top = w.group()
    group, elsewhere = w.group(top), w.group()
    bill, theirs = w.issued(w.account(group)), w.issued(w.account(elsewhere))
    personal = w.issued(w.account(user=w.user()))
    link, token = _link(bill)
    for row in (bill, theirs, personal):
        w.staff("view_billing").get(f"invoice/{row.pk}")
    _open(opts, token)
    first = _views(bill)[0]
    for who, caller, seen in (
            ("a member with view_billing", w.signed_in(w.member(group, "view_billing")), 2),
            ("one of the group above", w.signed_in(w.member(top, "manage_billing")), 2),
            ("the group's key", w.key(group, "view_billing"), 2),
            ("global staff", w.staff("view_billing"), 2),
            ("another group's key", w.key(elsewhere, "view_billing", "manage_billing"), 0),
            ("the group below", w.key(w.group(group), "view_billing"), 0)):
        got = caller.get("invoice_view", invoice=bill.pk)
        assert (got.status_code, got.json["count"]) == (200, seen), f"{who}: {got.status_code} {got.json}"
        assert {row["invoice_id"] for row in got.json["data"]} <= {bill.pk}, f"{who}: the filter is ignored"
        one = caller.get(f"invoice_view/{first.pk}").status_code
        assert one == 200 if seen else one in (403, 404), f"{who} reading one: {one}"
        if who != "global staff":
            reach = {row["invoice_id"] for row in caller.get("invoice_view", size=100).json["data"]}
            assert reach == ({bill.pk} if seen else reach & {theirs.pk}), f"{who} sees views of {reach}"
    customer = w.signed_in(w.member(group, "view_account_billing", "pay_account_billing"))
    for who, caller in (("the customer", customer), ("staff who only record payments", w.staff("record_payments")),
                        ("staff without billing", w.staff("users")), ("nobody", bt.Caller(opts.client, "nope"))):
        for path in ("invoice_view", f"invoice_view/{first.pk}"):
            got = caller.get(path, invoice=bill.pk)
            assert got.status_code in (401, 403), f"{who} reads {path}: {got.status_code} {got.json}"
    boss = w.staff(*bt.STAFF, "configure_billing")
    for path in ("invoice_view", f"invoice_view/{first.pk}"):
        got = boss.post(path, {"invoice": bill.pk, "way": "customer", "ip": "x"})
        assert got.status_code in (403, 404, 405), f"nobody writes {path}: {got.status_code}"
    assert boss.delete(f"invoice_view/{first.pk}").status_code in (403, 404, 405), "and nobody deletes one"
    assert (bt.fresh(first).way, len(_views(bill))) == ("staff", 2), "nothing changed"
    stored = GuestLink.objects.get(pk=link.pk).token_hash
    for name, value in (("link", link.pk), ("link__token_hash", stored), ("link__token_hash__startswith", "0"),
                        ("actor__user_id", 1)):
        rows = boss.get("invoice_view", invoice=bill.pk, **{name: value})
        assert rows.status_code != 200 or rows.json["count"] == 2, f"{name} can be used to look for a link: {rows.json}"


@th.django_unit_test("invoice views: customers are told nothing of them, and an invoice costs one more query")
def test_not_in_answers(opts):
    from django.db import connection
    from django.test import Client
    from django.test.utils import CaptureQueriesContext
    w = bt.World(opts, "view-hidden")
    group = w.group()
    bill = w.issued(w.account(group))
    person = w.member(group, "view_account_billing")
    see, clerk = w.signed_in(person), w.staff("view_billing")
    _, token = _link(bill)

    def answers():
        return [see.get(f"my/invoice/{bill.uuid}").json["data"], see.get("my/invoices").json["data"],
                see.get("my/overview", account=bill.account.uuid).json["data"], _open(opts, token).json["data"],
                clerk.get(f"invoice/{bill.pk}").json["data"],
                clerk.get("invoice", account=bill.account_id).json["data"]]
    before = answers()
    for _ in range(3):
        assert answers() == before, "an answer changed because someone looked"
    client = Client(HTTP_AUTHORIZATION=clerk.headers["Authorization"])

    def queries(path):
        client.get(f"/api/billing/{path}")          # the first request also fills caches
        connection.queries_log.clear()              # a full log (9000 queries) captures nothing
        with CaptureQueriesContext(connection) as found:
            assert client.get(f"/api/billing/{path}").status_code == 200, path
        return [query["sql"] for query in found]
    few = queries(f"invoice/{bill.pk}")
    about = [sql for sql in few if "billing_invoiceview" in sql]
    assert len(about) == 1 and about[0].startswith("INSERT"), f"one row, and nothing is looked up: {about}"
    for _ in range(20):
        client.get(f"/api/billing/invoice/{bill.pk}")
    assert len(queries(f"invoice/{bill.pk}")) == len(few), "it costs more after many views"
    listed = queries(f"invoice?account={bill.account_id}")
    assert listed and not [sql for sql in listed if "billing_invoiceview" in sql], f"a list has none: {listed}"
