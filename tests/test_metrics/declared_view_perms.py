"""#7209: an app declares who may read its metrics account.

The incident app records to the ``incident`` account, and nothing ever stored a
view permission for it, so the metrics gate refused every reader. The app now
declares a read-time default. A stored value wins, and a clear stores an
explicit deny instead of falling back to the default.

The ``incident`` permission keys and accounts index are shared Redis state.
Every test starts from "nothing stored" and puts back what it found, also when
it fails (see ``_nothing_stored``).
"""
import contextlib
import functools
import uuid as _uuid

from testit import helpers as th

TESTIT_TIER = "framework"

ACCOUNT = "incident"
SLUG = "incident_events"
CUSTOM = "t7209_custom"
PWORD = "Dv##perm7209x"
DEFAULT = ["view_security", "security"]
PERMS_URL = f"/api/metrics/permissions/{ACCOUNT}"


def _keys(account):
    from mojo.apps.metrics import redis_metrics, utils
    return (redis_metrics.tkey(account, utils.generate_perm_view_key(account)),
            redis_metrics.tkey(account, utils.generate_perm_write_key(account)))


def _clear_stored(account=ACCOUNT):
    from mojo.helpers import redis
    con = redis.get_connection()
    for key in _keys(account):
        con.delete(key)


def _snapshot(account):
    from mojo.apps import metrics
    from mojo.helpers import redis
    con = redis.get_connection()
    return [con.get(key) for key in _keys(account)], account in metrics.list_accounts()


@contextlib.contextmanager
def _nothing_stored():
    """Run with no stored permissions on the test accounts, then restore them."""
    from mojo.apps.metrics import utils
    from mojo.helpers import redis
    con = redis.get_connection()
    saved = {account: _snapshot(account) for account in (ACCOUNT, CUSTOM)}
    try:
        for account in saved:
            _clear_stored(account)
        yield
    finally:
        for account, (values, listed) in saved.items():
            for key, value in zip(_keys(account), values):
                if value is None:
                    con.delete(key)
                else:
                    con.set(key, value)
            (con.sadd if listed else con.srem)(utils.generate_accounts_key(), account)


def _isolated(func):
    @functools.wraps(func)
    def wrapper(opts):
        with _nothing_stored():
            func(opts)
    return wrapper


def _mk_user(tag, *perms, **kw):
    from mojo.apps.account.models import User
    email = f"t7209_{tag}_{_uuid.uuid4().hex[:6]}@t7209.test"
    user = User.objects.create_user(username=email, email=email, password=PWORD, **kw)
    user.is_active = True
    user.is_email_verified = True
    user.requires_mfa = False
    user.save()
    for perm in perms:
        user.add_permission(perm)
    return user


@th.django_unit_setup()
def setup_declared_view_perms(opts):
    from mojo.apps.account.models import ApiKey, Group, User
    from mojo.apps.account.services import group_token

    User.objects.filter(username__startswith="t7209_").delete()
    Group.objects.filter(name__startswith="t7209_").delete()
    opts.viewer = _mk_user("viewer", "view_security").email
    opts.security = _mk_user("security", "security").email
    opts.metrics_only = _mk_user("metrics", "view_metrics").email
    opts.plain = _mk_user("plain").email
    opts.admin = _mk_user("admin", "manage_metrics").email
    opts.superuser = _mk_user("super", is_superuser=True).email

    group = Group.objects.create(name=f"t7209_{_uuid.uuid4().hex[:6]}", kind="organization")
    key = ApiKey(group=group, name="t7209_key",
                 permissions={"view_security": True, "view_metrics": True})
    key_token = key.generate_token()
    key.save()
    member = _mk_user("member", "view_security", "view_metrics")
    group.add_member(member).add_permission(["view_security", "view_metrics"])
    opts.group_credentials = {
        "apikey": key_token, "grouptoken": group_token.mint(member, group)}


def _login(opts, email):
    opts.client.logout()
    assert opts.client.login(email, PWORD), f"login failed for {email}"


def _fetch_status(opts, email):
    _login(opts, email)
    try:
        return opts.client.get("/api/metrics/fetch",
                               params=dict(account=ACCOUNT, slugs=SLUG)).status_code
    finally:
        opts.client.logout()


def _group_fetch_status(opts, bearer):
    opts.client.logout()
    opts.client.bearer = bearer
    opts.client.access_token = opts.group_credentials[bearer]
    opts.client.is_authenticated = True
    try:
        return opts.client.get("/api/metrics/fetch",
                               params=dict(account=ACCOUNT, slugs=SLUG)).status_code
    finally:
        opts.client.logout()


def _admin(opts, method, url, *args):
    _login(opts, opts.admin)
    try:
        resp = getattr(opts.client, method)(url, *args)
    finally:
        opts.client.logout()
    assert resp.status_code == 200, f"{method} {url} failed: {resp.status_code} {resp.body}"
    return resp.response


