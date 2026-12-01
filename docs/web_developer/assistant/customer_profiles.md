# Customer Assistant REST protocol v1

Customer Assistant requires an application-registered profile and a real-user
JWT. It supplies read-only help and saved diagnostics in the original selected
group and optional kiosk context. It grants no administrator permissions.
Existing admin REST/WS/MCP endpoints do not accept customer conversations.
User/Group reverse lookups through `assistant_conversations` cannot globally
enumerate private titles, message text or IDs: native filter/count/distinct/
aggregation requests are refused, including for global operators. Generic
Assistant model queries and exports enforce the same relation restriction.
Direct ordinary admin conversation history keeps its existing access policy.

| Method and path | Purpose |
|---|---|
| `GET /api/assistant/customer/capabilities` | Passive availability and current binding |
| `POST /api/assistant/customer` | Send one bounded message |
| `GET /api/assistant/customer/conversation` | Native scoped history collection |
| `GET /api/assistant/customer/conversation/<id>` | Scoped transcript |
| `DELETE /api/assistant/customer/conversation/<id>` | Delete an authorized transcript |

Every call carries `profile`, the **original selected** `group` record ID and
`context`. Omitted/null context means fleet. A kiosk context is exactly
`{"type":"kiosk","kiosk":123}` with a positive record ID; hardware IDs and
caller-supplied authorization/context keys are not accepted. GET/DELETE encode
`context` as JSON in the query string. The first host uses literal profile
`kiosk_customer`. API keys, group tokens, user API keys and OAuth/MCP grants are
not supported for customer v1.

```json
{
  "profile": "kiosk_customer",
  "group": 45,
  "context": {"type": "kiosk", "kiosk": 123},
  "message": "Explain this kiosk's saved status"
}
```

Send `conversation_id` on continuation. It must belong to the exact current
owner/profile/original group/context/revision. The server rechecks live
membership, explicit host admission, domain visibility, package rights and
placement; switching the selected group or kiosk never widens an existing
conversation. A foreign, mismatched or stale-revision conversation returns404.
Malformed input returns400; denied admission returns403.

## Capabilities

`GET .../customer/capabilities?profile=kiosk_customer&group=45` returns:

```json
{
  "status": true,
  "data": {
    "protocol_version": 1,
    "binding": {"profile":"kiosk_customer","group":45,"user":7,"context_key":"opaque-server-value"},
    "context": {"label":"Fleet"},
    "available": true,
    "reason": null,
    "retry_after": null,
    "read_only": true,
    "transport": "rest",
    "context_types": ["kiosk"],
    "features": {"history":true,"attachments":false,"approvals":false},
    "limits": {"message_chars":8000,"history_messages":40,"max_turns":8}
  }
}
```

Display context is host-defined safe JSON. Treat `context_key` as opaque: it
incorporates the server's canonical reference and optional authorization
revision. Never construct it or infer a fleet/kiosk textual format. A rights,
subtree, placement or package change may produce a new partition while basic
Assistant admission remains valid. Ordinary status/name/heartbeat changes need
not reset it. `available=false` reasons are `disabled`, `llm_unavailable`,
`quota_exhausted` and `rate_limited`. GET performs no provider invocation,
provider discovery or spend admission. Customer configuration does not borrow
the admin Assistant's policy/key/model or activate a policy automatically.

## Message and history responses

A successful inference returns `data.response`, `conversation_id`,
`tool_calls_made`, `duration_ms`, `stop_reason`, optional `blocks`, plus `binding`
and safe `context`. Existing final-reply deduplication is preserved:
`response_repeats_step=true` and `step_message_id` identify a previously stored
assistant step; do not append it twice when reconciling the transcript.

History uses the native collection envelope:

```json
{
  "status": true,
  "count": 1,
  "start": 0,
  "size": 10,
  "binding": {"profile":"kiosk_customer","group":45,"user":7,"context_key":"opaque-server-value"},
  "data": [
    {"id":88,"title":"Explain saved status","created":"...","modified":"...",
     "binding":{"profile":"kiosk_customer","group":45,"user":7,"context_key":"opaque-server-value"}}
  ]
}
```

`data` is an array, never `data.rows`. Owner/profile/group/context/revision are
filtered before native count and pagination. Supported history controls are
`start`/`offset`, `size`/`limit` (1–100), `sort` on `id`, `created` or `modified`
(optional leading `-`), and `_mode=count`. Graphs and scope filters are owned by
the server. Detail `data` includes the same binding and bounded `messages`:
`id`, `role`, `content`, `blocks`, `duration_ms`, `created`. Only `user` and
`assistant` messages are exposed; provider usage, internal tool traces and
pending actions are excluded.

## Refused and interrupted requests

Failures use safe codes; do not render exception/provider text. Rate/quota
refusals return429, provider/policy refusals503. Error metadata is **inside
`body.data`**, so shared `mojoCall` clients retain it:

```json
{
  "status": false,
  "error": "Customer Assistant request could not be completed.",
  "error_code": "provider_timeout",
  "data": {
    "error_code": "provider_timeout",
    "binding": {"profile":"kiosk_customer","group":45,"user":7,"context_key":"opaque-server-value"},
    "conversation_id": 88,
    "request_committed": true
  }
}
```

`retry_after` is optional positive seconds. Binding and conversation ID appear
only while freshly authorized. `request_committed=false` is emitted only for a
proven pre-write refusal. `true` or absent after dispatch means work may have
been stored or a provider request attempted. **Never automatically replay** a
message after429/503, network interruption or an uncertain first turn. Refresh
scoped authoritative history and reconcile by the authorized ID; do not guess
from a title. An interrupted first turn without an ID requires the same scoped
history refresh before a deliberate new send.

## Client lifecycle and rendering

Partition all content, drafts, errors, history and in-flight results by the full
binding and the current signed-in identity. On selected scope change or access
suspension, synchronously invalidate old requests and clear private state. An
already-open customer-owned pane may remain visible with a nonprivate
checking/denied/unavailable placeholder. A late result must match both current
scope generation and binding before it can render. Do not reopen a closed or
unrelated pane. Treat cross-tab token replacement as a private-state reset,
including same-user renewal when continuity cannot be established.

Repeat the positive passive block allowlist in the client: only `table`,
`chart`, `stat`, `list`, `alert`. Do not render action/file/attachment/context/
progress blocks or unknown types. Customer v1 has no attachments, approvals,
commands, domain loading, memory, skills or generic admin/model/file/browse
tools. Rendering a block never grants authority to execute a command.

Backend registration and guarded deployment requirements are documented in
[Customer profiles](../../django_developer/assistant/customer_profiles.md).
