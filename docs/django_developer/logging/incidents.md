# Incident System — Django Developer Reference

## Purpose and Intent

The incident system is the framework's central intelligence layer for security and system health. Its job is not simply to log things — it is to **aggregate raw signals, suppress noise, identify patterns, and surface only what matters**.

Every part of the framework should treat the incident system as its primary channel for reporting anything security-relevant or operationally significant. This includes authentication failures, permission denials, suspicious IPs, payment errors, rate limit hits, data integrity anomalies — anything that, at sufficient volume or severity, indicates a real problem.

The core insight is that **individual events are rarely meaningful on their own**. A single failed login is noise. Fifty failed logins from the same IP in five minutes is an attack. The incident system exists to bridge that gap automatically, without requiring developers to think about thresholds, deduplication, or alerting in their application code.

---

## Architecture Overview

```
Event (raw signal)
  → RuleSet.check_by_category()   (rule matching by scope, then category)
    → Rule.check_rule()            (field-level conditions on event.metadata)
  → threshold/bundling logic       (pending → new transition)
  → Incident (correlated group)
    → governed handler chain      (block, notify, email, sms, ticket, resolve, ignore)
    → Ticket (actionable work)
```

Events are the input. Incidents are the output. Rules, RuleSets, and handlers are the processing pipeline in between.

## MojoSec cases

`MojoSecReceipt` remains the immutable forensic/idempotency ledger.
`MojoSecCase` summarizes web, FIM, auth/privilege and service/host receipts
into deterministic bounded cases (evaluator v3); `MojoSecCaseTransition` is an
append-only snapshot for each receipt contribution plus receipt-less system
rows (`settled`, `reopened`, `projection`, `promoted` corroborations,
`receipt_id_snapshot=0`).

An installation's enrollment row carries a `mode`:

- **`shadow`** (default) — dual-write only. The receipt → `Event` →
  RuleSet/handler path stays authoritative and cases never notify, project,
  or own an acknowledgement.
- **`authoritative`** — digest-tier evidence (trusted expected-change FIM and
  policy-bound web observations, which normalize to info/warning) is
  **case-routed**: the receipt is created eventless with a sticky
  `case_routed` flag, the case contribution owns the ingestion ack (`retry`
  until it lands durably), and **no per-receipt Event is projected**.
  Unannotated protected changes, `fim.overflow` and
  `fim.expected_change_error` keep today's immediate, individual per-receipt
  Events at their existing severity. Routing is decided once, at first
  delivery: a later policy bump or un-enrollment cannot dead-letter or reject
  accepted evidence — an unresolvable binding, or a contribution that keeps
  failing past `MOJOSEC_CASE_ROUTE_MAX_ATTEMPTS` (default 100) attempts,
  terminal-converts the receipt into its ordinary per-receipt Event instead
  (visible noise, never silent loss), and a `*/5` sweep re-drives stranded
  contributions from replay evidence.

Cutting an installation to authoritative consciously silences exact-category
RuleSets on `mojosec.web.probe`, `mojosec.web.denied`, `mojosec.web.error`
and trusted `mojosec.fim.change` for that installation — and, when the
enrollment also sets `include_host`, on `mojosec.auth.ssh_failure`,
`mojosec.auth.ssh_login`, `mojosec.auth.sudo_command` and
`mojosec.system.service_error`. The canary command's `silenced_rule_sets`
preflight lists exactly what stops firing. The only deliberate case-level
projection is promotion: when an authoritative-mode case ratchets into
high/critical, exactly one `mojosec.case.promoted` Event per upward urgency
step is projected (level 8/12, `source_ip=None`, bounded metadata including
`installation_key_id` and any `corroborating_case_ids`, no raw paths),
published with exact-category lookup so deployments attach notification
RuleSets to it. Projection is crash-safe (the `projected_urgency` ratchet is
healed by the sweep) and handler dispatch uses the strict idempotent form.
`block://` on the promoted category is inert by design — a case aggregates
many sources and carries no `source_ip`; case-driven enforcement goes through
the recommendation lifecycle below, which is the **single action owner** for
routed categories: `block://` handlers and the LLM agent's auto-block are
suppressed (with an incident history note and the
`block_handlers_suppressed` metric, never an auto-resolve) exactly for what
the authoritative enrollment routes — web categories only for the enrolled
`vhost_ids`, `mojosec.fim.change` only under `include_fim`, auth/host
categories only under `include_host`. Unrouted categories and vhosts — and
every non-enrolled or shadow installation — keep today's per-receipt blocking
untouched, and manual operator actions always work.

Case counters deliberately mean different things:

| Counter | Meaning |
|---|---|
| `occurrence_count` | Sum of sensor-reported occurrences; preserves volume |
| `receipt_count` | Unique contributing receipt rows |
| `projected_event_count` | Event-shaped contributions; HTTP-scheme 301 contributions are discounted without trying to pair a redirect twin |
| `distinct_count` | Distinct normalized family/network/resource samples |
| `sample_count` | Stored bounded samples (maximum 8) |
| `overflow_count` | Distinct samples beyond the storage bound |

The receipt row lock plus its one case contribution timestamp makes replay and
concurrent duplicate delivery idempotent. The case window has a database unique
identity and is updated under a row lock. Web cases use one-hour windows and
normalize registered probe families plus an explicit `other_probe` bucket and
bounded IP networks. Untrusted FIM uses 15-minute windows, protected tiers and
a dedicated overflow family. An expected-change annotation is trusted only
while live and within the journal's TTL promise: one already expired at
observation time, or whose `expires_at` overshoots `completed_at` (v2) or the
observation (v1) by more than 900 seconds, is treated as unannotated — an
immediate high-severity Event, never a quiet case. **Trusted expected-change
FIM coalesces into one
deployment case per sensor + deployment identity per UTC day** (evaluator v2):
`family="deployment"`, the `deployment_id` column carries the identity, and a
bounded `breakdown` records per-operation and per-tier change counts (≤16
operations / 8 tiers, spill in `"_other"`). A deployment case **settles** after
the quiet window (`MOJOSEC_DEPLOY_QUIET_SECONDS`, default 60, bounds 10–900)
with no last-seen movement — a system transition, never an Event or a
notification; a genuinely new late receipt reopens it once and it re-settles.
Real deploys therefore project nothing anywhere: the settled case row in the
case list is the one visible deployment summary. Raw paths, query strings,
bodies, cookies, authorization, arbitrary lines, and free-form sensor text do
not enter cases or case metrics.

**Auth/privilege and service/host correlation** (enrollment `include_host`)
uses hourly per-node windows — every key embeds the sensor id, so cases never
merge across nodes; campaigns below are the one deliberate cross-node join.
SSH cases key on the **exact source IP** plus account (`family="ssh"`,
`resource_id="user:<account>"`; the `/24` network column is display only, so
a same-subnet admin never shares an attacker's case). Failure aggregates
accumulate as `info`, elevating to `warning` (`ssh_failure_burst`) at
`MOJOSEC_AUTH_ELEVATE_OCCURRENCES` (default 50). A successful login whose own
case (or its previous hourly window twin — one closed-window rollover is
honored) already holds `MOJOSEC_SSH_PROMOTE_MIN_FAILURES` (default 5) failure
occurrences promotes to **critical `ssh_failure_then_success`** — the one
block-recommendation-eligible SSH signal. A success from a *different* IP
while the same account is under a failure burst promotes only to **high
`ssh_login_during_failure_burst`**: it pages, and deliberately proposes no
enforcement. Sudo commands correlate per actor/target (`family="sudo"`;
samples carry `command_path`/`command_sha256`, never command text — that
stays on receipts/Events); `auth.sudo_failure` correlates per sensor only
(the sensor ships no actor/source for it) and keeps its immediate Event.
Service failures correlate per unit + failure kind (`family="service"`),
elevating to high (`service_failure_burst`) at
`MOJOSEC_HOST_ELEVATE_OCCURRENCES` occurrences in a window; `system.oom`
keeps its immediate critical Event and contributes a `family="oom"` case.
Under authoritative routing the digest kinds (`ssh_failure`, `ssh_login`,
`sudo_command`, `service_error`) are case-routed with the same sticky
contract as web/FIM; `oom` and `sudo_failure` never route.

**Cross-kind corroboration**: when a contribution leaves a case high/critical
with a qualifying reason (`unexplained_protected_change`,
`ssh_failure_then_success`, `service_failure_burst`,
`fim_collector_overflow`, `sustained_trusted_impossible_paths`), one bounded
indexed query looks for **high/critical** cases of other sensor kinds on the
same node inside a two-sided `MOJOSEC_CORROBORATION_WINDOW_SECONDS` window
(default 3600). Two or more distinct kinds with an fim-untrusted or auth
participant promote the trigger to **critical `corroborated_compromise`**
(once — the promotion records `corroborated_with` case ids in the breakdown
and rides the normal projection ratchet). Warning-level scanner background
never corroborates, by design.

**Campaigns**: the `*/5` sweep coalesces same-family/resource web cases
across a tenant Group's sensors into one campaign case per UTC day when they
span at least `MOJOSEC_CAMPAIGN_MIN_SOURCES` (default 10) distinct source
networks — `sensor_kind="campaign"`, members linked via their `campaign` FK,
counters and the bounded exact-source union (≤256) recomputed idempotently.
Campaign identity is DB-unique on the correlation pair; the stamped
installation is only a deterministic placeholder (min member id), and
projection fires when **any member** installation is authoritative.

Sensor time may lead receipt time by at most the file/static
`MOJOSEC_CASE_FUTURE_SKEW_SECONDS` setting (default 300 seconds, valid range
0–3600). A value outside that range fails closed to zero. Evidence beyond the
bound uses the immutable receipt creation time for case windows and ordering;
the raw receipt/replay evidence is not rewritten. Case metrics and the canary
command apply the matching upper bound of server time plus allowed skew.

### Read-only case API and metrics

The custom case endpoints require a User with global `view_security` or
`security`. An interactive JWT or a positively validated per-user `UserAPIKey`
Bearer token may carry that authority. Group `ApiKey`/group-token credentials
and group/member grants are rejected. There are no case create, update, delete,
or direct-execute endpoints — case-driven enforcement runs exclusively through
the recommendation lifecycle (below), a separate read/act surface gated by its
own permissions.

| Method | Path | Input | Response |
|---|---|---|---|
| `GET` | `/api/incident/mojosec/case` | `page` (default 1, maximum 100), `page_size` (default 50, maximum 100), and exact `state` (`observing`/`elevated`/`settled`), `urgency`, `sensor_kind`, `resource_id`, `family`, `deployment_id`, or `campaign_id` filters | `{status, data, page, page_size, has_more}`; `data` is a bounded list of case summaries |
| `GET` | `/api/incident/mojosec/case/<id>` | Case id in the path | `{status, data}`; `data` is one case with at most 8 normalized samples and the latest 50 transition snapshots |
| `GET` | `/api/incident/mojosec/case-metrics` | `days` (default 1, range 1–90) and optional exact `resource_id` | `{status, data}` with bounded aggregate counters and no evidence arrays |

A list row contains `id`, `created`, `first_seen`, `last_seen`, `window_start`,
`window_end`, `sensor_kind` (`web`/`fim`/`auth`/`host`/`campaign`),
`resource_id` (`vhost:`/`installation:`/`user:` prefixes), `family`,
`deployment_id`, `campaign_id`, `distinct_source_count`, state and urgency
with their reasons, all six counters, and the policy/evaluator versions;
datetimes are ISO-8601 strings. A `campaign_id` filter lists one campaign's
members. Detail adds `sensor_id`, `network`, `settled_at`,
`projected_urgency`, `breakdown`, `samples`, and `transitions` — never the
raw `observed_sources` list, whose exact IPs surface only as recommendation
targets.
Each transition exposes only its id/time, transition and reason, from/to state
and urgency, and the resulting occurrence/receipt counts; it never exposes
receipt replay JSON or integrity digests.

`page` and `page_size` must be positive integers. Values over 100 are rejected
with HTTP 400 rather than clamped, bounding the deepest possible offset to
9,900 rows. Clients use `has_more` and must not request an unbounded total.

The case-metrics `data` keys are `days`, `cases`, `occurrences`, `receipts`,
`projected_events`, `distinct`, `overflows`, `settled`, `suppressed_events`,
`compression_ratio`, `by_urgency`, `recommendations`, `targets_applied`,
`targets_pre_existing`, and `targets_protected`. Compression is occurrences divided by
cases, not by receipts or projected Events; `suppressed_events` counts
case-routed receipts that would each have been one operator Event under the
legacy path. The contribution path also records operational metrics under
`mojosec:shadow:`: `receipts`, `occurrences`, `compressed_occurrences`,
`cases_opened`, `cases_updated`, `deploy_cases_opened`,
`deploy_cases_settled`, `events_suppressed`, `ack_retries`,
`route_conversions`, `case_events_projected`, `projection_failures`,
`urgency:<level>`, `promotions`, `corroborations`, `campaigns_opened`,
`overflow`, and `failures`. The `overflow`
metric counts updates to cases whose bounded sample overflow is nonzero; the
case's `overflow_count` is the durable distinct sample count.

### Rollout and one-VHost canary

Dual-write is off unless the file/static setting names an exact installation
and VHost. It is intentionally unavailable through the DB-backed settings
plane:

```python
MOJOSEC_CASE_SHADOW_TARGETS = [{
    "installation_key_id": 42,
    "vhost_ids": [17],
    "include_fim": False,
    "include_host": False,     # auth/privilege + service/host correlation
    "require_registered_deployments": False,  # driver-side identity gate
    "mode": "shadow",          # or "authoritative" after the canary is accepted
}]
```

`mode` is optional and defaults to `"shadow"`; any other value — or any
unknown key — fails the whole list closed, like every other malformed row
(deploy the code before adding the new keys to config).
`require_registered_deployments` additionally requires each trusted
expected-change annotation's `deployment_id` to have a live driver-side
registration (`POST /api/incident/mojosec/deployment`) before FIM routes as a
quiet deployment; an unregistered id is treated as an unannotated change —
an immediate high Event, never silence. The node journal has no network
channel on purpose: a node-originated registration would still be
root-asserted, and the point of the gate is an identity the sensor cannot
mint for itself.

`vhost_ids` is only the first web eligibility gate. Before contribution, the
server resolves an enabled VHost, requires `Vhost.domain.group_id` to equal the
installation API key's group, and revalidates its saved `mojosec_policy`.
Resource id and policy version must match exactly. The response class must be
the policy's registered class, or `impossible_path` for a normalized family
explicitly enabled by that policy. Nonexistent, cross-group, disabled, stale,
or mismatched evidence remains only in its raw receipt and contributes no
shadow case. `include_fim=True` enables all supported FIM evidence for that
installation key; FIM is installation-scoped and is not narrowed by
`vhost_ids`. A malformed target row fails closed by disabling the complete
target list. The target list and each row's `vhost_ids` list are capped at 32;
exceeding either bound also disables the complete list.

Start with one Mojoware VHost. Compare receipt fidelity, occurrence volume,
case cardinality, projected Events, overflow, urgency, and compression for at
least one normal traffic cycle. Use the case API for urgency and bounded case
inspection. The exact read-only bounds command is:

```bash
uv run python manage.py mojosec_shadow_compare --installation-key 42 --vhost 17 --hours 24 --max-cases 500 --min-compression 2
```

`--vhost` is optional; `--sensor <sensor_id>` narrows to one node, which is
the shape a FIM deployment canary wants. The command prints the redacted
`mojosec.shadow-comparison` v2 JSON contract — including `suppressed_events`
(per-receipt Events the cutover did not project), `deployment_cases`
(per-sensor/deployment cardinality, the "one quiet summary per deploy" proof),
`host_cases` (auth/host case cardinality per kind/family) and
`silenced_rule_sets` (active exact-category RuleSets that stop firing for an
authoritative installation — including the auth/host categories when the
enrollment sets `include_host`, reported by the `include_host` flag) — and
exits non-zero when receipt fidelity, cardinality, or compression bounds
fail. It does not write cases or
production policy.

The cutover procedure is: enroll in `"shadow"`, run the comparison for at
least one normal traffic cycle **and one real deploy**, read
`silenced_rule_sets` to confirm nothing you rely on stops firing, then flip
that row's `mode` to `"authoritative"` and reconverge. Flip back (or set
`MOJOSEC_CASE_SHADOW_TARGETS = []`) to roll back new routing decisions;
already-routed pending receipts still resolve through their sticky flag —
contribution or terminal conversion — and are never lost. In shadow mode the
correlation write remains fail-open after receipt acknowledgement; in
authoritative mode the contribution owns the ack, and the `*/5`
`settle_mojosec_cases` sweep settles quiet deployment cases, heals crashed
projections, and re-drives stranded case-routed receipts.

