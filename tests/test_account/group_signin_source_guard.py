"""Maestro item #11281 — who may decide what the hosted sign-in page loads.

The hosted sign-in page loads its script from `theme.api_base` with the page's
nonce, and a stylesheet from `theme.custom_css_url`; `auth_domain` decides which
group a host name belongs to. All three were writable by anyone who manages a
group, on a page every tenant and the platform's own staff share.

Over REST, setting or changing one now needs a signed-in person holding global
`manage_groups` or `groups` (or a superuser). Clearing one stays open: an unset
value is the safe default.

Fixtures are made by ORM and every test restores them first, so the tests do
not depend on each other's order.
"""
import json
import uuid as _uuid

from testit import helpers as th

TESTIT_TIER = "bug"

PASSWORD = "Gss##guard99"
PREFIX = "gss_"
EVIL = "https://evil.example"
EVIL_CSS = "https://evil.example/x.css"
EVIL_HOST = "evil-claim.example"
GOOD = "https://api.gss-platform.example"
GOOD_CSS = "https://cdn.gss-platform.example/brand.css"
GOOD_HOST = "auth.gss-platform.example"
LOG_KIND = "group:signin_source_changed"


def _email(name):
    return f"{PREFIX}{name}@account.test"


def _mk_user(name, **attrs):
    from mojo.apps.account.models import User
    email = _email(name)
    user = User.objects.create_user(username=email, email=email, password=PASSWORD)
    user.is_active = True
    user.is_email_verified = True
    user.requires_mfa = False
    for key, value in attrs.items():
        setattr(user, key, value)
    user.save()
    return user


def _manager(group, name):
    from mojo.apps.account.models import GroupMember
    user = _mk_user(name)
    group.add_member(user)
    GroupMember.objects.get(group=group, user=user).add_permission("manage_group")
    return user


def _forget_hosts():
    """Drop the cached host → group answers this file's hosts may have left."""
    from mojo.apps.account.models import Group
    from mojo.helpers.redis import get_connection
    r = get_connection()
    for host in (EVIL_HOST, GOOD_HOST):
        r.delete(f"{Group.AUTH_DOMAIN_CACHE_PREFIX}{host}")


def _restore(opts, **theme):
    """Put every fixture group back, with `theme` stored on the child."""
    from mojo.apps.account.models import Group
    for pk in opts.ids.values():
        Group.objects.filter(pk=pk).update(metadata={"motto": "kept"}, auth_domain=None)
    if theme:
        Group.objects.filter(pk=opts.ids["child"]).update(
            metadata={"motto": "kept", "auth_config": {"theme": theme}})
    _forget_hosts()


def _login(opts, name):
    ok = opts.client.login(_email(name), PASSWORD)
    assert ok, f"login failed for {name}: {opts.client.last_response.body}"


def _post(opts, pk, payload):
    return opts.client.post(f"/api/group/{pk}", payload)


def _theme(key, value):
    return {"metadata": {"auth_config": {"theme": {key: value}}}}


def _row(pk):
    from mojo.apps.account.models import Group
    return Group.objects.filter(pk=pk).values("metadata", "auth_domain").first()


def _stored_theme(pk):
    return ((_row(pk)["metadata"] or {}).get("auth_config") or {}).get("theme") or {}


def _refused(opts, pk, payload, what):
    before = _row(pk)
    resp = _post(opts, pk, payload)
    assert resp.status_code == 403, \
        f"{what} must be refused with 403, got {resp.status_code}: {opts.client.last_response.body}"
    assert _row(pk) == before, f"SECURITY: {what} was refused but the row changed from {before} to {_row(pk)}"


def _sources(value_js=EVIL, value_css=EVIL_CSS, host=EVIL_HOST):
    return (("api_base", _theme("api_base", value_js)),
            ("custom_css_url", _theme("custom_css_url", value_css)),
            ("auth_domain", {"auth_domain": host}))


