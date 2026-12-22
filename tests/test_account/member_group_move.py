"""Moving a GroupMember row to another group over REST (maestro #12924, from
WMWX #12921).

A REST update used to check SAVE against the row as stored, then move it to
any group the caller could VIEW, and any member can view their own group. A
manager of A who is a plain member of B could move their manager row into B.

The rule now: a move needs SAVE on the destination, resolved by the same
effective (inherited) group permission every other check uses; a membership's
person never changes over REST; an allowed membership move is audited as
`member:moved`; a create lands in request.group only. Server code is trusted.

Regressions 13-18 also check the shared resolution itself through an ordinary
update with no move (workspace rule 96480: rights held in a parent group
count in every descendant, at every depth, until the user has a closer
membership; the nearest membership decides, #14913).

All data is test-owned (fresh users and groups per test); nothing shared is
patched.
"""
import uuid as _uuid
from testit import helpers as th

TESTIT_TIER = "framework"

PWORD = "Mgm##move99"
MANAGE = {"manage_group": True}


def _make_user(email):
    from mojo.apps.account.models import User
    User.objects.filter(email=email).delete()
    user = User.objects.create_user(username=email, email=email, password=PWORD)
    user.is_active = True
    user.is_email_verified = True
    user.requires_mfa = False
    user.save()
    return user


class _World:
    """Users, groups and rows one test makes, removed by cleanup()."""

    def __init__(self):
        self.tag = _uuid.uuid4().hex[:8]
        self.users = []
        self.groups = []

    def user(self, name):
        user = _make_user(f"mgm_{name}_{self.tag}@move.test")
        self.users.append(user)
        return user

    def group(self, name, parent=None):
        from mojo.apps.account.models import Group
        group = Group.objects.create(
            name=f"mgm_{name}_{self.tag}", kind="organization", parent=parent)
        self.groups.append(group)
        return group

    def member(self, user, group, permissions=None):
        from mojo.apps.account.models import GroupMember
        return GroupMember.objects.create(
            user=user, group=group, permissions=dict(permissions or {}))

    def cleanup(self):
        from mojo.apps.account.models import Group, GroupMember, User
        from mojo.apps.incident.models.event import Event
        from mojo.apps.logit.models import Log
        ids = [g.pk for g in self.groups]
        member_ids = list(GroupMember.objects.filter(group_id__in=ids)
                          .values_list("pk", flat=True))
        Log.objects.filter(kind="member:moved", model_id__in=member_ids).delete()
        GroupMember.objects.filter(group_id__in=ids).delete()
        # Children first: parent is a cascading FK, and a deep chain is faster
        # bottom-up.
        for group in reversed(self.groups):
            Group.objects.filter(pk=group.pk).delete()
        uids = [u.pk for u in self.users]
        Event.objects.filter(uid__in=uids, category="group_move_denied").delete()
        User.objects.filter(pk__in=uids).delete()


def _login(opts, user):
    from mojo.decorators.limits import clear_rate_limits
    clear_rate_limits(ip="127.0.0.1", key="login")
    opts.client.logout()
    assert opts.client.login(user.email, PWORD), \
        f"login failed for {user.email}: {opts.client.last_response.body}"


def _post(opts, path, body):
    resp = opts.client.post(path, body)
    return resp.status_code, str(opts.client.last_response.body)


def _group_of(row):
    from mojo.apps.account.models import GroupMember
    return GroupMember.objects.get(pk=row.pk).group_id


def _moved_logs(row):
    from mojo.apps.logit.models import Log
    return Log.objects.filter(kind="member:moved", model_id=row.pk).count()


def _denied_events(user):
    from mojo.apps.incident.models.event import Event
    return Event.objects.filter(uid=user.pk, category="group_move_denied").count()


def _reported_fixture():
    """The reported case: actor manages A and is a plain member of B."""
    world = _World()
    actor = world.user("actor")
    source = world.group("a")
    target = world.group("b")
    admin_row = world.member(actor, source, MANAGE)
    world.member(actor, target)
    return world, actor, source, target, admin_row


def _assert_stayed(row, source, how):
    from mojo.apps.account.models import GroupMember
    stored = GroupMember.objects.get(pk=row.pk)
    assert stored.group_id == source.pk, (
        f"{how}: the row must stay in group {source.pk}, "
        f"but it is now in group {stored.group_id}")


