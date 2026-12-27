"""Moving any group-owned row to another group needs SAVE on the destination
(maestro #12924, regression 12).

The generic REST save checked SAVE against the row as stored, then re-pointed
its `group` FK after only a VIEW check on the new group, which any member
passes. WebhookSubscription and an ApiKey with no linked user moved that way.
Now the move re-runs the model's own SAVE+VIEW check against the destination,
through the same effective (inherited) group resolution, and a refusal is a
403 with a `group_move_denied` incident and nothing saved.

All data is test-owned; nothing shared is patched.
"""
import uuid as _uuid
from testit import helpers as th

TESTIT_TIER = "framework"

PWORD = "Gmp##move99"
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
    def __init__(self):
        self.tag = _uuid.uuid4().hex[:8]
        self.users = []
        self.groups = []

    def user(self, name):
        user = _make_user(f"gmp_{name}_{self.tag}@move.test")
        self.users.append(user)
        return user

    def group(self, name, parent=None):
        from mojo.apps.account.models import Group
        group = Group.objects.create(
            name=f"gmp_{name}_{self.tag}", kind="organization", parent=parent)
        self.groups.append(group)
        return group

    def member(self, user, group, permissions=None):
        from mojo.apps.account.models import GroupMember
        return GroupMember.objects.create(
            user=user, group=group, permissions=dict(permissions or {}))

    def cleanup(self):
        from mojo.apps.account.models import ApiKey, Group, GroupMember, User, WebhookSubscription
        from mojo.apps.incident.models.event import Event
        ids = [g.pk for g in self.groups]
        WebhookSubscription.objects.filter(group_id__in=ids).delete()
        ApiKey.objects.filter(group_id__in=ids).delete()
        GroupMember.objects.filter(group_id__in=ids).delete()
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


def _subscription(group):
    from mojo.apps.account.models import WebhookSubscription
    return WebhookSubscription.objects.create(
        group=group, url="https://example.com/gmp-hook", events=["gmp.test"])


def _group_id(model, pk):
    return model.objects.filter(pk=pk).values_list("group_id", flat=True).first()


def _denied(user):
    from mojo.apps.incident.models.event import Event
    return Event.objects.filter(uid=user.pk, category="group_move_denied").count()


def _reported(world):
    """Actor manages A, is a plain member of B."""
    actor = world.user("actor")
    source = world.group("a")
    target = world.group("b")
    world.member(actor, source, MANAGE)
    world.member(actor, target)
    return actor, source, target


@th.django_unit_test("#12924 12: a webhook subscription cannot move to a group the caller only views")
def test_webhook_move_refused(opts):
    from mojo.apps.account.models import WebhookSubscription
    world = _World()
    try:
        actor, source, target = _reported(world)
        sub = _subscription(source)
        _login(opts, actor)
        status, body = _post(opts, f"/api/group/webhook_subscriptions/{sub.pk}",
                             {"group": target.pk})
        assert _group_id(WebhookSubscription, sub.pk) == source.pk, \
            "the webhook subscription moved to a group the caller only views"
        assert status == 403, f"expected 403, got {status} {body}"
        assert _denied(actor) == 1, "expected one group_move_denied incident"
    finally:
        opts.client.logout()
        world.cleanup()


@th.django_unit_test("#12924 12: an unlinked API key cannot move to a group the caller only views")
def test_unlinked_api_key_move_refused(opts):
    from mojo.apps.account.models import ApiKey
    world = _World()
    try:
        actor, source, target = _reported(world)
        key, _token = ApiKey.create_for_group(source, f"gmp key {world.tag}")
        assert key.user_id is None
        _login(opts, actor)
        status, body = _post(opts, f"/api/group/apikey/{key.pk}", {"group": target.pk})
        assert _group_id(ApiKey, key.pk) == source.pk, \
            "the unlinked API key moved to a group the caller only views"
        assert status == 403, f"expected 403, got {status} {body}"
        assert _denied(actor) == 1, "expected one group_move_denied incident"
    finally:
        opts.client.logout()
        world.cleanup()


