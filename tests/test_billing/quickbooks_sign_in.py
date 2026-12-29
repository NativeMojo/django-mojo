"""Signing in at QuickBooks, and staying signed in. Intuit is a stand-in."""
import datetime
import time
from urllib.parse import parse_qs, urlsplit

from objict import objict
from testit import helpers as th
from tests.test_billing import _helpers as bt
from tests.test_billing._quickbooks_stand_in import CALLBACK, POSTS_TO, Office, StandIn, run_out

BACK = "https://shop.example.com/books?tab=1"


def _new(w, **fields):
    """A connection that nobody signed in for yet."""
    from datetime import date
    from mojo.apps.billing.models import AccountingConnection, IssuerProfile
    IssuerProfile.objects.filter(pk=w.issuer.pk).update(return_origins=["https://shop.example.com"])
    w.issuer.refresh_from_db()
    return AccountingConnection.objects.create(**{
        "issuer": w.issuer, "kind": "quickbooks", "mode": "test", "starts_on": date(2020, 1, 1),
        "is_active": False, **fields})


def _start(row, user=None):
    """The state of a new sign-in."""
    from mojo.apps.billing.services.accounting import quickbooks_sign_in
    row = bt.fresh(row)
    made = quickbooks_sign_in.start(row, BACK, request=user and objict(user=user), redirect_uri=CALLBACK)
    return parse_qs(urlsplit(made["url"]).query)["state"][0]


def _finish(row, qbo, **values):
    """Sign in, and what the page they come back to is told."""
    from mojo.apps.billing.services.accounting import quickbooks_sign_in
    found = {"state": _start(row), "code": qbo.code, "company_ref": qbo.company_ref, **values}
    url = quickbooks_sign_in.finish(**found, transport=qbo)
    assert url.startswith(f"{BACK}&accounting="), f"back to the page they came from: {url}"
    return url.split("accounting=")[1]


def _tokens(row):
    row = bt.fresh(row)
    return row.get_secret("access_token"), row.get_secret("refresh_token")


@th.django_unit_test("quickbooks sign-in: the address says which app, what for, and where to come back")
def test_start(opts):
    from mojo.apps.billing.services.accounting import quickbooks_sign_in
    w = bt.World(opts, "qbs-start")
    row = _new(w)
    made = quickbooks_sign_in.start(row, BACK, redirect_uri=CALLBACK)
    query = {name: value[0] for name, value in parse_qs(urlsplit(made["url"]).query).items()}
    state = query.pop("state")
    assert made["url"].startswith("https://appcenter.intuit.com/connect/oauth2?"), f"{made['url']}"
    assert query == {"client_id": "test-client", "response_type": "code", "redirect_uri": CALLBACK,
                     "scope": "com.intuit.quickbooks.accounting"}, f"{query}"
    assert len(state) >= 43 and _start(row) != state, "the state cannot be guessed, and is another each time"
    assert "secret" not in made["url"], "the secret stays here"

    def refused(row, url=BACK, redirect_uri=CALLBACK):
        return bt.refusal(quickbooks_sign_in.start, row, url, redirect_uri=redirect_uri)
    assert refused(row, "https://elsewhere.example.com/") == "invalid_field", "only back to the issuer's own pages"
    assert refused(row, None) == "invalid_field", "it must be said"
    assert refused(row, redirect_uri=None) == "not_supported", "this server has no BASE_URL"
    assert refused(w.books().row) == "not_supported", "nobody signs in to the fake"
    row.mode = "live"
    assert refused(row) == "not_supported", "live waits"


