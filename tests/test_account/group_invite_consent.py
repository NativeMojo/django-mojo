"""
#8764: an invite never makes anyone a member until they accept it, and never
shows the inviter anything about the person.

Before the fix POST group/member/invite added any platform account to the
manager's group at once and answered with that person's name, email, phone and
date of birth.
"""
import json
import uuid as _uuid

from testit import helpers as th

TESTIT_TIER = "framework"

PREFIX = "gic8764_"
PASSWORD = "gic8764_pw_99"
MANAGER = f"{PREFIX}manager@test.com"
PLATFORM = f"{PREFIX}platform@test.com"
PLATFORM_MANAGER = f"{PREFIX}platform_manager@test.com"
PLAIN = f"{PREFIX}plain@test.com"
OTHER = f"{PREFIX}other@test.com"
PERSON_NAME = "Gic Quillfeather"


def _login(opts, email):
    from mojo.decorators.limits import clear_rate_limits
    opts.client.logout()
    clear_rate_limits(ip="127.0.0.1", key="login")
    assert opts.client.login(email, PASSWORD), \
        f"login failed for {email}: {opts.client.last_response.body}"


def _make_user(email, permissions=None, **fields):
    from mojo.apps.account.models import User
    from mojo.helpers import dates
    user = User.objects.create_user(username=email, email=email, password=PASSWORD)
    user.is_active = True
    user.is_email_verified = True
    user.requires_mfa = False
    user.last_login = dates.utcnow()
    user.permissions = dict(permissions or {})
    for key, value in fields.items():
        setattr(user, key, value)
    user.save()
    return user


def _join(user, group, permissions=None):
    from mojo.apps.account.models import GroupMember
    return GroupMember.objects.create(
        user=user, group=group, permissions={p: True for p in permissions or []})


def _person(tag):
    """A fresh account that belongs to another organisation."""
    import datetime
    email = f"{PREFIX}{tag}_{_uuid.uuid4().hex[:8]}@test.com"
    return _make_user(
        email, display_name=PERSON_NAME, dob=datetime.date(1980, 2, 3),
        phone_number=f"+1555{_uuid.uuid4().int % 10_000_000:07d}")


def _body(opts):
    return opts.client.last_response.body


def _invite(opts, email, group_id=None, **extra):
    resp = opts.client.post("/api/group/member/invite", dict(
        {"email": email, "group": group_id or opts.group_id}, **extra))
    assert resp.status_code == 200, f"the invite must succeed, got {resp.status_code}: {_body(opts)}"
    return resp


def _row(user, group_id):
    from mojo.apps.account.models import GroupMember
    return GroupMember.objects.get(user=user, group_id=group_id)


def _invited(opts, tag):
    """A person with a pending invite, sent by the manager through the API."""
    person = _person(tag)
    _login(opts, MANAGER)
    _invite(opts, person.email)
    return person, _row(person, opts.group_id)


@th.django_unit_setup()
def setup_group_invite_consent(opts):
    from mojo.apps.account.models import User, Group
    User.objects.filter(email__startswith=PREFIX).delete()
    Group.objects.filter(name__startswith=PREFIX).delete()
    group = Group.objects.create(name=f"{PREFIX}group", is_active=True)
    opts.group_id = group.pk
    _join(_make_user(MANAGER), group, ["manage_group", "view_members"])
    _join(_make_user(PLAIN), group)
    _make_user(PLATFORM, {"view_users": True, "view_groups": True})
    _make_user(PLATFORM_MANAGER, {"manage_groups": True, "manage_users": True})
    _make_user(OTHER)


@th.django_unit_test("R1: inviting an existing account makes a pending row that grants nothing")
def test_invite_existing_account_is_pending(opts):
    from mojo.apps.account.models import Group
    person = _person("r1")
    _login(opts, MANAGER)
    data = _invite(opts, person.email, permissions={"view_members": True}).response.data
    assert set(data.keys()) == {"id", "status"} and data["status"] == "pending", \
        f"the reply must be only the id and pending, got {data!r}"
    row = _row(person, opts.group_id)
    assert row.pk == data["id"], f"the reply must name the invite row, got {data!r}"
    assert not row.is_active and row.invite_status == "pending", \
        f"the row must be inactive and pending, got {row.is_active}/{row.invite_status!r}"
    assert row.permissions == {"view_members": True}, \
        f"the posted permissions must wait on the row, got {row.permissions!r}"
    group = Group.objects.get(pk=opts.group_id)
    assert not group.user_has_permission(person, ["view_members"], False), \
        "a pending row must grant no permission"
    assert opts.group_id not in person.get_group_ids(), "a pending row must give no reach"


