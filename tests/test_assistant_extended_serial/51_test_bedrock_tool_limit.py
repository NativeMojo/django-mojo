"""
A full admin's Assistant conversation keeps working on a Bedrock route, where one
request may declare at most 64 tools (maestro item #15900).

The Assistant, the guard and the Bedrock adapter are real. Only the AWS client,
the policy settings, the metrics and the tools' own results are faked. Serial
because it patches the shared settings singleton.
"""
import json
import uuid
from contextlib import contextmanager
from unittest import mock

from testit import helpers as th
from testit.helpers import assert_eq, assert_true


EMAIL = "bedrock-tools-15900-{}@example.com"
RESULT = "RESULT-OF-"
NOTE = "is not shown, because"
TRANSPORTS = (False, True)


class _Client:
    """Stands in for the boto3 client. ``script`` holds one list of tool calls per turn."""

    def __init__(self, script=()):
        self.script = list(script)
        self.calls = []
        self.key = uuid.uuid4().hex[:8]

    def _next(self, request):
        self.calls.append(json.loads(json.dumps(request, default=str)))
        number = len(self.calls)
        turn = self.script[number - 1] if number <= len(self.script) else []
        return number, [(f"live-{self.key}-{number}-{i}", name, params)
                        for i, (name, params) in enumerate(turn)]

    def converse(self, **kwargs):
        number, turn = self._next(kwargs)
        content = [{"toolUse": {"toolUseId": i, "name": n, "input": p}} for i, n, p in turn]
        return {
            "ResponseMetadata": {"RequestId": f"bedrock-15900-{number}"},
            "output": {"message": {"role": "assistant",
                                   "content": content or [{"text": "Here it is."}]}},
            "stopReason": "tool_use" if turn else "end_turn",
            "usage": {"inputTokens": 7, "outputTokens": 3},
        }

    def call(self, **kwargs):
        """The Anthropic adapter's entry point."""
        number, _ = self._next(kwargs)
        return {"stop_reason": "end_turn", "content": [{"type": "text", "text": "Here it is."}],
                "usage": {"input_tokens": 7, "output_tokens": 3},
                "model": "claude-test", "request_id": f"anthropic-15900-{number}"}

    def offered(self, index=-1):
        request = self.calls[index]
        if "toolConfig" in request:
            return [t["toolSpec"]["name"] for t in request["toolConfig"]["tools"]]
        return [t["name"] for t in request["tools"]]

    def sent(self, index=-1):
        return json.dumps(self.calls[index]["messages"])

    def load_results(self, index=-1):
        """Every load_tools result one request carries, oldest first."""
        results = [json.loads(block["toolResult"]["content"][0]["text"])
                   for message in self.calls[index]["messages"]
                   for block in message["content"] if "toolResult" in block
                   and block["toolResult"]["content"][0]["text"].startswith("{")]
        return [result for result in results if "loaded" in result]

    def last_result(self, index):
        block = self.calls[index]["messages"][-1]["content"][0]
        return json.loads(block["toolResult"]["content"][0]["text"])


@th.django_unit_setup()
@th.requires_app("mojo.apps.assistant")
def setup_users(opts):
    from mojo.apps.account.models import User
    from mojo.apps.assistant import get_registry

    registry = get_registry()
    User.objects.filter(email__startswith="bedrock-tools-15900-").delete()

    def user(name, permissions=(), superuser=False):
        email = EMAIL.format(name)
        made = User.objects.create_user(username=email, email=email, password="TestPass1!")
        made.is_email_verified = True
        made.is_superuser = superuser
        made.permissions = {p: True for p in permissions}
        made.save()
        return made

    every = set()
    for entry in registry.values():
        needed = entry["permission"]
        every.update(needed if isinstance(needed, (list, tuple)) else [needed])
    opts.admin = user("admin", superuser=True)
    opts.limited = user("limited", ["view_admin", "assistant"])
    opts.changing = user("changing", ["view_admin", "assistant"])
    opts.no_loader = user("no-loader", every - {"view_admin"})
    opts.core = _names(opts.admin, core=True)
    opts.groups = {}
    for name, entry in registry.items():
        if not entry["core"] and name in _names(opts.admin):
            opts.groups.setdefault(entry["domain"], []).append(name)


def _names(user, core=False):
    from mojo.apps.assistant import get_core_tools_for_user, get_tools_for_user

    return [t["name"] for t in (get_core_tools_for_user if core else get_tools_for_user)(user)]


