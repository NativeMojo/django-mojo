"""A batch row naming an FK id that does not exist behaves like one naming an
id the caller cannot view (maestro #8351).

The missing id used to fail its row with "... matching query does not exist."
in `errors`, which told the caller which ids exist. No shipped model turns
CAN_BATCH on, so this sets Ticket.RestMeta.CAN_BATCH in-process, as
batch_group_move.py does; that is why it lives in the serial package. Cleared
in `finally`.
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
    req.path = "/api/incident/ticket"
    req.META = {}
    req.api_key = None
    return req


@th.django_unit_test("#8351 R5 batch: rows with a missing and an unviewable FK id both save, link unset")
def test_batch_fk_missing(opts):
    from mojo.apps.account.models import Group, GroupMember, User
    from mojo.apps.incident.models import Incident, Ticket
    from mojo.apps.incident.models.event import Event
    from mojo.models.rest import ACTIVE_REQUEST

    tag = _uuid.uuid4().hex[:8]
    email = f"bfm_actor_{tag}@missing.test"
    groups, actor = [], None
    try:
        a = Group.objects.create(name=f"bfm_a_{tag}", kind="organization")
        b = Group.objects.create(name=f"bfm_b_{tag}", kind="organization")
        groups += [a, b]
        actor = User.objects.create_user(username=email, email=email, password="Bfm##missing99")
        GroupMember.objects.create(
            user=actor, group=a, permissions={"manage_security": True, "view_security": True})
        GroupMember.objects.create(user=actor, group=b, permissions={})
        hidden = Incident.objects.create(group=b, title="bfm", category="bfm_test")
        missing = Incident.objects.order_by("-pk").values_list("pk", flat=True).first() + 10000

        req = _request(actor, a, {"batched": [
            {"title": f"bfm hidden {tag}", "incident": hidden.pk},
            {"title": f"bfm missing {tag}", "incident": missing}]})
        setattr(Ticket.RestMeta, "CAN_BATCH", True)
        token = ACTIVE_REQUEST.set(req)
        try:
            resp = Ticket.on_rest_handle_batch(req)
        finally:
            ACTIVE_REQUEST.reset(token)
            delattr(Ticket.RestMeta, "CAN_BATCH")

        data = json.loads(resp.content)["data"]
        assert not data.get("errors"), f"neither row may report an error, got {data.get('errors')!r}"
        rows = list(Ticket.objects.filter(group=a).order_by("pk").values_list("title", "incident_id"))
        assert rows == [(f"bfm hidden {tag}", None), (f"bfm missing {tag}", None)], \
            f"both rows must save in A without the link, got {rows}"
        denied = Event.objects.filter(uid=actor.pk, category="fk_attach_denied").order_by("pk")
        seen = [(e.metadata.get("branch"), e.metadata.get("related_id")) for e in denied]
        assert seen == [("related_pk_assign", hidden.pk), ("related_pk_missing", missing)], \
            f"each skip must be audited with the id sent, got {seen}"
    finally:
        if "CAN_BATCH" in vars(Ticket.RestMeta):
            delattr(Ticket.RestMeta, "CAN_BATCH")
        Ticket.objects.filter(group__in=groups).delete()
        Incident.objects.filter(group__in=groups).delete()
        GroupMember.objects.filter(group__in=groups).delete()
        Group.objects.filter(pk__in=[g.pk for g in groups]).delete()
        if actor is not None:
            Event.objects.filter(uid=actor.pk, category="fk_attach_denied").delete()
            actor.delete()
