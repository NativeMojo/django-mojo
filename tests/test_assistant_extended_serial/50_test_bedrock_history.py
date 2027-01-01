"""
An Assistant conversation on a Bedrock route keeps working when earlier, finished
answers used more than 8 tool steps (maestro item #15864).

The Assistant, the guard and the Bedrock adapter are real. Only the AWS client,
the policy settings and the metrics are faked. Serial because it patches the
shared settings singleton.
"""
import uuid
from contextlib import contextmanager
from unittest import mock

from testit import helpers as th
from testit.helpers import assert_eq, assert_true


TEST_EMAIL = "bedrock-history-15864@example.com"
TEST_GROUP = "bedrock-history-15864"
CUSTOMER_FEATURE = "history_customer"
LOOP_LIMIT_ERROR = "Assistant request failed safely (loop_limit)."


class _Client:
    """Stands in for the boto3 client: ``tool_calls`` tool requests, then text."""

    def __init__(self, tool="read_memory", tool_calls=0):
        self.tool = tool
        self.tool_calls = tool_calls
        self.calls = []

    def converse(self, **kwargs):
        self.calls.append(kwargs)
        number = len(self.calls)
        asks = number <= self.tool_calls
        content = {"text": "Here it is."}
        if asks:
            content = {"toolUse": {"toolUseId": f"live{number}", "name": self.tool, "input": {}}}
        return {
            "ResponseMetadata": {"RequestId": f"bedrock-15864-{number}"},
            "output": {"message": {"role": "assistant", "content": [content]}},
            "stopReason": "tool_use" if asks else "end_turn",
            "usage": {"inputTokens": 7, "outputTokens": 3},
        }


@th.django_unit_setup()
@th.requires_app("mojo.apps.assistant")
def setup_user(opts):
    from mojo.apps.account.models import Group, GroupMember, User
    from mojo.apps.assistant.models import Conversation

    Conversation.objects.filter(user__email=TEST_EMAIL).delete()
    User.objects.filter(email=TEST_EMAIL).delete()
    Group.objects.filter(name=TEST_GROUP).delete()
    opts.user = User.objects.create_user(
        username=TEST_EMAIL, email=TEST_EMAIL, password="TestPass1!")
    opts.user.is_email_verified = True
    opts.user.save()
    for perm in ["view_admin", "assistant"]:
        opts.user.add_permission(perm)
    opts.group = Group.objects.create(name=TEST_GROUP)
    GroupMember.objects.create(
        user=opts.user, group=opts.group, permissions={"assistant": True})


def _policy():
    limits = {
        "requests_minute": 300, "requests_hour": 600, "requests_day": 1200,
        "tokens_minute": 90000000, "tokens_hour": 200000000, "tokens_day": 400000000,
        "concurrency": 4, "max_input_bytes": 150000, "max_output_tokens": 8192,
        "timeout_seconds": 60, "max_loop_calls": 25,
    }
    route = {
        "provider": "bedrock", "model": "us.amazon.nova-2-lite-v1:0",
        "credential": "aws", "capabilities": ["text", "tools"],
        "region": "us-east-1", "reasoning_efforts": ["off"],
    }
    features = ("assistant", CUSTOMER_FEATURE)
    return {
        "version": 1, "routes": {name: dict(route) for name in features},
        "shared": dict(limits), "features": {name: dict(limits) for name in features},
        "breaker": {"auth_failures": 2, "rate_failures": 2,
                    "server_failures": 2, "open_seconds": 60},
    }


@contextmanager
def _bedrock(client):
    """Route the Assistant to Bedrock with ``client`` in place of AWS."""
    from mojo.apps.account.models import LLMCircuitBreaker, LLMRequest
    from mojo.apps.account.services import llm_safety
    from mojo.helpers import llm_providers
    from mojo.helpers.llm_providers.bedrock import BedrockProvider
    from mojo.helpers.redis import get_connection
    from mojo.helpers.settings import settings

    original_get, original_static = settings.get, settings.get_static
    static = {"LLM_SAFETY_POLICY": _policy(), "LLM_HOST_FEATURES": [CUSTOMER_FEATURE]}
    fingerprint = llm_safety.credential_fingerprint(
        "bedrock", llm_safety.BEDROCK_CREDENTIAL_IDENTITY)
    redis = get_connection()

    def patched_get(name, *args, **kwargs):
        return True if name == "LLM_ADMIN_ENABLED" else original_get(name, *args, **kwargs)

    def patched_static(name, *args, **kwargs):
        return static[name] if name in static else original_static(name, *args, **kwargs)

    def provider(name, **kwargs):
        assert name == "bedrock", f"this route must only use Bedrock, got {name}"
        return BedrockProvider(client=client, **kwargs)

    def clear():
        keys = list(redis.scan_iter(match=f"mojo:llm:bedrock:{fingerprint}:*", count=1000))
        if keys:
            redis.delete(*keys)
        LLMRequest.objects.filter(credential_fingerprint=fingerprint).delete()
        LLMCircuitBreaker.objects.filter(credential_fingerprint=fingerprint).delete()

    clear()
    try:
        with mock.patch.object(settings, "get", side_effect=patched_get), \
                mock.patch.object(settings, "get_static", side_effect=patched_static):
            digest = llm_safety.parse_policy()["hash"]
            with mock.patch.object(llm_safety, "_single_primary_value", return_value=digest), \
                    mock.patch.object(llm_safety, "emergency_stopped", return_value=False), \
                    mock.patch.object(llm_safety, "_record_metrics"), \
                    mock.patch.object(llm_safety, "_record_burn"), \
                    mock.patch.object(llm_providers, "get_provider", side_effect=provider):
                yield
    finally:
        clear()