@th.django_unit_test("R2: the reply is the same for an existing and an unknown email")
def test_reply_same_for_existing_and_new_email(opts):
    from mojo.apps.account.models import User
    person = _person("r2")
    new_email = f"{PREFIX}r2new_{_uuid.uuid4().hex[:8]}@test.com"
    _login(opts, MANAGER)
    known = _invite(opts, person.email).response
    unknown = _invite(opts, new_email).response
    assert set(known.keys()) == set(unknown.keys()), \
        f"both replies must have the same outer keys, got {known!r} and {unknown!r}"
    for reply in (known, unknown):
        assert set(reply.data.keys()) == {"id", "status"} and reply.data["status"] == "pending", \
            f"each reply must be only the id and pending, got {reply!r}"
    created = User.objects.get(email=new_email)
    assert _row(created, opts.group_id).invite_status == "pending", \
        "the new account's row must be pending too"


@th.django_unit_test("R3: a pending person is absent from the manager's list, count, search and filters")
def test_manager_list_hides_pending(opts):
    person, row = _invited(opts, "r3")
    base = f"/api/group/member?group={opts.group_id}&size=100"
    for extra in ("", f"&search={person.email}", f"&user__display_name={PERSON_NAME}",
                  "&invite_status=pending", "&is_active=false"):
        resp = opts.client.get(base + extra)
        assert resp.status_code == 200, f"the list must succeed, got {resp.status_code}: {_body(opts)}"
        assert row.pk not in [r["id"] for r in resp.response.data], \
            f"a pending row must not be listed for {extra!r}"
        assert person.email not in str(resp.response), f"the email must not appear for {extra!r}"
    resp = opts.client.get(f"{base}&search={person.email}")
    assert resp.response.count == 0, f"the count must not reveal the row, got {resp.response.count}"
    resp = opts.client.get(f"{base}&download_format=csv")
    assert person.email not in str(_body(opts)), "an export must not carry the pending person"


@th.django_unit_test("R4: a pending row's detail shows the manager no person, whatever graph is asked")
def test_manager_detail_pending_graph(opts):
    person, row = _invited(opts, "r4")
    for extra in ("", "?graph=default"):
        resp = opts.client.get(f"/api/group/member/{row.pk}{extra}")
        assert resp.status_code == 200, f"the detail must open, got {resp.status_code}: {_body(opts)}"
        data = resp.response.data
        assert set(data.keys()) == {"id", "created", "is_active", "invite_status", "group"}, \
            f"only the invite's own fields may show{extra}, got {sorted(data.keys())}"
        assert data["invite_status"] == "pending", f"it must read as pending, got {data!r}"


@th.django_unit_test("R5: a manager cannot accept for the person, but can edit and resend")
def test_manager_cannot_activate_pending(opts):
    person, row = _invited(opts, "r5")
    path = f"/api/group/member/{row.pk}"
    resp = opts.client.post(path, {"is_active": True})
    assert resp.status_code == 403, f"activating must be refused, got {resp.status_code}: {_body(opts)}"
    resp = opts.client.post(path, {"invite_status": ""})
    row.refresh_from_db()
    assert not row.is_active and row.invite_status == "pending", \
        f"the row must still be pending, got {row.is_active}/{row.invite_status!r}"
    resp = opts.client.post(path, {"permissions": {"view_members": True}})
    assert resp.status_code == 200, f"permissions must stay editable, got {resp.status_code}: {_body(opts)}"
    assert "user" not in resp.response.data, f"the save reply must not show the person: {resp.response!r}"
    row.refresh_from_db()
    assert row.permissions == {"view_members": True}, f"the edit must be saved, got {row.permissions!r}"
    resp = opts.client.post(path, {"resend_invite": True})
    assert resp.status_code == 200, f"resending must work, got {resp.status_code}: {_body(opts)}"


@th.django_unit_test("R5b: deleting a pending invite revokes it; a real membership still cannot be deleted")
def test_manager_revokes_by_delete(opts):
    from mojo.apps.account.models import GroupMember, User
    person, row = _invited(opts, "r5b")
    _login(opts, PLAIN)
    resp = opts.client.delete(f"/api/group/member/{row.pk}")
    assert resp.status_code == 403, f"a plain member must not revoke, got {resp.status_code}: {_body(opts)}"
    _login(opts, MANAGER)
    resp = opts.client.delete(f"/api/group/member/{row.pk}")
    assert resp.status_code == 200, f"revoking must work, got {resp.status_code}: {_body(opts)}"
    assert not GroupMember.objects.filter(pk=row.pk).exists(), "the invite must be gone"
    active = _row(User.objects.get(email=PLAIN), opts.group_id)
    resp = opts.client.delete(f"/api/group/member/{active.pk}")
    assert resp.status_code == 403, f"a real membership must not be deletable, got {resp.status_code}: {_body(opts)}"
    assert GroupMember.objects.filter(pk=active.pk).exists(), "the membership must remain"


