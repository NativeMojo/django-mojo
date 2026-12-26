"""A batch row cannot create a row in a group where the caller has no create
rights (maestro #11429).

No shipped model turns CAN_BATCH on, so this sets
WebhookSubscription.RestMeta.CAN_BATCH in-process and calls
on_rest_handle_batch directly, the same pattern as batch_group_move.py. That
RestMeta mutation is why this lives in the serial extended package (#2558).
Cleared in `finally`.
"""
import json
import uuid as _uuid

import objict
from testit import helpers as th

TESTIT_TIER = "framework"


def _request(user, group, data):
    req = objict.objict()
    req.user = user
    req.DATA = objict.objict(data)
    req.QUERY_PARAMS = objict.objict()
    req.method = "POST"
    req.group = group
    req.bearer = None
    req.ip = "127.0.0.1"
    req.path = "/api/group/webhook_subscriptions"
    req.META = {}
    req.api_key = None
    return req


@th.django_unit_test("#11429 R6: a batch row creating in a group without create rights is refused, the others save")
def test_batch_group_create_refused(opts):
    from mojo.apps.account.models import Group, GroupMember, User, WebhookSubscription
    from mojo.apps.incident.models.event import Event
    from mojo.models.rest import ACTIVE_REQUEST

    tag = _uuid.uuid4().hex[:8]
    email = f"bgc_actor_{tag}@create.test"
    groups, actor = [], None
    try:
        a = Group.objects.create(name=f"bgc_a_{tag}", kind="organization")
        b = Group.objects.create(name=f"bgc_b_{tag}", kind="organization")
        groups += [a, b]
        actor = User.objects.create_user(username=email, email=email, password="Bgc##create99")
        GroupMember.objects.create(user=actor, group=a, permissions={"manage_group": True})
        GroupMember.objects.create(user=actor, group=b, permissions={})

        def row(name, **extra):
            return dict({"url": f"https://example.com/{name}", "events": []}, **extra)

        req = _request(actor, a, {"batched": [
            row("first"), row("other", group_id=b.pk), row("last")]})
        setattr(WebhookSubscription.RestMeta, "CAN_BATCH", True)
        token = ACTIVE_REQUEST.set(req)
        try:
            resp = WebhookSubscription.on_rest_handle_batch(req)
        finally:
            ACTIVE_REQUEST.reset(token)
            delattr(WebhookSubscription.RestMeta, "CAN_BATCH")

        data = json.loads(resp.content)["data"]
        assert not WebhookSubscription.objects.filter(group=b).exists(), \
            "a batch row was created in a group the caller only belongs to"
        errors = data.get("errors") or []
        assert [e.get("index") for e in errors] == [1], \
            f"expected exactly one error entry, for index 1, got {errors!r}"
        urls = sorted(WebhookSubscription.objects.filter(group=a).values_list("url", flat=True))
        assert urls == ["https://example.com/first", "https://example.com/last"], \
            f"the rows before and after the refused one must save in A, got {urls}"
        denied = Event.objects.filter(uid=actor.pk, category="group_create_denied").count()
        assert denied == 1, f"expected one group_create_denied incident, got {denied}"
    finally:
        if "CAN_BATCH" in vars(WebhookSubscription.RestMeta):
            delattr(WebhookSubscription.RestMeta, "CAN_BATCH")
        WebhookSubscription.objects.filter(group__in=groups).delete()
        GroupMember.objects.filter(group__in=groups).delete()
        Group.objects.filter(pk__in=[g.pk for g in groups]).delete()
        if actor is not None:
            Event.objects.filter(uid=actor.pk, category="group_create_denied").delete()
            actor.delete()
