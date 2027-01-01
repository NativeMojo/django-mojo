# Fleet code deploy API

Two endpoints feed the same deployment queue. The node implementation is
documented in
[django_developer/edge/deploy.md](../../django_developer/edge/deploy.md).

## `POST /api/github/deploy/webhook`

The public GitHub push webhook requires a valid `X-Hub-Signature-256`, using
HMAC-SHA256 with `GITHUB_WEBHOOK_SECRET` over the exact JSON request body.
Unsigned or incorrectly signed requests return `403`.

| Push | Response |
|---|---|
| Deploy branch (`EDGE_DEPLOY_BRANCH`, default `main`) | `202 {"status":true,"queued":true,"sha":"..."}` |
| Deploy branch while another deploy is active | `202` with `queued:false`; the newest commit is retained and runs next |
| Another delivery for the same commit | `202` without another deploy; the existing attempt is reused |
| Other branch, ping, non-push event, or branch deletion | `200` with `ignored:true` |
| Coordination or queue unavailable | `503`; no blind deployment starts |

The deployed commit is always the webhook's head SHA, never a branch name
resolved later. A repeated delivery for that same commit cannot restart the
fleet. Platform operators can deliberately retry an unchanged commit from the
deployment journal's **Retry same SHA** action.

## `POST /api/edge/deploy`

Deploy a named commit. This is the recovery path when a push did not start a deploy, for
example because GitHub's webhook got an error before it reached Django:

```json
{"sha": "b3f2c81d9e..."}
```

This requires an authenticated user with the global `manage_deploy`
permission. API keys and member-scoped grants do not qualify. `sha` accepts
7–40 hexadecimal characters and is normalized to lowercase; an invalid value
returns `400`, while an unauthenticated or unauthorized request returns
`401`/`403`.

Responses use the same `202`/`503` shape as the webhook and do not expose
the internal deployment UUID.

Send an `Idempotency-Key` header to make a repeated call safe: the same key replays one
attempt. Without it, every call is a new attempt, and one made while that commit is
already rolling out replaces the running rollout and starts it over. Check the
deployment journal first.

When the API itself cannot be reached, an operator can make the same request from a
shell with [`manage.py deploy_request`](../../django_developer/edge/deploy.md#requesting-a-deploy-without-http).

## What success means

The fleet freezes the union of live API runners (`edge`) and live specialized
runners (`platform-deploy`). It refuses to begin without an API runner. The
migration canary is always selected from the API cohort; non-API nodes never
run migrations.

Typed node observations include their configured type in deployment evidence:

| Type | Success contract |
|---|---|
| `api` | Django loads, nginx accepts the installed configuration, and the restarted API returns exactly HTTP 200 |
| `code` | The exact checkout, declared dependencies, and framework install complete; there is no host activation |
| custom, such as `sites` | The project's typed `preflight`, `restart`, and `probe` lifecycle completes |

Redirects do not count as API health. A candidate that cannot load Django is
rolled back without requiring the candidate API or management command to
coordinate that rollback. A custom node owns its own probe; the framework does
not force it through Django or nginx.

Operator diagnostics end with a fixed phase and rollback result, for example
`Deployment failed during django_check; rollback completed`. This is a bounded
classification for the Admin deployment journal, not a streamed or parsed
Django traceback. If activation already committed, the candidate stays live
and the fixed result is `publication completed` or `publication recovery
failed`, not `rollback completed`.

Deployment acceptance is intentionally functional. It does not wait on RPM,
file-integrity, TLS-lineage, node-role, ownership, or similar security-policy
checks. Those systems may report separately, but cannot veto a release. This
does not change trigger authentication: the webhook signature and manual
`manage_deploy` permission above remain required.

After activation, an enrolled host converges MojoSec host assets before
firewall work. That observer step may report degradation but cannot veto the
already-functional release; see [MojoSec operator runtime
evidence](../security/mojosec.md#operator-runtime-evidence).

## Reading the deployment journal

The trigger has no polling endpoint. With global `view_platform`,
`manage_platform` or `admin`, use
[`GET /api/account/admin/platform?sections=deployments`](../account/admin_portal/platform.md).
Read `sections.deployments.data.items[]` for each attempt's `status`,
`node_evidence` and `diagnosis`.

The API canary's compatibility callback only reports the result. Its job
can show `completed` while the parent is still arranging the worker restart.
Cron starts replacements after the old processes exit. With one API runner,
specialized nodes wait until the local handoff ends and the canary's proof,
lease and target match.

Treat `diagnosis[].detail.phase` of `restart_handoff` as a worker warning
even on a `converged` attempt. Show the runner and `detail.reason`. A late
reporting error can leave the new API live. The `edge_deploy` incident
**Edge deploy restart handoff** and `mojo-deploy-recycle` journal help
operators investigate. On first upgrade or after a warning,
[check the live worker's start time and loaded framework version](../../django_developer/deploy/README.md#checking-the-running-worker)
separately from the deployment UUID and SHA.

## Rollout failures and retries

An attempt ends `superseded` when a newer request takes over. The reason
`newer_request` means it never started because a later request was accepted
first. In that case `POST /api/edge/deploy` answers `queued:false`.
When the orchestrator detects an expired lease with **no** successor —
typically because the job queue was saturated and the deploy waited too long —
the attempt ends `failed` with reason `lease_expired_before_start` (no node was told to
update), `lease_expired_mid_canary` (the canary may still be updating; no
other node was released) or `lease_expired_mid_fleet` (some API nodes are
updated, one may still be updating, the rest were never told), and an `Edge deploy lost its coordination lease`
incident. **Retry same SHA** restarts it. After the canary, API nodes update
one at a time; if one fails or never reports, the rollout stops there, the
attempt ends `failed` with reason `fleet_node_failed`, and an `Edge deploy
halted` incident lists the nodes on the new release and the nodes never told.
A node that cannot be told at all ends the attempt the same way, with reason
`dispatch_failed`. A push during a rollout stops it after the node being updated,
and the newer deployment starts. A deployment also waits, still `requested`, for
API nodes that an earlier one is still restarting. If such a restart never ends,
it fails with reason `previous_restart_unresolved`, an `Edge deploy blocked by an
earlier restart` incident names the server, and no node was told.
A deployment that was requested but
never picked up at all ends `unknown` with reason `coordination_lease_expired`
and an `Edge deploy was never orchestrated` incident. A canary that never
reported carries a `diagnosis` in its failure detail saying whether its node
job `never_started` (no free worker on that node) or `started` and went
quiet. On engines with four or more workers, deploy jobs have reserved worker
slots, so ordinary background work does not keep a deploy from starting.