# ---------------------------------------------------------------------------
# 1-3: the reported move is refused, in every spelling.
# ---------------------------------------------------------------------------

@th.django_unit_test("#12924 1: ?group on a member update does not move the row")
def test_query_group_does_not_move_member(opts):
    world, actor, source, target, admin_row = _reported_fixture()
    try:
        _login(opts, actor)
        status, body = _post(opts, f"/api/group/member/{admin_row.pk}?group={target.pk}",
                             {"metadata": {"note": "x"}})
        _assert_stayed(admin_row, source, "?group query")
        assert status == 403, f"?group query: expected 403, got {status} {body}"
        assert _denied_events(actor) == 1, "?group query: expected one group_move_denied incident"
    finally:
        opts.client.logout()
        world.cleanup()


@th.django_unit_test("#12924 2: body group on a member update does not move the row")
def test_body_group_does_not_move_member(opts):
    world, actor, source, target, admin_row = _reported_fixture()
    try:
        _login(opts, actor)
        status, body = _post(opts, f"/api/group/member/{admin_row.pk}", {"group": target.pk})
        _assert_stayed(admin_row, source, "body group")
        assert status == 403, f"body group: expected 403, got {status} {body}"
    finally:
        opts.client.logout()
        world.cleanup()


@th.django_unit_test("#12924 3: body group_id on a member update does not move the row")
def test_body_group_id_does_not_move_member(opts):
    world, actor, source, target, admin_row = _reported_fixture()
    try:
        _login(opts, actor)
        status, body = _post(opts, f"/api/group/member/{admin_row.pk}", {"group_id": target.pk})
        _assert_stayed(admin_row, source, "body group_id")
        assert status == 403, f"body group_id: expected 403, got {status} {body}"
    finally:
        opts.client.logout()
        world.cleanup()


@th.django_unit_test("#12924 4: body group_uuid is transport only")
def test_body_group_uuid_is_transport(opts):
    from mojo.apps.account.models import GroupMember
    world, actor, source, target, admin_row = _reported_fixture()
    try:
        _login(opts, actor)
        status, body = _post(opts, f"/api/group/member/{admin_row.pk}",
                             {"group_uuid": str(target.pk), "metadata": {"note": "uuid"}})
        assert status == 200, f"group_uuid: expected 200, got {status} {body}"
        _assert_stayed(admin_row, source, "group_uuid")
        stored = GroupMember.objects.get(pk=admin_row.pk)
        assert (stored.metadata or {}).get("note") == "uuid", "metadata was not saved"
    finally:
        opts.client.logout()
        world.cleanup()


# ---------------------------------------------------------------------------
# 5: a membership's person is fixed.
# ---------------------------------------------------------------------------

@th.django_unit_test("#12924 5: a member update cannot change the row's person")
def test_member_user_cannot_change(opts):
    world, actor, source, _target, _admin_row = _reported_fixture()
    try:
        subject = world.user("subject")
        row = world.member(subject, source)
        _login(opts, actor)
        # The actor themself: a user they can always see (VIEW_PERMS "owner"),
        # so the FK attach is not silently skipped before the rule runs.
        for key in ("user", "user_id"):
            status, body = _post(opts, f"/api/group/member/{row.pk}", {key: actor.pk})
            from mojo.apps.account.models import GroupMember
            stored = GroupMember.objects.get(pk=row.pk)
            assert stored.user_id == subject.pk, \
                f"body {key}: the row's person changed to {stored.user_id}"
            assert status == 400, f"body {key}: expected 400, got {status} {body}"
    finally:
        opts.client.logout()
        world.cleanup()


# ---------------------------------------------------------------------------
# 6: batch. GroupMember does not enable CAN_BATCH, so a member batch is refused
# outright; the generic batch path is covered in
# test_models.group_move_permission.
# ---------------------------------------------------------------------------