@th.django_unit_test("quickbooks sign-in: it keeps the company and its tokens, and starts switched off")
def test_finish(opts):
    from mojo.apps.billing.models import BillingEvent
    from mojo.apps.billing.services.accounting import quickbooks_sign_in
    w, qbo = bt.World(opts, "qbs-finish"), StandIn()
    row, boss = _new(w), w.user("configure_billing")
    state = _start(row, boss)
    url = quickbooks_sign_in.finish(state, qbo.code, qbo.company_ref, transport=qbo)
    assert url == f"{BACK}&accounting=connected", f"{url}"
    stored = bt.fresh(row)
    assert (stored.company_ref, stored.company_name, stored.is_active, stored.revision) == (
        qbo.company_ref, "Sandbox Company", False, 2), f"{stored.__dict__}"
    assert _tokens(row) == (qbo.access, qbo.refresh) and stored.is_connected(), "both tokens are kept"
    assert 3500 < stored.get_secret("expires_at") - time.time() <= 3600, "and until when"
    event = BillingEvent.objects.get(kind="accounting.connected", issuer=w.issuer)
    assert (event.user_id, event.data) == (boss.pk, {
        "accounting": row.pk, "company_ref": qbo.company_ref, "company_name": "Sandbox Company"}), \
        f"it says who began it: {event.data}"
    assert bt.refusal(quickbooks_sign_in.finish, state, qbo.code, qbo.company_ref, transport=qbo) == "not_found", \
        "a state works once"
    for unknown in ("x", "", None, ["x"]):
        assert bt.refusal(quickbooks_sign_in.finish, unknown, "c", qbo.company_ref, transport=qbo) == "not_found", \
            f"{unknown!r} is no state"


@th.django_unit_test("quickbooks sign-in: whatever goes wrong there, nothing is saved")
def test_finish_without_success(opts):
    w = bt.World(opts, "qbs-wrong")
    row = _new(w)
    before = bt.fresh(row).__dict__
    for why, expected, values, plan in (
            ("they said no", "declined", {"code": None}, None),
            ("a code that is no good", "failed", {"code": "other"}, None),
            ("no company", "failed", {"company_ref": None}, None),
            ("a company that is a path", "failed", {"company_ref": "1/../2"}, None),
            ("another company than the tokens are for", "failed", {"company_ref": "9130000000000001"}, None),
            ("no answer about the tokens", "failed", {}, "token"),
            ("no answer about the company", "failed", {}, "query CompanyInfo")):
        qbo = StandIn()
        if plan:
            qbo.lose(plan)
        assert _finish(row, qbo, **values) == expected, f"{why} must be {expected}"
    assert _finish(row, StandIn(country="CA")) == "not_supported", "a company in another country has other taxes"
    after = bt.fresh(row).__dict__
    assert {**after, "_state": 0} == {**before, "_state": 0}, f"nothing was saved: {after}"


@th.django_unit_test("quickbooks sign-in: the same company again only changes its tokens")
def test_same_company(opts):
    office = Office(opts, "qbs-again")
    office.w.provider()
    office.w.issued(office.account())
    office.run()
    office.qbo.turn()               # somebody ended the first sign-in there
    assert _finish(office.row, office.qbo) == "connected", "it is the same company"
    row = bt.fresh(office.row)
    assert (row.posts_to, row.is_active) == (POSTS_TO, True), "what was chosen stays"
    assert _tokens(row) == (office.qbo.access, office.qbo.refresh), "with the new tokens"
    office.w.issued(office.account("Second"))
    office.run()
    assert office.states() == ["sent", "sent"] and len(office.qbo.made("Customer")) == 2, "and it goes on"


@th.django_unit_test("quickbooks sign-in: another company, only while nothing was sent to the first")
def test_other_company(opts):
    from mojo.apps.billing.models import AccountingCustomer
    office, other = Office(opts, "qbs-other"), StandIn()
    w, row = office.w, office.row
    w.provider()
    account = office.account()
    AccountingCustomer.objects.create(connection=row, account=account, remote_ref="77")
    assert _finish(row, other) == "connected", "nothing was sent yet"
    row = bt.fresh(row)
    assert (row.company_ref, row.posts_to, row.is_active) == (other.company_ref, {}, False), \
        "its accounts are chosen again"
    assert not AccountingCustomer.objects.filter(connection=row).exists(), "and its customers are others"
    office.qbo, office.row = other, row
    row.posts_to, row.is_active = dict(POSTS_TO), True
    row.save()
    w.issued(account)
    other.lose("create Invoice")
    office.run()
    third = StandIn()
    assert (office.states(), _finish(row, third)) == (["unknown"], "other_company"), "it may have arrived"
    office.later()
    office.run()
    assert office.states() == ["sent"], f"{list(office.links().values_list('error', flat=True))}"
    before = _tokens(row)
    assert _finish(row, StandIn()) == "other_company", "now the first company has a record of ours"
    assert (bt.fresh(row).company_ref, _tokens(row)) == (other.company_ref, before), "and stays"
    mine, other.code = _new(bt.World(opts, "qbs-second")), "code-2"
    assert _finish(mine, other) == "other_company", "two businesses never post to one company"
    assert not bt.fresh(mine).is_connected(), "and nothing of it is kept"


