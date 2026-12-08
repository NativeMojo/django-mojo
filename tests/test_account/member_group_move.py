"""A REST update must not move an existing GroupMember row into another group
(maestro #12924, from WMWX #12921).

The actor manages group A (member row with manage_group) and is a plain member
of group B. Updating their own A row with a `group` naming B must leave the row
in A: otherwise they carry manage_group into B, where nobody granted it.

All data is test-owned (fresh users and groups per test); nothing shared is
patched.
"""
import uuid as _uuid
from testit import helpers as th

TESTIT_TIER = "framework"

PWORD = "Mgm##move99"


def _make_user(email):
    from mojo.apps.account.models import User
    User.objects.filter(email=email).delete()
    user = User.objects.create_user(username=email, email=email, password=PWORD)
    user.is_active = True
    user.is_email_verified = True
    user.requires_mfa = False
    user.save()
    return user


def _fixture():
    from mojo.apps.account.models import Group, GroupMember
    tag = _uuid.uuid4().hex[:8]
    actor = _make_user(f"mgm_actor_{tag}@move.test")
    source = Group.objects.create(name=f"mgm_source_{tag}", kind="organization")
    target = Group.objects.create(name=f"mgm_target_{tag}", kind="organization")
    admin_row = GroupMember.objects.create(
        user=actor, group=source, permissions={"manage_group": True})
    plain_row = GroupMember.objects.create(user=actor, group=target, permissions={})
    return actor, source, target, admin_row, plain_row


def _cleanup(actor, *groups):
    from mojo.apps.account.models import GroupMember, User
    for group in groups:
        GroupMember.objects.filter(group=group).delete()
        group.delete()
    User.objects.filter(pk=actor.pk).delete()


def _login(opts, user):
    from mojo.decorators.limits import clear_rate_limits
    clear_rate_limits(ip="127.0.0.1", key="login")
    assert opts.client.login(user.email, PWORD), \
        f"login failed for {user.email}: {opts.client.last_response.body}"


def _assert_not_moved(admin_row, source, target, how):
    from mojo.apps.account.models import GroupMember
    row = GroupMember.objects.get(pk=admin_row.pk)
    assert row.group_id == source.pk, (
        f"{how}: the manage_group row must stay in source group {source.pk}, "
        f"but it is now in group {row.group_id} (target {target.pk})")
    assert not GroupMember.objects.filter(
        group=target, user_id=admin_row.user_id, permissions__manage_group=True).exists(), \
        f"{how}: the actor must not hold manage_group in target group {target.pk}"


@th.django_unit_test("member move: ?group on a member update does not move the row")
def test_query_group_does_not_move_member(opts):
    actor, source, target, admin_row, _plain = _fixture()
    try:
        _login(opts, actor)
        opts.client.post(f"/api/group/member/{admin_row.pk}?group={target.pk}",
                         {"metadata": {"note": "x"}})
        _assert_not_moved(admin_row, source, target, "?group query")
    finally:
        opts.client.logout()
        _cleanup(actor, source, target)


@th.django_unit_test("member move: body group on a member update does not move the row")
def test_body_group_does_not_move_member(opts):
    actor, source, target, admin_row, _plain = _fixture()
    try:
        _login(opts, actor)
        opts.client.post(f"/api/group/member/{admin_row.pk}", {"group": target.pk})
        _assert_not_moved(admin_row, source, target, "body group")
    finally:
        opts.client.logout()
        _cleanup(actor, source, target)