@th.django_unit_test("R6: the invited person sees the invite, accepts it and becomes a member")
def test_invitee_accepts(opts):
    person, row = _invited(opts, "r6")
    _login(opts, person.email)
    resp = opts.client.get("/api/group/member/invites")
    assert resp.status_code == 200, f"own invites must list, got {resp.status_code}: {_body(opts)}"
    assert [r["id"] for r in resp.response.data] == [row.pk], \
        f"exactly the own invite must be listed, got {resp.response.data!r}"
    assert resp.response.data[0]["group"]["id"] == opts.group_id, "the invite must name its group"
    resp = opts.client.post("/api/group/member/invite/accept", {"group": opts.group_id})
    assert resp.status_code == 200, f"accepting must work, got {resp.status_code}: {_body(opts)}"
    row.refresh_from_db()
    assert row.is_active and row.invite_status == "", \
        f"the row must be an ordinary active member, got {row.is_active}/{row.invite_status!r}"
    resp = opts.client.post("/api/group/member/invite/accept", {"group": opts.group_id})
    assert resp.status_code == 403, f"an invite is accepted once, got {resp.status_code}: {_body(opts)}"
    _login(opts, MANAGER)
    resp = opts.client.get(f"/api/group/member?group={opts.group_id}&size=100&search={person.email}")
    assert [r["user"]["id"] for r in resp.response.data] == [person.pk], \
        f"the manager must now see the member, got {resp.response!r}"


@th.django_unit_test("R7: nobody else can answer an invite, and declining leaves no membership")
def test_others_cannot_accept_and_decline_works(opts):
    from mojo.apps.account.models import Group
    person, row = _invited(opts, "r7")
    empty = Group.objects.create(name=f"{PREFIX}empty_{_uuid.uuid4().hex[:8]}", is_active=True)
    _login(opts, OTHER)
    bodies = []
    for payload in ({"group": opts.group_id}, {"group": empty.pk}, {"group": 999999999}, {}):
        for action in ("accept", "decline"):
            resp = opts.client.post(f"/api/group/member/invite/{action}", payload)
            assert resp.status_code == 403, \
                f"{action} {payload} must be refused, got {resp.status_code}: {_body(opts)}"
            bodies.append(json.dumps(resp.response, sort_keys=True, default=str))
    assert len(set(bodies)) == 1, f"every refusal must read the same, got {set(bodies)}"
    resp = opts.client.get("/api/group/member/invites")
    assert resp.response.data == [], f"another person's invite must not be listed, got {resp.response!r}"
    row.refresh_from_db()
    assert row.invite_status == "pending", "the invite must be untouched"
    _login(opts, person.email)
    resp = opts.client.post("/api/group/member/invite/decline", {"group": opts.group_id})
    assert resp.status_code == 200, f"declining must work, got {resp.status_code}: {_body(opts)}"
    row.refresh_from_db()
    assert not row.is_active and row.invite_status == "declined", \
        f"a declined row must be inactive and declined, got {row.is_active}/{row.invite_status!r}"
    resp = opts.client.get("/api/group/member/invites")
    assert resp.response.data == [], f"a declined invite must leave the list, got {resp.response!r}"


@th.django_unit_test("R7c: after a decline the manager still cannot see the person or switch them on")
def test_declined_person_stays_hidden(opts):
    person, row = _invited(opts, "r7c")
    _login(opts, person.email)
    resp = opts.client.post("/api/group/member/invite/decline", {"group": opts.group_id})
    assert resp.status_code == 200, f"declining must work, got {resp.status_code}: {_body(opts)}"
    resp = opts.client.post("/api/group/member/invite/accept", {"group": opts.group_id})
    assert resp.status_code == 403, f"a declined invite cannot be accepted, got {resp.status_code}: {_body(opts)}"
    _login(opts, MANAGER)
    path = f"/api/group/member/{row.pk}"
    resp = opts.client.post(path, {"is_active": True})
    row.refresh_from_db()
    assert resp.status_code == 403 and not row.is_active, \
        f"a manager must not switch on someone who declined, got {resp.status_code}, active={row.is_active}"
    resp = opts.client.get(path)
    assert "user" not in resp.response.data, f"the detail must not show the person, got {resp.response!r}"
    resp = opts.client.get(f"/api/group/member?group={opts.group_id}&size=100&search={person.email}")
    assert resp.response.count == 0, f"the list must not show the person, got {resp.response!r}"
    _invite(opts, person.email)
    row.refresh_from_db()
    assert row.invite_status == "pending", f"a new invite must ask again, got {row.invite_status!r}"
    resp = opts.client.delete(path)
    assert resp.status_code == 200, f"revoking must work, got {resp.status_code}: {_body(opts)}"


