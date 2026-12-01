"""Customer profile/dispatch/guard boundaries; no provider or shared config writes."""
from testit import helpers as th

TESTIT_TIER = "core"
PREFIX = "customer-profiles-9719"


@th.django_unit_setup()
def setup_customer_profiles(opts):
    from mojo.apps.account.models import User, Group, GroupMember
    User.objects.filter(username__startswith=PREFIX).delete()
    Group.objects.filter(name__startswith=PREFIX).delete()
    opts.cp_user = User.objects.create_user(username=PREFIX + "-owner", email=PREFIX + "-owner@example.com", password="profiles-9719")
    opts.cp_other = User.objects.create_user(username=PREFIX + "-other", email=PREFIX + "-other@example.com", password="profiles-9719")
    opts.cp_group = Group.objects.create(name=PREFIX + "-one")
    opts.cp_foreign = Group.objects.create(name=PREFIX + "-two")
    opts.cp_member = GroupMember.objects.create(user=opts.cp_user, group=opts.cp_group,
                                               permissions={"assistant": True})


def _profile(opts, *, authorize=None, resolve=None, handler=None, tool_authorize=None,
             check_ready=None, limits=None):
    from mojo.apps.assistant.services import profiles
    entry = {"definition": {"name": "saved_status", "description": "Read saved status",
                            "input_schema": {"type": "object", "properties": {}}},
             "handler": handler or (lambda params, user, *, access_context: {"group": access_context.group.pk}),
             "permission": "manage_kiosks", "mutates": False,
             "customer_authorize": tool_authorize or (lambda access, params=None: True)}
    registry = {"saved_status": entry}
    def member_authorize(*, user, group, member):
        return {"allowed": bool(member and member.has_permission("assistant")), "authority": "member"}
    def resolver(access, reference):
        return {"reference": reference, "context": {"label": "Fleet"},
                "prompt_context": {"scope": access.group.pk}, "authorization_revision": "r1"}
    return profiles.register_customer_profile(
        "test_customer", "Test customer", ["saved_status"], authorize or member_authorize,
        resolve or resolver, "Read-only saved status and help.", "test_customer",
        check_ready=check_ready, limits=limits, registry={}, tool_registry=registry)


def _access(opts, profile=None):
    from mojo.apps.assistant.services import profiles
    return profiles.resolve_access(profile or _profile(opts), opts.cp_user.pk, opts.cp_group.pk, None)


def _invoke(opts, access, call, **kwargs):
    from mojo.apps.assistant.services.agent import run_assistant
    return run_assistant(
        opts.cp_user, "Show saved status", access_context=access, _llm_call=call,
        _route_state=lambda feature: {"can_invoke": True},
        _policy_loader=lambda: {"shared": {"max_output_tokens": 1024},
                                "features": {"test_customer": {"max_output_tokens": 512}}}, **kwargs)


@th.django_unit_test()
def test_profile_registration_fails_closed(opts):
    from mojo.apps.assistant.services import profiles
    from mojo.apps.assistant import register_tool
    for entry in (None, {"mutates": True, "customer_authorize": lambda access, params=None: True},
                  {"mutates": False}):
        try:
            profiles.register_customer_profile("unsafe", "Unsafe", ["bad"], lambda **kw: True,
                lambda a, r: {}, "safe", "test_customer", registry={}, tool_registry={"bad": entry})
        except ValueError:
            continue
        raise AssertionError("unknown/mutating/non-opted-in customer tools must refuse registration")
    for limits in ({"max_turns": 9}, {"message_chars": True}, {"other": 1}):
        try:
            _profile(opts, limits=limits)
        except ValueError:
            continue
        raise AssertionError("limits must only lower the fixed customer ceilings")
    assert callable(register_tool), "legacy registration remains available"


@th.django_unit_test()
def test_fresh_member_and_explicit_global_admission(opts):
    from mojo.apps.assistant.services import profiles
    access = _access(opts)
    assert access.authority == "member", "host must explicitly admit a live member"
    assert not access.user.has_permission("assistant"), "member admission must add no global grant"
    try:
        profiles.resolve_access(access.profile, opts.cp_user.pk, opts.cp_foreign.pk, None)
    except profiles.CustomerRefused:
        pass
    else:
        raise AssertionError("membership in selected group must not authorize another group")
    native = _profile(opts, authorize=lambda **kw: {"allowed": True, "authority": "global"})
    global_access = profiles.resolve_access(native, opts.cp_other.pk, opts.cp_foreign.pk, None)
    assert global_access.member is None and global_access.authority == "global", "native domain globals require an explicit host admission"
    assert [t["name"] for t in profiles.tools_for_access(global_access)] == ["saved_status"], "global admission retains the identical positive tool list"


