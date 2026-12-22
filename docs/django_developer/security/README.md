# Security System — Architecture & Configuration Guide

Firewall reconciliation uses [independent host enrollment](../deploy/firewall.md)
and the file-only `FIREWALL_EXPECTED_HOSTS` list. It works while MojoSec is off.
Only ready firewall-capable expected hosts participate; healthy subsets repair,
but every expected host must prove the generation before fleet truth finalizes.

The security system is a multi-layered defense pipeline that detects, correlates, triages, and enforces security policy across the platform. This document covers the full system end-to-end.

External LLM features use the mandatory provider-neutral
[LLM safety boundary](llm_safety.md): exact deployment policy, hard budgets,
durable ledger, credential-scoped breaker, emergency stop, and duplicate-safe
incident dispatch.

## Administrative policy authority

Security administration uses `GET /api/incident/admin/security` and
`POST /api/incident/admin/security/action`. Positively validated per-user API
keys (`account.UserAPIKey`, presented as Bearer credentials) retain the same
global-or-default-group read authority as their user. Group credentials
(`account.ApiKey` and group-scoped tokens) get read-only access to case,
incident, event, and
recommendation evidence for the credential's exact server-derived group;
client group parameters never choose that scope. Writes require global
`manage_security` or `security` and use deployment-configured authentication
freshness. Machine credentials bypass interactive freshness because they have
no login event to repeat. `FRESH_AUTH_WINDOW` defaults to `0`, so Admin Security
does not add a recent-login requirement unless the deployment opts in.

The schema-v3 response keeps discovery lists bounded and exposes complete
authorized detail through signed UTF-8-safe cursors bound to scope, object,
field, revision, digest, and offset. Final serialization removes only
authentication secrets. It deliberately preserves addresses, CIDRs, commands,
paths, raw handler text, metadata, validation reasons, provider errors, and
other retained operational evidence.
Truncated discovery envelopes carry an opaque `next_cursor`; continue with
`sections=<the same section>&page_cursor=<next_cursor>`. The cursor fixes the
scope, section, page size, and original window snapshot and uses keyset
pagination. A large detail field is always a chunk descriptor; continue that
one field with `chunk_cursor=<field.next_cursor>`, concatenate the returned
`chunk` text, then parse it as JSON when `encoding="json"`. Recommendation
detail includes targets, transitions, and execution attempts. IPSet detail
includes the checked proof without changing its truth classification.

RuleSet mutation is aggregate-based. Callers send the complete policy for
create/replace, use the row's `modified` value as `expected_modified`, and echo
the action-specific confirmation text. Replacements are inactive and activation
is separate. Child changes advance the parent's revision, so a stale UI,
ticket, or Assistant approval fails closed. Generic RuleSet/Rule REST writers
remain available for markerless legacy policy. They cannot add/remove the
server-owned governed marker or mutate a governed aggregate; governed policy
uses the versioned action service. Generic Assistant model writers remain
disabled. IPSet metadata/CIDR writes remain bounded, but lifecycle changes
use the governed `ipset.enable`, `ipset.disable`, and `ipset.sync` actions.
Names are immutable, active rows become durable disable tombstones instead of
being deleted, and source credentials are excluded from generic output.

```
                           ┌─────────────────────────┐
                           │     Event Sources        │
                           │ MojoSec · OSSEC · Auth   │
                           │  Health · App Code       │
                           └────────────┬─────────────┘
                                        │ report_event()
                                        ▼
                           ┌─────────────────────────┐
                           │    Event (raw signal)    │
                           │  category · level · IP   │
                           │  metadata · GeoIP enrich │
                           └────────────┬─────────────┘
                                        │
                                        ▼
                           ┌─────────────────────────┐
                           │    Rule Engine           │
                           │  RuleSet.check_by_cat()  │
                           │  field match · bundling  │
                           └────────────┬─────────────┘
                                        │ match found
                                        ▼
                           ┌─────────────────────────┐
                           │    Incident              │
                           │  bundled events · status │
                           │  priority · history      │
                           └────────────┬─────────────┘
                                        │
                                        ▼
                           ┌─────────────────────────┐
                           │    Handler Chain         │
                           │  block · email · notify  │
                           │ ticket · resolve · ignore│
                           └────────────┬─────────────┘
                                        │
                            ┌───────────┼───────────┐
                            ▼           ▼           ▼
                        ┌───────┐ ┌──────────┐ ┌─────────┐
                        │ Block │ │  Ticket  │ │  Alert  │
                        │ IP    │ │  + LLM   │ │  Email  │
                        │ Fleet │ │  Triage  │ │  SMS    │
                        └───────┘ └──────────┘ └─────────┘
```

## 1. Events

Dedicated EC2 web nodes can feed this pipeline through the settings-free
[MojoSec host sensor](mojosec_sensor.md). MojoSec keeps host collection,
aggregation, and retry local while leaving policy and blocking authority here.

Events are the raw signals that enter the security pipeline. Every security-relevant action produces an Event.

### Reporting an Event

```python
from mojo.apps.incident import reporter

reporter.report_event(
    details="Failed login for unknown user 'admin123'",
    title="Unknown username login attempt",
    category="login:unknown",
    level=8,
    request=request,          # optional — auto-extracts IP, UA, path, user
    scope="global",           # "global" or "group"
    source_ip="1.2.3.4",     # auto-extracted from request if omitted
    hostname="web-01",        # auto-set to current hostname if omitted
    model_name="User",        # optional — links event to a model
    model_id=42,              # optional — specific instance
)
```

### Event Fields

| Field | Type | Description |
|-------|------|-------------|
| `details` | str | Human-readable description of what happened |
| `title` | str | Short title (defaults to first 80 chars of details) |
| `category` | str | Dot-separated category for rule matching (e.g., `login:unknown`, `security:bouncer:block`) |
| `level` | int | Severity 1-15 (1=debug, 5=info, 8=warning, 10=high, 12=critical, 15=emergency) |
| `scope` | str | `"global"` or `"group"` |
| `source_ip` | str | Origin IP address |
| `hostname` | str | Server hostname that generated the event |
| `metadata` | dict | Arbitrary key-value pairs for rule matching |

### Sensitive request bodies

When a REST request fails (400, 403, 404, 408, `ValueError`, or any re-raised
exception), the error handler files an Event with the request body
(`request_data`), the query string (`http_query_string`), the exception text
(`details`) and the stack trace. A level ≥ 7 Event copies its metadata into the
Incident, a rule's ticket handler copies it into the Ticket, and LLM triage
sends event metadata and the first 500 characters of `details` to the
configured provider. The only default filter is the key-name scrubber in
`mojo.helpers.logit.sanitize_dict` (`password`, `token`, …).

**Why this is opt-in.** Error incidents keep the request body by default,
because the only reason to open a failed webhook's body is to debug it.
Masking by default would make that impossible. Stored bodies are visible only
to superusers and people with the `view_security` / `security` permission
(Admin → Incidents, Events and Security tickets, and `/api/incident/event`,
`/api/incident/incident`, `/api/incident/ticket`). Listing a path is a
deliberate trade: its bodies and error messages are no longer available for
debugging. Use the provider's delivery log (most payment and webhook providers
keep every payload and let you resend it), reproduce the failure on staging,
or log the fields you need from your own code.

A host app lists its sensitive paths in the static setting
`MOJO_SENSITIVE_BODY_PATHS`:

```python
MOJO_SENSITIVE_BODY_PATHS = ["/api/payments/webhooks"]
```

- Entries are full `request.path` prefixes, including `MOJO_PREFIX` (`/api`)
  and any mount prefix, matched by whole segment: `/api/pay` does not match
  `/api/payments`. A trailing `/` is ignored. The literal `/` means every path.
- For a failed request under a listed path, the Event (and any Incident,
  Ticket or LLM triage payload built from it) stores
  `request_data = {"sensitive_body": "host_sensitive"}`, an empty
  `http_query_string`, and a `sensitive_body: "host_sensitive"` metadata key.
  `details`, the stack trace and the error log carry the exception **type**
  and stack frames, never its message. Path, method, IP and user stay.
- The request/response logs already write the `{"sensitive_body": ...}`
  marker for a listed path, like the framework's own credential paths.
- Only the `request_data` argument is replaced. App code that passes the body
  to `report_incident` under another name, or puts input values in its own
  `MojoException` reason, is not covered.
- Framework paths are unchanged. The framework labels its own credential
  paths (login, OAuth tokens, API keys) for the request logs; this setting
  does not change what those paths store in incidents.