@th.django_unit_test("R7b: a group API key acting as the invited person cannot answer for them")
def test_key_cannot_answer(opts):
    from mojo.apps.account.models import ApiKey, Group
    person = _person("r7b")
    # The person is a member of the parent, so a key there may act as them and
    # may reach the sub-group they are invited to.
    parent = Group.objects.get(pk=opts.group_id)
    _join(person, parent)
    child = Group.objects.create(
        name=f"{PREFIX}child_{_uuid.uuid4().hex[:8]}", parent=parent, is_active=True)
    child.invite(person.email)
    key, token = ApiKey.create_for_group(
        parent, f"{PREFIX}key", permissions={"manage_group": True}, user=person, override_user=True)
    opts.client.logout()
    headers = {"Authorization": f"apikey {token}"}
    resp = opts.client.get("/api/group/member/invites", headers=headers)
    assert resp.status_code == 403, f"a key must not list invites, got {resp.status_code}: {_body(opts)}"
    for action in ("accept", "decline"):
        resp = opts.client.post(
            f"/api/group/member/invite/{action}", {"group": child.pk}, headers=headers)
        assert resp.status_code == 403, f"a key must not {action}, got {resp.status_code}: {_body(opts)}"
    assert _row(person, child.pk).invite_status == "pending", "the invite must be untouched"


@th.django_unit_test("R8: finishing the emailed account setup accepts the invite, only before the first sign-in")
def test_setup_accept_accepts_new_account_invite(opts):
    from mojo.apps.account.models import User
    from mojo.apps.account.utils import tokens
    from mojo.decorators.limits import clear_rate_limits
    from mojo.helpers import dates
    for path, extra in (("/api/auth/invite/accept", {}),
                        ("/api/auth/password/reset/token", {"new_password": "Gic##8764pass"})):
        for signed_in in (False, True):
            email = f"{PREFIX}r8_{_uuid.uuid4().hex[:8]}@test.com"
            _login(opts, MANAGER)
            _invite(opts, email)
            user = User.objects.get(email=email)
            if signed_in:
                User.objects.filter(pk=user.pk).update(last_login=dates.utcnow())
                user.refresh_from_db()
            token = tokens.get_or_generate_invite_token(user)
            opts.client.logout()
            clear_rate_limits(ip="127.0.0.1")
            resp = opts.client.post(path, dict(extra, token=token))
            assert resp.status_code == 200, f"{path} must work, got {resp.status_code}: {_body(opts)}"
            row = _row(user, opts.group_id)
            expected = (False, "pending") if signed_in else (True, "")
            assert (row.is_active, row.invite_status) == expected, \
                f"{path}, signed in before={signed_in}: got {row.is_active}/{row.invite_status!r}"


def _open_group(tag):
    from mojo.apps.account.models import Group
    group = Group.objects.create(
        name=f"{PREFIX}{tag}_{_uuid.uuid4().hex[:8]}", is_active=True)
    group.get_uuid()
    return group


def _register_into(opts, person, group, capture_id):
    """The person registers into the group with their own, verified phone."""
    from mojo.decorators.limits import clear_rate_limits
    from tests.test_register.password_method_gate import _phone_token
    opts.client.logout()
    clear_rate_limits(ip="127.0.0.1")
    token = _phone_token(opts, person.phone_number)
    fields = [{"name": "first_name", "required": True}, {"name": "last_name", "required": True},
              {"name": "phone", "required": True, "verify": "sms"}]
    clear_rate_limits(ip="127.0.0.1")
    resp = opts.client.post("/api/auth/register", {
        "first_name": "Gic", "last_name": "Join", "phone": person.phone_number,
        "verified_phone_token": token, "group_uuid": group.uuid},
        headers={"X-Mojo-Test-Allow-User-Registration": "1",
                 "X-Mojo-Test-Register-Fields": json.dumps(fields),
                 "X-Mojo-Test-Capture-Id": capture_id,
                 "X-Mojo-Test-User-Registered-Handler":
                     "tests.test_register._capture.capture_register"})
    assert resp.status_code == 200, f"registering must work, got {resp.status_code}: {_body(opts)}"