def _policy(provider):
    limits = {
        "requests_minute": 300, "requests_hour": 600, "requests_day": 1200,
        "tokens_minute": 90000000, "tokens_hour": 200000000, "tokens_day": 400000000,
        "concurrency": 4, "max_input_bytes": 2000000, "max_output_tokens": 8192,
        "timeout_seconds": 60, "max_loop_calls": 25,
    }
    route = {
        "provider": "bedrock", "model": "us.amazon.nova-2-lite-v1:0",
        "credential": "aws", "capabilities": ["text", "tools"],
        "region": "us-east-1", "reasoning_efforts": ["off"],
    }
    if provider == "anthropic":
        route = {"provider": "anthropic", "model": "claude-test", "credential": "admin",
                 "capabilities": ["text", "tools", "images", "prompt_cache"]}
    return {
        "version": 1, "routes": {"assistant": route},
        "shared": dict(limits), "features": {"assistant": dict(limits)},
        "breaker": {"auth_failures": 2, "rate_failures": 2,
                    "server_failures": 2, "open_seconds": 60},
    }


@contextmanager
def _routed(client, provider):
    """Route the Assistant to ``provider`` with ``client`` in place of the network."""
    from mojo.apps.account.models import LLMCircuitBreaker, LLMRequest
    from mojo.apps.account.services import llm_safety
    from mojo.apps.assistant import get_registry
    from mojo.apps.assistant.services import agent
    from mojo.helpers import llm_providers
    from mojo.helpers.llm_providers.bedrock import BedrockProvider
    from mojo.helpers.redis import get_connection
    from mojo.helpers.settings import settings

    original_get, original_static = settings.get, settings.get_static
    original_handler = agent._call_handler
    key = f"test-15900-{uuid.uuid4().hex}"
    values = {"LLM_ADMIN_ENABLED": True, "LLM_ADMIN_API_KEY": key}
    static = {"LLM_SAFETY_POLICY": _policy(provider)}
    fingerprint = llm_safety.credential_fingerprint(
        provider, llm_safety.BEDROCK_CREDENTIAL_IDENTITY if provider == "bedrock" else key)
    tool_of = {entry["handler"]: name for name, entry in get_registry().items()}
    redis = get_connection()

    def patched_get(name, *args, **kwargs):
        return values[name] if name in values else original_get(name, *args, **kwargs)

    def patched_static(name, *args, **kwargs):
        return static[name] if name in static else original_static(name, *args, **kwargs)

    def adapter(name, **kwargs):
        assert name == provider, f"this route must only use {provider}, got {name}"
        if name == "bedrock":
            return BedrockProvider(client=client, **kwargs)
        fake = mock.Mock()
        fake.supports.return_value = True
        fake.count_input_tokens.return_value = 10
        fake.call.side_effect = client.call
        return fake

    def handler(function, params, user, *args, **kwargs):
        name = tool_of.get(function)
        if name is None or name in agent.META_TOOLS:
            return original_handler(function, params, user, *args, **kwargs)
        return {"rows": f"{RESULT}{name}."}

    def clear():
        keys = list(redis.scan_iter(match=f"mojo:llm:{provider}:{fingerprint}:*", count=1000))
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
                    mock.patch.object(agent, "_call_handler", side_effect=handler), \
                    mock.patch.object(llm_providers, "get_provider", side_effect=adapter):
                yield
    finally:
        clear()


@contextmanager
def _conversation(user, steps=(), **metadata):
    """A conversation whose finished answers used ``steps``, one list of tools per step."""
    from mojo.apps.assistant.models import Conversation, Message

    conversation = Conversation.objects.create(user=user, title="tools", metadata=metadata)

    def add(role, content, calls=None):
        Message.objects.create(
            conversation=conversation, role=role, content=content, tool_calls=calls)

    if steps:
        add("user", "first question")
    for number, names in enumerate(steps):
        ids = [f"saved-{number}-{i}" for i in range(len(names))]
        add("assistant", "", [{"type": "tool_use", "id": i, "name": n, "input": {}}
                              for i, n in zip(ids, names)])
        add("tool_result", "", [
            {"type": "tool_result", "tool_use_id": i, "content": f"{RESULT}{n}."}
            for i, n in zip(ids, names)])
    if steps:
        add("assistant", "first answer")
    try:
        yield conversation
    finally:
        conversation.delete()


