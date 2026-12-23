"""The group an API key ends up in decides who may put it there.

Creating a key needs the right to manage keys in the key's own group, however
the request names that group. Moving a key also needs the right to give, in the
new group, every protected permission the key holds. Managers of a parent
group, group keys and platform administrators keep their reach.

All data is test-owned; nothing shared is patched.
"""
import uuid as _uuid
from testit import helpers as th

TESTIT_TIER = "framework"

PWORD = "Akg##group99"
MANAGE = {"manage_group": True}
PATH = "/api/group/apikey"
# In the framework's own protection floor, so no setting is needed.
PROTECTED = "geoip_sync"


class _World:
    """Users and groups one test makes, removed by cleanup()."""

    def __init__(self, opts):
        self.client, self.tag, self.users, self.groups = opts.client, _uuid.uuid4().hex[:8], [], []

    def user(self, *perms):
        from mojo.apps.account.models import User
        email = f"akg_{len(self.users)}_{self.tag}@key.test"
        user = User.objects.create_user(username=email, email=email, password=PWORD)
        user.is_active = user.is_email_verified = True
        user.requires_mfa = False
        user.permissions = {perm: True for perm in perms}
        user.save()
        self.users.append(user)
        return user

    def group(self, parent=None):
        from mojo.apps.account.models import Group
        group = Group.objects.create(
            name=f"akg_{len(self.groups)}_{self.tag}", kind="organization", parent=parent)
        self.groups.append(group)
        return group

    def member(self, user, group, permissions=None):
        from mojo.apps.account.models import GroupMember
        GroupMember.objects.create(user=user, group=group, permissions=dict(permissions or {}))

    def sign_in(self, user):
        from mojo.decorators.limits import clear_rate_limits
        clear_rate_limits(ip="127.0.0.1", key="login")
        self.client.logout()
        assert self.client.login(user.email, PWORD), f"login failed: {self.client.last_response.body}"

    def use_key(self, group, **permissions):
        from mojo.apps.account.models import ApiKey
        _key, token = ApiKey.create_for_group(group, "akg caller", permissions=permissions)
        self.client.logout()
        self.client.access_token, self.client.bearer = token, "apikey"
        self.client.is_authenticated = True

    def post(self, path, **body):
        resp = self.client.post(path, body)
        return resp.status_code, str(self.client.last_response.body)

    def named(self, group, name):
        from mojo.apps.account.models import ApiKey
        return ApiKey.objects.filter(group=group, name=name).count()

    def cleanup(self):
        from mojo.apps.account.models import ApiKey, Group, GroupMember, User
        self.client.logout()
        ids = [g.pk for g in self.groups]
        ApiKey.objects.filter(group_id__in=ids).delete()
        GroupMember.objects.filter(group_id__in=ids).delete()
        for group in reversed(self.groups):
            Group.objects.filter(pk=group.pk).delete()
        User.objects.filter(pk__in=[u.pk for u in self.users]).delete()


def _group_of(key):
    from mojo.apps.account.models import ApiKey
    return ApiKey.objects.filter(pk=key.pk).values_list("group_id", flat=True).first()


@th.django_unit_test("api key group: a key is created only where the caller manages keys")
def test_create_needs_the_keys_own_group(opts):
    w = _World(opts)
    try:
        manager, own, other = w.user(), w.group(), w.group()
        w.member(manager, own, MANAGE)
        w.member(manager, other)
        w.sign_in(manager)
        for how, path, body in (
                ("group, then group_id", PATH, {"group": own.pk, "group_id": other.pk}),
                ("group_id, then group", PATH, {"group_id": other.pk, "group": own.pk}),
                ("group in the address", f"{PATH}?group={own.pk}", {"group_id": other.pk})):
            status, answer = w.post(path, name=f"akg {how}", permissions={"view_things": True}, **body)
            assert w.named(other, f"akg {how}") == 0, f"{how}: a key was made in a group they only belong to"
            assert status == (200 if w.named(own, f"akg {how}") else 403), f"{how}: {status} {answer}"
        status, answer = w.post(PATH, name="akg own", group=own.pk, permissions={"view_things": True})
        assert status == 200 and w.named(own, "akg own") == 1, f"their own group still works: {status} {answer}"
    finally:
        w.cleanup()


@th.django_unit_test("api key group: parent managers, their keys and administrators still reach child groups")
def test_create_keeps_its_reach(opts):
    w = _World(opts)
    try:
        parent = w.group()
        child, stranger = w.group(parent), w.group()
        manager, admin = w.user(), w.user("manage_groups")
        w.member(manager, parent, MANAGE)
        w.sign_in(manager)
        for how, body in (("named", {"group": child.pk}),
                          ("as group_id", {"group": parent.pk, "group_id": child.pk})):
            status, answer = w.post(PATH, name=f"akg {how}", **body)
            assert status == 200 and w.named(child, f"akg {how}") == 1, \
                f"a parent's manager, child {how}: {status} {answer}"
        w.sign_in(admin)
        status, answer = w.post(PATH, name="akg admin", group=parent.pk, group_id=stranger.pk)
        assert status == 200 and w.named(stranger, "akg admin") == 1, \
            f"a platform administrator: {status} {answer}"
        w.use_key(parent, groups=True)
        status, answer = w.post(PATH, name="akg by key", group_id=child.pk)
        assert status == 200 and w.named(child, "akg by key") == 1, f"a parent's key: {status} {answer}"
        status, answer = w.post(PATH, name="akg skipped", group_id=stranger.pk)
        assert (status, w.named(stranger, "akg skipped"), w.named(parent, "akg skipped")) == (200, 0, 1), \
            f"a group it cannot see is skipped, and the key is made in its own: {status} {answer}"
    finally:
        w.cleanup()