@th.django_unit_test("R9: joining yourself accepts a pending or declined invite; a removed member stays out")
def test_self_join_accepts_invite(opts):
    from mojo.apps.account.models import GroupMember
    from tests.test_register import _capture
    # case -> (active, invite_status, permissions, register handler calls)
    cases = {
        "pending": (True, "", {"view_members": True}, 1),
        "declined": (True, "", {}, 1),
        "removed": (False, "", {"view_members": True}, 0),
    }
    for case, expected in cases.items():
        group = _open_group(f"r9{case}")
        person = _person(f"r9{case}")
        row = group.invite(person.email)
        row.add_permission("view_members")
        if case == "declined":
            assert row.decline_invite(), "the setup decline must work"
        elif case == "removed":
            GroupMember.objects.filter(pk=row.pk).update(invite_status="")
        capture_id = _capture.new_capture_id()
        try:
            _register_into(opts, person, group, capture_id)
            calls = len(_capture.read_capture(capture_id).get("register", []))
        finally:
            _capture.clear_capture(capture_id)
        rows = list(GroupMember.objects.filter(user=person, group=group))
        assert len(rows) == 1, f"{case}: there must be one row, got {len(rows)}"
        got = (rows[0].is_active, rows[0].invite_status, rows[0].permissions, calls)
        assert got == expected, f"{case}: expected {expected}, got {got}"


@th.django_unit_test("R10: resend emails only someone who can still answer, else 400")
def test_resend_only_when_answerable(opts):
    from mojo.apps.account.models import Group, GroupMember, User
    from mojo import errors as merrors
    group = Group.objects.get(pk=opts.group_id)
    # case -> (invite_status, active, has signed in, may resend)
    cases = {
        "pending": ("pending", False, True, True),
        "declined": ("declined", False, True, False),
        "active": ("", True, True, False),
        "never signed in": ("", True, False, True),
    }
    for case, (status, active, signed_in, allowed) in cases.items():
        person = _person("r10")
        if not signed_in:
            User.objects.filter(pk=person.pk).update(last_login=None)
        row = GroupMember.objects.create(
            user_id=person.pk, group=group, is_active=active, invite_status=status)
        row = GroupMember.objects.get(pk=row.pk)
        # Stand-ins on this one loaded user, so nothing shared is patched.
        emails = []
        row.user.send_invite = lambda *args, **kwargs: emails.append("setup")
        row.user.send_template_email = lambda *args, **kwargs: emails.append("invite")
        try:
            row.on_action_resend_invite(True)
            refused = False
        except merrors.ValueException:
            refused = True
        sent = bool(emails)
        assert (sent, refused) == (allowed, not allowed), \
            f"{case}: expected sent={allowed}, got sent={sent}, refused={refused}"

    person, row = _invited(opts, "r10d")
    row.decline_invite()
    resp = opts.client.post(f"/api/group/member/{row.pk}", {"resend_invite": True})
    assert resp.status_code == 400, f"the API must answer 400, got {resp.status_code}: {_body(opts)}"


def _copies(tag, group=None, status="pending", active=False, permissions=None):
    """One membership row read twice, as two overlapping requests hold it."""
    from mojo.apps.account.models import GroupMember
    row = GroupMember.objects.create(
        user=_person(tag), group=group or _open_group(tag), is_active=active,
        invite_status=status, permissions=dict(permissions or {}))
    return GroupMember.objects.get(pk=row.pk), GroupMember.objects.get(pk=row.pk)


def _stored(row):
    from mojo.apps.account.models import GroupMember
    row = GroupMember.objects.get(pk=row.pk)
    return row.is_active, row.invite_status, row.group_id, row.permissions


def _as_manager(call, group=None, data=None):
    """Run call(request) as a platform manager, inside this process."""
    from objict import objict
    from mojo.apps.account.models import User
    from mojo.models.rest import ACTIVE_REQUEST
    user = User.objects.get(email=PLATFORM_MANAGER)
    request = objict(
        user=user, group=group, api_key=None, group_token=None, acting_user=None,
        DATA=objict.fromdict(data or {}), QUERY_PARAMS=objict(), META={}, method="POST",
        path="/api/group/member", ip="127.0.0.1")
    token = ACTIVE_REQUEST.set(request)
    try:
        return call(request)
    finally:
        ACTIVE_REQUEST.reset(token)