@th.django_unit_test("quickbooks sign-in: a new access token is asked for in time, and both tokens are kept")
def test_refresh(opts):
    from mojo.apps.billing.services.accounting import quickbooks_sign_in
    office = Office(opts, "qbs-fresh")
    qbo, row = office.qbo, office.row
    quickbooks_sign_in.fresh(bt.fresh(row), qbo)
    assert qbo.calls == [], "one that still lasts is used"
    first, revision = _tokens(row), bt.fresh(row).revision
    run_out(row)
    copies = [bt.fresh(row) for _ in range(3)]
    found = bt.at_once(3, lambda i: quickbooks_sign_in.fresh(copies[i], qbo).get_secret("access_token"))
    assert qbo.names("token") == ["token refresh_token"], f"three jobs, one refresh: {qbo.names('token')}"
    assert set(found) == {qbo.access} and _tokens(row) == (qbo.access, qbo.refresh) != first, "all have the new one"
    assert bt.fresh(row).revision == revision, "no page has to load again for that"
    run_out(row)
    office.w.issued(office.account())
    office.run()
    assert office.states() == ["sent"] and len(qbo.names("token")) == 2, "a run asks by itself"


@th.django_unit_test("quickbooks sign-in: only Intuit's no ends a sign-in, and no document is marked for it")
def test_refresh_without_success(opts):
    office = Office(opts, "qbs-ended")
    qbo, row = office.qbo, office.row
    office.w.issued(office.account())
    run_out(row)
    before = _tokens(row)
    for status, body in ((401, '{"error": "invalid_client"}'), (500, ""), (429, ""), (200, "{}")):
        qbo.fail(status, "token", body)
        assert office.run() is None and _tokens(row) == before, f"status {status} says nothing about the token"
    qbo.lose("token", arrived=False)
    office.run()
    assert _tokens(row) == before, "nor does no answer"
    qbo.turn()
    assert office.run() is None and not bt.fresh(row).is_connected(), "the token was no good, so nobody is signed in"
    calls = len(qbo.calls)
    assert office.run() == "Connect QuickBooks", "from now on staff are told"
    assert len(qbo.calls) == calls and not office.links().exists(), "nothing was asked, and nothing marked"


@th.django_unit_test("quickbooks sign-in: an edit from before a refresh keeps the new tokens")
def test_edit_keeps_tokens(opts):
    from datetime import date
    from mojo.apps.billing.services.accounting import quickbooks_sign_in
    office = Office(opts, "qbs-edit")
    before = bt.fresh(office.row)
    assert before.get_secret("access_token") == "access-1", "the older copy has the older token"
    quickbooks_sign_in.fresh(run_out(office.row), office.qbo)
    before.starts_on = date(2026, 1, 1)
    before.set_expected_revision(before.revision)
    before.atomic_save()
    stored = bt.fresh(office.row)
    assert (stored.starts_on, _tokens(stored)) == (date(2026, 1, 1), (office.qbo.access, office.qbo.refresh)), \
        "the day changed and the tokens did not go back"


@th.django_unit_test("quickbooks sign-in: a run ends when the connection moved to another company")
def test_company_moved(opts):
    from mojo.apps.billing.services.accounting import queue
    office = Office(opts, "qbs-moved")
    office.w.issued(office.account())
    run_out(office.row)
    connector = office.connector()
    type(office.row).objects.filter(pk=office.row.pk).update(company_ref="9130000000000002")
    queue.run(office.row, connector=connector)
    assert not office.qbo.names("create") and not office.links().exists(), "nothing goes to the wrong one"


