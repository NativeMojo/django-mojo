"""A REST create writes its row in a group only where the caller could create
it (maestro #11429).

The create check runs in the group the request names (`?group=`). The body can
then name another one: `group_id`, or a parent record whose group owns the row.
That attach needs only VIEW, which any member passes, so a manager of A who was
a plain member of B created rows in B. Now a create that lands in another group
re-runs the same create check there, and a refusal is a 403 with a
`group_create_denied` incident and nothing written.

All data is test-owned; nothing shared is patched.
"""
import uuid as _uuid
from testit import helpers as th

TESTIT_TIER = "framework"

PWORD = "Gcr##create99"
MANAGE = {"manage_group": True}
DOCIT = {"manage_docit": True}
HOOKS = "/api/group/webhook_subscriptions"


class _World:
    def __init__(self, opts):
        self.client = opts.client
        self.tag = _uuid.uuid4().hex[:8]
        self.users = []
        self.groups = []

    def user(self, name, *global_perms, superuser=False):
        from mojo.apps.account.models import User
        email = f"gcr_{name}_{self.tag}@create.test"
        User.objects.filter(email=email).delete()
        user = User.objects.create_user(username=email, email=email, password=PWORD)
        user.is_active = True
        user.is_email_verified = True
        user.requires_mfa = False
        user.is_superuser = superuser
        for perm in global_perms:
            user.permissions[perm] = True
        user.save()
        self.users.append(user)
        return user

    def group(self, name, parent=None):
        from mojo.apps.account.models import Group
        group = Group.objects.create(
            name=f"gcr_{name}_{self.tag}", kind="organization", parent=parent)
        self.groups.append(group)
        return group

    def member(self, user, group, permissions=None):
        from mojo.apps.account.models import GroupMember
        return GroupMember.objects.create(
            user=user, group=group, permissions=dict(permissions or {}))

    def reported(self, permissions=MANAGE):
        """The reported shape: actor manages A and is a plain member of B."""
        actor, a, b = self.user("actor"), self.group("a"), self.group("b")
        self.member(actor, a, permissions)
        self.member(actor, b)
        self.sign_in(actor)
        return actor, a, b

    def sign_in(self, user):
        from mojo.decorators.limits import clear_rate_limits
        clear_rate_limits(ip="127.0.0.1", key="login")
        self.client.logout()
        assert self.client.login(user.email, PWORD), \
            f"login failed for {user.email}: {self.client.last_response.body}"

    def post(self, path, body):
        resp = self.client.post(path, body)
        return resp.status_code, str(self.client.last_response.body)

    def hook(self, query, **body):
        """Create a webhook subscription; `query` is the ?group= group or None."""
        path = HOOKS if query is None else f"{HOOKS}?group={query.pk}"
        return self.post(path, dict(
            {"url": "https://example.com/gcr-hook", "events": ["gcr.test"]}, **body))

    def cleanup(self):
        from mojo.apps.account.models import Group, GroupMember, User, WebhookSubscription
        from mojo.apps.chat.models import ChatRoom
        from mojo.apps.docit.models import Book, Page
        from mojo.apps.incident.models.event import Event
        self.client.logout()
        ids = [g.pk for g in self.groups]
        uids = [u.pk for u in self.users]
        WebhookSubscription.objects.filter(group_id__in=ids).delete()
        ChatRoom.objects.filter(group_id__in=ids).delete()
        Page.objects.filter(book__group_id__in=ids).delete()
        Book.objects.filter(group_id__in=ids).delete()
        GroupMember.objects.filter(group_id__in=ids).delete()
        for group in reversed(self.groups):
            Group.objects.filter(pk=group.pk).delete()
        Event.objects.filter(
            uid__in=uids, category__in=["group_create_denied", "fk_attach_denied"]).delete()
        User.objects.filter(pk__in=uids).delete()


def _hooks(group):
    from mojo.apps.account.models import WebhookSubscription
    return WebhookSubscription.objects.filter(group=group).count()


def _events(user, category="group_create_denied"):
    from mojo.apps.incident.models.event import Event
    return list(Event.objects.filter(uid=user.pk, category=category))


# -- refused -----------------------------------------------------------------