class _BetweenReadAndLock:
    """Runs `change` once, just after the code under test first reads a row of
    this person: another request landing before the lock is taken."""

    def __init__(self, user, change):
        self.user_id, self.change = user.pk, change

    def __enter__(self):
        from django.db.models.signals import post_init
        from mojo.apps.account.models import GroupMember
        post_init.connect(self._read, sender=GroupMember, weak=False)
        return self

    def __exit__(self, *exc):
        from django.db.models.signals import post_init
        from mojo.apps.account.models import GroupMember
        post_init.disconnect(self._read, sender=GroupMember)

    def _read(self, instance, **kwargs):
        if self.change and instance.pk and instance.user_id == self.user_id:
            change, self.change = self.change, None
            change(instance.pk)


@th.django_unit_test("O1: an answer counts only for the group the person was asked about")
def test_answer_stays_with_its_group(opts):
    from mojo.apps.account.models import GroupMember
    from mojo.apps.logit.models import Log
    for action in ("accept_invite", "decline_invite"):
        mine, other = _copies("o1")
        asked, elsewhere = mine.group_id, _open_group("o1b")
        GroupMember.objects.filter(pk=mine.pk).update(group=elsewhere)
        assert getattr(mine, action)() is False, f"{action} after a move must report failure"
        assert _stored(mine) == (False, "pending", elsewhere.pk, {}), \
            f"{action} must not touch the moved invite, got {_stored(mine)}"
        assert not Log.objects.filter(
            model_name="account.GroupMember", model_id=mine.pk,
            kind__startswith="member:invite_").exists(), f"{action} must log nothing"
        # The other order: answered first, so a second answer changes nothing.
        mine, other = _copies("o1c")
        assert getattr(mine, action)() is True, f"{action} must work on an unmoved invite"
        answered = _stored(mine)
        assert other.accept_invite() is False and other.decline_invite() is False, \
            "an invite is answered once"
        assert _stored(mine) == answered, f"the first answer must stand, got {_stored(mine)}"

    # Joining: the invite is moved away between the read and the lock.
    group, elsewhere = _open_group("o1j"), _open_group("o1k")
    mine, other = _copies("o1j", group=group)
    person = mine.user
    with _BetweenReadAndLock(
            person, lambda pk: GroupMember.objects.filter(pk=pk).update(group=elsewhere)):
        joined = GroupMember.join(person, group)
    assert joined.group_id == group.pk and _stored(joined)[:2] == (True, ""), \
        f"the join must end as a member of the group joined, got {_stored(joined)}"
    assert _stored(mine) == (False, "pending", elsewhere.pk, {}), \
        f"the moved invite must still wait, got {_stored(mine)}"


@th.django_unit_test("O2: an older copy never undoes an answer, a renewed invite or a revoke")
def test_older_copy_keeps_the_answer(opts):
    from mojo import errors as merrors
    from mojo.apps.account.models import GroupMember

    def rest_save(row):
        _as_manager(lambda request: row.on_rest_save(request, {"metadata": {"note": "x"}}),
                    group=row.group)

    def set_permissions(row):
        _as_manager(lambda request: row.set_permissions({"view_members": True}), group=row.group)

    edits = {
        "add_permission": (lambda row: row.add_permission("view_members"), {"view_members": True}),
        "set_permissions": (set_permissions, {"view_members": True}),
        "REST save": (rest_save, {}),
        "plain save": (lambda row: row.save(), {}),
        "assigned status": (lambda row: (setattr(row, "invite_status", ""), row.save()), {}),
    }
    for name, (edit, granted) in edits.items():
        for answer, expected in (("accept_invite", (True, "")),
                                 ("decline_invite", (False, "declined"))):
            older, other = _copies("o2")
            assert getattr(other, answer)(), "the setup answer must work"
            edit(older)
            got = _stored(older)
            assert got[:2] == expected, f"{name} after {answer}: expected {expected}, got {got}"
            assert got[3] == granted, f"{name} after {answer}: the edit must be saved, got {got}"
            assert (older.is_active, older.invite_status) == expected, \
                f"{name}: the older copy must read as stored afterwards"
            # The other order: edited first, then answered from the older copy.
            older, other = _copies("o2b")
            edit(other)
            assert getattr(older, answer)(), f"{name} first: {answer} must work"
            assert _stored(older)[:2] == expected and _stored(older)[3] == granted, \
                f"{name} then {answer}: got {_stored(older)}"
        # A removed member is invited again: still an invite, with no old grants.
        older, other = _copies("o2c", status="", permissions={"manage_group": True})
        older.group.invite(older.user.email)
        edit(older)
        got = _stored(older)
        assert got[:2] == (False, "pending") and got[3] == granted, \
            f"{name} after a new invite: expected pending and {granted}, got {got}"
    # Revoked: an older copy must not bring the invite back.
    older, other = _copies("o2d")
    GroupMember.objects.filter(pk=older.pk).delete()
    try:
        older.save()
    except merrors.ValueException:
        pass
    assert not GroupMember.objects.filter(pk=older.pk).exists(), "a revoked invite must stay revoked"