def _run(user, conversation, script=(), ws=False, provider="bedrock"):
    """Ask one question; returns the client and the Assistant's result."""
    from mojo.apps.assistant.models import Message
    from mojo.apps.assistant.services import agent

    client = _Client(script)
    with _routed(client, provider):
        if ws:
            # The WebSocket handler saves the question before it starts the run.
            Message.objects.create(
                conversation=conversation, role="user", content="new question")
            result = agent.run_assistant_ws(user, "new question", conversation.pk)
        else:
            result = agent.run_assistant(
                user, "new question", conversation_id=conversation.pk)
    return client, result


def _ask(user, conversation, script=(), ws=False, provider="bedrock"):
    """Ask one question; it must be answered, never with more tools than Bedrock takes."""
    from mojo.helpers.llm_providers.bedrock import MAX_TOOLS

    client, result = _run(user, conversation, script, ws=ws, provider=provider)
    assert_eq(result.get("response"), "Here it is.",
              f"the question should be answered (ws={ws}), got {result}")
    assert_eq(len(client.calls), len(script) + 1, f"every call should be sent (ws={ws})")
    allowed = set(_names(user))
    for index in range(len(client.calls)):
        offered = client.offered(index)
        assert_eq(len(offered), len(set(offered)), "a tool must be offered once")
        assert_true(set(offered) <= allowed,
                    f"only permitted tools may be offered, got {set(offered) - allowed}")
        if provider == "bedrock":
            assert_true(len(offered) <= MAX_TOOLS,
                        f"call {index} offers {len(offered)} tools (ws={ws})")
    return client


def _load(*domains):
    return ("load_tools", {"domains": list(domains)})


def _plan(*names):
    return ("create_plan", {"title": "plan", "steps": [
        {"description": name, "parallel": True, "tool": name, "tool_input": {}}
        for name in names]})


def _assert_loads_are_true(opts, client, count, ws, index=-1):
    """Every load result in one request must match the tools it offers."""
    offered, results = set(client.offered(index)), client.load_results(index)
    if count is not None:
        assert_eq(len(results), count, f"the request should carry {count} load results (ws={ws})")
    for told in results:
        for domain in told["loaded"]:
            missing = set(opts.groups[domain]) - offered
            assert_eq(missing, set(), f"{domain} is reported as loaded (ws={ws})")
        for domain in told.get("not_available", []):
            assert_true(not set(opts.groups[domain]) <= offered,
                        f"{domain} is offered but reported as not available (ws={ws})")


@th.tier("bug")
@th.django_unit_test("regression #15900: one tool step blocks a full admin's next message on Bedrock")
@th.requires_app("mojo.apps.assistant")
def test_question_after_one_core_step(opts):
    from mojo.helpers.llm_providers.bedrock import MAX_TOOLS

    assert_true(len(_names(opts.admin)) > MAX_TOOLS, "the admin must have more tools than fit")
    for ws in TRANSPORTS:
        with _conversation(opts.admin, [["read_memory"]]) as conversation:
            for _ in range(2):
                client = _ask(opts.admin, conversation, ws=ws)
                assert_true(set(opts.core) <= set(client.offered()), "core tools stay offered")
                assert_true(f"{RESULT}read_memory." in client.sent(),
                            "the earlier result should still be sent")


@th.tier("bug")
@th.django_unit_test("regression #15900: loading two large tool groups blocks a full admin on Bedrock")
@th.requires_app("mojo.apps.assistant")
def test_two_large_groups(opts):
    security, webapp = opts.groups["security"], opts.groups["webapp"]
    script = [[_load("security")], [(security[0], {})], [_load("webapp")], [(webapp[0], {})]]
    for ws in TRANSPORTS:
        with _conversation(opts.admin) as conversation:
            client = _ask(opts.admin, conversation, script, ws=ws)
            assert_true(set(security) <= set(client.offered(1)), "security should be loaded")
            assert_true(set(webapp) <= set(client.offered(3)), "web apps should be loaded")
            later = _ask(opts.admin, conversation, ws=ws)
            for sent in (client.sent(), later.sent()):
                assert_true(f"{RESULT}{security[0]}." in sent, "the first result should remain")
                assert_true(f"{RESULT}{webapp[0]}." in sent, "the second result should remain")
                assert_true(NOTE not in sent, "no step should be replaced by a note")
            again = _ask(opts.admin, conversation, [[_load("security")]], ws=ws)
            assert_true(set(security) <= set(again.offered()),
                        "a group that was put away can be loaded again")