@th.django_unit_setup()
def setup_group_signin_source_guard(opts):
    from mojo.apps.account.models import ApiKey, Group, User

    ApiKey.objects.filter(name__startswith=PREFIX).delete()
    User.objects.filter(email__startswith=PREFIX).delete()
    for _ in range(3):  # children first: parent is a cascading foreign key
        Group.objects.filter(name__startswith=PREFIX, groups__isnull=True).delete()

    def group(name, parent=None):
        return Group.objects.create(
            name=f"{PREFIX}{name}", uuid=f"{PREFIX}{name}_uuid", kind="organization",
            is_active=True, parent=parent, metadata={"motto": "kept"})

    top = group("top")
    child = group("child", top)
    other = group("other")
    opts.ids = {"top": top.pk, "child": child.pk, "other": other.pk}

    _manager(child, "child_mgr")
    _manager(top, "top_mgr")
    holder = _mk_user("global_mg")
    holder.add_permission("manage_groups")
    child.add_member(holder)  # so a key can act as them
    opts.holder_id = holder.pk
    _mk_user("global_groups").add_permission("groups")
    _mk_user("super", is_superuser=True)
    _forget_hosts()


# ---------------------------------------------------------------------------
# Refusals
# ---------------------------------------------------------------------------

@th.django_unit_test("#11281: a group manager cannot set where the sign-in page loads code from")
def test_managers_cannot_set_sources(opts):
    for name, where in (("child_mgr", "child"), ("top_mgr", "top")):
        _restore(opts)
        pk = opts.ids[where]
        _login(opts, name)
        try:
            for key, payload in _sources():
                _refused(opts, pk, payload, f"{name}: setting {key}")
            theme = {"api_base": EVIL}
            spellings = (
                ("a replace", {"metadata": {"__replace": True, "auth_config": {"theme": theme}}}),
                ("a dotted key", {"metadata.auth_config": {"theme": theme}}),
                ("metadata as a JSON string",
                 {"metadata": json.dumps({"auth_config": {"theme": theme}})}),
                ("a value beside an ordinary edit",
                 {"metadata": {"auth_config": {"theme": {"app_title": "Mine", "api_base": EVIL}}}}),
                ("a value that is not a string", _theme("api_base", [EVIL])),
            )
            for what, payload in spellings:
                _refused(opts, pk, payload, f"{name}: {what}")
            resp = _post(opts, pk, _theme("app_title", "Acme"))
            assert resp.status_code == 200, \
                f"{name}: ordinary branding must still save, got {resp.status_code}: " \
                f"{opts.client.last_response.body}"
            assert _stored_theme(pk).get("app_title") == "Acme", \
                f"{name}: the title did not persist: {_row(pk)}"
        finally:
            opts.client.logout()


@th.django_unit_test("#11281: a manager cannot change a stored source either")
def test_managers_cannot_change_stored_sources(opts):
    from mojo.apps.account.models import Group
    child = opts.ids["child"]
    _restore(opts, api_base=GOOD, custom_css_url=GOOD_CSS)
    Group.objects.filter(pk=child).update(auth_domain=GOOD_HOST)
    _login(opts, "child_mgr")
    try:
        for key, payload in _sources():
            _refused(opts, child, payload, f"changing a stored {key}")
    finally:
        opts.client.logout()
        _restore(opts)


@th.django_unit_test("#11281: a sub-group cannot be created with a source already set")
def test_create_with_a_source_is_refused(opts):
    from mojo.apps.account.models import Group
    _restore(opts)
    top = opts.ids["top"]
    # Let this parent's managers create sub-groups, so that only the source in
    # the body can be what refuses them.
    Group.objects.filter(pk=top).update(
        metadata={"motto": "kept", "protected": {"allow_member_subgroups": True}})
    _login(opts, "top_mgr")
    try:
        name = f"{PREFIX}new_plain"
        resp = opts.client.post("/api/group", {
            "name": name, "kind": "organization", "parent": top, "group": top})
        assert resp.status_code == 200, \
            f"a plain create by the manager must pass, got {resp.status_code}: " \
            f"{opts.client.last_response.body}"
        assert Group.objects.filter(name=name, parent=top).exists(), \
            "the plain create answered 200 but left no sub-group"
        for key, payload in _sources():
            name = f"{PREFIX}new_{key}"
            # `group` names the tenant the caller creates in.
            body = {"name": name, "kind": "organization", "parent": top, "group": top, **payload}
            resp = opts.client.post("/api/group", body)
            assert resp.status_code == 403, \
                f"creating a group with {key} must be refused, got {resp.status_code}: " \
                f"{opts.client.last_response.body}"
            assert not Group.objects.filter(name=name).exists(), \
                f"SECURITY: the refused create with {key} left a row"
    finally:
        opts.client.logout()
    # The same create by platform staff passes, so the refusal is about who asks.
    _login(opts, "global_mg")
    try:
        name = f"{PREFIX}new_ok"
        resp = opts.client.post("/api/group", {
            "name": name, "kind": "organization", "parent": top, **_theme("api_base", GOOD)})
        assert resp.status_code == 200, \
            f"platform staff must be able to create with api_base, got {resp.status_code}: " \
            f"{opts.client.last_response.body}"
        assert _stored_theme(Group.objects.get(name=name).pk).get("api_base") == GOOD, \
            "the created group does not carry the api_base staff set"
    finally:
        opts.client.logout()
        Group.objects.filter(name__startswith=f"{PREFIX}new_").delete()


