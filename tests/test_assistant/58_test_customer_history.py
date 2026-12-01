"""Native customer history partitions, reserved metadata, and legacy aliases."""
import json
from testit import helpers as th

TESTIT_TIER = "core"
PREFIX = "customer-history-9719"


@th.django_unit_setup()
def setup_customer_history(opts):
    from mojo.apps.account.models import User, Group, GroupMember
    User.objects.filter(username__startswith=PREFIX).delete()
    Group.objects.filter(name__startswith=PREFIX).delete()
    opts.ch_user = User.objects.create_user(username=PREFIX + "-owner", email=PREFIX + "-owner@example.com", password="history-9719")
    opts.ch_other = User.objects.create_user(username=PREFIX + "-other", email=PREFIX + "-other@example.com", password="history-9719")
    opts.ch_admin = User.objects.create_user(username=PREFIX + "-admin", email=PREFIX + "-admin@example.com", password="history-9719")
    opts.ch_group = Group.objects.create(name=PREFIX + "-one")
    opts.ch_foreign = Group.objects.create(name=PREFIX + "-two")
    opts.ch_member = GroupMember.objects.create(user=opts.ch_user, group=opts.ch_group,
                                               permissions={"assistant": True})
    opts.ch_admin.is_email_verified = True
    opts.ch_admin.requires_mfa = False
    opts.ch_admin.permissions = {"view_admin": True}
    opts.ch_admin.save()


def _profile(opts, revision=None):
    from mojo.apps.assistant.services import profiles
    return profiles.register_customer_profile(
        "history_customer", "History", [],
        lambda **kw: {"allowed": kw["member"] is not None, "authority": "member"},
        lambda a, r: {"reference": r, "context": {"label": "Current scope"},
                      "prompt_context": {}, "authorization_revision": (revision or ["r1"])[0]},
        "Read-only help", "history_customer", registry={}, tool_registry={})


def _access(opts, profile=None, reference=None):
    from mojo.apps.assistant.services.profiles import resolve_access
    return resolve_access(profile or _profile(opts), opts.ch_user.pk, opts.ch_group.pk, reference)


def _request(opts, access=None, method="GET", params=None, user=None):
    from django.test import RequestFactory
    from objict import objict
    from mojo.apps.assistant.rest.customer import _native_history_request
    request = RequestFactory().get("/api/assistant/customer/conversation", data=params or {})
    request.method = method
    request.user = user or opts.ch_user
    request.bearer = "bearer"
    request.api_key = request.group_token = request.user_api_key = request.oauth_grant = None
    request.DATA = objict.fromdict(params or {})
    request.QUERY_PARAMS = request.GET
    request.group = None
    request.ip = "127.0.0.1"
    if access:
        _native_history_request(request, access, None)
    return request


@th.django_unit_test()
def test_native_collection_partitions_before_count_and_paging(opts):
    from mojo.apps.assistant.models import Conversation
    access = _access(opts)
    own = [Conversation.create_customer(access, f"history {i}") for i in range(3)]
    legacy = Conversation.objects.create(user=opts.ch_user, title="legacy private")
    other_context = Conversation.create_customer(_access(opts, reference={"type": "kiosk", "kiosk": 99}), "other context")
    foreign = Conversation.objects.create(user=opts.ch_other, group=opts.ch_foreign, title="foreign")
    target = {row.pk for row in own}
    assert not opts.ch_user.has_permission(["view_admin", "assistant"]) and not opts.ch_user.is_superuser, "native customer history must work for an ordinary explicitly admitted member"
    response = Conversation.on_rest_request(_request(opts, access, params={"size": 1, "start": 1, "sort": "id"}))
    body = json.loads(response.content)
    assert isinstance(body["data"], list) and body["count"] == 3, "count must include only exact user/profile/group/context before slicing"
    assert body["start"] == 1 and body["size"] == 1 and body["data"][0]["id"] == own[1].pk, "native paging stays intact"
    assert body["data"][0]["binding"] == access.binding, "every native row exposes the exact authorized binding"
    counted = json.loads(Conversation.on_rest_request(_request(opts, access, params={"_mode": "count"})).content)
    assert counted["count"] == len(target), "native count mode uses the same scoped queryset"
    assert {legacy.pk, other_context.pk, foreign.pk}.isdisjoint(target), "fixtures must represent separate partitions"
    Conversation.objects.filter(pk__in=[row.pk for row in own] + [legacy.pk, other_context.pk, foreign.pk]).delete()