@th.django_unit_test("#12924 6: a member batch cannot move a row")
def test_member_batch_does_not_move(opts):
    world, actor, source, target, admin_row = _reported_fixture()
    try:
        from mojo.apps.account.models import GroupMember
        _login(opts, actor)
        members = GroupMember.objects.filter(group__in=[source, target]).count()
        status, body = _post(opts, f"/api/group/member?group={source.pk}",
                             {"batched": [{"id": admin_row.pk, "group": target.pk}]})
        assert status >= 400, f"batch: expected a refusal, got {status} {body}"
        _assert_stayed(admin_row, source, "batch")
        assert GroupMember.objects.filter(group__in=[source, target]).count() == members, \
            "batch: a refused member batch created a membership"
    finally:
        opts.client.logout()
        world.cleanup()


# ---------------------------------------------------------------------------
# 7-11: what stays allowed, and the create path.
# ---------------------------------------------------------------------------

@th.django_unit_test("#12924 7: same-group ?group with metadata still saves (#9250)")
def test_same_group_query_saves(opts):
    from mojo.apps.account.models import GroupMember
    world, actor, source, _target, admin_row = _reported_fixture()
    try:
        _login(opts, actor)
        status, body = _post(opts, f"/api/group/member/{admin_row.pk}?group={source.pk}",
                             {"metadata": {"note": "same"}})
        assert status == 200, f"same group: expected 200, got {status} {body}"
        stored = GroupMember.objects.get(pk=admin_row.pk)
        assert stored.group_id == source.pk
        assert (stored.metadata or {}).get("note") == "same", "metadata was not saved"
        assert _moved_logs(admin_row) == 0, "a same-group save must not log a move"
    finally:
        opts.client.logout()
        world.cleanup()


@th.django_unit_test("#12924 8: a manager of both groups moves a member row, audited once")
def test_manager_of_both_moves(opts):
    world = _World()
    try:
        actor = world.user("actor")
        subject = world.user("subject")
        source = world.group("a")
        target = world.group("b")
        world.member(actor, source, MANAGE)
        world.member(actor, target, MANAGE)
        row = world.member(subject, source)
        _login(opts, actor)
        status, body = _post(opts, f"/api/group/member/{row.pk}", {"group": target.pk})
        assert status == 200, f"expected 200, got {status} {body}"
        assert _group_of(row) == target.pk, "the row did not move"
        assert _moved_logs(row) == 1, f"expected one member:moved record, got {_moved_logs(row)}"
    finally:
        opts.client.logout()
        world.cleanup()


@th.django_unit_test("#12924 9: server code moves a member row without a guard or extra query")
def test_server_code_move_is_unguarded(opts):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from mojo.apps.account.models import GroupMember
    world = _World()
    try:
        subject = world.user("subject")
        left = world.group("left")
        right = world.group("right")
        row = world.member(subject, left)
        baseline = GroupMember.objects.get(pk=row.pk)
        with CaptureQueriesContext(connection) as before:
            baseline.save()
        moving = GroupMember.objects.get(pk=row.pk)
        moving.group = right
        with CaptureQueriesContext(connection) as during:
            moving.save()
        assert _group_of(row) == right.pk, "server code could not move the row"
        assert len(during.captured_queries) == len(before.captured_queries), (
            f"a server-code move ran {len(during.captured_queries)} queries, "
            f"a plain save {len(before.captured_queries)}")
    finally:
        world.cleanup()


@th.django_unit_test("#12924 10: a row in an unmanaged group stays refused at the stored-row check")
def test_unmanaged_source_refused(opts):
    world, actor, _source, target, _admin_row = _reported_fixture()
    try:
        subject = world.user("subject")
        other = world.group("c")
        row = world.member(subject, other)
        _login(opts, actor)
        status, body = _post(opts, f"/api/group/member/{row.pk}?group={target.pk}",
                             {"metadata": {"note": "x"}})
        assert status == 403, f"expected 403, got {status} {body}"
        _assert_stayed(row, other, "unmanaged source")
    finally:
        opts.client.logout()
        world.cleanup()


@th.django_unit_test("#12924 11: a member create lands in request.group only")
def test_create_outside_request_group_refused(opts):
    from mojo.apps.account.models import GroupMember
    world, actor, source, target, _admin_row = _reported_fixture()
    try:
        newcomer = world.user("newcomer")
        _login(opts, actor)
        status, body = _post(opts, f"/api/group/member?group={source.pk}",
                             {"user": newcomer.pk, "group": target.pk})
        assert not GroupMember.objects.filter(user=newcomer, group=target).exists(), \
            "a create authorized through A landed in B"
        assert status == 403, f"expected 403, got {status} {body}"
    finally:
        opts.client.logout()
        world.cleanup()