@th.django_unit_test("#8351 G4: group rights alone cannot move a row to no group, in any spelling")
def test_webhook_move_to_no_group_refused(opts):
    from mojo.apps.account.models import WebhookSubscription
    from mojo.apps.incident.models.event import Event
    world = _World()
    try:
        actor = world.user("actor")
        source = world.group("a")
        world.member(actor, source, MANAGE)
        sub = _subscription(source)
        _login(opts, actor)
        for body in ({"group": None}, {"group_id": None}, {"group_id": ""}, {"group_id": 0}):
            status, answer = _post(opts, f"/api/group/webhook_subscriptions/{sub.pk}", body)
            assert status == 403, f"{body}: expected 403, got {status} {answer}"
            assert _group_id(WebhookSubscription, sub.pk) == source.pk, f"{body}: the row left its group"
            events = Event.objects.filter(uid=actor.pk, category="group_move_denied")
            targets = [e.metadata.get("to_group_id") for e in events]
            assert targets == [None], f"{body}: expected one refused move to no group, got {targets}"
            events.delete()
    finally:
        opts.client.logout()
        world.cleanup()


@th.django_unit_test("#12924 12 control: a manager of both groups moves a webhook subscription")
def test_webhook_move_by_manager_of_both(opts):
    from mojo.apps.account.models import WebhookSubscription
    world = _World()
    try:
        actor = world.user("actor")
        source = world.group("a")
        target = world.group("b")
        world.member(actor, source, MANAGE)
        world.member(actor, target, MANAGE)
        sub = _subscription(source)
        _login(opts, actor)
        status, body = _post(opts, f"/api/group/webhook_subscriptions/{sub.pk}",
                             {"group": target.pk})
        assert status == 200, f"expected 200, got {status} {body}"
        assert _group_id(WebhookSubscription, sub.pk) == target.pk, "the subscription did not move"
        assert _denied(actor) == 0
    finally:
        opts.client.logout()
        world.cleanup()


@th.django_unit_test("#12924 12 rev 2: root manage rights move a webhook subscription two levels down")
def test_webhook_move_by_root_manager(opts):
    from mojo.apps.account.models import WebhookSubscription
    world = _World()
    try:
        actor = world.user("actor")
        root = world.group("r")
        mid = world.group("p", parent=root)
        target = world.group("b", parent=mid)
        source = world.group("a", parent=root)
        world.member(actor, root, MANAGE)
        sub = _subscription(source)
        _login(opts, actor)
        status, body = _post(opts, f"/api/group/webhook_subscriptions/{sub.pk}",
                             {"group": target.pk})
        assert status == 200, f"expected 200, got {status} {body}"
        assert _group_id(WebhookSubscription, sub.pk) == target.pk, "the subscription did not move"
    finally:
        opts.client.logout()
        world.cleanup()


def _row_request(user):
    """Synthetic request rich enough for on_rest_save, as batch rows see it."""
    import objict
    req = objict.objict()
    req.user = user
    req.DATA = objict.objict()
    req.QUERY_PARAMS = objict.objict()
    req.method = "POST"
    req.group = None
    req.bearer = None
    req.ip = "127.0.0.1"
    req.path = "/api/group/webhook_subscriptions"
    req.META = {}
    req.api_key = None
    return req


@th.django_unit_test("#12924 6: a batch row update cannot move a row to a group the caller only views")
def test_batch_row_move_refused(opts):
    """Each batch row runs instance.update_from_dict(item) after its per-row
    permission check (on_rest_handle_batch). Drive that exact call, so no
    model's CAN_BATCH has to be patched on."""
    from mojo import errors as merrors
    from mojo.apps.account.models import WebhookSubscription
    from mojo.models.rest import ACTIVE_REQUEST
    world = _World()
    try:
        actor, source, target = _reported(world)
        sub = _subscription(source)
        row = WebhookSubscription.objects.get(pk=sub.pk)
        token = ACTIVE_REQUEST.set(_row_request(actor))
        try:
            refused = False
            try:
                row.update_from_dict({"group": target.pk})
            except merrors.PermissionDeniedException:
                refused = True
        finally:
            ACTIVE_REQUEST.reset(token)
        assert _group_id(WebhookSubscription, sub.pk) == source.pk, \
            "a batch row moved the subscription to a group the caller only views"
        assert refused, "the batch row move must raise PermissionDeniedException"
    finally:
        world.cleanup()