@th.django_unit_test()
def test_detail_and_delete_use_both_native_permission_hooks(opts):
    from mojo.apps.assistant.models import Conversation, Message
    access = _access(opts)
    row = Conversation.create_customer(access, "customer details")
    Message.objects.create(conversation=row, role="assistant", content="Saved detail", blocks=[
        {"type": "action", "actions": [{"value": "write"}]},
        {"type": "alert", "level": "info", "message": "read only"}])
    Message.objects.create(conversation=row, role="tool_result", content="private tool trace")
    request = _request(opts, access)
    data = json.loads(Conversation.on_rest_request(request, row.pk).content)["data"]
    assert data["binding"] == access.binding and len(data["messages"]) == 1, "customer graph excludes tool internals and unrelated messages"
    assert data["messages"][0]["blocks"] == [{"type": "alert", "level": "info", "message": "read only"}], "history repeats the positive passive projection"
    foreign_request = _request(opts, _access(opts, reference={"type": "kiosk", "kiosk": 1}))
    assert row.check_view_permission([], foreign_request) is False, "view hook must reject mismatched canonical context"
    assert row.check_edit_permission([], foreign_request) is False, "delete/edit hook must reject the same mismatch"
    response = Conversation.on_rest_request(_request(opts, access, method="DELETE"), row.pk)
    assert response.status_code == 200 and not Conversation.objects.filter(pk=row.pk).exists(), "native authorized delete remains supported"


@th.django_unit_test()
def test_revision_excludes_old_history_and_continuation(opts):
    from mojo.apps.assistant.models import Conversation
    from mojo.apps.assistant.services import profiles
    from mojo.apps.assistant.services.agent import run_assistant
    revision = ["pro-subtree-a"]
    profile = _profile(opts, revision)
    access = _access(opts, profile)
    row = Conversation.create_customer(access, "old Pro history")
    revision[0] = "basic-subtree-b"
    fresh = _access(opts, profile)
    assert fresh.context_key != access.context_key, "rights/placement/package revision creates an empty opaque partition"
    body = json.loads(Conversation.on_rest_request(_request(opts, fresh)).content)
    assert body["count"] == 0 and body["data"] == [], "old authorized data must be removed before native history counts"
    result = run_assistant(opts.ch_user, "continue", row.pk, access_context=fresh)
    assert result["status_code"] == 404 and result["request_committed"] is False, "old history cannot be continued or injected into another prompt"
    try:
        access.validate_conversation(row)
    except profiles.CustomerRefused:
        pass
    else:
        raise AssertionError("stale access context must reject detail, tools and provider reuse")


@th.django_unit_test()
def test_marker_presence_deleted_group_and_legacy_query_choke_point(opts):
    from mojo.apps.assistant.models import Conversation
    from mojo.apps.assistant.services import profiles
    from mojo.apps.assistant.services.tools.models import _apply_owner_group_filter, _build_request
    own = Conversation.create_customer(_access(opts), "private customer")
    malformed = []
    for value in (None, {}, "broken"):
        row = Conversation.objects.create(user=opts.ch_user, title="malformed customer")
        Conversation.objects.filter(pk=row.pk).update(metadata={"customer_assistant": value})
        row.refresh_from_db()
        malformed.append(row)
        assert profiles.marked(row), "marker presence includes null/malformed marker values"
        assert row.check_view_permission([], _request(opts, user=opts.ch_admin)) is False, "global admin cannot read customer markers through legacy detail"
        assert row.check_edit_permission([], _request(opts, user=opts.ch_admin)) is False, "global admin cannot delete through legacy aliases"
    legacy = Conversation.objects.create(user=opts.ch_user, title="ordinary admin history")
    request = _build_request(opts.ch_admin)
    visible = set(_apply_owner_group_filter(Conversation, request, Conversation.objects.filter(user=opts.ch_user)).values_list("pk", flat=True))
    assert legacy.pk in visible and {own.pk, *(r.pk for r in malformed)}.isdisjoint(visible), "shared query/count/aggregate/export filter must exclude customer markers before global early return"
    original_group = own.group_id
    Conversation.objects.filter(pk=own.pk).update(group=None)
    own.refresh_from_db()
    try:
        _access(opts).validate_conversation(own)
    except profiles.CustomerRefused:
        pass
    else:
        raise AssertionError("SET_NULL/deleted group cannot turn customer history into admin history")
    assert own.group_id is None and original_group, "fixture simulates the FK deletion state"