def _store_answers(conversation, steps, tool="read_memory"):
    """Save one finished answer per entry in ``steps``, each with that many tool steps."""
    from mojo.apps.assistant.models import Message

    def add(role, content, calls=None):
        Message.objects.create(
            conversation=conversation, role=role, content=content, tool_calls=calls)

    for answer, count in enumerate(steps):
        add("user", f"question {answer}")
        for step in range(count):
            tool_id = f"saved-{answer}-{step}"
            add("assistant", "", [
                {"type": "tool_use", "id": tool_id, "name": tool, "input": {}}])
            add("tool_result", "", [
                {"type": "tool_result", "tool_use_id": tool_id, "content": "{}"}])
        add("assistant", f"answer {answer}")


def _ask(opts, client, steps, ws=False):
    """Ask a new question in a conversation that holds ``steps`` finished tool steps."""
    from mojo.apps.assistant.models import Conversation, Message
    from mojo.apps.assistant.services import agent

    conversation = Conversation.objects.create(user=opts.user, title="history")
    _store_answers(conversation, steps)
    try:
        with _bedrock(client):
            if ws:
                # The WebSocket handler saves the question before it starts the run.
                Message.objects.create(
                    conversation=conversation, role="user", content="new question")
                return agent.run_assistant_ws(opts.user, "new question", conversation.pk)
            return agent.run_assistant(
                opts.user, "new question", conversation_id=conversation.pk)
    finally:
        conversation.delete()


def _tool_results(call):
    return sum("toolResult" in block for message in call["messages"]
               for block in message["content"])


@th.tier("bug")
@th.django_unit_test("regression #15864: nine earlier tool steps block the next message on Bedrock")
@th.requires_app("mojo.apps.assistant")
def test_new_question_after_nine_earlier_steps(opts):
    for ws in (False, True):
        client = _Client()
        result = _ask(opts, client, [3, 3, 3], ws=ws)
        assert_eq(result.get("response"), "Here it is.",
                  f"the new question should be answered (ws={ws}), got {result}")
        assert_eq(len(client.calls), 1, f"one request should reach Bedrock (ws={ws})")
        assert_eq(_tool_results(client.calls[0]), 9,
                  f"the earlier steps should still be sent as context (ws={ws})")


@th.tier("bug")
@th.django_unit_test("regression #15864: nine earlier tool steps block a customer's next message")
@th.requires_app("mojo.apps.assistant")
def test_customer_question_after_nine_earlier_steps(opts):
    from mojo.apps.assistant.models import Conversation
    from mojo.apps.assistant.services import agent, profiles

    tool = {
        "definition": {"name": "saved_status", "description": "Read saved status",
                       "input_schema": {"type": "object", "properties": {}}},
        "handler": lambda params, user, *, access_context: {"ok": 1},
        "permission": "x", "mutates": False,
        "customer_authorize": lambda access, params=None: True,
    }
    profile = profiles.register_customer_profile(
        "history", "History", ["saved_status"],
        lambda **kwargs: {"allowed": True, "authority": "member"},
        lambda access, reference: {
            "reference": reference, "context": {}, "prompt_context": {},
            "authorization_revision": "r"},
        "help", CUSTOMER_FEATURE, registry={}, tool_registry={"saved_status": tool})
    access = profiles.resolve_access(profile, opts.user.pk, opts.group.pk, None)
    conversation = Conversation.create_customer(access, "history")
    _store_answers(conversation, [5, 4], tool="saved_status")
    client = _Client(tool="saved_status")
    try:
        with _bedrock(client):
            result = agent.run_assistant(
                opts.user, "new question", conversation_id=conversation.pk,
                access_context=access)
    finally:
        conversation.delete()
    assert_eq(result.get("response"), "Here it is.",
              f"the customer's new question should be answered, got {result}")
    assert_eq(len(client.calls), 1, "one request should reach Bedrock")


@th.tier("bug")
@th.django_unit_test("#15864: one answer that never stops using tools is stopped after nine calls")
@th.requires_app("mojo.apps.assistant")
def test_endless_tool_loop_is_still_stopped(opts):
    for steps in ([], [3, 3, 3]):
        client = _Client(tool_calls=1000)
        result = _ask(opts, client, steps)
        assert_eq(result.get("error"), LOOP_LIMIT_ERROR,
                  f"the loop should end in loop_limit after {sum(steps)} earlier steps, got {result}")
        assert_eq(len(client.calls), 9,
                  f"the loop should stop after nine calls with {sum(steps)} earlier steps")
        assert_true(not result.get("response"), f"a stopped loop has no answer, got {result}")
