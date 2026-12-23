"""A rule that asks for a platform-wide permission is met by a person who signed in.

GroupMember.has_permission("sys.x") reads the person's platform-wide permissions.
A session of an API key or a group token has only what the member holds in the group.
"""
import uuid as _uuid
from objict import objict
from testit import helpers as th

TESTIT_TIER = "framework"

HERE, PLATFORM = "itest_mpr_here", "itest_mpr_platform"


@th.django_unit_test("member rules: a key or group token never meets a platform-wide rule")
def test_platform_rule(opts):
    from mojo.apps.account.models import Group, GroupMember, User
    from mojo.models.rest import ACTIVE_REQUEST
    tag = _uuid.uuid4().hex[:8]
    group = Group.objects.create(name=f"mpr_{tag}", kind="organization")
    user = User.objects.create_user(username=f"mpr_{tag}", email=f"mpr_{tag}@member.test")
    try:
        user.permissions = {PLATFORM: True}
        user.save()
        member = GroupMember.objects.create(user=user, group=group, permissions={HERE: True})
        acting = objict(override_user=True, group_id=group.pk)
        for who, request, platform in (
                ("code outside a request", None, True),
                ("the person signed in", objict(user=user, api_key=None, group_token=None), True),
                ("a group token", objict(user=user, api_key=None, group_token=acting), False),
                ("a key that acts as the person", objict(user=user, api_key=acting, group_token=None), False)):
            token = ACTIVE_REQUEST.set(request)
            try:
                found = {name: member.has_permission(rule) for name, rule in (
                    ("sys", f"sys.{PLATFORM}"), ("any", [f"sys.{PLATFORM}", "itest_mpr_other"]),
                    ("either", [f"sys.{PLATFORM}", HERE]), ("here", HERE), ("bare", PLATFORM))}
            finally:
                ACTIVE_REQUEST.reset(token)
            assert found == {"sys": platform, "any": platform, "either": True, "here": True, "bare": False}, \
                f"{who}: {found}"
    finally:
        user.delete()
        group.delete()