@th.django_unit_test("quickbooks sign-in: over REST, who may connect and what they see")
def test_rest(opts):
    w = bt.World(opts, "qbs-rest")
    boss, group = w.staff("configure_billing"), w.group()
    _new(w).delete()
    made = boss.post("accounting", {"issuer": w.issuer.slug, "kind": "quickbooks", "mode": "test",
                                    "starts_on": "2026-12-01"})
    data = made.json["data"]
    assert (data["is_active"], data["is_connected"], data["missing"], data["posts_to"], data["company_name"]) == (
        False, False, ["Connect QuickBooks"], {}, ""), f"a new one is off, and says what to do: {data}"
    path = f"accounting/{data['id']}"
    connect = {"connect": {"return_url": BACK}}
    for who, caller, code in (
            ("office staff", w.staff(), 403), ("an old login", w.staff("configure_billing", age=1000), 440),
            ("a member", w.signed_in(w.member(group, "configure_billing")), 403),
            ("a group's key", w.key(group, "configure_billing"), 403)):
        assert caller.post(path, connect).status_code == code, f"{who} must get {code}"
        if code == 403:
            got = caller.get("accounting/choices", connection=data["id"])
            assert got.status_code == 403, f"{who} must not see the choices: {got.status_code}"
    assert bt.answer(boss.post(path, connect)) == (400, "not_supported"), "this server has no BASE_URL"

    def edit(**values):
        got = boss.get(path).json["data"]
        return bt.answer(boss.post(path, {"expected_revision": got["revision"], **values}))
    assert edit(is_active=True) == (409, "wrong_state"), "it could not send anything"
    assert edit(posts_to={"bank": "13"}) == (409, "wrong_state"), "nobody can say what may be chosen"
    assert edit(posts_to={"rent": "13"}) == (400, "invalid_field"), "an unknown name"
    assert bt.answer(boss.get("accounting/choices", connection=data["id"])) == (409, "wrong_state"), "sign in first"
    before = bt.fresh(_row(data["id"])).__dict__
    for name in ("company_ref", "company_name", "secret", "secrets", "mojo_secrets"):
        edit(**{name: {"refresh_token": "mine"} if name == "secrets" else "mine"})
    after = bt.fresh(_row(data["id"])).__dict__
    assert {**after, "_state": 0} == {**before, "_state": 0}, f"nobody writes these: {after}"
    live = boss.post("accounting", {"issuer": w.issuer.slug, "kind": "quickbooks", "mode": "live",
                                    "starts_on": "2026-12-01"})
    assert bt.answer(live) == (400, "not_supported"), f"live waits: {live.json}"


def _row(pk):
    from mojo.apps.billing.models import AccountingConnection
    return AccountingConnection.objects.get(pk=pk)


@th.django_unit_test("accounting: staff choose from what the system has")
def test_choices_over_rest(opts):
    w = bt.World(opts, "qbs-choose")
    boss, row = w.staff("configure_billing"), w.books().row
    path = f"accounting/{row.pk}"
    found = boss.get("accounting/choices", connection=row.pk).json["data"]
    assert found["bank"] == [{"id": "1", "name": "Checking"}, {"id": "2", "name": "Savings"}], f"{found}"

    def choose(**names):
        return boss.post(path, {"posts_to": names, "expected_revision": bt.fresh(row).revision})
    assert choose(bank="1").json["data"]["posts_to"] == {"bank": "1"}, "chosen"
    assert choose(clearing="2").json["data"]["posts_to"] == {"bank": "1", "clearing": "2"}, "the other one stays"
    for wrong in ({"clearing": "1"}, {"bank": "3"}, {"bank": None}, {"rent": "1"}):
        assert bt.answer(choose(**wrong)) == (400, "invalid_field"), f"{wrong} must be refused"
    assert bt.fresh(row).posts_to == {"bank": "1", "clearing": "2"}, "and nothing changed"
    assert w.staff("configure_billing", age=1000).post(path, {
        "posts_to": {"bank": "2"}, "expected_revision": bt.fresh(row).revision}).status_code == 440, "a recent login"


