"""A group API key gives out member permissions by the same map as a member.

MEMBER_PERMS_PROTECTION names what the granter must hold. A key that manages
members must hold it too, on every path that writes member permissions. Both
maps are judged in the group the member or key ends up in, also on a move.

The maps are set on the live server with th.server_settings, which is legal only
in this serial, opt-in package. Assertions go through opts.client only.
"""
import uuid as _uuid
from testit import helpers as th

FREE, HELD, GLOBAL = "itest_ksg_free", "itest_ksg_held", "itest_ksg_global"
NEEDS = "itest_ksg_needs"
MAP = {HELD: NEEDS, GLOBAL: "sys.manage_users"}
PWORD = "Ksg##grant99"


def _user(tag, name, *perms):
    from mojo.apps.account.models import User
    email = f"ksg_{name}_{tag}@globalperms.test"
    user = User.objects.create_user(username=email, email=email, password=PWORD)
    user.is_active = user.is_email_verified = True
    user.requires_mfa = False
    user.permissions = {perm: True for perm in perms}
    user.save()
    return user


@th.django_unit_setup()
def setup_key_session_grants(opts):
    from mojo.apps.account.models import Group, GroupMember, Setting
    for key in ("MEMBER_PERMS_PROTECTION", "APIKEY_PERMS_PROTECTION"):
        Setting.remove(key)
    opts.tag = tag = _uuid.uuid4().hex[:8]
    opts.group = Group.objects.create(name=f"ksg_{tag}", kind="organization")
    opts.child = Group.objects.create(name=f"ksg_child_{tag}", kind="organization", parent=opts.group)
    opts.other = Group.objects.create(name=f"ksg_other_{tag}", kind="organization")
    opts.manager, opts.admin = _user(tag, "manager"), _user(tag, "admin", "manage_groups")
    GroupMember.objects.create(user=opts.manager, group=opts.group,
                               permissions={"manage_group": True, NEEDS: True})
    GroupMember.objects.create(user=opts.manager, group=opts.other, permissions={"manage_group": True})
    opts.target = GroupMember.objects.create(user=_user(tag, "target"), group=opts.group)


def _sign_in(opts, user):
    from mojo.decorators.limits import clear_rate_limits
    clear_rate_limits(ip="127.0.0.1", key="login")
    opts.client.logout()
    assert opts.client.login(user.email, PWORD), f"login failed: {opts.client.last_response.body}"


def _use_key(opts, *perms, **fields):
    from mojo.apps.account.models import ApiKey
    _key, token = ApiKey.create_for_group(
        opts.group, "ksg caller", permissions={perm: True for perm in perms}, **fields)
    opts.client.logout()
    opts.client.access_token, opts.client.bearer = token, "apikey"
    opts.client.is_authenticated = True


def _edit(opts, perm, value=True, stored=None):
    """Post one permission on the target member. Returns (status, stored permissions)."""
    from mojo.apps.account.models import GroupMember
    rows = GroupMember.objects.filter(pk=opts.target.pk)
    rows.update(permissions=stored or {})
    resp = opts.client.post(f"/api/group/member/{opts.target.pk}", {"permissions": {perm: value}})
    return resp.status_code, rows.get().permissions


def _invite(opts, perm):
    from mojo.apps.account.models import GroupMember, User
    email = f"ksg_new_{_uuid.uuid4().hex[:8]}@globalperms.test"
    resp = opts.client.post("/api/group/member/invite", {
        "group": opts.group.pk, "email": email, "permissions": {perm: True}})
    row = GroupMember.objects.filter(user__email=email, group=opts.group).first()
    found = (resp.status_code, row.permissions if row else {})
    User.objects.filter(email=email).delete()
    return found


@th.django_unit_test("key session grants: a key gives a protected member permission only when it meets the map")
def test_key_answers_to_the_member_map(opts):
    try:
        with th.server_settings(MEMBER_PERMS_PROTECTION=MAP):
            for who, perms, allowed in (
                    ("a key that manages members", ("groups",), {FREE}),
                    ("a key with manage_users", ("manage_users", "manage_group"), {FREE}),
                    ("a key that also holds what the map asks", ("manage_groups", NEEDS), {FREE, HELD}),
                    ("a key that names the global permission", ("groups", "users", "sys.manage_users"), {FREE})):
                _use_key(opts, *perms)
                for perm in (FREE, HELD, GLOBAL):
                    for how, call in (("edit", _edit), ("invite", _invite)):
                        status, stored = call(opts, perm)
                        assert bool(stored.get(perm)) == (perm in allowed), \
                            f"{who}, {how} {perm}: {status}, stored {stored}"
                        assert (status == 200) == (perm in allowed), f"{who}, {how} {perm}: {status}"
            _use_key(opts, "groups")
            status, stored = _edit(opts, GLOBAL, False, {GLOBAL: True})
            assert status == 403 and stored == {GLOBAL: True}, f"nor does it take one away: {status} {stored}"
            _sign_in(opts, opts.manager)
            assert _edit(opts, HELD)[0] == 200, "a member who meets the map is not affected"
            _sign_in(opts, opts.admin)
            assert _edit(opts, GLOBAL)[0] == 200, "nor is a platform administrator"
    finally:
        opts.client.logout()