@th.tier("bug")
@th.django_unit_test("regression #15900: the model is told which tool groups did not fit")
@th.requires_app("mojo.apps.assistant")
def test_load_result_matches_offer(opts):
    asked = ("security", "webapp", "cloud")
    for ws in TRANSPORTS:
        with _conversation(opts.admin) as conversation:
            client = _ask(opts.admin, conversation, [[_load(*asked)]], ws=ws)
        told, offered = client.last_result(1), set(client.offered(1))
        whole = {d for d in asked if set(opts.groups[d]) <= offered}
        assert_true("cloud" in whole, f"the group named last should be offered, got {whole}")
        assert_eq(set(told["loaded"]), whole, "`loaded` must match the tools offered")
        assert_eq(set(told.get("not_available", [])), set(asked) - whole,
                  "`not_available` must name every group that did not fit")


@th.tier("bug")
@th.django_unit_test("regression #15900: load results stay true after later loads, plans and questions")
@th.requires_app("mojo.apps.assistant")
def test_load_results_follow_the_final_offer(opts):
    from mojo.helpers.llm_providers.bedrock import MAX_TOOLS

    plan_tools = ("check_webapp_health", "describe_metric_slug")
    together = len(opts.core) + len(opts.groups["security"]) + len(opts.groups["users"])
    assert_true(together <= MAX_TOOLS < together + len(plan_tools),
                "the plan's tools must be what pushes security out")
    plan = _plan(*plan_tools)
    cases = (
        ([[_load("security"), _load("webapp")]], 2, "webapp"),
        ([[_load("security", "users"), plan]], 1, "users"),
        ([[_load("security", "users")], [plan]], 1, "users"),
        ([[_load("security")], [_load("webapp")]], 2, "webapp"),
    )
    for ws in TRANSPORTS:
        for script, count, kept in cases:
            with _conversation(opts.admin) as conversation:
                client = _ask(opts.admin, conversation, script, ws=ws)
                for index in range(1, len(client.calls) - 1):
                    _assert_loads_are_true(opts, client, None, ws, index)
                _assert_loads_are_true(opts, client, count, ws)
                told = client.load_results()
                assert_true("security" in told[0]["not_available"],
                            f"security was put away and must be reported, got {told[0]}")
                assert_true(kept in told[-1]["loaded"], f"{kept} should be reported as loaded")
                # A later question must not repeat a claim that is no longer true.
                later = _ask(opts.admin, conversation, [[_load("cloud")]], ws=ws)
                _assert_loads_are_true(opts, later, count + 1, ws)


@th.tier("bug")
@th.django_unit_test("regression #15900: load results follow a change of permissions")
@th.requires_app("mojo.apps.assistant")
def test_load_results_follow_permissions(opts):
    from mojo.apps.account.models import User
    from mojo.apps.assistant import get_domain_tools_for_user

    def grant(superuser, *permissions):
        person = User.objects.get(pk=opts.changing.pk)
        person.is_superuser = superuser
        person.permissions = {p: True for p in ("assistant", "view_admin") + permissions}
        person.save()
        return User.objects.get(pk=person.pk)

    full, some, none = (True,), (False, "view_security"), (False,)
    for before, after in ((full, some), (full, none), (some, full), (some, none), (none, some), (none, full)):
        for ws in TRANSPORTS:
            label = f"{before} -> {after}, ws={ws}"
            person = grant(*before)
            with _conversation(person) as conversation:
                _ask(person, conversation, [[_load("security")]], ws=ws)
                saved = list(conversation.messages.order_by("id").values_list("id", "tool_calls"))
                person = grant(*after)
                allowed = {t["name"] for t in get_domain_tools_for_user(person, ["security"])}
                assert_eq(bool(allowed), after != none, f"unexpected permissions ({label})")
                client = _ask(person, conversation, [[_load("security")]], ws=ws)
                stored = list(conversation.messages.order_by("id").values_list("id", "tool_calls"))
            assert_eq(stored[:len(saved)], saved, f"saved messages must not change ({label})")
            for index, count in ((0, 1), (1, 2)):
                results = client.load_results(index)
                assert_eq(len(results), count, f"request {index} should carry {count} load results ({label})")
                for told in results:
                    assert_true("not_available" not in told, f"security fits, got {told} ({label})")
                    if allowed:
                        assert_eq({t["name"] for t in told["loaded"]["security"]}, allowed,
                                  f"`loaded` must list what the person may use now ({label})")
                        assert_true(allowed <= set(client.offered(index)), f"security is offered ({label})")
                        assert_true("no_access" not in told, f"security is allowed, got {told} ({label})")
                    else:
                        assert_eq((told["loaded"], told["no_access"]), ({}, ["security"]),
                                  f"no access must be reported as such ({label})")
                        assert_true("does not help" in told["message"], f"got {told['message']} ({label})")


