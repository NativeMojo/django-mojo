# Customer Assistant profiles

Applications can expose read-only help and saved diagnostics through a static,
server-registered profile. Customer REST reuses the existing Assistant loop,
`Conversation`/`Message` models, parallel tool scheduler and guarded `llm.call`.
It does not grant global `assistant` or `view_admin` permissions. Existing admin
REST, WebSocket and MCP entry points retain their existing authorization.

Declare tools in an installed app's `assistant_tools.py`, then profiles in
`assistant_profiles.py`. Discovery imports all tool declarations before any
profile declarations. Registration errors fail startup; unknown profiles and
raising/malformed runtime callbacks fail closed.

```python
# assistant_tools.py
from mojo.apps.assistant import register_tool


def can_read_saved_status(access_context, params=None):
    # Check the exact selected group and the canonical reference. Discovery
    # supplies params=None; execution checks raw call arguments first, then
    # rechecks normalized arguments before invoking the handler.
    return host_can_read_saved_status(access_context, params) is True


def saved_status(params, user, *, access_context):
    # Return explicitly projected JSON, never models, querysets or raw records.
    return read_saved_status_json(access_context.group, access_context.reference)


register_tool(
    name="customer_saved_status", description="Read saved status",
    input_schema={"type": "object", "properties": {}},
    handler=saved_status, permission="manage_kiosks", mutates=False,
    customer_authorize=can_read_saved_status,
)
```

```python
# assistant_profiles.py
from mojo.apps.assistant import register_customer_profile


def authorize(*, user, group, member):
    # Framework reloads active User, effectively-active original Group, and
    # nullable active member (including parent membership) for every validation.
    if member and member.has_permission("assistant"):
        return {"allowed": True, "authority": "member"}
    # A host may explicitly admit existing native domain-global managers.
    if user.has_permission("manage_kiosks"):
        return {"allowed": True, "authority": "global"}
    return {"allowed": False, "authority": "member"}


def resolve_context(access_context, reference):
    # Validate the original selected group and exact kiosk, including placement,
    # permitted subtree and current subscription/package/detail permissions.
    scope = resolve_current_customer_scope(access_context, reference)
    return {
        "reference": reference,  # None=fleet, or {"type":"kiosk","kiosk":id}
        "context": scope.safe_display_json,
        "prompt_context": scope.bounded_prompt_json,
        "authorization_revision": scope.authorization_digest,
    }


register_customer_profile(
    name="kiosk_customer", title="Kiosk Assistant",
    tools=["customer_saved_status"], authorize=authorize,
    resolve_context=resolve_context,
    system_prompt="Answer read-only help and saved-status questions.",
    llm_feature="kiosk_customer",
)
```

`register_customer_profile(name, title, tools, authorize, resolve_context,
system_prompt, llm_feature, check_ready=None, admit=None, limits=None)` accepts
only static server declarations. Tool names must exist, declare `mutates=False`
and opt in with a callable `customer_authorize(access_context, params=None)`.
Both discovery and every direct/parallel call require literal `True` from that
predicate; member authority never falls back to the tool's global permission.
Native global admission receives exactly the same confined tools.
`customer_authorize` is separate from legacy `authorize(user)`; legacy callers
continue to require the normal global tool permission and legacy authorizer.

`AccessContext` exposes `profile`, fresh `user`, original `group`, nullable
`member`, `authority`, `reference`, `context`, `prompt_context`,
`authorization_revision`, `context_key` and `binding`. Handlers may explicitly
accept keyword-only `access_context`; customer authority is never stored on
`user._assistant_group`. Authorization is rebuilt before history/count/detail/
delete, continuation, provider calls, every dispatch and final response. Do not
cache an access decision in application process state.

A resolver returns the **same canonical reference**, safe display JSON (at most
4096 bytes), bounded prompt JSON (16384 bytes) and an optional server-owned
opaque string `authorization_revision` (at most512 characters). The opaque
context key is derived from canonical reference plus revision, independent of
display text, names, telemetry and timestamps. The immutable binding is
`{profile, group, user, context_key}`. If a user retains basic admission after a
package downgrade, subtree change or kiosk move, the host must change the
revision when previously visible detail is no longer authorized. Hash a bounded
canonical authorization/placement/package projection once per validation; do
not reload each saved message or invalidate merely for heartbeat/name changes.
A changed revision opens an empty history partition; old transcripts cannot be
replayed into the prompt or returned through another partition.