@th.django_unit_test("#11429 R1/G10: group_id cannot create a row in a group the caller only belongs to")
def test_group_id_create_refused(opts):
    w = _World(opts)
    try:
        actor, a, b = w.reported()
        status, body = w.hook(a, group_id=b.pk)
        assert _hooks(b) == 0, "a row was created in a group the caller only belongs to"
        assert _hooks(a) == 0, "a refused create must write nothing, not fall back to the request's group"
        assert status == 403, f"expected 403, got {status} {body}"
        events = _events(actor)
        assert len(events) == 1, f"expected one group_create_denied incident, got {len(events)}"
        meta = events[0].metadata
        assert meta.get("requested_group_id") == a.pk, f"requested group id missing: {meta}"
        assert meta.get("landing_group_id") == b.pk, f"landing group id missing: {meta}"
        assert meta.get("model_name") == "WebhookSubscription", f"model name missing: {meta}"
    finally:
        w.cleanup()


@th.django_unit_test("#11429 R2: a string group_id is refused the same way")
def test_string_group_id_create_refused(opts):
    w = _World(opts)
    try:
        actor, a, b = w.reported()
        status, body = w.hook(a, group_id=str(b.pk))
        assert _hooks(b) == 0, "a string group_id created a row in the other group"
        assert status == 403, f"expected 403, got {status} {body}"
        assert len(_events(actor)) == 1, "expected one group_create_denied incident"
    finally:
        w.cleanup()


@th.django_unit_test("#11429 R3: a GROUP_FIELD model refuses the other group in either spelling")
def test_group_field_create_refused(opts):
    """docit Book declares GROUP_FIELD = "group". A JSON `group` overrides the
    query string, so it names the request's group and was already refused."""
    from mojo.apps.docit.models import Book
    w = _World(opts)
    try:
        actor, a, b = w.reported(DOCIT)
        for key in ("group", "group_id"):
            status, body = w.post(
                f"/api/docit/book?group={a.pk}", {"title": f"gcr {key} {w.tag}", key: b.pk})
            assert not Book.objects.filter(group=b).exists(), \
                f"{key}: a book was created in a group the caller only belongs to"
            assert status == 403, f"{key}: expected 403, got {status} {body}"
        assert len(_events(actor)) == 1, "only the group_id create reaches the landing check"
    finally:
        w.cleanup()


@th.django_unit_test("#11429 R4: a parent record cannot carry a new row into another group")
def test_related_path_create_refused(opts):
    """docit Page has GROUP_FIELD = "book__group": the book's group owns the page,
    and the body names no group at all."""
    from mojo.apps.docit.models import Book, Page
    w = _World(opts)
    try:
        actor, a, b = w.reported(DOCIT)
        author = w.user("author")
        book = Book.objects.create(
            title=f"gcr_book_{w.tag}", group=b, user=author,
            created_by=author, modified_by=author)
        status, body = w.post(
            f"/api/docit/page?group={a.pk}",
            {"title": f"gcr page {w.tag}", "content": "x", "book": book.pk})
        assert not Page.objects.filter(book=book).exists(), \
            "a page was created in another group's book"
        assert status == 403, f"expected 403, got {status} {body}"
        assert len(_events(actor)) == 1, "expected one group_create_denied incident"
    finally:
        w.cleanup()


@th.django_unit_test("#11429 R7: being stamped as the new row's owner grants nothing in the other group")
def test_owner_stamp_does_not_allow_create(opts):
    """ShortLink has "owner" in SAVE_PERMS and its `user` is stamped with the
    creator before the check, so a check given the instance would pass."""
    from mojo.apps.shortlink.models import ShortLink
    w = _World(opts)
    code = f"g{w.tag}"
    try:
        actor, a, b = w.reported({"manage_shortlinks": True})
        status, body = w.post(
            f"/api/shortlink/link?group={a.pk}",
            {"code": code, "url": "https://example.com/gcr", "group_id": b.pk})
        assert not ShortLink.objects.filter(code=code).exists(), \
            "the creator's owner stamp let a row into another group"
        assert status == 403, f"expected 403, got {status} {body}"
        assert len(_events(actor)) == 1, "expected one group_create_denied incident"
        status, body = w.post(
            f"/api/shortlink/link?group={a.pk}",
            {"code": code, "url": "https://example.com/gcr"})
        assert status == 200, f"the same create in the caller's own group failed: {status} {body}"
        link = ShortLink.objects.get(code=code)
        assert (link.group_id, link.user_id) == (a.pk, actor.pk), \
            f"expected the creator stamped as owner in A, got {link.user_id} in {link.group_id}"
    finally:
        ShortLink.objects.filter(code=code).delete()
        w.cleanup()


@th.django_unit_test("#11429 R5: a plain membership in the child outranks a parent manager's rights")
def test_nearest_membership_decides(opts):
    w = _World(opts)
    try:
        actor, parent = w.user("actor"), w.group("p")
        child = w.group("c", parent=parent)
        w.member(actor, parent, MANAGE)
        w.member(actor, child)
        w.sign_in(actor)
        status, body = w.hook(parent, group_id=child.pk)
        assert _hooks(child) == 0, "the closest membership grants nothing, yet a row was created"
        assert status == 403, f"expected 403, got {status} {body}"
    finally:
        w.cleanup()


