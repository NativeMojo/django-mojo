"""Renaming a Setting's key must not leave the old key resolving from the cache
(maestro #12958, from MojoWare #10007).

Before the fix, save() pushed the value under the NEW key only. The old key's
field stayed in the scope's Redis hash, so Setting.resolve(old_key) kept
returning the renamed-away value until the hash expired, with no database row
behind it.

All rows use literal TESTIT_ keys and are removed from Redis and the database.
"""
import uuid as _uuid
from testit import helpers as th

TESTIT_TIER = "framework"

PWORD = "Src##rename99"


def _drop(*keys):
    from mojo.apps.account.models import Setting
    rows = Setting.objects.filter(key__in=keys)
    for row in rows:
        row.remove_from_cache()
    rows.delete()


def _evict(key, group_id=None):
    """Clear a key's cache field the way a test can, for keys with no row."""
    from mojo.apps.account.models import Setting
    r = Setting._redis()
    if r:
        r.hdel(Setting._redis_key(group_id), key)


@th.django_unit_test("setting rename: the old global key no longer resolves after a save")
def test_global_rename_evicts_old_key(opts):
    from mojo.apps.account.models import Setting
    _drop("TESTIT_RENAME_OLD", "TESTIT_RENAME_NEW")
    _evict("TESTIT_RENAME_OLD")
    try:
        row = Setting.objects.create(key="TESTIT_RENAME_OLD", value="on")
        assert Setting.resolve("TESTIT_RENAME_OLD") == "on", \
            "precondition: the old key must resolve before the rename"
        row.key = "TESTIT_RENAME_NEW"
        row.save()
        assert not Setting.objects.filter(key="TESTIT_RENAME_OLD").exists(), \
            "precondition: no row may carry the old key after the rename"
        assert Setting.resolve("TESTIT_RENAME_NEW") == "on", \
            "the new key must resolve to the value"
        stale = Setting.resolve("TESTIT_RENAME_OLD")
        assert stale is None, \
            f"the old key must not resolve after a rename, got {stale!r} from the cache"
    finally:
        _drop("TESTIT_RENAME_OLD", "TESTIT_RENAME_NEW")
        _evict("TESTIT_RENAME_OLD")


@th.django_unit_test("setting rename: the old group key no longer resolves after a save")
def test_group_rename_evicts_old_key(opts):
    from mojo.apps.account.models import Group, Setting
    _drop("TESTIT_RENAME_GRP_OLD", "TESTIT_RENAME_GRP_NEW")
    group = Group.objects.create(
        name=f"setrename_{_uuid.uuid4().hex[:8]}", kind="organization", is_active=True)
    try:
        _evict("TESTIT_RENAME_GRP_OLD", group.pk)
        row = Setting.objects.create(key="TESTIT_RENAME_GRP_OLD", value="on", group=group)
        assert Setting.resolve("TESTIT_RENAME_GRP_OLD", group=group) == "on", \
            "precondition: the old group key must resolve before the rename"
        row.key = "TESTIT_RENAME_GRP_NEW"
        row.save()
        stale = Setting.resolve("TESTIT_RENAME_GRP_OLD", group=group)
        assert stale is None, \
            f"the old group key must not resolve after a rename, got {stale!r} from the cache"
    finally:
        _drop("TESTIT_RENAME_GRP_OLD", "TESTIT_RENAME_GRP_NEW")
        _evict("TESTIT_RENAME_GRP_OLD", group.pk)
        group.delete()


@th.django_unit_test("setting rename: a REST rename leaves no stale old key")
def test_rest_rename_evicts_old_key(opts):
    from mojo.apps.account.models import Setting, User
    from mojo.decorators.limits import clear_rate_limits
    _drop("TESTIT_RENAME_REST_OLD", "TESTIT_RENAME_REST_NEW")
    _evict("TESTIT_RENAME_REST_OLD")
    email = f"setrename_{_uuid.uuid4().hex[:8]}@account.test"
    User.objects.filter(email=email).delete()
    user = User.objects.create_user(username=email, email=email, password=PWORD)
    user.is_active = True
    user.is_email_verified = True
    user.requires_mfa = False
    user.save()
    user.add_permission("manage_settings")
    try:
        row = Setting.objects.create(key="TESTIT_RENAME_REST_OLD", value="on")
        assert Setting.resolve("TESTIT_RENAME_REST_OLD") == "on", \
            "precondition: the old key must resolve before the rename"
        clear_rate_limits(ip="127.0.0.1", key="login")
        assert opts.client.login(email, PWORD), \
            f"login failed: {opts.client.last_response.body}"
        resp = opts.client.post(f"/api/settings/{row.pk}", {"key": "TESTIT_RENAME_REST_NEW"})
        assert resp.status_code == 200, \
            f"the rename must succeed, got {resp.status_code}: {opts.client.last_response.body}"
        stale = Setting.resolve("TESTIT_RENAME_REST_OLD")
        assert stale is None, \
            f"the old key must not resolve after a REST rename, got {stale!r} from the cache"
    finally:
        opts.client.logout()
        _drop("TESTIT_RENAME_REST_OLD", "TESTIT_RENAME_REST_NEW")
        _evict("TESTIT_RENAME_REST_OLD")
        User.objects.filter(pk=user.pk).delete()
