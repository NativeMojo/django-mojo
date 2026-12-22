"""A batch row cannot move a row to a group where the caller has no save
rights (maestro #12924, Rick 317353).

No shipped model turns CAN_BATCH on, so this sets ChatRoom.RestMeta.CAN_BATCH
in-process and calls on_rest_handle_batch directly, the same pattern as
tests/test_models/batch_row_permissions.py. That RestMeta mutation is why this
lives in the serial extended package (#2558). Cleared in `finally`.

Checks the batch contract: the refused row gets an indexed error entry, the
other row in the batch still saves, the refused room is unchanged after a
reload, and a `group_move_denied` incident is filed.
"""
import json
import uuid as _uuid

import objict
from testit import helpers as th

TESTIT_TIER = "framework"

MANAGE_CHAT = {"manage_chat": True}


def _user(email):
    from mojo.apps.account.models import User
    User.objects.filter(email=email).delete()
    user = User.objects.create_user(username=email, email=email, password="Bgm##move99")
    user.is_active = True
    user.is_email_verified = True
    user.save()
    return user


def _request(user, group, data):
    req = objict.objict()
    req.user = user
    req.DATA = objict.objict(data)
    req.QUERY_PARAMS = objict.objict()
    req.method = "POST"
    req.group = group
    req.bearer = None
    req.ip = "127.0.0.1"
    req.path = "/api/chat/room"
    req.META = {}
    req.api_key = None
    return req


@th.django_unit_test("#12924 batch: a row moving a room to a group without save rights is refused, the other row saves")
@th.requires_app("mojo.apps.chat")
def test_batch_group_move_refused(opts):
    from mojo.apps.account.models import Group, GroupMember, User
    from mojo.apps.chat.models import ChatRoom
    from mojo.apps.incident.models.event import Event
    from mojo.models.rest import ACTIVE_REQUEST

    tag = _uuid.uuid4().hex[:8]
    groups, users = [], []
    try:
        source = Group.objects.create(name=f"bgm_a_{tag}", kind="organization")
        target = Group.objects.create(name=f"bgm_b_{tag}", kind="organization")
        groups += [source, target]
        actor = _user(f"bgm_actor_{tag}@move.test")
        owner = _user(f"bgm_owner_{tag}@move.test")
        users += [actor, owner]
        # manage_chat in A; a plain member of B, which passes the FK VIEW
        # check on B but holds no save rights there.
        GroupMember.objects.create(user=actor, group=source, permissions=dict(MANAGE_CHAT))
        GroupMember.objects.create(user=actor, group=target, permissions={})
        # Rooms owned by someone else, so ChatRoom's "owner" save rule does
        # not apply to the actor.
        kept = ChatRoom.objects.create(name=f"bgm_kept_{tag}", group=source, user=owner)
        moved = ChatRoom.objects.create(name=f"bgm_moved_{tag}", group=source, user=owner)

        before = Event.objects.filter(uid=actor.pk, category="group_move_denied").count()
        setattr(ChatRoom.RestMeta, "CAN_BATCH", True)
        req = _request(actor, source, {"batched": [
            {"id": kept.pk, "name": f"bgm_renamed_{tag}"},
            {"id": moved.pk, "group": target.pk},
        ]})
        token = ACTIVE_REQUEST.set(req)
        try:
            resp = ChatRoom.on_rest_handle_batch(req)
        finally:
            ACTIVE_REQUEST.reset(token)
            delattr(ChatRoom.RestMeta, "CAN_BATCH")

        body = json.loads(resp.content)
        assert body.get("status") is True, f"batch response failed: {body!r}"
        data = body["data"]
        errors = data.get("errors") or []
        assert [e.get("index") for e in errors] == [1], \
            f"expected exactly one error entry, for index 1, got {errors!r}"
        assert data["count"] == 1, f"only the allowed row counts, got count={data['count']}"
        kept.refresh_from_db()
        moved.refresh_from_db()
        assert kept.name == f"bgm_renamed_{tag}", f"the allowed row did not save: {kept.name!r}"
        assert moved.group_id == source.pk, \
            f"the refused row moved to group {moved.group_id}"
        after = Event.objects.filter(uid=actor.pk, category="group_move_denied").count()
        assert after == before + 1, f"expected one group_move_denied incident, got {after - before}"
    finally:
        if hasattr(ChatRoom.RestMeta, "CAN_BATCH"):
            delattr(ChatRoom.RestMeta, "CAN_BATCH")
        ChatRoom.objects.filter(name__startswith=f"bgm_").filter(name__endswith=tag).delete()
        ChatRoom.objects.filter(name=f"bgm_renamed_{tag}").delete()
        Event.objects.filter(uid__in=[u.pk for u in users], category="group_move_denied").delete()
        GroupMember.objects.filter(group__in=groups).delete()
        Group.objects.filter(pk__in=[g.pk for g in groups]).delete()
        User.objects.filter(pk__in=[u.pk for u in users]).delete()