# -- still allowed -----------------------------------------------------------

@th.django_unit_test("#11429 G1: naming the request's own group is not a second check")
def test_same_group_create(opts):
    w = _World(opts)
    try:
        actor, a, _b = w.reported()
        status, body = w.hook(a, group_id=a.pk)
        assert status == 200 and _hooks(a) == 1, f"expected a row in A, got {status} {body}"
        assert _events(actor) == [], "an allowed create must file no incident"
    finally:
        w.cleanup()


@th.django_unit_test("#11429 G2/G3: a parent manager creates in a child, named either way")
def test_parent_manager_creates_in_child(opts):
    w = _World(opts)
    try:
        actor, parent = w.user("actor"), w.group("p")
        child = w.group("c", parent=parent)
        w.member(actor, parent, MANAGE)
        w.sign_in(actor)
        status, body = w.hook(parent, group_id=child.pk)
        assert status == 200 and _hooks(child) == 1, f"child as group_id: {status} {body}"
        status, body = w.hook(child)
        assert status == 200 and _hooks(child) == 2, f"child as ?group=: {status} {body}"
        assert _hooks(parent) == 0, "neither row belongs to the parent"
    finally:
        w.cleanup()


@th.django_unit_test("#11429 G4/G5: platform staff and superusers keep their reach")
def test_platform_reach(opts):
    w = _World(opts)
    try:
        a, b = w.group("a"), w.group("b")
        w.sign_in(w.user("staff", "manage_groups"))
        status, body = w.hook(a, group_id=b.pk)
        assert status == 200 and _hooks(b) == 1, f"global manage_groups: {status} {body}"
        w.sign_in(w.user("root", superuser=True))
        status, body = w.hook(None, group_id=b.pk)
        assert status == 200 and _hooks(b) == 2, f"superuser with no ?group: {status} {body}"
        assert _hooks(a) == 0, "both rows belong to B"
    finally:
        w.cleanup()


@th.django_unit_test("#11429 G6: a group the caller cannot see is still skipped, and the row lands in its own")
def test_unviewable_group_is_skipped(opts):
    w = _World(opts)
    try:
        actor, a, b = w.user("actor"), w.group("a"), w.group("b")
        w.member(actor, a, MANAGE)
        w.sign_in(actor)
        status, body = w.hook(a, group_id=b.pk)
        assert status == 200, f"expected 200, got {status} {body}"
        assert (_hooks(a), _hooks(b)) == (1, 0), "the row must land in the request's group"
        assert len(_events(actor, "fk_attach_denied")) == 1, "the skip must still be audited"
        assert _events(actor) == [], "a skipped group is not a refused create"
    finally:
        w.cleanup()


@th.django_unit_test("#11429 G7: a model any signed-in user may create keeps working across groups")
@th.requires_app("mojo.apps.chat")
def test_authenticated_create_model(opts):
    from mojo.apps.chat.models import ChatRoom
    w = _World(opts)
    try:
        _actor, a, b = w.reported()
        status, body = w.post(
            f"/api/chat/room?group={a.pk}", {"name": f"gcr_room_{w.tag}", "group_id": b.pk})
        assert status == 200, f"expected 200, got {status} {body}"
        assert ChatRoom.objects.filter(group=b, name=f"gcr_room_{w.tag}").count() == 1, \
            "the room must be created in B"
    finally:
        w.cleanup()


@th.django_unit_test("#11429 G8: server code using the system request is not checked")
def test_system_request_create(opts):
    from mojo.apps.account.models import WebhookSubscription
    from mojo.models.rest import system_request
    w = _World(opts)
    try:
        a, b = w.group("a"), w.group("b")
        for group in (None, a):
            request = system_request()
            request.group = group
            row = WebhookSubscription.create_from_dict(
                {"group_id": b.pk, "url": "https://example.com/gcr-sys", "events": []},
                request=request)
            assert row.group_id == b.pk, f"request group {group}: landed in {row.group_id}"
    finally:
        w.cleanup()


@th.django_unit_test("#11429 G9: a nested group object does not choose the group")
def test_nested_group_object(opts):
    w = _World(opts)
    try:
        _actor, a, b = w.reported()
        status, body = w.hook(a, group_id={"id": b.pk})
        assert status == 200, f"expected 200, got {status} {body}"
        assert (_hooks(a), _hooks(b)) == (1, 0), "the row must land in the request's group"
    finally:
        w.cleanup()