# ---------------------------------------------------------------------------
# 13-18: inherited rights. Tree R -> P -> B and R -> A. The actor has no direct
# membership in A or B unless stated. Each case is checked twice: through an
# ordinary update with no move (the shared resolution, step 3 gate), and as a
# move of a subject's member row A -> B.
# ---------------------------------------------------------------------------

def _tree(world):
    root = world.group("r")
    mid = world.group("p", parent=root)
    target = world.group("b", parent=mid)
    source = world.group("a", parent=root)
    return root, mid, target, source


def _ordinary_update(opts, group, world, note):
    """Update a member row in `group` with no move; return the status."""
    holder = world.user(f"holder_{note}")
    row = world.member(holder, group)
    status, body = _post(opts, f"/api/group/member/{row.pk}", {"metadata": {"note": note}})
    return status, body


def _move(opts, world, source, target, note):
    subject = world.user(f"subject_{note}")
    row = world.member(subject, source)
    status, body = _post(opts, f"/api/group/member/{row.pk}", {"group": target.pk})
    return row, status, body


def _expect_move_allowed(opts, world, actor, source, target, note):
    row, status, body = _move(opts, world, source, target, note)
    assert status == 200, f"{note}: move expected 200, got {status} {body}"
    assert _group_of(row) == target.pk, f"{note}: the row did not move"
    assert _moved_logs(row) == 1, f"{note}: expected one member:moved record"


def _expect_move_refused(opts, world, actor, source, target, note):
    before = _denied_events(actor)
    row, status, body = _move(opts, world, source, target, note)
    assert _group_of(row) == source.pk, f"{note}: the row moved"
    assert status == 403, f"{note}: move expected 403, got {status} {body}"
    assert _denied_events(actor) == before + 1, f"{note}: expected one group_move_denied incident"


@th.django_unit_test("#12924 13a: manage rights in the root count two levels down (resolution)")
def test_inherited_root_resolution(opts):
    world = _World()
    try:
        actor = world.user("actor")
        root, mid, target, _source = _tree(world)
        world.member(actor, root, MANAGE)
        _login(opts, actor)
        status, body = _ordinary_update(opts, target, world, "13a")
        assert status == 200, f"13a: an ordinary update in B expected 200, got {status} {body}"
    finally:
        opts.client.logout()
        world.cleanup()


@th.django_unit_test("#12924 13: manage rights in the root or the parent allow the move")
def test_inherited_root_move(opts):
    world = _World()
    try:
        actor = world.user("actor")
        root, mid, target, source = _tree(world)
        world.member(actor, root, MANAGE)
        _login(opts, actor)
        _expect_move_allowed(opts, world, actor, source, target, "13 root")

        world2 = _World()
        try:
            actor2 = world2.user("actor2")
            root2, mid2, target2, source2 = _tree(world2)
            world2.member(actor2, mid2, MANAGE)
            world2.member(actor2, source2, MANAGE)
            _login(opts, actor2)
            _expect_move_allowed(opts, world2, actor2, source2, target2, "13 parent")
        finally:
            world2.cleanup()
    finally:
        opts.client.logout()
        world.cleanup()


@th.django_unit_test("#12924 14: direct rights on A plus root rights reach B four levels down")
def test_inherited_four_levels(opts):
    world = _World()
    try:
        actor = world.user("actor")
        root = world.group("r")
        node = root
        for depth in range(1, 5):
            node = world.group(f"l{depth}", parent=node)
        target = node
        source = world.group("a", parent=root)
        world.member(actor, root, MANAGE)
        world.member(actor, source, MANAGE)
        _login(opts, actor)
        status, body = _ordinary_update(opts, target, world, "14a")
        assert status == 200, f"14 resolution: expected 200, got {status} {body}"
        _expect_move_allowed(opts, world, actor, source, target, "14")
    finally:
        opts.client.logout()
        world.cleanup()


