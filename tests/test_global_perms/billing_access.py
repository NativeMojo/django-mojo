"""Billing permission and sign-in protection (maestro #14848).

Rules: docs/django_developer/billing/access.md. Everything that goes over HTTP
here is a real request to the running server.
"""
import time
import uuid as _uuid
from types import SimpleNamespace

from testit import helpers as th

TESTIT_TIER = "framework"

PASSWORD = "Bill##access99"
STAFF = ("billing", "view_billing", "manage_billing", "record_payments",
         "refund_payments", "approve_money", "configure_billing")
# Projects already use these two on group members for their own pages.
SHARED = ("billing", "view_billing")
CUSTOMER = ("view_account_billing", "pay_account_billing", "change_account_plan")


def _user(tag, perms=None, superuser=False):
    from mojo.apps.account.models import User
    email = f"billacc_{tag}_{_uuid.uuid4().hex[:8]}@globalperms.test"
    user = User.objects.create_user(username=email, email=email, password=PASSWORD)
    user.is_active = True
    user.is_email_verified = True
    user.requires_mfa = False
    user.is_superuser = superuser
    user.permissions = dict(perms or {})
    user.save()
    return user


def _member(group, user, perms=None):
    from mojo.apps.account.models import GroupMember
    row, _ = GroupMember.objects.get_or_create(user=user, group=group)
    row.permissions = dict(perms or {})
    row.is_active = True
    row.save()
    return row


def _login(opts, user):
    from mojo.decorators.limits import clear_rate_limits
    clear_rate_limits(ip="127.0.0.1", key="login")
    opts.client.logout()
    assert opts.client.login(user.username, PASSWORD), \
        f"login failed for {user.username}: {opts.client.last_response.body}"


@th.django_unit_setup()
def setup_billing_access(opts):
    from mojo.apps.account.models import Group, User
    User.objects.filter(email__startswith="billacc_").delete()
    Group.objects.filter(name__startswith="billacc_").delete()
    opts.admin = _user("admin", {"manage_users": True, "manage_groups": True})
    opts.root = _user("root", superuser=True)
    opts.approver = _user("approver", {"approve_money": True})
    opts.plain = _user("plain")
    suffix = _uuid.uuid4().hex[:8]
    opts.parent = Group.objects.create(name=f"billacc_parent_{suffix}", kind="organization")
    opts.child = Group.objects.create(
        name=f"billacc_child_{suffix}", kind="organization", parent=opts.parent)


# -- staff permissions on the user record ------------------------------------

@th.django_unit_test("billing: a user admin cannot grant any staff billing permission")
def test_admin_cannot_grant_staff(opts):
    from mojo.apps.account.models import User
    _login(opts, opts.admin)
    for target in (opts.plain, opts.admin):
        for name in STAFF:
            resp = opts.client.post(f"/api/user/{target.pk}", {"permissions": {name: True}})
            assert resp.status_code == 403, \
                f"user admin granting {name} to {target.pk} must be 403, got {resp.status_code}"
            stored = User.objects.get(pk=target.pk).permissions
            assert not stored.get(name), f"{name} was stored despite the refusal: {stored}"


@th.django_unit_test("billing: a user admin cannot remove one, and an unchanged value is ignored")
def test_admin_cannot_remove_but_noop_passes(opts):
    from mojo.apps.account.models import User
    target = _user("noop", {"refund_payments": True})
    _login(opts, opts.admin)
    resp = opts.client.post(f"/api/user/{target.pk}", {"permissions": {"refund_payments": False}})
    assert resp.status_code == 403, f"removal must be 403, got {resp.status_code}"
    resp = opts.client.post(f"/api/user/{target.pk}", {
        "first_name": "Renamed",
        "permissions": {"refund_payments": True, "approve_money": False, "view_logs": True}})
    assert resp.status_code == 200, \
        f"unchanged billing values must not block an ordinary edit, got {resp.status_code}: {resp.json}"
    target = User.objects.get(pk=target.pk)
    assert target.permissions.get("refund_payments") is True, "the existing grant must survive"
    assert target.permissions.get("view_logs") is True, "the ordinary permission must be saved"
    assert "approve_money" not in target.permissions, "an unchanged false must not be stored"


