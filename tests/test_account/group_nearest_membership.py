"""Group permissions: inherited by default, the closest membership wins
(maestro #14913, workspace rule 96480).

Bob is a member of group A. B is a child of A, and C is a child of B. With no
membership in B or C, Bob has his A permissions in B and C. Once Bob has his
own membership in B, his A permissions no longer count in B or C; only his B
permissions matter there, whether they grant more or less.

#12924 had briefly made every membership in the chain count ("any row"); this
module pins the nearest rule in `Group.user_has_permission` directly (N1-N11)
and through REST (R1-R3).

All data is test-owned (fresh users and groups per test); nothing shared is
patched.
"""
import uuid as _uuid
from testit import helpers as th

TESTIT_TIER = "framework"

PWORD = "Gnm##near99"
MANAGE = {"manage_group": True}
PERM = "manage_group"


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
        user = _make_user(f"gnm_{name}_{self.tag}@near.test")
        self.users.append(user)
        return user

    def group(self, name, parent=None):
        from mojo.apps.account.models import Group
        group = Group.objects.create(
            name=f"gnm_{name}_{self.tag}", kind="organization", parent=parent)
        self.groups.append(group)
        return group

    def member(self, user, group, permissions=None):
        from mojo.apps.account.models import GroupMember
        return GroupMember.objects.create(
            user=user, group=group, permissions=dict(permissions or {}))

    def chain(self, levels):
        """Root plus `levels` nested groups; returns [root, level 1, ...]."""
        nodes = [self.group("l0")]
        for depth in range(1, levels + 1):
            nodes.append(self.group(f"l{depth}", parent=nodes[-1]))
        return nodes

    def cleanup(self):
        from mojo.apps.account.models import Group, GroupMember, User
        from mojo.apps.incident.models.event import Event
        from mojo.apps.logit.models import Log
        ids = [g.pk for g in self.groups]
        member_ids = list(GroupMember.objects.filter(group_id__in=ids)
                          .values_list("pk", flat=True))
        Log.objects.filter(kind="member:moved", model_id__in=member_ids).delete()
        GroupMember.objects.filter(group_id__in=ids).delete()
        for group in reversed(self.groups):
            Group.objects.filter(pk=group.pk).delete()
        uids = [u.pk for u in self.users]
        Event.objects.filter(uid__in=uids, category="group_move_denied").delete()
        User.objects.filter(pk__in=uids).delete()


def _abc(world):
    a = world.group("a")
    b = world.group("b", parent=a)
    c = world.group("c", parent=b)
    return a, b, c


def _fresh(group):
    from mojo.apps.account.models import Group
    return Group.objects.get(pk=group.pk)


def _has(group, user, check_user=False):
    return _fresh(group).user_has_permission(user, PERM, check_user=check_user)


def _expect(groups_expected, user, how):
    got = {name: _has(group, user) for name, (group, _want) in groups_expected.items()}
    want = {name: want for name, (_group, want) in groups_expected.items()}
    assert got == want, f"{how}: expected {want}, got {got}"


# ---------------------------------------------------------------------------
# N1-N11: Group.user_has_permission
# ---------------------------------------------------------------------------

@th.django_unit_test("#14913 N1: rights in A reach B and C when Bob has no closer membership")
def test_n1_inherited(opts):
    world = _World()
    try:
        bob = world.user("bob")
        a, b, c = _abc(world)
        world.member(bob, a, MANAGE)
        _expect({"A": (a, True), "B": (b, True), "C": (c, True)}, bob, "N1")
    finally:
        world.cleanup()


@th.django_unit_test("#14913 N2: a plain membership in B replaces A's rights in B and C")
def test_n2_closer_weaker_demotes(opts):
    world = _World()
    try:
        bob = world.user("bob")
        a, b, c = _abc(world)
        world.member(bob, a, MANAGE)
        world.member(bob, b)
        _expect({"A": (a, True), "B": (b, False), "C": (c, False)}, bob, "N2")
    finally:
        world.cleanup()


@th.django_unit_test("#14913 N3: a manager membership in B adds rights in B and C, not A")
def test_n3_closer_stronger_promotes(opts):
    world = _World()
    try:
        bob = world.user("bob")
        a, b, c = _abc(world)
        world.member(bob, a)
        world.member(bob, b, MANAGE)
        _expect({"A": (a, False), "B": (b, True), "C": (c, True)}, bob, "N3")
    finally:
        world.cleanup()