@th.tier("bug")
@th.django_unit_test("regression #15900: one load result tells no access from no room")
@th.requires_app("mojo.apps.assistant")
def test_load_result_tells_no_access_from_no_room(opts):
    for ws in TRANSPORTS:
        with _conversation(opts.admin) as conversation:
            client = _ask(opts.admin, conversation, [[_load("security", "webapp", "no_such_domain")]], ws=ws)
        told, offered = client.last_result(1), set(client.offered(1))
        fits = {d for d in ("security", "webapp") if set(opts.groups[d]) <= offered}
        assert_eq(len(fits), 1, "only one of the two large groups fits")
        assert_eq(set(told["loaded"]), fits, f"`loaded` must match the tools offered (ws={ws})")
        assert_eq(set(told["not_available"]), {"security", "webapp"} - fits, "the other one has no room")
        assert_eq(told["no_access"], ["no_such_domain"], "a domain without tools is not a matter of room")


@th.tier("bug")
@th.django_unit_test("regression #15900: a denied plan step is a neutral note and still counts")
@th.requires_app("mojo.apps.assistant")
def test_denied_plan_step(opts):
    lost = opts.groups["security"][0]
    assert_true(lost not in _names(opts.limited), "the person must not have this tool")
    for ws in TRANSPORTS:
        with _conversation(opts.limited) as conversation:
            client = _ask(opts.limited, conversation, [[_plan(lost)]], ws=ws)
        assert_true(f"{RESULT}{lost}." not in client.sent(), "a denied tool must not run")
        notes = [block["text"] for message in client.calls[-1]["messages"]
                 if message["role"] == "user" for block in message["content"]
                 if NOTE in block.get("text", "")]
        assert_eq(len(notes), 1, "the denied step should be sent as one note")
        assert_true("Otherwise it is not available" in notes[0] and lost not in notes[0],
                    f"the note must not promise the tool, got {notes[0]}")
        # Each reply adds two rounds: the plan, and its denied step.
        with _conversation(opts.limited) as conversation:
            client, result = _run(opts.limited, conversation, [[_plan(lost)]] * 12, ws=ws)
        assert_eq(result.get("error"), "Assistant request failed safely (loop_limit).",
                  f"denied steps must use up the round limit (ws={ws}), got {result}")
        assert_eq(len(client.calls), 5, f"the loop should stop after eight rounds (ws={ws})")


@th.tier("bug")
@th.django_unit_test("regression #15900: a full admin on Bedrock can reach every tool")
@th.requires_app("mojo.apps.assistant")
def test_every_tool_is_reachable(opts):
    for ws in TRANSPORTS:
        seen = set()
        with _conversation(opts.admin) as conversation:
            for domain, names in opts.groups.items():
                client = _ask(opts.admin, conversation, [[_load(domain)], [(names[0], {})]], ws=ws)
                assert_eq(client.last_result(1).get("loaded", {}).keys() & {domain}, {domain},
                          f"{domain} should be reported as loaded")
                seen.update(client.offered(1))
        assert_eq(set(_names(opts.admin)) - seen, set(), f"every tool should be offered (ws={ws})")


@th.tier("bug")
@th.django_unit_test("regression #15900: a history naming more tools than fit is sent with notes")
@th.requires_app("mojo.apps.assistant")
def test_history_names_too_many_tools(opts):
    used = [name for names in opts.groups.values() for name in names][:54]
    assert_eq(len(used), 54, "the history needs 54 different tools")
    steps = [used[i:i + 9] for i in range(0, 54, 9)]
    with _conversation(opts.admin, steps) as conversation:
        client = _ask(opts.admin, conversation)
    offered, sent = set(client.offered()), client.sent()
    dropped = [name for name in used if name not in offered]
    assert_true(dropped, "some tools cannot fit")
    assert_true(set(steps[-1]) <= offered, "the newest step should keep its tools")
    assert_eq(sent.count(NOTE), len(dropped), "each dropped result becomes one note")
    for name in used:
        assert_eq(f"{RESULT}{name}." in sent, name in offered,
                  f"{name}: a result is sent only with its tool")