@th.django_unit_test("quickbooks sign-in: the way back trusts only its state")
def test_callback(opts):
    w = bt.World(opts, "qbs-back")
    row = _new(w)

    def back(**params):
        return opts.client.get("/api/billing/accounting/callback", params=params, allow_redirects=False)
    got = back(state=_start(row), error="access_denied")
    assert got.status_code == 302, f"it goes on to the page they came from: {got.status_code}"
    headers = {name.lower(): value for name, value in opts.client.last_response.headers.items()}
    assert headers["location"] == f"{BACK}&accounting=declined", f"{headers['location']}"
    assert headers["referrer-policy"] == "no-referrer", "and takes no code along"
    for params in ({}, {"state": "x"}, {"state": "x", "code": "y", "realmId": "1"}):
        assert bt.answer(back(**params)) == (404, "not_found"), f"{params} is no sign-in"


@th.django_unit_test("accounting: what a person can do about a refused document")
def test_link_actions(opts):
    from mojo.apps.billing.models import AccountingCustomer, AccountingLink, BillingEvent
    w = bt.World(opts, "qbs-act")
    books, group = w.books(), w.group()
    accounts = [w.account(mode="test") for _ in range(3)]
    for account in accounts:
        w.issued(account)
    AccountingLink.objects.bulk_create([
        AccountingLink(connection=books.row, event=event, status="failed", error="No")
        for event in BillingEvent.objects.filter(issuer=w.issuer, kind="invoice.issued")])
    first, second, third = AccountingLink.objects.filter(connection=books.row).order_by("event")

    def act(caller, link, **value):
        return caller.post(f"accounting_link/{link.pk}", value)
    actions = ({"retry_all": True}, {"set_customer": {"name": "Corner"}}, {"booked": {}})
    for who, caller in (
            ("a reader", w.staff("view_billing")), ("a member", w.signed_in(w.member(group, *bt.STAFF))),
            ("a group's key", w.key(group, *bt.STAFF))):
        for value in actions:
            assert act(caller, first, **value).status_code == 403, f"{who} must not send {value}"
    office = w.staff()
    got = act(office, first, set_customer={"name": "Corner"}).json["data"]
    assert (got["status"], got["retries"], got["error"]) == ("unknown", 1, ""), f"its documents go again: {got}"
    assert AccountingCustomer.objects.get(account=accounts[0]).remote_ref == "fcus_Corner", "the one they said"
    assert bt.answer(act(office, second, set_customer={"name": "Corner"})) == (409, "already_exists"), \
        "another account is this customer"
    assert bt.answer(act(office, second, set_customer={"id": "1"})) == (400, "invalid_field"), "only by its name"
    got = act(office, second, booked={"remote_ref": "88"}).json["data"]
    assert (got["status"], got["remote_ref"]) == ("sent", "88"), f"entered by hand: {got}"
    assert bt.answer(act(office, second, booked={})) == (409, "wrong_state"), "only what was refused"
    assert act(office, first, retry_all=True).status_code == 200 and bt.fresh(third).status == "unknown", \
        "every refused one goes again"
    kinds = BillingEvent.objects.filter(issuer=w.issuer, kind__startswith="accounting.").values_list("kind", "account")
    assert set(kinds) == {("accounting.customer_set", accounts[0].pk), ("accounting.booked", accounts[1].pk)}, \
        f"with a line in the history: {list(kinds)}"
    assert {row.user_id for row in BillingEvent.objects.filter(
        issuer=w.issuer, kind__startswith="accounting.")} != {None}, "and who did it"