@th.django_unit_test("#12924 15a: a closer plain membership replaces root rights (resolution, #14913)")
def test_shadowing_resolution(opts):
    world = _World()
    try:
        actor = world.user("actor")
        root, mid, target, _source = _tree(world)
        world.member(actor, root, MANAGE)
        world.member(actor, target)
        _login(opts, actor)
        status, body = _ordinary_update(opts, target, world, "15a_b")
        assert status == 403, \
            f"15a (plain row in B): an ordinary update in B expected 403, got {status} {body}"

        world2 = _World()
        try:
            actor2 = world2.user("actor2")
            root2, mid2, target2, _source2 = _tree(world2)
            world2.member(actor2, root2, MANAGE)
            world2.member(actor2, mid2)
            _login(opts, actor2)
            status, body = _ordinary_update(opts, target2, world2, "15a_p")
            assert status == 403, \
                f"15a (plain row in P): an ordinary update in B expected 403, got {status} {body}"
        finally:
            world2.cleanup()
    finally:
        opts.client.logout()
        world.cleanup()


@th.django_unit_test("#12924 15: a closer plain membership blocks an inherited move (#14913)")
def test_shadowing_move(opts):
    world = _World()
    try:
        actor = world.user("actor")
        root, mid, target, source = _tree(world)
        world.member(actor, root, MANAGE)
        world.member(actor, target)
        _login(opts, actor)
        _expect_move_refused(opts, world, actor, source, target, "15 plain in B")

        world2 = _World()
        try:
            actor2 = world2.user("actor2")
            root2, mid2, target2, source2 = _tree(world2)
            world2.member(actor2, root2, MANAGE)
            world2.member(actor2, mid2)
            _login(opts, actor2)
            _expect_move_refused(opts, world2, actor2, source2, target2, "15 plain in P")
        finally:
            world2.cleanup()
    finally:
        opts.client.logout()
        world.cleanup()


def _deep_chain(world, levels):
    root = world.group("r")
    node = root
    for depth in range(1, levels + 1):
        node = world.group(f"d{depth}", parent=node)
    return root, node


@th.django_unit_test("#12924 16a: root rights reach a group ten levels down (resolution)")
def test_depth_resolution(opts):
    world = _World()
    try:
        actor = world.user("actor")
        root, bottom = _deep_chain(world, 10)
        world.member(actor, root, MANAGE)
        _login(opts, actor)
        status, body = _ordinary_update(opts, bottom, world, "16a")
        assert status == 200, f"16a: an ordinary update ten levels down expected 200, got {status} {body}"
    finally:
        opts.client.logout()
        world.cleanup()


@th.django_unit_test("#12924 16: root rights allow a move to a group ten levels down")
def test_depth_move(opts):
    world = _World()
    try:
        actor = world.user("actor")
        root, bottom = _deep_chain(world, 10)
        source = world.group("a", parent=root)
        world.member(actor, root, MANAGE)
        _login(opts, actor)
        _expect_move_allowed(opts, world, actor, source, bottom, "16")
    finally:
        opts.client.logout()
        world.cleanup()


@th.django_unit_test("#12924 17a: rights in an unrelated, sibling or child group give nothing in B (resolution)")
def test_unrelated_resolution(opts):
    world = _World()
    try:
        root, mid, target, _source = _tree(world)
        unrelated = world.group("u")
        sibling = world.group("s", parent=mid)
        child = world.group("c", parent=target)
        for name, group in (("unrelated", unrelated), ("sibling", sibling), ("child", child)):
            actor = world.user(f"actor_{name}")
            world.member(actor, group, MANAGE)
            _login(opts, actor)
            status, body = _ordinary_update(opts, target, world, f"17a_{name}")
            assert status == 403, f"17a {name}: expected 403, got {status} {body}"
    finally:
        opts.client.logout()
        world.cleanup()


@th.django_unit_test("#12924 17: rights in an unrelated, sibling or child group do not allow the move")
def test_unrelated_move(opts):
    world = _World()
    try:
        root, mid, target, source = _tree(world)
        unrelated = world.group("u")
        sibling = world.group("s", parent=mid)
        child = world.group("c", parent=target)
        for name, group in (("unrelated", unrelated), ("sibling", sibling), ("child", child)):
            actor = world.user(f"actor_{name}")
            world.member(actor, group, MANAGE)
            world.member(actor, source, MANAGE)
            _login(opts, actor)
            _expect_move_refused(opts, world, actor, source, target, f"17 {name}")
    finally:
        opts.client.logout()
        world.cleanup()


