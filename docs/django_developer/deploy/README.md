# Project deployment scripts

[Firewall enrollment](firewall.md) is independent of MojoSec: the root CLI
enrolls, converges, disables, and checks broker authority, while deployment
retains rollback reconvergence and the expected fleet stays file-configured.

django-mojo owns the deployment transaction. The normal entry point is the
packaged `update.sh`, resolved without importing project Django:

```bash
python3 -m mojo.deploy locate update.sh
```

`EDGE_DEPLOY_SCRIPT` defaults to a small `sudo` command that resolves and runs
that entry point. A project may keep the same permanent endpoint as an
executable `aws/update.sh` shim, and may keep an `aws/post_deploy.sh` shim for
project environment variables. Existing API projects whose shims call
`mojo.deploy locate` require no source update: each release automatically uses
the installed framework scripts. When a legacy shim is launched as the
application account, the packaged entry point re-enters itself once through
passwordless `sudo` before it creates the transient unit or changes anything.

Shared DNS validation uses the same deployment entry and ordinary Fleet/Portal
controls. See [its rollout guide](../dnsman/HubUpgrade.md) for the one-time
superuser enable action after a converged deployment.

## The shim contract

A shim contains project setup only, then delegates:

```bash
#!/bin/bash
export PROBE_URL="https://127.0.0.1/api/version"  # optional project delta
target="$(python3 -m mojo.deploy locate update.sh)" || exit 1
exec bash "$target" "$@"
```

The post-deploy equivalent locates `post_deploy.sh`. `update.sh` installs the
requested candidate framework *before* resolving the post-deploy body, so a
candidate that repairs activation code supplies its own post-deploy logic. None
of these helpers imports project Django; a release that cannot load Django can
therefore still be replaced and rolled back.

`python3 -m mojo.deploy export-scripts --dest aws --force` remains available
for debugging or an intentional full-script override. It copies the current
framework bodies; ordinary projects should keep the small locator shim instead
of vendoring deployment mechanics. A project that intentionally keeps a full
`aws/post_deploy.sh` copy owns that override and must keep its action arguments
current; replace an obsolete copy with the locator shim or remove it.

## What a deployment does

`update.sh` accepts:

```text
--sha <commit> --framework <version> --deployment <uuid>
    [--node-type <type>] [--migrate]
--manual [--node-type <type>]
```

`api` is the default node type. Before any checkout or package mutation, the
script moves the complete transaction into a bounded transient systemd unit.
It then takes the project lock, recovers any interrupted transaction, records
the previous commit/framework/type without importing Django, fetches the named
commit, checks it out as `APP_USER`, installs its declared dependencies and
the requested framework, and invokes the candidate activation body.

`--manual` is the operator path: it deploys `origin/main`, upgrades to the
newest available django-mojo, and does not run migrations. It refuses deploy
arguments in the same invocation. `--migrate` is valid only for `api`.

Dependency selection is deliberately small and deterministic:

- use `aws/deploy/requirements.txt` when it exists;
- otherwise use the root `requirements.txt`;
- otherwise install no project manifest.

Only one manifest is installed. Rollback retains a copy of the previous
release's selected manifest and reinstalls it with the previous exact
django-mojo version.

## Typed activation

Every node runs the same checkout/dependency/framework transaction, followed
by exactly one activation path:

| `EDGE_DEPLOY_NODE_TYPE` | Activation |
|---|---|
| `api` (default) | Built-in Django, nginx, systemd and exact-HTTP-200 lifecycle |
| `code` | Checkout and dependencies only; no migration, Django command, nginx, systemd or HTTP probe |
| any other valid name | Project profile `aws/deploy/<type>.sh` |

The built-in `api` path:

1. runs `manage.py check` before changing host configuration;
2. runs `migrate_locked --noinput` only on the API canary when `--migrate` is
   present, then runs `collectstatic`. `migrate_locked` takes Postgres advisory
   lock `(1424, 1)` without waiting and refuses, naming the holding session's
   pid, mode and application, when another session has it. Every fixed
   advisory-lock namespace lives in `mojo/helpers/advisory_locks.py`; a new
   lock takes a new number there;
3. renders and installs the project's nginx, cron, and systemd files;
4. applies explicit removals from `aws/node_retired.conf`;
5. runs the real `nginx -t`;
6. restarts `mojo-asgi`, reloads nginx, and requires `PROBE_URL` to answer
   exactly HTTP 200;
7. removes stale project cron files (see "cron.d inventory" below) and
   retires the running jobs scheduler (`jobman stop scheduler --grace 2`) so
   the next `3_mojo_jobs` tick starts one from the new release — the scheduler
   ticks `@schedule` functions, so the release is not live until it is
   replaced. Both happen only after the probe, so a failed activation leaves
   the old cron entry and the old scheduler in place. A scheduler that
   survives is a logged warning (`aws-check` reports
   `cron.heartbeat_missing`), not a failed release.

The nginx and probe checks are the final acceptance gates. A failed required command
earlier in the transaction, such as dependency installation, migration, static
collection, rendering, or service restart, also rolls the candidate back.
There is no TLS semantic parser, certificate-lineage preservation, node-role
authority, RPM verification, file-integrity gate, trusted-change journal,
ownership policy, or request-service policy in the deployment path.
Independent observability tools may report drift, but they cannot veto a
release.

### cron.d inventory

The framework ships three cron.d templates — `1_certbot`, `3_mojo_jobs` and
`4_certbot_sync` — rendered with the project's `aws/cron.d/` overlay into
`var/deploy/cron.d`, which is the node's cron contract. `2_mojo_cron`, the
per-minute `bin/cron.py --run` entry, was retired when the scheduler took over
the tick; the sweep below removes it from existing nodes.

**Any `/etc/cron.d` file that names the project path must be in that
contract**, i.e. live in `aws/cron.d/`. Activation sweeps every regular file
in `/etc/cron.d` that mentions `$PROJ_PATH` — the exact path followed by `/`,
whitespace or end of line, so `/opt/api` never matches `/opt/api2` or
`/opt/api-admin` — and is not in the rendered contract, snapshotting it first
so `--rollback-candidate` and `--activate-previous` restore it. The deploy
log names the swept file but never prints its contents. Symlinks are never
swept. Files that do not mention the path are left alone;
`aws/node_retired.conf` remains the way to remove those. `check_node
--section cron` grades the same rule. An operator cron that must mention the
project path and survive deploys belongs in `aws/cron.d/` — a hand-installed
one is swept on the next deploy, and its snapshot is only used by a rollback.

### Custom profiles