@th.django_unit_test()
def test_authorization_and_resolver_callbacks_fail_closed(opts):
    from mojo.apps.assistant.services import profiles
    def broken(**kwargs):
        raise RuntimeError("sensitive callback failure")
    for authorize in (lambda **kw: True, lambda **kw: {"allowed": 1, "authority": "member"}, broken):
        try:
            _access(opts, _profile(opts, authorize=authorize))
        except profiles.CustomerRefused:
            continue
        raise AssertionError("truthy/malformed/raising admission callbacks must deny")
    for resolve in (lambda a, r: None, lambda a, r: {"reference": {"type": "kiosk", "kiosk": 2}, "context": {}, "prompt_context": {}}):
        try:
            _access(opts, _profile(opts, resolve=resolve))
        except profiles.CustomerRefused:
            continue
        raise AssertionError("a malformed resolver or changed canonical reference must deny")


@th.django_unit_test()
def test_passive_readiness_has_no_provider_side_effect(opts):
    from mojo.apps.assistant.services import profiles
    seen = []
    state = profiles.readiness(_access(opts), route_state=lambda feature: seen.append(feature) or {"can_invoke": False})
    assert state == {"available": False, "reason": "llm_unavailable", "retry_after": None}, "cold/disabled route must remain unavailable"
    assert seen == ["test_customer"], "readiness consults only the exact static feature"
    state = profiles.readiness(_access(opts, _profile(opts, check_ready=lambda a: True)), route_state=lambda f: {"can_invoke": True})
    assert state["reason"] == "disabled", "malformed readiness must fail closed"


@th.django_unit_test()
def test_provider_feature_limits_and_passive_reply_projection(opts):
    from mojo.apps.assistant.models import Conversation
    seen = []
    def call(messages, **kwargs):
        seen.append(kwargs)
        return {"stop_reason": "end_turn", "content": [{"type": "text", "text": 'Saved status.\n```assistant_block\n{"type":"action","actions":[{"label":"write","value":"write"}]}\n```\n```assistant_block\n{"type":"stat","label":"Online","value":3,"actions":["unsafe"]}\n```'}]}
    result = _invoke(opts, _access(opts), call)
    assert result.get("response") == "Saved status.", "existing final-reply parsing remains in use"
    assert result["blocks"] == [{"type": "stat", "label": "Online", "value": 3}], "reply permits only passive block fields"
    assert seen[0]["feature"] == "test_customer" and seen[0]["max_tokens"] == 512, "feature attribution is server-owned and output honors the smaller policy cap"
    assert set(seen[0]["context"]) == {"conversation_id", "operation_id"}, "only supported scalar attribution enters llm context"
    assert "memory" not in seen[0]["system"].lower(), "customer prompt must not load admin memory"
    row = Conversation.objects.get(pk=result["conversation_id"])
    assert row.group_id == opts.cp_group.pk and row.metadata["customer_assistant"]["version"] == 1, "existing Conversation stores the immutable binding"
    assert row.messages.filter(role="assistant").last().blocks == result["blocks"], "persistence uses the same passive projection as the reply"


@th.django_unit_test()
def test_discovery_and_parallel_dispatch_are_positive(opts):
    from mojo.apps.assistant.services import profiles
    from mojo.apps.assistant.services.agent import _execute_tools
    from mojo.apps.assistant.models import Conversation
    calls = []
    profile = _profile(opts, handler=lambda params, user, *, access_context: calls.append(access_context.group.pk) or {"saved": True})
    access = _access(opts, profile)
    row = Conversation.create_customer(access, "Parallel customer reads")
    blocks = [{"type": "tool_use", "id": str(i), "name": name, "input": {}} for i, name in enumerate(("saved_status", "query_model", "load_tools"))]
    results = _execute_tools(blocks, profile.tool_registry, access.user, row, [], None, [], access_context=access)
    assert len(results) == 3 and calls == [opts.cp_group.pk], "direct and parallel forbidden names must never dispatch even with admin-style names"
    denied = _profile(opts, tool_authorize=lambda access, params=None: {"allowed": True})
    assert profiles.tools_for_access(_access(opts, denied)) == [], "truthy customer authorizers must not expose a tool"