`check_ready(access_context)` is passive and optional. `admit(access_context)`
is optional for an actual host quota need and runs before persistence; it must
not become a second spend ledger. Each returns
`{"available": True}` or `{"available": False, "reason": reason,
"retry_after": positive_seconds_or_null}`. Reasons are `disabled`,
`llm_unavailable`, `quota_exhausted` or `rate_limited`. Callback exceptions and
malformed values deny access/availability. GET readiness invokes no provider,
discovery, permit or quota writer.

Limits may only lower these ceilings: `message_chars=8000`,
`history_messages=40`, `max_turns=8`, `output_tokens=2048`. Inference uses the
smaller profile/shared/feature output cap. Saved transcripts remain in the
existing database; only the bounded recent message window is replayed. If the
window would open inside an answer, its oldest step or reply is left out. If the
remaining history starts with an assistant message, that turn's question is
restored. If it starts with the next question, it is kept as is. The limit is
never exceeded.

## Guarded policy setup

The deployment must explicitly list `kiosk_customer` in `LLM_HOST_FEATURES`,
include its exact route and limits in the static `LLM_SAFETY_POLICY`, and use
normal owner policy activation. Registration never enables a policy, provisions
a key or selects a fallback. `llm_feature` must be a separate host feature;
framework features such as `assistant` cannot be borrowed. The guarded facade
retains its shared/feature budgets, ledger, concurrency permits, breaker and
emergency stop. Only supported `conversation_id` and `operation_id` identifiers
enter `llm.call(context=...)`; profile/user/group are not supported context keys.
Customer profiles add no `auto:sonnet` support; use an exact supported route.
See [LLM safety](../security/llm_safety.md) and [LLM helper](../helpers/llm.md).

## Native history and reserved metadata

The customer history routes delegate to `Conversation.on_rest_request`, with
explicit `RestMeta`, native owner/group permission hooks, pre-count filtering
and server-selected customer graphs. No `data.rows` envelope is introduced.
Owner/profile/group/context and the marker's revision must match exactly before
pagination. History shows only user and assistant messages, with passive blocks;
internal tool arguments/results, pending actions and provider usage are omitted.

`metadata.customer_assistant` is server-owned and immutable, including
version/profile/reference/context key/revision. **Presence** selects customer
handling, even for null or malformed values or a deleted/null group. Only
`Conversation.create_customer(access_context, title)` can initialize it. Generic
Conversation REST/model creation and updates are unsupported (`CAN_CREATE=False`,
`CAN_UPDATE=False`, direct `on_rest_save` refused); existing admin chat/context
creation and history/delete stay supported. Model saves cannot mint/remove the
marker or change owner/group/binding. Trusted Django queryset updates bypass
model hooks; applications must not use them to rewrite this reserved namespace.
No schema migration is required.

Marked rows are excluded from legacy list/count/stats/export, detail/delete,
context reuse, chat, WS, approval paths and generic Assistant model-query/
count/aggregate/export before their global/owner early returns. Automatic model
serialization also refuses marked conversations. No global admin override
aliases a customer's transcript. `Conversation.rest_viewer_can_list_all` is
always false: native User/Group reverse title/message filters, counts, distincts
and aggregations, plus generic Assistant model-tool filter/export equivalents,
cannot enumerate the private conversation relation. Direct legacy conversation
history retains its existing owner/operator policy. The customer transport accepts only real-user
JWT sessions; API keys, group tokens, per-user API keys and OAuth/MCP are refused.

Only `table`, `chart`, `stat`, `list` and `alert` blocks survive the same positive
field projection before persistence, final reply and history. Tool results must
be explicit bounded JSON; ORM/queryset/custom-object serialization is refused.
There are no customer attachments, memory, skills, dynamic domain loading,
admin/model/file/browse tools, approval cards, interactive actions or device
commands. A host tool remains responsible for safely projecting each permitted
read and honoring domain model permissions.

See [the customer REST contract](../../web_developer/assistant/customer_profiles.md)
for envelopes and reconciliation after interrupted or refused turns.
