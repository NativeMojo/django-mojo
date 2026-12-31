"""
A shortened history never starts inside an answer (maestro item #15800).

Only the newest rows of a conversation are sent. A tool step is two rows, the
calls and then their results, so the cut could send a result whose call was
left behind, which the provider refuses. The step is now left out and the
question that opened the turn is sent in its place, within the same limit.
"""
import copy

from testit import helpers as th
from testit.helpers import assert_eq


TEST_EMAIL = "history-cut-user@example.com"
GROUP_NAME = "a15800_history_cut"
CONV_TITLE = "a15800_history_cut"


@th.django_unit_setup()
@th.requires_app("mojo.apps.assistant")
def setup_user(opts):
    from mojo.apps.account.models import Group, GroupMember, User
    from mojo.apps.assistant.models import Conversation

    Conversation.objects.filter(user__email=TEST_EMAIL).delete()
    User.objects.filter(email=TEST_EMAIL).delete()
    Group.objects.filter(name=GROUP_NAME).delete()
    opts.user = User.objects.create_user(
        username=TEST_EMAIL, email=TEST_EMAIL, password="TestPass1!")
    opts.group = Group.objects.create(name=GROUP_NAME)
    GroupMember.objects.create(
        user=opts.user, group=opts.group, permissions={"assistant": True})


def _text(text):
    return {"type": "text", "text": text}


def _tool_use(tool_id):
    return {"type": "tool_use", "id": tool_id, "name": "read_memory", "input": {}}


def _tool_result(tool_id):
    return {"type": "tool_result", "tool_use_id": tool_id, "content": "{}"}


def _step(text, *tool_ids):
    """The two rows of one tool step: its calls, then their results."""
    return [("assistant", text, [_tool_use(i) for i in tool_ids]),
            ("tool_result", "", [_tool_result(i) for i in tool_ids])]


def _sent_step(text, *tool_ids):
    """What the provider should receive for ``_step``."""
    return [
        {"role": "assistant",
         "content": ([_text(text)] if text else []) + [_tool_use(i) for i in tool_ids]},
        {"role": "user", "content": [_tool_result(i) for i in tool_ids]}]


def _store(conversation, rows):
    from mojo.apps.assistant.models import Message

    for role, content, tool_calls in rows:
        Message.objects.create(
            conversation=conversation, role=role, content=content, tool_calls=tool_calls)


def _replays(user, rows, sizes):
    """Store the rows once and return ``{size: messages}`` for each limit."""
    from mojo.apps.assistant.models import Conversation
    from mojo.apps.assistant.services.agent import _build_conversation_messages

    conv = Conversation.objects.create(user=user, title=CONV_TITLE)
    _store(conv, rows)
    replays = {size: _build_conversation_messages(conv, size) for size in sizes}
    conv.delete()
    return replays


def _block_ids(message, block_type, key):
    content = message["content"]
    if isinstance(content, str):
        return set()
    return {b[key] for b in content if b["type"] == block_type}


def _assert_sendable(messages, limit, why):
    """Starts with a person's text, every call and result paired, within the limit."""
    assert messages, f"{why}: nothing was sent"
    first = messages[0]
    assert first["role"] == "user" and isinstance(first["content"], str), \
        f"{why}: the history starts with {first} instead of a person's message"
    assert len(messages) <= limit, f"{why}: {len(messages)} messages is over the limit"
    calls = set()
    for message in messages:
        assert_eq(_block_ids(message, "tool_result", "tool_use_id"), calls,
                  f"{why}: each result must directly follow its own call")
        calls = _block_ids(message, "tool_use", "id")
    assert not calls, f"{why}: calls {calls} have no result"


@th.tier("bug")
@th.django_unit_test("regression #15800: a cut at any row sends a history the provider accepts")
@th.requires_app("mojo.apps.assistant")
def test_every_cut_is_sendable(opts):
    rows = [
        ("user", "first question", None),
        *_step("Looking.", "one"),
        *_step("Three at once.", "two_a", "two_b", "two_c"),
        *_step("", "plan"),
        ("assistant", "First answer.", None),
        ("assistant", "Approved and completed.", None),
        ("user", "second question", None),
        *_step("", "three"),
        ("assistant", "Second answer.", None),
        ("user", "newest question", None),
    ]
    for size, messages in _replays(opts.user, rows, range(1, len(rows))).items():
        why = f"newest {size} of {len(rows)} rows"
        _assert_sendable(messages, size, why)
        assert_eq(messages[-1], {"role": "user", "content": "newest question"},
                  f"{why}: the newest message must be sent last")