@th.django_unit_test("billing: a superuser can grant one, and it raises an incident event")
def test_superuser_grants_and_reports(opts):
    from mojo.apps.account.models import User
    from mojo.apps.incident.models import Event
    target = _user("granted")
    _login(opts, opts.root)
    resp = opts.client.post(f"/api/user/{target.pk}", {"permissions": {"manage_billing": True}})
    assert resp.status_code == 200, f"superuser grant must work, got {resp.status_code}: {resp.json}"
    assert User.objects.get(pk=target.pk).permissions.get("manage_billing") is True, \
        "the superuser's grant must be stored"
    events = Event.objects.filter(category="permission:billing_changed", model_id=target.pk)
    assert events.exists(), "granting a staff billing permission must be reported"


@th.django_unit_test("billing: the Assistant permission tool follows the same rule")
def test_assistant_permission_tool(opts):
    from mojo.apps.account.models import User
    from mojo.apps.assistant.services.tools.users import _tool_update_user_permission as tool
    target = _user("tool", {"record_payments": True})
    for action, name in (("add", "refund_payments"), ("remove", "record_payments")):
        result = tool({"user_id": target.pk, "permission": name, "action": action}, opts.admin)
        assert "error" in result, f"{action} {name} by a user admin must be refused: {result}"
    stored = User.objects.get(pk=target.pk).permissions
    assert stored == {"record_payments": True}, f"nothing may change on refusal: {stored}"
    result = tool({"user_id": target.pk, "permission": "refund_payments", "action": "add"}, opts.root)
    assert result.get("ok"), f"a superuser must be able to grant through the tool: {result}"


@th.django_unit_test("billing: the bare term covers view and manage only")
def test_domain_term(opts):
    user = _user("term", {"billing": True})
    assert user.has_permission("view_billing") and user.has_permission("manage_billing"), \
        "billing must cover view_billing and manage_billing"
    for name in ("record_payments", "refund_payments", "approve_money", "configure_billing"):
        assert not user.has_permission(name), f"billing must not imply {name}"


# -- group members and group keys --------------------------------------------

@th.django_unit_test("billing: staff permissions cannot be given to a group member")
def test_member_floor(opts):
    from mojo.apps.account.models import GroupMember
    row = _member(opts.child, opts.plain)
    for actor in (opts.admin, opts.root):
        _login(opts, actor)
        for name in STAFF:
            if name in SHARED:
                continue
            resp = opts.client.post(f"/api/group/member/{row.pk}", {"permissions": {name: True}})
            assert resp.status_code == 403, \
                f"{name} on a member must be refused, got {resp.status_code}"
    assert not GroupMember.objects.get(pk=row.pk).permissions, "no staff permission may be stored"
    for name in STAFF:
        row.permissions = {name: True}
        held = row.has_permission(name)
        assert held is (name in SHARED), \
            f"a stored {name} on a member row must {'still' if name in SHARED else 'never'} count"
    row.permissions = {"billing": True}
    assert not row.has_permission("manage_billing"), "a member's billing must not reach manage_billing"


@th.django_unit_test("billing: group API keys cannot hold staff or customer billing permissions")
def test_api_key_floor(opts):
    from mojo import errors as merrors
    from mojo.apps.account.models import ApiKey
    _login(opts, opts.root)
    blocked = [name for name in STAFF + CUSTOMER if name not in SHARED]
    for name in blocked:
        resp = opts.client.post("/api/group/apikey", {
            "group": opts.child.pk, "name": f"billacc {name}", "permissions": {name: True}})
        assert resp.status_code == 403, f"a key holding {name} must be refused, got {resp.status_code}"
        try:
            ApiKey.create_for_group(opts.child, "billacc direct", permissions={name: True})
        except merrors.PermissionDeniedException:
            pass
        else:
            raise AssertionError(f"create_for_group must refuse {name}")
        assert not ApiKey(group=opts.child, permissions={name: True}).has_permission(name), \
            f"a stored {name} on a key must never count"
    assert not ApiKey(group=opts.child, permissions={"billing": True}).has_permission("manage_billing"), \
        "a key's billing must not reach manage_billing"
    assert not ApiKey.objects.filter(group=opts.child).exists(), "no refused key may be stored"


# -- customer permissions ----------------------------------------------------

def _grant_customer(opts, actor, row, name="view_account_billing"):
    _login(opts, actor)
    return opts.client.post(
        f"/api/group/member/{row.pk}", {"permissions": {name: True}}).status_code


