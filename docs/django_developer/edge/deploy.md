# Fleet code deploy

A verified GitHub webhook records the requested commit and starts the existing
fleet fan-out. Each attempt freezes two live runner cohorts:

- `edge` is the API cohort;
- `platform-deploy` is the specialized/code cohort.

Their union, capped at 128 unique runners, is the deployment roster. A runner
advertising both channels is classified as API. A deployment with no live API
runner fails before framework resolution, migration, or node mutation because
there is no safe migration canary.

The GitHub request key is derived from the commit SHA, not the delivery id.
Separate deliveries for one unchanged commit therefore reuse the same durable
attempt and cannot restart the fleet twice. An intentional same-SHA recovery
still creates a new attempt through the Admin **Retry same SHA** action, whose
source is `admin_retry` rather than `github`.

## Typed routing and canary

Every node declares its lifecycle with file-only `EDGE_DEPLOY_NODE_TYPE`:

| Value | Job channel | Lifecycle |
|---|---|---|
| `api` (default) | `edge` | Built-in Django/nginx activation |
| `code` | `platform-deploy` | Checkout and dependencies only |
| custom name, such as `sites` | `platform-deploy` | `aws/deploy/<type>.sh` profile |

The canary is selected only from the frozen API cohort, and only that canary
receives `--migrate`. Each node job also carries its expected cohort; a mismatch
between that route and the node's static type fails before the shell command.
Before dispatch, the orchestrator checks for
[earlier restarts](#waiting-for-an-earlier-restart).

**With one API runner**, the orchestrator queues just that canary and returns,
even if a specialized runner picked up the orchestrator job. Any specialized
nodes wait for the [API handoff](#handoff-with-one-api-runner).

**With multiple API runners**, the orchestrator waits for the canary to prove
the candidate, then sends the same commit and framework version to the rest
of the roster in order.

1. the other API nodes, **one at a time** in roster order. The next one is told
   only after the previous one recorded that its update finished and its API
   answers again (see [the node contract](#the-deliberately-small-node-contract));
2. every other node type, together;
3. the orchestrator itself, last.

So no more than one API node is out of service at any point in a release. Each
API node beyond the canary and the orchestrator adds about one update window,
roughly 2-3 minutes.

**A failed API node stops the rollout.** If one of them reports a failure, or
nothing within `EDGE_DEPLOY_CANARY_TIMEOUT`, nobody else is told: not the later
API nodes, not the other node types, not the orchestrator. The attempt ends
`failed` / `fleet_node_failed`, and an `Edge deploy halted` incident lists the
nodes on the new release and the nodes never told. The failed node's own updater
rolls that node back; nothing else is rolled back, so the fleet stays mixed until
**Retry same SHA** converges it. A node whose update fails also files its own
`Edge deploy node failed` incident, so one failed node gives two: what broke, and
what it stopped. A node that cannot be told at all stops the rollout the same way,
with reason `dispatch_failed`, and the lease is released.

**A push during a rollout stops it too.** The target is checked before every
dispatch, and the dispatch guard checks it again. If a newer commit was recorded,
the node being updated is waited for, nobody else is told, and the attempt ends
`superseded` / `target_moved_mid_fleet`. The newer deployment then starts once and
updates everyone.

### Waiting for an earlier restart

An attempt can end while one of its API nodes is still restarting: it halts on a
node that is only slow, and it tells its own server after giving up the lease. So
the next attempt first looks for unfinished `deploy_node` jobs of other deployments
on any API node, and tells nobody until they end. It keeps its lease meanwhile, and
its row stays `requested` with a `waiting_for_earlier_restart` entry naming the nodes.

- **Nodes missing from the roster count too.** A node whose engine stopped reporting
  drops out of the new attempt's roster, but its update runs in its own systemd unit
  and may still be going. This applies even when only one API node is left on the
  roster; only that node's own earlier job is then not waited for.
- **Not waited for:** jobs for non-API nodes, a capacity job for a node outside the
  roster (it is being added and serves nothing yet), and jobs that expired without
  ever starting. A started job put back to `pending` by the Jobs admin's
  `control/reset-failed` still counts.
- **Job rows decide, not node evidence, with one exception.** When an engine comes back,
  its job reaper closes the old node job as `failed` or `expired` without knowing how
  the update went. A started job that is `expired` is one of these. A `failed` one is
  recognized by the reaper's text in the job's own `last_error` (`jobs.REAPED_JOB_ERROR`)
  or by its event reason `reaper_max_retries_exceeded`; either is enough. Such a job
  still counts as unfinished until that node's own evidence for that deployment is
  `deploying`, `identity_pending`, `proven` or `failed`. `identity_mismatch` is not
  enough: Admin Verify can write it while the update is still running.
- A finished job still holds the attempt for 15 seconds, until that server's engine
  has been killed and restarted. It is never reported as unresolved.
- A started job is given `deploy.SCRIPT_TIMEOUT` plus two minutes, about 48 minutes
  in all. If it passes that while the attempt waits, the attempt ends `failed` /
  `previous_restart_unresolved` with one `Edge deploy blocked by an earlier restart`
  incident naming the server. Nobody was told.
- A job already past that limit when an attempt starts is ignored, so **Retry same
  SHA** always gets through. Check that the named server is serving first.
- **A server that is gone for good** holds every attempt until that limit. To go ahead
  sooner, cancel its `deploy_node` job in the Jobs admin while the job is still
  `running`: with the engine silent, it is closed as `canceled` at once, and the wait
  ends 15 seconds later. A job the reaper already closed can no longer be canceled. If
  the server is back and runs that earlier release, Admin **Verify** on the earlier
  deployment records it as `proven`, which ends the wait. Otherwise wait out the limit.
  Cancel only when the server is really out of service: it tells the next attempt that
  this server is dealt with.
- An engine is stopped about two seconds after its own node job ends and killed two
  seconds later, with any other job it is running. An attempt picked up by a server
  that is being updated therefore hands its orchestrate job to another API node's
  direct channel, and that node drives the release. If every other API node is
  restarting too, it waits where it is.
- Nothing recovers a hand-over by itself. If the chosen server has no free worker,
  the job expires unclaimed; if the waiting engine is stopped, the job dies with it.
  Either way the lease expires, nobody is told, and the stale sweep closes the
  attempt as `unknown` with one `Edge deploy was never orchestrated` incident. Use
  **Retry same SHA**.

A specialized node must consume `platform-deploy` in `JOBS_CHANNELS`; an API
node must consume `edge`. Actual jobs remain addressed to each runner's direct
channel. See [Project deployment scripts](../deploy/README.md) for the custom
profile and rollback contracts.

## The deliberately small node contract

The parent runs `EDGE_DEPLOY_SCRIPT`, which defaults to the permanent packaged
locator, with:

```text
--sha <commit> --framework <version> --deployment <uuid>
--node-type <type> [--migrate]
```

Projects may override the complete argv. A custom override that crosses
`sudo` before reaching the packaged updater must place the private
`--parent-status` bit after that boundary, for example
`["sudo", "-n", "/opt/api/aws/update.sh", "--parent-status"]`. Alternatively,
launch a locator shim as the application account and let the packaged updater
carry the marker through its own elevation. An existing `aws/update.sh` that
delegates to `python3 -m mojo.deploy locate update.sh` therefore needs no
vendored framework body, but its launch shape must preserve this status
contract. SHA, framework version, deployment UUID and node type are validated
before mutation. The parent does not inspect script source, rewrite a custom
argv, or add deployment security-policy gates.

For an API node, zero exit means:

- the candidate loaded through `manage.py check`;
- the real `nginx -t` accepted the installed configuration; and
- the restarted candidate API returned exactly HTTP 200.

Redirects do not count as API health. A candidate that cannot import Django
fails before host configuration is changed and is rolled back entirely by
shell code. A `code` node has no activation gate beyond the common install; a
custom node succeeds only after its own `preflight`, `restart` and `probe`
profile verbs return zero.

There is deliberately no TLS semantic parser, certificate-lineage
preservation gate, node-role authority, RPM verification, file-integrity gate,
trusted-change journal, ownership policy, or request-service policy in release
acceptance. Those systems may observe and alert independently, but cannot veto
a deploy.

## Transaction and status ownership

The update immediately re-enters a transient systemd oneshot before checkout
or package mutation. The unit owns a 30-minute activation limit, followed by
up to 15 further minutes for TERM-triggered rollback if systemd stops a
timed-out transaction. Restarting the job engine therefore cannot orphan an
update. The parent process waits beyond both windows instead of killing a
legitimate rollback.

Before an API activation commits, the root transaction requires the host cron
service to be active, repairs only Jobman's pid and log files to the exact
account in the installed jobs cron, and runs, as that account, a no-spawn launch
preflight through the same fixed system Python and installed Jobman module used
by cron. This catches the practical outage cases without making deployment
depend on the security sensor: a stopped cron daemon, a missing module, stale
root ownership, or an unwritable runner surface leaves the current engine
running and rolls the candidate back.

After a successful API probe, `post_deploy.sh` attempts to stop the scheduler.
The engine stays up to finish `deploy_node`. If `MOJO_DEPLOY_PARENT_STATUS`
is missing, the packaged migrating API canary calls `deploy_status set deploying`
after publication. This compatibility callback only reports the result. It can
close the node job while its parent is still running.

After a successful return the parent records evidence and, with `DEBUG=False`,
schedules a bounded [Jobman stop](../deploy/README.md#jobman) of the engine
and scheduler.
The every-minute jobs cron starts replacements in a fresh audit session.
`code` nodes receive no generic restart. Custom profiles own their restarts.
If one stops its caller, the replacement engine can finalize the deployment
from the transaction outcome and matching local identity.

### Handoff with one API runner

Before launching the updater, the migrating parent locks
`VAR_ROOT/deploy_handoff.lock`. The detached stop inherits the lock. Local
startup and scheduler finalizers defer while it is held, even if the callback
already closed the job. Leave the file in place. The OS releases the lock
when the last holder closes its descriptor.

On a zero exit, the parent preserves matching callback proof and reports
`deploying`. Two seconds later it rechecks the deployment UUID, SHA, lease
and any competing rollout. The stop requires active cron. A queued push can
wait behind this lease. A different owner or an active successor blocks
the stop.

**Late errors require fresh proof.** To recover a nonzero exit, timeout or
uncertain status write, the parent checks that this invocation published both
`var/deploy_identity.json` (schema 3) and
`/var/lib/django-mojo-deploy/public/deploy_outcome.json` (schema 1,
`completed`). Both files must be new, stable and explicitly identify
`node_type=api`, the same deployment UUID and a matching full SHA.
Stale or invalidated files and callback exit 3 alone are insufficient.
If the lease disappeared, fresh proof, active cron and no competing owner
allow the original engine to drain its own jobs without a privileged stop.

Once the lock is free, engine startup or the scheduler sweep can finalize
matching local proof. A custom updater without an outcome file can use
matching terminal status, node evidence and local identity on the normal
path. A single-node rollout can converge. In a mixed fleet, only the caller
that moves `canary` to `fleet` can dispatch specialized nodes. The target
and lease must still match before that transition and each dispatch.

The first upgrade may still run an older parent without a lock. The sweep
then allows the exact deployment and runner up to `SCRIPT_TIMEOUT` plus two
minutes while running and 15 seconds after job completion.
[Check the live worker](../deploy/README.md#checking-the-running-worker)
on first adoption and after any handoff warning.

## Failure handling

An invalid type/cohort, missing custom profile or exec error is a node
failure. Timeouts and nonzero exits also fail the node unless the sole API
parent confirms fresh publication as described above. Mechanical state under
`/var/lib/django-mojo-deploy/active` restores the previous checkout, declared
dependencies, exact framework and typed lifecycle. An interrupted transaction
is recovered before the next candidate starts. The final node diagnostic uses
one fixed phase and rollback result, such as
`Deployment failed during django_check; rollback completed`; it does not
stream or parse candidate tracebacks. A failure after activation has committed
keeps the candidate live and reports the distinct fixed result `publication
completed` or `publication recovery failed` instead of claiming a rollback.

Redis remains short-lived coordination and `PlatformDeployment` remains the
durable attempt record. Both the installed identity and node evidence include
the node type. Neither adds another release gate; post-activation MojoSec
convergence and independent observation remain outside release acceptance.

## Queue capacity and the coordination lease

On an engine with four or more workers, a deploy does not wait behind
ordinary work for a worker. The orchestrator is published on the `priority`
channel and every node update on that node's box-direct channel; both are
**reserved channels** in the job engine, which keeps
`JOBS_ENGINE_RESERVED_WORKERS` slots that only reserved channels may claim (see
[jobs settings](../jobs/settings.md#engine-configuration)). A node whose other
workers are all busy — ten file renditions per box was the 2026-09-18 shape —
still starts its deploy job.

Where this does **not** hold:

- **Pools under four workers reserve nothing by default.** A deploy there can
  still wait behind ordinary work. Set `JOBS_ENGINE_RESERVED_WORKERS=1` to
  protect it.
- **The deploy that delivers this change is not protected by it.** Engines
  reserve nothing until they restart on the new code.
- **Other work on `priority` or a box-direct channel shares the reserved
  slots.** That is intended for per-node operational work; an application that
  publishes long jobs to `priority` can still hold a deploy up.

**No engine on `priority`.** The orchestrator's channel is chosen at each
publish (`deploy.orchestrate_channel()`): `priority` when a live engine
consumes it, otherwise `default`, as before. A project whose `JOBS_CHANNELS`
omits `priority`, and a fleet partway through the upgrade, keep deploying; they
just get no reserved slot for the orchestrator until an engine lists
`priority`. Node updates are box-direct either way.

The Redis status lease (`EDGE_DEPLOY_STATUS_TTL`) is a crash backstop, not a
deadline on a deploy that is being driven. The orchestrator renews its own
lease when it starts and on every canary poll (`deploy.touch_status`, an
owner-gated Lua `EXPIRE`), so time the orchestrate job spent queued never
counts against the canary window. Before the canary it renews only while its row
is still `requested`, with the row locked (`deploy.touch_unstarted`): a late copy
of the job must not renew the keys of the copy that began the release. The lease
then only expires for an orchestrator that stopped touching it — exactly the
crash it exists for. A touch that renewed the lease then extends the target key, so a
push recorded onto a long-running deploy is still there to be chained when that deploy
ends.

The orchestrator now tells two things apart that used to share one branch:

| Lease state mid-canary | Recorded as | Incident |
|---|---|---|
| names **another** deployment | `superseded` / `lease_superseded` — a newer deploy took the plane; stand down quietly | none |
| **absent**, and the target names **another** deployment | `superseded` / `target_moved_mid_canary`, recorded when the newer target is seen — a newer push was recorded and this deploy's lease then expired. The terminal chains the newer target if it is still recorded; if that key is gone too, the row stays `superseded` and nothing is chained | none |
| **absent** (expired or flushed, nobody armed) | `failed` / `lease_expired_mid_canary` — the canary was told to update and may still be doing so, no other node was released, and nothing will retry by itself | `Edge deploy lost its coordination lease`, naming the canary being waited on |

The same rules apply while the orchestrator waits for each later API node, with
the reasons `target_moved_mid_fleet` and `lease_expired_mid_fleet`. That node's
recorded failure always wins over the lease, because a node that fails after its
restart also clears the lease: it is reported as the failed node it is. While an
earlier restart is waited out the reasons are `target_moved_before_start` and
`lease_expired_before_start`.

The same distinction applies before the canary is dispatched: coordination
keys that expired while the orchestrate job sat in the queue fail the attempt
with reason `lease_expired_before_start` and an incident saying the lease died
*before the orchestrator ran* (no node was told to update), instead of the old
`target_moved_before_start` supersession. A genuinely moved target is still
chained.

### One orchestrator per deployment

Three callers can start one: the receiver
(`request_deploy`), the stranded-target sweep (`resume_stranded_target`) and the
terminal of a deploy that ends with a newer target behind it. Each does the same two
things:

1. **Claim the lease in one atomic step.** The receiver and the sweep use
   `deploy.arm_status`: only over a `failed` lease or none. The terminal uses
   `deploy.claim_successor`, which may also replace the ending deploy's own lease.
   Neither takes another live lease. The loser publishes nothing.
2. **Publish through `deploy.publish_orchestrator`.** Its first step locks the row and
   checks everything a caller that stalled may have missed, before it writes a note:
   - The row is still `requested`, and its last queue note is the one the caller saw
     before it looked at the lease. Otherwise the deployment has already run, or somebody
     else queued it.
   - The lease is still this caller's own claim, and a target is recorded. A job queued
     without them could only fail.
   - An attempt that was queued before is still the target itself. One that was never
     queued may find a newer target: its job ends it as `superseded` and starts the newer
     one.

   The target is checked first and the lease last, in two Redis calls. Each call also
   gives its key its full time again. If a check fails, the caller releases its own claim,
   writes no queue note and publishes nothing. It may have extended the target by then,
   even a newer attempt's. The sweep can still start an attempt that was never queued. A
   resume that stops this way may have held the lease while a newer push arrived; that
   push starts at the next sweep. If the publish fails, the row ends `failed` /
   `orchestrator_publish_failed` and the lease is released. A publish can also raise
   after the job was queued. If that job has already begun, the deployment goes on and
   keeps its lease; if not, it finds the row `failed` and does nothing.

`deploy.claim_target` makes the same check before it writes the target. The receiver
expects no queue note at all, because it made the attempt. An ending deploy also accepts
a `publishing` note whose job has expired: that is a [recovered
request](#when-a-push-is-lost). The sweep has the same rule. It never resumes an attempt
whose job was certainly queued, even while that attempt is still the target: an older
deployment that stalled can renew the target for longer than the attempt's own lease. If
the job never begins, the attempt ends `unknown` with one incident.

Nothing here moves a row back to `requested`: each note is written only while the row
is still there. The queue notes are `publishing`, then `orchestrator_published`
(receiver), `orchestrator_republished` (sweep) or `orchestrator_chained` (terminal).
The second is missing when the orchestrator was faster than its publisher.

**The orchestrator begins once too.** Its job can be copied without any of those
callers: the Jobs admin can retry a failed, canceled or expired one. So
`deploy_orchestrate` starts only while the row is `requested`, and its move to `canary`
is the claim: of two copies that both waited for an earlier restart, one tells the
first server. The framework version is written in that same step. Until a job has made
that move, it can end the attempt only while the row is still `requested`, and it does so
before anything else. This covers every exit before the canary: a moved target, a lost
lease, an unusable roster, an unresolved restart and a failed framework lookup. A copy
that is too late returns `not_started:<sha>`. It leaves the row, the lease and the
incidents alone and starts no successor. Retrying the orchestrator job from the Jobs admin therefore works only while the
release has not started. After that, recover with **Retry same SHA**, which opens a new
deployment.

A successor is judged before an expiry, from whichever key is still there. One
key can be gone while the other names the deploy that took over: this deploy's
lease expired after a newer target was recorded, or a newer deploy holds the
lease and the target key expired. Both are supersessions with no incident; the
first chains the newer target, the second leaves the newer deploy's lease
alone. An expiry is reported only when no remaining key names another
deployment.

A third case never reaches the orchestrator at all: an orchestrate job that
waited in the queue past its own lifetime is expired by the engine and never
runs. If its row says it was queued, the stale sweep (`platform_deploy.reconcile_stale`)
closes that deployment as `unknown` / `coordination_lease_expired` and, when it had never
left `requested`, files one `Edge deploy was never orchestrated` incident. Only
the sweep that moves the row out of the status it saw reports: two sweeps
holding the same snapshot (the cron claim fails open) still file one incident.
The three reasons are deliberately distinct:

| Reason | Status | Who writes it | Meaning |
|---|---|---|---|
| `lease_expired_before_start` | `failed` | orchestrator | it ran, and found the coordination keys gone |
| `lease_expired_mid_canary` | `failed` | orchestrator | the lease vanished while it waited on the canary |
| `previous_restart_unresolved` | `failed` | orchestrator | an earlier deployment's node job never ended, so nobody was told |
| `dispatch_failed` | `failed` | orchestrator | a node could not be told to update; nobody after it was told |
| `lease_expired_mid_fleet` | `failed` | orchestrator | the lease vanished while it waited on a later API node; the incident lists who was updated and who was never told |
| `fleet_node_failed` | `failed` | orchestrator | a later API node failed or never reported, so the rollout stopped there |
| `coordination_lease_expired` | `unknown` | stale sweep | nobody was driving the deployment when it aged out, and the sweep could not [start it again](#when-a-push-is-lost) |

A canary, or a later API node, that never reports is diagnosed from its own `Job` row and the
verdict travels in both the incident and the row's failure detail
(`diagnosis.state`): `never_started` — the job expired pending on the
node's box-direct channel because that engine had no free worker — or
`started`, meaning the node took the job and the update script is what went
quiet. Recovery for every failed attempt is the Admin **Retry same SHA**
action once the cause is cleared.

## When a push is lost

GitHub's webhook is the fast path, but it is not the only one. The five-minute sweep
(`reconcile_platform_deployments`) runs on the job scheduler, does not go through nginx,
and covers three losses. It makes at most one request per sweep, and every request goes
through `deploy.request_deploy`.

**The webhook never reached Django**, so no attempt exists. When a check is due, the sweep
reads the head of `EDGE_DEPLOY_BRANCH` and requests it if there is no attempt for that
commit (source `github_reconcile`). It shares the webhook's request key, so a webhook that
arrives late replays the same attempt. Only the newest commit is requested; commits pushed
in between are skipped. If anything else is requested after the sweep began, up to the
moment it would record its own commit, the sweep starts nothing, leaves no attempt behind
and reads again five minutes later. An older answer therefore never replaces a newer push.
This holds even when the newer request failed before it had a target; that one gets the
retry described below.

**The request accepted last wins, whoever made it.** Webhooks, `POST /api/edge/deploy`,
`deploy_request`, the Admin retry and the sweep all follow one rule:

- Attempts are accepted one at a time, under a Postgres advisory lock
  (`advisory_locks.DEPLOY_REQUEST`). `created` holds the order. It comes from the database
  clock and is always later than every other attempt's, so the servers' own clocks don't
  matter.
- The target is written under the same lock, by `deploy.claim_target`. A request that was
  delayed between the two steps, while a later one was accepted, writes no target and starts
  nothing. Its attempt ends `superseded` / `newer_request`. An attempt of the sweep or of
  `--head` is deleted instead, unless something has already queued or started it.
- The target in Redis carries the same order, so a write that Redis executes late cannot
  replace the target of a later request.

If Redis hangs, other requests wait for the target write that holds the lock: two seconds
per try, and longer on a Redis Cluster. In a project with `ATOMIC_REQUESTS` on, a deploy
requested over HTTP holds the lock until its whole web request ends.

A webhook that GitHub *delivers* late, after a newer commit was requested, is accepted later
and so still wins. The sweep leaves the newer commit alone, because it has an attempt, and
the [lag alert](#how-far-behind-the-servers-are) reports it.

`EDGE_DEPLOY_HEAD_CHECK` sets how often the branch is read. When it is unset, the check is
`hourly` where `GITHUB_WEBHOOK_SECRET` is configured and `off` where it is not. A value you
set always wins.

| Value | Branch read | A lost push is requested within |
|---|---|---|
| `hourly` | once an hour | about 65 minutes |
| `daily` | once a day | about 24 hours |
| `off` | never | not recovered; use `deploy_request --head` or `POST /api/edge/deploy` |

> **Before you upgrade.** With a webhook secret configured and this setting unset, the
> first sweep after the upgrade reads the branch and deploys its newest commit if that
> commit was never requested here. Set `EDGE_DEPLOY_HEAD_CHECK = "off"` first on a project
> that has the secret but must not deploy its branch head by itself. Without a secret
> nothing changes; set `hourly` or `daily` to turn the check on.

A failed read counts as a read: the next one is a full interval later, or later still if
GitHub asked for a longer pause.

**The request failed before it reached an orchestrator**, because Redis, the job queue or
the runner roster was unavailable. The attempt is `failed` with `coordination_unavailable`,
`orchestrator_publish_failed` or `roster_unavailable`, no server was told, and no migration
ran. If it is still the newest attempt, the sweep requests the same commit again (source
`reconcile_retry`, linked by `retry_of`) after 5, 10, 20, 40 and 80 minutes, up to
`EDGE_DEPLOY_HEAD_RETRIES`. Each failed attempt gets one automatic retry at most, even when
two sweeps overlap, and none once something newer was requested. An attempt that ever left
`requested` is not retried, whatever its reason says. This needs no GitHub read and runs
whatever the check setting is. The wait is measured on the database clock, from the
failure to the check, so the servers' own clocks don't change it.

**The process that made the request died before it queued the job**: a restart, a crash or
a kill between recording the attempt and publishing its orchestrator. The attempt still
says `requested` and nobody is left to start it. If it is the newest attempt, the sweep
makes it the target again (`deploy.recover_lost_target`) and starts it. It is the same
attempt, not a new one, and it does not matter how long the outage was. If another deploy
is running, the attempt runs after it.

| It died | The sweep starts it |
|---|---|
| before it held the lease | on the first sweep at least a minute after the request |
| holding the lease, before the note `queue: publishing` | when the lease has expired (`EDGE_DEPLOY_STATUS_TTL`, 15 minutes) |
| after that note | when the lease and any job it may have queued have expired (`EDGE_DEPLOY_CANARY_TIMEOUT` after the note) |

If the process was only slow and comes back, it finds the attempt queued or started and
starts nothing, even when that job was never taken up. A process that comes back in the
middle of its own publish can still queue a second job. That job cannot start the deploy
again or end it: see
[One orchestrator per deployment](#one-orchestrator-per-deployment).

Just before that note, the process asks Redis whether its target and its lease are still
there, and gives both their full time again. If either is gone, it queues nothing, and a
later sweep starts the attempt. One gap is left, and it begins at that successful check,
not at the note. A process can freeze after the check for longer than
`EDGE_DEPLOY_STATUS_TTL` (15 minutes) with no sweep in the meantime. When it comes back it
still queues its job, and the job ends the attempt `failed` / `lease_expired_before_start`
with one incident. No server was told. That is not retried automatically: use
**Retry same SHA**. A freeze between the two checks and the job's wait in the queue count
towards the same 15 minutes, so together they can end the attempt the same way.

The target and the lease are always checked and renewed in separate Redis calls, one key
each. On a Redis Cluster the two keys are on different slots, and one call that names both
is refused.

**Nothing else is started again automatically.** An attempt that *was* queued but never
began is closed as `unknown` with an `Edge deploy was never orchestrated` incident. A
failed canary or server, an unresolved restart, an expired lease, and an `unknown` or
`partial` attempt may all have changed a server or run a migration. Check the server, then
use **Retry same SHA**.

### Reading the branch

`EDGE_DEPLOY_HEAD_SOURCE` chooses the reader. Both read only, and a branch that cannot be
read never starts a deploy.

- **`github_app`** (default) uses the global [GitHub App installation](../github/README.md),
  the one with no group. If there are several, it takes the one whose account owns the
  repository. The repository is `EDGE_DEPLOY_REPOSITORY`, or `GITHUB_REPO` when that is
  unset. The app needs read access to the repository's contents. Without a repository or
  an installation the check reports `not_configured`.
- **`git`** runs `git ls-remote origin` in the project checkout, for a project without a
  GitHub App. It runs as the account of the job scheduler, so that account must own the
  checkout (git refuses another account's) and must be able to use its deploy key without
  a prompt. It reads the checkout's own `origin`, not `EDGE_DEPLOY_REPOSITORY`.

### How far behind the servers are

`deploy_head.lag_status()` compares what the servers should run with what they run. It
appears as `lag` in `deploy_request --status`, in the Admin platform overview
(`deployments.data.lag`) and in the Assistant's deployment read. It changes nothing.

- `check`, `reader`, `repository`, `branch`, `next_check` and `sla_seconds` are the
  settings in effect. `next_check` is null when the branch is due now, or never read.
- `head` is the last branch read: its `sha`, when it was read, and `error` when the latest
  read failed. It is null when the check is `off`.
- `desired` is the commit the servers should run. It is the branch head, or the newest
  recorded attempt when that is newer than the last read or the check is `off`
  (`from` is `branch` or `recorded`).
- `attempt` is the newest attempt for that commit, with its source, status and reason.
  `serving` is the newest `converged` attempt.
- `nodes` is what each live server says it runs now. A server that does not answer within
  a second has `sha` null.
- `lag_seconds` counts from the commit's first attempt, or from when its head was first
  seen. A push the webhook lost therefore counts from the read that found it.

When the servers are behind for longer than `EDGE_DEPLOY_LAG_SLA`, the sweep files one
`Edge deploy is not advancing` incident for that commit (category `edge_deploy_lag`) and
links it to the attempt. The default limit is the check interval plus an hour: two hours
for `hourly`, 25 hours for `daily`, two hours when the check is `off`. With `off` only
recorded attempts are covered. A deliberate rollback that stays in place is reported too,
once, because the servers do not run the branch head.

A branch that stays unreadable that long, or was never configured, gets one `Edge deploy
branch cannot be read` incident per outage. A project with no deployment attempts at all
gets none.

## Requesting a deploy without HTTP

When GitHub's webhook was lost and the public API cannot be reached, request the
deploy from a shell on any node that runs this project:

```bash
manage.py deploy_request --status
manage.py deploy_request --sha <7-40 hex> [--idempotency-key <key>]
manage.py deploy_request --head [--idempotency-key <key>]
```

`--head` reads the newest commit of `EDGE_DEPLOY_BRANCH` now and requests it, unless
something else is requested before it is recorded. It works
even when `EDGE_DEPLOY_HEAD_CHECK` is `off`, and uses the reader set up under
[When a push is lost](#when-a-push-is-lost).

It enters through `deploy.request_deploy`, exactly like the webhook and
`POST /api/edge/deploy`, so the lease, the canary and the migration lock all apply. The
row's `source` is `operator_cli` and its `actor` is `cli:<shell account>`. No file or
instance setting is edited. While the API is reachable, prefer
[`POST /api/edge/deploy`](../../web_developer/edge/deploy.md#post-apiedgedeploy).

**Run `--status` first.** A new request for a commit that is already rolling out does not
join that rollout: it replaces it, so the running one stops at its next node and the
rollout starts over. `active` in the output lists the attempts that are still running,
the newest 10 at most.
A request made during another commit's deploy replaces it in the same way.

Both forms print one JSON object. `--status` changes nothing, and still reads the durable
attempts when Redis is down (`coordination` is then `unavailable`).

| Exit | `result` | Meaning |
|---|---|---|
| 0 | `started` | this call started the deploy |
| 0 | `recorded` | another deploy is running; this commit is recorded and runs next |
| 0 | `replayed` | this `--idempotency-key` already made this attempt; nothing new started, so read its `status` |
| 2 | | the call was wrong, or the key belongs to another commit; nothing changed |
| 3 | `unavailable` | the deploy could not be coordinated; `deployment` and `reason` name the durable attempt when one was recorded. With `--head` and no `deployment`, the branch or Redis (`coordination_unavailable`) could not be read, or something else was requested meanwhile (`newer_request`); nothing changed. With `--sha`, `newer_request` means a later request took over before this one had a target; its attempt is `superseded` |

Exit 0 means the request was accepted, not that the fleet runs the commit. Follow the
printed `deployment` until its status is `converged`.

**After exit 3, fix the cause, then run `--status` before anything else.** An attempt that
was recorded recovers by itself: a `requested` one is picked up by the five-minute sweep,
and a `failed` one is [retried automatically](#when-a-push-is-lost) while it is the newest
attempt. Run the command again only if you do not want to wait or no attempt was recorded,
and then with a **new** key: the same key replays the failed attempt.

Through SSM, with fixed arguments (adjust the path and account to the project):

```bash
aws ssm send-command --instance-ids <id> --document-name AWS-RunShellScript \
  --parameters 'commands=["cd /opt/<project> && sudo -u <app account> python3 manage.py deploy_request --sha <sha> --idempotency-key <key>"]'
```

Pass a key there, so that sending the command again cannot start a second deploy.

## Shared ACME hub upgrade boundary

Hub installation state stays separate from generic Settings. An interactive
superuser enables sharing in the existing Portal after the ordinary deployment
is converged. The action checks the deployment UUID, app SHA, framework and
complete fresh frozen-roster proofs under exclusive PostgreSQL admission.

Deployment publication, node delivery and final spawn retain their ordinary
stale-deployment, runner and cohort checks. Framework resolution refuses versions
below the one recorded at sharing enablement. The normal packaged updater,
rollback and capacity controls remain in use; no retained root entry, process
attestation or separate operator service is required. Manual package downgrade
or an unmanaged older writer bypasses the normal policy and is unsupported.
See [the rollout guide](../dnsman/HubUpgrade.md).