@th.django_unit_test("7209: incident readers can read incident metrics with nothing stored")
@_isolated
def test_incident_readers_allowed(opts):
    for email in (opts.viewer, opts.security, opts.superuser):
        status = _fetch_status(opts, email)
        assert status == 200, f"{email} should read incident metrics by default, got {status}"


@th.django_unit_test("7209 guard: users without the incident read permissions are refused")
@_isolated
def test_other_users_refused(opts):
    for email in (opts.plain, opts.metrics_only):
        status = _fetch_status(opts, email)
        assert status == 403, f"{email} must not read incident metrics, got {status}"
    opts.client.logout()
    resp = opts.client.get("/api/metrics/fetch", params=dict(account=ACCOUNT, slugs=SLUG))
    assert resp.status_code in (401, 403), f"anonymous read must be refused, got {resp.status_code}"


@th.django_unit_test("7209 guard: the view default opens no write")
@_isolated
def test_write_stays_closed(opts):
    from mojo.apps import metrics
    assert metrics.get_write_perms(ACCOUNT) is None, (
        f"incident write permission must stay unset, got {metrics.get_write_perms(ACCOUNT)!r}")
    _login(opts, opts.viewer)
    try:
        status = opts.client.post("/api/metrics/record",
                                  dict(account=ACCOUNT, slug="t7209_write")).status_code
    finally:
        opts.client.logout()
    assert status == 403, f"an incident reader must not write metrics, got {status}"


@th.django_unit_test("7209: a clear denies, and 'default' restores the declared readers")
@_isolated
def test_clear_denies_until_reset(opts):
    for method, args in (("post", [dict(view_permissions=[])]), ("delete", [])):
        _admin(opts, method, PERMS_URL, *args)
        info = _admin(opts, "get", PERMS_URL)
        assert info.view_permissions == [] and info.view_permissions_source == "denied", (
            f"{method} clear should report an explicit deny, got {info}")
        listed = _admin(opts, "get", "/api/metrics/permissions")["data"]
        rows = [(row["view_permissions"], row["view_permissions_source"])
                for row in listed if row["account"] == ACCOUNT]
        assert rows == [([], "denied")], f"a closed account must list as [] / denied, got {rows}"
        for email in (opts.viewer, opts.superuser):
            status = _fetch_status(opts, email)
            assert status == 403, f"{email} must be refused after a {method} clear, got {status}"

        info = _admin(opts, "post", PERMS_URL, dict(view_permissions="default"))
        assert info.view_permissions_source == "default", f"reset did not restore the default: {info}"
        status = _fetch_status(opts, opts.viewer)
        assert status == 200, f"'default' should restore the incident readers, got {status}"


@th.django_unit_test("7209 guard: a stored view permission wins over the default")
@_isolated
def test_stored_value_wins(opts):
    from mojo.apps import metrics
    metrics.set_view_perms(ACCOUNT, "view_metrics")
    viewer, other = _fetch_status(opts, opts.viewer), _fetch_status(opts, opts.metrics_only)
    assert viewer == 403, f"a stored value must replace the default, view_security got {viewer}"
    assert other == 200, f"the stored view_metrics must be honored, got {other}"


@th.django_unit_test("7209: the permissions API reports the default and never null")
@_isolated
def test_permissions_response(opts):
    info = _admin(opts, "get", PERMS_URL)
    assert info.view_permissions == DEFAULT, f"expected the declared readers, got {info}"
    assert info.view_permissions_source == "default", f"expected source 'default', got {info}"
    assert info.write_permissions == [], f"unset write permission must be [], got {info}"

    info = _admin(opts, "get", f"/api/metrics/permissions/{CUSTOM}")
    assert info.view_permissions == [] and info.write_permissions == [], (
        f"an unconfigured account must report empty lists, got {info}")
    assert info.view_permissions_source == "unset", f"expected source 'unset', got {info}"


@th.django_unit_test("7209: the permissions list includes a declared account with nothing stored")
@_isolated
def test_permissions_list_includes_declared(opts):
    from mojo.apps import metrics
    metrics.delete_account(ACCOUNT)
    data = _admin(opts, "get", "/api/metrics/permissions")
    rows = [row for row in data["data"] if row["account"] == ACCOUNT]
    assert len(rows) == 1, f"incident should be listed exactly once, got {rows}"
    assert rows[0]["view_permissions"] == DEFAULT, f"unexpected incident row {rows[0]}"
    assert data["count"] == len(data["data"]), f"count {data['count']} does not match the rows"
    nulls = [row for row in data["data"]
             if row["view_permissions"] is None or row["write_permissions"] is None]
    assert not nulls, f"the list must never report null permissions, got {nulls}"