@th.django_unit_test("billing: customer permissions need billing staff or a direct holder")
def test_customer_grant_rule(opts):
    from mojo.apps.account.models import GroupMember
    row = _member(opts.child, _user("customer"))
    manage = {"manage_group": True, "manage_members": True}
    holder = {**manage, "view_account_billing": True}

    parent_manager = _user("parentmgr")
    _member(opts.parent, parent_manager, holder)
    manager = _user("manager")
    _member(opts.child, manager, manage)
    for label, actor in (("global user and group admin", opts.admin),
                         ("parent manager who holds it on the parent", parent_manager),
                         ("direct manager without it", manager)):
        status = _grant_customer(opts, actor, row)
        assert status == 403, f"{label} must not grant customer billing, got {status}"
    assert not GroupMember.objects.get(pk=row.pk).permissions, "a refused grant must store nothing"

    direct = _user("direct")
    _member(opts.child, direct, holder)
    status = _grant_customer(opts, direct, row)
    assert status == 200, f"a direct manager who holds it must be able to grant it, got {status}"
    status = _grant_customer(opts, direct, row, "pay_account_billing")
    assert status == 403, f"holding view must not allow granting pay, got {status}"

    staff = _user("staff", {"manage_billing": True, "manage_groups": True})
    status = _grant_customer(opts, staff, row, "pay_account_billing")
    assert status == 200, f"global billing staff must be able to grant it, got {status}"


@th.django_unit_test("billing: an existing customer row cannot be handed to someone else")
def test_customer_row_cannot_be_repointed(opts):
    from mojo.apps.account.models import GroupMember
    owner = _user("rowowner")
    row = _member(opts.child, owner, {"pay_account_billing": True})
    taker = _user("taker")
    _login(opts, opts.admin)
    resp = opts.client.post(f"/api/group/member/{row.pk}", {"user": taker.pk})
    assert resp.status_code == 403, f"moving a paying member row must be 403, got {resp.status_code}"
    assert GroupMember.objects.get(pk=row.pk).user_id == owner.pk, "the row must keep its person"
    # A permission change in the same body saves early; it must not slip the move past the check.
    _login(opts, taker)
    _member(opts.child, taker, {"manage_group": True})
    _member(opts.parent, taker, {"manage_group": True})
    for body in ({"user": taker.pk, "permissions": {"harmless": True}},
                 {"user": taker.pk, "is_active": False, "permissions": {"harmless": True}},
                 {"group": opts.parent.pk, "permissions": {"harmless": True}}):
        resp = opts.client.post(f"/api/group/member/{row.pk}", body)
        stored = GroupMember.objects.get(pk=row.pk)
        assert (stored.user_id, stored.group_id) == (owner.pk, opts.child.pk), \
            f"{list(body)} moved a paying member row (HTTP {resp.status_code})"
        assert resp.status_code == 403, f"{list(body)} must be 403, got {resp.status_code}: {resp.json}"
        assert "harmless" not in stored.permissions, "a refused move must store nothing"
    _login(opts, opts.admin)
    GroupMember.objects.filter(pk=row.pk).update(is_active=False)
    resp = opts.client.post(f"/api/group/member/{row.pk}", {"is_active": True})
    assert resp.status_code == 403, f"reactivating it is a grant and must be 403, got {resp.status_code}"
    resp = opts.client.post(f"/api/group/member/{row.pk}", {"permissions": {"pay_account_billing": False}})
    assert resp.status_code == 200, f"a group admin must be able to remove access, got {resp.status_code}"


@th.django_unit_test("billing: a stale member save cannot bring back a removed customer permission")
def test_stale_member_save(opts):
    import objict
    from mojo import errors as merrors
    from mojo.apps.account.models import GroupMember
    from mojo.models.rest import ACTIVE_REQUEST
    manager = _user("stalemgr")
    stale = _member(opts.child, manager, {"manage_group": True, "pay_account_billing": True})
    GroupMember.objects.filter(pk=stale.pk).update(permissions={"manage_group": True})
    request = objict.objict(user=manager, DATA=objict.objict(), method="POST", META={})
    token = ACTIVE_REQUEST.set(request)
    try:
        with th.assert_raises(merrors.PermissionDeniedException):
            stale.set_permissions({"harmless": True})
    finally:
        ACTIVE_REQUEST.reset(token)
    stored = GroupMember.objects.get(pk=stale.pk).permissions
    assert stored == {"manage_group": True}, f"the removed permission came back: {stored}"


