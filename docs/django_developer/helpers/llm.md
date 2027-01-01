# LLM Helper — Django Developer Reference

Provider-neutral LLM facade with Anthropic and an AWS Bedrock adapter for
Nova 2 Lite and Claude Haiku 5.5, Sonnet 5.5 and Opus 5.5 (text, validated
image input, caller-declared tools, and streamed answers). Production requests use the mandatory
[LLM safety boundary](../security/llm_safety.md).

```python
from mojo.helpers import llm
```

## API Key

These key helpers, verification, and model discovery remain Anthropic-only.
Bedrock uses the server's AWS role/profile chain; see
[Bedrock reasoning](#bedrock-reasoning).

```python
key = llm.get_api_key()
# Resolution: LLM_ADMIN_API_KEY -> LLM_HANDLER_API_KEY -> None

ok, error = llm.verify_api_key("admin")
# Returns (True, None) or (False, "error message")
# Pass "handler" to check that exact stored target. Candidate material is
# accepted only by the fresh-owner Assistant setup service.
```

## Model Selection

```python
model = llm.get_model("general")   # latest Sonnet (balanced)
model = llm.get_model("powerful")  # latest Opus (max intelligence)
model = llm.get_model("fast")      # latest Haiku (quick/cheap)
```

This resolution order supplies picker suggestions and legacy non-guarded
configuration reads:
1. Explicit setting pin (`LLM_ADMIN_MODEL` or `LLM_HANDLER_MODEL`) — if set, returned as-is
2. Auto-detect from Anthropic `/v1/models` endpoint (cached 24h in Redis, in-memory fallback)
3. Hardcoded fallback if API is unreachable

### Tiers

| Use case | Family |
|---|---|
| `"powerful"` | Opus |
| `"general"` | Sonnet |
| `"fast"` | Haiku |

Guarded calls use the exact literal model from their policy, except for the
explicit Anthropic Assistant delegation `routes.assistant.model="auto:sonnet"`.
Only that token enables automatic selection. Existing literal policies remain
fixed until a deployment change and normal owner policy-hash activation.
Inspect or clear any existing `LLM_ADMIN_MODEL` before opting in: it becomes
an active pin on the delegated route.

On a delegated route the priority is owner-stored `LLM_ADMIN_MODEL`, then
file-owned `LLM_ADMIN_MODEL`, then discovery. `LLM_HANDLER_MODEL` and the
handler credential never substitute for this route. Literal policy and
Bedrock models remain authoritative over legacy pins. `model=` can only
repeat the resolved ID; it cannot override selection. One invocation snapshots
that ID for mismatch checks, ledger, adapter and returned `model`, including
calls from the streamed Assistant loop.

Automatic selection requires explicit provider metadata: `line="sonnet"`,
`lifecycle="active"`, a real timezone-aware `created_at` release timestamp,
adequate positive `max_tokens` for the effective configured output cap, and
`capabilities.image_input.supported=true` if the route delegates images.
Missing/unknown metadata and conflicting duplicate IDs are excluded. Newest
release instant wins, with opaque ID as the deterministic tie breaker; names
and version numbers do not choose the family. Client tools and prompt caching
remain controlled by the existing policy and adapter capability checks; the
Models API does not advertise a general client-tool support flag.

Modern dateless IDs are pinned release snapshots, not floating aliases.
`get_model(use)` retains its older naming/alias preference and fallback IDs
for legacy configuration callers only. It never selects the guarded automatic
Assistant model; use `llm_safety.model_selection_state()` for passive runtime
diagnostics.

### Catalogue cache

All catalogue consumers share a versioned cache scoped by policy hash,
provider and exact discovery credential fingerprint. Discovery must use the
same credential identity as the automatic Assistant. Normal owner/bootstrap
GETs inspect cached state and never contact a provider.

`llm_safety.route_state("assistant")` keeps `ready` strict: it requires a
currently usable resolved ID. Its additive `can_invoke` field reports passive
admission after policy agreement, stop and exact credential checks, allowing
cold or expired automatic routes to reach the invocation guard. The normal
agent, streamed agent, socket handler and Admin bootstrap use admission;
none performs discovery during preflight or GET. `assistant_setup.is_ready()`
is the enabled/bootstrap admission predicate. The invocation guard remains
the authority for resolution, budgets, permits and the actual model.

A complete catalogue is fresh for 24 hours. On expiry the first authorized
invocation may refresh; an explicit owner refresh can bypass freshness. A
failed or incomplete attempt may retain last-good data until seven days from
its original success. Failures never extend that deadline. Expired data gives
no effective automatic model. A successful complete catalogue that contains
no compatible active Sonnet immediately invalidates the old selection.

Redis coordinates a 30-second owner-token `SET NX EX` lock and 60-second
attempt cooldown. Losers use usable cached data or return unavailable without
waiting. A bounded process-local last-good cache follows the same age bounds;
unknown Redis coordination never authorizes an uncontrolled network request.
Refreshes use at most five pages of 100 models/500 total and a total deadline
of the smaller of 20 seconds, discovery timeout and shared timeout. Each page
passes safety controls, operation counting, breaker, permit and durable ledger
independently, with one operation ID across pages. Missing/repeated cursors,
a page failure, deadline or smaller installed loop budget make the refresh
incomplete. SDK retries stay disabled; there is no background scheduler.

```python
models = llm.get_models()  # shared cache; coordinated refresh on expiry
models = llm.get_models(force_refresh=True)  # still obeys lock/cooldown/safety
```

Owner refresh reports that request's result in `model.refresh`: a usable
last-good model never turns a failed attempt into success. See the exact
[owner API](../../web_developer/account/admin_portal/assistant.md).

## Quick Calls

### `ask()` — One-shot question

```python
answer = llm.ask("Summarize this text: ...", feature="scheduled_task")
answer = llm.ask("Classify this: ...", feature="file_analysis")
```

Returns a string. No tools, no conversation. Good for summarization, classification, text generation.

### `call()` — Full messages API

```python
response = llm.call(
    messages=[{"role": "user", "content": "Hello"}],
    system="You are a helpful assistant.",
    tools=[...],           # optional tool definitions
    # model omitted: policy literal or delegated resolved ID owns selection
    max_tokens=4096,       # optional
    reasoning_effort="off",  # default; Anthropic accepts only off
    feature="assistant",  # required for framework callers
    context={"conversation_id": 42, "operation_id": "stable-loop-uuid"},
    max_tool_rounds=None,  # optional 1-32; Bedrock defaults to 8
)
# Returns a normalized response dict, including content and usage
```

Raises `LLMExecutionError(code, retry_after=None)` when policy, controls,
budgets, the circuit, persistence, or provider denies the request. Two budget
codes matter to callers: `request_exceeds_budget` is permanent (the call alone
is larger than the smallest `tokens_minute` limit), and `budget_exhausted` is
retryable, with `retry_after` set to the seconds until the refusing window
rolls over. See [How token budgets are charged](../security/llm_safety.md#how-token-budgets-are-charged). Raw
SDK/provider text does not cross the adapter. Multi-call loops must reuse one
unguessable `operation_id`; the guard increments it atomically. Omitted
`feature` temporarily becomes separately budgeted `unattributed`; unknown
explicit features are refused.
A host app adds its own feature names with `LLM_HOST_FEATURES`; see
[Host features](../security/llm_safety.md#host-features).

### Per-group monthly caps

Put `group_id` (and, for the record, `user_id`) in `context` to hold a call
to that group's monthly cap on the feature. Both are positive integers and
are stored on the ledger row. Over the cap, the call raises
`LLMExecutionError("group_cap_reached", retry_after=<seconds to month end>)`
before the provider is called. Without a `group_id` nothing changes.

```python
from mojo.apps.account.services import llm_safety

llm_safety.set_group_caps(admin, {"assistant": {"tokens_month": 5000000}},
                          group_id=group.pk)      # superuser only
llm_safety.group_usage("assistant", group.pk)     # this month, from the ledger
```

Fileman's [reading job](../fileman/reading.md) calls under the framework
feature `file_reading`, with the file's group in `context`; an install adds
its route and envelope (see
[File reading](../security/llm_safety.md#file-reading)) and can cap it per
group like any feature:
`llm_safety.set_group_caps(admin, {"file_reading": {"requests_month": 5000}}, group_id=group.pk)`.

Embeddings are counted the same way when given a feature:
`embeddings.embed_texts(texts, feature="file_search", group_id=group.pk)`.
See [Per-group monthly caps](../security/llm_safety.md#per-group-monthly-caps)
for the cap shape, which row decides, the counting rule and the limits.

## Bedrock reasoning

A deployment may deliberately add a Bedrock text route for a host feature;
see the [policy and AWS requirements](../security/llm_safety.md#bedrock-routes).
There is no default Bedrock route or automatic provider/credential fallback.
The installation supplies AWS access, so end users need no individual AI
subscription or computer setup.

```python
response = llm.call(
    messages=[{"role": "user", "content": "Compare these two designs: ..."}],
    system="Return a concise final answer.",
    feature="my_maestro_reasoning",
    operation="reason",
    context={"job_id": queue_job.id, "operation_id": str(personal_job.uid)},
    max_tokens=4096,
    reasoning_effort="low",
)
answer = "\n".join(block["text"] for block in response["content"])
usage = response["usage"]
```

`ask(..., reasoning_effort="low")` also returns final text. The keyword-only
effort defaults to `off`; Bedrock permits only the route's declared subset of
`off`, `low`, and `medium`. What an effort means depends on the route's model:

- **Nova 2 Lite:** off omits extended thinking; low/medium send the fixed
  `reasoningConfig`.
- **Claude:** off is the least thinking the model allows (Haiku none, Sonnet
  none before the answer, Opus the same as low); low/medium run adaptive
  thinking at that effort. Nova's `reasoningConfig` is never sent to Claude.
  The exact request per model is in the
  [effort table](../security/llm_safety.md#claude-routes).

High effort is unsupported on both. `max_tokens` must be a positive integer
within both policy caps and the adapter ceiling of 65000, including billed
reasoning. Claude thinking is billed as output and counts inside `max_tokens`,
so size it for the thinking as well as the answer: a Claude reply that hits
`max_tokens` before any answer text is `provider_rejected`, its usage is
charged, and the ledger's `error_detail` reads
`max_tokens reached before any answer text`.

Messages have `role` (`user` or `assistant`) and `content`; content is
a nonblank string or a nonempty list of `{"type": "text", "text": "..."}`
blocks with nonblank text. Any other key on a message or a text block is
dropped, never sent; a `cache_control` marker outside a caching route is
refused.
On a route that admits `images`, a user message may also carry image blocks
from `llm.image_block()`, in `llm.call()`, `llm.stream()` and tool loops alike;
see [Image input](../security/llm_safety.md#image-input).
System content accepts the same text forms. Tool turns are covered in
[Tool use on Bedrock](#tool-use-on-bedrock) and streaming in
[Streaming](#streaming), and cache markers on a Claude caching route in
[Prompt caching on Bedrock](#prompt-caching-on-bedrock). Documents (PDF) and
arbitrary model fields are unsupported. The adapter sends no Bedrock guardrail
configuration or application content filter.

The response has `provider="bedrock"`, the pinned `model`, AWS request `id`,
`stop_reason`, final `content` blocks (text, plus `tool_use` blocks on a tool
request), and these usage classes:

| Field | Meaning |
|---|---|
| `input_tokens` | Input outside the cache classes |
| `cache_read_input_tokens` | Input read from the cache (Bedrock's `cacheReadInputTokens`) |
| `cache_creation_input_tokens` | Input written to the cache (Bedrock's `cacheWriteInputTokens`) |
| `output_tokens` | All billed output, including reasoning |

Total input is the sum of the three input classes. Reasoning/redacted blocks
never become answer text; there is no separate exact reasoning-token count
to add to output. `end_turn` is complete; a text-bearing `max_tokens` result
is partial; `tool_use` asks the caller to run tools. Whitespace-only text
blocks are dropped from `content`. Empty, reasoning-only, filtered,
malformed, over-cap, or over-1-MiB final output raises a safe provider error,
retaining any validated billed usage in the ledger, and the ledger's
`error_detail` names the check that refused it. Fields a provider adds that
the adapter does not read (extra keys, new stream event, delta or block kinds)
are ignored and never returned, so they never break a valid answer. Cache reads and writes are
recorded on the ledger row and charged to the token budgets like other input.

An application-owned handler published with the existing `jobs.publish` can
make this call; keep AWS credentials out of browser input, job payloads, and
logs. Reuse one stable operation id for one durable application job;
different jobs from the same spoken turn need different ids. The operation
counter expires, so durable attempts need their own bounds. Socket timeouts
do not guarantee cancellation, and ambiguous `provider_*` failures must not
be automatically replayed; see [retry semantics](../security/llm_safety.md#stable-failures-and-retry-semantics).

### Streaming

`llm.stream()` takes the same arguments as `call()` (its `operation`
defaults to `"stream"`) and works on Bedrock routes only; an Anthropic route
refuses it with `capability_unsupported`. It runs every guard step and
dispatches `converse_stream` before it returns, so a refusal, or a provider
error before the first event, raises `LLMExecutionError` from `stream()`
itself — nothing has streamed and you can still answer with an error.

```python
with llm.stream(messages, system="Answer briefly.", feature="my_maestro_chat",
                operation="chat", context={"operation_id": turn_id},
                max_tokens=1024) as answer:
    for event in answer:
        if event["type"] == "text_delta":
            send_to_client(event["text"])
        else:  # "final", always the last event
            response = event["response"]   # exactly what llm.call() returns
            usage = response["usage"]
            stop_reason = response["stop_reason"]
```

| Event | Shape | When |
|---|---|---|
| Text | `{"type": "text_delta", "text": "..."}` | Each non-empty piece of visible answer text, in order. Reasoning is never yielded. |
| Final | `{"type": "final", "response": {...}}` | Once, last, after the whole answer validated and usage settled. `response` has the `call()` shape: `id`, `type="message"`, `role`, `provider`, `model`, `content`, `stop_reason`, `usage`. |

`answer.response` holds the final response after the last event (`None`
before). Tool requests arrive only in that final response, never earlier,
so a tool is never started for an answer that then fails validation.

A failure after streaming started raises `LLMExecutionError` from iteration
with a `provider_*` code; text already delivered may be partial and must not
be replayed automatically. The whole stream is bounded by the policy's
`timeout_seconds`: a timer shuts the connection down at the deadline and
iteration raises `provider_timeout`. That deadline counts your time between
reads too, so keep the loop moving; a deadline passed while your code held
the stream does not count against the provider's circuit.

**Cancel** with `answer.close()` (the `with` block calls it). It is
idempotent and never raises. Iterate the stream from synchronous code:

- Called from an event-loop coroutine, or while another thread is blocked
  reading the stream (a worker thread feeding a websocket, say), `close()`
  only shuts the socket down and returns at once, with no database work.
  The iterating thread settles the cancel on its next step and stops, so
  keep iterating until the loop ends.
- Called from synchronous code with no read in progress, `close()` settles
  the cancel itself.

A cancelled stream's ledger row finishes `status="failed"`,
`error_code="cancelled"`. Its spend is unknown unless the final usage report
had already arrived, so the full reservation normally stays charged. A
cancel releases the provider's circuit as healthy only if the stream had
already delivered provider events. A stream abandoned without `close()` is
ended by the deadline timer; its lease expires and the ledger repair marks it
`unknown`.

### Tool use on Bedrock

A Bedrock route whose policy lists `"tools"` (see
[Bedrock routes](../security/llm_safety.md#bedrock-routes)) accepts declared
tools in `call()` and `stream()`. The facade never runs a tool: it returns
the model's requests, the caller runs them, and the caller sends the results
back in the next call.

```python
TOOLS = [{
    "name": "lookup_item",
    "description": "Look up a board item by id.",
    "input_schema": {"type": "object",
                     "properties": {"id": {"type": "integer"}},
                     "required": ["id"]},
}]
context = {"operation_id": turn_id}  # required with tools; same id every round
messages = [{"role": "user", "content": "What is item 7 about?"}]

while True:
    response = llm.call(messages, tools=TOOLS, feature="my_maestro_chat",
                        operation="chat", context=context, max_tool_rounds=4)
    if response["stop_reason"] != "tool_use":
        break  # final text answer in response["content"]
    messages.append({"role": "assistant", "content": response["content"]})
    results = []
    for block in response["content"]:
        if block["type"] == "tool_use":
            text, failed = run_my_tool(block["name"], block["input"])
            results.append({"type": "tool_result", "tool_use_id": block["id"],
                            "content": text, "is_error": failed})
    messages.append({"role": "user", "content": results})
```

- **Declaration:** `name` (1–64 of `a-z A-Z 0-9 _ -`, unique),
  nonblank `description`, and `input_schema` (a JSON-schema object whose
  `type` is `"object"`); at most 64 tools. That limit is ours, not one AWS
  documents; `llm_providers.max_tools(provider)` returns it, or `None` for a
  provider without one. Any other key is dropped, never sent, except
  `cache_control`, a `type` other than `"custom"` and `strict: true`, which
  are refused.
- **Request:** a `tool_use` block `{"type": "tool_use", "id", "name",
  "input"}` with `stop_reason == "tool_use"`. `input` is always a JSON
  object; a tool with no input gets `{}`. Only declared names are accepted.
  A tool Bedrock runs itself (a `toolUse` whose `type` is not `tool_use`) is
  never handed to the caller.
- **Result:** the next user message answers every `tool_use` id of the
  assistant message before it, with `{"type": "tool_result", "tool_use_id",
  "content", "is_error"}`. `content` is a nonblank string or a list of text
  blocks; `is_error` is optional and tells the model the tool failed.
- **Echo the assistant content verbatim.** The adapter checks that each
  result answers the preceding request and that tool turns come with the
  same declared tools; a mismatch is refused with `provider_rejected`
  before any reservation, ledger row or AWS call.
- **Round limits.** Every tool call needs `context["operation_id"]`
  (otherwise `operation_invalid`), reused for each call of one loop, so the
  route's `max_loop_calls` bounds the loop across calls: a loop of N tool
  rounds makes N + 1 calls. `max_tool_rounds` (1–32) also refuses, with
  `loop_limit`, a transcript holding more answered rounds than the limit
  since the newest question, before any reservation or ledger row. The
  newest question is the last user message without a `tool_result`, so
  rounds from earlier, finished answers don't count. A text block with the
  reserved key `"omitted": "tool_result"` stands for a result that was left
  out and counts as one; the key is never sent. Keep plain user
  messages out of a running loop: each one restarts this count, and only
  `max_loop_calls` still bounds the loop. Bedrock defaults to 8; Anthropic
  callers keep their existing loops unless they pass a value.
- Streaming works the same way: read the tool requests from the final
  event's `response["content"]`.

Nova 2 reports reasoning only as `[REDACTED]`, and Claude's thinking blocks
carry a signature; the facade never returns reasoning blocks on either
family, so they are not echoed into tool turns. Bedrock accepts a Claude tool
transcript with its thinking blocks removed.

### Prompt caching on Bedrock

On a Claude route whose policy lists `"prompt_cache"` (see
[Prompt caching on Claude routes](../security/llm_safety.md#prompt-caching-on-claude-routes)),
a caller marks where the cacheable part of its prompt ends with Anthropic's own
block-level marker, `cache_control`, on a text block of the system prompt or of
a message:

```python
system = [{"type": "text", "text": CALL_INSTRUCTIONS}]
messages = [{"role": "user", "content": [
    {"type": "text", "text": transcript_so_far,
     "cache_control": {"type": "ephemeral", "ttl": "1h"}},
    {"type": "text", "text": question},
]}]
response = llm.call(messages, system=system, feature="my_maestro_call",
                    operation="answer", max_tokens=1024)
usage = response["usage"]  # cache_read_input_tokens, cache_creation_input_tokens
```

Each marker becomes a Converse `cachePoint` block right after its text block:

| Marker | Sent to Bedrock |
|---|---|
| `{"type": "ephemeral"}` | `{"cachePoint": {"type": "default"}}` (Bedrock's default 5-minute TTL) |
| `{"type": "ephemeral", "ttl": "5m"}` | `{"cachePoint": {"type": "default", "ttl": "5m"}}` |
| `{"type": "ephemeral", "ttl": "1h"}` | `{"cachePoint": {"type": "default", "ttl": "1h"}}` |

The marker itself is not sent, and the caller's messages are not changed. Each
cache hit resets the TTL. Everything up to a checkpoint is cached, read in the
order system prompt, then messages.

Refused with `provider_rejected` before any reservation, ledger row or AWS call:

- more than four markers in one request;
- a longer TTL after a shorter one (a `1h` marker after a `5m` or default one,
  counting the system prompt first);
- any other marker shape, key or TTL;
- a marker anywhere but a text block of the system prompt or a message: on a
  message, a tool, an image, a `tool_use` or `tool_result` block, or inside a
  tool result's content;
- a `cachePoint` block written by the caller;
- any marker on a route that does not list `"prompt_cache"`.

A prefix shorter than the model's minimum (512 tokens or more, depending on
the model) is not an error: the call succeeds and nothing is cached, so both
cache counts are 0. Requests with no marker are sent exactly as before.
Streaming takes the same markers.

## `model_choices()` — picker suggestions

```python
from mojo.helpers import llm

llm.model_choices()               # from the shared 24h cache, no network call
llm.model_choices(refresh=True)   # explicit operator-driven refresh
```

Returns `[{"id", "label"}]`, capped at 40, filtered to the opus/sonnet/haiku
families and sorted newest-first by the same `_rank_key` `get_model()` uses. The
label is the API's `display_name`, or the id when it has none.

**It never returns an empty list.** When the catalogue is unavailable — no key
yet, or the API is unreachable — it returns the three legacy `_FALLBACKS` IDs,
for legacy use-case callers only. The owner setup contract uses known
metadata choices (which may be empty), and automatic runtime never uses
hardcoded fallback IDs.

It reads the cache by default and does **not** fetch: a settings page that
fetched on every render would spend a provider round trip to draw a dropdown.
It also never accepts a candidate key, because fetching under an unsaved
credential would write the shared 24-hour cache from a key the installation is
not running.

These are suggestions only. Nothing validates a saved pin against this list: the
list is network-dependent, so validating against it would refuse a perfectly
good re-save whenever the cache has lapsed and the API is down.

## Settings

| Setting | Purpose |
|---|---|
| `LLM_ADMIN_API_KEY` | Checked first by `get_api_key()` |
| `LLM_HANDLER_API_KEY` | Fallback — the platform key, settable from the built-in Admin's Assistant setup |
| `LLM_ADMIN_MODEL` | Owner/file manual pin on a delegated Assistant route; legacy `get_model()` pin |
| `LLM_HANDLER_MODEL` | Second-tier pin |
| `LLM_SAFETY_POLICY` | Required file-owned provider routes and cost envelopes |
| `LLM_SAFETY_POLICY_EXPECTED_HASH` | Protected owner-activated DB agreement; never edit directly |
| `LLM_SAFETY_POLICY_ACTIVATED` | Protected record of the activated policy, for the next activation's TL;DR; never edit directly |
| `LLM_EMERGENCY_STOP` | Static OR protected database stop; unknown database state denies |
| `LLM_AUTONOMOUS_INCIDENT_TRIAGE_ENABLED` | Protected owner switch, default off |

If no model setting is pinned, `get_model()` auto-detects from the API.

## Google image and video generation

`mojo.helpers.llm_media` provides an optional, synchronous API for generating
and editing image or short video assets. Call it from a job or other synchronous
service after the application authorizes the user, reserves any product
allowance, and commits its attempt record.

```python
from mojo.helpers import llm_media

asset = llm_media.generate_image(
    "A red teapot on a white table",
    feature="project_media",
    context={"job_id": job.id, "group_id": group.id, "user_id": user.id},
    transparent=False,
)
```

| Operation | Positional arguments | Optional keyword |
| --- | --- | --- |
| `generate_image` | `prompt` | `transparent=False` |
| `edit_image` | `prompt, data, mime_type` | `transparent=False` |
| `generate_video` | `prompt` | `duration=5, reference=None` |
| `edit_video` | `prompt, data, mime_type` | `duration=5` |

Supply the registered `feature` keyword for every call. `context` may hold the
same scalar attribution IDs as the text guard. All operations return a dict
containing the fixed Google `model`, validated `mime_type` and `data` bytes, and
`usage` with `input_tokens`, `output_tokens`, and `thought_tokens` when Google
reports complete counts. Store the bytes in an application-owned private file
or other approved location. A result without measured usage has `usage=None`
and consumes its full reservation. `MediaExecutionError.code` is a stable
failure code. `retry_after` can describe a pre-dispatch budget refusal.

A host can set the static `LLM_GOOGLE_MEDIA_RESOLVER` to the import path of a trusted, zero-argument server function returning `(media_config, api_key)`. This can connect an existing encrypted installation secret and operator switch to the provider. A failed resolver disables media. Settings and credentials are checked again immediately before dispatch. Without a resolver the static configuration and existing environment variable still work. An explicit media `max_output_tokens` can set the per-call output allowance independently of text. Shared rolling token quotas, the provider maximum, emergency stop and currency ceiling still apply.

Images use `gemini-nano-banana-3`. The edit source may be one still JPEG, PNG,
or WebP of at most 5 MiB and 8 megapixels. Pass one such still to
`generate_video(..., reference=(mime_type, data))` to animate it. Image responses are one cleaned
1K PNG. Transparent requests require real alpha and refuse fully opaque or
fully transparent results. Videos use `gemini-omni-1.2-flash`, with one local
MP4 source of at most 4 MiB and 15 seconds for an edit and a single inline
360p MP4 result, from 3 to 10 seconds. Install `ffprobe` on video workers.
Video edits are subject to Google's regional restrictions on uploaded clips.

The transport sends only the submitted prompt and bounded reference bytes.
It uses Google Interactions with `store=false` and inline results. Google
may retain paid requests temporarily for abuse monitoring. Every ambiguous
or unsuccessful dispatched attempt keeps its reservation. There is no paid
retry or output storage in the helper. Application jobs should disable
automatic retries for dispatched media operations and use their own durable
request receipt to prevent duplicate submissions. Pass the stable attempt ID
as `context['operation_id']` to additionally refuse replays for 24 hours when
the framework Redis state survives. Keep the receipt authoritative across
Redis resets and beyond that window.

See [Google media deployment and budgets](../security/llm_safety.md#google-media-deployment)
for configuration and [Google's media retention guidance](https://aistudio.google.com/docs/zdr)
for provider data handling.