@th.django_unit_test("#11281: a group API key cannot set a source, whatever it carries")
def test_group_api_keys_cannot_set_sources(opts):
    from mojo.apps.account.models import ApiKey, Group, User
    _restore(opts)
    child = Group.objects.get(pk=opts.ids["child"])
    top = Group.objects.get(pk=opts.ids["top"])
    holder = User.objects.get(pk=opts.holder_id)
    tag = _uuid.uuid4().hex[:6]
    keys = (
        ("a key with manage_group", child, dict(permissions={"manage_group": True})),
        ("a key that also lists manage_groups and groups", child,
         dict(permissions={"manage_group": True, "manage_groups": True, "groups": True})),
        ("a key on the top group", top, dict(permissions={"manage_group": True})),
        ("a key acting as a global holder", child,
         dict(permissions={"manage_group": True}, user=holder, override_user=True)),
    )
    try:
        for index, (what, group, kwargs) in enumerate(keys):
            _, token = ApiKey.create_for_group(
                group=group, name=f"{PREFIX}key_{tag}_{index}", **kwargs)
            opts.client.logout()
            opts.client.bearer = "apikey"
            opts.client.access_token = token
            opts.client.is_authenticated = True
            resp = _post(opts, group.pk, _theme("app_title", f"key-{index}"))
            assert resp.status_code == 200, \
                f"{what} must still save ordinary branding, got {resp.status_code}: " \
                f"{opts.client.last_response.body}"
            for key, payload in _sources():
                _refused(opts, group.pk, payload, f"{what}: {key}")
    finally:
        opts.client.logout()
        ApiKey.objects.filter(name__startswith=PREFIX).delete()


@th.django_unit_test("#11281: a refused host claim leaves the host resolving as before")
def test_refused_host_claim_does_not_brand_the_host(opts):
    from django.test import RequestFactory
    from objict import objict
    from mojo.apps.account.rest.bouncer.views import _resolve_group
    _restore(opts)
    _login(opts, "child_mgr")
    try:
        _refused(opts, opts.ids["child"], {"auth_domain": EVIL_HOST}, "claiming a host name")
    finally:
        opts.client.logout()

    # testserver is always an allowed host; the name under test is not.
    def resolve(**data):
        request = RequestFactory().get("/auth")
        request.get_host = lambda: EVIL_HOST
        request.DATA = objict(data)
        return _resolve_group(request)

    try:
        found = resolve()
        assert found is None, f"SECURITY: the refused claim still brands {EVIL_HOST} as {found}"
        found = resolve(group_uuid=f"{PREFIX}other_uuid")
        assert found is not None and found.pk == opts.ids["other"], \
            f"?group_uuid= must still choose the group on an unclaimed host, got {found}"
    finally:
        _forget_hosts()


# ---------------------------------------------------------------------------
# What keeps working
# ---------------------------------------------------------------------------

