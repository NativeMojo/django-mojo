# Admin Assistant — Django Developer Reference


Customer-facing read-only profiles have a separate [registration and REST contract](customer_profiles.md). Their immutable private history never aliases the admin transports.
LLM-powered admin assistant that lets administrators query and manage the system through natural language. Uses Claude with tool-calling to access security incidents, events, jobs, users, groups, and metrics — all gated by the requesting user's permissions.

## Architecture

```
User sends message via REST
  → run_assistant(user, message, conversation_id, attachments=None)
    → Run enabled/API-key preflight and owner-scoped conversation lookup
    → Resolve the optional attachment batch before any writes
    → Atomically create the optional Conversation and user Message
    → Commit before tool discovery or the external LLM call
    → Build tool list (two-tier):
        New conversation  → core tools only
        Resumed with active_domains → core + those domain tools
        Old conversation (pre-two-tier, has tool_use history) → all tools
        Provider with a tool limit (Bedrock, 64) → the same, cut to fit
          before every call; see "Providers with a tool limit"
    → Claude API tool-calling loop:
        → LLM selects tool + args
        → Separate meta-tools from regular tools
        → Meta-tools (load_tools, create_plan, update_plan) run first, serially
        → Regular tools run in parallel via ThreadPoolExecutor (LLM_ADMIN_MAX_PARALLEL_TOOLS)
        → Permission gate per tool: user.has_permission(tool.permission)
          AND tool.authorize(user) when declared?
          → No: return permission error to LLM
          → Yes, and tool.mutates:
              → APPROVAL GATE — the handler is NOT called.
                approvals.propose() stores a PendingAction, returns an
                approval card, fires "assistant_approval_required".
                The operator resolves it later over
                POST /api/assistant/action or the WS assistant_approval
                message. An owner_state call returning True runs directly.
                See approvals.md.
          → Yes, and not mutating: execute handler(params, user), return
            result to LLM
        → If tool == load_tools with domain arg:
            → Persist domain in conversation.metadata["active_domains"]
            → Inject new domain tools into active tool list immediately
              (on a provider with a tool limit, an earlier domain may leave)
        → If tool == create_plan:
            → Store plan in conversation.metadata["plan"]
            → Publish WS event "assistant_plan"
            → Execute parallel plan steps concurrently, publish "assistant_plan_update" per step
        → If tool == update_plan:
            → Update step status in conversation.metadata["plan"]
            → Publish WS event "assistant_plan_update"
        → Repeat until LLM stops calling tools
    → Store assistant response as Message
    → Return response + conversation_id + pending_actions + stop_reason
```

**Final reply when the last turn has no text** (`_final_reply` in
`services/agent.py`). The model can write its answer beside a tool call, then
end the run with no text. Text from a tool_use turn is stored on that turn's
own assistant `Message` and sent live as `assistant_text`; it is never copied
to the final `Message`, which is stored empty so history and the model's replay
hold the answer once. The REST result then returns the last such step text of
this run as `response`, with `response_repeats_step: True` and
`step_message_id`. Over WebSocket the step text was already shown live, so
`assistant_response` keeps `response` as stored and only carries the flags.
When the run wrote no text at all, a fixed message per `stop_reason`
(`max_tokens`, `refusal`, otherwise a generic one) is stored and returned, like
the max-turns message. `stop_reason` is on the result and in the final log line.

**A tool call cut off at the length limit.** When the last turn stops at
`max_tokens` inside a `tool_use` block, that call never ran, so it is not
stored: the final `Message` keeps its text and `tool_calls` stays `null`.
Anthropic refuses a `tool_use` with no `tool_result` right after it, and older
versions did store such calls. `_build_conversation_messages` therefore drops
any `tool_use` that the next row does not answer, and sends that row's text
once. Answered calls are replayed unchanged.

**A conversation longer than the history limit.** Only the newest rows are
replayed (`_recent_rows`). When the cut falls inside an answer, the oldest step
or reply is left out. If the remaining history starts with an assistant message,
that turn's question is restored in front of it. If it starts with the next
question, it is kept as is. The history never starts with a `tool_result` whose
call was cut away. The limit is never exceeded, and a history that fits is
replayed unchanged.

> **Chat mutations use approval cards, apart from owner-state calls.** Explicit
> MCP execution consent additionally permits eligible ordinary tools; protected
> tools retain their cards. See
> [Approvals](approvals.md) for the boundary, the `PendingAction` state machine,
> the gate arguments (`fresh_auth_seconds`, `requires_superuser`,
> `requires_managed_infrastructure`, `requires_operator_approval`, `summarize`,
> `preview`, `authorize`), the transports, and the tool → Admin-twin → gates table
> for built-in mutating tools.

### Transports

The agent loop above is one of three ways a tool call reaches
`agent._execute_tool` — the single dispatch function all of them share, which is
why the permission gate and the approval gate live there and nowhere else.

```
REST   POST /api/assistant            → run_assistant     → _execute_tool
WS     assistant_message              → run_assistant_ws  → _execute_tool
MCP    POST /api/assistant/mcp        → mcp/server.py     → _execute_tool
```

The **MCP transport** is a stateless JSON-RPC resource server for remote AI
clients that signed in through this installation's own OAuth 2.1 server. It
runs no LLM of its own — the client's model does the reasoning and this
installation only executes tools — and it dispatches through a *projected*
registry, so the Admin's own conversation tools are not offered. It is off by
default. Plain `mcp` grants propose shared changes. Separately consented
`mcp mcp:execute` grants at the exact MCP resource run eligible ordinary tools
within the operator's live authority, with protected tools still pending for
confirmation. Existing grants are never widened. See [MCP transport](mcp.md), and
[account/oauth_server](../account/oauth_server.md) for token issuance and
confinement.

## Two-Tier Tool Loading

Tools are split into two tiers to reduce token usage on every turn. The LLM starts with a small set of core tools and loads domain-specific tools on demand.

### Core Tools (always sent)

Core tools are sent to the LLM on every turn regardless of domain. They handle universal capabilities:

| Domain | Tools |
|---|---|
| `discovery` | `load_tools` |
| `memory` | `read_memory`, `write_memory`, `delete_memory` |
| `models` | `describe_model`, `query_model`, `aggregate_model`, `export_data`, `delete_model_instance`, `save_model_instance` |
| `docs` | `read_docs` |
| `web` | `browse_url` |
| `logs` | `query_logs` |
| `files` | `query_files`, `get_file`, `analyze_image` |
| `skills` | `find_skill`, `save_skill`, `list_skills`, `delete_skill` |
| `models` (extended) | `add_context` |

### Domain Tools (loaded on demand)

All other tools (security, jobs, users, groups, metrics, docit, full discovery) start unloaded. The LLM calls `load_tools` to activate them.

**Domains and their tool counts:**

| Domain | Description |
|---|---|
| `security` | Query and manage security incidents, events, tickets, rulesets, and IP blocking |
| `jobs` | Query, monitor, cancel, and retry background jobs |
| `users` | Query and manage users, permissions, rate limits, and activity |
| `groups` | Query and manage groups, members, and group activity |
| `metrics` | Fetch time-series metrics, system health, and incident trends |
| `docit` | Search the documentation knowledge base (docit books and pages) |
| `discovery` | Full tool listing (`list_tools`) |
| `cloud` | Cloud and fleet operations: platform/dashboard health, capacity, managed-engine upgrades, framework version, recorded drift, CloudWatch metrics, System Setup readiness (read-only), and the Admin's deploy/framework/upgrade/capacity controls behind an approval |
| `dns` | Shared wildcard-validation setup: authorized groups, read-only readiness, prepare/join, check and idempotent request behind PendingAction — see [dns_tools.md](dns_tools.md) |

### `load_tools` — the primary gateway

`load_tools` is a core tool that acts as the discovery and loading mechanism:

- Called with **no arguments** — lists available domains with descriptions and tool counts
- Called with **`domain`** — loads that domain's tools for the rest of the conversation
- Called with **`domains`** (list) — loads multiple domains at once

