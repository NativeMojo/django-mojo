"""total_users / total_groups are counted when read (maestro #4880).

Only the REST save hooks used to write these two gauges, so rows created any
other way, or a Redis flush, left ``value/get`` answering null and the admin
Dashboard tiles blank. The exact-count checks are in
tests/test_metrics_extended_serial/computed_gauges.py: other modules create
users and groups while this one runs.
"""

TESTIT_TIER = "core"

from testit import helpers as th

PATH = "/api/metrics/value/get"
TOTALS = ("total_users", "total_groups")
UNSET_SLUG = "t4880_never_set"
OTHER_ACCOUNT = "t4880_other_account"
VIEWER = "t4880_viewer"
OUTSIDER = "t4880_outsider"
PASSWORD = "T4880##metrics99"


def _forget_stored_totals():
    """What a Redis flush does to the two stored values."""
    from mojo.apps.metrics import redis_metrics, utils
    from mojo.helpers import redis

    con = redis.get_connection()
    for slug in TOTALS:
        con.delete(redis_metrics.tkey("global", utils.generate_value_key(slug, "global")))


def _make_user(username, permission=None):
    from mojo.apps.account.models import User

    user = User.objects.create_user(
        username=username, email=f"{username}@metrics.test", password=PASSWORD)
    user.is_active = True
    user.is_email_verified = True
    user.requires_mfa = False
    user.save()
    if permission:
        user.add_permission(permission)
    return user


def _login(opts, username):
    from mojo.decorators.limits import clear_rate_limits

    opts.client.logout()
    clear_rate_limits(ip="127.0.0.1")
    assert opts.client.login(username, PASSWORD), f"{username} could not log in"


@th.django_unit_setup()
def setup_computed_gauges(opts):
    from mojo.apps import metrics
    from mojo.apps.account.models import Group, User

    User.objects.filter(username__startswith="t4880_").delete()
    Group.objects.filter(name__startswith="t4880_").delete()
    # Through the ORM on purpose: no REST hook runs for any of these rows.
    _make_user(VIEWER, "view_metrics")
    _make_user(OUTSIDER)
    Group.objects.create(name="t4880_group", kind="test", is_active=True)
    metrics.set_view_perms(OTHER_ACCOUNT, None)


@th.django_unit_test("totals are integers for rows made outside REST and after a Redis flush")
def test_totals_without_rest_writes(opts):
    _login(opts, VIEWER)
    _forget_stored_totals()

    resp = opts.client.get(PATH, params=dict(account="global", slugs=",".join(TOTALS)))
    assert resp.status_code == 200, (
        f"a view_metrics user must read the totals, got {resp.status_code}: {resp.body}")
    for slug in TOTALS:
        value = resp.response.data.get(slug)
        assert type(value) is int and value >= 1, (
            f"{slug} must be a whole number of at least 1, got {value!r}")


@th.django_unit_test("a gauge nobody computes still reads null when unset")
def test_unset_gauge_is_still_null(opts):
    _login(opts, VIEWER)
    resp = opts.client.get(PATH, params=dict(account="global", slugs=UNSET_SLUG))
    assert resp.status_code == 200, f"expected 200, got {resp.status_code}: {resp.body}"
    data = resp.response.data
    assert UNSET_SLUG in data and data[UNSET_SLUG] is None, (
        f"an unset stored gauge must stay null, got {data}")


@th.django_unit_test("callers without view_metrics are refused the totals")
def test_totals_refused_without_permission(opts):
    params = dict(account="global", slugs=",".join(TOTALS))

    opts.client.logout()
    resp = opts.client.get(PATH, params=params)
    assert resp.status_code == 403, (
        f"an anonymous caller must be refused, got {resp.status_code}: {resp.body}")
    assert "data" not in resp.response, f"a refusal must carry no values, got {resp.body}"

    _login(opts, OUTSIDER)
    resp = opts.client.get(PATH, params=params)
    assert resp.status_code == 403, (
        f"a user without view_metrics must be refused, got {resp.status_code}: {resp.body}")
    assert "data" not in resp.response, f"a refusal must carry no values, got {resp.body}"


@th.django_unit_test("the same slug on another account is an ordinary stored value")
def test_other_account_reads_stored_value(opts):
    from mojo.apps import metrics

    metrics.set_value("total_users", "stored-7", account=OTHER_ACCOUNT)
    value = metrics.get_value("total_users", account=OTHER_ACCOUNT)
    assert value == "stored-7", (
        f"only the global account is computed, got {value!r}")


@th.django_unit_test("a stored value never hides the computed total")
def test_stored_value_is_ignored(opts):
    from mojo.apps import metrics

    metrics.set_value("total_groups", "not-a-count", account="global")
    try:
        value = metrics.get_value("total_groups")
        assert type(value) is int, f"the count must win over a stored value, got {value!r}"
    finally:
        _forget_stored_totals()


@th.django_unit_test("gauge listing keeps the totals after a Redis flush")
def test_totals_are_listed_without_stored_keys(opts):
    from mojo.apps import metrics

    _forget_stored_totals()
    listed = metrics.list_gauge_slugs("global", prefix="total_")["slugs"]
    for slug in TOTALS:
        assert listed.count(slug) == 1, f"{slug} must be listed once, got {listed}"

    metrics.set_value("total_users", "1", account="global")
    try:
        listed = metrics.list_gauge_slugs("global", prefix="total_")["slugs"]
        assert listed.count("total_users") == 1, (
            f"a stored key must not list the slug twice, got {listed}")
    finally:
        _forget_stored_totals()

    listed = metrics.list_gauge_slugs("global", prefix="t4880_")["slugs"]
    assert not set(TOTALS) & set(listed), f"the prefix filter must apply, got {listed}"
    listed = metrics.list_gauge_slugs(OTHER_ACCOUNT, prefix="total_g")["slugs"]
    assert listed == [], f"another account must not list the totals, got {listed}"