@th.django_unit_test("7209: group credentials cannot read the platform-wide incident account")
@_isolated
def test_group_credentials_refused(opts):
    from mojo.apps import metrics
    for stored in (None, "view_metrics"):
        if stored:
            metrics.set_view_perms(ACCOUNT, stored)
        for bearer in opts.group_credentials:
            status = _group_fetch_status(opts, bearer)
            assert status == 403, (
                f"{bearer} must not read platform-wide counts (stored={stored}), got {status}")


@th.django_unit_test("7209 guard: an account made public is open to group credentials too")
@_isolated
def test_public_account_open_to_group_credentials(opts):
    from mojo.apps import metrics
    metrics.set_view_perms(ACCOUNT, "public")
    opts.client.logout()
    resp = opts.client.get("/api/metrics/fetch", params=dict(account=ACCOUNT, slugs=SLUG))
    assert resp.status_code == 200, f"a public account must be readable signed out, got {resp.status_code}"
    for bearer in opts.group_credentials:
        status = _group_fetch_status(opts, bearer)
        assert status == 200, f"{bearer} must read an account anyone can read, got {status}"


@th.django_unit_test("7209 guard: clearing an undeclared account still deletes its permission")
@_isolated
def test_undeclared_clear_deletes(opts):
    from mojo.apps import metrics
    from mojo.helpers import redis
    metrics.set_view_perms(CUSTOM, "view_a")
    metrics.set_view_perms(CUSTOM, None)
    stored = redis.get_connection().get(_keys(CUSTOM)[0])
    assert stored is None, f"an undeclared clear must delete the key, found {stored!r}"
    assert metrics.get_view_perms(CUSTOM) is None, "a cleared custom account must have no view perms"


@th.django_unit_test("7209: a denied account never exposes the stored marker")
@_isolated
def test_deny_marker_is_internal(opts):
    from mojo.apps import metrics
    metrics.set_view_perms(ACCOUNT, None)
    rows = [r for r in metrics.get_accounts_with_permissions() if r["account"] == ACCOUNT]
    assert rows and rows[0]["view_permissions"] is None, (
        f"a denied account must report no view permission, got {rows}")
    for empty in ([], ""):
        metrics.set_view_perms(ACCOUNT, empty)
        assert metrics.get_view_perms(ACCOUNT) is None, (
            f"storing {empty!r} must close the account, not restore the default")
    metrics.delete_account(ACCOUNT)
    assert metrics.view_perms_state(ACCOUNT)["source"] == "default", (
        "deleting the account must remove the deny as well")


@th.django_unit_test("7209: assistant account discovery includes incident for an incident reader")
@_isolated
def test_assistant_discovery(opts):
    from mojo.apps.account.models import User
    from mojo.apps.assistant.services.tools.metrics import _resolve_user_accessible_accounts
    user = User.objects.get(username=opts.viewer)
    visible = _resolve_user_accessible_accounts(user, {"public", "global", ACCOUNT})
    assert ACCOUNT in visible, f"incident should be visible to view_security, got {visible}"
    plain = User.objects.get(username=opts.plain)
    visible = _resolve_user_accessible_accounts(plain, {"public", "global", ACCOUNT})
    assert ACCOUNT not in visible, f"incident must stay hidden from other users, got {visible}"


@th.django_unit_test("7209: re-declaring the same default is a no-op, a different one raises")
def test_registry_conflicts(opts):
    from django.core.exceptions import ImproperlyConfigured
    from mojo.helpers import declared_defaults
    kind, key = "t7209.kind", "probe"
    try:
        declared_defaults.declare(kind, key, ["a", "b"], owner="t7209")
        declared_defaults.declare(kind, key, ("a", "b"), owner="t7209")
        assert declared_defaults.get(kind, key).value == ("a", "b"), "the first declaration was lost"
        for value, extra in ((["a"], {}), (["a", "b"], {"platform_only": False})):
            try:
                declared_defaults.declare(kind, key, value, owner="other", **extra)
            except ImproperlyConfigured:
                continue
            assert False, f"a conflicting declaration must raise: {value} {extra}"
    finally:
        declared_defaults._DEFAULTS.pop((kind, key), None)


@th.django_unit_test("7209 guard: these tests put back the permissions they found")
@_isolated
def test_fixture_restores_seeded_state(opts):
    from mojo.apps import metrics
    metrics.set_view_perms(ACCOUNT, "t7209_seed_view")
    metrics.set_write_perms(ACCOUNT, "t7209_seed_write")
    metrics.delete_account(CUSTOM)
    before = [_snapshot(ACCOUNT), _snapshot(CUSTOM)]
    assert before[0][1] and not before[1][1], f"unexpected seeded index membership: {before}"
    try:
        with _nothing_stored():
            metrics.delete_account(ACCOUNT)
            metrics.set_view_perms(CUSTOM, "view_a")
            raise RuntimeError("a test body that fails")
    except RuntimeError:
        pass
    after = [_snapshot(ACCOUNT), _snapshot(CUSTOM)]
    assert after == before, f"seeded permissions were not restored: {before} -> {after}"