@th.django_unit_test("#14913 N4: an unrelated group grants nothing; a sibling under A inherits")
def test_n4_unrelated_and_sibling(opts):
    world = _World()
    try:
        bob = world.user("bob")
        a, b, _c = _abc(world)
        sibling = world.group("s", parent=a)
        unrelated = world.group("u")
        world.member(bob, a, MANAGE)
        world.member(bob, b)
        _expect({"U": (unrelated, False), "S": (sibling, True)}, bob, "N4")
    finally:
        world.cleanup()


@th.django_unit_test("#14913 N5: a 12-level chain switches at each closer membership")
def test_n5_deep_chain_switches(opts):
    world = _World()
    try:
        bob = world.user("bob")
        nodes = world.chain(12)
        world.member(bob, nodes[0], MANAGE)
        world.member(bob, nodes[5])
        world.member(bob, nodes[9], MANAGE)
        got = [_has(node, bob) for node in nodes]
        want = [True] * 5 + [False] * 4 + [True] * 4
        assert got == want, f"N5: expected {want}, got {got}"
    finally:
        world.cleanup()


@th.django_unit_test("#14913 N6: the nearest rule holds at the full hierarchy depth")
def test_n6_max_depth(opts):
    from mojo.apps.account.services import group_hierarchy
    world = _World()
    try:
        bob = world.user("bob")
        nodes = world.chain(group_hierarchy.MAX_ANCESTOR_DEPTH)
        bottom = nodes[-1]
        world.member(bob, nodes[0], MANAGE)
        plain = world.member(bob, nodes[-3])
        assert _has(bottom, bob) is False, \
            "N6: a plain row two above the bottom must decide at the bottom"
        plain.is_active = False
        plain.save()
        assert _has(bottom, bob) is True, \
            "N6: with that row inactive, root rights must reach the bottom"
    finally:
        world.cleanup()


@th.django_unit_test("#14913 N7: an inactive membership in B does not hide A's rights")
def test_n7_inactive_row_ignored(opts):
    world = _World()
    try:
        bob = world.user("bob")
        a, b, c = _abc(world)
        world.member(bob, a, MANAGE)
        row = world.member(bob, b)
        row.is_active = False
        row.save()
        _expect({"B": (b, True), "C": (c, True)}, bob, "N7")
    finally:
        world.cleanup()


@th.django_unit_test("#14913 N8: a deactivated B darkens B and C; A is unaffected")
def test_n8_deactivated_group(opts):
    world = _World()
    try:
        bob = world.user("bob")
        a, b, c = _abc(world)
        world.member(bob, a, MANAGE)
        b.is_active = False
        b.save()
        _expect({"A": (a, True), "B": (b, False), "C": (c, False)}, bob, "N8")
    finally:
        world.cleanup()


@th.django_unit_test("#14913 N9: user_has_permission agrees with get_member_for_user")
def test_n9_parity(opts):
    def compare(groups, user, how):
        for group in groups:
            fresh = _fresh(group)
            member = fresh.get_member_for_user(user, check_parents=True)
            via_member = bool(member is not None and member.has_permission(PERM))
            assert _has(group, user) == via_member, (
                f"N9 {how} {group.name}: user_has_permission={_has(group, user)}, "
                f"get_member_for_user gives {via_member}")

    def n1(world, bob, a, b, c):
        world.member(bob, a, MANAGE)

    def n2(world, bob, a, b, c):
        world.member(bob, a, MANAGE)
        world.member(bob, b)

    def n3(world, bob, a, b, c):
        world.member(bob, a)
        world.member(bob, b, MANAGE)

    def n7(world, bob, a, b, c):
        world.member(bob, a, MANAGE)
        row = world.member(bob, b)
        row.is_active = False
        row.save()

    def n8(world, bob, a, b, c):
        world.member(bob, a, MANAGE)
        b.is_active = False
        b.save()

    cases = (("N1", n1), ("N2", n2), ("N3", n3), ("N7", n7), ("N8", n8))
    for how, setup in cases:
        world = _World()
        try:
            bob = world.user("bob")
            a, b, c = _abc(world)
            setup(world, bob, a, b, c)
            compare((a, b, c), bob, how)
        finally:
            world.cleanup()


