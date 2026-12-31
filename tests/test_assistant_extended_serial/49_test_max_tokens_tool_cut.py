"""
An Assistant turn that stops at the length limit inside a tool call leaves a
conversation that still works (maestro item #11027).

The cut call never ran, so it has no tool_result. It must not be stored, and
the next request must not carry it. Serial because it patches the shared
settings singleton and ``llm.call``.
"""
import copy
from contextlib import contextmanager
from unittest import mock
from testit import helpers as th
from testit.helpers import assert_true, assert_eq


TEST_EMAIL = "max-tokens-tool-cut-admin@example.com"
TEXT = "Let me look that up."
CUT_CALL = {"type": "tool_use", "id": "toolu_cut", "name": "read_memory", "input": {}}
NEXT_REPLY = {"stop_reason": "end_turn", "content": [{"type": "text", "text": "Here it is."}]}


@th.django_unit_setup()
@th.requires_app("mojo.apps.assistant")
def setup_user(opts):
    from mojo.apps.account.models import User
    from mojo.apps.assistant.models import Conversation

    Conversation.objects.filter(user__email=TEST_EMAIL).delete()
    User.objects.filter(email=TEST_EMAIL).delete()
    opts.user = User.objects.create_user(
        username=TEST_EMAIL, email=TEST_EMAIL, password="TestPass1!")
    opts.user.is_email_verified = True
    opts.user.save()
    for perm in ["view_admin", "assistant"]:
        opts.user.add_permission(perm)


@contextmanager
def _fake_model(turns):
    """Answer with ``turns`` in order; yields the messages of each request."""
    from mojo.helpers import llm
    from mojo.helpers.settings import settings

    orig_get = settings.get
    replies = iter(turns)
    requests = []

    def patched_get(name, *args, **kwargs):
        if name == "LLM_ADMIN_ENABLED":
            return True
        return orig_get(name, *args, **kwargs)

    def call(messages, **kwargs):
        requests.append(copy.deepcopy(messages))
        return next(replies)

    with mock.patch.object(settings, "get", side_effect=patched_get), \
            mock.patch.object(llm, "get_api_key", return_value="test-key"), \
            mock.patch(
                "mojo.apps.account.services.llm_safety.route_state",
                return_value={"ready": True, "error": ""}), \
            mock.patch("mojo.helpers.llm.call", side_effect=call):
        yield requests


def _last_assistant(conversation_id):
    from mojo.apps.assistant.models import Message
    return Message.objects.filter(
        conversation_id=conversation_id, role="assistant").order_by("created", "pk").last()


def _blocks(message, kind):
    content = message["content"]
    return [b for b in content if b.get("type") == kind] if isinstance(content, list) else []


def _assert_every_call_answered(messages):
    for pos, message in enumerate(messages):
        called = {b["id"] for b in _blocks(message, "tool_use")}
        following = messages[pos + 1] if pos + 1 < len(messages) else {"content": []}
        answered = {b["tool_use_id"] for b in _blocks(following, "tool_result")}
        assert_true(called <= answered,
                    f"tool calls {called - answered} have no tool_result right after them: {messages}")


@th.django_unit_test("regression #11027: a tool call cut at max_tokens is stored and blocks the next turn")
@th.requires_app("mojo.apps.assistant")
def test_text_and_cut_call_then_next_turn(opts):
    from mojo.apps.assistant.models import Conversation
    from mojo.apps.assistant.services.agent import run_assistant

    cut = {"stop_reason": "max_tokens", "content": [{"type": "text", "text": TEXT}, CUT_CALL]}
    with _fake_model([cut, NEXT_REPLY]) as requests:
        first = run_assistant(opts.user, "look it up")
        stored = _last_assistant(first["conversation_id"])
        second = run_assistant(opts.user, "go on", conversation_id=first["conversation_id"])

    assert_eq(first["response"], TEXT, "the cut turn's text is still the reply")
    assert_eq(first["tool_calls_made"], [], "the cut call never runs")
    assert_eq((stored.content, stored.tool_calls), (TEXT, None),
              "the text is stored and the cut call is not")
    assert_eq(second.get("response"), "Here it is.", f"the next turn should answer, got {second}")
    _assert_every_call_answered(requests[1])
    texts = [b["text"] for m in requests[1] for b in _blocks(m, "text")]
    assert_eq(texts, [TEXT], "the next request carries the cut turn's text once")
    Conversation.objects.filter(pk=first["conversation_id"]).delete()


@th.django_unit_test()
@th.requires_app("mojo.apps.assistant")
def test_cut_call_only_gets_fixed_message(opts):
    from mojo.apps.assistant.models import Conversation
    from mojo.apps.assistant.services.agent import run_assistant, _EMPTY_REPLY_MESSAGES

    with _fake_model([{"stop_reason": "max_tokens", "content": [CUT_CALL]}]):
        result = run_assistant(opts.user, "look it up")
    fixed = _EMPTY_REPLY_MESSAGES["max_tokens"]
    stored = _last_assistant(result["conversation_id"])
    assert_eq(result["response"], fixed, "a turn with only a cut call returns the fixed message")
    assert_eq((stored.content, stored.tool_calls), (fixed, None),
              "the fixed message is stored and the cut call is not")
    Conversation.objects.filter(pk=result["conversation_id"]).delete()


@th.django_unit_test()
@th.requires_app("mojo.apps.assistant")
def test_answered_step_then_cut_call_only(opts):
    from mojo.apps.assistant.models import Conversation
    from mojo.apps.assistant.services.agent import run_assistant

    step = {"stop_reason": "tool_use", "content": [
        {"type": "text", "text": TEXT},
        {"type": "tool_use", "id": "toolu_ok", "name": "read_memory", "input": {}}]}
    cut = {"stop_reason": "max_tokens", "content": [CUT_CALL]}
    with _fake_model([step, cut, NEXT_REPLY]) as requests:
        first = run_assistant(opts.user, "look it up")
        second = run_assistant(opts.user, "go on", conversation_id=first["conversation_id"])

    assert_eq(first["response"], TEXT, "the step's text is the reply")
    assert_eq(second.get("response"), "Here it is.", f"the next turn should answer, got {second}")
    request = requests[2]
    assert_eq([m["role"] for m in request], ["user", "assistant", "user", "user"],
              "the cut turn adds no assistant message")
    assert_true(all(m["content"] for m in request), f"no message may be empty, got {request}")
    assert_eq([b["id"] for b in _blocks(request[1], "tool_use")], ["toolu_ok"],
              "the answered call is replayed")
    _assert_every_call_answered(request)
    Conversation.objects.filter(pk=first["conversation_id"]).delete()