A custom type is for a node such as a Maestro Sites worker whose service and
health check are not the API's. The profile must already exist in the serving
checkout before `EDGE_DEPLOY_NODE_TYPE` is changed; this staged adoption keeps
the first typed deploy rollbackable. The candidate profile must parse as shell
and accept three verbs:

```text
aws/deploy/sites.sh preflight
aws/deploy/sites.sh restart
aws/deploy/sites.sh probe
```

`preflight` must make no host mutation. `restart` activates the already
installed checkout and may restart the job engine that launched the deploy.
`probe` returns zero only when that node's candidate is usable. The framework
does not run Django, nginx, systemd or curl on behalf of a custom profile.

Profiles receive this fixed environment:

| Variable | Meaning |
|---|---|
| `PROJ_PATH` | Project checkout |
| `MOJO_DEPLOY_CANDIDATE_SHA` / `MOJO_DEPLOY_PREVIOUS_SHA` | Candidate and previous commits |
| `MOJO_DEPLOY_CANDIDATE_FRAMEWORK` / `MOJO_DEPLOY_PREVIOUS_FRAMEWORK` | Candidate and previous framework versions |
| `MOJO_DEPLOY_NODE_TYPE` | Selected custom type |
| `MOJO_DEPLOY_DEPLOYMENT` | Deployment UUID |
| `MOJO_DEPLOY_STARTED_AT` | Transaction start, Unix seconds |
| `MOJO_DEPLOY_ROLLBACK` | `0` during activation; `1` during recovery |

On recovery, the candidate profile receives `restart` with
`MOJO_DEPLOY_ROLLBACK=1`, then the saved previous profile receives `restart`
and `probe` with the same flag. A profile should make those operations
idempotent.

## Project inputs

| Variable | Default | Meaning |
|---|---|---|
| `PROJ_PATH` | `/opt/api` | Project checkout |
| `PROBE_URL` | `https://127.0.0.1/api/version` | API candidate and rollback URL; it must answer exactly HTTP 200 |
| `APP_USER` | resolved | Candidate for the application account — see below |
| `WEB_USER` | `www` | Value substituted into rendered service templates |
| `ASGI_WORKERS` | `4` | Worker count substituted into rendered service templates |

`NGINX_ETC`, `SYSTEMD_ETC`, and `CRON_ETC` default to their normal `/etc`
locations and exist as test seams. Production projects should not redirect
them.

### The application account is resolved, never trusted

The transaction derives the account that owns Git and application state from
trusted configuration, in this order — first valid, non-root answer wins:

1. the user field of the deployed jobs cron entry
   (`/etc/cron.d/3_mojo_jobs`) — the fleet's statement of intent;
2. the caller's `APP_USER` environment value;
3. the owner of the project checkout.

`SUDO_USER` is never consulted: a root-owned jobs engine invoking the updater
through `sudo -n` carries `SUDO_USER=root`, and trusting it once ran every Git
operation as root — no SSH identity, no known-hosts, a failed fetch. `root`,
empty, unknown, and option- or digit-shaped values are all rejected; if no
rung yields a real non-root account the transaction refuses before touching
the checkout. The same resolver is callable directly:
`python3 -m mojo.deploy app-user --root /opt/api [--candidate NAME]`.

## Rollback and interrupted runs

The complete update runs as a transient oneshot unit with a 30-minute
activation limit. If systemd stops a timed-out transaction, it allows up to a
further 15 minutes for the TERM-triggered rollback before forcing the unit
down. This boundary is established before mutation, so a custom profile may
restart its own job engine without killing the transaction.

The shell writes a mechanical transaction under root-owned
`/var/lib/django-mojo-deploy/active`, and traps ordinary errors plus TERM, INT,
and HUP. An API rollback restores:

- the previous git commit;
- the previous exact django-mojo version and that commit's requirements;
- the nginx, cron, and systemd files that existed before the attempt;
- the restored systemd configuration, followed by `nginx -t`, a mojo-asgi
  restart, nginx reload, and an exact-200 probe of the restored API.

Before recovery starts, the updater captures one fixed phase name. Its final
diagnostic is therefore short and survives the bounded journal replay, for
example `Deployment failed during django_check; rollback completed`. The
script-owned phases are `candidate_checkout`, `dependency_install`,
`framework_install`, `candidate_activation`, `django_check`, `migration`,
`static_collection`, `configuration`, `nginx_check`, `api_restart`,
`api_probe`, `custom_preflight`, `custom_restart`, `custom_probe`, and
`publication`; an absent or unrecognized value becomes `transaction`. The
diagnostic never copies exception text or command output into deployment
status. If activation already succeeded, recovery finishes publication and
keeps the candidate live instead of rolling it back; that branch ends with the
distinct fixed result `publication completed` or `publication recovery failed`.

Recovery first writes one fixed line, `Deployment failed during <phase>;
recovering`. When the transient unit fails, the launcher replays only the
unit's own output (`_TRANSPORT=stdout`), never the sudo and PAM records its
cgroup also writes, and keeps at most nine lines: the five before the last
recovery line, that line, and the last three, which end with the fixed result.
It reads the unit's whole output rather than a fixed number of entries, so the
cause written just before recovery survives however much rollback prints. With no recovery line it keeps the last nine lines.

Custom rollback uses the profile protocol above; `code` restores the checkout
and packages and leaves activation to its external supervisor. The transaction
is removed only after a healthy candidate or healthy rollback. If SIGKILL or a
machine loss interrupts it, the next `update.sh` recovers the root-owned
transaction before recording a new previous release.

Python packages are installed into the existing environment. Rollback
reinstalls the previous declared requirements and exact framework version, but
does not promise to uninstall every transitive package introduced only by the
failed candidate. Projects that require byte-for-byte dependency rollback need
an external immutable environment strategy.

## Compatibility with the predecessor launcher

### Refreshing the running MojoSec version

After candidate installation and before API, code, or custom activation, the
updater refreshes an already-active `mojosec.service` when its loaded framework
version or current process generation cannot be proved. A healthy same-version
sensor stays running. The helper uses `systemctl try-restart --no-block`; it
never enrolls, enables, or starts an inactive sensor. A disabled-but-active
sensor can restart and remains disabled. MojoSec does not enter the application's
`touched_units` rollback list.

The helper has one 60-second monotonic restart/proof budget, with individual
queries capped at five seconds and time reserved for cancellation. It records
intent before submission, captures systemd jobs, and reconciles/cancels outstanding
jobs before another direction can run. Duplicate updater and post-deploy hooks
share the deployment/direction/target-version attempt, including failures;
they cannot submit a second restart. Later recovery can make a bounded read-only
generation check without renewing the restart budget.