@th.django_unit_test("billing: the Assistant invite tool cannot grant billing permissions")
def test_assistant_invite_tool(opts):
    from mojo.apps.account.models import GroupMember
    from mojo.apps.assistant.services.tools.groups import _tool_invite_to_group as tool
    invitee = _user("invitee")
    for name in ("manage_billing", "pay_account_billing"):
        result = tool({"group_id": opts.child.pk, "email": invitee.email, "permissions": [name]}, opts.admin)
        assert "error" in result, f"inviting with {name} must be refused: {result}"
    assert not GroupMember.objects.filter(user=invitee, group=opts.child).exists(), \
        "a refused invite must not add the member"


# -- sign-in details of billing staff ----------------------------------------

@th.django_unit_test("billing: a user admin cannot change how billing staff or a superuser signs in")
def test_admin_cannot_take_over_login(opts):
    from mojo.apps.account.models import User
    superuser = _user("target_root", superuser=True)
    _login(opts, opts.admin)
    for target in (opts.approver, superuser):
        before = User.objects.get(pk=target.pk)
        bodies = (
            {"new_password": "Taken##over12345"},
            {"email": f"billacc_taken_{_uuid.uuid4().hex[:6]}@globalperms.test"},
            {"username": f"billacc_taken_{_uuid.uuid4().hex[:6]}"},
            {"phone_number": "+15555550147"},
            {"requires_mfa": True},
            {"is_email_verified": False},
            {"change_username": {"username": f"billacc_act_{_uuid.uuid4().hex[:6]}"}},
            {"disable_totp": True},
            {"confirm_totp": {"code": "000000"}},
            {"regenerate_totp_codes": {"code": "000000"}},
            {"send_invite": True},
        )
        for body in bodies:
            resp = opts.client.post(f"/api/user/{target.pk}", body)
            assert resp.status_code == 403, \
                f"{list(body)} on protected user must be 403, got {resp.status_code}"
        for route in ("reset", "temporary"):
            resp = opts.client.post(f"/api/account/admin/user/password/{route}", {"user": target.pk})
            assert resp.status_code == 403, f"password/{route} must be 403, got {resp.status_code}"
        after = User.objects.get(pk=target.pk)
        for field in ("password", "email", "username", "phone_number", "requires_mfa",
                      "is_email_verified", "auth_key"):
            assert getattr(before, field) == getattr(after, field), f"{field} changed despite the refusal"


@th.django_unit_test("billing: other edits, the person themself and a superuser still work")
def test_allowed_login_changes(opts):
    _login(opts, opts.admin)
    resp = opts.client.post(f"/api/user/{opts.approver.pk}", {"first_name": "Avery"})
    assert resp.status_code == 200, f"an ordinary edit must still work, got {resp.status_code}: {resp.json}"
    resp = opts.client.post(f"/api/user/{opts.plain.pk}", {"requires_mfa": False, "new_password": PASSWORD + "a"})
    assert resp.status_code == 200, f"an ordinary user stays manageable, got {resp.status_code}: {resp.json}"

    person = _user("self", {"approve_money": True})
    _login(opts, person)
    resp = opts.client.post(f"/api/user/{person.pk}", {
        "current_password": PASSWORD, "new_password": PASSWORD + "b"})
    assert resp.status_code == 200, f"their own password must stay changeable, got {resp.status_code}: {resp.json}"
    _login(opts, opts.root)
    resp = opts.client.post(f"/api/user/{person.pk}", {"new_password": PASSWORD + "c"})
    assert resp.status_code == 200, f"a superuser must be able to reset it, got {resp.status_code}: {resp.json}"


@th.django_unit_test("billing: passkeys, linked accounts and personal keys of billing staff are protected")
def test_signin_methods_protected(opts):
    from mojo.apps.account.models import Passkey, UserAPIKey
    from mojo.apps.account.models.oauth import OAuthConnection
    tag = _uuid.uuid4().hex
    passkey = Passkey.objects.create(
        user=opts.approver, token="x", credential_id=tag, rp_id="localhost", is_enabled=False)
    link = OAuthConnection.objects.create(
        user=opts.approver, provider="google", provider_uid=tag, is_active=False)
    created = UserAPIKey.create_for_user(opts.approver, label="billacc")
    UserAPIKey.objects.filter(pk=created.id).update(is_active=False)
    _login(opts, opts.admin)
    for path, body in ((f"/api/account/passkeys/{passkey.pk}", {"is_enabled": True}),
                       (f"/api/account/oauth_connection/{link.pk}", {"is_active": True}),
                       (f"/api/account/api_keys/{created.id}", {"is_active": True})):
        resp = opts.client.post(path, body)
        assert resp.status_code == 403, f"changing {path} must be 403, got {resp.status_code}"
    for path in (f"/api/account/passkeys/{passkey.pk}", f"/api/account/oauth_connection/{link.pk}"):
        resp = opts.client.delete(path)
        assert resp.status_code == 403, f"deleting {path} must be 403, got {resp.status_code}"
    passkey.refresh_from_db()
    link.refresh_from_db()
    assert not passkey.is_enabled and not link.is_active, "a refused change must store nothing"
    assert not UserAPIKey.objects.get(pk=created.id).is_active, "the personal key must stay off"