@th.django_unit_test("#12924 18a: a plain root membership gives no manage rights in B (resolution)")
def test_plain_inherited_resolution(opts):
    world = _World()
    try:
        actor = world.user("actor")
        root, mid, target, _source = _tree(world)
        world.member(actor, root)
        _login(opts, actor)
        status, body = _ordinary_update(opts, target, world, "18a")
        assert status == 403, f"18a: expected 403, got {status} {body}"
    finally:
        opts.client.logout()
        world.cleanup()


@th.django_unit_test("#12924 18: a plain root membership does not allow the move")
def test_plain_inherited_move(opts):
    world = _World()
    try:
        actor = world.user("actor")
        root, mid, target, source = _tree(world)
        world.member(actor, root)
        world.member(actor, source, MANAGE)
        _login(opts, actor)
        _expect_move_refused(opts, world, actor, source, target, "18")
    finally:
        opts.client.logout()
        world.cleanup()


# ---------------------------------------------------------------------------
# 19-22: Brenda's review of 04e1bad0 (verification fail, note 317217).
# ---------------------------------------------------------------------------

def _stored(row):
    from mojo.apps.account.models import GroupMember
    return GroupMember.objects.get(pk=row.pk)


def _member_logs(row, kind):
    from mojo.apps.logit.models import Log
    return list(Log.objects.filter(kind=kind, model_id=row.pk).order_by("pk"))


@th.django_unit_test("#12924 19: a refused move or person change writes nothing, in either field order")
def test_refused_request_writes_nothing(opts):
    from mojo.apps.account.models import GroupMember
    world, actor, source, target, _admin_row = _reported_fixture()
    try:
        subject = world.user("subject")
        other = world.user("other")
        _login(opts, actor)
        grant = {"view_reports": True}
        cases = (
            ("permissions then group", [("permissions", grant), ("group", target.pk)], 403),
            ("group then permissions", [("group", target.pk), ("permissions", grant)], 403),
            ("permissions then user", [("permissions", grant), ("user", actor.pk)], 400),
            ("user then permissions", [("user", actor.pk), ("permissions", grant)], 400),
        )
        for note, pairs, expected in cases:
            row = world.member(subject if expected == 403 else other, source)
            assert not _member_logs(row, "member:permissions_changed")
            before = _stored(row)
            events = _denied_events(actor)
            members = GroupMember.objects.filter(group__in=[source, target]).count()
            status, body = _post(opts, f"/api/group/member/{row.pk}", dict(pairs))
            assert status == expected, f"{note}: expected {expected}, got {status} {body}"
            after = _stored(row)
            for field in ("group_id", "user_id", "permissions", "metadata", "is_active"):
                assert getattr(after, field) == getattr(before, field), (
                    f"{note}: {field} changed from {getattr(before, field)!r} "
                    f"to {getattr(after, field)!r} on a refused request")
            assert not _member_logs(row, "member:permissions_changed"), \
                f"{note}: a refused request left a permissions_changed record"
            assert _moved_logs(row) == 0, f"{note}: a refused request left a member:moved record"
            assert GroupMember.objects.filter(group__in=[source, target]).count() == members, \
                f"{note}: a refused request created a membership"
            if expected == 403:
                # The move check decides first in either order (Brenda 317998):
                # one group_move_denied incident naming the stored group and
                # the destination.
                from mojo.apps.incident.models.event import Event
                denied = list(Event.objects.filter(
                    uid=actor.pk, category="group_move_denied").order_by("-pk"))
                assert len(denied) == events + 1, \
                    f"{note}: expected one group_move_denied incident, got {len(denied) - events}"
                assert (f"GroupMember {row.pk} from group {source.pk} "
                        f"to group {target.pk}") in (denied[0].details or ""), \
                    f"{note}: the incident names the wrong groups: {denied[0].details!r}"
            GroupMember.objects.filter(pk=row.pk).delete()
    finally:
        opts.client.logout()
        world.cleanup()