Root-only `/etc/mojosec/runtime-refresh.json` records current outcome, unresolved
jobs, recent attempts, and the last eight failures. Writes fsync both the staged
file and its parent directory. The helper, saved previous activation body, and
rollback wrapper receive the same ordered durability inside the transaction.
Preparation failures also attempt durable evidence and print a diagnostic.
All observer failures are absorbed: application activation, rollback policy,
exit status, and deployment identity retain their existing authority.

After `activate` or `activate-previous` completes, a host with
`/etc/mojosec/enrollment.json` runs full MojoSec convergence from the activated
framework before firewall convergence. This reconciles package-owned units and
persistent kernel policy according to the enrollment's `observe`/`off` mode —
work that the narrow refresh cannot supply. A failure is reported as degraded
and absorbed; it does not change the application activation or rollback
outcome. Unenrolled hosts and the intermediate `rollback-candidate` path skip
this step.

Rollback invokes the retained stdlib-only helper after reinstalling the old
package and before previous activation. Publication recovery checks the retained
candidate. A rollback to a sensor without the new status fields records its
restart outcome and **loaded-version proof unavailable**, never inferred success.

The first N−1 upgrade adopts this at the start of the candidate's packaged
`post_deploy.sh --activate`. It retains the original previous activation bytes
before installing a wrapper, so downgrade still reaches refresh. There is an
unavoidable earlier interval: if the preceding updater is interrupted before
candidate activation begins, no code in this release has run and no rollback
hook can be added retroactively. `check_node --section mojosec` makes resulting
installed/loaded drift loud; recover with a rolling sensor restart or the next
successful deployment. Intentional full-script overrides remain project-owned.

Daily restarts do not prove version alignment and can conceal deployment drift.
Release verification must use the normal canary/fleet order: verify the canary's
active, fresh loaded version and kernel generation, then the next node, and check
for new exact broker missing-proof occurrences. Local tests do not complete that
production rollout evidence.

### API worker handoff

The parent running `deploy_node` sets `MOJO_DEPLOY_PARENT_STATUS=1`, records
the result after the updater returns and schedules engine retirement. If the
marker is missing, the migrating API canary makes a compatibility
`deploy_status` callback after activation and publication. The callback only
reports the result. The parent still owns retirement.

The packaged default carries `--parent-status` through `sudo`. A locator shim
launched as the application account lets the updater translate the marker
before elevation. If a custom `EDGE_DEPLOY_SCRIPT` crosses `sudo` first, pass
the flag to the updater after that boundary, for example
`["sudo", "-n", "/opt/api/aws/update.sh", "--parent-status"]`. Otherwise
`sudo` can strip the marker and trigger a second report.

