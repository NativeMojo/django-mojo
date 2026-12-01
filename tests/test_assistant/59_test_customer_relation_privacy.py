"""Conversation private partitions cannot be enumerated through User/Group joins.

Native reverse filters/counts/distincts and generic model-tool filters must
respect the related Conversation model's public all-rows policy. Direct
ordinary legacy history retains its established owner/operator behavior.
"""
from testit import helpers as th

TESTIT_TIER = "core"
PREFIX = "customer-relations-9719"
PASSWORD = "Relations9719!"
PRIVATE_TITLE = PREFIX + "-private-title"
PRIVATE_TEXT = PREFIX + "-private-message"


@th.django_unit_setup()
def setup_customer_relations(opts):
    from mojo.apps.account.models import User, Group, GroupMember
    from mojo.apps.assistant.models import Conversation, Message
    from mojo.apps.assistant.services import profiles

    User.objects.filter(username__startswith=PREFIX).delete()
    Group.objects.filter(name__startswith=PREFIX).delete()
    users = []
    for role in ("owner", "operator"):
        user = User.objects.create_user(username=PREFIX + "-" + role,
            email=PREFIX + "-" + role + "@example.com", password=PASSWORD)
        user.is_email_verified = True
        user.requires_mfa = False
        user.save()
        users.append(user)
    opts.cr_owner, opts.cr_operator = users
    opts.cr_operator.permissions = {"view_admin": True, "manage_users": True, "manage_groups": True}
    opts.cr_operator.save()
    opts.cr_group = Group.objects.create(name=PREFIX + "-group")
    GroupMember.objects.create(user=opts.cr_owner, group=opts.cr_group,
                               permissions={"assistant": True})
    profile = profiles.register_customer_profile(
        "relation_customer", "Relation privacy", [],
        lambda **kw: {"allowed": kw["member"] is not None, "authority": "member"},
        lambda access, reference: {"reference": reference, "context": {}, "prompt_context": {}},
        "Read-only help", "relation_customer", registry={}, tool_registry={})
    access = profiles.resolve_access(profile, opts.cr_owner.pk, opts.cr_group.pk, None)
    opts.cr_customer = Conversation.create_customer(access, PRIVATE_TITLE)
    Message.objects.create(conversation=opts.cr_customer, role="assistant", content=PRIVATE_TEXT)
    opts.cr_legacy = Conversation.objects.create(user=opts.cr_owner,
                                                group=opts.cr_group, title=PREFIX + "-legacy")
    Message.objects.create(conversation=opts.cr_legacy, role="assistant", content="Legacy visible")


def _login(opts):
    assert opts.client.login(opts.cr_operator.username, PASSWORD), "test operator must authenticate through the native API"


def _roots(opts):
    return (("/api/user", {"id": opts.cr_owner.pk}, "User"),
            ("/api/group", {"id": opts.cr_group.pk}, "Group"))


@th.django_unit_test()
def test_conversation_never_claims_unrestricted_relation_visibility(opts):
    from mojo.apps.assistant.models import Conversation
    from mojo.apps.assistant.services.tools.models import _build_request
    for user in (opts.cr_owner, opts.cr_operator):
        assert Conversation.rest_viewer_can_list_all(_build_request(user)) is False, "owner/operator history policy never permits listing every customer partition"


@th.django_unit_test()
def test_native_user_reverse_title_and_message_counts_are_refused(opts):
    _login(opts)
    failures = []
    for field, value in (("assistant_conversations__title__startswith", PRIVATE_TITLE),
                         ("assistant_conversations__messages__content__startswith", PRIVATE_TEXT)):
        response = opts.client.get("/api/user", params={"id": opts.cr_owner.pk, "_mode": "count", field: value})
        if response.status_code != 400:
            failures.append(f"{field}: {response.status_code} {response.json}")
    assert not failures, "native User count must refuse private conversation walks: " + str(failures)


@th.django_unit_test()
def test_native_group_reverse_title_and_message_counts_are_refused(opts):
    _login(opts)
    failures = []
    for field, value in (("assistant_conversations__title__startswith", PRIVATE_TITLE),
                         ("assistant_conversations__messages__content__startswith", PRIVATE_TEXT)):
        response = opts.client.get("/api/group", params={"id": opts.cr_group.pk, "_mode": "count", field: value})
        if response.status_code != 400:
            failures.append(f"{field}: {response.status_code} {response.json}")
    assert not failures, "native Group count must refuse private conversation walks: " + str(failures)


@th.django_unit_test()
def test_native_reverse_distinct_and_aggregation_are_refused(opts):
    _login(opts)
    failures = []
    for endpoint, filters, _model in _roots(opts):
        for mode in ("distinct", "summary"):
            for field in ("assistant_conversations__id", "assistant_conversations__messages__id"):
                response = opts.client.get(endpoint, params={**filters, "_mode": mode, "_field": field})
                if response.status_code != 400:
                    failures.append(f"{endpoint} {mode} {field}: {response.status_code} {response.json}")
    assert not failures, "native relation distinct/aggregation must refuse: " + str(failures)


@th.django_unit_test()
def test_generic_model_reverse_rows_count_aggregate_export_are_refused(opts):
    from mojo.apps.assistant.services.tools import models
    failures = []
    for _endpoint, filters, model in _roots(opts):
        for field, value in (("assistant_conversations__title__startswith", PRIVATE_TITLE),
                             ("assistant_conversations__messages__content__startswith", PRIVATE_TEXT)):
            base = {"app_name": "account", "model_name": model, "filters": {**filters, field: value}}
            results = (
                models._tool_query_model(base, opts.cr_operator),
                models._tool_query_model({**base, "count_only": True}, opts.cr_operator),
                models._tool_aggregate_model({**base, "aggregations": [{"field": "id", "func": "count", "alias": "total"}]}, opts.cr_operator),
                models._tool_export_data(base, opts.cr_operator),
            )
            for kind, result in zip(("rows", "count", "aggregate", "export"), results):
                if "not available" not in result.get("error", ""):
                    failures.append(f"{model} {field} {kind}: {result}")
    assert not failures, "generic tools must refuse private relation walks before execution: " + str(failures)


@th.django_unit_test()
def test_legacy_direct_history_remains_available(opts):
    _login(opts)
    response = opts.client.get("/api/assistant/conversation", params={"id__in": f"{opts.cr_legacy.pk},{opts.cr_customer.pk}"})
    assert response.status_code == 200, "operator may still read ordinary legacy history"
    assert [row["id"] for row in response.json["data"]] == [opts.cr_legacy.pk], "direct legacy list preserves unmarked history and excludes marked partitions"
    detail = opts.client.get(f"/api/assistant/conversation/{opts.cr_legacy.pk}", params={"graph": "detail"})
    assert detail.status_code == 200 and "Legacy visible" in str(detail.json), "direct legacy detail remains governed by existing owner/operator policy"