@th.django_unit_test("#12924 20: member:moved names the stored and final groups, whatever aliases the body uses")
def test_move_audit_fields(opts):
    world = _World()
    try:
        actor = world.user("actor")
        subject = world.user("subject")
        source = world.group("a")
        middle = world.group("m")
        target = world.group("b")
        for group in (source, middle, target):
            world.member(actor, group, MANAGE)
        _login(opts, actor)

        row = world.member(subject, source)
        status, body = _post(opts, f"/api/group/member/{row.pk}",
                             {"group": middle.pk, "group_id": target.pk})
        assert status == 200, f"two aliases: expected 200, got {status} {body}"
        assert _group_of(row) == target.pk, "two aliases: the row did not reach the final group"
        logs = _member_logs(row, "member:moved")
        assert len(logs) == 1, f"two aliases: expected one member:moved record, got {len(logs)}"
        import json
        record = json.loads(logs[0].log)
        assert record == {
            "member_id": row.pk,
            "user_id": subject.pk,
            "from_group_id": source.pk,
            "to_group_id": target.pk,
            "actor_id": actor.pk,
        }, f"two aliases: wrong audit record {record}"

        back = world.member(world.user("back"), source)
        status, body = _post(opts, f"/api/group/member/{back.pk}",
                             {"group": target.pk, "group_id": source.pk})
        assert status == 200, f"net no-op: expected 200, got {status} {body}"
        assert _group_of(back) == source.pk, "net no-op: the row moved"
        assert _moved_logs(back) == 0, "net no-op: a move back to the stored group must not be logged"
    finally:
        opts.client.logout()
        world.cleanup()


@th.django_unit_test("#12924 21: root rights reach the deepest group the hierarchy accepts")
def test_deepest_valid_depth(opts):
    from mojo import errors as merrors
    from mojo.apps.account.services.group_hierarchy import MAX_ANCESTOR_DEPTH
    world = _World()
    try:
        actor = world.user("actor")
        # The deepest valid child has MAX_ANCESTOR_DEPTH groups above it.
        root, bottom = _deep_chain(world, MAX_ANCESTOR_DEPTH)
        refused = False
        try:
            world.group("too_deep", parent=bottom)
        except merrors.ValueException:
            refused = True
        assert refused, "one level below the deepest valid child must be refused"
        world.member(actor, root, MANAGE)
        _login(opts, actor)
        status, body = _ordinary_update(opts, bottom, world, "21")
        assert status == 200, (
            f"21: an update in the deepest valid group expected 200, got {status} {body}")
    finally:
        opts.client.logout()
        world.cleanup()


@th.django_unit_test("#12924 22: sending the row's own person unchanged is not a person change")
def test_unchanged_person_saves(opts):
    world, actor, source, _target, _admin_row = _reported_fixture()
    try:
        subject = world.user("subject")
        row = world.member(subject, source)
        _login(opts, actor)
        for key in ("user", "user_id"):
            status, body = _post(opts, f"/api/group/member/{row.pk}",
                                 {key: subject.pk, "metadata": {"note": key}})
            assert status == 200, f"unchanged {key}: expected 200, got {status} {body}"
            assert (_stored(row).metadata or {}).get("note") == key, \
                f"unchanged {key}: metadata was not saved"
    finally:
        opts.client.logout()
        world.cleanup()


# ---------------------------------------------------------------------------
# 23: the assistant's save tool is the same REST save, so the same rule holds
# (Rick, 317353). Called directly; no LLM.
# ---------------------------------------------------------------------------

@th.django_unit_test("#12924 23: the assistant save tool cannot move a member row")
@th.requires_app("mojo.apps.assistant")
def test_assistant_tool_move_refused(opts):
    from mojo.apps.assistant.services.tools.models import _tool_save_model_instance
    world, actor, source, target, _admin_row = _reported_fixture()
    try:
        subject = world.user("subject")
        row = world.member(subject, source)
        events = _denied_events(actor)
        result = _tool_save_model_instance({
            "app_name": "account", "model_name": "GroupMember",
            "pk": row.pk, "data": {"group": target.pk},
        }, actor)
        assert not result.get("ok"), f"assistant: the move must be refused, got {result}"
        assert "error" in result, f"assistant: expected an error result, got {result}"
        _assert_stayed(row, source, "assistant")
        assert _moved_logs(row) == 0, "assistant: a refused move left a member:moved record"
        assert _denied_events(actor) == events + 1, \
            "assistant: expected one group_move_denied incident"
    finally:
        world.cleanup()