- Exceptions outside the REST dispatcher (the logging middleware's 500) write
  to `error.log` and a Log row, not an Event, and are not covered.
- The setting is **file-only** (`settings.get_static`), so a database
  `Setting` row cannot turn it off. A bad value (`None`, not a list of
  strings, no leading `/`, empty, `.` or `..` segments, `*`, `?`, `#`, whitespace or
  control characters, over 256 characters) raises `ImproperlyConfigured` at
  startup. If a process somehow runs with a bad value, every path is treated
  as listed and one error is logged.

With no paths listed, nothing changes.

### GeoIP Enrichment

When an event has a `source_ip`, the system automatically looks up or creates a `GeoLocatedIP` record. This enriches the event with country, city, ISP, threat indicators (Tor, VPN, proxy, known attacker), and block status.

### Noise Control

There is **no automatic ingestion-time deduplication** — every `report_event()` call inserts its own `Event` row. This is deliberate: rule thresholds (`trigger_count`/`trigger_window`/`retrigger_every`), incident event counts, and metrics all count rows, so rows are the volume signal that tells you something is happening a lot. Noise is controlled at other layers:

- **Bundling** — a RuleSet's `bundle_by`/`bundle_minutes` groups many events into one incident without losing rows.
- **Trigger thresholds** — an incident holds at `pending` until `trigger_count` events arrive within `trigger_window`.
- **Opt-in suppression** — for diagnostics reachable from attacker-amplifiable paths, [`report_event_suppressed`](../logging/incidents.md#rate-limited-reporting--report_event_suppressed) files at most one event per `(category, key)` per window. On public, amplifiable categories pass `fail_open=False` and a `budget=` — the default fails **open** (files unsuppressed) during a Redis outage, and per-key suppression alone does not bound unbounded distinct keys.
- **Pruning** — old low-level events are removed after `INCIDENT_EVENT_PRUNE_DAYS`.

### Event Categories

Categories are hierarchical strings using `:` as separator. The rule engine matches on exact category.

| Category Pattern | Source | Description |
|-----------------|--------|-------------|
| `ossec:alert` | OSSEC | IDS/HIDS alerts from OSSEC |
| `login:unknown` | Auth | Login attempt with unknown username |
| `login:failed` | Auth | Failed password for known user |
| `security:bouncer:block` | Bouncer | Bot blocked by risk scoring |
| `security:bouncer:monitor` | Bouncer | Suspicious bot placed on watch |
| `security:bouncer:honeypot` | Bouncer | POST to decoy/honeypot page |
| `security:bouncer:campaign` | Bouncer | Coordinated bot campaign detected |
| `security:bouncer:token_invalid` | Bouncer | Invalid/replayed/expired token |
| `system:health:runner` | Health | Dead job runner detected |
| `system:health:scheduler` | Health | Missing scheduler process |
| `system:health:tcp` | Health | High TCP connection count |
| `system:health:cpu` | Health | CPU threshold exceeded |
| `system:health:memory` | Health | Memory threshold exceeded |
| `system:health:disk` | Health | Disk threshold exceeded |
| `system:health:aws_versions` | Health | AWS managed-service major version drift (opt-in) |
| `system:health:infra_drift` | Health | Fleet drift — serving nodes vs. the recorded topology (opt-in) |
| `api_error` | App | Application error (default category) |
| `invalid_password` | Auth | Wrong password for known user |
| `totp:login_failed` | Auth | TOTP MFA failure |
| `totp:login_unknown` | Auth | TOTP attempt for unknown user |
| `passkey:login_failed` | Auth | Passkey authentication failure |
| `rate_limit:api` | API throttle | Global per-identity throttle engaged (DM-042) |
| `traffic:concentration` | Incident cron | One identity dominating traffic (DM-042) |
| `traffic:ws_connect` | Realtime | Per-IP websocket connect-rate storm (DM-042) |
| `traffic:ws_maxconn` | Realtime | Identity exceeded concurrent websocket cap (DM-042) |
| `auth:redirect_allowlist_unusable_entry` | OAuth `/begin` | A **deployment** redirect-allowlist entry (`ALLOWED_REDIRECT_URLS` or `AUTH_HANDOFF_ALLOWED_URLS`) can never match — operator config bug. Level 3, suppressed per source per hour, fail-open |
| `auth:redirect_allowlist_tenant_entry_unusable` | OAuth `/begin` | A **tenant** `Group.metadata["allowed_redirect_urls"]` entry can never match. Level 1, suppressed per `group:<pk>` per hour, budgeted (25 groups/h), fail-closed |
| `auth:oauth_redirect_refused` | OAuth `/begin` | A `redirect_uri` matched no allowlist source. Level 3, suppressed per host per hour, budgeted (50 hosts/h), fail-closed |

The three redirect-allowlist categories are Redis-suppressed via
`incident.report_event_suppressed` — see
[OAuth › redirect allowlist incidents](../account/oauth.md#redirect-allowlist-incidents).

### Event Levels

| Level | Meaning | Typical Use |
|-------|---------|-------------|
| 1-4 | Debug/Info | Logged but rarely acted on |
| 5-6 | Notice | Normal operational events |
| 7-8 | Warning | Suspicious activity, soft threshold |
| 9-10 | High | Confirmed malicious or system failure |
| 11-12 | Critical | Active attack or critical outage |
| 13-15 | Emergency | Requires immediate response |

Events at or above `INCIDENT_LEVEL_THRESHOLD` (default: 7) automatically create an incident even without a matching rule.

## 2. Rule Engine

Rules match incoming events and determine what happens next. The rule engine is the brain of the security pipeline.

### RuleSet

A RuleSet groups one or more Rules together with a handler chain. When an event arrives, the engine finds matching RuleSets by category and evaluates their rules.
The governed aggregate calls its human-readable field `name`; RuleSet has no
separately persisted `description`. Its condition combiner is the canonical
`match_by` integer choice, not `match_type`. The Admin Security schema rejects
both non-fields explicitly.

The packaged Admin v2 Security workspace is a strict client of
`services.admin_security` schema version 3. The `schemas` section publishes a
bounded typed object schema for every action, including optimistic revision and
independent catch-all confirmation inputs. The IPSet list projects only
desired/observed status, generation, observation cutoff, and bounded captured
expected/responded/succeeded/failed/missing host IDs. A direct `ipset_id`
detail adds CIDR data, source URL, sync errors, and the retained checked proof
plane while its source credential is scrubbed. Direct recommendation detail
includes its frozen addresses, validation reasons, errors, and prior block
state.

`verified` is derived only from a complete, internally consistent proof: the
exact sorted host roster and incarnations, desired set
identity/presence/count/digest, generation fence and fingerprint, and one
matching direct observation per host. When a checked-execution receipt is
present, its roster and every
per-host semantic result must match too. A bare `ok`, missing receipt fields,
duplicates, contradictions, anomalies, or partial hosts can never be promoted
to verified. The bounded IPSet list projection strips the proof internals and
never synthesizes responded/succeeded hosts; it returns a safe partial,
missing, stale, or unavailable status instead. Authorized direct detail exposes
the retained checked proof for investigation without changing that status.

Collector exceptions become stable `collector_unavailable` envelopes. Action
state exceptions become stable typed error codes/messages. Keep this boundary
server-side: adding a browser feature is never a reason to expose an internal
row or teach JavaScript to interpret firewall receipts.

```python
from mojo.apps.incident.models import RuleSet

ruleset = RuleSet.objects.create(
    name="SSH Brute Force",
    category="ossec:alert",
    priority=5,                    # lower = checked first
    handler="block://?ttl=3600",   # what to do on match
    bundle_by=RuleSet.BundleBy.SOURCE_IP,
    bundle_minutes=30,             # group events into one incident
    match_by=RuleSet.MatchBy.ANY,  # ANY rule matches = RuleSet matches
)
```

### Rule (Field Matcher)

Each Rule checks one field on the event. Multiple rules in a RuleSet combine with AND (match_by=ALL) or OR (match_by=ANY).

```python
from mojo.apps.incident.models import Rule

Rule.objects.create(
    parent=ruleset,
    field_name="rule_id",          # check event.metadata['rule_id'] or event.rule_id
    comparator="==",
    value="5758",
    value_type="str",
    is_required=1,
)
```

### Comparators

| Comparator | Description | Example |
|-----------|-------------|---------|
| `==`, `eq` | Equality | `field_name="level"`, `value="10"` |
| `>` | Greater than | `field_name="risk_score"`, `value="80"` |
| `>=` | Greater or equal | `field_name="level"`, `value="8"` |
| `<` | Less than | |
| `<=` | Less or equal | |
| `contains` | Substring match | `field_name="http_path"`, `value=".php"` |
| `regex` | Safe-subset regex match (case-insensitive) | `field_name="hostname"`, `value="^node-[A-Z0-9]+$"` |

Governed regex is capped at 256 pattern characters and a 4096-character
subject. The accepted subset preserves simple literals, character classes,
anchors, and safe repetition; for example, `^node-[A-Z0-9]+$`. An escaped pipe
or a pipe in a class remains a literal (`\\|` or `[|]`), not alternation.

Validation rejects every unescaped alternation, every capturing or flag-scoped
group, assertions, backreferences, nested/group repetition, and unknown parser
operations. It also rejects multiple repetitions whose case-insensitive
character domains overlap or cannot be proved disjoint—even when literals
separate them (for example, `a*aa*aa*$`). The overlap check includes Python's
special Unicode `IGNORECASE` equivalences. This subset applies to server-marked
governed policies. Markerless legacy policies retain their established
comparator and regex behavior after upgrade; replacing one through the
governed action API deliberately opts it into this stricter contract.

### Value Types

The `value_type` field controls how both the event field and the comparison value are cast before comparison:

| Type | Cast | Notes |
|------|------|-------|
| `str` | `str()` | Default. String comparison. |
| `int` | `int()` | Numeric comparison for levels, scores, counts |
| `float` | `float()` | Decimal comparison |
| `bool` | `bool()` | Boolean comparison |

If casting fails, the rule does not match (returns False).

### Field Resolution

When checking a rule, the engine looks for the field in this order:
1. `getattr(event, field_name)` — authoritative model fields (level, category,
   source_ip, etc.)
2. `event.metadata.get(field_name)` — fallback for custom metadata when the
   model field is absent or `None`

The optional `metadata.` prefix is stripped before lookup. Metadata therefore
supports custom detector fields without being able to shadow an Event model
column that already has a value.

### Matching Flow

```python
# How events are matched to rules:
ruleset = RuleSet.check_by_category(category="ossec:alert", event=event)
# 1. Find all RuleSets where category matches
# 2. Order by priority (ascending — lower = first)
# 3. Skip disabled rulesets (metadata.disabled=True)
# 4. For each: evaluate rules (ALL must match, or ANY must match)
# 5. Return first matching RuleSet, or None
```

### Bundling

When a RuleSet matches, the engine decides whether to create a new incident or bundle into an existing one.

**Bundle By** controls the grouping key:

| Value | Constant | Groups events by |
|-------|----------|-----------------|
| 0 | `NONE` | Never bundles — each event = new incident |
| 1 | `HOSTNAME` | Same server hostname |
| 4 | `SOURCE_IP` | Same source IP (most common for security) |
| 3 | `MODEL_NAME_AND_ID` | Same model type + ID |
| 9 | `SOURCE_IP_AND_HOSTNAME` | Same IP + same server |

**Bundle Minutes** controls the time window. If a matching incident exists within `bundle_minutes` of the current event, the event is added to that incident instead of creating a new one.

Example: `bundle_by=SOURCE_IP, bundle_minutes=30` means "group all events from the same IP into one incident, as long as they arrive within 30 minutes of each other."

## 3. Handlers

Handlers define what happens when a rule matches. The public policy contract is
an ordered array of typed objects. `services.rule_validation` validates it and
compiles the accepted values into the legacy comma-separated
`RuleSet.handler` storage column; callers never submit handler URLs.

```json
[
  {"type": "block", "ttl_seconds": 3600, "fleet_wide": true},
  {"type": "ticket", "priority": 9, "status": "open", "category": "security"},
  {"type": "notify", "permission": "manage_security"}
]
```

### Handler Types

| Type | Accepted arguments | Action |
|---|---|---|
| `block` | `ttl_seconds` 300–604800; optional `fleet_wide=True` (false is rejected) | Temporarily blocks the event's source address and records the action; enforcement broadcasts fleet-wide |
| `ticket` | `priority` 1–10; `status` `open`/`new`; bounded `category`; optional, mutually exclusive `maestro` or `board_id` | Creates a Ticket linked to the incident, optionally reported to Maestro |
| `notify`, `email`, `sms` | `permission`: `manage_security` or `security` | Notifies active users with the selected global permission; email/phone verification still applies |
| `resolve` | `status` `resolved`/`closed`; optional note up to 160 characters | Resolves or closes the incident |
| `ignore` | no arguments and no sibling handlers | Explicitly performs no action |

The array caps at eight entries. `rule_validation.public_schema()` and the
Admin Security `schemas` section publish the handler roster, arguments, and
bounds.
Arbitrary recipients, permanent blocks, raw handler URLs, Python/job targets,
and LLM handlers are refused by the governed writer. A server-marked governed
RuleSet revalidates the whole aggregate before publishing. Markerless legacy
rows keep their established handler chains and publish jobs durably labelled
`execution_mode=legacy`; they enter the strict schema only after an explicit
complete inactive replacement and separate activation.

`geo.block()` keeps its bool-compatible signature. Its checked companion
re-observes an already-desired block without incrementing `block_count`, so
stale fleet state cannot be mistaken for idempotent success.
Never use `block` for health events; health issues are infrastructure problems,
not attacks.

### Handler Execution

Handlers execute asynchronously via the job queue. When a rule matches:

1. An incident is created (or existing incident is found via bundling)
2. Each handler in the chain is published as a separate async job. Governed
   policy stamps `execution_mode="governed"`,
   `handler_schema="incident.governed_handler"`, and
   `handler_schema_version=1`; markerless policy stamps
   `execution_mode="legacy"` and preserves its established raw handler.
3. The worker revalidates governed handlers against the current schema. Legacy
   jobs, including markerless jobs queued before `execution_mode` existed,
   follow the bounded compatibility path.
4. Handler execution is recorded in `IncidentHistory`
5. Failures are logged but do not block other handlers in the chain

## 4. Incidents

An Incident is a correlated group of events that represents a single security issue.

### Lifecycle

```
     new ──→ investigating ──→ resolved
      │           │                │
      │           ▼                │
      └────→  ignored  ◄──────────┘
```

| Status | Meaning |
|--------|---------|
| `new` | Just created, no action taken yet |
| `investigating` | Human or LLM is actively reviewing |
| `resolved` | Issue addressed, no further action needed |
| `ignored` | False positive or acceptable risk |

### Incident Fields

| Field | Description |
|-------|-------------|
| `status` | Current lifecycle status |
| `priority` | 1-10 (derived from highest event level) |
| `category` | Copied from triggering event category |
| `scope` | `"global"` or `"group"` |
| `details` | Description from triggering event |
| `source_ip` | IP from triggering event |
| `hostname` | Server from triggering event |
| `rule` | FK to the RuleSet that matched (nullable) |
| `event_count` | Number of bundled events |

### Incident History

Every state change is recorded in `IncidentHistory` — status changes, handler executions, LLM actions, manual notes. This provides a full audit trail.

### Merging

Duplicate incidents can be merged via the `merge` POST_SAVE_ACTION. The target incident absorbs all events and history from the source.

### LLM Analysis (POST_SAVE_ACTION)

The `analyze` action triggers deep LLM analysis on an incident — finding related incidents, proposing merge candidates, and creating a new (disabled) RuleSet for human approval. It runs asynchronously via the job queue.

```python
# How the action is triggered via REST:
# POST /api/incident/incident/<id>  {"analyze": 1}

# Programmatically:
incident.on_action_analyze(None)
```

**Guard behavior:**
- Returns `{"status": False, "error": "<safe_code>"}` when the exact
  `incident_analysis` policy route is not ready (including stop, policy, or
  exact credential failure).
- Coalesces concurrent clicks onto one active durable attempt. A later click
  after success/terminal state creates a fresh logical attempt.
- Does not change incident status merely because analysis was requested.
  `metadata.analysis_in_progress` becomes true only after active work exists,
  remains true across retryable deliveries, and clears on success or terminal
  failure.

**Result storage:** When analysis completes, the agent's final summary is stored in `incident.metadata["llm_analysis"]["summary"]` (truncated to 3000 characters) and a `handler:llm` entry is added to `IncidentHistory`.

## 5. Tickets

Tickets are actionable work items created by governed `ticket` handlers or the
LLM agent.

### Structure

| Field | Description |
|-------|-------------|
| `title` | Short description |
| `note` | Detailed description or analysis |
| `status` | `open`, `in_progress`, `resolved`, `closed` |
| `priority` | 1-10 |
| `category` | Optional grouping |
| `incident` | FK to related incident |
| `assignee` | FK to assigned user |
| `metadata.llm_enabled` | Boolean — if True, human replies trigger LLM re-invocation (legacy `llm_linked` honored as an alias) |
| `metadata.requires_approval` | Boolean — set on tickets carrying a pending action note, for UI filtering |

The LLM is **opt-in per ticket** via two `POST_SAVE_ACTIONS`: `enable_llm`
(sets the flag and immediately invokes the agent with the full thread) and
`disable_llm`. Tickets the agent creates itself arrive with `llm_enabled`
already set.

### Ticket Notes

Notes are threaded comments on a ticket. When a ticket is LLM-enabled, adding a note (that doesn't start with `[LLM Agent]`) triggers the LLM agent to review and respond.

A note may instead carry **structured action metadata** — an `action` block
proposing something (rendered as Approve/Deny buttons) or an
`action_response` answering it, which dispatches a registered handler
deterministically (activate the proposed rule, execute the block, …) with no
LLM round-trip. See [Ticket Actions](ticket_actions.md) for the schema,
dispatch guards, and built-in handlers.

## 6. LLM Security Agent

The LLM agent provides autonomous security triage through the guarded incident
dispatch service. It is no longer selectable as a RuleSet handler: the
governed handler schema rejects `llm://` along with arbitrary executable
targets.

### How It Works

1. An eligible unmatched high-level event or the bounded new-incident sweep calls `llm_dispatch.claim_incident()`
2. The durable attempt publishes a job with `event_id`, `incident_id`, and optional `ruleset_id`
3. Agent receives the event context + any custom `agent_prompt` from the RuleSet
4. Agent runs an investigation loop (up to 15 tool calls)
5. Agent takes action (block IPs, create tickets, update incidents, send alerts)
6. Agent can persist learnings to `RuleSet.metadata.agent_memory` for future invocations

### Configuration

| Setting | Default | Description |
|---------|---------|-------------|
| `LLM_HANDLER_API_KEY` | None | Platform credential used only by routes declaring `credential: "handler"`; never fallback for an admin route. Settable from the built-in Admin's Assistant setup. |
| `LLM_HANDLER_MODEL` | (auto-detect suggestion) | Legacy picker/helper input; guarded calls use the exact model owned by their safety-policy route |

If the policy-selected credential is absent, the guard returns the safe
`credential_missing` code. Managed incident attempts retry within their bound
and then terminalize; they do not remain indefinitely investigating.

Both settings are read at invocation time (not at startup), so changes take effect on the next LLM job without a server restart.

**Dependency:** The LLM agent requires the `anthropic` Python package (`anthropic>=0.52.0`), which is included as a framework dependency.

### Remote agent access (MCP)

A separate credential surface, off by default and unrelated to the keys above. `ASSISTANT_MCP_ENABLED` opens `/api/assistant/mcp` to remote AI clients; it is switched from the built-in Admin's Assistant setup only (catalog-protected, so `/api/settings` and every other generic writer refuse it) and is re-read on every request, so closing it takes effect immediately on every node.

The credentials are **OAuth grants, never API keys**: a client signs in through this installation's own sign-in page and receives an access token confined to the resource it consented to, plus a rotating refresh token. Two kinds exist, chosen by the consented scope: `mcp` reaches the tool door alone, and `api` — full REST access as that person — reaches every endpoint their own session token reaches, and nothing outside the API root. An `api` grant is therefore equal to a session token in reach, not more: it widens no permission, it honours the same step-up (`requires_fresh_auth`) rules, and it is revocable from the Admin at any time. A credential it mints in turn — an API key, say — is a separate credential with its own lifetime and is revoked separately, exactly as one minted from a browser session would be. Every active grant is listed in the Assistant setup view — client, operator, connected, last used, expiry — and the owner can disconnect one or all of them. Revocation randomises every column a live credential resolves through, so the access token is refused at the door and the refresh token at the token service on their next use. Switching the door off makes grants dormant rather than revoked: they stop working and stay listed.

What lands in the audit trail: `oauth:grant_created` and `oauth:grant_revoked` user-log lines per grant, and an `admin_settings` "Assistant setup changed" incident event (level 5) for the switch and for each revocation, keyed per grant id so the hourly suppression cannot swallow a second one.

The setup view also carries an owner-only self-check that fetches this installation's own public address and reports the HTTP status it answered with — a status-code oracle for the operator's **own** hostname, behind a superuser-only read, throttled by a 60-second Redis cache. Redirects are never followed. When Redis is unavailable the throttle is lost, not the refusal.

See [the OAuth authorization server](../../web_developer/account/oauth_server.md) for the flow and [the Admin panel docs](../account/admin_portal/assistant.md#remote-agent-access) for the switch, the nginx requirement and revocation.

### Available Tools

The standard triage agent (`execute_llm_handler`) has 16 tools. The analysis agent (`execute_llm_analysis`) has all 18 — the 16 base tools plus 2 analysis-only tools.

**Investigation:**

| Tool | Description | Triage | Analysis |
|------|-------------|--------|----------|
| `query_events` | Search recent events by category, IP, hostname, time window | Yes | Yes |
| `query_event_counts` | Aggregate event counts grouped by category | Yes | Yes |
| `query_ip_history` | Look up GeoLocatedIP record — threat level, block history, country | Yes | Yes |
| `query_related_incidents` | Find other incidents from same IP or category | Yes | Yes |
| `query_incident_events` | List all events bundled into an incident | Yes | Yes |
| `query_open_incidents` | Query open/new/investigating incidents, filtered by category | No | Yes |

**Action:**

| Tool | Description | Triage | Analysis |
|------|-------------|--------|----------|
| `update_incident` | Change status to investigating/resolved/ignored + add note | Yes | Yes |
| `block_ip` | Block IP fleet-wide with TTL and reason | Yes | Yes |
| `create_ticket` | Create ticket for human review with priority | Yes | Yes |
| `update_ticket` | Update an existing ticket's status/priority/assignee | Yes | Yes |
| `add_note` | Add investigation note to incident history | Yes | Yes |
| `add_ticket_note` | Append a note (with optional incident reference card) to an existing ticket | Yes | Yes |
| `send_alert` | Send email/SMS/notify to specific targets | Yes | Yes |
| `request_approval` | Post a structured Approve/Deny action note instead of acting directly — see [Ticket Actions](ticket_actions.md) | Yes | Yes |
| `merge_incidents` | Merge related incidents into a target incident | No | Yes |

**Configuration:**

| Tool | Description | Triage | Analysis |
|------|-------------|--------|----------|
| `create_rule` | Validate typed handlers/rules and create an inactive aggregate; its review ticket binds the revision and activation/deletion confirmations | Yes | Yes |
| `suggest_rule_update` | Prevalidate a complete inactive replacement instead of duplicating a policy; opens a revision-bound `incident.rule_update` approval | Yes | Yes |
| `update_rule_memory` | Persist learnings to RuleSet metadata for future invocations | Yes | Yes |

**Analysis-only tool details:**

`merge_incidents` — Takes `target_incident_id` (int) and `incident_ids` (list of ints). Moves all events from the source incidents into the target and deletes the sources. Only merges incidents with the same `category`; already-resolved or ignored incidents are excluded automatically.

`query_open_incidents` — Takes optional `category` (string) and `limit` (int, max 100, default 50). Returns incidents in `new`, `open`, or `investigating` status with event counts. Used to identify merge candidates across the incident backlog.

### Tool Deduplication

`create_ticket` — Deduplication runs in two layers before creating a new ticket:

1. **Same-incident check** — If an open, `llm_linked` ticket already exists directly on the incident, the tool appends a `TicketNote` and an incident history entry to that ticket instead of spawning a duplicate.
2. **Same-category check** — If no ticket exists on the incident itself, but another open `llm_review` ticket is linked to a different incident in the same `incident.category`, the tool appends findings to that ticket instead. The note includes the related incident number and title so the human reviewer can see the full context.

In both dedup cases the tool response includes `deduplicated: true`. The agent's system prompt also receives an "Open Tickets for This Category" section listing up to 10 open tickets for the same category, with explicit instructions to prefer `add_ticket_note` over `create_ticket` when a matching ticket already exists.

`add_ticket_note` — Accepts an optional `incident_id` parameter. When provided, the tool automatically appends a clickable incident reference card to the note's context references, linking the note back to the specific incident that triggered it. This is the preferred approach when the LLM is adding findings from a new incident to an existing ticket.

`create_rule` — Before creating a new `RuleSet`, the tool validates the complete
typed policy, computes a canonical signature from `category | compiled typed
handlers | sorted rule conditions`, and compares existing `llm_proposed`
RuleSets in the same category. An active proposal is skipped only when both its
signature and canonical threshold/bundle policy match. A pending same-category
proposal receives an occurrence-count bump only when that policy matches; a
different policy gets its own RuleSet and approval ticket so it remains
reviewable. Legacy metadata-only threshold aliases do not participate in this
comparison because they are not runtime policy. If a matching pending rule's
approval ticket has been closed, a fresh ticket is opened on the existing
RuleSet. Raw `handler` input is rejected with `raw_handler_not_allowed`.

### LLM-Proposed Rule Thresholds

The incident agent's `create_rule` tool accepts `min_count` and
`window_minutes` as aliases for the canonical `RuleSet.trigger_count` and
`RuleSet.trigger_window` fields. New proposals persist those model fields at
creation time; the aliases are not copied into `RuleSet.metadata`. The approval
note displays both the operative threshold and the bundle window, so reviewers
see the policy that approval will activate.

Both aliases must be positive integers, and `window_minutes` requires
`min_count`. A multi-event threshold (`min_count > 1`) is rejected unless
`bundle_by` is a non-boolean integer from the `RuleSet` choices and is not
`NONE`, `bundle_minutes` is positive, and the bundle window is at least as long
as `window_minutes`. This ensures the requested number of events can remain on
one incident long enough to reach the threshold. Calls that fail validation
return the tool's normal `{ok: false, error: ...}` result without creating a
partial RuleSet or approval ticket.

Proposals created before this contract may have `metadata.min_count` or
`metadata.window_minutes` while their canonical trigger fields are null. Those
legacy rows are not promoted automatically: null trigger fields can also be an
intentional first-event policy, and changing an active rule can re-arm a
pending incident. Audit such `llm_proposed` RuleSets explicitly, compare their
proposal history with current operator intent, and set `trigger_count` /
`trigger_window` manually when remediation is appropriate.

### Agent Memory

Each RuleSet can have an `agent_memory` field in its metadata. The agent reads this at the start of each invocation and can update it with learnings. This provides continuity across invocations — the agent remembers patterns it has seen before for this rule type.

### Custom Agent Prompts

Add an `agent_prompt` field to a RuleSet's metadata to give the agent rule-specific instructions:

```python
ruleset.metadata = {
    "agent_prompt": "This rule fires on SSH brute force. Check if the IP has been seen before. If more than 3 incidents from this IP in 24h, block for 24h instead of 1h.",
    "agent_memory": ""  # Agent will populate this
}
ruleset.save()
```

### Ticket Re-Invocation

When a ticket is LLM-enabled (`metadata.llm_enabled`, legacy `llm_linked` alias honored) and a human adds a note, the full conversation history is sent back to the agent. This allows humans to:
- Ask the agent to investigate further
- Approve actions the agent proposed
- Give the agent new instructions

The agent's response is posted as a new `[LLM Agent]` note on the ticket.

### Deep Analysis Mode (`execute_llm_analysis`)

In addition to the real-time triage agent, there is a separate **analysis job** designed for manual on-demand investigation of an incident. It is triggered by the `analyze` POST_SAVE_ACTION on Incident (see section 4).

**Entry point:** `mojo.apps.incident.handlers.llm_agent.execute_llm_analysis`

**Job payload:** `{"incident_id": <int>}`

**How it differs from triage:**

| Aspect | `execute_llm_handler` (triage) | `execute_llm_analysis` (analysis) |
|--------|-------------------------------|-----------------------------------|
| Trigger | Eligible high-level event or bounded new-incident sweep | Manual — admin POST `{"analyze": 1}` |
| Prompt | `TRIAGE_PROMPT` — classify, triage, act fast | `ANALYSIS_PROMPT` — deep pattern analysis |
| Tools | 16 base tools | 18 tools (includes `merge_incidents`, `query_open_incidents`) |
| Pre-loaded context | Event + incident metadata | Full event list (up to 50) + related open incidents (up to 20) |
| Result | Ticket + history note | `incident.metadata["llm_analysis"]["summary"]` + history note |

**ANALYSIS_PROMPT workflow:** The agent is instructed to follow this sequence:
1. Preserve the current status while gathering context; change it only for a real assessment
2. Review pre-loaded events and related open incidents
3. Use `query_open_incidents` to find all open incidents in the same category
4. Merge clearly related incidents using `merge_incidents`
5. Identify the pattern and check existing rules to avoid duplication
6. Create a new disabled RuleSet via `create_rule` with proper bundling
7. Resolve the merged incident with a note explaining the new rule
8. Summarize: how many merged, what rule was proposed, what pattern it covers

**Merge constraints enforced by `ANALYSIS_PROMPT`:**
- Only merge incidents with the same category
- Only merge if the pattern is clearly the same underlying cause
- Do not merge already-resolved or ignored incidents
- Always set `bundle_by` and `bundle_minutes` on any new rule to prevent future duplicates

**Context pre-loading:** Before the agent loop starts, `_build_analysis_message` fetches the 50 most recent events on the incident and up to 20 related open incidents in the same category. This avoids round-trip tool calls for information the agent almost always needs.

## 7. Enforcement — IP Blocking & Firewall

### Single IP Blocking

When a `block://` handler fires:

1. `GeoLocatedIP.block_checked()` validates/canonicalizes IPv4 and acquires the global desired-state lease before any desired write.
2. It advances the IP/permanent Redis fences, then a short row-lock transaction writes desired state, increments `firewall_generation`, and leaves `firewall_pending=True`.
3. It releases the global lease before checked network/broker I/O. The request targets one compatible runner per hostname and binds desired fingerprints, fences, and the selected heartbeat `started` incarnation. Each host briefly reacquires the desired lease before and after normalizing under its root-broker host lock.
4. Matching host observations plus a generation-CAS update clear pending state and stamp `firewall_observed_at` only after every expected host proves the exact semantic result. Partial/unknown results retain the tombstone and bounded `firewall_sync_error`.
5. Only a verified, still-owned result writes success history/metrics or resolves the incident. Already-desired blocks are re-observed without incrementing `block_count`.

### Unblocking

Automatic: `sweep_expired_blocks` calls `unblock_checked()` for expired rows.
Direct-rule absence and the permanent aggregate must both verify fleet-wide;
partial/unknown removal remains a durable pending absence tombstone and does
not increment the sweep success count.

Manual: Via GeoLocatedIP POST_SAVE_ACTIONS (`unblock`, `whitelist`).

### IPSets (Bulk Blocking)

IPSets block large sets of IPs using kernel-level ipset (much faster than individual iptables rules). Used for country blocks, abuse lists, etc.

```python
from mojo.apps.incident.models import IPSet

ipset = IPSet.objects.create(
    name="country_cn",
    description="Block all Chinese IPs",
    source_url="https://example.com/cn-cidrs.txt",
)
result = ipset.enable()  # explicit, checked lifecycle operation
```

The `refresh_ipsets` cron fetches CIDRs from source URLs weekly and syncs to all servers.

**Cache-only rows:** `tor_exits` and `blocklist_de` are `IPSet` rows created with
`is_enabled=False` — they exist purely as a geoip-detection cache (see
[account/geoip.md](../account/geoip.md#threat-list-caches-tor-exit-list-blocklistde))
and are excluded from `refresh_ipsets`. They're kept warm by the separate
`refresh_threat_lists` cron and can never be enabled: the REST `enable` action
rejects them (400) and `sync()` hard no-ops for them even if the flag is
force-set. Hourly/startup `sync_firewall` still reconciles each row as a durable
absence tombstone so kernel drift is removed; it never loads the cached CIDRs.

### Firewall Reconciliation (`sync_firewall`)

`sync_firewall` reconciles **the kernel of the node it runs on** against DB truth. Every node needs its own run: iptables/ipset state is lost on restart, and no other node can repair it.

It is reached through these readiness-gated paths:

- **Hourly, once per available expected hostname.** The cron joins
  `FIREWALL_EXPECTED_HOSTS` to ready `firewall_reconcile: 1` runners consuming
  `firewall` and directly queues its deterministic selected runner for each host.
  This is the same selection checked execution uses, so a second runner sharing
  that kernel cannot win the host lock and publish the wrong incarnation.
- **At engine start or readiness recovery, box-direct.** `asyncjobs.on_engine_start` (registered by the incident `AppConfig`) sets a force flag and publishes a forced reconcile to its own runner's channel after broker readiness and expected membership pass. Durable markers make each startup/recovery transition idempotent for that runner incarnation.

The hook publishes rather than reconciling inline because every firewall write goes through the root-owned broker, which refuses outside a JobEngine execution context — and a startup hook has none.

**Propagation boundary — state it plainly:** a node reconciles hourly only if it
runs an enrolled, ready jobs runner consuming `firewall` and its own box-direct
channel, and belongs to `FIREWALL_EXPECTED_HOSTS`. With
`JOBS_HOSTNAME_CHANNEL = False` direct addressing is unavailable and the runner
does not advertise firewall capability. This also applies to dedicated Sites
runners; see [enrollment and runner configuration](../deploy/firewall.md).
Healthy expected hosts can repair while another expected host is unavailable,
but that subset cannot finalize fleet truth.

**Exact reconciliation:** every run bounds the complete desired-row roster and
builds canonical plans before its first firewall write. Unsupported rows are
quarantined per object; they stay pending/error while valid sibling plans
continue. The run observes, repairs, and re-observes the permanent set
(including empty membership), every valid IPSet row (enabled presence plus
disabled/cache tombstones), every valid active TTL direct rule, and every valid
pending direct-rule absence. There is no skip-unchanged path: the last-sync key
is evidence of one host's observed valid generation, not permission to omit
observation.

**Performance:** enabled sets use one `ipset restore` atomic swap rather than
one process per CIDR. Lists are sorted/deduplicated canonical IPv4 networks and
bounded to 250,000 entries. Empty desired sets are actively normalized.

**Two-phase desired generations.** A token-owned global Redis lease serializes
only constant-size generation reads and batched fence allocation/revalidation.
The bounded DB row scan, per-object canonicalization, checked transport, and
root-broker I/O all occur outside that lease. Full reconciliation retains the
per-host lock around local kernel operations, then briefly reacquires the global
lease to reject stale truth before publishing. Contention, lease expiry,
and unverified observations raise into JobEngine's durable exponential retry
with jitter; oversized plans fail terminally until repaired. None is a
successful completion. Every release
is compare-and-delete. Fleet aggregation likewise brackets its per-row CAS
writes with short batched generation checks; superseded publication
pessimistically re-marks the plan pending before retry.

The hourly, startup, and aggregator jobs use `max_retries=8`, a base-2 backoff
capped at 300 seconds, and a 7,200-second expiry. JobEngine applies 0.8–1.2x
jitter to each retry delay. A falsey handler return would complete the job, so
uncertain reconciliation deliberately raises instead.

**Redis keys are per HOST, not per runner** — two engines on one box share one kernel firewall:

| Key | Purpose |
|---|---|
| `mojo:sync_firewall:last_sync:<host>` | This host's valid-generation observation marker, TTL 7200s; quarantined rows remain separate |
| `mojo:sync_firewall:force:<host>` | Pending forced reconcile, set by the startup hook |
| `mojo:sync_firewall:lock:<host>` | The reconcile lock above |
| `mojo:firewall:desired-state-lock` | Short global lease for desired snapshot/fence and post-I/O revalidation/finalization; never held across broker I/O |
| `mojo:firewall:desired-state-generation` | Monotonic fleet generation advanced atomically with every desired fence write |
| `mojo:firewall:fence:<kind>:<identity>` | Monotonic desired-state fence for an IP, IPSet, or permanent aggregate |
| `mojo:firewall:observation:<kind>:<identity>:<fence>:<host>` | Host-scoped matching observation including heartbeat `started`, TTL 7200s |

**Generation fencing:** after network waits, the run compares the bounded
desired generation, Redis fences, fingerprints, and lease ownership again.
Per-object shared finalization uses `modified` or `firewall_generation` CAS
predicates. A stale mismatch preserves pending/error state, suppresses the host
marker, and does not clear the force token. Quarantined rows remain individually
pending but do not suppress observations, aggregation, or verification for
valid siblings.

Broker transport failures are host-wide, not object-local. Stable client codes
`broker_timeout`, `broker_start_failed`, `broker_malformed_response`, and
`broker_invalid_response` (plus broker-returned `broker_*` and `host_busy`)
raise `FirewallSyncRetry` immediately after the permanent, IPSet, or IP call
that returned them. No later snapshot, object, observation, or aggregate publish
runs in that attempt. Transient timeouts, start failures, and host contention
use durable backoff; wrong-user, missing/malformed broker, unsafe installation,
permanent-name mismatch, and invalid expected-fleet configuration are terminal
structural failures (`retryable=False`). A later readiness recovery queues a
fresh repair. A semantic mismatch without one of those codes remains
object-local and valid siblings continue.

The hourly/startup job proves only the kernel on the host where it runs. It
writes a TTL-bounded observation and advances only that host's marker; it never
clears shared object truth by itself. The aggregator re-reads the exact current
configured expected roster and clears a GeoLocatedIP/IPSet pending error only
when every expected host is available and its observation matches the same
fingerprint and fence. Aggregate jobs coalesce by desired generation on the
`firewall` channel. A synchronous
checked action result (`status="verified"`, `ok=true`, and, for a
GeoLocatedIP, `owned=true`) applies the same exact-host proof directly.

### Upgrade notes

Apply account migration `0054_geolocatedip_firewall_reconciliation` before the
new code serves traffic. It adds the four firewall reconciliation fields,
marks every historically firewall-touched or whitelisted GeoLocatedIP row
pending, and resets every legacy IPSet to unverified state. The migration
depends on incident migration `0043_incidentllmattempt` so both model states
exist before that cross-app reset; it does not claim
that old best-effort broadcasts were observed. Unsupported legacy rows receive
a bounded quarantine error rather than blocking valid IPv4 repair.

Declare the complete `FIREWALL_EXPECTED_HOSTS` fleet and enroll every host, then
roll a v2 job engine with current `firewall_reconcile: 1` readiness to at least
one runner on every expected hostname. An old-only or unready expected host
remains unavailable; healthy peers can receive checked repair, but their result
cannot verify the complete fleet. After the fleet is ready,
run reconciliation on every host and use `ipset.sync` (or the GeoLocatedIP
checked action) when an operator needs a retained exact fleet result.

Preflight legacy desired data before this upgrade. Firewall state accepts only
canonical IPv4. Migration/reconciliation quarantines an invalid or IPv6 Geo
row or an IPSet with an invalid/reserved name, any name without atomic-swap
suffix room, or an enabled set with malformed or IPv6 CIDRs or more than 250,000
networks while valid rows continue. Disabled historical sets validate only the
safe name and produce absence tombstones without loading old member data.
Migration also forces a quarantined legacy IPSet disabled. Quarantined objects
remain pending/error and cannot verify until repaired;
valid siblings still receive host observations and can become verified. The
configured `FIREWALL_BLOCKED_IPSET_NAME` is dynamically reserved too; an IPSet
with that name is quarantined so it cannot overwrite the permanent aggregate.
The privileged broker derives that identity from root-owned
`/etc/mojo-firewall-broker.json`; missing enrollment or broker configuration
makes it unavailable. Enrollment defaults the permanent name to `mojo_blocked`.
The application setting is only an equality assertion, so a
mismatch refuses before mutation and cannot redefine the broker namespace.
Operator IPSet operations also reject the entire framework-reserved `mojo_*`
namespace independently in the broker, including absence/removal operations.
Resolve legacy collisions before relying on the immutable-name and no-delete
lifecycle.

### Firewall Requirements

- Runs on Linux with iptables/ipset installed
- Job workers run as `ec2-user`; sudo permits only the root-owned broker with an empty argument vector
- IPv4 only; IPv6 is refused with `unsupported_family` before desired-state writes
- The broker accepts a closed semantic JSON grammar, constructs argv/stdin itself, and bounds inputs, outputs, and child timeouts

### MojoSec broker-flood cleanup

A broker sudo that is not the deployed automation's — most often a job engine
an operator started from an SSH shell, whose broker sudos then carry that
shell's Audit session until cron relaunches the engine — is one ordinary
`auth.sudo_command` per minute, centrally visible by design; the sensor never
samples raw sudo. Once the engine is back under cron and the matching count
has stopped growing, preview the flood on each affected database with an exact
sensor and UTC half-open interval:

```bash
uv run python manage.py prune_mojosec_broker_flood \
  --sensor example-web-i-00000000000000000 \
  --since 2000-01-01T00:00:00Z \
  --before 2000-01-01T01:00:00Z
```

The JSON preview reports `matched`, `safe`, `unsafe`, and the ID/time range.
`safe` requires the exact MojoSec scope/category/sensor, broker command path,
no TTY (an interactive broker run is never pruned), no Event-linked Incident,
and only published terminal
receipts with no receipt-linked Incident. Any exact match outside those gates is
reported as `unsafe` and makes apply refuse. Review and record the preview, then
obtain write approval for that exact database, sensor, interval, and ceiling:

```bash
uv run python manage.py prune_mojosec_broker_flood \
  --sensor example-web-i-00000000000000000 \
  --since 2000-01-01T00:00:00Z \
  --before 2000-01-01T01:00:00Z \
  --apply --max-events 300000
```

Apply deletes only the selected Event rows in batches of at most 5,000.
`MojoSecReceipt` replay/idempotency rows remain and their Event FK becomes null;
incidents are never deleted. Repeat the preview after apply. Record that the
exact matching count no longer grows, broker transport errors stopped,
`sync_firewall` completes/backs off normally, and unrelated sudo evidence such
as deploy `/usr/bin/bash` commands remains.

### Per-receipt MojoSec Event retention

The daily `prune_mojosec_events` job deletes nothing until
`MOJOSEC_EVENT_PRUNE_ENABLED = True` is set in the deployment's Django settings
file. It is read with `get_static`, so a global `Setting` row cannot turn it
on; restart the job runners after changing it. While it is off, each morning's
job log says that deletion is off and names the preview command. A job queued
under the old path (`mojosec_retention.prune_projected_events`, as 1.35.0 and
1.35.1 publish it) obeys the same setting.

Roll it out in this order: upgrade; run the count-only preview below and have
a person read it; optionally clear the backlog with `--apply --max-events`;
then turn the setting on.

A receipt that is not routed to a grouped case writes one Event with
`scope="mojosec"` and `model_name="mojosec_sensor"`. `prune_events` keeps every
level 6 or higher Event, and `web.probe` and `fim.change` are level 8, so these
rows need their own retention. Once it is on, the daily `prune_mojosec_events`
job deletes them once they are older than `MOJOSEC_RECEIPT_RETENTION_DAYS` (default 45,
minimum 7), in batches of 1,000, at most 100 batches a run. A larger backlog
continues the next day, and the job log says rows remain.

It keeps an Event that has an Incident, and an Event whose receipt is pending
or dead for publication or has a handler pending, queued or failed. It deletes
an aged Event whose receipt is already gone. Case promotion Events
(`model_name="mojosec_case"`) and every other scope or model name are never
touched. On a server where a RuleSet turns these reports into incidents, the
kept count stays high until those incidents are cleared.

Before the first deletion on a database, run the count-only preview and have a
person read it:

```bash
uv run python manage.py prune_mojosec_events
uv run python manage.py prune_mojosec_events --older-than-days 60
```

The JSON report (`schema: mojosec.event-prune`, version 1) gives
`would_delete`, `by_category`, the ID and date `range`, and `kept` counts by
reason (`has_incident`, `receipt_not_finished`). `--older-than-days` accepts 7
or more and defaults to the receipt retention. Clearing the backlog needs an
explicit ceiling:

```bash
uv run python manage.py prune_mojosec_events --apply --max-events 100000
```

`--apply` without `--max-events` is refused. The command is not gated by
`MOJOSEC_EVENT_PRUNE_ENABLED`, and neither is the assistant's `run_job` tool,
which needs `manage_jobs` and an operator's approval. `--apply` counts, deletes
and prints in one call, so run the preview without `--apply` first. Deleting an Event nulls the
`SET_NULL` links to it on receipts, case transitions, CloudWatch alarm
transitions and GuardDuty findings.

## 8. Bouncer Integration

Bouncer (the bot detection system) feeds events into the incident pipeline. See [Bouncer docs](../account/bouncer.md) for the full bouncer architecture.

### How Bouncer Events Flow into Incidents

```
Bouncer assess → risk_score ≥ block threshold
    │
    ├─→ report_event(category="security:bouncer:block", level=10)
    │       → Rule engine matches → block:// handler → IP blocked fleet-wide
    │
    ├─→ report_event(category="security:bouncer:honeypot", level=10)
    │       → When POST received on decoy page
    │
    └─→ Learner job runs → signatures learned
            → report_event(category="security:bouncer:campaign", level=10)
                → When 5+ blocks share same signal pattern
```

### Auth Metrics

One aggregate counter is recorded for all authentication failure events:

| Metric | Account | Category | When |
|--------|---------|----------|------|
| `auth:failures` | `incident` | `auth` | Any event whose category is `invalid_password`, `login:unknown`, `totp:login_failed`, `totp:login_unknown`, or `passkey:login_failed` |

Bumped automatically by `Event.save()` when `INCIDENT_EVENT_METRICS` is enabled. The category set is defined in `AUTH_FAILURE_CATEGORIES` (a `frozenset` in `mojo/apps/incident/models/event.py`) — add new failure categories there without touching the recording logic.

```python
# Fetch the current hour's auth failure count
result = metrics.fetch_values(["auth:failures"], account="incident", granularity="hours")
count = result["data"]["auth:failures"]
```

### Bouncer Metrics

8 metrics are recorded for monitoring:

| Metric | When |
|--------|------|
| `bouncer:assessments` | Every assessment after scoring |
| `bouncer:blocks` | Each blocked request |
| `bouncer:blocks:country:{CC}` | Blocked request by country code |
| `bouncer:monitors` | Each monitored (watch) request |
| `bouncer:pre_screen_blocks` | Signature cache hit (no scoring needed) |
| `bouncer:honeypot_catches` | POST to decoy page |
| `bouncer:signatures_learned` | New bot signature auto-created |
| `bouncer:campaigns` | Bot campaign detected |

### Signature Learning

After a high-confidence block (score >= `BOUNCER_LEARN_MIN_SCORE`, default 80), the learner background job analyzes the block. It no longer creates a signature that blocks anything:

| Signature Type | Threshold | TTL | Description |
|---------------|-----------|-----|-------------|
| Subnet /24 | Never learned | — | Manual only. 5 reports from one /24 in an hour record one `security:bouncer:subnet` event (level 5, no address, no block) |
| User Agent | Never learned | — | Created by an operator; a row with `source='auto'` is not enforced |
| Fingerprint | Never learned | — | Created by an operator; a row with `source='auto'` is not enforced |
| Signal Set (Campaign) | 5 blocks with same signal pattern | 30 days | Recorded with a campaign incident; not matched by pre-screen |

Signatures are cached in Redis for pre-screen checks. When a request matches a cached signature, it is blocked immediately without running full scoring. The cache is rebuilt after every learn job and every 15 minutes by the scheduled `refresh_bouncer_sig_cache` job.

The reports the learner counts are sent by the caller, so a network signature learned from them let five anonymous requests block everyone behind a shared address. The learner does not write one, the cache leaves out a `subnet_24` row with `source='auto'` and an expiry (what an older release learned), and the learner never changes a row that is switched off or whose `source` is not `auto`.

User-Agent and fingerprint values are chosen by the caller, so the learner does not write them and the cache leaves out any such row with `source='auto'`, including rows an older release learned. See [Bouncer Architecture](../account/bouncer.md#adaptive-bot-signature-learning).

## 9. OSSEC Integration

OSSEC (IDS/HIDS) sends alerts via webhook to `/api/incident/ossec/alert` or `/api/incident/ossec/alert/batch`.

### Setup

1. Set `OSSEC_SECRET` in Django settings
2. Configure OSSEC to POST alerts with the secret in the `X-OSSEC-SECRET` header
3. Default rules handle common OSSEC patterns (bot scanners, SSH brute force, web attacks)

### Alert Flow

```
OSSEC → POST /api/incident/ossec/alert
    → Validates secret
    → Normalizes alert fields (rule_id, level, description, source_ip)
    → report_event(category="ossec:alert", level=ossec_level, metadata={rule_id, ...})
    → Rule engine matches on rule_id field
```

## 10. Health Monitoring

OS cron directly checks runner and scheduler liveness every three minutes,
independently of Jobman. Enrolled health snapshot sources collect this evidence
quietly even when `HEALTH_MONITORING_ENABLED` is false. The flag enables the
existing incident reports, default notification/ticket rules and queued resource
metrics collection; enrollment alone enables none of those actions.

The detector reads at most 128 hosts and 32 declared channels through a private
primary Redis connection with a four-second deadline and 256-command cap.
`ADMIN_FLEET_CONFIG_EXPECTED_NODES` declares physical expected hosts on
`ADMIN_FLEET_CONFIG_CHANNEL` (default `edge`). Logical `EDGE_EXPECTED_TOPOLOGY`
node IDs use the existing scoped, checked fleet identity cache and shared
reconciliation; unresolved or ambiguous logical aliases stay Unknown. Established
node-to-host mappings are retained for at most 24 hours within the same current
declaration scope, preserving missing-host detection after short alias expiry.
A replacement process needs a checked mapping for its own incarnation; a
predecessor's alias leaves its logical identity Unknown.
`JOBS_CHANNELS` declares channels requiring a live consumer. A bounded 24-hour
last-seen baseline preserves established host/channel expectations after
heartbeat expiry. Current host and channel declarations retire removed hosts
and roles; a process restart preserves the host identity. Explicit host declarations
are needed for durable expectations beyond baseline retention. Read errors and
malformed rosters remain unavailable rather than healthy empty lists. Unchanged
detector results do not repeat incident fanout; recovery rearms the next failure.

After each successful scheduler loop, including idle loops, the leader writes
an expiring progress sample at most once per five seconds. Cron checks that the
sample belongs to the current lease and is younger than 30 seconds. Lease
presence alone is metadata. Detector records expire after 15 minutes and become
stale after 420 seconds; cached reads never refresh either clock. Deployment
needs the existing OS crond installation and a scheduler restart to load the
progress writer. No new daemon, credentials or notification channel is installed.

### What It Checks

| Check | Category | Level | Threshold |
|-------|----------|-------|-----------|
| Dead job runners | `system:health:runner` | 10 | Runner not responding |
| Missing scheduler | `system:health:scheduler` | 10 | Missing lease or missing/stale current loop progress |
| TCP connections | `system:health:tcp` | 8 | > `HEALTH_TCP_MAX` (default 2000) |
| CPU usage | `system:health:cpu` | 8 | > `HEALTH_CPU_CRIT` (default 90%) |
| Memory usage | `system:health:memory` | 8 | > `HEALTH_MEM_CRIT` (default 90%) |
| Disk usage | `system:health:disk` | 8 | > `HEALTH_DISK_CRIT` (default 85%) |

Two further health categories are filed by separate opt-in daily jobs rather
than by `check_system_health`, and appear on the same
`/api/incident/health/summary` strip:

- `system:health:aws_versions` — see [AWS version drift](../aws/version_drift.md).
  Level 4 (inventory incomplete), 5 (major upgrade available), 8 (support
  deadline near) or 10 (deadline passed).
- `system:health:infra_drift` — see [fleet drift](../aws/infra_drift.md). Level 4
  (an AWS read did not answer) or 5 (a serving node is not in the recorded
  topology, or a recorded node is serving nothing). Never higher; a matching
  fleet files nothing at all.

### Enable Health Monitoring

```python
# In Django settings
HEALTH_MONITORING_ENABLED = True
```

Default health rules are auto-created on first health check run. They send notifications and create tickets — they never block IPs (health issues are not attacks).

## 11. Cronjobs & Background Jobs

### Scheduled Cronjobs

| Job | Schedule | What it does |
|-----|----------|--------------|
| `prune_mojosec_receipts` | Daily 8:15 AM | Deletes published and dead MojoSec receipts older than `MOJOSEC_RECEIPT_RETENTION_DAYS`; never deletes live pending publication rows |
| `prune_mojosec_events` | Daily 8:35 AM | Off unless `MOJOSEC_EVENT_PRUNE_ENABLED`; while off it deletes nothing and logs that it is off. When on, deletes per-receipt MojoSec Events (`model_name="mojosec_sensor"`) older than `MOJOSEC_RECEIPT_RETENTION_DAYS`, in bounded batches; keeps Events with an Incident or an unfinished receipt. See [Per-receipt MojoSec Event retention](#per-receipt-mojosec-event-retention) |
| `prune_mojosec_learning` | Daily 8:25 AM | Deletes bounded offline evaluation summaries older than `MOJOSEC_LEARNING_EVALUATION_RETENTION_DAYS`; feedback/proposal audit rows remain |
| `replay_mojosec_handler_outbox` | Every 5 minutes | Replays published MojoSec receipts whose handler dispatch is pending, failed, or stale-queued past `MOJOSEC_HANDLER_QUEUED_STALE_SECONDS`; dead-letters receipts at `MOJOSEC_HANDLER_MAX_ATTEMPTS` and pending receipts whose Event was pruned |
| `settle_mojosec_cases` | Every 5 minutes | Settles quiet MojoSec deployment cases past `MOJOSEC_DEPLOY_QUIET_SECONDS`, heals crashed case promotions, re-drives stranded case-routed receipts, and coalesces distributed web probes into campaign cases; system transitions only, never Events |
| `sweep_mojosec_actions` | Every 5 minutes | Proposes MojoSec block recommendations from correlated cases, auto-approves within bounds, executes/retries validated targets, and expires stale proposals and applied-target TTLs |
| `prune_events` | Daily 9:45 AM | Deletes events older than `INCIDENT_EVENT_PRUNE_DAYS` days with level < 6 |
| `sweep_expired_blocks` | Every 5 minutes | Unblocks IPs where `blocked_until` has passed |
| `sync_firewall` | Hourly (one selected runner per hostname) | Each node observes/repairs/re-observes the bounded valid IPv4 desired generation and writes fenced host observations; invalid rows stay quarantined without poisoning valid siblings, and incomplete work durably retries. Boot recovery is the separate `on_engine_start` hook |
| `refresh_ipsets` | Weekly (Sunday 3 AM) | Re-fetches IPSet source URLs and syncs CIDRs to fleet |
| `refresh_threat_lists` | Every 6 hours | Refreshes the cache-only `tor_exits`/`blocklist_de` IPSet rows (`refresh_from_source()` only — never synced to the firewall); see [account/geoip.md](../account/geoip.md#threat-list-caches-tor-exit-list-blocklistde) |
| `recheck_active_threats` | Daily 4:20 AM | Re-scores up to `GEOLOCATION_RECHECK_THREATS_MAX` (500) recently-active `GeoLocatedIP` rows so a stale `threat_level` can **decay** — everything else only ratchets up. Skips `provider='mojo'` records and external blocklist lookups; see [account/geoip.md](../account/geoip.md#decay) |
| `check_system_health` | Every 3 minutes | Checks runner health, system metrics (if `HEALTH_MONITORING_ENABLED`) |

### Async Jobs (Broadcast)

These jobs are dispatched to all servers in the fleet. Broadcast handlers receive a plain dict (not a `Job` instance) from the pub/sub system.

| Job | Trigger | Data |
|-----|---------|------|
| `broadcast_reconcile_firewall_ip` | Checked per-IP action | Exact IPv4 direct-rule presence/absence; returns bounded semantic truth |
| `broadcast_reconcile_firewall_set` | Checked IPSet action | Exact set membership/digest/rule state; returns bounded semantic truth |
| `broadcast_reconcile_geolocated_ip` | Checked GeoLocatedIP action | Direct-rule and permanent-set state normalized in one broker transaction |
| `broadcast_block_ip` / `broadcast_unblock_ip` | Legacy compatibility | Old best-effort direct-rule publishers only; authoritative callers use checked reconciliation |
| `broadcast_sync_ipset` / `broadcast_remove_ipset` | Legacy compatibility | Old set publishers only; governed lifecycle uses checked presence/absence |

### Async Jobs (Single Server)

| Job | Trigger | What it does |
|-----|---------|--------------|
| `execute_handler` | Rule match | Parses handler URL, dispatches to handler class |
| `execute_llm_handler` | Durable `incident_triage` attempt from event fallback or sweep | Runs LLM triage agent loop (receives `Job` instance) |
| `execute_llm_analysis` | `analyze` POST_SAVE_ACTION | Deep LLM analysis: merge candidates, pattern detection, rule proposal (receives `Job` instance) |
| `execute_llm_ticket_reply` | Ticket note added | Re-invokes LLM on ticket conversation (receives `Job` instance) |
| `learn_from_block` | Bouncer block | Runs signature learning analysis |
| `aggregate_firewall_truth` | Host-reconciliation follow-up | Re-reads the exact current compatible-host roster and finalizes each shared Geo/IPSet truth independently only from matching fresh observations for every host |

Single-server job functions follow the engine's calling convention: `func(job)` where `job` is a `Job` model instance with `job.payload` holding the data. Broadcast handlers use `func(data)` where `data` is a plain dict.

## 12. Configuration Reference

### Required Settings

| Setting | Description |
|---------|-------------|
| `INCIDENT_EMAIL_FROM` | Sender email for alert notifications (must match a configured Mailbox) |
| `ADMIN_PORTAL_URL` | URL to admin portal (used in email/notification links) |

### Optional Settings

| Setting | Default | Description |
|---------|---------|-------------|
| `INCIDENT_LEVEL_THRESHOLD` | `7` | Min event level to auto-create incident without rule match |
| `INCIDENT_EVENT_PRUNE_DAYS` | `30` | Days to keep low-level events before pruning |
| `INCIDENT_EVENT_METRICS` | `False` | Enable metrics recording for events |
| `INCIDENT_METRICS_MIN_GRANULARITY` | `"hours"` | Metrics time granularity |

### LLM Agent Settings

| Setting | Default | Description |
|---------|---------|-------------|
| `LLM_HANDLER_API_KEY` | None | Platform credential used only when the feature's exact safety route declares `credential: "handler"` |
| `LLM_HANDLER_MODEL` | (legacy picker pin) | Does not choose the guarded triage model; the safety-policy route owns it |

### OSSEC Settings

| Setting | Default | Description |
|---------|---------|-------------|
| `OSSEC_SECRET` | None | Shared secret for legacy OSSEC webhook auth; unset/empty disables both endpoints |
| `MOJOSEC_RECEIPT_RETENTION_DAYS` | `45` | Published receiver-idempotency retention; minimum 7 days |
| `MOJOSEC_EVENT_PRUNE_ENABLED` | `False` | Conf-file only. Lets the daily `prune_mojosec_events` job delete aged per-receipt Events; while off it deletes nothing. The manual command is not gated |
| `MOJOSEC_HANDLER_MAX_ATTEMPTS` | `100` | Handler dispatch attempts before a receipt is dead-lettered (~8h of continuous failure) |
| `MOJOSEC_HANDLER_QUEUED_STALE_SECONDS` | `1800` | Age after which a queued receipt's vanished dispatch job is recovered inline by the replay cron |
| `MOJOSEC_CATEGORY_VOLUME_ALERT_THRESHOLD` | `10000` | File-only persisted MojoSec occurrence threshold per server-owned category/fixed UTC hour; `<=0` disables advisory counting/alerts |

### Health Monitoring Settings

| Setting | Default | Description |
|---------|---------|-------------|
| `HEALTH_MONITORING_ENABLED` | `False` | Enable health check cron |
| `HEALTH_TCP_MAX` | `2000` | TCP connection alert threshold |
| `HEALTH_CPU_CRIT` | `90` | CPU % alert threshold |
| `HEALTH_MEM_CRIT` | `90` | Memory % alert threshold |
| `HEALTH_DISK_CRIT` | `85` | Disk % alert threshold |

### Bouncer Learning Settings

| Setting | Default | Description |
|---------|---------|-------------|
| `BOUNCER_LEARN_ENABLED` | `True` | Enable signature learning after blocks |
| `BOUNCER_LEARN_MIN_SCORE` | `80` | Min risk score to trigger learning |
| `BOUNCER_LEARN_SUBNET_THRESHOLD` | `5` | Reports from one /24 in an hour that record a `security:bouncer:subnet` event |
| `BOUNCER_LEARN_SUBNET_TTL` | `86400` | Unused: network signatures are no longer learned |
| `BOUNCER_LEARN_UA_THRESHOLD` | `5` | Unused: User-Agent signatures are no longer learned |
| `BOUNCER_LEARN_UA_TTL` | `604800` | Unused |
| `BOUNCER_LEARN_FP_THRESHOLD` | `3` | Unused: fingerprint signatures are no longer learned |
| `BOUNCER_LEARN_CAMPAIGN_THRESHOLD` | `5` | Blocks with same signals before campaign detection |
| `BOUNCER_LEARN_SIGNAL_SET_TTL` | `2592000` | Campaign signature TTL (30 days) |

### Bouncer Scoring Settings

| Setting | Default | Description |
|---------|---------|-------------|
| `BOUNCER_THRESHOLDS` | `{"block": 60, "monitor": 40}` | Global risk score thresholds |
| `BOUNCER_THRESHOLDS_OVERRIDES` | `{}` | Per-page-type threshold overrides |
| `BOUNCER_SCORE_WEIGHTS` | (see below) | Per-signal point values |
| `BOUNCER_CONCURRENT_MTAB_LIMIT` | `4` | Max concurrent tabs before penalty |

## 13. Default Rules Reference

These rules are auto-created by `RuleSet.ensure_default_rules()` and serve as the baseline security policy. They can be customized or disabled via the admin API.

The five legacy regex values used by the three OSSEC pattern RuleSets retain
the exact runtime-only compatibility exception described above. A governed
replacement must express equivalent intent using the atomic safe subset; the
exception cannot be inherited by reusing a RuleSet name or metadata flag.

### MojoSec Rules

The [MojoSec defaults guide](mojosec_defaults.md) covers its separate,
create-only governed policies: receipt-proven routine activity and refused
probes avoid incident noise, repeated sensitive-path scanners can request a
bounded checked fleet block, and failures remain visible. It also documents
the reserved `mojosec_*` operands and the preview-first `mojosec_rules` command
for exact legacy WMWX visibility repair.

### OSSEC Rules

| Rule | Category | Matches | Handler | Bundle |
|------|----------|---------|---------|--------|
| Bot/Scanner URL Patterns | `ossec:alert` | URL regex: `.php`, `.git`, `.asp`, `.env`, `cgi-bin`, `wp-content` | `block://?ttl=600` | SOURCE_IP |
| SSH Brute Force | `ossec:alert` | rule_id: 5758, 5712, 5720, 5551 | `block://?ttl=3600` | SOURCE_IP |
| Web Attack 31104 | `ossec:alert` | rule_id == 31104 | `block://?ttl=600` | SOURCE_IP |
| Critical Severity | `ossec:alert` | level >= 12 | `block://?ttl=3600` | SOURCE_IP, 60min |

### Auth Rules

| Rule | Category | Matches | Trigger | Handler | Bundle |
|------|----------|---------|---------|---------|--------|
| Credential Stuffing | `login:unknown` | level >= 8 | 25 events / 60min | `block://?ttl=1800` | SOURCE_IP, 60min |
| Password Brute Force | `invalid_password` | level >= 5 | 5 events / 15min | `block://?ttl=1800` | SOURCE_IP, 15min |
| Bouncer Token Abuse | `security:bouncer:token_invalid` | level >= 7 | 10 events / 30min | `block://?ttl=1800` | SOURCE_IP, 30min |

### Bouncer Rules

| Rule | Category | Matches | Trigger | Handler | Bundle |
|------|----------|---------|---------|---------|--------|
| Honeypot Detection | `security:bouncer:honeypot_post` | level >= 9 | first event | `block://?ttl=3600` | SOURCE_IP, 30min |
| Bot Campaign | `security:bouncer:campaign` | level >= 10 | first event | `block://?ttl=86400,notify://perm@manage_security` | SOURCE_IP, 60min |
| High Confidence Bot | `security:bouncer:block` | risk_score >= 80 | 3 events / 30min | `block://?ttl=3600` | SOURCE_IP, 30min |
| In-Session Freeze | `security:bouncer:session_freeze` | level >= 9 | 3 events / 60min | `block://?ttl=86400,notify://perm@manage_security` | SOURCE_IP, 60min |

Every blocking rule a legitimate user could trip carries a `trigger_count`, so one mistyped username or one expired token can never firewall a shared NAT egress. Honeypot and campaign stay on "first event" because no legitimate user can produce their match. See [Default auth and bouncer rulesets](../logging/incidents.md#default-auth-and-bouncer-rulesets) for the reasoning and for how to retune a deployment bootstrapped before the gates existed.

### Health Rules

| Rule | Category | Matches | Handler | Bundle |
|------|----------|---------|---------|--------|
| Runner Down | `system:health:runner` | level >= 10 | `notify://perm@manage_security,ticket://?priority=9` | HOSTNAME, 30min |
| Scheduler Missing | `system:health:scheduler` | level >= 10 | `notify://perm@manage_security,ticket://?priority=9` | NONE, 60min |
| TCP Overload | `system:health:tcp` | level >= 8 | `notify://perm@manage_security` | HOSTNAME, 30min |
| AWS Version Drift | `aws:versions` (matched by event **scope**) | level >= 5 | `notify://perm@manage_security,ticket://?priority=8&category=aws-version-drift&maestro=1` | NONE |
| Infrastructure Drift | `infra:drift` (matched by event **scope**) | level >= 5 | `notify://perm@manage_security` | NONE |
| OS Python Repair | `deploy:os_python` (matched by event **scope**) | level >= 5 | `notify://perm@manage_security,ticket://?priority=8&category=os-python&maestro=1` | NONE |

`ensure_health_rules()` creates the first three. The two AWS ones are opt-in
(`RuleSet.ensure_aws_version_rules()` / `RuleSet.ensure_infra_drift_rules()`, or
`aws-check --apply --section rules`) and deliberately sit on `aws:versions` and
`infra:drift` rather than inside the `system:health:` namespace, so neither can
satisfy the health-defaults bootstrap guard in
`mojo/apps/incident/cronjobs.py` and suppress the three above.

OS Python Repair is opt-in too (`RuleSet.ensure_os_python_rules()`). On every
API activation `post_deploy.sh` runs `manage.py report_os_python` after
`manage.py check`; it reads the outcome record `/var/lib/mojo/os_python.json`
written by `python3 -m mojo.deploy.os_python repair` and files one event per
distinct outcome (the fingerprint lives in the event metadata, so a repeat on
the next deploy files nothing). `ok`, `not_applicable`, `undone` (level 1) and
`repaired` (level 2) are recorded without the rules engine, so they never open
an incident. `refused`, `unknown` (level 6) and `failed` (level 7) are
published: with the RuleSet they become a ticket pushed to Maestro, without it
(or without `MAESTRO_API_KEY`) they stay local. A first boot has no Django
settings yet, so its outcome is reported at the first activation: the record
keeps up to 10 records it replaced in `history`, and the report files those
(oldest first) before the current one, each once, so the activation's own
repair does not hide a boot failure. Each record, current or in `history`,
that replaced an unreadable one (`history_dropped`) gives one level-6
`unknown` event saying earlier outcomes were lost, keyed on that record's
time, so it is reported once. A session-level advisory lock on the fingerprint
(`advisory_locks.OS_PYTHON_REPORT`) is held from the check through the
publish, so overlapping reports file one event. A problem event is saved with
`os_python_published: false` and set to true once `publish()` returns; if
publishing failed before an incident was attached, the next report publishes
that same event again, up to two attempts in all (`os_python_publish_attempts`,
counted before each try). After the second failure it is marked
`os_python_publish_failed: true`, never tried again, and stays as the saved
problem event. An event that has an incident is never published again: its
ticket and Maestro push are the rules engine's. Each entry is reported on its
own, so one that fails never stops the later ones (the current record
included); the command then exits non-zero and post_deploy logs a warning.
The record caps each path list at 20 (#14764) with a `<list>_more` count and
a `<list>_sha256` of the full list; both are part of the fingerprint, so an
outcome is reported once as it moves into `history`, and two outcomes that
share their first 20 paths stay distinct. An `outcome` that is not a known string is `unknown`. Files an
`undo` left aside (the record's `kept_aside`) are listed in the event, up to
20, for the operator to restore or remove. Reporting is warn-only and never
stops a deploy.

Infrastructure Drift is **notify only** — no `ticket://`. Drift is a one-minute
reconciliation in System Setup, and on an externally-managed estate it recurs
until someone records the node.

Health rules **never** use `block://` — infrastructure issues should not block IPs.

## Related Documentation

- [Authenticated-Abuse Hardening](abuse_hardening.md) — global per-identity API throttle, traffic-concentration detection, account kill switch, websocket connection limits, deployment hardening
- [Content Security Policy](csp.md) — the nonce-based CSP on the hosted auth pages, **opt-in and off by default** (`AUTH_CSP_ENABLED` ships `False`): how to turn it on, the default policy, the per-page `frame-ancestors` rule, the `{{ csp_nonce }}` contract for overridden templates, and the `AUTH_CSP_*` settings
- [Maestro Workspace Reporting](maestro_board.md) — deployment ApiKey setup, direct Incident or Ticket reporting, remote/default board routing, signed callbacks and echo suppression
- [Ticket Actions](ticket_actions.md) — structured Approve/Deny action notes on tickets: schema, dispatch guards, built-in handlers (rule approval/update, block confirm, escalate), handler registration, LLM opt-in contract
- [Bouncer Architecture](../account/bouncer.md) — bot detection, scoring, tokens, signatures
- [GeoIP System](../account/geoip.md) — IP geolocation, blocking, threat escalation
- [Permissions](../core/permissions.md) — `security` category permission for admin access
- [Web Developer: Security Dashboard](../../web_developer/security/README.md) — REST API reference for building security UIs
- [Web Developer: Incident API](../../web_developer/logging/incidents.md) — REST API for incidents, events, tickets