@th.django_unit_test()
def test_generic_model_rows_counts_aggregates_exports_exclude_customer(opts):
    from mojo.apps.assistant.models import Conversation
    from mojo.apps.assistant.services.tools import models
    row = Conversation.create_customer(_access(opts), "do not export customer")
    params = {"app_name": "assistant", "model_name": "Conversation", "filters": {"id": row.pk}}
    queried = models._tool_query_model(params, opts.ch_admin)
    counted = models._tool_query_model({**params, "count_only": True}, opts.ch_admin)
    aggregate = models._tool_aggregate_model({**params, "aggregations": [{"field": "id", "func": "count", "alias": "total"}]}, opts.ch_admin)
    exported = models._tool_export_data(params, opts.ch_admin)
    assert queried.get("total") == 0 and queried.get("results") == [], "generic model rows cannot alias a private transcript"
    assert counted.get("count") == 0, "generic count cannot reveal marked conversation existence"
    assert aggregate.get("result", aggregate.get("results", {})).get("total") == 0, "generic aggregation applies the same customer exclusion"
    assert exported.get("row_count", 0) == 0, "generic export must contain no protected conversation rows"


@th.django_unit_test()
def test_external_saves_cannot_mint_remove_or_rebind_customer_metadata(opts):
    from mojo import errors as me
    from mojo.apps.assistant.models import Conversation
    from mojo.apps.assistant.services.tools.models import _tool_save_model_instance
    access = _access(opts)
    row = Conversation.create_customer(access, "immutable customer binding")
    legacy = Conversation.objects.create(user=opts.ch_user, title="legacy")
    assert Conversation.get_rest_meta_prop("CAN_CREATE") is False and Conversation.get_rest_meta_prop("CAN_UPDATE") is False, "unsupported REST/model generic saves must be hard-disabled"
    try:
        legacy.on_rest_save(_request(opts), {"metadata": {"customer_assistant": access.marker}})
    except me.PermissionDeniedException:
        pass
    else:
        raise AssertionError("direct on_rest_save must not mint a reserved marker")
    for field, value in (("metadata", {}), ("user_id", opts.ch_other.pk), ("group_id", opts.ch_foreign.pk)):
        row.refresh_from_db()
        setattr(row, field, value)
        try:
            row.save()
        except me.PermissionDeniedException:
            continue
        raise AssertionError("model save must preserve immutable customer binding: " + field)
    denied = _tool_save_model_instance({"app_name": "assistant", "model_name": "Conversation", "pk": legacy.pk,
                                       "data": {"metadata": {"customer_assistant": access.marker}}}, opts.ch_admin)
    assert "error" in denied, "generic admin save tool must honor the hard update gate"


@th.django_unit_test()
def test_request_identity_and_context_validation(opts):
    from mojo.apps.assistant.services import profiles
    request = _request(opts, params={"profile": "history_customer", "group": opts.ch_group.pk})
    for kind in ("mcp", "apikey", None):
        request.bearer = kind
        try:
            profiles.request_access(request)
        except profiles.CustomerRefused:
            continue
        raise AssertionError("customer v1 must only admit real-user JWT sessions")
    for context in ({"type": "kiosk", "kiosk": True}, {"type": "kiosk", "kiosk": -1}, {"type": "group", "group": 1}, []):
        try:
            profiles.canonical_reference(context)
        except profiles.CustomerRefused as exc:
            assert exc.status == 400, "invalid context must be malformed input"
            continue
        raise AssertionError("malformed context must fail closed")


@th.django_unit_test()
def test_legacy_rest_keeps_ordinary_history_and_hides_customer(opts):
    from mojo.apps.assistant.models import Conversation
    row = Conversation.create_customer(_access(opts), "private customer legacy exclusion")
    legacy = Conversation.objects.create(user=opts.ch_user, title="retained admin conversation")
    assert opts.client.login(opts.ch_admin.username, "history-9719"), "native user session must authenticate"
    response = opts.client.get("/api/assistant/conversation", params={"id__in": f"{row.pk},{legacy.pk}"})
    assert response.status_code == 200, "legacy admin history remains available"
    assert [item["id"] for item in response.json["data"]] == [legacy.pk], "legacy native list must filter customer markers without hiding ordinary rows"
    denied = opts.client.get(f"/api/assistant/conversation/{row.pk}")
    assert denied.status_code == 403, "legacy detail refuses customer rows even for their owner/global admin"