### MojoSec recommendations — the single action owner

`MojoSecRecommendation` is the only automatic enforcement path for MojoSec
evidence. Proposals derive from correlated cases only, in the `*/5`
`sweep_mojosec_actions` cron: a single-source impossible-path web case at
`MOJOSEC_BLOCK_MIN_OCCURRENCES` (default 12) proposes `temporary_block_ip`; a
campaign proposes `temporary_block_ip_set` over its bounded source union
(cap `MOJOSEC_ACTION_MAX_TARGETS`, default 256); a critical
`ssh_failure_then_success` case proposes a block of exactly its own IP.
Targets only ever come from a case's server-derived `observed_sources` —
never receipt metadata strings, samples, notes, or an LLM — and each is
validated fail-closed: canonicalized, refused when non-global
(private/loopback/link-local/multicast/reserved), whitelisted, or inside
`MOJOSEC_PROTECTED_CIDRS` / `MOJOSEC_TRUSTED_PROXY_CIDRS` (a malformed CIDR
list refuses **every** target — uncertainty stops enforcement). Both settings
take a list or a comma-separated string of IPv4 CIDRs. Protected
targets are recorded as skipped rows, never silently dropped. The same check
guards every other block path and is re-run at execution; see
[Target safety](../deploy/firewall.md#target-safety).

The lifecycle is `proposed → approved|auto_approved → executing →
executed|failed → expired|reversed` (+ `rejected`), with one open
recommendation per (case, action) enforced by the database, append-only
`MojoSecRecommendationTransition` audit rows (approver identity included),
and one append-only `MojoSecExecutionAttempt` per target per try.
**Auto-execution is off by default** (`MOJOSEC_ACTION_AUTO_EXECUTE`) and even
when enabled applies only to `temporary_block_ip` with exactly one validated
target, high confidence, and a TTL at most
`MOJOSEC_ACTION_AUTO_MAX_TTL_SECONDS` (default 86400). Multi-IP sets and
SSH-compromise blocks always take a human. `requested_scope` accepts
`installation`/`group` only — `region`/`fleet` are refused until Maestro item
1636 lands the authoritative identity contract.

Execution claims each target and generation in a short transaction, waits for
checked fleet truth outside database transactions, then finalizes only through
an ownership/generation CAS. Stale deliveries and workers cannot overwrite a
newer retry, reversal, or desired firewall generation. Outcomes are:
**`applied`** (block placed with the requested TTL — automation never places
a permanent block; central `sweep_expired_blocks` still owns the actual
unblock at expiry), **`pre_existing`** (an active block already covered the
IP; its prior reason/expiry are snapshotted and the requested TTL/reason were
NOT applied — this never counts as execution success), or **`whitelisted`**
(whitelist always wins, but this becomes terminal only after a checked fleet
absence proves no stale rule remains). `partial` and `unknown` checked results
record failed
target attempts and never become applied targets or successful ticket/incident
actions. In a multi-target recommendation, another terminal success/no-op may
still let the recommendation settle `executed`; `failed_count` and its
`partial` transition retain the incomplete target. Failed targets retry bounded
(`MOJOSEC_ACTION_MAX_ATTEMPTS`, default 5); partial failure is visible in the
counters and a `partial` transition. Unapproved proposals expire after
`MOJOSEC_ACTION_PROPOSAL_TTL_SECONDS` (default 3 days); applied targets
settle to `expired` when their TTL passes, and an all-expired recommendation
follows.

**Operator runbook** — the authoritative writer is
`POST /api/incident/admin/security/action`; the compatibility
`POST /api/incident/mojosec/recommendation-action` URL delegates to it. Send
`{action: "recommendation.<verb>", recommendation_id, expected_modified,
confirm, note}` (`manage_security`/`security`), where `confirm` is the exact
uppercase typed echo such as `APPROVE RECOMMENDATION 42`:
`approve` executes exactly what was proposed (no parameter can add targets or
widen scope), `reject`/`cancel` decline it (`cancel` records a `cancelled`
transition into the existing `rejected` state), and `reverse` unblocks every
applied target and audits each reversal. An incomplete reversal remains in its
prior executed/expired state with a `reversal_incomplete` transition so it can
be retried. The sweep idempotently requeues stranded approved/auto-approved
rows. Read the queue with
`GET /api/incident/mojosec/recommendation?state=proposed`; detail exposes
per-target validation/outcome rows, the last 50 transitions and attempts.
The ticket approve-block flow rides the same validation
(`execute_manual_block`): it requires the approver to hold security
permissions, reports `pre_existing` honestly, and never resolves a ticket on
a block that did not hold. Action metrics land under `mojosec:action:*`
(`recommendations_proposed|auto_approved|approved|rejected|executed|expired|
reversed`, `targets_applied|pre_existing|whitelisted|failed`,
`block_handlers_suppressed`, `manual_*`), and correlation adds
`mojosec:shadow:corroborations` and `campaigns_opened`.

### Admin Security authority and RuleSet governance

`GET /api/incident/admin/security` is the versioned operations read contract.
Users and validated per-user API keys retain their global permission authority
or, without it, the permitted read scope of the user's server-owned default
group. Group API keys/tokens receive exact-group, read-only case, incident,
event, and recommendation data; the group comes from the credential, never a
client parameter. It returns independently bounded envelopes
for `overview`, `cases`, `incidents`, `events`, `rules`, `ipsets`,
`recommendations`, and `schemas`. Every section carries status, observed time,
cutoff/window, and truncation. Lists remain bounded. Direct IDs return complete
retained detail through signed UTF-8-safe cursors bound to scope, object, field,
revision, digest, and offset. The final serializer scrubs authentication
secrets only; addresses, CIDRs, commands, paths, raw handler strings, metadata,
validation reasons, exceptions, and other operational evidence remain visible.
Current row counts and
append-only recommendation transitions are labelled exact; retention-limited
event/case learning is labelled sampled, and unprovable lifetime rates are
`unavailable`.

The view delegates to `services.admin_security.overview(request.DATA)`.
`sections`/`section` selects a comma-separated string or array from the roster
above, `limit` defaults to 50 and caps at 100, and `window_hours` defaults to 24
and caps at 2160. `case_id`, `incident_id`, `event_id`, `ruleset_id`,
`ipset_id`, and `recommendation_id` select direct detail; direct historical
lookup is not constrained by the list window. `chunk_cursor` resumes a large
detail value and returns `{schema_version, capabilities, chunk}`; concatenate
the chunk text until `complete=true`, then JSON-decode it when
`encoding="json"`. A truncated discovery-list envelope includes an opaque
`next_cursor`; continue with `sections=<the same section>` and
`page_cursor=<next_cursor>` to preserve the same scope-bound window snapshot
with keyset pagination. It returns
`{schema_version: 3, capabilities, sections: {name: {status, observed_at,
cutoff, window, truncated, next_cursor, data}}}` inside the standard REST
envelope. Collector exceptions degrade only that section to
`status="unavailable"` with
`reason="collector_unavailable"`. The `rules` section does not inline child
rules; valid typed handlers appear under `validation.handlers`, while action
responses for create/replace carry top-level typed handlers and children.
Direct recommendation detail also chunks the complete append-only transition
and execution-attempt evidence. Direct IPSet detail includes the checked proof
plane as retained by the truth service; its verified/partial/unknown label is
not recomputed or promoted by the transport.

`POST /api/incident/admin/security/action` is the governed RuleSet writer;
`POST /api/incident/ipset/action` is the client-facing alias for governed
IPSet lifecycle actions. Group identities are read-only and cannot reach these
global mutations. Validated per-user API keys keep the user's global write
permissions. Interactive writes use the deployment's configured
`FRESH_AUTH_WINDOW`/`FRESH_AUTH_ENFORCE` policy, plus typed confirmation,
and `expected_modified` for an existing object. The shared service accepts
`ruleset.create|replace|activate|deactivate|delete`,
`recommendation.approve|reject|cancel|reverse`, and
`ipset.enable|disable|sync`. RuleSet replacement is complete and inactive;
activation is separate, and catch-all activation also requires `ACTIVATE
CATCH-ALL RULESET <id>`.

The action view builds server-derived authority and delegates to
`services.admin_security.apply_action(...)`, returning
`{schema_version: 3, action, data}`. Database claims/finalization use short
transactions; checked firewall waits run outside them. Create accepts
`{action, confirm, ruleset}`. Existing RuleSet actions add `ruleset_id` and
`expected_modified`; recommendation actions instead add `recommendation_id`,
`expected_modified`, and optional `note` (maximum 256 characters); IPSet
actions use `{action, ipset_id, expected_modified, confirm}`. Exact
confirmations are `CREATE RULESET`, `<VERB> RULESET <id>`, `<VERB>
RECOMMENDATION <id>`, and `<VERB> IPSET <id>`. Unknown request fields are
rejected. HTTP 400 covers malformed actions/policies/confirmations, 404 a
missing object, 409 a stale revision or invalid state/scope, and 440 a required
authentication step-up. See the [web client contract](../../web_developer/security/README.md#admin-security-client-contract)
for complete request and response examples.

The `schemas` section publishes the complete aggregate field contract, allowed
condition fields, types, operators, bundling, typed handler arguments, and
caps. Raw handler URLs, `job://`/Python targets, unknown fields/operators, and
unsafe or oversized regex are rejected. Regex validation also refuses broader
backtracking ambiguity: repeated atoms with overlapping or unprovable
case-insensitive domains remain unsafe even when literals separate them, and
Unicode `IGNORECASE` equivalents participate in that overlap check. The safe
subset also rejects every unescaped alternation, capturing or flag-scoped
group, assertion, backreference, and unknown parser operation. Simple
literal/class/anchor patterns remain valid, and `\\|` or `[|]` matches a
literal pipe. Governed input always uses this atomic subset.

The strict subset is enforced for server-marked governed policies. Markerless
legacy policies retain their established comparator, regex, and dispatch
semantics, including custom handler paths. The generic RuleSet/Rule URLs retain
CRUD for those legacy rows but reject mutation or deletion of governed
aggregates and their children. IPSet
lifecycle uses the same authority through `ipset.enable`, `ipset.disable`, and
`ipset.sync`. The writer requires `expected_modified` and exact confirmation,
claims desired state under a short row lock, then waits for checked fleet truth
outside the transaction. Generic writes cannot change `is_enabled`, names are
immutable, deletion is retired in favor of disable tombstones, and source keys
are excluded from generic output.
---

## Fleet-Wide IP Blocking

The incident system is the **sole authority** for IP blocking decisions. OSSEC and other detection tools report events — they never block directly.

### Design principles

1. **OSSEC detects, the incident engine decides.** OSSEC active response (local blocking) is disabled. OSSEC only reports events via webhook.
2. **GeoLocatedIP is the source of truth.** All block state lives in the `GeoLocatedIP` model — `is_blocked`, `blocked_until`, `blocked_reason`, `is_whitelisted`.
3. **Checked exact-host convergence.** A block decision uses the distinct
   `execute_checked` protocol: one compatible runner represents each hostname,
   and only a complete identity-correlated semantic receipt set verifies.
4. **Whitelist overrides everything.** A whitelisted IP is never blocked, even by auto-escalation rules.
5. **Admin controls via CRUD + POST_SAVE_ACTIONS.** No dedicated REST endpoints for blocking — use the standard `GeoLocatedIP` REST interface with actions (`block`, `unblock`, `whitelist`, `unwhitelist`).

### How a block flows

Permanent blocks (`ttl=None`) and TTL blocks (`ttl > 0`) have different kernel
representations but one durable checked transition:

**Permanent block (ttl=None):**

```
GeoLocatedIP.block(reason, ttl=None)
  → DB desired state + incremented firewall_generation + pending tombstone
  → broadcast_execute_checked(...broadcast_reconcile_geolocated_ip...)
  → each exact host atomically normalizes direct-rule absence and the COMPLETE mojo_blocked set
  → generation-CAS clears pending only when every host proves the desired digest/rule counts
```

**TTL block (ttl > 0):**

```
GeoLocatedIP.block(reason, ttl=600)
  → DB desired state + incremented firewall_generation + pending tombstone
  → the same checked compound request normalizes direct-rule presence
  → the complete permanent aggregate is re-observed in the same host broker transaction
```

### How an unblock flows

**Cron (every 5 minutes): sweep_expired_blocks**

```
sweep_expired_blocks
  → Finds GeoLocatedIP where is_blocked=True AND blocked_until <= now
  → writes one durable absence generation per row
  → checked compound reconciliation proves direct absence + permanent aggregate
  → counts success only after complete fleet verification
```

**Admin unblock (`unblock` action on GeoLocatedIP):** uses the same
`unblock_checked()` absence tombstone and compound reconciliation. The public
`block()`/`unblock()` signatures remain compatible; callers that decide
success use their detailed checked companions.

### Startup recovery and fleet reconciliation

`sync_firewall` compares the kernel firewall on **the node that runs it** with the database's desired state and repairs differences. The hourly job and the startup hook both run this check.

```
sync_firewall (hourly, minute 0)
  → selects a capable runner per hostname and queues work on its direct channel
  → one per-host lock winner, for that host's shared kernel:
      → briefly lease and capture the constant-size desired generation
      → outside the lease, bound/snapshot rows and quarantine invalid objects
      → briefly revalidate the generation and batch-read/allocate fences
      → release the global lease before broker I/O
      → observe/repair/re-observe complete mojo_blocked membership, including empty
      → reconcile every valid IPSet row (enabled presence; disabled/cache absence tombstone)
      → check direct-rule counts in bulk, then repair mismatches
      → recheck desired state and fences before recording host observations
      → write matching host observations bound to fences, fingerprints, and heartbeat start
      → advance mojo:sync_firewall:last_sync:<host> for the observed valid generation
      → queue aggregate_firewall_truth; invalid siblings stay quarantined/pending

on_engine_start (this node's engine just started) — box-direct, forced
  → set mojo:sync_firewall:force:<host>
  → publish sync_firewall to this runner's own channel with its exact
    {host, runner_id, started} target
```

This:

- **Restores a rebooted node's blocks within seconds**, via the startup hook.
  The force token durably records the startup repair request and is cleared only
  after that exact incarnation completes verified local repair.
- Catches any blocks/removals left pending by partial checked operations.
- Catches drift on instances that joined after a block was issued.

`aggregate_firewall_truth` re-reads the exact current compatible-host roster.
Only matching fresh observations from every host clear shared Geo/IPSet
pending/error state; one successful host cannot overwrite another host's
failure. Quarantined objects remain pending without preventing valid siblings
from reaching verified state.

Up to one hour of exposure remains acceptable for a *newly issued* permanent block whose live broadcast a node missed — those target sustained threats, not short-lived TTL blocks that expire on their own. A node that **restarted** no longer waits that hour.

### firewall.py — iptables enforcement

`mojo.apps.incident.firewall` is the application-side semantic adapter. It is
only called in a JobEngine execution context as `ec2-user`; sudo authorizes
exactly the root-owned broker with an empty argument vector. The broker accepts
strict bounded JSON, owns all argv/restore construction and the permanent-set
identity (root config, or secure `mojo_blocked` default), serializes operations
with a fixed host lock, and returns typed status/normalization observations
without raw argv, stdout, stderr, environment, or restore text.

| Function | Description |
|---|---|
| `block(ip)` | Idempotent — adds iptables DROP rule for INPUT (and FORWARD if forwarding is enabled) |
| `unblock(ip)` | Idempotent — removes DROP rules |
| `is_blocked(ip)` | Checks `iptables-save` output |
| `ipset_add(name, ip)` | Adds a single IP to a named ipset. Creates the set (`hash:net`) if absent. Ensures the iptables DROP rule for the set exists. Idempotent. Returns True/False. |
| `ipset_del(name, ip)` | Removes a single IP from a named ipset. Idempotent. Returns True/False. |
| `ipset_load(name, cidrs)` | Creates/replaces a kernel ipset with the given CIDRs and adds an iptables DROP rule for it |
| `ipset_remove(name)` | Removes a kernel ipset and its associated iptables rule |
| `normalize_ip(ip, present)` | Observe, repair, and re-observe exact direct-rule multiplicity |
| `normalize_ipset(name, cidrs, present)` | Verify set type, family, membership and rule counts. Repair a single missing or extra member in place. Replace membership for larger differences and verify the result. |
| `normalize_geolocated_ip(...)` | Normalize direct and permanent-set truth while one broker host lock is held |

Firewall targets are canonical IPv4 only. IPv6 is refused with
`unsupported_family` before desired-state writes.

### Async jobs

| Job | Type | Description |
|---|---|---|
| `broadcast_block_ip` / `broadcast_unblock_ip` | Legacy broadcast | Compatibility handlers retained for old publishers; authoritative callers use checked compound reconciliation |
| `broadcast_ipset_add_blocked` / `broadcast_ipset_del_blocked` | Legacy broadcast | Compatibility handlers retained for old publishers; permanent membership is now reconciled as a complete checked set |
| `sweep_expired_blocks` | Cron (every 5 minutes) | Writes one checked absence generation per expired row and counts only fleet-verified removals |
| `sync_firewall` | Cron (hourly, minute 0), selected per host | The checked roster's one deterministic runner per hostname observes/repairs/re-observes that host's bounded valid IPv4 desired generation, including absence tombstones, then writes incarnation-bound fenced TTL observations. Busy, lease-expired, oversized, or unverified work raises into durable jittered job retry. Invalid siblings stay quarantined; the host marker advances only without operational failures. Also published box-direct by `on_engine_start`. |
| `aggregate_firewall_truth` | Follow-up job | Re-reads the exact current compatible-host roster and finalizes shared Geo/IPSet truth only from matching fresh fence/fingerprint observations for every host |
| `on_engine_start` | Job-engine startup hook | Sets this host's force flag and queues a forced `sync_firewall` on its own runner, so a rebooted node recovers without waiting for the hourly roster fanout. Publishes rather than touching the firewall directly — the broker refuses outside a JobEngine execution context. |
| `prune_events` | Cron (daily 9:45) | Deletes events older than `INCIDENT_EVENT_PRUNE_DAYS` with level < 6 |
| `prune_incidents` | Cron | Deletes resolved/closed/ignored incidents older than `INCIDENT_PRUNE_DAYS`. Skips incidents with `metadata.do_not_delete = True`. |
| `recheck_active_threats` | Cron (daily 4:20) | Re-scores up to `GEOLOCATION_RECHECK_THREATS_MAX` recently-active `GeoLocatedIP` rows so `threat_level` can decay. Skips `provider='mojo'` records and external blocklist lookups. |

### Why no public blocking endpoints?

Previously there were `ossec/firewall` and `ossec/firewall/block` endpoints. These were removed because:

- **Security risk**: Public endpoints that can block arbitrary IPs are an attack surface. Anyone who discovers them could denial-of-service legitimate users.
- **Single authority**: Block decisions must flow through the incident engine's rule evaluation, not bypass it via direct API calls.
- **Admin actions use CRUD**: Admins block/unblock via `GeoLocatedIP` POST_SAVE_ACTIONS, which are permission-gated by its documented `SAVE_PERMS` (`manage_users`, `manage_security`, or `security`).

---

## Bulk Blocking via IPSet

The `IPSet` model manages ipset-based bulk IP blocking for entire countries, datacenter ranges, and abuse lists. Unlike per-IP blocking via `GeoLocatedIP`, IPSet operates on large CIDR sets (thousands to hundreds of thousands of entries) using the Linux `ipset` kernel module for O(1) lookups.

### Model Fields

| Field | Description |
|---|---|
| `name` | Unique immutable 1–27 character ipset name (e.g., `country_cn`, `abuse_abuseipdb`); framework namespaces and the permanent aggregate are reserved |
| `kind` | Type of set: `country`, `datacenter`, `abuse`, `custom` |
| `source` | Data source: `ipdeny`, `abuseipdb`, `tor`, `blocklist_de`, `manual` |
| `source_url` | URL to fetch CIDR data from (auto-populated for known sources) |
| `source_key` | API key or identifier for the source (e.g., country code, API key) |
| `data` | TextField containing the CIDR list (one per line) |
| `is_enabled` | Desired set presence; it is not proof of observed kernel state |
| `cidr_count` | Number of CIDRs currently loaded |
| `last_synced` | Timestamp of the latest checked dispatch or exact aggregated observation; inspect `sync_error`/current evidence rather than treating the timestamp alone as proof |
| `sync_error` | Bounded pending/quarantine/error code; only checked fleet truth or aggregation of matching fenced observations from the exact current compatible-host roster clears it |

`services.admin_security._ipsets()` recomputes `enforcement_status` from the
exact current roster and fresh fenced observations on every read; it does not
promote an old `last_synced`/empty-error pair to verified.

### Governed lifecycle actions

| Action | Description |
|---|---|
| `ipset.sync` | Reconcile the row's exact desired state on the compatible host snapshot |
| `ipset.enable` | Persist enabled desired state, then prove exact set/rule presence |
| `ipset.disable` | Persist a durable absence tombstone, then prove set/rule absence |

### How it works

1. CIDR data is stored as canonical, sorted, deduplicated IPv4 networks (one per line); invalid/IPv6 input refuses the whole update.
2. The lifecycle path briefly leases the desired write/fence, releases before network and broker I/O, then reacquires for post-I/O revalidation/finalization.
3. A v2 checked sync selects one compatible runner per hostname, binds its heartbeat `started` incarnation, and refuses before publication if the exact roster cannot be proven compatible.
4. Each host validates the fence in short lease phases before and after it observes, atomically normalizes, and re-observes the `hash:net` family, full membership count/digest, and exact INPUT/FORWARD rule multiplicity.
5. Lookups are O(1) regardless of set size, making it practical to block entire countries or large abuse lists.
6. Names are immutable/reserved, including the configured permanent-aggregate name; new rows start disabled, generic enable/delete paths are closed, and disabled/cache rows remain reconciliation tombstones.

### REST Endpoint

| Endpoint | Auth | Description |
|---|---|---|
| `/api/incident/ipset` | `view_security` / `security` (read), `manage_security` / `security` (metadata/CIDR write) | Bounded model surface; lifecycle fields and deletion are closed |
| `/api/incident/ipset/action` | global `manage_security` / `security`; configured freshness for interactive sessions; validated per-user API keys retain global permission | `{action, ipset_id, expected_modified, confirm}` governed lifecycle writer |

### Setup Examples

Use the helper classmethods to create common configurations:

```python
from mojo.apps.incident.models import IPSet

# Block traffic from specific countries
IPSet.create_country("cn")
IPSet.create_country("ru")
IPSet.create_country("ir")

# Block known abusive IPs via AbuseIPDB
IPSet.create_abuse_list("your-api-key-here")
```

### Cron: Weekly Refresh

A weekly cron job (Sunday 3:00 AM) calls `refresh_ipsets`, which iterates all enabled IPSet records, re-fetches data from their configured sources, updates the `data` field, and syncs the updated sets fleet-wide.

### Cron: Threat List Cache Refresh (`tor_exits`, `blocklist_de`)

A separate 6-hourly cron, `refresh_threat_lists`, keeps two **cache-only**
IPSet rows warm — `tor_exits` (source `tor`) and `blocklist_de` (source
`blocklist_de`). They are created with `is_enabled=False` and refreshed via
`refresh_from_source()` only — never `sync()` — so they are excluded from
`refresh_ipsets` and never reach the kernel firewall as membership. The
hourly/startup `sync_firewall` still reconciles their desired absence and
removes any kernel drift. They exist purely so
`mojo.helpers.geoip.detection.detect_tor()` and
`check_blocklist_de()` can read from the DB cache instead of downloading the
full list on every lookup. See
[account/geoip.md](../account/geoip.md#threat-list-caches-tor-exit-list-blocklistde)
for the reader side. **These rows cannot be enabled** — the REST `enable`
action rejects them and `sync()` no-ops for them even if the flag is
force-set, so the entire Tor exit list / blocklist.de list can never be
pushed into the fleet-wide firewall.

Cache-only refreshes store the IPv4 subset of a mixed-family feed and report
the number of well-formed IPv6 entries dropped in the job log. Malformed lines
still fail the refresh atomically, preserving the prior cache snapshot. A feed
with IPv6 entries but no IPv4 entries is also refused and keeps the prior list.
Kernel-bound IPSets remain strictly IPv4-only and reject IPv6 data.

### Async Jobs

| Job | Type | Description |
|---|---|---|
| `broadcast_reconcile_firewall_set` | Checked exact-host | Normalizes and returns bounded semantic set truth |
| `broadcast_sync_ipset` | Legacy broadcast | Compatibility handler; governed callers use checked reconciliation |
| `broadcast_remove_ipset` | Legacy broadcast | Compatibility handler; governed disable uses a checked absence tombstone |
| `refresh_ipsets` | Cron (weekly, Sunday 3:00 AM) | Re-fetches source data for all enabled IPSets and syncs fleet-wide |
| `refresh_threat_lists` | Cron (every 6 hours) | `refresh_from_source()` only, for the cache-only `tor_exits`/`blocklist_de` IPSet rows — never syncs to the firewall |

---

## Group Context

Every `Event` and `Incident` carries an optional reference to the `account.Group` that originated the signal.

### Fields

Both `Event` and `Incident` have:

```
group  — nullable FK to account.Group (on_delete=SET_NULL, db_index=True)
```

The FK is `SET_NULL`, so deleting a group does not lose the event. Group identity is also snapshotted into `event.metadata` at creation time (see below), so audit records survive group renames and deletions.

### Auto-derivation in `report_event()`

`incident.report_event(...)` resolves the group via this precedence:

1. Caller-supplied `group=` kwarg — including explicit `group=None` which suppresses derivation
2. `request.group` — the group resolved from the current request context

`isinstance(Group, ...)` is enforced so plain IDs or strings are never set as the FK value.

Both `group_id` and `group_name` are mirrored into `event.metadata` at creation time. This snapshot survives group deletion (`SET_NULL` drops the FK, but metadata persists) and group renames (name is copied at event-creation time).

### Auto-stamping from `MojoModel`

`MojoModel.report_incident` and the class-level methods also auto-stamp group context:

| Method | Group source |
|---|---|
| `instance.report_incident(...)` | `self.group` when the instance has a `.group` attr that is a `Group` instance |
| `MyModel.class_report_incident(...)` | `request.group` |
| `MyModel.class_report_incident_for_user(...)` | `request.group` |

All three use `setdefault("group", ...)` so a caller-supplied `group=None` is never overwritten.

### Incident inheritance

When events are bundled into an incident via `Event.get_or_create_incident` and `Event.link_to_incident`:

- **New incident** — `Incident.group` is seeded from the first (seed) event's group.
- **Existing incident** — group is reconciled as events link in:
  - If the incident has no group yet and has not previously had a mismatch, it inherits the event's group.
  - If the incident's group differs from the event's group, the incident's group is set to `None` and `metadata.group_mismatch=True` is stamped on the incident.

`group_mismatch` is audit-stable — it is set once and never cleared, even if later events share the same group. It indicates that the incident aggregated activity from more than one group.

### Metadata snapshot

At event-creation time, `event.metadata` is populated with:

| Key | Value |
|---|---|
| `group_id` | `group.pk` |
| `group_name` | `group.name` (at time of event) |

These are written unconditionally when a group is resolved. Audit records remain readable even after the group is deleted.

---

## Core Models

| Model | Purpose |
|---|---|
| `Event` | A single raw signal — one occurrence of something noteworthy |
| `RuleSet` | A named policy: which events match, how to bundle them, what to do |
| `Rule` | A single field-level condition within a RuleSet |
| `Incident` | A correlated group of related events requiring attention |
| `IncidentHistory` | Audit trail of incident state changes |
| `Ticket` | An actionable work item linked to an incident |
| `TicketNote` | A note or status change attached to a ticket |
| `IPSet` | A bulk IP blocking set (country, datacenter, abuse list) managed via ipset |

### Record media attachments

`TicketNote.media` and `IncidentHistory.media` are singular, nullable references
to `fileman.File`. REST callers may supply one existing File id, `null`, or a
compatible inline File payload. Existing-id resolution and File VIEW permission
use the shared File relation path; the incident models add one domain validator
after that candidate has been resolved.

An attachment is accepted only when the File is active and completed, its
`FileManager` is active, and both the File and manager have exactly the same
`group_id` as the parent `Ticket` or `Incident`. This also defines the groupless
case: both attachment rows must be groupless, while normal File VIEW permission
still decides whether the caller may use the File. All lifecycle and scope
failures use the same 400 response and do not persist the record.

Ticket notes derive `group_id` from their parent before their first save, even
if the request supplies another group. This replaces the former post-save repair
without changing note text, action-response, Maestro, or LLM processing order.
Incident history keeps its supplied group as audit provenance; it is not rewritten
from the parent. Deleting an attached File sets `IncidentHistory.media` to null so
the history row and its provenance survive.

Both record types serialize `media` with File's exact `reference` graph:
`id`, `filename`, `content_type`, and `category`. Storage paths, tokens, URLs,
manager details, ownership, metadata, and renditions are never included.

---

## Reporting Events

### From any Python code

```python
from mojo.apps import incident

incident.report_event(
    "User exceeded rate limit",
    title="Rate Limit Hit",
    category="rate_limit",
    scope="api",
    level=4,
    request=request,
    uid=request.user.id,
)
```

`report_event` is the primary API. It:
1. Creates an `Event` record with all fields and metadata populated
2. Resolves `group` via caller `group=` kwarg → `request.group` and snapshots `group_id`/`group_name` into metadata
3. Calls `event.sync_metadata()` to enrich with geo-IP data
4. Calls `event.publish()` to run rule matching and incident creation

To suppress group derivation even when `request.group` is set, pass `group=None` explicitly.

### Deferred reporting — `defer=True` (routine 4xx)

`report_event(..., defer=True)` lets a request thread hand steps 1, 3 and 4 to
a job instead of paying for them before the response. The REST dispatcher
(`mojo/decorators/http.py` `dispatch_error_handler`) passes it for every
**4xx** it reports — permission denials, other `MojoException`s below 500
(`mojo_rest_error`, including the 404 from `get_instance_or_404`), bare
`PermissionError` (`api_denied`) and `ValueError` (`rest_value_error`). A
**5xx** never defers: the 500 page shows the incident id as its reference and
the row has to exist for that.

What happens on a deferred call:

1. `_create_event_dict` runs on the request thread exactly as before — it
   reads only the request object, so the ip, path, method, user, masked
   bearer, group snapshot and host-sensitive masking are all captured at
   request time.
2. That dict is parked in Redis under a one-off key `incident:queued:<hex>`
   with a one-day TTL, and a job is published on the `incident_handlers`
   channel: `mojo.apps.incident.asyncjobs.record_queued_event` with payload
   `{"key", "category", "uid"}` only. **The request facts never go into the
   job row**: job payloads are readable with `view_jobs`, and incident
   metadata (emails, request bodies, stack traces) is `view_security` data.
3. `report_event` returns `None` — there is no row yet.
4. The job (`reporter.write_queued_event`) claims the facts with a MULTI
   get+delete, re-resolves the group (a group deleted meanwhile becomes
   `None`; the metadata snapshot keeps its id and name), geolocates the
   source IP, then saves and `publish()`es — rules, incidents and handlers fire as they always did,
   just from the job. A second run of the same job finds nothing and writes
   nothing.

It stays inline — today's path, returning the `Event` — when:

- the category is in `reporter.sync_categories()`: the built-in
  `reporter.SYNC_CATEGORIES` (the threat-intel confirmed/suspect categories,
  the auth-failure categories, `invalid_token`, `expired_token`) **plus**
  anything listed in `INCIDENT_SYNC_CATEGORIES`. The setting adds to the
  built-in list; it cannot remove from it. Read with `get_static`, so it
  lives in the settings file, not in a DB `Setting` row;
- `mojo.apps.jobs` is not in `INSTALLED_APPS`;
- queueing fails for any reason (facts not JSON, Redis down, the publish
  refused or unconfirmed). The Redis copy is deleted first, so a job row that
  jobs committed but could not confirm finds nothing if an operator requeues
  it — the inline write is the only one.

The group read and the insert are one transaction, and on PostgreSQL the
group is read `FOR KEY SHARE`. A `Group.delete()` running at the same time
(see the account Group docs) and this write take turns: if the write locked
first, the delete waits and then sets the event's group to `NULL`; if the
delete locked first, the write waits, finds the group gone and saves the
event with group `None`; if that delete rolls back, the event keeps its
group. Either way the event is saved and the delete succeeds (#13087).
The source IP's geolocation is looked up before that transaction, so a rival
insert of the same IP, or a provider call, never runs under the group lock
or breaks the insert.
`publish()` runs after that transaction and is not covered: if the group is
deleted between the two, the incident work for that event can fail, while
the event row itself is kept.

Consequences to know about:

- `Event.created` is when the job ran, normally well under a second after the
  request. A runner must consume `incident_handlers` (the default
  `JOBS_CHANNELS` does) or deferred 4xx events wait for one — up to the
  one-day expiry, after which they are dropped.
- Tests that assert on a dispatcher 4xx event must run the queued write
  first: `th.run_pending_jobs(channel="incident_handlers",
  func=reporter.QUEUED_EVENT_JOB, payload={"uid": uid})` — scope the payload
  filter to the test's own user (or `category` + `uid=None` for an anonymous
  request). Do it before zero-count checks too, or they pass vacuously. See
  `tests/test_incident_core/deferred_events.py`.

### Rate-limited reporting — `report_event_suppressed`

`report_event` files unconditionally — one call, one row. That is wrong when the
diagnostic sits on an **attacker-amplifiable** path: a public endpoint, or a
value a low-trust party (a tenant) can write. There, an anonymous caller can
drive the rate at which you file events, turning your incident table into a flood
sink. `report_event_suppressed` is the reusable answer.

```python
from mojo.apps import incident

filed = incident.report_event_suppressed(
    "refused redirect_uri 'https://evil.example/x' — not on any allowlist",
    key=host,                       # the suppression unit (host, source, group id)
    title="Refused redirect_uri",
    category="auth:oauth_redirect_refused",
    level=3,
    request=request,
    window=3600,                    # seconds; one event per (category, key) per window
    budget=50,                      # optional: cap DISTINCT keys per window
    fail_open=False,                # drop on a Redis outage (see below)
    redirect_host=host,             # extra kwargs -> event metadata
)
```

Signature:

```python
report_event_suppressed(details, key, title=None, category="api_error", level=1,
                        request=None, scope="global", window=3600, budget=None,
                        fail_open=True, *, connection=None, **kwargs) -> bool
```

- **Returns `bool`** — `True` when an event was filed, `False` when it was
  suppressed (already reported this window), dropped (over budget), or the report
  itself failed. It **never raises**: every failure mode is swallowed, so a
  broken incident plane can never turn a check on a public endpoint into a 500.
- **`key`** is the suppression unit. `(category, key)` is filed at most **once per
  `window`**. Choose the unit that is useful to an operator and bounded by
  something other than the attacker — a host, a config source name, a group id —
  never the raw attacker-controlled string.
- **`window`** (default 3600s) is the suppression period. It is a **rolling** TTL:
  the notice key is written with `ex=window` on the first report and refreshed
  only on the next window, so a pair reported once stays quiet for up to `window`.
- **`budget`** (default `None` = unlimited) caps the number of **distinct keys** a
  category may file in one fixed wall-clock bucket. Use it when the caller can mint
  unbounded distinct keys (many hosts, many groups) so per-key suppression alone
  would still let the total grow without bound. When the budget is first exceeded,
  **one** `level=4` "budget exhausted" marker event is filed (so the cap is
  visible) and further keys are dropped silently until the bucket rolls over.
- **`fail_open`** decides Redis-outage behavior. `True` (default) files
  **without** suppression and logs a single warning per process — right for a
  low-rate, trusted-provenance diagnostic that must not be lost. `False` **drops**
  the event when Redis is unreachable — right for a public, amplifiable category,
  where an outage must not become an open floodgate into the incident table.
- **`group=None`** in `kwargs` is honored exactly as in `report_event` (suppresses
  the request-group auto-stamp); any other extra kwarg lands in event metadata.
- **`connection`** is a keyword-only test seam — a Redis-like object exposing
  `set`/`incr`/`expire`. `None` (the default) resolves the shared process
  connection exactly as before; production callers never pass it.

**Atomicity.** The notice key is claimed with `redis.set(key, "1", nx=True,
ex=window)` — a single atomic round-trip, so two concurrent workers can never both
pass the check for the same `(category, key)`. There is no read-then-write race.

**Test helpers.** `incident.notice_key(category, key)` and
`incident.budget_key(category, window)` return the exact Redis keys the helper
uses, so a test can clear precisely the keys it will exercise (the DB and Redis
are long-lived) instead of flushing Redis:

```python
from mojo.apps.incident import notice_key, budget_key
from mojo.helpers.redis import get_connection

redis = get_connection()
redis.delete(notice_key("auth:oauth_redirect_refused", "app.example.com"))
redis.delete(budget_key("auth:oauth_redirect_refused", 3600))
```

> The older `redirect_allowlist.report_unlisted_destination` hand-rolls the same
> Redis suppression and predates this helper; new code should use
> `report_event_suppressed`.

### From a MojoModel instance

```python
# Report an event tied to a specific model instance (auto-fills model_name, model_id)
self.report_incident(
    "Suspicious edit attempt",
    event_type="security_alert",
    level=5
)

# Report at the class level with request context
MyModel.class_report_incident(
    "Unauthorized list attempt",
    event_type="permission_denied",
    request=request
)
```

### Automatically — permission denials

Every permission denial issued by `MojoModel`'s permission system is automatically reported as an event. The REST dispatcher in `mojo/decorators/http.py` is the single emission site — events are only recorded when the request actually responds 401 or 403, never on recovery paths that return 200.

| Category | HTTP | Trigger |
|---|---|---|
| `unauthenticated` | 401 | Unauth request hit a perm-gated endpoint |
| `user_permission_denied` | 403 | User lacks system-level perms |
| `view_permission_denied` | 403 | `instance.check_view_permission` rejected |
| `edit_permission_denied` | 403 | `instance.check_edit_permission` rejected |
| `group_member_permission_denied` | 403 | Group-scoped perm check failed |
| `feature_disabled` | 403 | `CAN_UPDATE/CAN_DELETE/CAN_CREATE/CAN_BATCH = False` on the model. Per-row batch drops (`CAN_UPDATE`/`CAN_CREATE` false on an individual batch row, branch `batch_can_update_false`/`batch_can_create_false`) are the n/a exception — no HTTP error, batch response still returns 200 |
| `fk_attach_denied` | n/a | FK field silently skipped during save because the target is missing or not viewable. The skip itself is no HTTP error and the parent save normally still returns 200, but a later group check, or the model's own guard on the field, can refuse it with 403 |
| `batch_row_denied` | n/a | Batch row dropped by the per-row instance permission check — no HTTP error, batch response still returns 200 |
| `group_move_denied` | 403 | An update would move the row to another group without save permission there (#12924). Reported directly (inline, level 4) before the 403; the dispatcher also files its usual `user_permission_denied` row with branch `group_move` |
| `group_create_denied` | 403 | A create would land in a group other than the request's without create permission there (#11429). Reported directly (inline, level 4) before the 403; the dispatcher also files its usual `user_permission_denied` row with branch `group_create` |

**Recovery paths emit no events.** When a list endpoint returns HTTP 200 with a scoped or empty result (Group list fallback, owner/group-filtered list, `MOJO_REST_LIST_PERM_DENY=False` branch), no denial event is recorded.

**`fk_attach_denied` metadata fields:** `field_name`, `related_model`, `related_id`, `branch`. These can be matched by Rules to alert when users attempt to attach records they cannot view. `branch` is `related_pk_missing` or `related_save_pk_missing` when no record has that id; the caller gets the same answer either way (#8351). `related_id` is the id the caller sent.

**`group_move_denied` metadata fields:** `model_name`, `model_id`, `from_group_id`, `to_group_id` (`None` for a move to no group), `request_path`. See [Moving a row to another group](../rest/permissions.md#moving-a-row-to-another-group).

**`group_create_denied` metadata fields:** `model_name`, `requested_group_id`, `landing_group_id` (`None` for a row that would land in no group), `request_path`. See [Creating a row in another group](../rest/permissions.md#creating-a-row-in-another-group).

**`batch_row_denied` metadata fields:** `branch` (`batch_update`/`batch_create`), `index`, `instance_id`, `model_name`, `request_path`. Emitted per dropped row from `on_rest_handle_batch` — see [Batch Save Permissions](../rest/permissions.md#batch-save-permissions).

**`feature_disabled` batch metadata fields:** same shape as `batch_row_denied` — `branch` (`batch_can_update_false`/`batch_can_create_false`), `index`, `instance_id`, `model_name`, `request_path`. Emitted per row dropped from `on_rest_handle_batch` because `CAN_UPDATE`/`CAN_CREATE` is `False`, distinct from the whole-request `feature_disabled` raised for `CAN_BATCH=False` itself (which carries the standard `PermissionDeniedException` metadata instead).

No extra code required — the dispatcher handles this automatically for all framework 401/403 paths. The 401/403 rows the dispatcher files are written by a job a moment after the response — see [Deferred reporting](#deferred-reporting--defertrue-routine-4xx); `fk_attach_denied`, `group_move_denied`, `group_create_denied`, `batch_row_denied` and per-row `feature_disabled` are reported directly and stay inline.

### Browser reports — `POST /api/incident/event/client`

Public crash and debug reports from web apps (maestro #4125), handled by
`mojo/apps/incident/services/client_report.py`. It never raises: every
refusal is a returned `400` / `413`, so a bad report cannot file an error
event about itself.

- **Category** must be `frontend:` plus `[a-z0-9_.:-]`, at most 64.
- **Scope** is forced to `web`.
- **Level** is clamped to `1..min(6, INCIDENT_LEVEL_THRESHOLD - 1)`
  (`client_report.normalize_level`); a differing sent value is kept as
  `claimed_level`. A crash report therefore never opens an incident by level
  and never reaches the default LLM triage.
- **Metadata** is allowlisted and bounded (`stack_trace`, `component_stack`,
  `app`, `environment`, `build`, `reference`, `page_path`, `filename`,
  `lineno`, `colno`); paths lose their query string and fragment.
- **Identity** (`uid`, `source_ip`, `http_*`, `user_*`, `metadata.reporter`)
  comes from the request. The group is `event_intake.trusted_group(request)`;
  an untrusted `?group=` is kept as `claimed_group_id`.
- **Filing** is one `report_event_suppressed(..., scope="web", window=300,
  fail_open=False)` call: suppression key sha256(category | message[:200] |
  first stack line | uid-or-ip). Redis down means the report is dropped.
- **Limits:** `strict_rate_limit("incident_client_report", ip_limit=60,
  muid_limit=20)` and a 64 KB `CONTENT_LENGTH` cap.

No shipped RuleSet with a handler matches `web` / `frontend:*`, so crash
reports land on the catch-all, which has no handler. **To be paged on crash
reports, write a RuleSet** for category `web` (all crash reports) or a
specific `frontend:*` category, with the handler you want.

### Submitted events — `POST /api/incident/event`

Any signed-in user, API key or group token may submit an event
(`CREATE_PERMS = ["all"]`; anonymous is `401`). `Event.on_rest_handle_create`
replaces the generic field loop for creates only (reads, the operator `pk`
save and delete are unchanged) and calls `event_intake.submit(request)`:

- **Trusted columns** are the server's: `uid` is the signed-in person or the
  API key's linked member (`_resolve_stamp_actor`; an unlinked key files no
  uid), `source_ip` is `request.ip`, `group` is `trusted_group(request)` (a
  confined credential's own group, or a group the person belongs to or
  operates as `manage_security`/`security`).
- **Claims** are flat metadata keys: a sent `uid`, `source_ip`,
  `country_code` or `incident` becomes `claimed_uid`, `claimed_source_ip`,
  `claimed_country_code`, `claimed_incident_id`; an untrusted `?group=`
  becomes `claimed_group_id`; a client metadata key the server owns
  (`event_intake.RESERVED_METADATA_KEYS`) becomes `claimed_<key>`.
- **`metadata.reporter`** is `safe_actor_context(request)` — the credential
  kind and user/key ids. Account security history
  (`GET /api/account/security-events`) excludes every row that carries it.
- **Publication** is `event.publish(allow_default_llm=False)`, inline. The
  claimed `level` is kept and RuleSets judge it, but a claim never spends
  autonomous LLM triage; write a RuleSet with an LLM handler for that.
- **Receipt** is `{"status": true, "data": {"id": n}}` — never the row,
  whose default graph nests the shared incident.
- **Rules** may match the claims: `claimed_uid` (int), `claimed_source_ip`
  (str) and `claimed_group_id` (int) are in the governed writer's
  `FIELD_SCHEMAS`; legacy rules read any flat metadata key.

Any signed-in member can still submit an event that a shipped RuleSet reacts
to (a notification, a ticket, a block). It now names the real sender and a
`block://` handler acts only on the sender's own address.

---

## Event Fields

| Field | Description |
|---|---|
| `level` | Severity 0–15. 0–3 informational, 4–7 warning, 8–15 critical |
| `scope` | Logical domain: `"global"`, `"account"`, `"payment"`, etc. |
| `category` | Dot-namespaced event type: `"auth:failed"`, `"permission_denied"` |
| `source_ip` | IP address of the originating request. `CharField(max_length=45)`, nullable — holds a full IPv6 address or `None` |
| `hostname` | Server hostname (auto-populated from `socket.gethostname()`) |
| `uid` | The person the event is about. An explicit `uid=` (including `uid=None` passed on purpose) always wins. Without one, it is the attributed person: the signed-in user, or an API key's linked member; `None` for an unlinked reference-mode key. Never the key's own id. When a signed-in requester differs from the stored `uid`, the requester's id is stored as `metadata.actor_uid` (server-set; a client-sent `actor_uid` on `POST /api/incident/event` becomes `claimed_actor_uid`), while `user_name`/`user_email` keep describing the requester. A key request also stores `metadata.api_key_id` and `metadata.api_key_name` |
| `country_code` | ISO 3166-1 alpha-2 country code (auto-populated via GeoIP) |
| `title` | Short human-readable summary |
| `details` | Full description, stack trace, or structured message |
| `model_name` | Related model (e.g., `"account.User"`) |
| `model_id` | Related model instance PK |
| `group` | Nullable FK to `account.Group` — auto-derived from request or caller context (see [Group Context](#group-context)) |
| `metadata` | JSON bag of arbitrary context — also used by Rules for field matching. Always includes `group_id` and `group_name` snapshots when a group is resolved. |

### Custom metadata — pass anything as keyword arguments

Any extra keyword argument passed to `report_event` is automatically stored in `metadata` and becomes available for rule matching. There is no need to build a dict manually:

```python
incident.report_event(
    "Failed login attempt",
    category="auth:failed",
    level=5,
    request=request,
    username=attempted_username,   # custom
    attempt_count=7,               # custom
    auth_method="password",        # custom
)
```

All three custom fields end up in `event.metadata` alongside the standard ones. A Rule with `field_name="attempt_count"` and `comparator=">="` and `value="5"` would match this event.

Any kwarg value that is a dict is automatically sanitized before being stored — sensitive keys (`password`, `token`, `api_key`, `secret`, `authorization`, etc.) are replaced with `*****`. This means passing `request_data=request.DATA` is safe even when the request contains a password field.

When a `request` is passed, metadata is also automatically enriched with:

```
request_ip, http_path, http_protocol, http_method,
http_query_string, http_user_agent, http_host,
user_name, user_email (if authenticated)
bearer (if authenticated, masked via mask_token)
```

**Bearer masking**: when the request is authenticated and carries a bearer token, `event_metadata["bearer"]` stores only a masked tail — typically `"****<last4>"` — via `mojo.helpers.logit.mask_token`. This is enough for support to correlate a token to a user-reported incident without leaving a replayable credential in the audit log. Tokens of length ≤ 4 are fully masked (`"*****"`) with no reveal. Masking is forward-only: pre-existing event rows keep whatever was stored at the time.

---

## Level Guide

| Range | Meaning | Typical Use |
|---|---|---|
| 0–3 | Informational | Routine activity worth recording |
| 4–6 | Warning | Anomaly, policy violation, soft error |
| 7–9 | Elevated | Attack pattern, repeated failures, suspicious behavior |
| 10–14 | High severity | Confirmed attack, data integrity issue |
| 15 | Critical | System compromise, emergency |

Events with `level >= INCIDENT_LEVEL_THRESHOLD` (default: `7`) automatically create or escalate an incident even without a matching RuleSet.

---

## Rule Engine

The rule engine evaluates each event against configured RuleSets. It is the mechanism that separates signal from noise.

### RuleSet

A RuleSet defines:

- **`name`** — Human-readable policy name. There is no separately persisted
  RuleSet `description` field.
- **`category`** — Which event category it applies to (matched by `scope` first, then `category`)
- **`priority`** — Evaluation order (lower = higher priority). First matching RuleSet wins. Hand-crafted defaults use 1–50; the LLM agent defaults new rulesets to priority 50, leaving room below for rules that must match first.
- **`match_by`** — `ALL` (all rules must match) or `ANY` (any rule can match)
- **`bundle_by`** — How to group events into one incident (see bundling below)
- **`bundle_minutes`** — Time window for bundling. `0` = disabled, `None` = unlimited, `>0` = window in minutes
- **`handler`** — What to do when a RuleSet triggers (see handlers below)
- **`trigger_count`** — Fire the handler when the incident reaches this many events. `null` = fire immediately on the first event.
- **`trigger_window`** — Only count events within this many minutes when checking `trigger_count`. `null` = count all events on the incident regardless of age.
- **`retrigger_every`** — Re-fire the handler every N additional events after the initial trigger. `null` = fire once only.

The governed aggregate accepts canonical `match_by`; `match_type` is not an
alias and is rejected alongside `description`.

### Rule

Each Rule checks one allowlisted Event fact against a target value:

| Field | Description |
|---|---|
| `field_name` | The metadata key to inspect. Use bare names like `http_url`, `level`, `risk_score` — do not prefix with `metadata.` |
| `comparator` | `==`, `>`, `>=`, `<`, `<=`, `contains`, `regex` |
| `value` | The target value |
| `value_type` | `str`, `int`, `float`, `bool` |
| `index` | Evaluation order within the RuleSet |

`Rule.check_rule()` delegates to `services.rule_validation.evaluate_rule()`.
Model columns are authoritative and metadata is only a fallback for computed
detector fields, so metadata cannot shadow `level`, `category`, or another
stored column. A legacy `metadata.` prefix is stripped. Server-marked governed
policies use strict field/operator/regex validation. Markerless legacy policies
retain their established evaluator semantics after upgrade.

Governed Admin Security writes accept only the fields, value types, and
operators published by `rule_validation.public_schema()`; this includes the
standard Event facts and the three IP-rate fields below. The legacy evaluator
continues to read an older syntactically safe metadata/property name so an
upgrade does not silently disable an existing defensive rule, but the policy
must be replaced through the governed writer before it can be reactivated.

### Rate fields — matching on an IP's recent behaviour

Three explicitly allowlisted computed properties support rules about a source
IP's recent behaviour rather than about the single event in hand. All three are
scoped to `GEOLOCATION_INTERNAL_THREAT_WINDOW_HOURS` (24h) and share the
allowlists described in
[account/geoip.md](../account/geoip.md#threat-intelligence).

| Field | Value |
|---|---|
| `ip_recent_attack_events` | Count of allowlisted attack-category events (confirmed + suspect) for this event's `source_ip` in the window. `0` when the IP is clean or unset. |
| `ip_recent_distinct_targets` | Distinct user accounts those suspect-category events named. One person fumbling their own password scores `1`; a stuffing run scores many. |
| `ip_recent_distinct_devices` | Distinct pre-existing `BouncerSignal.muid`s seen behind the IP — a NAT/office egress scores high. **`None`** when the deployment has no bouncer telemetry, and `check_rule()` treats `None` as no-match, so a rule on this field fails **closed**. |

```python
# Block only an address that has been at it a while AND is spraying accounts,
# and is not obviously a shared office egress.
rs = RuleSet.objects.create(
    category="invalid_password",
    name="Credential stuffing — sustained and broad",
    bundle_by=BundleBy.SOURCE_IP,
    bundle_minutes=60,
    match_by=MatchBy.ALL,
    handler="block://?ttl=3600",
    trigger_count=5, trigger_window=60,
)
Rule.objects.create(parent=rs, index=0, field_name="ip_recent_attack_events",
                    comparator=">=", value="25", value_type="int")
Rule.objects.create(parent=rs, index=1, field_name="ip_recent_distinct_targets",
                    comparator=">=", value="10", value_type="int")
```

**No default RuleSet ships using these fields, and that is deliberate.** Each is
a database aggregate evaluated on the event publish path; a shipped default
would put that cost on every event in every deployment. Opt in when your traffic
justifies it, and pair the fields with a `trigger_count` so the aggregate is not
the only gate.

The three values are computed together and memoised on the event instance
(`Event._ip_stats`) — `check_by_category()` walks every RuleSet in a category, so
one event can read a field many times, and without the memo each read would be a
fresh query.

### Bundling

Bundling controls how related events are collapsed into a single incident rather than creating a new one for each event.

| `bundle_by` value | ID | Groups events by |
|---|---|---|
| `NONE` | 0 | Each event creates its own incident |
| `HOSTNAME` | 1 | Same server |
| `MODEL_NAME` | 2 | Same model type |
| `MODEL_NAME_AND_ID` | 3 | Same model instance |
| `SOURCE_IP` | 4 | Same source IP |
| `HOSTNAME_AND_MODEL_NAME` | 5 | Same server + model type |
| `HOSTNAME_AND_MODEL_NAME_AND_ID` | 6 | Same server + model instance |
| `SOURCE_IP_AND_MODEL_NAME` | 7 | Same IP + model type |
| `SOURCE_IP_AND_MODEL_NAME_AND_ID` | 8 | Same IP + model instance |
| `SOURCE_IP_AND_HOSTNAME` | 9 | Same IP + server |
| `GROUP_ID` | 10 | Same group (tenant) — recommended for multi-tenant noise isolation |
| `GROUP_AND_MODEL_NAME` | 11 | Same group + model type |
| `GROUP_AND_MODEL_NAME_AND_ID` | 12 | Same group + model instance |
| `GROUP_AND_SOURCE_IP` | 13 | Same group + source IP — recommended default for multi-tenant attack-pattern detection |

### Thresholds (trigger_count)

A RuleSet can defer its handler until a minimum event count is reached. Until the threshold is crossed, the incident stays at `pending`. Once it is reached, the incident transitions to `new` and the handler fires.

Use `trigger_window` to restrict the count to events within a recent time window — useful when the same incident might accumulate events over hours or days but you only want to trigger on a burst.

```python
RuleSet.objects.create(
    category="auth:failed",
    name="Brute Force Detection",
    bundle_by=BundleBy.SOURCE_IP,
    bundle_minutes=10,
    handler="block://?ttl=3600,ticket://?status=new&priority=8&category=security",
    trigger_count=10,       # Wait for 10 events on this incident
    trigger_window=10,      # Only count events from the last 10 minutes
)
```

Until 10 events accumulate within the window, the incident sits at `pending`. Once the threshold is crossed, it transitions to `new` and the handler fires — blocking the IP fleet-wide and creating a ticket.

> **`bundle_minutes` must cover `trigger_window`.** The count is per-incident. With `bundle_minutes=0` (bundling disabled) every event creates its own incident, so the count never climbs past 1 and the `trigger_count` **disables the ruleset** instead of deferring it. Set `bundle_minutes` to at least `trigger_window`.

Any RuleSet with a `block://` handler and no `trigger_count` fires on the **first** matching event. That is correct only when no legitimate user can produce the match — see [Default auth and bouncer rulesets](#default-auth-and-bouncer-rulesets) for how the shipped defaults draw that line.

### Retriggering (retrigger_every)

Set `retrigger_every` to re-fire the handler after additional events beyond the initial trigger. This is useful for escalating alerts on incidents that keep growing:

```python
RuleSet.objects.create(
    category="auth:failed",
    name="Brute Force - Escalating",
    bundle_by=BundleBy.SOURCE_IP,
    bundle_minutes=60,
    handler="notify://perm@manage_security",
    trigger_count=10,
    retrigger_every=20,     # Re-notify every 20 additional events after the first trigger
)
```

With this config: handler fires at 10 events, then again at 30, 50, 70, and so on.

---

## Handlers

Handlers execute when a RuleSet triggers. Human and Assistant writers submit an
ordered array of typed handler objects through the Admin Security service;
`rule_validation.normalize_handlers()` validates and compiles them into the
legacy URL-form `RuleSet.handler` storage column.

### Public typed form

```json
[
  {"type": "block", "ttl_seconds": 3600, "fleet_wide": true},
  {"type": "ticket", "status": "new", "priority": 9, "category": "security"},
  {"type": "email", "permission": "manage_security"}
]
```

### Handler Types

| Type | Accepted arguments | Action |
|---|---|---|
| `notify`, `email`, `sms` | `permission`: `manage_security` or `security` | Notify users holding that permission |
| `block` | `ttl_seconds` 300–604800; optional `fleet_wide=True` (false is rejected) | Temporarily block the event's `source_ip` fleet-wide |
| `ticket` | `priority` 1–10, `status` `open`/`new`, bounded `category`, and either `maestro` or `board_id` | Create a Ticket linked to the incident |
| `resolve` | `status` `resolved`/`closed`; optional note up to 160 characters | Resolve or close the incident |
| `ignore` | none; must be the only entry | Explicit no-op |

The array caps at eight entries. `rule_validation.public_schema()` and the
Admin Security `schemas` section publish the roster, arguments, and bounds.
Raw recipients, `job://`/Python paths, arbitrary handler URLs, and LLM handlers
are rejected by governed writers. Before dispatch, a governed RuleSet validates
the entire stored aggregate again. Markerless legacy RuleSets continue to
dispatch their established handler strings and queued work is durably labelled
`execution_mode=legacy`; only explicit governed replacement opts them into the
strict handler schema.

### Block Handler Parameters

| Param | Default | Description |
|---|---|---|
| `ttl_seconds` | required | Seconds until auto-unblock (300–604800) |
| `fleet_wide` | `true` | Explicit scope declaration; the current RuleSet block handler still broadcasts fleet-wide |

The block handler extracts `source_ip` from the event, calls `GeoLocatedIP.geolocate()` to get or create the record, then calls `geo.block()` which handles both the DB update and the fleet-wide broadcast.

The internal handler constructs `blocked_reason` from the incident and event IDs
for traceability:

```
auto:ruleset:incident:42:event:87
```

After a successful block, the handler also:
- Records a `handler:block` entry in `IncidentHistory` noting the IP and TTL
- Automatically resolves the incident (sets `status = "resolved"`) unless it is already `resolved` or `ignored`

### Ticket Handler Parameters

| Param | Description |
|---|---|
| `status` | Initial status (`open` or `new`) |
| `priority` | Integer priority from 1–10 (default 5) |
| `category` | Ticket category (default: `"incident"`) |
| `maestro` | Boolean: report the Ticket to the configured Maestro default board |
| `board_id` | Positive remote Maestro board id; mutually exclusive with `maestro=True` (see [Maestro Workspace Reporting](../security/maestro_board.md)) |

---

## Incident Lifecycle

```
pending  →  new  →  open  →  investigating  →  resolved  →  closed
```

| Status | Meaning |
|---|---|
| `pending` | Below threshold — waiting for more events |
| `new` | Threshold met or level-based trigger — needs triage |
| `open` | Acknowledged, active |
| `investigating` | Actively being worked |
| `resolved` | Root cause addressed |
| `closed` | No further action needed |

### Incident Deletion Lifecycle

Incidents can be automatically deleted at two points:

**1. Delete on resolution (immediate)**

If a RuleSet has `metadata.delete_on_resolution = True`, any incident it creates is automatically deleted the moment it transitions to `resolved` or `closed`. This keeps the database clean for high-volume noise patterns (bot scanners, brute-force probes, health check blips) that generate incidents only as bookkeeping artifacts — once handled, there is no value in retaining them.

This is triggered from all resolution paths: REST saves, the BlockHandler, and the LLM agent.

```python
RuleSet.objects.create(
    name="Bot Scanner Noise",
    category="ossec",
    handler="block://?ttl=3600",
    metadata={"delete_on_resolution": True},
)
```

**2. Periodic pruning (`prune_incidents` job)**

The `prune_incidents` async job deletes resolved, closed, and ignored incidents older than `INCIDENT_PRUNE_DAYS` (default: 90 days). It runs on a schedule and skips any incident protected by `do_not_delete`.

**Protecting serious incidents from deletion**

Set `metadata.do_not_delete = True` on an incident to prevent both auto-deletion on resolution and periodic pruning. Use this for confirmed serious threats — real intrusions, active data exfiltration, or incidents that must be retained for compliance or forensics.

```python
incident.metadata["do_not_delete"] = True
incident.save(update_fields=["metadata"])
```

`do_not_delete` overrides any RuleSet `delete_on_resolution` setting. When in doubt, leave it unset — protect only when there is a clear reason.

**`check_delete_on_resolution()` — the deletion method**

All resolution paths call `incident.check_delete_on_resolution()` after a status change. It returns `True` if the incident was deleted, `False` otherwise. It is a no-op when:
- The incident status is not `resolved` or `closed`
- `metadata.do_not_delete` is `True`
- The incident has no linked RuleSet
- The RuleSet does not have `metadata.delete_on_resolution = True`

### Incident Actions

| Action | Description |
|---|---|
| `merge` | Merge other incidents into this one. Moves all events from listed incidents into the primary and deletes the originals. |

```python
primary_incident.on_action_merge([incident_id_1, incident_id_2])
```

---

## OSSEC Integration

OSSEC runs on every EC2 instance as a detection-only agent. Local active response (blocking) is disabled in `ossec.conf`. OSSEC detects and reports — the incident engine decides and enforces.

### Event flow

```
OSSEC agent (on EC2 instance)
  → detects log pattern (SSH brute force, web attack, etc.)
  → ossec-webhook.sh batches alerts
  → POST /api/incident/ossec/alert/batch
  → ossec parser normalizes the alert
  → reporter.report_event() creates Event
  → Event.publish() triggers rule evaluation
  → RuleSet handler fires (block, ticket, email, etc.)
```

### REST Endpoints

| Endpoint | Auth | Description |
|---|---|---|
| `POST /api/incident/ossec/alert` | Public | Receive a single OSSEC alert |
| `POST /api/incident/ossec/alert/batch` | Public | Receive a batch of OSSEC alerts |

These endpoints only create events — they have no blocking authority.

### OSSEC alert fields (after parsing)

| Field | Maps to |
|---|---|
| `rule_id` | `model_id` (bundled as `ossec_rule`) |
| `level` | `level` |
| `description` | `title` |
| `full_log` | `details` |
| `source_ip` | `source_ip` |
| `hostname` | `hostname` |

### Default OSSEC rulesets — `ensure_ossec_rules()`

Call `RuleSet.ensure_ossec_rules()` during deployment or migrations to install the framework's built-in OSSEC rulesets. The method is idempotent — it creates missing rulesets and skips ones that already exist.

These rulesets exist to absorb the high-volume, low-value events that OSSEC generates constantly. Without them, each unmatched event either creates its own incident (when `level >= INCIDENT_LEVEL_THRESHOLD`) or falls through to the LLM triage handler — neither of which is useful for routine internet background noise.

**Priority order (lower = checked first, first match wins):**

| Priority | Name | Matches | Action |
|---|---|---|---|
| 1 | OSSEC - Bot/Scanner Patterns | `details` regex matches PHP, `.git`, `.asp`, `.env`, `cgi-bin`, `wp-content`, `wlwmanifest`, `locale.json`, `.jsp`, `.cfm`, `.cgi`, `dns-query`, `/vendor/phpunit`, `eval-stdin` | `block://?ttl=3600&fleet_wide=1`, no incident |
| 2 | OSSEC - Login Session Noise | `details` regex matches `Login session (opened\|closed).` | `ignore`, no incident |
| 3 | OSSEC - SSH Single Probe (5710) | `rule_id == 5710` | `block://?ttl=3600&fleet_wide=1`, no incident |
| 5 | OSSEC - SSH Brute Force | `rule_id` in `[5712, 5720, 5551, 5758]` | `block://?ttl=3600&fleet_wide=1`, no incident |
| 6 | OSSEC - Generic Web Errors | `details` regex matches `Web (Attack )?4(00\|04\|05)` | `block://?ttl=300&fleet_wide=1` after **10 events in 10 minutes**, no incident |
| 10 | OSSEC 31104 - Web Attack Detection | `rule_id == 31104` | `block://?ttl=3600&fleet_wide=1`, no incident |
| 50 | OSSEC - Critical Severity | `level >= 12` | `block://?ttl=3600&fleet_wide=1` + incident created for review |

**Why each ruleset exists:**

- **Priority 1 — Bot/Scanner Patterns**: Matches known automated scanner paths and blocks the IP for one hour. The regex was extended in v1.1.4 to include `/vendor/phpunit` and `eval-stdin` paths used by PHP exploit scanners.
- **Priority 2 — Login Session Noise**: PAM `session opened` / `session closed` log entries have no source IP and are pure local audit bookkeeping. They are not attacks. Without this ruleset, OSSEC level 3 events for these messages were hitting the catch-all and generating admin-visible incidents at the rate of hundreds per day.
- **Priority 3 — SSH Single Probe (5710)**: OSSEC rule 5710 fires on the first SSH attempt with a non-existent username. Scanners typically probe once and move on, so they never accumulate enough events to trip the multi-attempt brute-force rule (priority 5). Without this ruleset, each single-probe scanner IP created its own unmatched incident. Block it immediately.
- **Priority 5 — SSH Brute Force**: Multi-attempt SSH brute force (rules 5712/5720/5551/5758). Immediate block, no incident.
- **Priority 6 — Generic Web Errors**: Any Web 400/404/405 that is not already caught by the bot/scanner URL pattern check (priority 1). Catches phpunit/vendor scanner sweeps and other generic HTTP probers. Short block (5 minutes) — these are internet noise, not targeted attacks. Gated at 10 events in 10 minutes: one 404 is a stale bookmark or a dead link in an email, while a sweep produces dozens in seconds. `bundle_minutes` is 10 rather than 0 so the events land on one incident and the count can actually climb — see the warning under [Retuning an already-bootstrapped ruleset](#retuning-an-already-bootstrapped-ruleset).
- **Priority 10 — Web Attack Detection**: OSSEC rule 31104 specifically. One-hour block, no incident.
- **Priority 50 — Critical Severity**: Level 12+ is unusual. Only this default creates an incident — something genuinely unexpected happened and warrants human review.

**Usage:**

```python
from mojo.apps.incident.models import RuleSet

# Called once at deployment time, safe to call repeatedly
RuleSet.ensure_ossec_rules()
```

Rulesets installed by `ensure_ossec_rules()` are identified by name. If you need to modify a default ruleset's behavior (e.g., change a TTL or priority), edit it via the admin interface or REST API after installation — the method will not overwrite existing records.

---

## Default auth and bouncer rulesets

These are the defaults that firewall real people. `ensure_auth_rules()` and `ensure_bouncer_rules()` install them; both are idempotent and both are called by `ensure_default_rules()`.

### The design rule

django-mojo is an open REST platform — anyone can call it, and a large share of callers sit behind a corporate NAT, a school, or carrier-grade NAT where one address fronts thousands of unrelated people. Reactive blocking of a demonstrated bad actor is wanted. **False positives are the thing to avoid.** So the bar for every one of these rulesets is "highly probable bad actor", never "a user fumbled their credentials."

Mechanically that means: **any default whose match a legitimate person can produce must carry a `trigger_count`.** A `block://` handler with no `trigger_count` fires on the *first* matching event — one mistyped username would firewall the whole egress. The two rulesets below that stay ungated do so because no legitimate user can produce their match at all.

### Auth — `ensure_auth_rules()`

| Name | Category | Matches | Gate | Action |
|---|---|---|---|---|
| Auth - Credential Stuffing | `login:unknown` | `level >= 8` | **25 events / 60 min** | `block://?ttl=1800&fleet_wide=1` |
| Auth - Password Brute Force | `invalid_password` | `level >= 5` | **5 events / 15 min** | `block://?ttl=1800&fleet_wide=1` |
| Auth - Bouncer Token Abuse | `security:bouncer:token_invalid` | `level >= 7` | **10 events / 30 min** | `block://?ttl=1800&fleet_wide=1` |

- **Credential Stuffing** — a `login:unknown` event means the submitted username does not exist. One is a typo, or someone who forgot which email they signed up with. 25 in an hour from one address is a list being worked. `bundle_minutes` is 60 to match the counting window.
- **Password Brute Force** — the login view emits `invalid_password` at level 5 only after a username has resolved, so this counts failed guesses against *known* accounts. Note the per-account sliding window in `mojo/decorators/limits.py` is the control that survives IP rotation; this ruleset is the per-address complement, not a replacement.
- **Bouncer Token Abuse** — see the level split below. Only tampering reaches level 7, so ordinary token lifecycle failures never match this ruleset at all, and 10 tampered tokens in 30 minutes are still required before it blocks.

#### Bouncer token failure levels

`@md.requires_bouncer_token()` (`mojo/decorators/bouncer.py`) reports `security:bouncer:token_invalid` at a level that depends on *why* validation failed:

| Cause | Level | Why |
|---|---|---|
| `expired` | 4 | The 15-minute TTL ran out while the user read the page. |
| `nonce_consumed` | 4 | Double-submitted form — the nonce is single-use. |
| `ip_mismatch` | 4 | Cellular or CGNAT handoff changed the egress IP mid-session. |
| `invalid_format` | 7 | Not a well-formed token. |
| `invalid_signature` | 7 | Forged or tampered with. |
| `page_type_mismatch` | 7 | A valid token replayed against a different endpoint. |
| `duid_mismatch` | 7 | A valid token replayed from a different device. |

**Log-only mode caps every cause at level 4.** When `BOUNCER_REQUIRE_TOKEN` is False the deployment has not enabled enforcement, so nothing the bouncer observes may get an address firewalled — whatever the cause. Turning enforcement on is what makes the level-7 causes able to reach a blocking rule.

### Bouncer — `ensure_bouncer_rules()`

| Name | Category | Matches | Gate | Action |
|---|---|---|---|---|
| Bouncer - Honeypot Credential Stuffing | `security:bouncer:honeypot_post` | `level >= 9` | **none — first event** | `block://?ttl=3600&fleet_wide=1` |
| Bouncer - Bot Campaign Detection | `security:bouncer:campaign` | `level >= 10` | **none — first event** | `block://?ttl=86400&fleet_wide=1` + notify |
| Bouncer - High Confidence Bot Block | `security:bouncer:block` | `risk_score >= 80` | **3 events / 30 min** | `block://?ttl=3600&fleet_wide=1` |
| Bouncer - In-Session Freeze | `security:bouncer:session_freeze` | `level >= 9` | **3 events / 60 min** | `block://?ttl=86400&fleet_wide=1` + notify |
| Bouncer - In-Session Shadow Ban | `security:bouncer:session_shadow_ban` | `level >= 8` | n/a — no block | `notify://perm@manage_security` |
| Bouncer - In-Session Step-Up Required | `security:bouncer:session_step_up` | `level >= 6` | n/a — no block | no handler; bundles for visibility |
| Bouncer - In-Session Suspect | `security:bouncer:session_suspect` | (no rules) | n/a — no block | no handler; bundles for visibility |

- **Honeypot and Campaign stay ungated deliberately.** A honeypot POST means credentials were submitted to a page no real user can reach; campaign detection already requires 5+ distinct blocks sharing a signal pattern. Both are proof on their own — adding a trigger gate would only delay a certain block.
- **High Confidence Bot Block** is a heuristic on browser signals. One 80+ score can be a privacy extension, an unusual corporate browser build, or somebody's headless integration test, so the firewall waits for the pattern to repeat.
- **In-Session Freeze** costs the address a full day of firewall. One scorer verdict — which a paused laptop or an assistive tool can produce — is far too cheap a trigger for that penalty.

### Retuning an already-bootstrapped ruleset

`_create_ruleset()` uses `get_or_create(defaults=...)`. **Changing a default in code only affects deployments that have not bootstrapped yet.** An existing deployment keeps whatever rows it already has — deliberately, so a framework upgrade can never silently rewrite security policy an operator tuned by hand. The trade-off is that upgrading does not fix an existing deployment for you; the REST calls below do.

**Which deployments are affected.** Any deployment bootstrapped before the trigger gates were added has these five rulesets with `trigger_count = null`, meaning each one firewalls an IP **fleet-wide on a single event**:

| Ruleset | One event means |
|---|---|
| Auth - Credential Stuffing | One mistyped username → the whole egress blocked for 30 minutes |
| Auth - Bouncer Token Abuse | One expired token → the whole egress blocked for 30 minutes |
| Bouncer - High Confidence Bot Block | One heuristic bot score → 1 hour |
| Bouncer - In-Session Freeze | One risk-90 session → 24 hours |
| OSSEC - Generic Web Errors | One 404 → 5 minutes |

On a corporate NAT or CGNAT, "the whole egress" is everybody behind that address.

**Check what you have:**

```
GET /api/incident/admin/security?sections=rules&limit=100
```

The bounded list omits raw handlers. A markerless row reports
`validation.status=legacy` and continues to run unchanged. Fetch its direct
`ruleset_id` detail when the operator needs the complete handler and conditions.
Use governed replacement only when deliberately opting that row into the strict
schema.

**Apply the current defaults.** Send a complete inactive
`ruleset.replace` action against the row's exact `modified` value, then review
and activate it separately (requires global `manage_security` or `security` and
the configured freshness policy for interactive sessions):

```text
POST /api/incident/admin/security/action
action=ruleset.replace
ruleset_id=12
expected_modified=<exact modified value from the read>
confirm=REPLACE RULESET 12
ruleset=<complete inactive policy using the documented aggregate fields and schema vocabulary>
```

The writer rejects unknown or partial policy shapes.

The five, with the values the framework now ships:

| Ruleset | `trigger_count` | `trigger_window` | `bundle_minutes` |
|---|---|---|---|
| Auth - Credential Stuffing | 25 | 60 | 60 |
| Auth - Bouncer Token Abuse | 10 | 30 | 30 (already) |
| Bouncer - High Confidence Bot Block | 3 | 30 | 30 (already) |
| Bouncer - In-Session Freeze | 3 | 60 | 60 (already) |
| OSSEC - Generic Web Errors | 10 | 10 | **10 — was 0** |

> **`bundle_minutes` must cover `trigger_window`.** The threshold counts events on *one* incident. `bundle_minutes = 0` disables bundling, so every event lands on its own incident, the count never climbs past 1, and adding a `trigger_count` **disables the rule** rather than loosening it. This is why OSSEC - Generic Web Errors needs its `bundle_minutes` raised alongside the gate.

To verify a retune took effect, publish a single matching event and confirm the incident sits at `status="pending"` rather than transitioning to `new`.

---

## MojoSec evidence projection

MojoSec receipts remain the durable original audit record. Bounded raw request
targets/referrers/user agents live in `MojoSecReceipt.replay_features`; that
field is sensitive, excluded from the default graph, and the receipt model is
`DENY_AI`. The Event receives
only the central per-kind projection: canonical source/peer IP, method, user,
TTY, host, status/upstream numbers, token-normalized path, HTTP(S) referrer
origin plus queryless token-normalized path, and structured UA family/major,
digest, and centrally scrubbed bounded display. Web request identity,
protocol/TLS, ports, byte counts and upstream measurements also project after
field-local validation; one bad subfield is omitted rather than retrying the
whole deterministic event. Sudo command context is intentionally richer for
security administrators: `metadata.mojosec.evidence` exposes the exact accepted
`command` (2,048 UTF-8 bytes maximum), `command_path` and `cwd` (512 bytes each),
actor, target user, TTY, boot ID, audit session, and explicit `attribution`.
True-only `<field>_truncated` markers identify sensor-retained prefixes, and
any present marker value other than literal boolean `true` invalidates and
omits both the marker and its paired field.
`command_family` is additive classification from a valid complete path: every
such path yields a known server-owned family or literal `unknown`; invalid,
missing, and truncated paths yield no family. The command digest remains
receipt-only. No secret-pattern redaction,
argument removal, or URL rewriting occurs on this existing
`view_security`/`security` Event surface. System-service kinds
(`system.service_error`, `system.oom`) project only a validated failed-unit
name (or `kernel`) and a bounded `failure_kind`; the raw journal message stays
receipt-only.
Malformed optional sudo fields are omitted independently; exact accepted
command text, including secret-looking arguments, remains visible to authorized
Event readers by product policy.

Source-bearing SSH, reliably attributed sudo, and known web kinds populate
`Event.source_ip`. Sudo evidence always reports `attribution`: `audit_session`
requires a valid IP, sensor-shaped actor and boot-ID strings, and an audit
session; `who` requires a valid IP plus sensor-shaped actor and TTY strings.
Every incomplete, invalid, or non-string proof tuple becomes explicit `none`
and leaves `Event.source_ip` null. For `web.probe` and `web.denied`, sensor
fingerprints include each projected identity scalar, so an aggregate cannot
misrepresent interleaved IP/host/method/status values. `web.error` fingerprints omit
source/peer IP by design — one server fault hits every client at once, so its
aggregate deliberately collapses across callers — and its `Event.source_ip`
holds only a latest-occurrence witness, not an actor attribution.
For a count-one web Event, occurrence-specific values remain top-level. For a
count greater than one, every volatile value appears only under
`last_occurrence_sample`, with `semantics="last_occurrence"` and
`observed_at` equal to authoritative `last_seen`; it is never presented as a
property of the entire bucket. `auth.session_open` is level-2 local PAM
service evidence, distinct from remote `auth.ssh_login`, and uses only exact
audit-session attribution.
The source and host recommendation remain evidence only: automated action
requires an enrolled installation and an exact active server-owned RuleSet.

## Integration with GeoLocatedIP

The incident system and `GeoLocatedIP` form a feedback loop:

1. **Events enrich GeoLocatedIP**: When events arrive with a `source_ip`, `sync_metadata()` calls `GeoLocatedIP.geolocate()` to attach geo and threat data.
2. **Incidents escalate threat levels**: `GeoLocatedIP.update_threat_from_incident(priority)` is called when incidents are created. This escalates `threat_level` (never downgrades). It does not auto-block — blocking is handled by the rule engine (`block://` handlers) which has full context on conditions and TTLs.
3. **GeoLocatedIP data feeds rules**: Rules can match on `risk_score`, `is_tor`, `is_vpn`, `threat_level`, `country_code` — any GeoIP field that ends up in event metadata.
4. **Block/unblock flows through GeoLocatedIP**: The `block://` handler and admin actions both go through `GeoLocatedIP.block()`, ensuring a single code path for DB updates and fleet broadcasts.
5. **Events decide `is_known_attacker` / `is_known_abuser`**: `check_threats()` reads `incident.Event` rows for the address. Only categories on the two attacker allowlists count, and only inside a 24-hour window — a `rest_error` from a server bug, a permission denial, or the bouncer's own block decision counts toward **nothing**. See [Threat Intelligence](../account/geoip.md#threat-intelligence).
6. **Escalation decays**: because steps 2 and 4 only ratchet up, the incident app runs a daily `recheck_active_threats` cron that re-scores recently-active addresses and lets a lower recomputed `threat_level` replace the stored one.

Two consequences worth keeping in mind when adding a new event category:

- A new category is **not** attack evidence until someone adds it to
  `GEOLOCATION_INTERNAL_ATTACKER_CONFIRMED_CATEGORIES` or
  `..._SUSPECT_CATEGORIES`. Raising an event's `level` no longer makes it count.
  This is the intended failure direction — new categories are far more often
  operational noise than attacks.
- If you report an event about a specific account, report it from the
  **instance** (`user.report_incident(...)`), not the class. Instance reporting
  stamps `model_name`/`model_id`, and the distinct-account breadth gate — the
  thing that separates a stuffing run from one locked-out user — can only see
  events that name an account.

See [GeoIP](../account/geoip.md) for the full model reference.

---

## Integration Patterns

### Every component should report events

The incident system only works if data flows into it. When writing a new service, model, or REST handler, ask:

- Could this action fail in a way that indicates abuse or misconfiguration?
- Could repeated failures from one source indicate an attack?
- Is this an action with security or compliance significance?

If yes, report an event.

### Pattern: rate limiting

```python
incident.report_event(
    f"User {user.id} exceeded API rate limit",
    category="rate_limit:api",
    scope="api",
    level=4,
    request=request,
    uid=user.id,
    endpoint=request.path,
)
```

A RuleSet bundling by `SOURCE_IP` with `trigger_count=20` and `trigger_window=1` fires only when a real abuse pattern emerges — not on a single slow request.

### Pattern: authentication failures

```python
incident.report_event(
    f"Failed login for {username}",
    category="auth:failed",
    scope="account",
    level=5,
    request=request,
    username=username,
)
```

### Pattern: known threat IP

```python
from mojo.apps.account.models import GeoLocatedIP
from mojo.apps import incident

geo = GeoLocatedIP.geolocate(request.ip)

if geo.is_threat:
    incident.report_event(
        f"Request from known threat IP {request.ip}",
        category="ip:known_threat",
        scope="account",
        level=10,
        request=request,
        source_ip=request.ip,
        is_tor=geo.is_tor,
        is_vpn=geo.is_vpn,
        threat_level=geo.threat_level,
        risk_score=geo.risk_score,
    )
```

### Pattern: payment anomalies

```python
incident.report_event(
    "Multiple card declines for user",
    category="payment:declined",
    scope="billing",
    level=5,
    uid=user.id,
    model_name="billing.Order",
    model_id=order.id,
)
```

### Pattern: auto-block via RuleSet

```python
from mojo.apps.incident.models.rule import BundleBy
from mojo.apps.incident.services import admin_security

# Creates one validated inactive aggregate. Activation is a separate reviewed
# action using the returned id and modified revision.
created = admin_security.apply_action({
    "action": "ruleset.create",
    "confirm": "CREATE RULESET",
    "ruleset": {
        "category": "ossec",
        "name": "SSH Brute Force",
        "bundle_by": BundleBy.SOURCE_IP,
        "bundle_minutes": 5,
        "handlers": [
            {"type": "block", "ttl_seconds": 3600, "fleet_wide": True},
            {"type": "ticket", "status": "new", "priority": 9,
             "category": "security"},
            {"type": "email", "permission": "manage_security"},
        ],
        "rules": [{"name": "SSH failure", "field": "rule_id",
                   "operator": "==", "value": 5710}],
        "trigger_count": 10,
        "trigger_window": 5,
        "is_active": False,
    },
}, request.user)
```

---

## Settings

| Setting | Default | Description |
|---|---|---|
| `INCIDENT_LEVEL_THRESHOLD` | `7` | Minimum level to auto-create an incident without a matching RuleSet |
| `INCIDENT_EVENT_PRUNE_DAYS` | `30` | Days to retain events with level < 6 |
| `INCIDENT_PRUNE_DAYS` | `90` | Days to retain resolved/closed/ignored incidents before pruning. Incidents with `metadata.do_not_delete = True` are exempt. |
| `INCIDENT_EVENT_METRICS` | — | Enable metrics recording for events and incidents |
| `INCIDENT_METRICS_MIN_GRANULARITY` | `"hours"` | Granularity for incident metrics |
| `FIREWALL_BLOCKED_IPSET_NAME` | `"mojo_blocked"` | Application assertion for the canonical permanent set. It must equal the root-owned `/etc/mojo-firewall-broker.json` `permanent_set_name`; absent that file the broker uses `mojo_blocked`. Operator set operations can never target the broker-owned identity. |
| `GEOLOCATION_INTERNAL_THREAT_WINDOW_HOURS` | `24` | Window the `ip_recent_*` rule fields and the `is_known_attacker` / `is_known_abuser` predicates count over |
| `GEOLOCATION_RECHECK_THREATS_MAX` | `500` | Rows the daily `recheck_active_threats` decay cron processes |

### Who can read incident metrics

Events and incidents are counted on the `incident` metrics account. Holders of
global `view_security` or `security` can read it, the same permissions that read
incidents, with no setup. To change or close it, see
[Declared defaults](../metrics/permissions.md#declared-defaults).

### CloudWatch alarm events

The AWS SNS receiver records CloudWatch transitions as
`scope="aws:cloudwatch"`, `category="aws:cloudwatch:alarm"`. It calls the
incident engine without wildcard fallback, so only an explicit scope/category
RuleSet can open work. Use `BundleBy.MODEL_NAME_AND_ID` with
`bundle_minutes=None`: `model_id` identifies one active alarm occurrence and
changes after recovery. `ALARM` evaluates policy, `INSUFFICIENT_DATA` preserves
the active incident, and `OK` resolves it through the same programmatic
lifecycle path used by `ResolveHandler`.

See [AWS CloudWatch monitoring](../aws/cloudwatch.md#sns-alarm-ingestion) for
the receiver, allowlist, idempotency, and ticket/Maestro configuration.

### GuardDuty finding events

The GuardDuty SNS receiver records findings as `scope="aws:guardduty"`,
`category="aws:guardduty:<finding type>"`. It publishes with
`use_catchall=False`, so only an explicit scope RuleSet can open work — write
the policy against the **scope**, since a per-type category would need one
RuleSet per finding type. `RuleSet.ensure_guardduty_rules()` installs the
shipped opt-in policy; it is not part of `ensure_default_rules()`.

Severity maps to level deliberately below the threshold: Critical, High and
Medium all map to **6**, Low to 4, Informational to 2. Nothing reaches
`INCIDENT_LEVEL_THRESHOLD`, so enabling the receiver alone creates no incident,
no LLM triage job, and no IP threat stamp — the same posture as CloudWatch
alarms. 6 rather than 4 for Medium and above because `prune_events` deletes
`level__lt=6`.

Use `BundleBy.MODEL_NAME_AND_ID` with `bundle_minutes=None`: `model_id` carries
a rotating occurrence handle that is cleared when the incident goes terminal.
That rotation is what stops a finding recurring months later from bundling back
into its resolved incident — `determine_bundle_criteria` has no status filter.
A repeat while the incident is live links the Event and escalates priority
without re-dispatching handlers.

`source_ip` is set only when the finding's remote address is an **origin**
(inbound connection, API call, port probe, Kubernetes API call). An outbound
connection's peer is a destination our own host chose and is recorded in
metadata only, so it never reaches inbound threat scoring.

See [AWS GuardDuty ingestion](../aws/guardduty.md) for the EventBridge wire,
the allowlist, the dedupe contract, and the bounded metadata list.

The rest of the `GEOLOCATION_INTERNAL_*` family (the attacker allowlists, the
breadth gate, the shared-egress suppressor, the dry-run switch) is documented in
[account/geoip.md](../account/geoip.md#threat-intelligence). All of them are
re-read on every call, so a DB-backed `Setting` retunes detection without a
restart.

---

## Account observability categories

The account app routes eight operational diagnostics through
`report_event_suppressed` (window = 3600s, no budget, `fail_open=True`) instead
of file-log warnings, so a misconfiguration surfaces as a suppressed, correlatable
incident rather than a line in `mojo.log` that no one reads. None is `>= 7`, so
none auto-creates an incident on its own — they are signal for rules and the feed,
not pages.

| Category | Level | Suppression unit (per hour) | Meaning |
|---|---|---|---|
| `auth:handoff_group_token_inert` | 6 | global (`inert`) | The gating map/resolver is configured but `AUTH_HANDOFF_GROUP_TOKEN_MODE` is `off` — a security control switched off while configured on. Every destination receives a platform JWT. |
| `auth:handoff_group_token_entry_widened` | 3 | per derived host | A gating-map entry carried a scheme, port or path; all were **dropped**. The bare-host DENY rule now covers the host **AND all of its subdomains** (more, not less). List the bare host. |
| `account:realtime_disconnect_failed` | 6 | per user pk | A disabled/revoked user's live websocket could not be force-closed. `auth_key` was still rotated (outstanding JWTs are dead); the socket may persist until it drops naturally. |
| `account:login_no_client_ip` | 5 | global (**not** per-user) | A login was recorded with no resolved client IP — a reverse-proxy/ingress that is not forwarding the client address, affecting **every** request. A per-user key would flood the plane, so the key is deliberately global. |
| `geoip:abuse_push_unconfigured` | 5 | global | Outbound abuse-signal push-back is enabled but `GEOIP_MOJO_PROVIDER_URL` or `GEOIP_API_KEY_MOJO` is unset — every push is dropped. Names the settings, never their (secret) values. |
| `geoip:abuse_push_rejected` | 4 | per HTTP status | The upstream provider rejected an abuse-signal push with a 4xx; not retried. Carries the ip, status and response body. |
| `geoip:abuse_push_missing_ip` | 4 | global | An abuse-signal push job carried no `ip`; dropped. Body names the payload KEYS only — never the values, which are abuse state. |
| `geoip:abuse_push_no_signals` | 4 | global | An abuse-signal push job carried an ip but no signal fields; dropped. Body names the payload KEYS only. |

### Auth handoff PKCE

Three categories from `POST /api/auth/handoff` and `/api/auth/exchange`
(`mojo.apps.account.services.auth_handoff`). None is `>= 7`.

| Category | Level | Suppression | Meaning |
|---|---|---|---|
| `auth:handoff_pkce_missing` | 3 | once per destination per hour (web host, or app-link scheme), 50 destinations/hour; dropped while Redis is unreachable (`fail_open=False`) | `AUTH_HANDOFF_REQUIRE_PKCE` is `off` and a code was minted for an app on the device with no PKCE challenge. The feed lists who still signs in without one; turn the requirement on once it is quiet. |
| `auth:handoff_pkce_refused` | 5 | the same | `AUTH_HANDOFF_REQUIRE_PKCE` is `native` and a handoff with no challenge was refused. No code was minted. |
| `auth:handoff_pkce_failed` | 6 | none | A valid handoff code was presented with a missing or wrong `code_verifier`. The code is spent. Either the app is broken or someone else holds the code. It needs a real code each time, so it cannot be flooded without one. None of the three stores the request's query string or body. |

**Two deliberately-unconverted file logs.** `handoff_group._should_report` and
`redirect_allowlist.report_unlisted_destination` each keep a `logit.warning` in
the `except` around their own Redis suppression call. That branch **is** the
suppression machinery's degraded path (Redis unreachable); filing an incident
there is unsuppressible-by-construction and would recurse on any `report_event`
fault, so it stays a file log and the caller reports UNSUPPRESSED on purpose. A
later log-to-incident sweep must leave both alone.

---

## Why Consistency Matters

The incident system gets more valuable as more components use it. A RuleSet configured to detect brute force across `auth:failed` events only works if every authentication path reports `auth:failed` consistently.

Establish naming conventions per domain and stick to them:

```
auth:failed
auth:locked
auth:mfa_bypass_attempt
ip:suspicious
ip:known_threat
permission:denied
payment:declined
data:unexpected_delete
rate_limit:api
ossec
firewall:block
firewall:unblock
firewall:whitelist
firewall:unwhitelist
```

The rule engine matches on these strings — consistent category naming means rule coverage automatically extends to every code path that reports under the same category, without touching the RuleSet.