@th.tier("bug")
@th.django_unit_test()
@th.requires_app("mojo.apps.assistant")
def test_cut_inside_a_step_sends_the_question_instead(opts):
    rows = [
        ("user", "question", None),
        *_step("Step one.", "one"),
        *_step("Step two.", "two_a", "two_b"),
        ("assistant", "Answer.", None),
        ("user", "next", None),
    ]
    expected = [
        {"role": "user", "content": "question"},
        *_sent_step("Step two.", "two_a", "two_b"),
        {"role": "assistant", "content": [_text("Answer.")]},
        {"role": "user", "content": "next"},
    ]
    replays = _replays(opts.user, rows, (5, 6))
    assert_eq(replays[5], expected, "cut on step one's results: they lost their call")
    assert_eq(replays[6], expected, "cut on step one's calls: they lost their question")


@th.tier("bug")
@th.django_unit_test()
@th.requires_app("mojo.apps.assistant")
def test_turn_longer_than_the_window_keeps_its_question(opts):
    rows = [("user", "earlier", None), ("assistant", "Earlier answer.", None),
            ("user", "long question", None)]
    for number in range(1, 7):
        rows += _step("", f"step_{number}")
    question = {"role": "user", "content": "long question"}
    replays = _replays(opts.user, rows, (4, 5))
    assert_eq(replays[5], [question, *_sent_step("", "step_5"), *_sent_step("", "step_6")],
              "the turn's own question, then its newest steps")
    assert_eq(replays[4], [question, *_sent_step("", "step_6")],
              "an even limit sheds the whole step, never half of it")


@th.tier("bug")
@th.django_unit_test()
@th.requires_app("mojo.apps.assistant")
def test_answered_question_is_not_sent_without_its_answer(opts):
    rows = [
        ("user", "first question", None),
        ("assistant", "First answer.", None),
        ("user", "second question", None),
        ("assistant", "Second answer.", None),
        ("user", "third question", None),
    ]
    assert_eq(_replays(opts.user, rows, (4,))[4], [
        {"role": "user", "content": "second question"},
        {"role": "assistant", "content": [_text("Second answer.")]},
        {"role": "user", "content": "third question"},
    ], "a cut on a final reply starts at the next question and re-asks nothing")


@th.tier("bug")
@th.django_unit_test()
@th.requires_app("mojo.apps.assistant")
def test_history_that_fits_is_unchanged(opts):
    rows = [
        ("assistant", "Welcome.", None),
        ("user", "question", None),
        *_step("Looking.", "one"),
        ("user", "next", None),
    ]
    expected = [
        {"role": "assistant", "content": [_text("Welcome.")]},
        {"role": "user", "content": "question"},
        *_sent_step("Looking.", "one"),
        {"role": "user", "content": "next"},
    ]
    replays = _replays(opts.user, rows, (len(rows), len(rows) + 1))
    assert_eq(replays[len(rows)], expected, "a history of exactly the limit is not cut")
    assert_eq(replays[len(rows) + 1], expected, "a shorter history is not cut")


@th.tier("bug")
@th.django_unit_test()
@th.requires_app("mojo.apps.assistant")
def test_customer_run_past_its_limit_starts_with_the_question(opts):
    from mojo.apps.assistant.models import Conversation
    from mojo.apps.assistant.services import profiles
    from mojo.apps.assistant.services.agent import run_assistant

    profile = profiles.register_customer_profile(
        "history_cut", "History cut", [],
        lambda **kwargs: {"allowed": True, "authority": "member"},
        lambda access, reference: {
            "reference": reference, "context": {}, "prompt_context": {},
            "authorization_revision": "r1"},
        "Help.", "history_cut", registry={}, tool_registry={})
    limit = profile.limits["history_messages"]
    access = profiles.resolve_access(profile, opts.user.pk, opts.group.pk, None)
    conv = Conversation.create_customer(access, CONV_TITLE)
    # One row more than the limit; this send adds its own, so the window opens
    # on the first step's results.
    rows = [("user", "the question", None)]
    for number in range(limit // 2):
        rows += _step("", f"step_{number}")
    _store(conv, rows)
    sent = []

    def provider(messages, **kwargs):
        sent.append(copy.deepcopy(messages))
        return {"stop_reason": "end_turn", "content": [_text("ok")], "usage": {}}

    result = run_assistant(
        opts.user, "next", conversation_id=conv.pk, access_context=access,
        _llm_call=provider, _route_state=lambda feature: {"can_invoke": True},
        _policy_loader=lambda: {"shared": {"max_output_tokens": 1024},
                                "features": {"history_cut": {"max_output_tokens": 512}}})
    conv.delete()
    assert not result.get("error"), f"the customer run failed: {result}"
    assert_eq(len(sent), 1, "one provider call was expected")
    _assert_sendable(sent[0], limit, "customer run")
    assert_eq(sent[0][0], {"role": "user", "content": "the question"},
              "the turn's question opens the history")
    assert_eq(sent[0][-1], {"role": "user", "content": "next"},
              "the message just sent comes last")