With [one API runner](../edge/deploy.md#handoff-with-one-api-runner), the
parent holds a local lock through the delayed Jobman stop. This stop requires
active cron and `/usr/bin/timeout` (20 seconds, then a 3-second kill grace).
If the lease expires, fresh publication and active cron allow the original
engine to drain itself when there is no competing owner. The installed
`3_mojo_jobs` cron starts replacements.

### Checking the running worker

The first upgrade still runs inside the old engine. Installing the package
cannot change that parent's restart logic. Even a `converged` UUID and SHA
leave the worker's loaded version unconfirmed. On first adoption or an
`Edge deploy restart handoff` incident, check the node without starting
another deployment.

```bash
test -x /usr/bin/timeout || echo "Missing executable /usr/bin/timeout"
systemctl is-active crond.service cron.service
/usr/bin/python3 -E -P -m mojo.deploy.jobman --root /opt/api status
journalctl -t mojo-deploy-recycle
```

Check that one cron service is active and both job processes are running.
In a Django shell, repeat this check for each API runner in the frozen
roster. Replace the example ID with the actual runner ID.

```python
from mojo.apps.edge.services import platform_deploy
from mojo.apps.jobs.manager import get_manager

runner = "api-a-engine"
live = get_manager().get_runners_bounded("edge")
print([(r["started"], r.get("draining")) for r in live
       if r["runner_id"] == runner and r["alive"]])
proof = platform_deploy.collect_proofs([runner]).get(runner) or {}
print(proof.get("django_mojo_version"))
```

Look for a fresh, non-draining heartbeat with a start time after activation
and the requested framework version in the live reply. A missing response,
old start time or version mismatch leaves the restart unverified. Check
`diagnosis[].detail` for `phase=restart_handoff` and its `reason`, then
follow [Jobman recovery](#jobman) if needed.

## Rolling an updater release across existing fleets

Do not SSH into every node. Use the fleet's remote-execution plane (for
example, AWS Systems Manager Run Command targeted by project, environment, and
node-type tags) and move one stage fleet, then production fleets in bounded
waves.

Before each fleet moves, record its installed framework version, static
`EDGE_DEPLOY_SCRIPT`, node type, process supervisor, and
`EDGE_FRAMEWORK_VERSION` value. A held or explicitly pinned framework does not
advance on an ordinary webhook. The built-in Admin **Framework update** action
(`POST /api/account/admin/platform/framework/update`) is the preferred normal
path: it clears the pin and redeploys the last converged commit with the newest
published framework. An installation with `INFRASTRUCTURE_MODE=external` must
instead change the version through its existing IaC pipeline; the Admin action
is intentionally disabled in that mode.

Whether a one-time bootstrap is needed depends on both the installed framework
and how the configured update command enters the packaged script:

| Existing node | Upgrade path |
|---|---|
| django-mojo 1.18.1 or newer, using the packaged default or a `mojo.deploy locate` shim | Use **Framework update**. No project source change, remote command, or SSH is required. An ordinary harmless webhook is equivalent only when `EDGE_FRAMEWORK_VERSION` is unset. |
| django-mojo 1.18.0 whose update command already enters through `sudo` | Use the same normal path. The packaged default is already sudo-wrapped. |
| django-mojo 1.18.0 whose locator shim is launched directly as the application account | Use one fleet remote command to install the target framework and restart the long-lived Python processes. 1.18.1 is the first updater that can self-elevate this legacy entry path. Then use **Framework update** to prove the normal path. |
| older than 1.18.0 | Use the fleet remote command rather than depending on the predecessor updater and its removed release gates, then prove **Framework update**. |
| any project with a vendored full `aws/update.sh` or `aws/post_deploy.sh` body | Commit a shim-only conversion first. Install the target framework through the fleet remote command and invoke its packaged updater once to adopt that commit; future releases use the webhook path above. |

The bootstrap is deliberately just a package pin plus process reload. For a
standard `jobman`-managed node, run this as the fleet remote-execution account,
substituting the project account and path used by that fleet:

```bash
set -Eeuo pipefail

TARGET_VERSION=1.x.y
PROJ_PATH=/opt/api
APP_USER=ec2-user

sudo -n python3 -m pip install "django-mojo==$TARGET_VERSION"
INSTALLED_VERSION="$(python3 -m pip show django-mojo | sed -n 's/^Version:[[:space:]]*//p')"
[ "$INSTALLED_VERSION" = "$TARGET_VERSION" ]
sudo -H -u "$APP_USER" python3 -m mojo.deploy.jobman --root "$PROJ_PATH" stop
sudo -H -u "$APP_USER" python3 -m mojo.deploy.jobman --root "$PROJ_PATH" start
JOB_STATUS="$(sudo -H -u "$APP_USER" python3 -m mojo.deploy.jobman \
    --root "$PROJ_PATH" status)"
printf '%s\n' "$JOB_STATUS"
grep -Fq 'Engine running (PID ' <<< "$JOB_STATUS"
grep -Fq 'Scheduler running (PID ' <<< "$JOB_STATUS"
# API nodes only; custom profiles own their serving process.
sudo -n systemctl restart mojo-asgi.service
sudo -n systemctl is-active --quiet mojo-asgi.service
```

Do not apply the API service command to `code` or custom nodes. If a fleet uses
another supervisor instead of `jobman`, restart that existing supervisor with
the same remote-execution wave; this bootstrap does not introduce a new process
manager.

For a vendored-script project, make the prepared `origin/main` change contain
only the permanent locator shim. After installing the target framework, adopt
that commit directly with the packaged transaction:

```bash
set -Eeuo pipefail

TARGET_VERSION=1.x.y
NODE_TYPE=api  # or the fleet's explicit code/custom type
sudo -n bash "$(python3 -m mojo.deploy locate update.sh)" \
    --manual --node-type "$NODE_TYPE"
INSTALLED_VERSION="$(python3 -m pip show django-mojo | sed -n 's/^Version:[[:space:]]*//p')"
[ "$INSTALLED_VERSION" = "$TARGET_VERSION" ]
```

`--manual` deliberately does not migrate, so the adoption commit must not
contain application work that requires a migration. It also upgrades to the
newest published django-mojo, so pause framework publication for the bounded
adoption wave and require the exact post-check above; stop the wave on a
mismatch. Restart the node's existing long-lived processes after the manual
transaction, then use **Framework update** (or, with no pin, a new harmless
commit) to prove the ordinary path. From that point forward, fleet deploys
consume framework updater fixes without another bootstrap.

### Post-release smoke test

Use one disposable stage fleet before widening the rollout:

1. Deploy a harmless commit through the normal webhook.
2. Confirm the API canary alone ran migration; every API node passed
   `manage.py check`, the real `nginx -t`, restart, and an exact HTTP 200 probe.
3. Confirm custom nodes ran only their typed profile and that an explicit live
   runner ID works without requiring an `-engine` suffix.
4. Confirm the deployment unit contains no MojoSec, RPM, TLS-lineage, or
   role-policy release gate.
5. In the disposable stage project, deploy a commit with a deliberate Django
   import failure. Require the fixed `django_check; rollback completed`
   summary, the previous commit and exact framework version, and HTTP 200 from
   the restored API.
6. Restore the clean branch through the normal webhook before widening the
   release to the next fleet wave.

## Pure rendering

`python3 -m mojo.deploy render` only writes files beneath `--dest`. It does
placeholder substitution and project overlay handling; it does not inspect or
mutate live nginx, invoke an integrity sensor, or enforce a node role.

## Node diagnostics

`python3 -m mojo.deploy.check_node --node-type <type>` makes diagnostics match
the node lifecycle. Non-API types skip API-only cron, systemd, nginx,
certificate, config-plane and legacy checks; a custom type also verifies that
`aws/deploy/<type>.sh` exists and parses. The jobs check expects `edge` on API
nodes and `platform-deploy` on non-API nodes.

`--section shims` reports whether optional project scripts exist, are
executable, and pass `bash -n`. A `mojo.deploy locate` shim is the valid
permanent endpoint. These findings are advisory and are not deployment gates.

`--section profile` checks `var/profile`, the marker that selects the settings
module (#9315). Missing, empty, or not the expected profile is FAIL; an owner
other than `--app-user:--web-user` or a mode other than 640 is WARN. The
expected profile is `--expect-profile` (default `prod`), unless
`var/django.conf` sets `MOJO_REQUIRED_PROFILE`, which wins. That key is found
with a one-key grep; the rest of the conf is never read, and a value that is
not a plain profile name is reported as ignored, never printed.

### Requiring the production profile

Stage 1 writes `var/profile` = `prod` before the project's bootstrap, and the
skeleton's `ec2_deploy.sh` writes it on a box that has never served, before
`mojo-asgi` is enabled. A golden-image clone whose image lacks the marker is
repaired instead: its first-boot user data writes `prod` and then restarts
`mojo-asgi` and the job engines, which may already have started on
`settings.local`. An existing marker is never overwritten. To
make a node refuse to run without it, add `MOJO_REQUIRED_PROFILE = prod` to
the deployment's canonical `var/django.conf` (see
[Settings Profile](../helpers/settings.md#requiring-a-profile-opt-in)).

Check every node with `python3 -m mojo.deploy.check_node --section profile`
and fix any marker **before** adding the key. config-sync applies a changed
conf and restarts each node within about 60 seconds, and a node whose marker
is missing then stops: ASGI exits on each restart, the job engine fails each
cron minute, and `post_deploy` stops at `manage.py check`, before migrations.
config-sync itself never imports Django, so a refused node can still pull a
corrected conf.

## Other pre-Django node tools

The shell deployment bodies and the remaining `python3 -m mojo.deploy.*`
utilities are framework-owned and run without loading project Django settings.

### `config_sync`

`python3 -m mojo.deploy.config_sync` pulls the node's `django.conf` from S3,
validates any configured digest and typed Admin override, and installs the
result atomically at mode 0600. S3 is authoritative; the node never writes the
base configuration back.

### Admin fleet overrides

An optional `django.override.json` object may set only keys present in
`CONFIG_SYNC_OVERRIDE_ALLOWED_KEYS` and the framework's typed override
registry. Its digest is required. Invalid or concurrent updates leave the last
working `django.conf` untouched. The Admin publisher is separately bounded by
`ADMIN_FLEET_CONFIG_ALLOWED_KEYS`; the effective writable set is the
intersection of both allowlists and framework support. The operator's
`fleet sync` and `fleet nodes status` expect this block on every node; see
`sync` under `fleet` below.

Applications register their typed settings in importable, Django-independent
schema modules. Set `CONFIG_SYNC_SCHEMA_MODULES` in each node's trusted
`bootstrap.conf` to the comma-separated module names; configure the same modules
in the Admin application. Module names never come from REST or S3. Deploy schema
support to every node before publishing a new key. The independent bootstrap
allowlist still limits what an application registration may override.

Config-sync installs `django.conf` with mode `0640` before atomic replacement;
subsequent node-setup ownership sweeps preserve that mode. Its non-secret receipt
retains `0644`; ordinary mutable files retain the usual node-setup policy.

Config-sync writes a non-secret atomic receipt beside its target:
`/opt/api/var/django.conf.fleet-config.json`. It records the target and installed
revisions, installed digest, installation time, restart request, and a fixed
failure code and an informational copy of the request-service role. `restart_requested` means
job retirement and any request-service restart were requested; it does not
prove replacements started. An unsuccessful restart is retried on the next
sync even when the installed bytes already match. Successful requests are not
repeated merely because another timer fires. A first receipt for matching bytes
requests one restart to establish fresh process evidence.

The standard managed `node_setup` command installs a validated, atomic sudoers
rule for the deployed jobs account. It permits exactly
`/usr/bin/systemctl --no-block start config-sync.service`. The asynchronous
Fleet Configuration action calls this fixed operation; REST cannot choose a
command, unit, filename, or executable. Each trigger also requires a signed,
five-minute Apply authorization binding the operation, actor, revision, and
expected node list; generic job execution does not authorize publication or
activation. Custom node-setup destination paths do
not install a host sudo grant. Existing nodes need the updated node setup before
**Apply now** works; their timers continue to operate independently.

For request-serving nodes, fleet health additionally checks the standard API
unit and its Unix socket,
`/opt/api/var/asgi.sock`. The jobs account must have access to that socket and
its parent directories. The shipped unit creates it as the web account/group
(default `www:www`) with `UMask=007`; account group enrollment is deployment-owned.
If needed, enroll the deployed jobs account (normally `ec2-user`) in the socket's
web group and restart the jobs engine so its supplementary groups refresh. An
inaccessible socket reports `proof_socket_permission_denied`, never success.

The probe sends a short-lived signed challenge directly over the local socket,
using the configured `BASE_URL` host and `MOJO_PREFIX` API path. For HTTPS it
supplies the original scheme through the shipped ASGI unit's trusted proxy
header; a configured Django `SECURE_PROXY_SSL_HEADER` is also honored. Custom
ASGI/proxy setups must preserve this local HTTPS scheme handling and expose the
same route. HTTP rejection reports `proof_http_rejected`; no redirect or remote
network destination is followed. The endpoint returns only revision/process/node
metadata and dependency health, not configuration values.

A node is healthy only when its bounded, no-follow configuration digest matches
the receipt and both supervised job processes prove the installed revision.
Config activation preflights the root-controlled `/etc/cron.d/3_mojo_jobs`
with its exact every-minute Jobman command, active cron service, and launch
permissions as the declared jobs account. It sends only SIGTERM to verified
foreground engine/scheduler processes. The existing cron starts replacements
after old processes exit; this path never force-kills active jobs. Deploy this
framework release and restart existing job processes through the normal release
workflow before using configuration activation; already-running older engines
do not acquire new drain behavior merely because the package changed on disk. Ordinary
operator/deploy `jobman stop` retains its existing TERM/KILL policy.

Each daemon publishes non-secret, per-PID proof under
`/opt/api/var/job_processes/`: startup-loaded revision, kernel start ticks,
readiness/draining and observation times. The jobs account must be able to
write that directory. Reports require exactly one live foreground process per
component, matching PID/start identity, proof no older than 15 seconds, and
kernel process birth after installation (not just proof-file creation time).
Engine proof refreshes on heartbeat (default five
seconds); configure an interval below 15 seconds. Scheduler proof refreshes on
its loop. Unreadable/stale proof, duplicate processes or missing supervisor
remain unconfirmed. Custom supervisors, daemon-mode jobs and custom roots are
not certified by this fixed standard-node workflow. Custom
`CONFIG_SYNC_SERVICE` units retain their existing activation behavior; config-sync
clears standard role evidence rather than claiming health for a custom service.

Request-serving nodes additionally need systemd startup after installation
and a serving-process response to a signed challenge with the target revision and database/Redis
health. Worker-only nodes skip only those API checks, based on config-sync's
explicit disabled role in root-controlled `/etc/mojo/fleet-config-role.json`,
bound to the installed revision, digest and root-recorded installation time. The app-writable progress receipt
cannot exempt a node from API checks; absent/unknown authority fails closed. Their jobs
processes and database/Redis must still pass. Content-only nodes without jobs
remain unsupported. The supported config file size is at most 4 MiB.

Long-running work retains its visibility lease throughout drain. It may exceed
the Apply observation timeout; that never authorizes forced termination. Once
it finishes, cron replacement and later observations can establish convergence.
`CONFIG_SYNC_RESTART=false` installs without requesting retirement. Successful
restart requests are not repeated on every timer tick; a failed request is
retried, and a new publication intentionally starts another activation.

### `fleet` — operate the fleet from an operator's machine

`python3 -m mojo.deploy.fleet` is the operator-side complement of `check_setup`
(audits the account) and `check_node` (audits a node): it **operates**. One
command each for the things an incident needs — edit the canonical `django.conf`
in S3 without re-rendering it, roll the change out one node at a time behind a
health gate, and read node/database health.

```bash
python3 -m mojo.deploy.fleet config keys --env prod            # keys, no values
python3 -m mojo.deploy.fleet config get DATABASES.default --env prod   # secrets redacted
python3 -m mojo.deploy.fleet config set DATABASES.default.CONN_MAX_AGE=0 \
                                        DATABASES.readonly.CONN_MAX_AGE=0 --env prod
python3 -m mojo.deploy.fleet config versions --env prod
python3 -m mojo.deploy.fleet config rollback --version-id <id> --env prod
python3 -m mojo.deploy.fleet sync --env prod                   # rolling, health-gated
python3 -m mojo.deploy.fleet nodes status --env prod
python3 -m mojo.deploy.fleet db connections --env prod --minutes 60
python3 -m mojo.deploy.fleet db instance --env prod
python3 -m mojo.deploy.fleet errors --env prod --since 30m
```

Project wiring is two files. `aws/fleet.json` (committed, non-secret) names each
environment: `region`, `config_bucket`, `config_key`, `config_kms_key_arn`,
`bucket_owner`, `nodes` (ssh aliases, in rollout order), `app_root`, `api_host`,
optional `db_instance` and service/log overrides. `var/django.conf` (never
committed) may carry `AWS_KEY`/`AWS_SECRET`; when both are present they are the
credential — only a super-admin's checkout has them — otherwise `--profile` or
the ambient boto3 chain applies. Credential values are never printed. A project
usually adds a `bin/fleet` shim that bootstraps its venv and passes `--project`.

Mutating commands are exactly `config set`, `config unset`, `config rollback` and `sync`;
everything else is read-only and safe mid-incident.

`config set` is surgical: download, verify the body against its sha256
metadata, change only the named dotted paths, re-render only those top-level
lines (`KEY = repr(value)` — the renderer's own format), prove every other key
is byte-identical, print a redacted diff, keep a mode-0600 rollback copy under
`var/fleet/<env>/`, publish with the sha256 metadata `config_sync` requires.
New top-level keys require `--add`; without it, unknown keys are refused with
a hint to use the flag. Nested paths must still exist, even with `--add`.
It refuses a body that fails its own integrity metadata, and `--dry-run` does
everything but the put. It never re-renders the whole file
from the project's template: a live object may be older than the renderer, and
an incident is not the time to ship that drift.

For example, add Sign in with Apple settings in one command (the outer shell
quotes preserve the inner Python string quotes):

```bash
python3 -m mojo.deploy.fleet config set --env prod --add --dry-run \
  "APPLE_CLIENT_ID='com.example.web'" "APPLE_TEAM_ID='TEAM123456'" \
  "APPLE_KEY_ID='KEY1234567'" APPLE_PRIVATE_KEY=@/secure/AuthKey.p8
# Review the redacted diff, then repeat without --dry-run to publish.
python3 -m mojo.deploy.fleet sync --env prod
```

`KEY=@path` reads a UTF-8 file as the complete string value, preserving newlines,
CRLF, trailing whitespace and the final newline. Relative paths resolve from
the operator's current directory. The value is stored as a single `repr()`
literal line; the settings loader decodes its escapes when the node restarts.
This works for existing settings too. To store a literal string beginning
with `@`, quote it as a Python literal: `"LABEL='@literal'"`.

New keys are appended and shown as `+ KEY = value`; secret-looking keys are
redacted. Existing lines, including comments and blank lines, remain untouched
except those explicitly edited. An unterminated last line receives a newline
separator before additions.

To undo an addition without rolling back other changes, use
`python3 -m mojo.deploy.fleet config unset APPLE_PRIVATE_KEY --env prod`.
It accepts one or more existing top-level keys, marks removals with `-`, and
uses the same redaction, rollback copy, integrity checks, sha256 metadata and
`--dry-run` behavior as `config set`. Dotted paths and unknown keys are refused.
Both commands publish to S3; nodes load the change on their next config-sync
tick, or use `sync` for the usual health-gated rollout.

`sync` never lets two nodes restart together. It holds every node's
`config-sync.timer`, then per node forces one `config-sync.service` run, checks
that it exited 0 and that the node's file carries the expected sha, and gates
on the ASGI app: the unit is active, no job is queued for it, its main process
started at or after the conf file on disk was written, and the loopback health
path answers 200. Both ages are read on the node's clock. A node already
running the current conf passes at once (`running the current config … no
restart needed`); otherwise the tool waits `--settle` seconds for the jittered
restart and polls until the gate passes or `--timeout` runs out. It then
restores that node's timer and only then moves on; a restore that fails stops the
roll with that node still held (`cannot restore config-sync.timer`). A failed gate stops the
roll with the remaining timers still held and names the cause: the sync
service's exit code (`see journalctl -u config-sync.service`), `app started
before the conf on disk` (`CONFIG_SYNC_RESTART` off, or an earlier restart
failed — restart the ASGI unit by hand), the unit not active, a restart still
pending, `health <code>`, or an unreadable start time or job queue, neither
of which is ever treated as fresh. (The framework's hostname jitter is not a rollout strategy: two
hostnames can hash 2 seconds apart — WMWX's did.)

`sync` is for request-serving nodes whose `CONFIG_SYNC_RESTART` is on, and the
environment's `asgi_service` must be the unit the node's `CONFIG_SYNC_SERVICE`
restarts. Worker-only nodes have no ASGI app to gate on and fail the gate.

The expected sha is that of the file the node should hold. Without published
Admin fleet overrides that is the canonical object. When the override object
exists (`config_override_name` in the fleet.json environment, default
`django.override.json`, beside `config_key`), a node writes the canonical
object followed by a managed block, and the tool composes the same file with
the node's own `config_override.compose`: a blank line,
`# django-mojo managed fleet overrides`, one `KEY = <value>` line per override
setting in sorted order, and `MOJO_FLEET_CONFIG_REVISION = '<revision>'`. Those
lines are the only node-added lines; every byte is compared. `nodes status`
reports `in sync`, `DRIFT vs S3 (fleet overrides not applied)` when the node
holds only the canonical object, or `DRIFT vs S3`, and `sync` stops with the
matching message.

On a fleet with an override object, every node must delegate its keys
(`CONFIG_SYNC_OVERRIDE_ALLOWED_KEYS`), or `sync` stops at that node. The
operator needs `s3:GetObject` on the override object, `s3:ListBucket` on its
prefix (without it S3 answers 403 for a missing object) and decrypt on its KMS
key. An override without sha256 metadata, with a body that does not match it,
over the size limit, or unreadable, makes `sync` refuse before touching any
node; `nodes status` warns and skips the drift check. Set
`"config_override_name": null` to compare against the canonical object alone.

When a roll stops, the closing warning asks each held node for its timer's
live state: `still held` (restore it by hand once the fleet is verified),
`running again` (usually a deploy: `post_deploy.sh` and `node_setup` run
`enable --now` on every timer), or `state unknown` (the query failed, timed out
or printed nothing — an ssh error is never read as a timer state). For the
still-held and unknown nodes it prints a loop to paste once the fleet is
verified: `for n in <nodes>; do ssh "$n" sudo systemctl start config-sync.timer; done`.

### `check_setup`

`python3 -m mojo.deploy.check_setup` is a read-only AWS account audit. It runs
without Django and reports findings without modifying account resources. It is
distinct from the Django-aware `aws-check` convergence tool.

### `certbot_sync`

`python3 -m mojo.deploy.certbot_sync` shares one Let's Encrypt lineage through
S3. The elected primary renews and publishes the complete lineage; replicas
verify matching certificate/key material before an atomic local install and
nginx reload.

### `check_node`

`python3 -m mojo.deploy.check_node` audits one node. Pass the same type as the
node's static setting, for example `--node-type sites`. Its project-script and
profile checks are advisory diagnostics, including under `--require-shims`;
deployment itself does not call this tool.

**`--section system_logs`** checks the node's disk and log rotation, on every
node type. It only reads: `logrotate -d` is a dry run, and nothing is rotated,
deleted or restarted. Run it as root (`sudo python3 -E -P -m
mojo.deploy.check_node --section system_logs`) so the dry run and the
`/var/log/messages*` total can read root-only files.

| Finding | PASS | WARN | FAIL |
|---|---|---|---|
| root filesystem (`df -P /`) | under 75% used | 75-84% | 85% or more (the health monitor's `HEALTH_DISK_CRIT` default) |
| logrotate health | clean dry run, service not failed | the dry run or the service state could not be read (timeout, ssh, sudo): unverified | `logrotate -d /etc/logrotate.conf` prints any `error:` line (`duplicate log entry`, a bad directive), or `logrotate.service` is failed |
| messages archive size | `/var/log/messages*` totals 2 GiB or less (none at all is 0) | more than 2 GiB, or `du` failed (permission, timeout): unverified | |

**`--section os_tools`** reports, read-only, whether Amazon Linux 2023's own
tools still work: `cloud-init --version`, `dnf --version`, failed `cloud-*`
units, callers that name `/usr/bin/dnf` directly, and the last
`mojo.deploy.os_python` outcome. It never FAILs and never repairs. When
cloud-init fails because `/usr/bin/python3` is the app's 3.12 while its package
lives under 3.9, the finding names both versions and the fix. Other systems get
one INFO.

#### OS Python repair (`mojo.deploy.os_python`)

The deploy plane points `/usr/bin/python3` at 3.12. AL2023's cloud-init,
cloud-id, dnf and the `aws` tool are packaged for the system's Python 3.9, so
their `/usr/bin/python3` shebangs break them, and a package update restores a
hand-edited shebang. This tool shadows them instead:

```bash
sudo /usr/bin/python3 -E -P -s -m mojo.deploy.os_python check    # exit 2 if a repair is needed
sudo /usr/bin/python3 -E -P -s -m mojo.deploy.os_python repair   # [--json] [--no-reload]
sudo /usr/bin/python3 -E -P -s -m mojo.deploy.os_python undo
```

`-s` keeps root's user site-packages out, so the framework that runs is the
one the system Python has installed; the deploy plane's own calls (stage 1,
`post_deploy.sh`, `provision configure`) all use these exact flags.

`repair` writes only the three `10-python39.conf` drop-ins for
`cloud-init`/`cloud-config`/`cloud-final` and wrappers in `/usr/local/bin` for
`cloud-init`, `cloud-id`, `dnf` and (with awscli-2) `aws`, each running the
vendor script under `/usr/bin/python3.9`. The cloud-init files are
byte-identical to Maestro's `aws/pin_cloud_init.sh` (#4076). It never edits a
package-owned file, runs `alternatives`, installs packages, starts a cloud-init
stage or reboots. It reads the node's identity from `/etc/os-release`
(following the standard link to `/usr/lib/os-release`, never out of the
root) or else `/usr/lib/os-release`; another OS is `not_applicable`, and an
unreadable identity is `unknown` (exit 3). It acts only on the exact known
mismatch (AL2023, python3 3.11
or newer, python3.9 present, the package importing under 3.9, and a
`/usr/bin/python3` shebang or the known import error). Anything else is
`unknown` and nothing is written. A known problem it cannot fix safely (a
changed vendor `ExecStart=`, the package missing under 3.9) is `refused`, also
with nothing written. A destination holding anything but its exact bytes is
never overwritten: that tool is `refused` and the others proceed. Each
destination is checked again right before it is written, and a new file is
created only if nothing is there, so a file another writer drops in meanwhile
is left alone. A file holding the exact bytes with the wrong mode has its mode
fixed only if no other name is hard-linked to it; otherwise that tool is
`refused`. A second run changes nothing. systemd is reloaded only when a
drop-in changed, or when an earlier run's unit check is still deferred; a
failed `daemon-reload` or `reset-failed` is `failed`. With `--no-reload` only
the read-only `systemctl cat` and `list-units` run, and the result's
`deferred` says the unit check waits for the next `daemon-reload`. The record
keeps `deferred` set, through further `--no-reload` runs, failures and
`unknown` outcomes, until a run completes both the reload and the reset. An
old record that cannot be fully read or parsed counts as deferred, so the next
run reloads and resets (harmless when nothing was pending).
`undo` removes only files that still hold exactly what `repair` wrote, and
only the file it checked: it moves the name aside and deletes it only if it is
the same file and, read again after the move, still holds exactly those bytes.
A file swapped in or edited in place meanwhile is put back (never over a newer
one), and that tool is `failed` (`changed_during_undo`). If the check after
the move cannot complete (a read error), the file is put back the same way and
the tool is `failed` (`undo_check_failed`); nothing moved aside is deleted.
A verified file that cannot be moved or deleted is put back too, and its tool
is `failed` (`remove_failed`). Either way `undo` carries on with every other
destination and exits 1.
When a file cannot be put back, it stays in its own directory under a private
name starting `.os-python-undo-`, which `problems` and the record's
`kept_aside` name. Any such name makes later `undo` runs `failed`
(`stranded_from_earlier_undo`, exit 1) and is never deleted or renamed: the
operator restores it (move it back to the name in its middle) or removes it.
If a destination directory cannot be listed for such names (any error but
"does not exist"), every tool with a destination there is `failed`
(`stranded_scan_failed`, exit 1) and none of its files is touched; `undo`
carries on with the tools in other directories.
A drop-in left absent this way still gets `daemon-reload` and `reset-failed`,
or `deferred` under `--no-reload`. A directory, symlink
or other non-regular file at a destination is kept, and `undo` carries on
with the other destinations. Like `repair`, `undo` keeps a deferred unit check
until both `daemon-reload` and `reset-failed` succeed. On a
host where Maestro's `pin_cloud_init.sh` wrote the cloud-init files, `undo`
removes those too, because the bytes are identical. Each `repair` and `undo`
records its outcome in `/var/lib/mojo/os_python.json`: only the action,
outcome, exit, each tool's status and a fixed reason code, the paths changed
and the time, never probe output. An unreadable OS identity (`unknown`) is
recorded too, with no target file written; `not_applicable` writes nothing.
The record keeps the records it replaces in `history` (same fields, newest
first, at most 10), so an outcome not yet reported survives the next run; if
the old record could not be fully read or was not a JSON object, it is dropped
and the new one says `history_dropped: true`, a marker that stays on that
entry in later records' `history`. Each path list in the record (`written`, `removed`, `kept_aside`) keeps
at most 20 paths; a longer list also records `<list>_more` (how many were cut)
and `<list>_sha256` (the SHA-256 of the full list, one path per line, in
order), so a record moves into `history` unchanged. The `--json` result and
its `problems` still name every path. The record stays under 60 KiB, below the
repair tool's own 64 KiB read limit, so any reader can read it whole: when it
would not fit, the oldest history entries are dropped, counted in
`history_truncated`. An old record that cannot be read (including a read
error) or parsed counts as a deferred unit check. The record must be a regular, root-owned,
single-link file with no group or other write, and the lock a single-link,
root-only file; anything else refuses `repair` or `undo` before the first
change.

Exit 3 from `repair` can come with other tools `repaired`: a foreign
destination refuses only its own tool. Callers must read `items` (and
`written`), not just the exit code; every `repair` result past preflight
carries `written`, and every `undo` result carries `removed`. If a write, a
removal, the systemd reload or the record fails after the first change, the
outcome is `failed` (exit 1) and `written` or `removed` lists what changed;
systemd is still reloaded if a drop-in changed (not with `--no-reload`). A
tool whose files were only partly written when a foreign file appeared is
`failed` too.

| Exit | Outcome |
|---|---|
| 0 | `ok`, `repaired`, `undone`, `not_applicable` |
| 2 | `mismatch` (check only) |
| 3 | `refused`, `unknown` |
| 1 | `failed`: something changed, but a write, removal, reload or the record failed, or cloud-init, the unit or dnf still does not verify |

It runs by itself (#14765), always warn-only: in stage 1 on first boot (with
`--no-reload`, see [provision.md](provision.md)), and as root at the start of
every `post_deploy.sh --activate`, after its argument checks — never on
`--rollback-candidate` or `--activate-previous`. Projects on the locator shim
get the deploy-time run with their next framework update; a vendored full
`post_deploy.sh` copy does not, and check_node's `shims` section reports it.

Every WARN and FAIL names its remedy. A duplicate entry usually means
`/etc/logrotate.d/nginx` globs `/var/log/nginx/*.log` and so also claims
MojoSec's `mojosec.json.log`: make its first line name nginx's own logs,
`/var/log/nginx/access.log /var/log/nginx/error.log`. A large messages total
usually means audit records reach rsyslog: add the rsyslog drop
(`if $programname == 'audit' then stop`) and compress rotated messages. The
framework does not manage rsyslog, logrotate compression or journald size;
those stay host configuration.

### `jobman`

`python3 -m mojo.deploy.jobman` starts, stops, and reports the foreground job
engine and scheduler. Cron is the normal start authority, not merely a
backstop. The scheduler it starts also ticks the project's `@schedule`
functions every minute (`JOBS_SCHEDULER_CRON_TICK`), so every node needs its
scheduler running even when the leadership lock is held elsewhere. Before an API deployment can commit, `jobman repair` runs as root,
hands only Jobman's own files to the exact installed cron account, and runs a
no-spawn `jobman preflight` through the same fixed system Python and installed
module used by cron, as that account.
Together with the active cron service check, this catches the deployment
failures that would strand the node: a missing module, stale root ownership, an
unwritable pid/log surface, or a missing runner.

A successful API deployment normally schedules a bounded root stop of both
components. The [parent](#api-worker-handoff) allows time for the invoking
job to return. The detached stop uses fixed safe-path system Python, reports
its outcome under the `mojo-deploy-recycle` journal tag and exits nonzero
if any process survives. It selects stop targets from the expected Jobman
command scan, never from the application-writable pidfile alone. Because this
handoff runs after the node result is recorded, its failure is an operational
alarm; it does not roll back the activated release. The next every-minute cron
tick starts the replacements. The deploy process must not start them directly:
a process started from the deploy's shell would give every broker sudo that
session's Audit session, and the sensor would raise each one as an
`auth.sudo_command` instead of recording it as expected automation.

The cron entry calls `/usr/bin/python3 -E -P -m mojo.deploy.jobman` directly
and keeps its bash parent alive until Jobman returns. This avoids the project's
portable `env → bash → Python` wrapper chain. The project `bin/jobman` shim
remains available for interactive commands.

`start` runs `bin/jobs.py` through jobman's absolute current Python executable,
not through the project's `/usr/bin/env` shebang, which pins the child to the
already-selected environment. Jobman refuses to spawn if its interpreter is
not an absolute executable path.

**A root `start` demotes itself.** Invoked as root, `jobman start` resolves
the application account (same ladder as the update transaction: cron entry →
`APP_USER` → checkout owner, never `SUDO_USER`), repairs the ownership of its
own pid/log files, and re-execs through `sudo -H -u` as that account — so the
engine and scheduler never run as root no matter who started them. If no
non-root account resolves it refuses loudly; cron can retry only after that
account resolution is repaired. `stop`, `repair`, and `status` never demote;
`preflight` must run as the installed cron account. `repair` is a root-only
deployment gate, and a root `stop` must be able to kill a root-owned engine.
`stop` returns nonzero when a process survives its bounded TERM/KILL wait, so
the detached journal result cannot report a false success.

On a node whose job processes or Jobman files ended up root-owned, a normal API
deployment now repairs the files, verifies cron and the application account's
launch permissions, and uses its bounded root stop to retire the processes
automatically. For operator recovery, run
`sudo /usr/bin/python3 -E -P -m mojo.deploy.jobman repair --root /opt/api`, run
`/usr/bin/python3 -E -P -m mojo.deploy.jobman --root /opt/api preflight` as the
installed cron account, then run the same safe-path module command with
`stop --root /opt/api`. The following cron tick
starts the replacements. Use
`journalctl -t mojo-deploy-recycle` to inspect automated deploy handoffs; manual
recovery commands report directly and do not write that tag.

### `node_setup`

`python3 -m mojo.deploy.node_setup` converges the framework's systemd, cron,
and project-directory setup outside Django. It is a provisioning/operator tool,
not a release acceptance gate.

### MojoSec

`python3 -m mojo.deploy.mojosec` operates the independent observe-only sensor.
Its health and drift findings are deliberately outside the update transaction:
they can alert operators but cannot refuse or roll back an application deploy.