@th.tier("bug")
@th.django_unit_test("regression #15900: a history naming a tool the person lost is sent without it")
@th.requires_app("mojo.apps.assistant")
def test_history_names_a_forbidden_tool(opts):
    lost = opts.groups["security"][0]
    assert_true(lost not in _names(opts.limited), "the person must not have this tool")
    with _conversation(opts.limited, [[lost]]) as conversation:
        client = _ask(opts.limited, conversation)
    assert_true(lost not in client.offered(), "a lost tool must not be offered")
    assert_true(f"{RESULT}{lost}." not in client.sent(), "its result must not be sent")
    assert_eq(client.sent().count(NOTE), 1, "the step should be sent as a note")


@th.tier("bug")
@th.django_unit_test("regression #15900: a plan can use tools that were not loaded")
@th.requires_app("mojo.apps.assistant")
def test_plan_steps_with_unloaded_tools(opts):
    used = [opts.groups["jobs"][0], opts.groups["users"][0]]
    for ws in TRANSPORTS:
        with _conversation(opts.admin) as conversation:
            client = _ask(opts.admin, conversation, [[_plan(*used)]], ws=ws)
        for name in used:
            assert_true(f"{RESULT}{name}." in client.sent(), f"{name}'s result should be sent")


@th.tier("bug")
@th.django_unit_test("#15900: a person with few tools is offered the same tools on Bedrock")
@th.requires_app("mojo.apps.assistant")
def test_limited_person_keeps_their_tools(opts):
    with _conversation(opts.limited, [["read_memory"]]) as conversation:
        client = _ask(opts.limited, conversation)
    assert_eq(set(client.offered()), set(_names(opts.limited)), "every permitted tool still fits")


@th.tier("bug")
@th.django_unit_test("regression #15900: many tools without load_tools fill the room on Bedrock")
@th.requires_app("mojo.apps.assistant")
def test_many_tools_without_load_tools(opts):
    from mojo.helpers.llm_providers.bedrock import MAX_TOOLS

    core = _names(opts.no_loader, core=True)
    assert_true("load_tools" not in core, "this person cannot load a group")
    assert_true(len(_names(opts.no_loader)) > MAX_TOOLS, "they must have more tools than fit")
    with _conversation(opts.no_loader, [[core[0]]]) as conversation:
        client = _ask(opts.no_loader, conversation)
    assert_eq(len(client.offered()), MAX_TOOLS, "the whole room should be used")


@th.tier("bug")
@th.django_unit_test("regression #15900: a mistyped group name does not put the newest group away")
@th.requires_app("mojo.apps.assistant")
def test_mistyped_group_keeps_the_newest(opts):
    security = opts.groups["security"]
    used = [n for d, names in opts.groups.items() if d != "security" for n in names][:54]
    steps = [used[i:i + 9] for i in range(0, 54, 9)]
    with _conversation(opts.admin, steps, active_domains=["security", "securty"]) as conversation:
        client = _ask(opts.admin, conversation)
    assert_true(set(security) <= set(client.offered()), "security was the last real group loaded")


@th.tier("bug")
@th.django_unit_test("#15900: Anthropic requests keep every tool and the whole history")
@th.requires_app("mojo.apps.assistant")
def test_anthropic_is_unchanged(opts):
    two = ["security", "webapp"]
    both = set(opts.core) | {n for d in two for n in opts.groups[d]}
    cases = (({}, set(_names(opts.admin))), ({"active_domains": two}, both))
    for metadata, expected in cases:
        for ws in TRANSPORTS:
            with _conversation(opts.admin, [["read_memory"]], **metadata) as conversation:
                client = _ask(opts.admin, conversation, ws=ws, provider="anthropic")
            assert_true(len(client.offered()) > 64, "Anthropic has no limit of 64")
            assert_eq(set(client.offered()), expected, "Anthropic should get the full list")
            assert_true(f"{RESULT}read_memory." in client.sent() and NOTE not in client.sent(),
                        "the history should be sent as stored")


@th.tier("bug")
@th.django_unit_test("#15900: every tool group fits beside the core tools on Bedrock")
@th.requires_app("mojo.apps.assistant")
def test_every_group_fits(opts):
    from mojo.helpers.llm_providers.bedrock import MAX_TOOLS

    for domain, names in opts.groups.items():
        total = len(opts.core) + len(names)
        assert_true(total <= MAX_TOOLS,
                    f"{domain} needs {total} places beside the core tools, Bedrock takes {MAX_TOOLS}")