@th.django_unit_test("#14913 N10: two active rows in one group: the newest decides")
def test_n10_two_rows_newest_wins(opts):
    world = _World()
    try:
        bob = world.user("bob")
        _a, b, c = _abc(world)
        world.member(bob, b)
        world.member(bob, b, MANAGE)
        _expect({"B": (b, True), "C": (c, True)}, bob, "N10")
    finally:
        world.cleanup()


@th.django_unit_test("#14913 N11: a platform-wide permission grants only with check_user")
def test_n11_platform_permission(opts):
    world = _World()
    try:
        bob = world.user("bob")
        _a, b, _c = _abc(world)
        world.member(bob, b)
        bob.add_permission(PERM)
        assert _has(b, bob, check_user=True) is True, "N11: check_user=True must grant"
        assert _has(b, bob, check_user=False) is False, \
            "N11: check_user=False must follow the plain row in B"
    finally:
        world.cleanup()


# ---------------------------------------------------------------------------
# R1-R3: the same rule through REST
# ---------------------------------------------------------------------------

def _login(opts, user):
    from mojo.decorators.limits import clear_rate_limits
    clear_rate_limits(ip="127.0.0.1", key="login")
    opts.client.logout()
    assert opts.client.login(user.email, PWORD), \
        f"login failed for {user.email}: {opts.client.last_response.body}"


def _update(opts, row, note):
    resp = opts.client.post(f"/api/group/member/{row.pk}", {"metadata": {"note": note}})
    return resp.status_code, str(opts.client.last_response.body)


def _denied_events(user):
    from mojo.apps.incident.models.event import Event
    return Event.objects.filter(uid=user.pk, category="group_move_denied").count()


@th.django_unit_test("#14913 R1: a plain row in B blocks editing a member of C until it is removed")
def test_r1_rest_demoted_then_restored(opts):
    world = _World()
    try:
        bob = world.user("bob")
        a, b, c = _abc(world)
        world.member(bob, a, MANAGE)
        plain = world.member(bob, b)
        row = world.member(world.user("held"), c)
        _login(opts, bob)
        status, body = _update(opts, row, "r1a")
        assert status == 403, f"R1 (plain row in B): expected 403, got {status} {body}"
        plain.delete()
        status, body = _update(opts, row, "r1b")
        assert status == 200, f"R1 (B row removed): expected 200, got {status} {body}"
    finally:
        opts.client.logout()
        world.cleanup()


@th.django_unit_test("#14913 R2: a manager row in B allows editing in C but not in A")
def test_r2_rest_promoted_below_only(opts):
    world = _World()
    try:
        bob = world.user("bob")
        a, b, c = _abc(world)
        world.member(bob, a)
        world.member(bob, b, MANAGE)
        in_c = world.member(world.user("held_c"), c)
        in_a = world.member(world.user("held_a"), a)
        _login(opts, bob)
        status, body = _update(opts, in_c, "r2c")
        assert status == 200, f"R2 (member of C): expected 200, got {status} {body}"
        status, body = _update(opts, in_a, "r2a")
        assert status == 403, f"R2 (member of A): expected 403, got {status} {body}"
    finally:
        opts.client.logout()
        world.cleanup()


@th.django_unit_test("#14913 R3: a plain row in the source refuses a move at the stored-row check")
def test_r3_rest_move_refused_at_source(opts):
    from mojo.apps.account.models import GroupMember
    world = _World()
    try:
        bob = world.user("bob")
        a = world.group("a")
        source = world.group("s", parent=a)
        target = world.group("t", parent=a)
        world.member(bob, a, MANAGE)
        world.member(bob, source)
        row = world.member(world.user("subject"), source)
        _login(opts, bob)
        before = _denied_events(bob)
        resp = opts.client.post(f"/api/group/member/{row.pk}", {"group": target.pk})
        body = str(opts.client.last_response.body)
        assert resp.status_code == 403, f"R3: expected 403, got {resp.status_code} {body}"
        assert GroupMember.objects.get(pk=row.pk).group_id == source.pk, "R3: the row moved"
        assert _denied_events(bob) == before, \
            "R3: a refusal at the stored-row check files no group_move_denied"
    finally:
        opts.client.logout()
        world.cleanup()