@th.django_unit_test()
def test_customer_tool_rejects_automatic_orm_serialization(opts):
    from mojo.apps.assistant.services.agent import _execute_customer_tool
    from mojo.apps.assistant.models import Conversation
    access = _access(opts, _profile(opts, handler=lambda p, u, *, access_context: access_context.user))
    row = Conversation.create_customer(access, "No ORM return")
    result = _execute_customer_tool({"id": "1", "name": "saved_status", "input": {}}, access, row, None, [])
    assert "safe result" in result["content"] and opts.cp_user.username not in result["content"], "ORM returns are refused without invoking default graph serialization"


@th.django_unit_test()
def test_revocation_and_revision_change_during_provider_refuse_response(opts):
    from mojo.apps.account.models import GroupMember
    from mojo.apps.assistant.models import Conversation
    def revoke(messages, **kwargs):
        GroupMember.objects.filter(pk=opts.cp_member.pk).update(is_active=False)
        return {"stop_reason": "end_turn", "content": [{"type": "text", "text": "private after revocation"}]}
    try:
        result = _invoke(opts, _access(opts), revoke)
        assert result["status_code"] == 403 and result["request_committed"] is True, "post-write membership revocation must fail closed as an uncertain committed request"
        assert "binding" not in result and "conversation_id" not in result, "revoked caller receives no stale private binding/history id"
    finally:
        GroupMember.objects.filter(pk=opts.cp_member.pk).update(is_active=True)
    revision = ["pro"]
    profile = _profile(opts, resolve=lambda a, r: {"reference": r, "context": {}, "prompt_context": {}, "authorization_revision": revision[0]})
    def downgrade(messages, **kwargs):
        revision[0] = "basic"
        return {"stop_reason": "end_turn", "content": [{"type": "text", "text": "old Pro detail"}]}
    result = _invoke(opts, _access(opts, profile), downgrade)
    assert result["status_code"] == 404 and "response" not in result, "changed authorization revision must prevent any old final response"
    assert not Conversation.objects.filter(user=opts.cp_user, messages__content="old Pro detail").exists(), "stale provider answer is never persisted"


@th.django_unit_test()
def test_errors_distinguish_proven_prewrite_and_uncertain_work(opts):
    from mojo.apps.account.services.llm_safety import LLMSafetyError
    from mojo.apps.assistant.models import Conversation
    from mojo.apps.assistant.rest.customer import _result_response
    import json
    count = Conversation.objects.filter(user=opts.cp_user).count()
    denied = _access(opts, _profile(opts, check_ready=lambda a: {"available": False, "reason": "quota_exhausted", "retry_after": 30}))
    result = _invoke(opts, denied, lambda *a, **k: None)
    assert result["status_code"] == 429 and result["request_committed"] is False, "quota refusal before persistence is proven replay-safe"
    assert Conversation.objects.filter(user=opts.cp_user).count() == count, "pre-write refusal must create no conversation"
    def unavailable(*args, **kwargs):
        raise LLMSafetyError("provider_timeout")
    result = _invoke(opts, _access(opts), unavailable)
    body = json.loads(_result_response(result).content)
    assert body["data"]["request_committed"] is True and body["data"]["conversation_id"], "mojoCall must retain post-write reconciliation metadata under body.data"
    assert body["error_code"] == "provider_timeout", "stable safe codes retain provider failure identity without raw exceptions"


@th.django_unit_test()
def test_max_turn_fallback_revalidates_after_persistence(opts):
    from mojo.apps.assistant.models import Message
    active_id = [None]
    def resolve(access, reference):
        fallback_stored = active_id[0] and Message.objects.filter(
            conversation_id=active_id[0], content__startswith="I've reached the maximum").exists()
        return {"reference": reference, "context": {}, "prompt_context": {},
                "authorization_revision": "after" if fallback_stored else "before"}
    access = _access(opts, _profile(opts, resolve=resolve, limits={"max_turns": 1}))
    def no_final_answer(messages, **kwargs):
        active_id[0] = kwargs["context"]["conversation_id"]
        return {"stop_reason": "tool_use", "content": []}
    result = _invoke(opts, access, no_final_answer)
    assert result["status_code"] == 404 and "response" not in result, "turn-limit fallback must recheck authorization after persistence before releasing a response"
    assert result["request_committed"] is True, "a stored fallback remains an uncertain committed request"
