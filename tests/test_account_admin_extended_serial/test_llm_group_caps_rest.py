"""The generic /api/settings endpoint refuses LLM_GROUP_CAPS (maestro #12678).

A group member holding manage_settings may write their group's ordinary
settings, but never the group's monthly AI cap: the key is protected in every
scope and only llm_safety.set_group_caps writes it. Opt-in and serial because
it drives /api/settings with a real protected key.
"""
import json
import uuid

from testit import helpers as th

PREFIX = "lgcr_"
PASSWORD = "Lgcr##cap99"
KEY = "LLM_GROUP_CAPS"


def _user(name, **attrs):
    from mojo.apps.account.models import User
    email = f"{PREFIX}{name}@account.test"
    user = User.objects.create_user(username=email, email=email, password=PASSWORD)
    user.is_active = True
    user.is_email_verified = True
    user.requires_mfa = False
    for field, value in attrs.items():
        setattr(user, field, value)
    user.save()
    return user


def _login(opts, name):
    opts.client.logout()
    assert opts.client.login(f"{PREFIX}{name}@account.test", PASSWORD), \
        f"login failed for {name}: {opts.client.last_response.body}"


@th.django_unit_setup()
def setup_llm_group_caps_rest(opts):
    from mojo.apps.account.models import Group, GroupMember, Setting, User

    groups = Group.objects.filter(name__startswith=PREFIX)
    Setting.objects.filter(key__in=(KEY, "LGCR_PLAIN"), group__in=groups).delete()
    Setting.objects.filter(key=KEY, group=None).delete()
    groups.delete()
    User.objects.filter(email__startswith=PREFIX).delete()
    opts.admin = _user("admin", is_superuser=True)
    manager = _user("manager")
    group = Group.objects.create(
        name=f"{PREFIX}own_{uuid.uuid4().hex[:8]}", kind="organization", is_active=True)
    group.add_member(manager)
    GroupMember.objects.get(group=group, user=manager).add_permission("manage_settings")
    opts.group_id = group.pk


@th.django_unit_test("a group's manage_settings holder writes ordinary settings but not its AI cap")
def test_member_rest_create_refused(opts):
    from mojo.apps.account.models import Setting

    _login(opts, "manager")
    try:
        plain = opts.client.post("/api/settings", json={
            "key": "LGCR_PLAIN", "value": "1", "group": opts.group_id})
        assert plain.status_code == 200, \
            f"the member must be able to write an ordinary group setting (the control), " \
            f"got {plain.status_code}: {plain.body}"
        lifted = json.dumps({"lgcr_chat": {"requests_month": 999999}})
        resp = opts.client.post("/api/settings", json={
            "key": KEY, "value": lifted, "group": opts.group_id})
        assert resp.status_code == 403, \
            f"a group manager wrote their own group's AI cap: {resp.status_code} {resp.body}"
        assert not Setting.objects.filter(key=KEY, group_id=opts.group_id).exists(), \
            "the refused POST must not persist a cap row"
    finally:
        opts.client.logout()


@th.django_unit_test("generic REST cannot update or delete a group's AI cap row")
def test_member_rest_update_delete_refused(opts):
    from mojo.apps.account.models import Setting
    from mojo.apps.account.services import llm_safety

    caps = {"lgcr_chat": {"requests_month": 3}}
    llm_safety.set_group_caps(opts.admin, caps, group_id=opts.group_id)
    row = Setting.objects.get(key=KEY, group_id=opts.group_id)
    lifted = json.dumps({"lgcr_chat": {"requests_month": 999999}})
    for name in ("manager", "admin"):
        _login(opts, name)
        try:
            updated = opts.client.post(
                f"/api/settings/{row.pk}", json={"value": lifted, "group": opts.group_id})
            deleted = opts.client.delete(f"/api/settings/{row.pk}?group={opts.group_id}")
        finally:
            opts.client.logout()
        assert updated.status_code == 403, \
            f"{name} updated a group's AI cap over REST: {updated.status_code} {updated.body}"
        assert deleted.status_code == 403, \
            f"{name} deleted a group's AI cap over REST: {deleted.status_code} {deleted.body}"
    stored = Setting.objects.get(pk=row.pk)
    assert json.loads(stored.value) == caps, \
        f"refused REST writes must leave the cap as the admin set it, got {stored.value!r}"


@th.django_unit_test("generic REST refuses the install-wide AI cap even for a superuser")
def test_superuser_rest_install_row_refused(opts):
    from mojo.apps.account.models import Setting

    _login(opts, "admin")
    try:
        resp = opts.client.post("/api/settings", json={
            "key": KEY, "value": json.dumps({"lgcr_chat": {"requests_month": 1}})})
    finally:
        opts.client.logout()
    assert resp.status_code == 403, \
        f"generic REST wrote the install-wide AI cap: {resp.status_code} {resp.body}"
    assert not Setting.objects.filter(key=KEY, group=None).exists(), \
        "the refused POST must not persist the install cap row"