@th.django_unit_test("#11281: platform staff can set each source, and each change is logged once")
def test_global_holders_can_set_sources(opts):
    from mojo.apps.logit.models import Log
    child = opts.ids["child"]
    logs = Log.objects.filter(kind=LOG_KIND, model_id=child)
    for name in ("global_mg", "global_groups", "super"):
        _restore(opts)
        _login(opts, name)
        try:
            for key, payload in _sources(GOOD, GOOD_CSS, GOOD_HOST):
                before = logs.count()
                resp = _post(opts, child, payload)
                assert resp.status_code == 200, \
                    f"{name} must be able to set {key}, got {resp.status_code}: " \
                    f"{opts.client.last_response.body}"
                assert logs.count() == before + 1, \
                    f"{name}: setting {key} must leave one {LOG_KIND} row, got {logs.count() - before}"
                row = logs.order_by("-id").first()
                assert key in row.log and "gss-platform" in row.log, \
                    f"{name}: the log row must name {key} and its new value, got {row.log!r}"
            assert _stored_theme(child) == {"api_base": GOOD, "custom_css_url": GOOD_CSS} \
                and _row(child)["auth_domain"] == GOOD_HOST, f"{name}: stored {_row(child)}"
            before = logs.count()
            resp = _post(opts, child, _theme("app_title", "No source change"))
            assert resp.status_code == 200 and logs.count() == before, \
                f"{name}: an ordinary edit must not log a source change ({resp.status_code}, " \
                f"{logs.count() - before} rows)"
        finally:
            opts.client.logout()
    _restore(opts)


@th.django_unit_test("#11281: a manager can clear a stored source, and that is logged")
def test_manager_can_clear(opts):
    from mojo.apps.account.models import Group
    from mojo.apps.logit.models import Log
    child = opts.ids["child"]
    logs = Log.objects.filter(kind=LOG_KIND, model_id=child)
    _login(opts, "child_mgr")
    try:
        for what, payload, key in (
                ("api_base with an empty string", _theme("api_base", ""), "api_base"),
                ("api_base with null", _theme("api_base", None), "api_base"),
                ("custom_css_url with an empty string", _theme("custom_css_url", ""), "custom_css_url"),
                ("auth_domain with null", {"auth_domain": None}, "auth_domain")):
            _restore(opts, api_base=GOOD, custom_css_url=GOOD_CSS)
            Group.objects.filter(pk=child).update(auth_domain=GOOD_HOST)
            before = logs.count()
            resp = _post(opts, child, payload)
            assert resp.status_code == 200, \
                f"clearing {what} must work, got {resp.status_code}: {opts.client.last_response.body}"
            left = _row(child)["auth_domain"] if key == "auth_domain" else _stored_theme(child).get(key)
            assert not left, f"clearing {what} left {left!r} stored"
            assert logs.count() == before + 1, \
                f"clearing {what} must leave one {LOG_KIND} row, got {logs.count() - before}"
    finally:
        opts.client.logout()
        _restore(opts)


@th.django_unit_test("#11281: a manager's full form that repeats the stored values saves")
def test_repeating_stored_values_is_not_a_change(opts):
    from mojo.apps.account.models import Group
    child = opts.ids["child"]
    _restore(opts, api_base=GOOD, custom_css_url=GOOD_CSS)
    Group.objects.filter(pk=child).update(auth_domain=GOOD_HOST)
    _login(opts, "child_mgr")
    try:
        resp = _post(opts, child, {
            "name": f"{PREFIX}child", "auth_domain": GOOD_HOST,
            "metadata": {"__replace": True, "motto": "resent", "auth_config": {
                "theme": {"api_base": GOOD, "custom_css_url": GOOD_CSS, "app_title": "Acme"}}}})
        assert resp.status_code == 200, \
            f"repeating the stored values must save, got {resp.status_code}: {opts.client.last_response.body}"
        assert _stored_theme(child).get("app_title") == "Acme", f"the edit did not persist: {_row(child)}"
    finally:
        opts.client.logout()
        _restore(opts)


@th.django_unit_test("#11281: server code still stores a source")
def test_server_code_is_not_guarded(opts):
    from mojo.apps.account.models import Group
    _restore(opts)
    child = opts.ids["child"]
    try:
        group = Group.objects.get(pk=child)
        group.metadata = {"auth_config": {"theme": {"api_base": GOOD}}}
        group.save()
        group.auth_domain = GOOD_HOST
        group.save(update_fields=["auth_domain"])
        assert _stored_theme(child).get("api_base") == GOOD and _row(child)["auth_domain"] == GOOD_HOST, \
            f"a plain save must store both, got {_row(child)}"
    finally:
        _restore(opts)


# ---------------------------------------------------------------------------
# A save that overlaps a change by platform staff
# ---------------------------------------------------------------------------