@th.django_unit_test("key session grants: moving a member with a protected permission needs the right to give it there")
def test_move_a_member(opts):
    from mojo.apps.account.models import GroupMember
    rows = GroupMember.objects.filter(pk=opts.target.pk)

    def move(who, held, to, moved):
        rows.update(permissions=held, group=opts.group)
        resp = opts.client.post(f"/api/group/member/{opts.target.pk}", {"group": to.pk})
        row = rows.get()
        assert (resp.status_code, row.group_id) == ((200, to.pk) if moved else (403, opts.group.pk)), \
            f"{who}, member with {held}, to {to.name}: {resp.status_code}, group {row.group_id}"
        assert row.permissions == held, f"{who}: the permissions stay as they were: {row.permissions}"

    try:
        with th.server_settings(MEMBER_PERMS_PROTECTION=MAP):
            for who, perms, held, moved in (
                    ("a key that manages members", ("groups",), {FREE: True, HELD: False}, True),
                    ("a key that manages members", ("groups",), {FREE: True, HELD: True}, False),
                    ("a key that manages the group", ("manage_group",), {FREE: True}, True),
                    ("a key that also holds what the map asks", ("groups", NEEDS), {HELD: True}, True),
                    ("the same with manage_group", ("manage_group", NEEDS), {HELD: True}, True)):
                _use_key(opts, *perms)
                move(who, held, opts.child, moved)
            _sign_in(opts, opts.manager)
            who = "a manager of both groups"
            move(who, {FREE: True, HELD: False}, opts.other, True)
            move(who, {HELD: True}, opts.child, True)
            move(who, {HELD: True}, opts.other, False)
            move(who, {GLOBAL: True}, opts.child, False)
            _use_key(opts, "manage_group", user=opts.manager, override_user=True)
            move("a key that acts as them", {HELD: True}, opts.child, True)
            move("a key that acts as them", {GLOBAL: True}, opts.child, False)
            _sign_in(opts, opts.admin)
            move("a platform administrator", {GLOBAL: True}, opts.other, True)
    finally:
        rows.update(permissions={}, group=opts.group)
        opts.client.logout()


@th.django_unit_test("key session grants: a key that acts as a person gives out what that person may")
def test_key_acting_as_a_person(opts):
    try:
        with th.server_settings(MEMBER_PERMS_PROTECTION=MAP):
            _use_key(opts, user=opts.manager, override_user=True)
            assert _edit(opts, HELD)[0] == 200, "the person meets the map in this group"
            status, stored = _edit(opts, GLOBAL)
            assert status == 403 and not stored, f"the person does not: {status} {stored}"
    finally:
        opts.client.logout()


@th.django_unit_test("key session grants: with an unreadable map a key gives nothing, an administrator still can")
def test_unreadable_map(opts):
    try:
        with th.server_settings(MEMBER_PERMS_PROTECTION={HELD: []}):
            _use_key(opts, "groups")
            assert _edit(opts, FREE)[0] == 403, "nobody knows what was protected"
            _sign_in(opts, opts.admin)
            assert _edit(opts, FREE)[0] == 200, "a platform administrator can still work"
    finally:
        opts.client.logout()


@th.django_unit_test("key session grants: a new or moved key is judged by its own group, in any field order")
def test_key_map_uses_the_final_group(opts):
    from mojo.apps.account.models import ApiKey
    here, there = opts.group, opts.other
    try:
        with th.server_settings(APIKEY_PERMS_PROTECTION={HELD: NEEDS}):
            _sign_in(opts, opts.manager)
            perms = {"permissions": {HELD: True}}
            for body in ({"group": here.pk, **perms, "group_id": there.pk},
                         {"group": here.pk, "group_id": there.pk, **perms},
                         {"group_id": here.pk, **perms, "group": there.pk}):
                resp = opts.client.post("/api/group/apikey", {"name": "ksg made", **body})
                assert not ApiKey.objects.filter(group=there, name="ksg made").exists(), \
                    f"{list(body)}: they may not give it there, got {resp.status_code}"
            ApiKey.objects.filter(name="ksg made").delete()
            resp = opts.client.post("/api/group/apikey", {"name": "ksg here", "group": here.pk, **perms})
            assert resp.status_code == 200, f"in the group where they may: {opts.client.last_response.body}"
            key, _ = ApiKey.create_for_group(there, "ksg there")
            for body in ({"group": here.pk, **perms, "group_id": there.pk},
                         {"group_id": here.pk, **perms, "group": there.pk}):
                opts.client.post(f"/api/group/apikey/{key.pk}", body)
                key.refresh_from_db()
                assert key.permissions == {}, f"{list(body)}: judged in a group the key is not in"
            key = ApiKey.objects.get(group=here, name="ksg here")
            for group in (opts.child, here):
                resp = opts.client.post(f"/api/group/apikey/{key.pk}", {"group": group.pk})
                key.refresh_from_db()
                assert (resp.status_code, key.group_id) == (200, group.pk), \
                    f"it moves where they may give it: {resp.status_code}, group {key.group_id}"
            resp = opts.client.post(f"/api/group/apikey/{key.pk}", {"group": there.pk})
            key.refresh_from_db()
            assert (resp.status_code, key.group_id) == (403, here.pk), \
                f"and it stays there: {resp.status_code}, group {key.group_id}"
    finally:
        opts.client.logout()
        ApiKey.objects.filter(group__in=[here, there, opts.child]).delete()