@th.django_unit_test("accounting: staff hear once a day of what waits for them")
def test_staff_are_told(opts):
    from mojo.apps.billing import asyncjobs
    from mojo.apps.billing.models import AccountingLink, BillingEvent
    from mojo.apps.incident.models import Event
    from mojo.helpers import dates
    w = bt.World(opts, "qbs-tell")
    row, books = _new(w, is_active=True), w.books()

    def told(category):
        return [event.details for event in Event.objects.filter(category=category, metadata__issuer=w.issuer.pk)]

    def run(row):
        asyncjobs.sync_accounting(objict(payload={"connection": row.pk}))
    for _ in range(2):
        run(row)
    found = told("billing:accounting_stopped")
    assert found == ["Nothing goes to accounting until somebody did this: Connect QuickBooks"], f"once: {found}"
    w.issued(w.account(mode="test"))
    books.fail_next("refused")
    for _ in range(2):
        run(books.row)
    found = told("billing:accounting_failed")
    assert found == ["Documents for accounting wait for a person"], f"once: {found}"
    second = bt.World(opts, "qbs-quiet")
    quiet = second.books()
    second.issued(second.account(mode="test"))
    BillingEvent.objects.filter(issuer=second.issuer).update(created=dates.utcnow() - datetime.timedelta(days=4))

    def silent():
        quiet.fail_next("before")
        run(quiet.row)
        return Event.objects.filter(category="billing:accounting_stuck", metadata__issuer=second.issuer.pk).count()
    AccountingLink.objects.create(connection=quiet.row, event=BillingEvent.objects.get(
        issuer=second.issuer, kind="invoice.issued"), status="failed", error="No")
    assert silent() == 0, "what waits behind a refused document has its own message"
    second.issued(second.account(mode="test"))
    BillingEvent.objects.filter(issuer=second.issuer).update(created=dates.utcnow() - datetime.timedelta(days=4))
    assert [silent(), silent()] == [1, 1], "and once when there is no answer for days"
    type(row).objects.filter(pk=row.pk).update(mode="live")
    run(row)
    assert len(told("billing:accounting_stopped")) == 1, "a connection that cannot be used here is left alone"


@th.django_unit_test("quickbooks sign-in: a token is never shown, stored in clear or written to a log")
def test_never_shown(opts):
    from django.db import connection
    from mojo.apps.billing.models import BillingEvent
    from mojo.apps.billing.services.accounting import quickbooks_sign_in
    from mojo.apps.incident.models import Event
    from mojo.apps.logit.models import Log
    w, qbo = bt.World(opts, "qbs-hide"), StandIn()
    qbo.access, qbo.refresh, qbo.code = "access-770001", "refresh-770001", "CODE-77c1"
    row = _new(w)
    words = ["access-7700", "refresh-7700", "CODE-77c1", "test-client-secret"]
    texts = [quickbooks_sign_in.finish(_start(row), qbo.code, qbo.company_ref, transport=qbo)]
    assert _tokens(row) == ("access-770002", "refresh-770002"), "or this proves nothing"
    boss, path = w.staff("configure_billing", *bt.STAFF), f"accounting/{row.pk}"
    for graph in ("basic", "list", "default"):
        texts += [str(boss.get(path, graph=graph).response), str(boss.get("accounting", graph=graph).response)]
    assert '"company_name": "Sandbox Company"' in texts[-2].replace("'", '"'), f"the row itself is shown: {texts[-2]}"
    state = _start(row)
    texts.append(str(opts.client.get("/api/billing/accounting/callback", allow_redirects=False,
                                     params={"state": state, "error": "x", "note": "CODE-77c1"}).response))
    with connection.cursor() as cursor:
        cursor.execute("select * from billing_accountingconnection where id = %s", [row.pk])
        texts.append(str(cursor.fetchall()))
    texts += [str(list(rows.values())) for rows in (
        BillingEvent.objects.filter(issuer=w.issuer), Event.objects.filter(metadata__issuer=w.issuer.pk))]
    for text in texts:
        assert not [word for word in words if word in text], f"a secret is in: {text[:300]}"
    for word in words[:3]:
        found = Log.objects.filter(log__contains=word) | Log.objects.filter(payload__contains=word)
        assert not found.exists(), f"a secret is in the log: {list(found.values_list('path', 'kind'))[:3]}"
    try:
        quickbooks_sign_in.tokens("test", _broken, grant_type="refresh_token", refresh_token="refresh-770002")
    except Exception as err:
        assert err.__context__ is None and err.__cause__ is None and "7700" not in str(err), f"{err!r}"
    else:
        raise AssertionError("no answer must be an error")


def _broken(method, url, **fields):
    import requests
    raise requests.ConnectionError(f"{url} {fields}")