@th.django_unit_test("billing: a stale account save cannot bring back a removed grant")
def test_stale_save_keeps_stored_staff_permissions(opts):
    import objict
    from mojo.apps.account.models import User
    from mojo.models.rest import ACTIVE_REQUEST
    target = _user("stale", {"refund_payments": True})
    stale = User.objects.get(pk=target.pk)
    User.objects.filter(pk=target.pk).update(permissions={"approve_money": True})
    request = objict.objict(user=opts.admin, DATA=objict.objict(), method="POST", META={})
    token = ACTIVE_REQUEST.set(request)
    try:
        stale.on_rest_save(request, {"first_name": "Stale"})
    finally:
        ACTIVE_REQUEST.reset(token)
    stored = User.objects.get(pk=target.pk).permissions
    assert stored == {"approve_money": True}, \
        f"the stored staff permissions must win over a stale copy, got {stored}"


# -- person and recent-login checks, and stored request bodies ----------------

def _token_request(user, auth_time=None, **extra):
    from mojo.apps.account.utils.jwtoken import JWToken
    claims = {"uid": user.pk}
    if auth_time is not None:
        claims["auth_time"] = auth_time
    token = JWToken(user.get_auth_key()).create(**claims).access_token
    base = dict(user=user, bearer="bearer", auth_token=SimpleNamespace(token=token), META={})
    base.update(extra)
    return SimpleNamespace(**base)


@th.django_unit_test("billing: only a directly signed-in person passes the person check")
def test_person_check(opts):
    from mojo.apps.account.services import person_session
    now = int(time.time())
    assert person_session.is_person(_token_request(opts.plain, now)), "a signed-in person must pass"
    for extra in ({"api_key": object()}, {"group_token": object()},
                  {"oauth_grant": object()}, {"assistant_delegated": True}):
        assert not person_session.is_person(_token_request(opts.plain, now, **extra)), \
            f"{list(extra)} must not count as a person"
    assert not person_session.is_person(None), "no request is not a person"


@th.django_unit_test("billing: the recent-login check needs a real login in the last 15 minutes")
def test_recent_login_check(opts):
    from mojo import errors as merrors
    from mojo.apps.account.services.person_session import require_recent_login
    now = int(time.time())
    require_recent_login(_token_request(opts.plain, now - 60))
    for label, auth_time in (("old", now - 901), ("missing", None), ("future", now + 3600)):
        try:
            require_recent_login(_token_request(
                opts.plain, auth_time, META={"HTTP_X_MOJO_TEST_FRESH_AUTH_WINDOW": "0"}))
        except merrors.ReauthRequiredException:
            continue
        raise AssertionError(f"a token with {label} auth_time must need a new login")
    try:
        require_recent_login(_token_request(opts.plain, now, api_key=object()))
    except merrors.PermissionDeniedException:
        return
    raise AssertionError("an API key must be refused, not treated as recent")


@th.django_unit_test("billing: billing paths are masked in logs and incidents")
def test_billing_bodies_masked(opts):
    from mojo.helpers.request import API_ROOT, is_host_sensitive, sensitive_body_label
    for path in ("billing", "billing/", "billing/my/pay/abc", "billing/link/open"):
        request = SimpleNamespace(path=f"{API_ROOT}/{path}", method="POST")
        assert sensitive_body_label(request) == "billing", f"{path} must be masked in request logs"
        assert is_host_sensitive(request), f"{path} must be masked in incidents"
    other = SimpleNamespace(path=f"{API_ROOT}/billings", method="POST")
    assert sensitive_body_label(other) != "billing", "only whole path segments may match"