def _overlapping_save(opts, payload, meanwhile, before_check):
    """A manager's REST save in this process, with `meanwhile()` run after the
    row was loaded: before the first permission check, or between it and the
    write."""
    from objict import objict
    from mojo.apps.account.models import Group, User
    from mojo.models import rest as mojo_rest
    pk = opts.ids["child"]
    stale = Group.objects.get(pk=pk)
    request = objict(
        user=User.objects.get(email=_email("child_mgr")), DATA=objict(payload),
        QUERY_PARAMS=objict(), method="POST", group=stale, bearer=None,
        ip="127.0.0.1", path=f"/api/group/{pk}", META={}, api_key=None,
        group_token=None)
    if before_check:
        meanwhile()
    else:
        write = stale.atomic_save

        def write_after():
            meanwhile()
            return write()
        stale.atomic_save = write_after
    token = mojo_rest.ACTIVE_REQUEST.set(request)
    try:
        stale.on_rest_save(request, request.DATA)
    finally:
        mojo_rest.ACTIVE_REQUEST.reset(token)


@th.django_unit_test("#11281: a manager's save already in flight cannot undo a change by platform staff")
def test_overlapping_save_is_refused(opts):
    from mojo import errors as merrors
    from mojo.apps.account.models import Group
    child = opts.ids["child"]
    staff = {"motto": "kept", "auth_config": {"theme": {"api_base": GOOD}}}

    def staff_changes():
        Group.objects.filter(pk=child).update(metadata=staff, auth_domain=GOOD_HOST)

    for stored in ("an older value", "nothing"):
        for before_check in (True, False):
            if stored == "nothing":
                _restore(opts)
            else:
                _restore(opts, api_base=EVIL)
                Group.objects.filter(pk=child).update(auth_domain=EVIL_HOST)
            refused = False
            try:
                _overlapping_save(opts, {"metadata": {"motto": "overlap"}}, staff_changes, before_check)
            except merrors.PermissionDeniedException:
                refused = True
            what = f"with {stored} stored first, staff saving {'before' if before_check else 'after'} the check"
            row = _row(child)
            assert row == {"metadata": staff, "auth_domain": GOOD_HOST}, \
                f"SECURITY: {what}, a manager's stale save undid the staff change: {row}"
            assert refused, f"{what}: the stale save must be refused, not dropped silently"
    _restore(opts)


@th.django_unit_test("#11281: a manager's clear cannot erase a value platform staff set meanwhile")
def test_overlapping_clear_is_refused(opts):
    from mojo import errors as merrors
    from mojo.apps.account.models import Group
    child = opts.ids["child"]
    older = {"api_base": EVIL, "custom_css_url": EVIL_CSS, "auth_domain": EVIL_HOST}
    newer = {"api_base": GOOD, "custom_css_url": GOOD_CSS, "auth_domain": GOOD_HOST}

    def store(values):
        theme = {key: values[key] for key in ("api_base", "custom_css_url")}
        Group.objects.filter(pk=child).update(
            metadata={"motto": "kept", "auth_config": {"theme": theme}},
            auth_domain=values["auth_domain"])

    try:
        for key, payload in _sources(None, None, None):
            for before_check in (True, False):
                _restore(opts)
                store(older)
                # Staff replace only this one: a stale copy of another would
                # be refused whatever the clear is judged by.
                staff = {**older, key: newer[key]}
                refused = False
                try:
                    _overlapping_save(opts, payload, lambda: store(staff), before_check)
                except merrors.PermissionDeniedException:
                    refused = True
                what = f"staff replacing {key} {'before' if before_check else 'after'} the check"
                row = _row(child)
                stored = {**_stored_theme(child), "auth_domain": row["auth_domain"]}
                assert stored == staff, \
                    f"SECURITY: with {what}, a manager's clear erased the staff value: {row}"
                assert refused, f"with {what}, the stale clear must be refused, not dropped silently"
                # Sent again on fresh data, the same clear passes.
                _overlapping_save(opts, payload, lambda: None, before_check)
                row = _row(child)
                left = row["auth_domain"] if key == "auth_domain" else _stored_theme(child).get(key)
                assert not left, f"a fresh clear of {key} must pass, got {row}"
    finally:
        _restore(opts)