@th.django_unit_test("O3: nobody is switched on without accepting, however the requests overlap")
def test_switching_on_is_decided_at_the_save(opts):
    from mojo import errors as merrors
    # A removed member: a new invite lands after the checks, before the save.
    older, other = _copies("o3", status="")

    def switch_on(request):
        older.is_active = True
        older.on_rest_pre_save({}, False)
        older.group.invite(older.user.email)
        older.save()

    refused = False
    try:
        _as_manager(switch_on, group=older.group)
    except merrors.PermissionDeniedException:
        refused = True
    assert _stored(older)[:2] == (False, "pending"), \
        f"the person must still be asked, got {_stored(older)}"
    assert refused, "switching on must be refused"
    # Switched on first: they are a member, and the invite leaves them alone.
    older, other = _copies("o3b", status="")
    other.is_active = True
    other.save()
    older.group.invite(older.user.email)
    assert _stored(older)[:2] == (True, ""), f"the member must stay, got {_stored(older)}"
    # Switching a member off still works, also from a copy read before they accepted a permission.
    older, other = _copies("o3c", status="", active=True)
    other.add_permission("view_members")
    older.is_active = False
    older.save()
    got = _stored(older)
    assert got[:2] == (False, "") and got[3] == {"view_members": True}, \
        f"switching off must save and keep the other edit, got {got}"


@th.django_unit_test("O4: inviting someone who has just accepted leaves them a member and emails nobody")
def test_invite_after_accept_keeps_member(opts):
    import threading
    import time
    from django.db import connection, transaction
    older, other = _copies("o4", permissions={"view_members": True})
    context = {}
    written, errors = threading.Event(), []

    def accept_slowly():
        # A second connection: the accept is written but not yet committed
        # while the manager invites again.
        try:
            with transaction.atomic():
                assert other.accept_invite(), "the accept must work"
                written.set()
                time.sleep(1)
        except Exception as exc:
            errors.append(exc)
        finally:
            written.set()
            connection.close()

    thread = threading.Thread(target=accept_slowly)
    thread.start()
    try:
        assert written.wait(10), "the accept must start"
        row = older.group.invite(older.user.email, context=context)
    finally:
        thread.join(10)
    assert not errors, f"the accept must succeed, got {errors}"
    assert row.is_active and _stored(older)[:2] == (True, ""), \
        f"the member must stay active, got {_stored(older)}"
    assert _stored(older)[3] == {"view_members": True}, "their permissions must stay"
    assert context == {}, "no email may be prepared"


@th.django_unit_test("O5: revoking an invite the person has just accepted keeps the member")
def test_revoke_after_accept_keeps_member(opts):
    from mojo import errors as merrors
    from mojo.apps.account.models import GroupMember
    older, other = _copies("o5")
    assert other.accept_invite(), "the setup accept must work"
    status = 403
    try:
        status = _as_manager(
            lambda request: GroupMember.on_rest_handle_delete(request, older),
            group=older.group).status_code
    except merrors.PermissionDeniedException as exc:
        assert exc.status == 403, f"the refusal must be a 403, got {exc.status}"
    assert GroupMember.objects.filter(pk=older.pk).exists(), "the membership must remain"
    assert status == 403, f"revoking must be refused, got {status}"
    assert _stored(older)[:2] == (True, ""), f"the member must stay active, got {_stored(older)}"
    # Revoked first: the answer comes too late.
    older, other = _copies("o5b")
    resp = _as_manager(
        lambda request: GroupMember.on_rest_handle_delete(request, other), group=other.group)
    assert resp.status_code == 200, f"revoking a pending invite must work, got {resp.status_code}"
    assert older.accept_invite() is False, "a revoked invite cannot be accepted"
    assert not GroupMember.objects.filter(pk=older.pk).exists(), "it must stay revoked"