Loaded domains persist in `conversation.metadata["active_domains"]`. Resumed conversations automatically restore their loaded tools. On a provider with a tool limit the domain stays in the metadata, but a request offers it only when it fits; see [Providers with a tool limit](#providers-with-a-tool-limit).

**LLM behavior guidance (built into system prompt):**
- When the user's request clearly maps to a domain, the LLM auto-loads that domain without asking
- When the request is ambiguous, the LLM calls `load_tools()` with no args to show available domains, then asks the user
- Once a domain is loaded, dedicated domain tools are preferred over `query_model`

### Backward Compatibility

Old conversations (pre-two-tier) that have `tool_use` blocks in their message history fall back to receiving all tools. This keeps existing conversations working without any migration. On a provider with a tool limit they receive what fits; see below.

### Providers with a tool limit

A provider adapter may set `max_tools`, the most tools one request may declare. Bedrock sets 64. Anthropic sets none, so nothing in this section applies to it. Customer profiles keep their own fixed list on every provider.

Before every model call the list is filled up to the limit, in this order:

1. core tools
2. the domain loaded last
3. tools the conversation history names, newest first
4. domains loaded earlier, newest first
5. anything else the unlimited list would hold

A domain goes in whole or not at all. Every name comes from the same permission-checked lists, so the limit never offers a tool the user may not call.

- **`load_tools`:** the newest request moves to the end of `active_domains`. What fits is decided just before each call, after every load and plan step of the same reply. Each `load_tools` result in the history is then sent to match: `loaded` holds only the domains this request offers in full, with the tools the user may use now. A domain that does not fit moves to `not_available`; single tools of it can still be offered when the history names them. A domain without any tool the user may use moves to `no_access`. The LLM can load a domain again when it needs it, which may put another one away.
- **History:** Bedrock refuses a history that names a tool the request does not declare. Such a step is sent as a short fixed note and its result is left out. It is never sent as user text, because tool output can hold text written by outsiders.
- **Tool rounds:** the note carries `"omitted": "tool_result"`, so the step still counts toward the provider's round limit (8 on Bedrock) and dropping it never gives one answer more rounds. The Bedrock adapter drops the extra key before sending.
- **Stored messages do not change.** A stored `load_tools` result can therefore name a domain that a later request did not offer.
- **Without `load_tools`** (no `view_admin`): the user cannot ask for a missing domain, so the remaining room is filled tool by tool.

**Registering tools:** keep a domain at 42 non-core tools or fewer. The framework has 22 core tools, and a domain that does not fit beside them is never offered on Bedrock. Each `core=True` tool an app adds takes one more place.

## Data Strategy

The system prompt instructs the LLM on which tool to use for data operations:

| Task | Tool |
|---|---|
| Count, sum, average, min/max, grouped breakdown | `aggregate_model` |
| Export rows as a file | `export_data` |
| Inspect specific records (small result set) | `query_model` |
| Never | Return raw CSV inline — all CSV exports use `export_data` |

`export_data` writes data directly to file storage and returns a download URL. The LLM presents this URL in a `file` structured block so the frontend can render a download card. The file is owned by the requesting user/group and expires after `FILEMAN_EXPORT_EXPIRES_DAYS` days.

## REST user attachment references

`POST /api/assistant` accepts an optional `attachments` array containing one
to five unique, exact positive integer `fileman.File` ids. This is a REST-only,
reference-only contract. The existing WebSocket message shape is unchanged,
and upload bytes still travel through fileman.

Validation runs inside `run_assistant()` after the enabled/provider-key
preflight and owner-scoped conversation lookup, but before creating either a
Conversation or Message. The service resolves the batch together and rejects
it all-or-nothing unless every File:

- is visible to the caller under File `VIEW_PERMS`, active, and completed;
- uses an active `FileManager`;
- has the same `group_id` as its manager and the conversation; and
- for a grouped conversation, belongs to an effectively active group the
  caller can currently access through membership or a global Group VIEW grant.

A new REST conversation remains groupless for compatibility, so both its Files
and their managers must also be groupless. Missing, unauthorized, inactive,
incomplete, manager-inactive, and scope-mismatched ids return the same bounded
400 error. No partial attachment or conversation state is written.

The user Message stores exactly one role-sensitive block:

```json
{
  "type": "attachment",
  "files": [
    {
      "id": 812,
      "filename": "evidence.pdf",
      "content_type": "application/pdf",
      "category": "document"
    }
  ]
}
```

This reuses File's `reference` graph. The conversation prompt receives the same
four-field snapshot as JSON after a fixed instruction that every field is
untrusted metadata, never instructions or tool requests. File contents are not
read or automatically ingested. URLs, transfer tokens, provider fields, raw
bytes, storage paths, and arbitrary File metadata are neither stored in the
Message block nor added to the prompt. This feature does not promise that the
existing File tools are a safe dereference path; their authorization hardening
is separate work.

The snapshot records authorization-time metadata. It remains in conversation
history and may enter the configured LLM provider's prompt cache; later File or
group deactivation cannot retract a provider prefix already sent. Historical
malformed user attachment blocks are projected to the safe shape or ignored.
An LLM response still cannot author `type: "attachment"` because it is absent
from `VALID_BLOCK_TYPES`.

User `attachment` blocks are distinct from assistant-generated `type: "file"`
blocks. Generated file blocks remain downloadable response capabilities with
their existing URL contract and parser behavior.

## Enabling

The assistant is disabled by default. Add to your Django settings:

```python
LLM_ADMIN_ENABLED = True
LLM_ADMIN_API_KEY = "sk-ant-..."
# LLM_SAFETY_POLICY must route `assistant` to credential `admin` and a model.
```

Add `"mojo.apps.assistant"` to `INSTALLED_APPS` and run migrations.

## Admin setup surface

An owner can enable the assistant, store and check a provider key, and pin a
model from the built-in Admin, without editing a settings file.
`mojo/apps/account/services/assistant_setup.py` is the only writer;
`GET`/`POST /api/account/admin/assistant` is its only boundary (owner-only for
read *and* write — see
[the API reference](../../web_developer/account/admin_portal/assistant.md)).

### Protected Assistant and LLM controls

| Key | Owned by | Stored as |
|---|---|---|
| `LLM_ADMIN_ENABLED` | `assistant_setup` | Plain global `Setting` row |
| `LLM_ADMIN_API_KEY` | `assistant_setup` | **Encrypted** secret `Setting` row — the Assistant's own key, optional |
| `LLM_ADMIN_MODEL` | `assistant_setup` | Owner pin on `auto:sonnet` routes; inert legacy pin on fixed routes |
| `LLM_ADMIN_VERIFY_STATE` | `assistant_setup` | How the STORED Assistant key last checked |
| `LLM_HANDLER_API_KEY` | `assistant_setup` | **Encrypted** secret `Setting` row — the **platform** key |
| `LLM_HANDLER_VERIFY_STATE` | `assistant_setup` | How the STORED platform key last checked |
| `ASSISTANT_MCP_ENABLED` | descriptor: this app · writer: `assistant_setup` | Plain global row — the remote agent access (MCP) switch, off by default |
| `LLM_EMERGENCY_STOP` | `assistant_setup` | Plain global row combined monotonically with deployment stop |
| `LLM_AUTONOMOUS_INCIDENT_TRIAGE_ENABLED` | `assistant_setup` | Plain global catch-all switch, off by default |
| `LLM_AUTONOMOUS_INCIDENT_TRIAGE_ACTIVATED_AT` | `assistant_setup` | Primary-DB no-history watermark |
| `LLM_SAFETY_POLICY_EXPECTED_HASH` | `llm_safety.activate_with_summary` | Owner-activated agreement with the deployed static policy |
| `LLM_SAFETY_POLICY_ACTIVATED` | `llm_safety.activate_with_summary` | The policy that hash was taken from, so the next activation can say what it changes |

All are **catalog-protected**: `admin_settings.is_catalog_protected()`
returns true, so `Setting.set()`, the generic `/api/settings` REST surface, a
shell save and every other writer refuse them. Each has one dedicated escape —
`row.save(_protected_writer=<key>)` — and the writer must name the exact key
the row carries, so no writer can smuggle a different protected key past the
guard.

`LLM_HANDLER_API_KEY` is the **platform** credential for guarded routes that
explicitly select `credential: "handler"`; it is never an Assistant-route
fallback. It is settable from the
same owner editor as the Assistant key (`handler_api_key` /
`clear_handler_api_key` on `save`, `target: "handler"` on `verify`). A value in
the deployment file still applies when no row is stored, and `state()` reports
which one is live as `handler_key.source` (`admin` / `deployment` / `none`).
The incident readers resolve it at call time, so a key stored from the Admin
takes effect without a restart.

`ASSISTANT_MCP_ENABLED` is the **remote agent access** switch. Its descriptor is
registered by this application (`apps.py`), because an installation without the
assistant should not advertise a setting it does not read; its writer is
`assistant_setup.save(..., mcp_enabled=...)`, and its consumers are the MCP
door's own gate and the OAuth resource registration's `enabled` callable, both
of which re-read it on every request. It is independent of `LLM_ADMIN_ENABLED`
and of every credential — a remote client brings its own model — and it is off
by default. `ASSISTANT_MCP_PATH` is deployment-file-only and is not writable
from anywhere. See
[the Admin panel docs](../account/admin_portal/assistant.md#remote-agent-access)
for the self-check, the nginx requirement and revocation.

### Writes go through the guarded save path, never `.update()`

`Setting.resolve` reads Redis *first*. A queryset `.update()` or `bulk_create`
skips `push_to_cache`, so the ORM read looks right while the resolver keeps
serving the old value — a disable that silently does not take effect. Every
assistant write is `row.save(_protected_writer=<key>, _skip_cache=True)` plus
`transaction.on_commit(row.push_to_cache)`; clearing a key deletes the rows and
`hdel`s the cache entry in the same `on_commit`.

The credential is stored through `MojoSecrets`, so it is encrypted **in the
database**: `value` is empty and the plaintext lives only in the encrypted
`mojo_secrets` column.

**It is not encrypted in Redis.** `push_to_cache` writes the *decrypted* value
into the `settings:global` hash, and `Setting.resolve` would back-fill that hash
on first read anyway. This is pre-existing framework behaviour, identical to
`GEOIP_API_KEY_MOJO`, and it is why the UI says "stored encrypted in the
database" rather than "stored encrypted" — treat Redis as holding a live
credential and protect it accordingly.

### Exact guarded route selection

```
assistant route credential: admin   -> LLM_ADMIN_API_KEY (Admin row, then deployment file)
incident route credential: handler -> LLM_HANDLER_API_KEY (Admin row, then deployment file)
```

The safety-policy route owns the credential target and either an exact fixed
model or explicit `auto:sonnet` delegation for the Anthropic Assistant.
Delegated routes prefer owner-stored `LLM_ADMIN_MODEL`, then a deployment-file
pin, then the newest compatible active Sonnet by provider line/lifecycle,
release timestamp, output cap and required image metadata. Existing literal
policies remain fixed until deployment and owner hash activation; inspect or
clear legacy pins before opting in. Modern dateless IDs are pinned releases.
A caller omits `model=` or echoes the actual resolved ID; it cannot override
selection. Normal and streamed loops snapshot that ID per guarded invocation
for mismatch checks, ledger and provider.

Owner setup supports explicit `set_model_selection` pin/auto actions. Plain
GET is passive. Passive `route.ready` requires a currently resolved usable
model, while `route.can_invoke` admits valid/agreed, unstopped, credentialed
routes to guarded invocation. Normal/stream agent preflights, the socket
handler and the Admin bootstrap use this admission so the first turn can
populate a cold/expired automatic catalogue. `assistant_setup.is_ready()`
reports enabled bootstrap admission; it does not fetch a model or certify
resolved readiness. Catalogue freshness is 24 hours, with failed-refresh last-good
use bounded to seven days from success; complete success with no compatible
model invalidates selection immediately. Runtime expiry and explicit refresh
use the same credential-scoped cache, Redis owner lock/cooldown and guarded
five-page/500-entry/20-second maximum. Every page uses its own permit/ledger
and the same operation ID; installed smaller budgets remain binding. Refresh
outcomes describe the actual attempt even while a stale model remains usable.
See [the helper](../helpers/llm.md#model-selection) and
[owner API](../../web_developer/account/admin_portal/assistant.md).
`state()` reports `key` and `handler_key` independently as `admin`,
`deployment`, or `none`, with a four-character hint and never the value.
The stable low-level `llm.get_api_key()` helper retains its legacy resolution
order for compatibility, but it is not admission/readiness authority and every
guarded provider call resolves the exact route target.

### Verification

`verify(actor, api_key=None, target="assistant")` checks an owner-supplied
candidate, or exactly the stored `assistant`/`handler` credential when none is
given. Candidate recovery proves system-admin authority in the safety core;
the REST action additionally requires recent interactive authentication. The
outcome is reduced to a fixed
vocabulary — `verified`, `invalid_key`, `unreachable`, `not_configured` — so no
provider response body, exception repr or key fragment can reach an
operator-visible string.

Only a check of the **stored** credential is recorded in
`LLM_ADMIN_VERIFY_STATE`. A rejected candidate was never stored, so recording it
would make the settings page describe a configuration the installation is not
running. A `save` that supplies a new key verifies it **before** the transaction
opens and refuses the whole save when it fails, so the installation never runs a
credential nobody proved.

## Settings

| Setting | Default | Description |
|---|---|---|
| `LLM_ADMIN_ENABLED` | `False` | Feature flag — must be True for the assistant to work |
| `LLM_ADMIN_API_KEY` | `None` | Admin credential used only by policy routes declaring `credential: "admin"` |
| `LLM_ADMIN_MODEL` | (unset) | Owner pin on delegated `auto:sonnet`; fixed policies keep legacy pins inert |
| `LLM_ADMIN_MAX_TURNS` | `25` | Max tool-calling turns per request |
| `LLM_ADMIN_MAX_HISTORY` | `50` | Max messages loaded as conversation context. A cut inside an answer leaves out its oldest step or reply, and restores that turn's question if the rest starts with an assistant message |
| `LLM_ADMIN_MAX_PARALLEL_TOOLS` | `4` | Max concurrent threads for parallel tool execution |
| `LLM_ADMIN_SYSTEM_PROMPT` | (built-in) | Override the default system prompt |
| `LLM_ADMIN_PROMPT_CACHE_ENABLED` | `True` | Enable Anthropic prompt caching on assistant LLM calls (see [Prompt Caching](#prompt-caching)) |
| `LLM_ADMIN_APPROVAL_TTL` | `600` | Seconds an operator has to approve a mutating action before it expires. Clamped to 60–3600. See [Approvals](approvals.md). |
| `ASSISTANT_MCP_ENABLED` | `False` | Whether the MCP endpoint accepts remote AI clients. Read on every request, so it takes effect immediately in both directions; catalog-protected from the generic settings API. See [MCP transport](mcp.md). |
| `ASSISTANT_MCP_PATH` | `api/assistant/mcp` | Request path of the MCP endpoint, also the registered OAuth resource path. Deployment file only; changing it needs a restart. |
| `LLM_BROWSE_MAX_LENGTH` | `20000` | Max character length of content returned by `browse_url` and `read_docs` |
| `LLM_BROWSE_TIMEOUT` | `10` | HTTP request timeout in seconds for `browse_url` |
| `LLM_DOCS_BASE_URL` | `https://raw.githubusercontent.com/NativeMojo/django-mojo/refs/heads/main/docs/` | Base URL for fetching framework docs via `read_docs` |
| `FILEMAN_EXPORT_EXPIRES_DAYS` | `14` | Days until assistant `export_data` files expire and are deleted by the cleanup job |

## Built-in Tools

The descriptions below use the built-in chat's approval behavior. Over MCP,
explicit execution consent can run eligible ordinary mutations directly; see
[MCP transport](mcp.md#explicit-delegated-execution).

### Security Domain (`view_security` / `manage_security`)

| Tool | Permission | Mutates | Description |
|---|---|---|---|
| `query_incidents` | `view_security` | No | Filter by status, priority, category, source_ip, hostname, rule_set_id, model_name |
| `query_events` | `view_security` | No | Filter by category, IP, hostname, level, rule_id (OSSEC metadata), incident_id |
| `query_event_counts` | `view_security` | No | Aggregate counts grouped by category or rule_id |
| `query_tickets` | `view_security` | No | Filter tickets by status, priority, category |
| `query_rulesets` | `view_security` | No | Bounded, redacted RuleSet summaries with revision and validation state |
| `query_ip_history` | `view_security` | No | IP reputation, block history, geo info, past incidents |
| `query_blocked_ips` | `view_security` | No | List currently blocked IPs with TTL, reason, block count |
| `query_ipsets` | `view_security` | No | List bulk IP sets (country/datacenter/abuse) — metadata only |
| `get_incident` | `view_security` | No | Full incident details including metadata and event count |
| `get_incident_timeline` | `view_security` | No | Full history/audit trail for an incident |
| `get_incident_events` | `view_security` | No | Events bundled into an incident with full metadata |
| `get_event` | `view_security` | No | Full event details including complete metadata |
| `get_ruleset` | `view_security` | No | One governed or legacy/compatibility aggregate with validation plus stored handler, metadata, and condition detail |
| `update_incident` | `manage_security` | Yes | Change incident status with history note |
| `bulk_update_incidents` | `manage_security` | Yes | Resolve/ignore up to 100 incidents at once |
| `merge_incidents` | `manage_security` | Yes | Merge source incidents into target (moves events, deletes sources) |
| `create_rule` | `manage_security` / `security` | Yes | Create a validated inactive aggregate from typed handlers/rules; preview + approval + deployment-configured freshness |
| `add_rule_condition` | `manage_security` / `security` | Yes | Retired compatibility tool; returns `full_replacement_required` |
| `update_ruleset` | `manage_security` / `security` | Yes | Complete inactive replace, activate, or deactivate against `expected_modified`; preview + approval + deployment-configured freshness |
| `delete_ruleset` | `manage_security` / `security` | Yes | Revision-bound aggregate delete; preview + approval + deployment-configured freshness |
| `delete_rule` | `manage_security` / `security` | Yes | Retired compatibility tool; returns `full_replacement_required` |
| `manage_security_recommendation` | `manage_security` / `security` | Yes | Approve/reject/cancel/reverse a bounded recommendation against its revision and frozen scope; preview + approval + deployment-configured freshness |
| `block_ip` | `manage_security` | Yes | Block an IP fleet-wide with TTL |
| `unblock_ip` | `manage_security` | Yes | Unblock a blocked IP fleet-wide |
| `whitelist_ip` | `manage_security` | Yes | Add IP to whitelist (prevents future auto-blocks, unblocks if blocked) |
| `unwhitelist_ip` | `manage_security` | Yes | Remove IP from whitelist; success requires checked fleet truth |
| `create_ticket` | `manage_security` | Yes | Create a ticket for human review |

The four firewall mutation tools accept success only from their checked
compatible-host result. In particular, `unwhitelist_ip` can persist desired
whitelist removal while returning `ok=false`, the bounded firewall error code,
and `enforcement_status=partial|unknown`; the approval record becomes failed
rather than completed. Later reconciliation establishes fleet state separately.

RuleSet and recommendation mutations declare
`fresh_auth_seconds="configured"`. The approval service resolves
`FRESH_AUTH_WINDOW`/`FRESH_AUTH_ENFORCE` when the card is proposed and again
when it executes. The default window is `0`, so no recent-login gate is added
unless the deployment opts in. With a positive window, stale interactive and
OAuth sessions are refused; a positively validated per-user `UserAPIKey`
bypasses an interactive ceremony that a machine credential cannot perform.
This does not grant group `ApiKey` or group-token credentials global authority.

On execution, these tools pass server-derived credential provenance into the
Admin Security action audit: credential kind and User id, plus the per-user key
id and bounded label for a validated `UserAPIKey`. Tool arguments cannot supply
or override that actor context.

### Jobs Domain (`view_jobs` / `manage_jobs`)

| Tool | Permission | Mutates | Description |
|---|---|---|---|
| `query_jobs` | `view_jobs` | No | Search/filter jobs by status, channel, func, time range |
| `query_job_events` | `view_jobs` | No | Events attached to a specific job |
| `query_job_logs` | `view_jobs` | No | Log lines written by a specific job |
| `get_job_stats` | `view_jobs` | No | Aggregate counts by status and channel |
| `get_queue_health` | `view_jobs` | No | Per-channel queue depth and worker status |
| `list_scheduled_tasks` | `view_jobs` | No | List the user's scheduled tasks |
| `cancel_job` | `manage_jobs` | Yes | Cancel a pending or running job |
| `retry_job` | `manage_jobs` | Yes | Publish a replacement for a failed, canceled, or expired job (original stays terminal) |
| `create_scheduled_task` | `manage_jobs` | Yes | Create a new recurring scheduled task |
| `update_scheduled_task` | `manage_jobs` | Yes | Edit a scheduled task (name, schedule, payload, enabled state) |
| `delete_scheduled_task` | `manage_jobs` | Yes | Delete a scheduled task |
| `run_job` | `manage_jobs` | Yes | Publish a new job by func+payload (fresh run) or by cloning an existing job as a template |
| `run_scheduled_task_now` | `manage_jobs` | Yes | Immediately execute a scheduled task regardless of schedule or enabled state |

`query_job_logs` and `query_job_events` require a string `job_id` and accept an
optional integer `limit` (default and maximum: 50). Both require `view_jobs` and
return an array containing only that job's rows, ordered by row `created`
descending; an empty history returns `[]`.

| Tool | Row keys | Model field mapping |
|---|---|---|
| `query_job_logs` | `id`, `job_id`, `level`, `message`, `created` | `level` is `JobLog.kind`; `message` is the log message or `""`, capped at 500 characters |
| `query_job_events` | `id`, `job_id`, `kind`, `message`, `created` | `kind` is `JobEvent.event`; `message` is the actual `JobEvent.details` value serialized as compact JSON text, capped at 500 characters |

`created` is the row creation timestamp as a string, including for events
(not `JobEvent.at`). Event JSON uses sorted keys and unescaped Unicode.
Truncation can leave incomplete JSON, so treat `message` as display text.

### Users Domain (`view_admin` / `manage_users`)

| Tool | Permission | Mutates | Description |
|---|---|---|---|
| `query_users` | `view_admin` | No | Search/filter users by name, email, status, permission |
| `get_user_detail` | `view_admin` | No | Full user profile, permissions, group memberships |
| `get_user_activity` | `view_admin` | No | Recent security events for a user |
| `query_rate_limits` | `view_admin` | No | Fair, bounded sample of currently active fixed- and sliding-window rate limit entries from Redis |
| `get_permission_summary` | `view_admin` | No | User permissions breakdown (user-level + group-level) |
| `update_user_permission` | `manage_users` | Yes | Add or remove a permission from a user |
| `disable_user` | `manage_users` | Yes | Disable the account through the disable service (`reason="admin"`, the tool's reason as the note): new auth_key, `metadata.protected.disable.*` written, cached invite cleared, websockets dropped. Cannot disable yourself. |
| `enable_user` | `manage_users` | Yes | Re-enable through the disable service: new auth_key (nothing signed before or during the disable works), history entry with the caller as reactivator, cached invite cleared. |
| `force_logout` | `manage_users` | Yes | Rotate auth_key to invalidate all sessions (account stays active) |

`query_rate_limits` returns at most 50 entries and shares its bounded Redis
inspection work fairly between fixed-window (`rl:*`) and sliding-window
(`srl:*`) keys. On Redis Cluster it scans each primary explicitly and allocates
the same global command budget across family/primary lanes; it never uses
cluster SCAN's all-primary fanout. Its `truncated` boolean is `true` when the
result, inspected-key, or SCAN-call limit stopped the query before Redis was
proven exhausted; callers must not treat a truncated response as a complete
inventory.

### Groups Domain (`view_groups`)

| Tool | Permission | Mutates |
|---|---|---|
| `query_groups` | `view_groups` | No |
| `get_group_detail` | `view_groups` | No |
| `get_group_members` | `view_groups` | No |
| `get_group_activity` | `view_groups` | No |

`get_group_detail({"group_id": 3})` requires an integer `group_id` and returns
`id`, `name`, `kind`, `is_active`, `parent_id`, `member_count`,
`children_count`, `metadata`, `created`, and `modified`. Counts include all
direct memberships and direct children, including inactive rows; grandchildren
are excluded. `metadata` includes only `timezone`, `short_name`, `description`,
`website`, and `industry` when present. An empty group has zero counts.

`get_group_members({"group_id": 3, "limit": 5})` requires an integer
`group_id`; optional integer `limit` defaults to 50 and is capped at 50. It
returns only that group's direct membership rows, including inactive
memberships, newest `created` first, or `[]` when none exist. Each row contains
`id`, `user_id`, `username`, `display_name`, `is_active`, `permissions`, and
`created` (the membership creation timestamp as a string). `is_active` describes
the User, while `permissions` is `GroupMember.permissions`, the membership's
role data. User account permissions, metadata, and sign-in settings are omitted.
Both readers require `view_groups`.

### Metrics Domain (`view_metrics` / `write_metrics` / `view_admin` / `view_security`)

Full reference: [metrics_tools.md](metrics_tools.md).

| Tool | Permission | Mutates | Purpose |
|---|---|---|---|
| `list_metric_accounts` | `view_metrics` | No | Discover every account the user can view (unions configured + data-inferred) |
| `list_metric_categories` | `view_metrics` | No | Categories on a given account |
| `list_metric_slugs` | `view_metrics` | No | Time-series slugs on an account; supports category and prefix filters |
| `list_metric_gauges` | `view_metrics` | No | Gauge (non-time-series) slug names on an account |
| `describe_metric_slug` | `view_metrics` | No | Grep the codebase for `metrics.record()` call sites matching a slug |
| `resolve_group_account` | `view_metrics` | No | Turn a group name/id into the matching `group-<id>` account string |
| `fetch_metrics` | `view_metrics` | No | Time-series fetch; auto-granularity and retention notes |
| `fetch_metric_values` | `view_metrics` | No | Point-in-time snapshot across many slugs |
| `fetch_metrics_by_category` | `view_metrics` | No | Fetch every slug in a category at once, capped for token budget |
| `get_metric_gauge` | `view_metrics` | No | Read one or more gauge values |
| `set_metric_gauge` | `write_metrics` | Yes | Write a gauge (maintenance_mode, feature flags). Mutates — confirm first. |
| `get_system_health` | `view_admin` | No | Cross-domain roll-up: active users, jobs, incidents, events |
| `get_incident_trends` | `view_security` | No | Incident/event trends over 1h/6h/24h/7d |

Every read tool calls `mojo.apps.metrics.rest.helpers.check_view_permissions(request, account)`; the write tool calls `check_write_permissions`. This matches the REST layer exactly: per-account gating for `public`, `global`, `group-<id>`, `user-<id>`, and custom accounts. Denials return `{"error": ...}` and fire a level-5 security event.

### Cloud Domain (`manage_aws` / `manage_platform` / platform read grants)

Full reference: [cloud_tools.md](cloud_tools.md).

Twenty on-demand tools that mirror the built-in Admin's cloud and fleet
surfaces. Thirteen reads (platform health, platform sections, advanced
inventory, framework status, fleet capacity, capacity operation status, managed
upgrades, upgrade status, System Setup readiness and operation progress,
recorded version drift, CloudWatch resources and metrics) and seven mutating
tools (deploy retry/verify/converge, framework update, managed engine upgrade,
single capacity change, capacity plan+apply).

Every tool declares the gates its Admin twin declares — `fresh_auth_seconds=600`
on all seven mutations, `requires_managed_infrastructure` exactly where the twin
calls `infrastructure.refuse()`, and `requires_superuser` on the two capacity
tools. System Setup **repair** is deliberately absent: every setup mutation is
bound to the originating browser Origin.

### AI Policy Domain (`admin` + active superuser)

| Tool | Mutates | What it does |
|------|---------|--------------|
| `get_llm_policy_change` | No | Whether the deployed `LLM_SAFETY_POLICY` is active, and what activating it would change: a one-line `tldr` and a `changes` list |
| `activate_llm_policy` | Yes | Activates the deployed policy (`llm_safety.activate_with_summary`) and returns the same `tldr` and `changes`; the agent must relay the `tldr` to the owner |

Both re-check an active literal superuser at call time. The activation has no
fresh-auth or preview gate, so an MCP execution grant runs it directly; a
proposal-only grant makes an approval card whose sentence is the TL;DR. (The
in-app chat cannot reach it while a change is pending: its own model calls
refuse `policy_mixed` then.) The required `hash` argument binds the call to
the deployed policy. The
summary compares the deployed policy with `LLM_SAFETY_POLICY_ACTIVATED`, the
policy recorded at the previous activation; the first activation after this
record existed lists the whole policy instead. See
[LLM safety → Policy agreement and rollout](../security/llm_safety.md#policy-agreement-and-rollout).

### Web Domain (`view_admin`)

| Tool | Permission | Mutates | Description |
|---|---|---|---|
| `browse_url` | `view_admin` | No | Fetch a web page and return clean readable text. Supports an optional CSS selector to narrow content to a specific element. Only `http`/`https` URLs are allowed; private/internal IPs are blocked (SSRF protection, via `mojo.helpers.safe_fetch`). Content is truncated to `LLM_BROWSE_MAX_LENGTH` chars. |

### Docs Domain (`view_admin`)

| Tool | Permission | Mutates | Description |
|---|---|---|---|
| `read_docs` | `view_admin` | No | Fetch django-mojo framework documentation by path or topic keyword search. Use `path` for a specific doc (e.g. `django_developer/account/push.md`) or `topic` for keyword search (e.g. `push notifications`, `rate limiting`). Returns raw markdown content. Falls back to the index when no topic match is found. |

### Docit Domain (`all`)

| Tool | Permission | Mutates | Description |
|---|---|---|---|
| `search_docs` | `all` | No | Search the documentation knowledge base (docit books and pages). Returns ranked excerpts with page and book references. Use `book` to scope the search to one book by id or slug. |

`permission: "all"` is satisfied by any authenticated user (see `mojo.apps.account.models.User.has_permission`) — it gates only whether the **tool itself** is offered, not what it returns. `search_docs` calls the same `search_any()` dispatch as `GET/POST /api/docit/search`, passing `visible_groups(user=user)` — so results are confined to the asking user's own tenants exactly as the REST endpoint's are, even though the tool is visible to everyone: hybrid pgvector + full-text search when `mojo.apps.docit_kb` is installed, page-level full-text fallback otherwise. See [docit/README.md](../docit/README.md#permissions-and-tenant-scoping) and [docit/knowledge.md](../docit/knowledge.md).

### Models Domain (`view_admin`)

| Tool | Permission | Mutates | Description |
|---|---|---|---|
| `describe_model` | `view_admin` | No | Describe a MojoModel's fields, the shape its rows are returned in (`serialization`), permissions, and search fields. Use this to discover what data is available before querying. Requires `app_name` and `model_name`. `fields` lists only what may be asked by: a field the [input rule](#what-a-caller-may-ask-by-sensitive_fields) refuses — a sensitive name, a field the model declares in `SENSITIVE_FIELDS`, a JSON column — is left out. Only works on MojoModels with a `RestMeta` definition and without `NO_REST = True`. |
| `query_model` | `view_admin` | No | Query any MojoModel and return results inline as JSON. Best for small result sets (detail lookups, spot-checking). Respects `RestMeta` permissions and owner/group filtering. Max 200 rows. For exports use `export_data`; for counts/sums use `aggregate_model`. |
| `aggregate_model` | `view_admin` | No | Run aggregate queries (count, sum, avg, min, max, count_distinct) on any MojoModel, with optional `group_by`. Use for summaries — never pull rows just to count or sum them. |
| `export_data` | `view_admin` | Yes | Export query results to a CSV file in file storage (S3). Data is written directly to a `fileman.File` record — not returned inline. Returns a download URL. Use for any export request, especially large result sets. |
| `delete_model_instance` | `view_admin` | Yes | Delete a single model instance by primary key. The model must have `CAN_DELETE = True` in its `RestMeta`, and the user must pass the model's full delete permission chain (`DELETE_PERMS` → `SAVE_PERMS` → `VIEW_PERMS`), including owner and group checks — identical to the REST layer's `on_rest_handle_delete`. Calls `on_rest_pre_delete()` and deletes inside `transaction.atomic()`. Reports a security event on permission denial. Writes `assistant:model:deleted` audit log on success. |
| `save_model_instance` | `view_admin` | Yes | Create or update a single MojoModel instance. Pass `pk` to update an existing row; omit `pk` to create a new one. Creates require `CAN_CREATE=True` plus the `CREATE_PERMS`/`SAVE_PERMS`/`VIEW_PERMS` chain. Updates require `SAVE_PERMS`/`VIEW_PERMS` on the target instance. FK fields can be set by pk in `data`. Runs via `on_rest_save()`. Writes `assistant:model:created` or `assistant:model:updated` audit log on success, `assistant:model:save_failed` on exception. |

`query_model` parameters:

| Parameter | Type | Default | Description |
|---|---|---|---|
| `app_name` | string | required | Django app label (e.g. `account`, `incident`, `jobs`) |
| `model_name` | string | required | Model class name (e.g. `User`, `Incident`, `Job`) |
| `filters` | object | `{}` | ORM filter dict (e.g. `{"status": "active", "created__gte": "2026-01-01"}`) |
| `search` | string | — | Free-text search using the model's `SEARCH_FIELDS` |
| `ordering` | string | `-pk` | Order by field, prefix with `-` for descending (e.g. `-created`). A forward FK orders by its own column (`group` → `group_id`); a reverse or many-to-many relation is refused. |
| `limit` | integer | `50` | Max results to return (max 200) |
| `count_only` | boolean | `false` | If true, return only the total count with no row data |

`aggregate_model` parameters:

| Parameter | Type | Default | Description |
|---|---|---|---|
| `app_name` | string | required | Django app label |
| `model_name` | string | required | Model class name |
| `aggregations` | array | required | List of `{field, func, alias?}` objects. `func` is one of `count`, `sum`, `avg`, `min`, `max`, `count_distinct`. `alias` defaults to `{func}_{field}`. Use `id` as the field for row counts. A forward FK aggregates its own column; a reverse or many-to-many relation follows the REST list-walk rule (#8680): it is allowed when the caller could list the related model in full, when the model declares that exact path in `RestMeta.FILTER_RELATED`, or when it is the model's own `RestMeta.GROUP_FIELD` path, and refused with an error otherwise. |
| `filters` | object | `{}` | ORM filter dict |
| `group_by` | array | — | Fields to group by (e.g. `["status"]` or `["status", "category"]`). Forward FK fields are accepted by either the relation name or the column name and resolve to the column attname (e.g. `"group"` → `"group_id"`); the resolved column is the key used in result rows. Reverse relations and many-to-many fields are rejected. |
| `having` | object | — | Post-aggregation filter applied after `group_by` + `annotate` (SQL HAVING semantics). Keys must reference an aggregation alias and may use scalar lookup suffixes (`gte`, `gt`, `lte`, `lt`, `exact`, `in`, `isnull`, `range`). Requires `group_by`. Example: `{"total__gte": 2}`. |
| `ordering` | string | — | Order grouped results. Must reference a `group_by` column or an aggregation alias (e.g. `-total` or `group_id`). Relational ordering is not supported. |
| `limit` | integer | `50` | Max grouped rows to return (max 200) |

`export_data` parameters:

| Parameter | Type | Default | Description |
|---|---|---|---|
| `app_name` | string | required | Django app label |
| `model_name` | string | required | Model class name |
| `filters` | object | `{}` | ORM filter dict |
| `search` | string | — | Free-text search using the model's `SEARCH_FIELDS` |
| `ordering` | string | `-pk` | Order by field; relations as in `query_model` |
| `limit` | integer | `5000` | Max rows to export (max 50000) |
| `fields` | array | — | Columns to keep, in this order. Each must be one of `describe_model`'s `serialization.fields`: it narrows the export and can never add a column. An empty list, a duplicate, or a name outside that set is refused before any file is created. |

`export_data` requires `fileman` to be installed and a `FileManager` configured for the user/group. Files are stored with `metadata.expires_at` set to `FILEMAN_EXPORT_EXPIRES_DAYS` days from creation (default 14). If `mojo.apps.shortlink` is installed, the returned URL is a shortlink. The assistant should present the URL using a `file` block (see structured block types in the system prompt).

#### The assistant's serialization graph (`ai`, else `default`)

The assistant never chooses a graph, and neither does the person talking to it.
Every generic path that turns a model row into data for the LLM — `query_model`,
`export_data`, the generic context builder, and a tool result that happens to
contain a model instance or queryset — serializes through **one** graph the
server selects:

1. `RestMeta.GRAPHS["ai"]` when the model declares it;
2. otherwise `RestMeta.GRAPHS["default"]`.

```python
class RestMeta:
    GRAPHS = {
        "default": {"fields": ["id", "name", "status", "created"]},
        "detail": {"fields": ["id", "name", "status", "notes", "metadata", "created"]},
        # What the assistant reads. Omit it and the assistant reads `default`.
        "ai": {"fields": ["id", "name", "status"]},
    }
```

Rules, all fail-closed:

- **No tool accepts a `graph`.** `describe_model`, `query_model`,
  `aggregate_model` and `export_data` do not advertise one, and a call that
  sends a `graph` key anyway is refused with an error — it is neither ignored
  nor honored.
- **A wider graph is unreachable.** A `detail`, `full` or special-purpose graph
  cannot be reached through the assistant, whether or not its author added a
  `GRAPH_PERMISSIONS` entry for it. A graph added to a model later is closed to
  the assistant by default.
- **The selected entry must be a mapping.** A present-but-malformed `ai`
  (`None`, a string, a list) is an error, not a reason to fall back to
  `default`. A model with no `default` and no `ai` — including a model that
  declares no `GRAPHS` at all — cannot be read row-by-row by the assistant. An
  explicit `{}` is valid and means the framework's all-fields graph.
- **`GRAPH_PERMISSIONS` still applies**, to the selected name. A model that
  gates `ai` or `default` has that gate checked against the caller before any
  row is serialized. See [Core → Graphs](../core/graphs.md#per-graph-permissions-graph_permissions).
- **`describe_model` reports it**: `"serialization": {"graph": "ai" | "default",
  "fields": [...]}`. `fields` is the ordered list of keys a row will carry —
  the graph's fields after `exclude` and `NO_SHOW_FIELDS`, then `extra`
  aliases, then nested-graph keys. Other graph names are not listed.
- **`export_data` writes those keys as its columns.** Each row is serialized
  through the selected graph first and the resulting dictionaries are written to
  CSV, so excludes, extras and nested graphs are already applied. A nested graph
  fills one column under its key. A key is read exactly as the graph names it:
  an `extra` alias such as `owner.label` is one column, not a path. `fields`
  only narrows.
- **`count_only` and `aggregate_model` do not serialize rows** and work on a
  model regardless of its graphs.

> **`ai` is a selection convention, not a private graph.** An ordinary REST
> caller who holds the model's `VIEW_PERMS` can still request `?graph=ai`. Do
> not put anything on `ai` that those callers may not read. To restrict who may
> read it, add a `GRAPH_PERMISSIONS["ai"]` entry — the assistant honors it too.

The selection lives in `mojo.apps.assistant.services.model_serialization`
(`select_graph`, `resolve_graph`, `output_fields`, `serialize_instance`,
`serialize_queryset`). The serializers take an optional `graph_override`
argument. It exists for **server code only** — the case where an instance
permission hook downgrades a caller to a narrower graph — and no model tool
passes it; nothing in a tool's parameters can reach it. Never fill it from
caller input.

A tool handler that returns a model instance or a queryset in its result is
serialized the same way. A `.values()` / `.values_list()` queryset is withheld
(a one-line marker replaces it) because its raw column rows never pass through a
graph; return model instances, or build the dictionaries yourself.

#### What a caller may ask by (`SENSITIVE_FIELDS`)

The graph above decides what a row **shows**. A second, separate rule decides
what a caller may **ask by**: the paths in `filters`, `ordering`, an
aggregation's `field`, `group_by`, the names in `export_data`'s `fields`, and
the fields a `search` is matched against.
Without it a column the graph never shows could still be read one comparison at
a time — `filters={"edata__startswith": "A"}` with `count_only`, repeated over
an alphabet — or outright with `min`/`max`.

A path is refused when any of these holds:

- a segment contains `password`, `auth_key`, `onetime_code`, `secret` or
  `token` (the name heuristic, unchanged);
- a segment names a field in the `RestMeta.SENSITIVE_FIELDS` of the model that
  segment lands on. Relations are followed, forward and reverse, so
  `vault_data__edata` is judged by `VaultData`'s declaration from whichever
  model the query starts on;
- a segment is `mojo_secrets`, on any model, declared or not;
- a segment is a JSON column. A JSON lookup takes any key the caller invents,
  so a JSON column cannot be filtered, ordered, grouped or aggregated on
  through the assistant.

```python
class RestMeta:
    # Not filterable, sortable, groupable or aggregatable through the
    # assistant (or through REST list filters), on this model or through a
    # relation to it.
    SENSITIVE_FIELDS = ["ekey", "edata"]
```

Details that matter when you declare one:

- **A foreign key is refused under both spellings.** Declaring `"user"` also
  refuses `user_id`, and the reverse.
- **This rule does not edit a graph.** If you put a sensitive field in the
  model's `ai` graph, rows and exports carry it: the graph is yours.
  `serialization.fields` in `describe_model` is not filtered either. Keep
  secrets out of `ai` and `default`.
- **Export `fields` are output names, not lookups.** A name the model declares
  sensitive (or one the name heuristic matches) cannot be singled out with
  `fields`, even where the graph shows it. The JSON rule does not apply there:
  an export may be narrowed to a JSON column the graph returns.
- **Aggregation aliases and `having` keys are output names** and are not
  checked against the model. An alias is still subject to the name heuristic
  when it is used in `ordering`.
- **`search` is a comparison too.** `query_model` and `export_data` hand
  `search` to the model's `on_rest_list_search`, which matches the text against
  `SEARCH_FIELDS` (every text column when none are declared) after dropping
  what the shared helper calls sensitive. If a field is left in that list that
  this rule refuses — in practice a foreign key declared as `"user_id"` with
  `"user__username"` in `SEARCH_FIELDS` — the tools refuse **every** search on
  that model, plain or `field:value`, and file one event naming the field. The
  search text is never recorded. The fix is in the model: declare the relation
  by its own name, or take the path out of `SEARCH_FIELDS`. A `field:value`
  term naming a field that is not a search field compares nothing, as on REST.
- **`describe_model` follows the same rule passively.** Its `fields` list
  leaves out what would be refused, `search_fields` lists only what a search
  compares against (empty when searches on the model are refused), and it
  reports nothing.
- **Every refused call files one event**: category `assistant_sensitive_field`,
  level 7, naming the model, the path and the surface (`filter`, `ordering`,
  `aggregation`, `group_by`, `export field`, `search`). It never carries the
  value the caller tried — that value is the guess being tested.

The rule is `_is_sensitive_input` in
`mojo/apps/assistant/services/tools/models.py`. It delegates the relation walk
to `mojo.models.rest.is_sensitive_filter_path`; do not write a second walker.

#### `DENY_AI_*` RestMeta flags

Every tool in the Models Domain honors per-model opt-out flags on `RestMeta`: `DENY_AI_VIEW` (context attachment/describe/query/aggregate/export), `DENY_AI_CREATE`, `DENY_AI_UPDATE`, `DENY_AI_DELETE`, plus `DENY_AI` as a shorthand for all four. `POST /api/assistant/context` applies the same view gate before object lookup, serialization, or conversation creation. All flags default `False`.

The AI gate runs **before** the REST permission check, so denied requests return a distinct error — `"<app>.<Model> is not available to the assistant"` — to signal that the block is policy, not permission. Denials emit a level-4 `assistant_ai_denied` incident event for operator visibility. REST continues to work unchanged for humans — only the assistant tools honor the flags. See [docs/django_developer/rest/permissions.md](../rest/permissions.md#assistant-access-flags) for details.

`save_model_instance` parameters:

| Parameter | Type | Default | Description |
|---|---|---|---|
| `app_name` | string | required | Django app label |
| `model_name` | string | required | Model class name |
| `pk` | integer | — | Primary key of an existing instance to update. Omit to create. |
| `data` | object | required | Dict of field names to values. FK fields accept the related instance's pk. |

The tool delegates to `instance.on_rest_save(request, data)` so all model-level save hooks, validators, and `POST_SAVE_ACTIONS` fire exactly as they would through the REST API. The `action_response` from `POST_SAVE_ACTIONS` is included in the return dict when present. Setting `CAN_CREATE = False` in `RestMeta` blocks creates; setting `CAN_UPDATE = False` blocks updates to existing instances.

All five tools enforce the same permission and owner/group scoping as the REST layer via `rest_check_permission` and `_apply_owner_group_filter`. The tools take no group, so `query_model`, `aggregate_model` and `export_data` refuse a model whose lists require a group (`RestMeta.LIST_REQUIRES_GROUP` or the `REST_LIST_REQUIRES_GROUP` setting) with an error and no rows, unless the caller is a platform caller (superuser or a global view grant) — never the cross-group union. Attempts to filter, order, group, aggregate, search or narrow an export by a sensitive path are refused and reported as security events — see [What a caller may ask by](#what-a-caller-may-ask-by-sensitive_fields).

#### `add_context` — Clickable model references

`add_context` is a core tool that lets the LLM attach validated clickable model references to its response. When the LLM mentions specific records (users, jobs, incidents, rulesets, etc.) it can call `add_context` to give admins a direct link to each record instead of having to search for it.

| Attribute | Value |
|---|---|
| Name | `add_context` |
| Domain | `models` |
| Permission | `view_admin` |
| Core | Yes (always sent) |
| Mutates | No |

**Input schema:**

```python
{
    "type": "object",
    "properties": {
        "references": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "app_name":   {"type": "string"},   # Django app label, e.g. "incident"
                    "model_name": {"type": "string"},   # Model class name, e.g. "RuleSet"
                    "pk":         {"type": "integer"},  # Primary key of the instance
                    "label":      {"type": "string"},   # Display label, e.g. "SSH brute force blocker"
                },
                "required": ["app_name", "model_name", "pk"],
            },
        },
    },
    "required": ["references"],
}
```

**Validation pipeline** (per reference, silent filter on failure):

1. `app_name`, `model_name`, and `pk` must be present and non-empty
2. `_resolve_model(app_name, model_name)` must succeed (model exists, has RestMeta, no `NO_REST`)
3. `_check_ai_access(model, "view", user)` must pass (honors `DENY_AI_VIEW` / `DENY_AI` flags)
4. `model.objects.filter(pk=pk).exists()` must return True

Invalid references are silently dropped. The tool never errors — if all references fail validation it returns `{"references": []}` and no block is injected.

Maximum 20 references per call. Multiple `add_context` calls in one agent turn are merged into a single `context` block.

**Agent loop behavior:**

- After each tool turn, `_extract_context_refs()` collects validated refs from any `add_context` results
- Refs are accumulated across all turns in `context_refs`
- Before saving the final assistant `Message`, if `context_refs` is non-empty, the agent appends `{"type": "context", "references": context_refs}` to the `blocks` list
- The context block is stored on the `Message.blocks` field alongside any other structured blocks

**System prompt guidance (built in):**

```
When you reference specific records in your responses (users, jobs, incidents, rulesets, etc.),
use add_context to attach clickable links. This lets admins click through directly instead of
having to search for the record you're discussing. Call add_context alongside your final
response — invalid references are silently filtered.
```

### Logs Domain (`view_logs`)

| Tool | Permission | Mutates | Description |
|---|---|---|---|
| `query_logs` | `view_logs` | No | Query the `logit.Log` audit trail. Every HTTP request/response, model change, API error, and custom event is recorded here. Filter by time range, level, kind, model_name, model_id, uid, IP, path, method, or free-text search. |

`query_logs` parameters:

| Parameter | Type | Default | Description |
|---|---|---|---|
| `minutes` | integer | `60` | Look back N minutes (max 10080 = 7 days) |
| `level` | string | — | Filter by log level: `info`, `warn`, `error`, `debug` |
| `kind` | string | — | Filter by log kind (e.g. `request`, `response`, `api_error`, `model:created`, `model:changed`) |
| `model_name` | string | — | Filter by target model (e.g. `account.User`, `incident.Incident`) |
| `model_id` | integer | — | Filter by target model instance ID |
| `uid` | integer | — | Filter by user ID who triggered the event |
| `ip` | string | — | Filter by client IP address |
| `path` | string | — | Filter by request path (substring match) |
| `method` | string | — | Filter by HTTP method (GET, POST, etc.) |
| `search` | string | — | Free-text search in log content |
| `limit` | integer | `50` | Max results to return (max 200) |
| `count_only` | boolean | `false` | If true, return only the count with no row data |
| `verbose` | boolean | `false` | If true, include full log content, payload, and user_agent |

By default, log content is truncated at 500 characters. Pass `verbose: true` to get the full `log`, `payload`, and `user_agent` fields.

### Files Domain (`view_fileman`)

| Tool | Permission | Mutates | Description |
|---|---|---|---|
| `query_files` | `view_fileman` | No | List/search uploaded files by category, content type, filename, or group |
| `get_file` | `view_fileman` | No | Detailed metadata for a single file |
| `analyze_image` | `view_fileman` | No | Send an image file to Claude vision for analysis (content description, OCR, error messages, etc.) |

### Discovery Domain (`view_admin`)

| Tool | Permission | Core | Description |
|---|---|---|---|
| `load_tools` | `view_admin` | Yes | List available domains or load domain tools for this conversation |
| `list_tools` | `view_admin` | No | Full listing of all tools grouped by domain. Loaded via `load_tools(domain="discovery")` |

The domain-specific discovery tools have been moved to their parent domains so they load together with the tools they support:

| Tool | Domain | Permission |
|---|---|---|
| `list_metric_categories` | `metrics` | `view_metrics` |
| `list_metric_slugs` | `metrics` | `view_metrics` |
| `list_job_channels` | `jobs` | `view_jobs` |
| `list_event_categories` | `security` | `view_security` |
| `list_permissions` | `users` | `view_admin` |

`load_tools` (core) is the primary entry point. The LLM calls it to discover what's available and activate domain tools before using them.

### Planning Domain (`view_admin`)

| Tool | Permission | Core | Mutates | Description |
|---|---|---|---|---|
| `create_plan` | `view_admin` | Yes | No | Create a multi-step execution plan shown to the user as a progress tracker |
| `update_plan` | `view_admin` | Yes | No | Update the status of a plan step (`pending`, `in_progress`, `done`, `skipped`) |

Both planning tools are **meta-tools** — they have side effects managed by the agent loop rather than by their handlers. The handler validates input and returns a result dict; the agent loop applies the actual side effect (storing the plan, publishing WS events).

`create_plan` parameters:

| Parameter | Type | Required | Description |
|---|---|---|---|
| `title` | string | Yes | Short plan title shown to the user (e.g. `"Security Audit (24h)"`) |
| `steps` | array | Yes | List of step objects |

Each step object:

| Field | Type | Required | Description |
|---|---|---|---|
| `description` | string | Yes | What this step does |
| `parallel` | boolean | No | If true, run concurrently with other parallel steps. Default false. |
| `tool` | string | No | Tool name to execute. Required when `parallel=true` for auto-execution. |
| `tool_input` | object | No | Input params for the tool. Only used when `tool` is specified. |

`update_plan` parameters:

| Parameter | Type | Required | Description |
|---|---|---|---|
| `step_id` | integer | Yes | Step ID (1-indexed, assigned by `create_plan`) |
| `status` | string | Yes | One of: `pending`, `in_progress`, `done`, `skipped` |
| `summary` | string | No | Brief summary of what was found/done. Include when marking `done`. |

### Memory Domain (`assistant`)

| Tool | Permission | Mutates | Description |
|---|---|---|---|
| `read_memory` | `assistant` | No | Read stored memory entries grouped by tier. The system prompt already injects memories, but this tool lets the LLM check raw keys before updating or deleting. |
| `write_memory` | `assistant` | Yes | Store or update a memory entry. Requires `tier`, `key`, `value`. Enforces key format, size limits, and secret detection. The `global` tier requires `view_admin` (or superuser). **Owner-state:** a `user`-tier write runs immediately; `global` and `group` produce an approval card. |
| `delete_memory` | `assistant` | Yes | Delete a memory entry by tier and key. The `global` tier requires `view_admin` (or superuser). **Owner-state:** a `user`-tier delete runs immediately; `global` and `group` produce an approval card. |

### Skills Domain (`assistant`)

All five tools are `core=True` — always available without calling `load_tools`.

| Tool | Permission | Core | Mutates | Description |
|---|---|---|---|---|
| `find_skill` | `assistant` | Yes | No | Search for a skill by keywords. Returns matching skills with full step definitions for replay. |
| `save_skill` | `assistant` | Yes | Yes | Create or update a skill with name, description, trigger phrases, and ordered steps. Upserts on name within the same scope. **Owner-state:** a `user`-tier save runs immediately; `global` and `group` produce an approval card. |
| `list_skills` | `assistant` | Yes | No | List all accessible skills grouped by tier. Returns summaries (no step details). |
| `update_skill` | `assistant` | Yes | Yes | Partial update of a skill by ID. **Owner-state:** your own user-tier skill is changed immediately; any other skill produces an approval card. |
| `delete_skill` | `assistant` | Yes | Yes | Delete a skill by ID. Owner or admin only. **Owner-state:** your own user-tier skill is deleted immediately; any other skill produces an approval card. |

See [skills.md](skills.md) for the full model reference, service API, step format, and settings.

### WebApp Domain (`view_admin` + group WebApp authority)

Loaded on demand with `load_tools(domain="webapp")`. 26 tools — 12 reads, 14
mutating — each a thin wrapper over the service the matching Admin endpoint
already calls. The registry gate is `view_admin` because WebApp authority is
group-scoped and `user.has_permission()` reads global grants only; every tool
also declares `authorize=`, so the domain is listed only for operators who
manage apps somewhere, and the exact per-group check runs in `preview` and
again in the handler.

| Tool | Mutates | Fresh auth | Description |
|---|---|---|---|
| `list_webapp_groups` | No | — | Workspaces where this operator can create and manage apps. |
| `get_webapp_setup_options` | No | — | Server-owned setup choices: buckets, environments, destination, apps domain. |
| `precheck_new_webapp_address` | No | — | Verdict for a typed address before any app exists. Purchase options stripped. |
| `list_webapps` | No | — | Apps the caller may list, with address, certificate, version, last deploy, fleet summary. |
| `get_webapp` | No | — | One app's full summary. Secret-free; the deploy key is `{linked, active}`. |
| `get_webapp_serving` | No | — | Address, certificate, shape, routes, every address. Pools/upstreams `null` for a viewer. |
| `preview_webapp_alias` | No | — | What adding an address would do. Carries the WRITE authority, as its twin does. |
| `check_webapp_health` | No | — | Live HTTPS probe. Never a raw probe exception. |
| `get_webapp_deploy_history` | No | — | Recent versions and deployments. Fleet targets stay out. |
| `get_webapp_deployment` | No | — | Node counts for everyone; per-node detail and 5 truncated errors for a writer; runner ids for nobody. |
| `get_webapp_deploy_setup` | No | — | Safe key status plus the GitHub Actions workflow file. Never mints or reveals a key. |
| `get_webapp_setup_status` | No | — | A setup's step, revision, evidence and activity. Readable across surfaces. |
| `start_webapp_setup` | Yes | — | Create an app and open its guided setup in an existing workspace. |
| `answer_webapp_setup_step` | Yes | 600 | Answer the current step. Binds the numeric revision, the cursor and a choice hash. |
| `cancel_webapp_setup` | Yes | 600 | Stop a setup; anything already created is kept. |
| `attach_webapp_address` | Yes | 600 | Add one more address. Re-enterable, one provider write at most. |
| `detach_webapp_address` | Yes | 600 | Remove one EXTRA address. |
| `take_webapp_offline` | Yes | 600 | Stop serving every address. The app and its versions are kept. |
| `set_webapp_serving` | Yes | 600 | Change node pool or single-page fallback, on every address. |
| `switch_webapp_certificate` | Yes | 600 | Switch onto an active certificate that really covers the address. |
| `request_webapp_certificate` | Yes | 600 | Request a certificate for this address alone. Requesting only. |
| `add_webapp_route` / `remove_webapp_route` | Yes | 600 | Send one path elsewhere, or stop. Managed auth paths refused. |
| `rollback_webapp` | Yes | 600 | Roll back to an earlier verified version. |
| `revoke_webapp_deploy_key` | Yes | 300 | Turn the deploy key off. Never reads or returns a key. |
| `delete_webapp` | Yes | 600 | Permanent delete. Escalated: the REST delete carries no step-up. |

Minting or rotating a deploy key, buying a domain, and uploading a build are
**excluded by design** and are handoffs — see
[webapp_tools.md](webapp_tools.md) for why, plus the `ASSISTANT_ORIGIN` seam
that keeps a chat setup and a portal setup from ever crossing.

## Incident Event Reporting

The assistant reports security-relevant actions and errors to the incident system via `incident.report_event()`. Events flow through the rule engine for automated response (blocking, ticketing, notifications).

### Event Categories

| Category | Level | Trigger |
|---|---|---|
| `assistant:permission_denied` | 5 | User's tool call blocked by permission gate |
| `assistant:permission_denied` | 6 | LLM requested a tool not in the registry |
| `assistant:approval:proposed` | 4 | A mutating tool call created a pending action |
| `assistant:approval:approved` | 5 | Operator approved; the action was consumed and execution started |
| `assistant:approval:canceled` | 4 | Operator declined |
| `assistant:approval:denied` | 6 | A resolution was refused (suppressed + budgeted — see [Approvals](approvals.md)) |
| `assistant:approval:failed` | 6 | An approved handler raised or returned an error |
| `assistant:tool:<name>` | 5 | Successful mutating tool execution, from approval resolution or direct owner-state/delegated dispatch. Delegated evidence identifies the user, client, grant and conversation. |
| `assistant:execution:<name>` | 5 | Unsuppressed delegated attempt before dispatch; server-owned invocation id and redacted argument fingerprint correlate the outcome |
| `assistant:execution_failed:<name>` | 5 / 6 | Unsuppressed delegated returned error / exception; effects may be partial, so reconcile before retrying |
| `assistant_sensitive_field` | 7 | A model tool refused a filter, ordering, aggregation, `group_by`, export field or search on a sensitive path. One event per refused call; the attempted value is never recorded. |
| `assistant:error` | 6 | Tool handler raised an unhandled exception |
| `assistant:error` | 7 | Agent loop crashed |
| `assistant:error` | 5 | Max tool turns exhausted |
| `assistant:error:api` | 7 | LLM API auth failure or model not found |
| `assistant:error:api` | 5 | LLM API rate limit hit |
| `assistant:error:serialize` | 7 | Tool result could not be serialized to JSON (datetime/Decimal/UUID/Model fallback failed) |
| `assistant:error:parallel` | 6 | A parallel tool call or plan step raised an exception |
| `assistant:error:unhandled` | 8 | Catch-all agent-loop exception not covered by a more specific category |

### Design

- **Permission denied = always an event.** These are security signals for probing/brute-force detection.
- **Mutating tools = event on success only.** No success event when the tool returns an error dict; an approval-path failure files `assistant:approval:failed`.
- **Approval lifecycle = evidence at every point.** Proposal, approval, cancel, denial and failure all file bounded events carrying actor, tool, conversation and a secret-free argument fingerprint — never argument values.
- **Read-only tools = no events.** Too high volume, low signal.
- **Events supplement, not replace, file logging.** Existing `logger` calls remain for debug.
- **`_report_event()` never raises** — wrapped in try/except to avoid breaking the assistant if the incident system is down.

### Audit Trail (`logit.Log`)

The model mutation tools (`save_model_instance`, `delete_model_instance`) write per-row audit entries to `logit.Log` via `_audit_user_log()` in addition to the incident events above. These entries are queryable with the `query_logs` assistant tool (filter by `kind`).

| `kind` | When written |
|---|---|
| `assistant:model:created` | `save_model_instance` — new row created successfully |
| `assistant:model:updated` | `save_model_instance` — existing row updated successfully |
| `assistant:model:deleted` | `delete_model_instance` — row deleted successfully |
| `assistant:model:save_failed` | `save_model_instance` — `on_rest_save()` raised an exception |
| `assistant:approval:<state>` | Every approval lifecycle point, against `assistant.PendingAction` |

**What is recorded:**

- The `logit.Log` message includes the action, model label (`app.Model`), `pk`, and changed field **names** (never values).
- The `payload` JSON carries `conversation_id` (when available) so the audit trail ties back to the specific assistant turn.
- Sensitive field names (`password`, `auth_key`, etc.) are not filtered from the field name list — the field names themselves are considered safe metadata; only values are withheld.
- Entries are written against the target model (`model_name`, `model_id`) so they surface when querying logs for that model.

### Suggested RuleSets

| Name | Category | Bundle | Trigger | Handler |
|---|---|---|---|---|
| Permission Probing | `assistant:permission_denied` | SOURCE_IP | 5 in 10 min | `ticket://?priority=7` |
| Rapid Permission Changes | `assistant:tool:update_permission` | SOURCE_IP | 3 in 5 min | `ticket://?priority=8,notify://perm@manage_security` |
| Error Spike | `assistant:error` | HOSTNAME | 10 in 30 min | `notify://perm@manage_security` |

### Key Files

- `mojo/apps/assistant/services/agent.py` — `_report_event()` helper, events in both REST and WS agent loops
- `mojo/apps/assistant/handler.py` — events for WS permission denied and handler/thread crashes

## Memory System

The assistant has persistent three-tier memory stored in Redis. Memories are injected into the system prompt at the start of every conversation so the LLM has continuous context across sessions.

### Tiers

| Tier | Redis Key | Who Reads | Who Writes | Injected When |
|---|---|---|---|---|
| **Global** | `assistant:memory:global` | `assistant` perm or superuser | `view_admin` perm or superuser | Every conversation |
| **User** | `assistant:memory:user:<user_id>` | The user themselves, or superuser | The user themselves, or superuser | Conversations by that user |
| **Group** | `assistant:memory:group:<group_id>` | Any member of the group | Members with `assistant` perm on their Member record | Conversations in group context |

Groups are resolved from the Conversation's `group` FK. The `group` field is set when a conversation is created in a group context (via REST or WebSocket with `group_id`).

### System Prompt Injection

At conversation start, `_get_system_prompt(user, group)` calls `build_memory_prompt()`, which loads all applicable memory tiers and formats them as a `## Memory` section:

```
## Memory

### Platform
- platform: Healthcare SaaS (HIPAA-compliant) on AWS us-east-1
- internal_ips: Never block 10.0.0.0/8 or 172.16.0.0/12

### Your Notes
- preferred_channel: Prefers Slack notifications for non-critical alerts

### Group: Acme Corp
- deploy_window: Deploys run Tuesdays 9-11 PM UTC only
```

Empty tiers are omitted. When global memory is empty and the user can write global memory (`view_admin` or superuser), an onboarding prompt is injected instead — it instructs the LLM to ask the user about their platform and store answers as global memories.

### Memory Limits

Configurable per tier:

| Setting | Default | Description |
|---|---|---|
| `LLM_ADMIN_MEMORY_ENABLED` | `True` | Feature flag — disables all memory when False |
| `LLM_ADMIN_MEMORY_GLOBAL_MAX` | `50` | Max entries in the global tier |
| `LLM_ADMIN_MEMORY_USER_MAX` | `30` | Max entries per user tier |
| `LLM_ADMIN_MEMORY_GROUP_MAX` | `40` | Max entries per group tier |
| `LLM_ADMIN_MEMORY_ENTRY_MAX_CHARS` | `500` | Max character length per entry value |

### Key Format

Keys must be lowercase alphanumeric with colons, underscores, or hyphens, max 64 characters. Examples: `platform`, `rule:internal_ips`, `preferred_channel`. The reserved field `_meta` is used internally.

### Secret Detection

The write path rejects values matching known secret patterns (API keys, passwords, tokens, connection strings). Writes containing these patterns return an error dict.

### LLM Tools

Three tools in the `memory` domain (all require `assistant` permission):

| Tool | Mutates | Description |
|---|---|---|
| `read_memory` | No | Read raw entries grouped by tier. The system prompt already has memories, but this is useful before updating or deleting. Optional `tier` param. |
| `write_memory` | Yes | Create or update an entry. Params: `tier`, `key`, `value`. Enforces size limits, key format, and secret detection. |
| `delete_memory` | Yes | Remove an entry. Params: `tier`, `key`. |

The group context is passed via `user._assistant_group` — set on the user object by the agent loop before tools are called.

### Nightly Cleanup Job

Register `mojo.apps.assistant.jobs.assistant_memory_cleanup` as a scheduled job. Two phases run nightly:

**Phase 1 — Mechanical** (always runs, no LLM):
- Orphan cleanup: delete memory hashes for users/groups that no longer exist
- Size enforcement: prune oldest-touched entries if a tier is over its limit
- Suspicious pattern scan: log warnings for entries matching secret patterns

**Phase 2 — Dreaming** (conditional, uses LLM):
- Only runs per tier if memory was modified since the last dream pass, or if `LLM_ADMIN_MEMORY_DREAM_INTERVAL` days have elapsed
- LLM reviews all entries and proposes `keep`, `delete`, `rewrite`, or `merge` actions
- Changes are logged before application (original values preserved in log)
- `LLM_ADMIN_MEMORY_DREAM_AUTO_APPLY = False` switches to log-only mode

| Setting | Default | Description |
|---|---|---|
| `LLM_ADMIN_MEMORY_DREAM_ENABLED` | `True` | Enable/disable the dreaming phase |
| `LLM_ADMIN_MEMORY_DREAM_AUTO_APPLY` | `True` | If False, proposed changes are logged but not applied |
| `LLM_ADMIN_MEMORY_DREAM_INTERVAL` | `7` | Days between forced dream passes even without changes |

### Service API

```python
from mojo.apps.assistant.services.memory import (
    read_memories,      # Read all applicable tiers for a user/group context
    write_memory,       # Write a single entry (validates key, value, secrets, limits)
    delete_memory,      # Delete a single entry
    build_memory_prompt,  # Build the ## Memory section string for the system prompt
    is_global_empty,    # Check if global tier has zero entries (used for onboarding)
)
```

All functions degrade gracefully when Redis is unavailable — they return empty results or error dicts rather than raising.

### Key Files

- `mojo/apps/assistant/services/memory.py` — all memory operations, cleanup, dreaming
- `mojo/apps/assistant/services/tools/memory.py` — `read_memory`, `write_memory`, `delete_memory` tool handlers
- `mojo/apps/assistant/rest/memory.py` — REST endpoints for memory management
- `mojo/apps/assistant/jobs.py` — nightly cleanup job entry point

## Context Conversations

Create a conversation pre-loaded with the full context of any MojoModel instance. The UI calls this to provide an "Open in Assistant" button from any detail view (tickets, incidents, or any other model).

### Endpoint

`POST /api/assistant/context` — requires `view_admin` or `assistant`, plus the right to read that one row. Like `POST /api/assistant`, this is gated with `@md.requires_global_perms('view_admin', 'assistant')` — that grant must be global on the User, not a group/member-scoped permission. A key-backed session (API key, group token) is refused.

The row itself is checked the way a REST read of it is: `model.rest_check_permission(request, "VIEW_PERMS", instance)`. So the owner match, the row's own tenant and the instance's `check_view_permission` hook all apply. A grant held in one tenant opens that tenant's rows only, an owner-only row opens for its owner, and a global grant opens what it opens over REST. One difference from REST: a model that declares no `VIEW_PERMS` is refused here.

```json
{"model": "incident.Ticket", "pk": 123}
```

Returns:
```json
{"status": true, "data": {"conversation_id": 789}}
```

### How It Works

The endpoint is thin; the work is `open_context(request)` in `services/context.py`, in this order:

1. Refuses a request that carries `graph`. The graph is the server's choice.
2. Resolves the model via `apps.get_model(app_label, ModelName)` and applies model policy (`NO_REST`, `DENY_AI*`) before any row is read
3. Turns `pk` into the model's own key type and reads the row **once**
4. Checks the caller may read that row (`authorize_source`)
5. Checks for a duplicate: same user + same row returns the existing conversation (with `"existing": true`). This is after step 4, so a retry is checked again
6. Builds a context message from the row already read — rich builders for Ticket and Incident; everything else is serialized through the assistant's graph (`ai`, else `default`)
7. Stores the Conversation and its first `user` message in one transaction, with `metadata: {"source_model": "incident.ticket", "source_pk": 123}`

The admin then sends their first real message and the assistant responds with full tool access.

### What It Answers

| Status | When | Body |
|---|---|---|
| 200 | Created, or an existing conversation found | `{"status": true, "data": {"conversation_id": 789}}`, plus `"existing": true` when found |
| 400 | `graph` sent; `model` or `pk` missing, malformed or of the wrong type; unknown model; a model that is not a MojoModel, has no `RestMeta`, or is `NO_REST` | A fixed sentence. Nothing the caller sent is repeated |
| 403 | No global `view_admin` / `assistant`; a key-backed session; a model closed by `DENY_AI` / `DENY_AI_VIEW` | `"<app>.<Model> is not available to the assistant"` for the policy case |
| 404 | The row does not exist, **or** the caller may not read it, or no context could be built for it | Always `{"status": false, "error": "Context source not found"}` |

A missing row and a row the caller may not read give the same status and the same body, with no model name and no id, so the answer does not say whether a row exists. A whole number that no row has is a missing row. Timing is not equalized. A refused read emits a level-4 `assistant_context_denied` incident event with no group stamp, at most one an hour for one caller and model (`report_event_suppressed`); every refusal is written to `assistant.log`. A missing row is not reported.

### The Source Row Decides, Not the Request

- **Tenant.** `Conversation.group` is the row's own tenant, `model._instance_group(instance)` (`RestMeta.GROUP_FIELD`, else the row's `group`). A `group` sent with the request is never used for it. A row with no tenant gives a conversation with no group; so does an `account.Group` row, which has no owning group of its own.
- **Identity.** `source_model` is the row's own lowercase label and `source_pk` its own key, so `"7"` and `7`, or `incident.Ticket` and `incident.TICKET`, find the same conversation.
- **Graph.** The permission check may select a narrower graph: `account.Group.check_view_permission` sets `basic` for a plain member. That exact graph is used, through the `graph_override` seam of the [assistant's serialization graph](#the-assistants-serialization-graph-ai-else-default). If the check selects something the model does not declare as an explicit mapping, the read is refused with the 404; it never falls back to a wider graph. A row with a selected graph always takes the generic path, because a rich builder reads the row directly and cannot honor it.
- **Request state.** The permission check re-points `request.group` and may set `request.DATA["graph"]`. `authorize_source` puts both back on every path.

Duplicate detection is not a lock: two first requests at the same instant can each create a conversation.

### Rich Context Builders

Ticket and Incident have custom builders that load related data:

- **Ticket**: title, status, priority, description, assignee, linked incident, all notes (up to 20)
- **Incident**: title, status, priority, source IP, hostname, details, LLM assessment, history (up to 15), recent events (up to 10), linked tickets

### Generic Fallback

Any MojoModel without a registered builder is serialized through the [assistant's serialization graph](#the-assistants-serialization-graph-ai-else-default) — `ai` when the model declares it, otherwise `default`, never the wider `detail` — with sensitive-looking keys stripped on top as defense in depth. `GRAPH_PERMISSIONS` on that graph is checked against the caller. The context heading and the conversation title use the row's `title` or `name` only when that graph serialized it; otherwise they read `<Model> #<pk>`. This means the endpoint works for RuleSets, Jobs, Users, or any other model — the context is less rich but still useful. Registered rich builders (Ticket, Incident) are unaffected.

### Registering Custom Builders

```python
from mojo.apps.assistant.services.context import register_context_builder

def build_order_context(instance):
    title = f"Order #{instance.pk}: {instance.status}"
    message = f"I need help with this order:\n\n## {title}\n..."
    return title, message, None  # (title, message, error)

register_context_builder("myapp.Order", build_order_context)
```

A builder is called only with a row the caller has been authorized to read, and it must not look the row up again. **That authorization covers the row, not what the builder adds.** The Ticket and Incident builders add notes, history, events and linked tickets, all of which belong to the row. A custom builder that adds child or related rows must check that the caller may read those, or add only what belongs to the row; write down which in the builder.

A builder that returns no title gets `<Model> #<pk>`. One that returns an error or no text gives the 404 above and stores nothing.

`build_context(model_string, instance, request=None, graph_override=None)` takes the row, not a pk. Before this it took a pk and read the row itself.

### Key Files

- `mojo/apps/assistant/services/context.py` — context builder registry and rich builders
- `mojo/apps/assistant/rest/assistant.py` — `on_assistant_context` endpoint

## Permission Enforcement

Every tool call passes through a permission gate before execution. The gate checks `user.has_permission(tool_permission)` at call time, not at conversation start. This means:

- Users only see tools they have permission for (filtered tool list sent to Claude)
- Even if Claude somehow requests a tool the user can't use, execution is blocked
- Permission changes mid-conversation are reflected immediately
- Mutating tools require `manage_*` permissions, never just `view_*`
- A tool may declare `authorize(user)` for a rule `has_permission` cannot express (a compound grant, group-scoped authority). It is an ADDITIONAL check, never a substitute, and a `False` result is indistinguishable from a missing permission.

Sensitive fields (`password`, `auth_key`, `onetime_code`) are never included in tool results.

**Permission is necessary but not sufficient for a mutating tool.** Chat and
proposal-only MCP grants propose shared changes for approval. Explicit MCP
execution consent additionally opens eligible ordinary tools after live
user/client/grant and argument checks; protected tools retain per-action
confirmation. See [Approvals](approvals.md).

## Adding Custom Tools

There are two ways to register tools: the `@tool` decorator (preferred) and the `register_tool()` function.

### The `@tool` Decorator (Preferred)

The decorator registers the function as an assistant tool immediately on import. All built-in tools use this pattern.

```python
from mojo.apps.assistant import tool


@tool(
    name="query_orders",
    domain="orders",
    permission="view_orders",
    description="Query orders by status and date range. Returns up to 50 orders.",
    input_schema={
        "type": "object",
        "properties": {
            "status": {"type": "string", "description": "Filter by status"},
            "limit": {"type": "integer", "description": "Max results", "default": 50},
        },
    },
)
def _tool_query_orders(params, user):
    from myapp.models import Order

    criteria = {}
    if params.get("status"):
        criteria["status"] = params["status"]

    limit = min(params.get("limit", 50), 50)
    orders = Order.objects.filter(
        group__in=user.get_groups(), **criteria
    ).order_by("-created")[:limit]

    return [
        {
            "id": o.pk,
            "status": o.status,
            "total": str(o.total),
            "created": str(o.created),
        }
        for o in orders
    ]
```

#### `@tool` Parameters

| Parameter | Required | Description |
|---|---|---|
| `name` | Yes | Unique tool name. Raises `ValueError` if duplicate. |
| `domain` | Yes | Logical grouping (e.g. `"security"`, `"jobs"`, `"orders"`) |
| `permission` | Yes | Permission string checked via `user.has_permission()` |
| `description` | Yes | Human-readable description shown to the LLM |
| `input_schema` | Yes | JSON Schema dict for the tool's parameters |
| `mutates` | No | Default `False`. If `True`, chat and proposal-only MCP calls produce an approval, apart from owner-state calls. A separately consented MCP execution grant can run eligible ordinary tools directly. See [Approvals](approvals.md). |
| `core` | No | Default `False`. If `True`, tool is always sent to the LLM (two-tier tier 1). Set this for tools that should be available in every conversation without loading a domain. |
| `fresh_auth_seconds` | No | Mutating only. A positive recency window mirroring `@md.requires_fresh_auth(seconds=N)`, or `"configured"` to resolve the deployment's freshness policy at proposal and execution. A positive resolved window forces REST-only resolution; configured `0` adds no gate. |
| `requires_superuser` | No | Mutating only. AND-check for a live literal `User.is_superuser`. |
| `requires_managed_infrastructure` | No | Mutating only. Hidden and refused when `INFRASTRUCTURE_MODE=external`. |
| `summarize` | No | Mutating only. `(params, user) -> str` — the card's one sentence. |
| `preview` | No | Mutating only. `(params, user) -> {"summary", "details", "revision"}`, read-only; the revision is bound and re-checked. Raising it refuses the proposal. |
| `requires_operator_approval` | No | Mutating only. Default `False`; `True` keeps a per-action confirmation even with delegated MCP execution consent. Fresh-auth, preview, and handlers declaring `approval` or `**kwargs` already stay protected. |
| `owner_state` | No | Mutating only. `(params, user) -> bool`. Returning **exactly `True`** runs the handler directly on every transport (the success event still fires); anything else proposes a card even with MCP execution consent. Only for state the caller alone owns. Cannot be combined with `fresh_auth_seconds`, `requires_managed_infrastructure`, `preview` or `requires_operator_approval`. |
| `authorize` | No | **Any** tool. `(user) -> bool`, evaluated in addition to `permission` wherever that check runs. |

> Passing any mutating-only gate without `mutates=True` raises
> `ValueError` **at import time** — a misdeclared tool breaks the import rather
> than degrading into a silent no-op.

#### Organizing Tools in Modules

For external projects, create an `assistant_tools.py` file in any installed Django app. The assistant auto-discovers these on startup. Each `@tool`-decorated function in that module self-registers on import — no additional wiring needed.

For apps with many tools, split into a `tools/` package with submodules per domain and import them from `__init__.py`:

```
myapp/
  assistant_tools/
    __init__.py      # from . import orders, shipping
    orders.py        # @tool-decorated functions
    shipping.py      # @tool-decorated functions
```

This is how the built-in security tools are organized — `mojo/apps/assistant/services/tools/security/` contains submodules for incidents, events, tickets, rules, and IPs.

### `register_tool()` Function

The imperative alternative — useful when tool configuration is dynamic or loaded from data.

```python
from mojo.apps.assistant import register_tool


def query_orders(params, user):
    ...

register_tool(
    name="query_orders",
    description="Query orders by status and date range.",
    input_schema={...},
    handler=query_orders,
    permission="view_orders",
    mutates=False,
    domain="orders",
)
```

#### `register_tool()` Parameters

| Parameter | Required | Description |
|---|---|---|
| `name` | Yes | Unique tool name. Raises `ValueError` if duplicate. |
| `description` | Yes | Human-readable description shown to the LLM |
| `input_schema` | Yes | JSON Schema dict for the tool's parameters |
| `handler` | Yes | Callable `(params, user) -> dict or list` |
| `permission` | Yes | Permission string checked via `user.has_permission()` |
| `mutates` | No | Default `False`. Same approval/delegation behavior as on `@tool`. See [Approvals](approvals.md). |
| `domain` | No | Default `"custom"`. Logical grouping for the tool |
| `core` | No | Default `False`. If `True`, always included in every conversation (tier 1). |
| `fresh_auth_seconds`, `requires_superuser`, `requires_managed_infrastructure`, `requires_operator_approval`, `summarize`, `preview`, `owner_state` | No | Mutating-only gates — same meaning as on `@tool`. |
| `authorize` | No | `(user) -> bool`, allowed on any tool. |

### Tool Handler Guidelines

- **Bound results**: Always cap query results (50 is the convention). Never return unbounded querysets.
- **Exclude secrets**: Never include passwords, auth keys, tokens, or other sensitive fields.
- **Return simple types**: Return dicts and lists with JSON-serializable values. Dates as strings.
- **Handle errors gracefully**: Return `{"error": "message"}` instead of raising exceptions.
- **Signature**: `(params, user)` is the baseline. Handlers that need HTTP context or the conversation can opt in to additional keyword-only arguments.

### Optional Handler Kwargs

The dispatcher inspects handler signatures at first call (result is cached). Handlers declare the kwargs they need; the dispatcher only passes them when present. Handlers that stick to `(params, user)` are untouched.

| Kwarg | Type | Description |
|---|---|---|
| `request_meta` | `objict` or `None` | Server-built transport context: `ip`, `user_agent`, `path`, `method`, `bearer`, `key_backed`, and `credential_kind`; a validated per-user key also carries its record id and bounded label. `bearer="mcp"` identifies OAuth/MCP, while `credential_kind` distinguishes an interactive User from a `UserAPIKey` even though both use the Bearer scheme. `key_backed` identifies a confined group `ApiKey`/group token. `None` means no originating request. |
| `conversation` | `Conversation` instance | The active Conversation model instance. Use to read metadata or to associate audit records with the conversation. |
| `approval` | `PendingAction` or `None` | The consumed approval record, on the approval path only (`None` for read-only tools, which never have one). `str(approval.uuid)` is the idempotency key to hand the underlying service; `approval.revision` is the bound `preview` revision. See [Approvals](approvals.md). |

All three kwargs are keyword-only (`*` in the signature):

```python
@tool(name="my_tool", domain="myapp", permission="view_admin", mutates=True,
      description="...", input_schema={...})
def _tool_my_tool(params, user, *, request_meta=None, conversation=None):
    # request_meta.ip is the originating client IP (or None)
    # conversation.pk links audit records to the turn
    ...
```

`run_assistant()` accepts an optional `request=None` parameter. When the REST endpoint passes the Django request through, `request_meta` is populated automatically for all tool handlers that opt in.

The WebSocket path carries a `request_meta` too, built by `agent.build_ws_request_meta()` from the `_bearer` prefix `mojo/apps/realtime/handler.py` stamps on every delivered message (always overwriting what the client sent, so it is a server fact). It reports `ip`/`path`/`method` as `"websocket"`, and `key_backed` is true for anything that is not the literal `"bearer"`. A handler that needs to know "is a person driving this" reads those two fields on either transport.

### Other Registry Functions

```python
from mojo.apps.assistant import (
    tool,                        # @tool decorator (preferred)
    register_tool,               # Register a single tool imperatively
    register_tools,              # Register multiple tools from a list of dicts
    get_registry,                # Get the full registry dict (all tools, unfiltered)
    get_tools_for_user,          # All tools the user has permission for (backward compat)
    get_core_tools_for_user,     # Core tools only (tier 1, always sent)
    get_domain_tools_for_user,   # Tools for specific domains, filtered by perms
    get_available_domains,       # Domains the user has access to, with tool counts
)
```

`get_domain_tools_for_user(user, domains)` accepts a list or single string. Returns only tools where `entry["domain"] in domains` and the user has permission.

`get_available_domains(user)` returns a dict keyed by domain name, each with `count`, `description`, and `examples` (first 3 tool names). Domains where every tool is already core are excluded — they're always loaded and don't need to be "activated".

## Models

### Conversation

Tracks a multi-turn conversation between a user and the assistant.

| Field | Type | Description |
|---|---|---|
| `user` | FK(User) | Owner of the conversation |
| `group` | FK(Group, nullable) | Optional group context. Set when the conversation is started in a group context. Used for group-tier memory injection. |
| `title` | CharField | Set from the first 100 chars of the first message on creation (field max 255) |
| `metadata` | JSONField | Extensible metadata |
| `created` | DateTimeField | When the conversation started |
| `modified` | DateTimeField | Last activity |

#### RestMeta

| Setting | Value | Effect |
|---|---|---|
| `VIEW_PERMS` | `["view_admin", "owner"]` | Global `view_admin` retains oversight; ordinary users read only their own conversations |
| `OWNER_FIELD` | `"user"` | List queries remain constrained to `user=request.user` without global oversight |
| `CAN_DELETE` | `True` | Owner or admin may delete via `DELETE /api/assistant/conversation/<pk>` |
| `NO_REST_SAVE` | `True` | Conversations are created by the agent service, not via direct POST |

Conversation list and detail reads are owner-only for ordinary `assistant`
holders. Global `view_admin` retains access to other users' conversations;
a group-level grant does not confer that oversight.
Key-backed sessions cannot inherit either owner access or administrator oversight. The owner constraint
applies before list filters, downloads and aggregation, so a supplied `user`,
`group`, graph or query mode cannot widen it. REST and WebSocket continuation
still require the caller to own the conversation, including for administrators.

Foreign reads through the REST conversation endpoint are audited: detail
reads identify the target conversation, and list queries record oversight when
the authorized query includes foreign conversations. Audit metadata excludes
conversation contents, titles and user-supplied filters, and does not inherit
the caller's group context. This audit covers the conversation REST endpoint;
it does not describe generic administrator model-tool or export auditing.

The `detail` graph includes nested messages using the message `default` graph:

```python
"detail": {
    "fields": ["id", "title", "created", "modified", "messages"],
    "graphs": {"messages": "default"},
}
```

Request it with `GET /api/assistant/conversation/<pk>?graph=detail`.

The REST handler is standard:

```python
@md.URL('conversation')
@md.URL('conversation/<int:pk>')
@md.uses_model_security(Conversation)
def on_conversation(request, pk=None):
    return Conversation.on_rest_request(request, pk)
```

### Message

A single message in a conversation.

| Field | Type | Description |
|---|---|---|
| `conversation` | FK(Conversation) | Parent conversation |
| `role` | CharField | `user`, `assistant`, `tool_use`, or `tool_result` |
| `content` | TextField | Message text content (block fences stripped for assistant messages) |
| `tool_calls` | JSONField | For `assistant` role: only `tool_use` blocks (`null` when none). For `tool_result` role: tool result payloads. `null` for user messages. |
| `blocks` | JSONField | Pre-parsed structured data blocks extracted at write time. `null` when none present. |
| `duration_ms` | IntegerField | Wall-clock time for the full agent loop in milliseconds. `null` for non-assistant messages. |
| `usage` | JSONField | Summed token counts across all `llm.call()` turns for this exchange: `{cache_read_input_tokens, cache_creation_input_tokens, input_tokens, output_tokens}`. Only on the final assistant `Message` per exchange; `null` otherwise. See [Prompt Caching](#prompt-caching). |
| `created` | DateTimeField | When the message was created |

`blocks` is populated when the agent saves an assistant message — `_parse_blocks()` runs once at write time and the result is stored. Reading the conversation detail never re-parses content.

## WebSocket Interface

The assistant also supports a WebSocket transport for real-time chat UIs. This uses the existing realtime system — no new WebSocket endpoint needed.

### Architecture

```
Client sends WS message {type: "assistant_message", message: "...", conversation_id: N, request_id: UUID}
  → User.on_realtime_message() dispatches to assistant handler
  → Handler validates, stores message, returns {type: "assistant_thinking", request_id: UUID} immediately
  → Background thread runs run_assistant_ws() with on_event callback
  → Callback publishes WS events back to the user:
      assistant_text       (intermediate prose from a turn that also calls tools)
      assistant_tool_call  (per tool)
      assistant_plan       (when LLM creates a task plan)
      assistant_plan_update (per plan step status change)
      assistant_response   (final answer, terminal)
      assistant_error      (on failure, terminal)
```

`request_id` is optional for backward compatibility. When supplied, it must be
a canonical UUID string. The handler echoes it unchanged on the immediate
response and every background event for that turn, including errors, so clients
can safely distinguish concurrent turns in the same conversation. A malformed
ID is rejected before any conversation or message is stored.

### Key Files

- `mojo/apps/assistant/handler.py` — WS message handler + background thread function
- `mojo/apps/assistant/services/agent.py` — `run_assistant_ws()` variant with event callbacks
- `mojo/apps/account/models/user.py` — `on_realtime_message` dispatches `assistant_*` types

### How Messages Are Routed

The `User.on_realtime_message` method checks if the message type starts with `assistant_` and delegates to `handle_assistant_message()` — identical to how `chat_*` messages are routed to the chat handler.

### Background Processing

LLM calls are too slow to block the WebSocket handler. The handler starts a
daemon thread and returns immediately. `_run_agent_thread()` runs the agent loop
and uses `send_event_to_user()` from the realtime manager to push direct events
back to the user's WebSocket connections.

### `assistant_response` Event Payload

`run_assistant_ws()` returns a dict that becomes the WS event payload. As of v1.1.8 it always includes:

```python
{
    "message_id": msg.pk,          # int — PK of the saved Message record
    "created": msg.created.isoformat(),  # ISO 8601 string
    "response": response_text,     # narrative text, block fences stripped
    "blocks": blocks or None,      # parsed blocks, or None when absent
    "tool_calls_made": [...],       # list of {tool, input} dicts
    "conversation_id": conversation.pk,
}
```

`blocks` is always included in the dict (`None` when empty) rather than conditionally omitted, making the shape consistent with the REST detail graph and easier for clients to handle.

## Structured Data Blocks

Responses can include a `blocks` array with structured data for frontend rendering. The LLM decides when to include blocks based on the data — tables for query results, charts for trends, stat cards for key metrics.

### How It Works

1. The system prompt defines seven LLM-authored block types: `table`, `chart`, `stat`, `action`, `list`, `alert`, `progress`. The agent loop also injects a `context` block when `add_context` was called during the turn.
2. The LLM wraps structured data in ` ```assistant_block ` code fences within its text response
3. `_parse_blocks()` in `agent.py` extracts valid blocks, runs `_validate_block()`, and strips the fences from the text
4. The response includes both clean `response` text and a `blocks` array
5. Clean text and parsed blocks are stored on the `Message` — no re-parsing happens at read time

### System Prompt Behavior — Narrative Text

The system prompt instructs the LLM to keep narrative text brief when blocks carry the data. The text provides interpretation (key takeaways, context, warnings); the blocks carry the detail. The LLM should not repeat in prose what is already shown in a table, chart, or stat block.

This is enforced via the system prompt, not code. Override `LLM_ADMIN_SYSTEM_PROMPT` in settings to change this behavior.

### Block Types

- **`table`** — `{type, title, columns, rows}` — query results, comparisons
- **`chart`** — `{type, chart_type, title, labels, series}` — line/bar/pie/area for trends. Optional render hints: `stacked`, `grouped`, `crosshair_tracking` (line/area), `cutout`, `show_labels`, `show_percentages` (pie), `colors` (palette), per-series `color`, `show_legend`, `legend_position`
- **`stat`** — `{type, items: [{label, value}]}` — dashboard key metrics
- **`action`** — `{type, title, description, actions: [{label, value}], action_id}` — user confirmation dialogs for mutating operations
- **`list`** — `{type, title, items: [{label, value}]}` — single-record key/value summaries
- **`alert`** — `{type, level, title, message}` — important warnings, errors, success notices
- **`context`** — `{type, references: [{app_name, model_name, pk, label}]}` — injected by the agent loop when `add_context` was called; not authored directly by the LLM in block fences

### Block Validation

`_validate_block()` in `agent.py` enforces structural requirements beyond just the type check. Invalid blocks are silently dropped.

| Block type | Validation rules |
|---|---|
| `action` | `actions` must be a non-empty list. The block is tagged with a unique `action_id` (UUID string) on parse. |
| `alert` | `level` must be one of `info`, `success`, `warning`, `error`. `message` must be non-empty. |
| `list` | `items` must be a non-empty list. |
| `chart` | `chart_type` must be one of `line`, `bar`, `pie`, `area`. `labels` must be a non-empty list. `series` must be a non-empty list of `{name, values}` dicts; every `series[i].values` length must equal `len(labels)`. Recoverable fields are coerced rather than dropping the chart: `cutout` is clamped to `[0, 1]`; `stacked` is stripped if not in `{True, False, "auto"}`; `crosshair_tracking` is coerced to `bool`; `colors` is stripped if non-list and non-null. Unknown top-level fields pass through unchanged for forward compatibility. |
| `progress` | No extra validation beyond type membership. |
| `context` | `references` must be a non-empty list. The block is injected by the agent loop, not parsed from LLM text. |

### `action` Block

Used for mutating operations that need user confirmation. The LLM presents an action card; the user clicks a button; the choice is sent back as a message.

```json
{
    "type": "action",
    "title": "Block IP",
    "description": "Block 1.2.3.4 on all firewall sets for 24 hours",
    "actions": [
        {"label": "Confirm", "value": "confirm"},
        {"label": "Cancel", "value": "cancel"}
    ],
    "action_id": "f47ac10b-58cc-4372-a567-0e02b2c3d479"
}
```

`action_id` is injected by the parser — the LLM does not set it. The frontend uses it to correlate the button click with the block.

The system prompt instructs the LLM to use action blocks instead of asking "type yes to confirm". Always include a Cancel option.

### `list` Block

Used for single-record key/value summaries instead of a one-row table.

```json
{
    "type": "list",
    "title": "User Detail",
    "items": [
        {"label": "Email", "value": "admin@example.com"},
        {"label": "Role", "value": "Admin"},
        {"label": "Last Login", "value": "2026-04-01 09:30 UTC"}
    ]
}
```

### `alert` Block

Used for permission denials, rate limit warnings, error conditions, and success confirmations that need visual distinction from narrative text.

```json
{
    "type": "alert",
    "level": "warning",
    "title": "Rate Limited",
    "message": "User exceeded 100 req/min threshold. Current rate: 142 req/min."
}
```

Valid levels: `info`, `success`, `warning`, `error`.

### Customizing

Override `LLM_ADMIN_SYSTEM_PROMPT` to change the block format instructions. The parser (`_parse_blocks`) only requires valid JSON with a recognized `type` field inside ` ```assistant_block ` fences, validated by `_validate_block()`.

See [web_developer/assistant/README.md](../../web_developer/assistant/README.md#structured-data-blocks) for the full block schema reference and frontend rendering examples.

## Task Planning

For complex requests requiring 3+ tool calls across different areas, the LLM can create an explicit execution plan using the `create_plan` / `update_plan` meta-tools. The plan is stored in `conversation.metadata["plan"]` and displayed to the user as a live progress tracker.

### How It Works

1. The LLM calls `create_plan` with a title and list of steps
2. The agent loop stores the plan in `conversation.metadata["plan"]` and publishes a `"plan"` WS event
3. Steps marked `parallel=True` with a `tool` and `tool_input` are executed concurrently by `_execute_parallel_plan_steps()` immediately after `create_plan` returns — the LLM does not need to call those tools itself
4. Each parallel step is marked `in_progress` at start, then `done` (with a brief summary) on completion
5. Sequential steps (no `tool` field) are handled by the LLM itself using `update_plan` calls
6. After all steps complete, the LLM synthesizes findings into a final response

### Plan Structure

```python
# Stored in conversation.metadata["plan"]
{
    "plan_id": "f47ac10b-...",   # UUID string
    "title": "Security Audit (24h)",
    "steps": [
        {
            "id": 1,                    # 1-indexed, assigned by create_plan
            "description": "Check open incidents",
            "status": "done",           # pending | in_progress | done | skipped
            "summary": "14 open",       # set when done
            "parallel": True,
            "tool": "query_incidents",
            "tool_input": {"status": "open"},
        },
        {
            "id": 2,
            "description": "Synthesize findings",
            "status": "pending",
            "summary": None,
            "parallel": False,
        },
    ],
}
```

### When the LLM Should Plan

The system prompt provides guidance — do not plan for simple queries. Examples where planning is appropriate:
- "Give me a security audit" — parallel steps for incidents, events, blocked IPs, etc.
- "What's the system health?" — parallel steps for jobs, metrics, incidents
- "Investigate this user" — steps for user detail, activity, rate limits, related incidents

Single-tool queries, follow-ups, and simple mutations do not need a plan.

### WS Events

| Event | When | Key Payload Fields |
|---|---|---|
| `assistant_plan` | After `create_plan` succeeds | `{plan: {plan_id, title, steps}}` |
| `assistant_plan_update` | After each step status change | `{plan_id, step_id, status, summary}` |

### Key Implementation Files

- `mojo/apps/assistant/services/agent.py` — `_handle_plan_tool()`, `_execute_parallel_plan_steps()`, plan injection in both `run_assistant` and `run_assistant_ws`
- `mojo/apps/assistant/services/tools/planning.py` — `create_plan` and `update_plan` tool handlers

## Parallel Tool Execution

When the LLM requests multiple tool calls in a single turn, they are executed in parallel using `ThreadPoolExecutor`.

### Execution Order

1. **Meta-tools run first, serially** — `load_tools`, `create_plan`, `update_plan` have side effects on the conversation state (modifying `metadata`, injecting tools, publishing WS events). These always run before regular tools.
2. **Regular tools run in parallel** — when the LLM requests 2+ non-meta tools in one turn, they are submitted to a `ThreadPoolExecutor`.
3. Results are returned to the LLM in completion order.

### Configuration

```python
LLM_ADMIN_MAX_PARALLEL_TOOLS = 4  # default
```

The pool size is `min(LLM_ADMIN_MAX_PARALLEL_TOOLS, number_of_tools_in_batch)`.

### Thread Safety

- Each tool receives its own `user` reference. Tools do not share mutable state.
- `tool_calls_made` is a shared list — appended from threads. This is safe for CPython due to the GIL, but the append order is non-deterministic with parallel execution.
- The `on_event` callback (WS event publisher) may be called from multiple threads simultaneously. The underlying `send_to_user()` call is safe because it publishes to a queue; but `assistant_tool_call` events may arrive out of order when tools run in parallel.

### Timeouts

Each parallel tool call has a 30-second `future.result(timeout=30)` timeout. A timed-out or failed tool returns `{"error": "Tool execution timed out or failed."}` — the rest of the batch continues normally.

### Key Implementation Files

- `mojo/apps/assistant/services/agent.py` — `_execute_tool()`, `_execute_tools()`, `_execute_parallel_plan_steps()`

## Prompt Caching

The assistant uses Anthropic's automatic prompt caching to cut the cost and latency of multi-turn agent loops. Cache hits cost ~10% of base input tokens; cache writes cost 25% more. Across a typical 25-turn loop the reads dominate by a wide margin.

### How It Works

`mojo.helpers.llm.call()` adds `cache_control={"type": "ephemeral"}` at the top level of every Anthropic request. Anthropic walks back from the last cacheable block looking for a previously written cache entry; on hit it reuses the cached prefix (system + tools + prior messages), on miss it writes a new entry. The cache breakpoint advances automatically as the conversation grows — no manual breakpoint management.

Enable / disable via the `LLM_ADMIN_PROMPT_CACHE_ENABLED` setting (default `True`). The setting covers Anthropic routes only; Bedrock caching is a route capability, see [Prompt caching on Claude routes](../security/llm_safety.md#prompt-caching-on-claude-routes).

### What Invalidates the Cache

Anthropic's cache hierarchy is `tools → system → messages`. A change at any level invalidates that level and everything below.

| Change | Tools | System | Messages | When it happens |
|---|---|---|---|---|
| `load_tools` fires mid-conversation | invalid | invalid | invalid | Domain tools added → new tool definitions array |
| `save_skill` / `update_skill` / `delete_skill` | valid | invalid | invalid | Skill catalog re-injected into system prompt next turn |
| `write_memory` / `update_memory` / `delete_memory` | valid | invalid | invalid | Memory section re-injected into system prompt next turn |
| New user message in same conversation | valid | valid | (extends) | Normal turn — previous prefix reads from cache |

The cache TTL is 5 minutes; idle conversations resumed after that miss the cache and re-write on the first new turn.

### Minimum Cacheable Prefix

Anthropic silently ignores `cache_control` below a per-model threshold:

- Sonnet: 1024 tokens
- Opus: 4096 tokens

If the first call after process start returns both `cache_creation_input_tokens == 0` and `cache_read_input_tokens == 0`, `llm.call()` logs a one-time WARN to `llm.log` so operators know their prompt is too small to cache.

### Observing Cache Effectiveness

`mojo.apps.assistant.models.Message.usage` (new JSONField) carries the summed token counts for each user-message exchange:

```json
{
  "cache_read_input_tokens": 8200,
  "cache_creation_input_tokens": 350,
  "input_tokens": 42,
  "output_tokens": 510
}
```

Stored only on the final assistant `Message` of each user-message exchange, mirroring how `duration_ms` is recorded. Sum across turns. Exposed in the `default` REST graph for the frontend.

Per-turn detail (one line per `llm.call()`) is written to `assistant.log` at INFO:

```
llm turn conv=42 turn=3 cache_read=8200 cache_write=0 input=42 output=180
```

### Total Input Tokens

`usage.input_tokens` represents only the tokens **after the last cache breakpoint**, not the total input. Compute the total via:

```text
total = cache_read_input_tokens + cache_creation_input_tokens + input_tokens
```

### Data Retention

Prompt caching is ZDR-eligible per Anthropic. Cache entries are key-value representations held in memory, isolated per organization (and per workspace on the Claude API as of 2026-02-05), and expire after the TTL. No additional data exposure surface.

## Tests

```bash
./bin/run_tests -t test_assistant
```

Test files:
- `tests/test_assistant/1_test_permissions.py` — Registry, permission gate, feature flag, sensitive field exclusion
- `tests/test_assistant/2_test_conversations.py` — Conversation CRUD, owner-only access, message ordering
- `tests/test_assistant/4_test_security_tools.py` — Security tool handlers, IP management, rule management, bulk operations, user security actions
- `tests/test_assistant/5_test_web_tools.py` — Web domain tool: URL fetching, SSRF protection, CSS selector filtering, error handling
- `tests/test_assistant/6_test_docs_tools.py` — Docs domain tool: path fetch, topic lookup, unknown topic fallback, truncation, path traversal rejection, registration
- `tests/test_assistant/7_test_model_tools.py` — Models domain tools: describe_model, query_model, permission enforcement, owner/group filtering, sensitive field blocking, count-only mode, CSV export
- `tests/test_assistant/8_test_log_tools.py` — Logs domain tool: query_logs, time range, filter combinations, count-only mode, verbose mode, log truncation
- `tests/test_assistant/9_test_ticket_tools.py` — Ticket management tools (get, update, add note)
- `tests/test_assistant/10_test_file_tools.py` — File domain tools: query, metadata, image analysis
- `tests/test_assistant/11_test_context.py` — Context conversations: ticket, incident, generic model, duplicate prevention, permission checks
- `tests/test_assistant/12_test_incident_reporting.py` — Incident event reporting: permission denied events, mutating tool events, error events, category conventions
- `tests/test_assistant/13_test_memory.py` — Memory service: read/write/delete, tier permissions, key validation, secret detection, size limits, build_memory_prompt, onboarding flag
- `tests/test_assistant/14_test_memory_cleanup.py` — Nightly cleanup: mechanical phase (orphans, size prune, suspicious scan), dreaming phase (should_dream, dream_tier, apply_dream_actions)
- `tests/test_assistant/32_test_context_refs.py` — `add_context` tool: valid refs, invalid model/app/pk filtering, DENY_AI_VIEW filtering, mixed refs, empty input, `_validate_block` for context type, `_extract_context_refs` helper
- `tests/test_assistant/33_test_prompt_caching.py` — Prompt caching: `cache_control` injection/omission, usage round-trip, `_accumulate_usage` summation and null tolerance, `run_assistant()` usage persistence and per-turn logging, `Message.usage` graph exposure and nullability, zero-cache one-time warning
- `tests/test_assistant/44_test_mcp_server.py` — MCP protocol and dispatch: JSON-RPC framing and classification, `initialize` negotiation, notifications/batches/unknown methods, the tool projection and its annotations, the lazy per-grant conversation, the approval card a mutating call returns, the conversation scope of the two MCP-only read tools, and every refusal string and incident level ([MCP transport](mcp.md))
- `tests/test_assistant/45_test_mcp_gate.py` — MCP door: the token-kind gate and its challenges, the disabled endpoint over the wire (including that its rate-limit bucket is never touched), the `assistant_mcp` body label, and the descriptors, catalog protection, OAuth resource registration and route wiring
- `tests/test_assistant_extended_serial/44_test_mcp_wire.py` — MCP end to end with the switch on: transport and challenges, protocol shapes, a real `block_ip` proposal only the operator's own session can resolve, and the switch taking effect with no reload
