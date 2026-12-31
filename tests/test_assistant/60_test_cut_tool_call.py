"""
Stored history never replays a tool call that was not answered (maestro item
#11027).

A reply that stops at the length limit can end in a tool call that never ran.
Earlier versions stored it, and Anthropic refuses a request whose tool_use has
no tool_result right after it, so the conversation was stuck. The replay drops
such a call and sends the row's text once. Answered pairs are unchanged.
"""
from testit import helpers as th
from testit.helpers import assert_eq


TEST_EMAIL = "cut-tool-call-admin@example.com"
CONV_TITLE = "a11027_cut_tool_call"


@th.django_unit_setup()
@th.requires_app("mojo.apps.assistant")
def setup_user(opts):
    from mojo.apps.account.models import User
    from mojo.apps.assistant.models import Conversation

    Conversation.objects.filter(title=CONV_TITLE).delete()
    User.objects.filter(email=TEST_EMAIL).delete()
    opts.user = User.objects.create_user(
        username=TEST_EMAIL, email=TEST_EMAIL, password="TestPass1!")


def _text(text):
    return {"type": "text", "text": text}


def _tool_use(tool_id):
    return {"type": "tool_use", "id": tool_id, "name": "read_memory", "input": {}}


def _tool_result(tool_id):
    return {"type": "tool_result", "tool_use_id": tool_id, "content": "{}"}


def _replay(user, rows):
    """Store (role, content, tool_calls) rows and return the rebuilt messages."""
    from mojo.apps.assistant.models import Conversation, Message
    from mojo.apps.assistant.services.agent import _build_conversation_messages

    conv = Conversation.objects.create(user=user, title=CONV_TITLE)
    for role, content, tool_calls in rows:
        Message.objects.create(
            conversation=conv, role=role, content=content, tool_calls=tool_calls)
    messages = _build_conversation_messages(conv, 20)
    conv.delete()
    return messages


@th.tier("bug")
@th.django_unit_test("regression #11027: a stored cut tool call is replayed unanswered")
@th.requires_app("mojo.apps.assistant")
def test_unanswered_tool_use_is_dropped(opts):
    messages = _replay(opts.user, [
        ("user", "hello", None),
        ("assistant", "Let me look.", [_text("Let me look."), _tool_use("toolu_cut")]),
        ("user", "go on", None),
    ])
    assert_eq(messages, [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": [_text("Let me look.")]},
        {"role": "user", "content": "go on"},
    ], "the unanswered tool_use is dropped and the text is sent once")


@th.tier("bug")
@th.django_unit_test()
@th.requires_app("mojo.apps.assistant")
def test_unanswered_tool_use_as_last_row_is_dropped(opts):
    messages = _replay(opts.user, [
        ("user", "hello", None),
        ("assistant", "Let me look.", [_tool_use("toolu_cut")]),
    ])
    assert_eq(messages[1:], [{"role": "assistant", "content": [_text("Let me look.")]}],
              "a tool_use on the last row has no answer, so it is dropped")


@th.tier("bug")
@th.django_unit_test()
@th.requires_app("mojo.apps.assistant")
def test_text_blocks_are_used_when_content_is_empty(opts):
    messages = _replay(opts.user, [
        ("user", "hello", None),
        ("assistant", "", [_text("Only in the blocks."), _tool_use("toolu_cut")]),
        ("user", "go on", None),
    ])
    assert_eq(messages[1], {"role": "assistant", "content": [_text("Only in the blocks.")]},
              "with no stored content the row's text blocks are replayed")


@th.tier("bug")
@th.django_unit_test()
@th.requires_app("mojo.apps.assistant")
def test_row_with_nothing_left_sends_no_message(opts):
    pair = [
        ("assistant", "Checking.", [_tool_use("toolu_ok")]),
        ("tool_result", "", [_tool_result("toolu_ok")]),
    ]
    messages = _replay(opts.user, [
        ("user", "hello", None), *pair,
        ("assistant", "", [_tool_use("toolu_cut")]),
        ("user", "go on", None),
    ])
    assert_eq(messages, [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": [_text("Checking."), _tool_use("toolu_ok")]},
        {"role": "user", "content": [_tool_result("toolu_ok")]},
        {"role": "user", "content": "go on"},
    ], "a row that held only the cut call adds no empty assistant message")


@th.tier("bug")
@th.django_unit_test()
@th.requires_app("mojo.apps.assistant")
def test_only_the_unanswered_call_of_a_row_is_dropped(opts):
    messages = _replay(opts.user, [
        ("user", "hello", None),
        ("assistant", "Two calls.", [
            _text("Two calls."), _tool_use("toolu_ok"), _tool_use("toolu_cut")]),
        ("tool_result", "", [_tool_result("toolu_ok")]),
    ])
    assert_eq(messages[1:], [
        {"role": "assistant", "content": [_text("Two calls."), _tool_use("toolu_ok")]},
        {"role": "user", "content": [_tool_result("toolu_ok")]},
    ], "the answered call stays with its result; only the other one is dropped")


@th.tier("bug")
@th.django_unit_test()
@th.requires_app("mojo.apps.assistant")
def test_answered_pair_is_unchanged(opts):
    messages = _replay(opts.user, [
        ("user", "hello", None),
        ("assistant", "Checking.", [_tool_use("toolu_1"), _tool_use("toolu_2")]),
        ("tool_result", "", [_tool_result("toolu_1"), _tool_result("toolu_2")]),
        ("assistant", "Done.", None),
    ])
    assert_eq(messages, [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": [
            _text("Checking."), _tool_use("toolu_1"), _tool_use("toolu_2")]},
        {"role": "user", "content": [_tool_result("toolu_1"), _tool_result("toolu_2")]},
        {"role": "assistant", "content": [_text("Done.")]},
    ], "normal history replays exactly as before")