@th.django_unit_test("O6: an invite cannot be moved to another group, also when it is accepted meanwhile")
def test_unaccepted_invite_cannot_move(opts):
    from mojo import errors as merrors
    from mojo.apps.account.models import Group, User
    # Through the API, by a manager of both groups.
    target = _open_group("o6")
    _join(User.objects.get(email=MANAGER), target, ["manage_group", "view_members"])
    group = Group.objects.get(pk=opts.group_id)
    _login(opts, MANAGER)
    for status in ("pending", "declined"):
        row, other = _copies("o6", group=group, status=status)
        for field in ("group", "group_id"):
            resp = opts.client.post(f"/api/group/member/{row.pk}", {field: target.pk, "metadata": {"a": 1}})
            assert _stored(row)[2] == group.pk, f"{status} by {field}: the invite must stay, got {_stored(row)}"
            assert resp.status_code == 400, \
                f"{status} by {field}: expected 400, got {resp.status_code}: {_body(opts)}"
            assert "cannot be moved" in str(_body(opts)), f"the error must say why, got {_body(opts)}"
    # Accepted, or invited again and accepted, while the move is in progress.
    for case, status in (("accepted", "pending"), ("invited again and accepted", "")):
        older, other = _copies("o6b", status=status)
        asked = older.group_id
        if status == "":
            other.group.invite(other.user.email)
            other.refresh_from_db()
        assert other.accept_invite(), "the setup accept must work"
        refused = False
        try:
            _as_manager(lambda request: older.on_rest_save(request, {"group": target.pk}),
                        group=older.group)
        except merrors.ValueException:
            refused = True
        assert _stored(older)[:3] == (True, "", asked), \
            f"{case}: the acceptance must stay with the group asked about, got {_stored(older)}"
        assert refused, f"{case}: the move must be refused"
    # An ordinary member still moves.
    older, other = _copies("o6c", status="", active=True, permissions={"view_members": True})
    _as_manager(lambda request: older.on_rest_save(request, {"group": target.pk}), group=older.group)
    assert _stored(older) == (True, "", target.pk, {"view_members": True}), \
        f"an ordinary move must work, got {_stored(older)}"


@th.django_unit_test("G1: inviting an active member changes only the posted permissions")
def test_active_member_invite_unchanged(opts):
    from mojo.apps.account.models import Group
    person = _person("g1")
    row = _join(person, Group.objects.get(pk=opts.group_id))
    _login(opts, MANAGER)
    data = _invite(opts, person.email, permissions={"view_members": True}).response.data
    assert data == {"id": row.pk, "status": "member"}, f"the reply must say member, got {data!r}"
    row.refresh_from_db()
    assert row.is_active and row.permissions == {"view_members": True}, \
        f"the member must stay active with the grant, got {row.is_active}/{row.permissions!r}"


@th.django_unit_test("G2: a plain member cannot invite")
def test_non_manager_cannot_invite(opts):
    _login(opts, PLAIN)
    resp = opts.client.post("/api/group/member/invite", {"email": OTHER, "group": opts.group_id})
    assert resp.status_code == 403, f"a plain member must be refused, got {resp.status_code}: {_body(opts)}"


@th.django_unit_test("G3: re-inviting a removed member does not revive the old permissions")
def test_removed_member_reinvite_clears_permissions(opts):
    from mojo.apps.account.models import Group, GroupMember
    person = _person("g3")
    row = _join(person, Group.objects.get(pk=opts.group_id), ["manage_group"])
    GroupMember.objects.filter(pk=row.pk).update(is_active=False)
    _login(opts, MANAGER)
    _invite(opts, person.email)
    row.refresh_from_db()
    assert row.invite_status == "pending" and row.permissions == {}, \
        f"the invite must start clean, got {row.invite_status!r}/{row.permissions!r}"


@th.django_unit_test("G4: a viewer with the platform account view still sees pending rows")
def test_platform_viewer_sees_pending(opts):
    person, row = _invited(opts, "g4")
    _login(opts, PLATFORM)
    resp = opts.client.get(f"/api/group/member?group={opts.group_id}&size=100&search={person.email}")
    assert [r["id"] for r in resp.response.data] == [row.pk], \
        f"the pending row must be listed, got {resp.response!r}"
    resp = opts.client.get(f"/api/group/member/{row.pk}")
    assert resp.response.data["user"]["id"] == person.pk, f"the detail must be full, got {resp.response!r}"


@th.django_unit_test("G5: the invite email asks the person to sign in and answer")
def test_email_wording(opts):
    import pathlib
    import mojo.apps.aws
    seed = json.loads((pathlib.Path(mojo.apps.aws.__path__[0])
                       / "seeds/email_templates/group_invite.json").read_text())
    for part in ("subject_template", "text_template", "html_template"):
        assert "been added" not in seed[part], f"{part} must not say the person was added"
    for part in ("text_template", "html_template"):
        assert "to accept or decline" in seed[part], f"{part} must ask for an answer"