@th.django_unit_test("api key group: a move needs the right to give what the key holds")
def test_move_judges_what_the_key_holds(opts):
    from mojo.apps.account.models import ApiKey
    w = _World(opts)
    try:
        manager, admin = w.user(), w.user("manage_groups")
        source, target = w.group(), w.group()
        for group in (source, target):
            w.member(manager, group, MANAGE)
        plain, _ = ApiKey.create_for_group(source, "akg plain", permissions={"view_things": True})
        special, _ = ApiKey.create_for_group(
            source, "akg special", permissions={PROTECTED: True, "view_things": True})
        w.sign_in(manager)
        status, answer = w.post(f"{PATH}/{plain.pk}", group=target.pk)
        assert status == 200 and _group_of(plain) == target.pk, \
            f"a manager of both groups moves an ordinary key: {status} {answer}"
        for body in ({"group": target.pk}, {"group_id": target.pk},
                     {"permissions": {"view_things": False}, "group": target.pk}):
            status, answer = w.post(f"{PATH}/{special.pk}", **body)
            assert _group_of(special) == source.pk, f"{body}: a key with a protected permission moved"
            assert status == 403, f"{body}: expected 403, got {status} {answer}"
        status, answer = w.post(f"{PATH}/{special.pk}", name="akg renamed", group=source.pk)
        assert status == 200, f"other edits of that key still work: {status} {answer}"
        child, held = w.group(source), {"view_things": True}
        w.use_key(source, manage_group=True)
        plain, _ = ApiKey.create_for_group(source, "akg plain", permissions=held)
        status, answer = w.post(f"{PATH}/{plain.pk}", group=child.pk)
        assert status == 200 and _group_of(plain) == child.pk, \
            f"a group's key moves an ordinary key in its own groups: {status} {answer}"
        status, answer = w.post(f"{PATH}/{special.pk}", group=child.pk)
        assert status == 403 and _group_of(special) == source.pk, \
            f"but not one with a protected permission: {status} {answer}"
        w.sign_in(admin)
        status, answer = w.post(f"{PATH}/{special.pk}", group=target.pk)
        assert status == 200 and _group_of(special) == target.pk, \
            f"a platform administrator moves it: {status} {answer}"
    finally:
        w.cleanup()


@th.django_unit_test("api key group: a key's token and the person it acts as are not plain posted fields")
def test_token_and_person_are_not_posted_fields(opts):
    import hashlib
    from mojo.apps.account.models import ApiKey
    w = _World(opts)
    try:
        manager, person, other, group = w.user(), w.user(), w.user(), w.group()
        w.member(manager, group, MANAGE)
        for user in (person, other):
            w.member(user, group)
        w.sign_in(manager)
        key, token = ApiKey.create_for_group(
            group, "akg token", user=person, override_user=True, issued_by=person)
        rows = ApiKey.objects.filter(pk=key.pk)
        kept = ("token_hash", "mojo_secrets", "user_id", "override_user", "user_linked_by_id",
                "user_linked_at", "override_enabled_by_id", "override_enabled_at")
        before = rows.values(*kept).get()
        posted = hashlib.sha256(b"akg posted").hexdigest()
        for name, value, expected in (
                ("token_hash", posted, 200), ("token", "akg posted", 200), ("mojo_secrets", "akg posted", 200),
                ("secrets", {"token": "akg posted"}, 200), ("secret", "akg posted", 200),
                ("user_linked_by_id", other.pk, 200), ("override_enabled_by_id", other.pk, 200),
                ("user", other.pk, 403), ("user_id", other.pk, 403)):
            status, answer = w.post(f"{PATH}/{key.pk}", name=f"akg {name}", **{name: value})
            assert rows.values(*kept).get() == before, f"{name}: the posted value replaced a stored one"
            assert status == expected, f"{name}: {status} {answer}"
            assert expected != 200 or rows.get().name == f"akg {name}", f"{name}: the other field still saves"
        assert rows.get().get_token() == token, "the key's own token is still the stored one"
        status, answer = w.post(PATH, name="akg made", group=group.pk, token_hash=posted)
        assert status == 200 and not ApiKey.objects.filter(token_hash=posted).exists(), \
            f"nor is it taken for a new key: {status} {answer}"
    finally:
        w.cleanup()
