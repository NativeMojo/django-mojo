"""
edge background job handlers.

`install_generation` is published as a BROADCAST on the `edge` channel, so
every runner in the fleet converges its own node. That is the whole point:
nothing pushes to nodes, and a node that was down catches up on its next
convergence sweep (see cronjobs.py) without anyone maintaining an inventory.

An install is idempotent — a node already on the published generation does
nothing — so a duplicate broadcast, an overlapping cron sweep and a manual
trigger all cost one comparison. The one exception is a node with an
unfetchable release (`installed.json`'s `www_pending`): it re-installs the same
generation every sweep, on purpose, because retrying the fetch is the only
thing that heals it.
"""

from mojo.helpers import logit
from mojo.apps.edge.services import acme_hub_deploy


def install_generation(job):
    """Converge this node onto the desired state for a pool.

    A failure raises: the Certificate/Vhost rows are already the durable truth,
    and the raise is what makes a node that could not converge visible in the
    jobs surface as well as in the incident it already reported.
    """
    from mojo.apps.edge import cronjobs
    from mojo.apps.edge.services import installer

    payload = job.payload or {}
    result = installer.install_pools(
        cronjobs.converge_pools(), force=bool(payload.get("force")))

    if not result.changed:
        return f"completed:unchanged={result.generation}"
    return (f"completed:generation={result.generation},"
            f"excluded={len(result.excluded or [])},"
            f"www_pending={len(result.www_pending or {})}")


def _converge_pools(pools, source):
    """Install every pool, isolating failures — one pool's failure must not
    stop convergence for the others; the install already reported its own
    incident."""
    from mojo.apps.edge.services import installer

    converged = []
    try:
        result = installer.install_pools(pools)
        if result.changed:
            converged = list(pools)
    except Exception as err:
        from mojo.apps.account.services.setup_safety import failure_metadata
        failure = failure_metadata(err, "edge.install")
        logit.error(
            f"edge: {source} combined convergence failed "
            f"(action={failure['action']}, error={failure['exception_class']})")
    return f"completed:converged={','.join(converged) if converged else 'none'}"


def converge(job):
    """Cron entry point — the same install, on a timer.

    Separate from `install_generation` only so the jobs surface distinguishes
    'something changed and we were told' from 'the periodic sweep'. A node that
    missed a broadcast, booted from an AMI, or had its runner stopped converges
    here.
    """
    pools = (job.payload or {}).get("pools") or ["default"]
    return _converge_pools(pools, "sweep")


def on_engine_start(engine):
    """Reconcile this node because it started, not because it was told to.

    Job-engine startup hook (maestro #1772). Fan-out resolves the runner
    roster at publish time, so a broadcast sent while this node's engine was
    restarting — which every deploy causes — quietly skips it. Rather than
    catching pushes better, the node re-derives its own desired state on
    boot: deliberately local, publishes nothing.

    Runs on the engine's worker pool; a failure here is logged by the engine
    and never prevents startup — the ten-minute sweep is still behind it.
    """
    from mojo.apps.edge import cronjobs
    from mojo.apps.edge.services import platform_deploy, webapp_auth_routes

    platform_deploy.finalize_post_restart(
        engine_started_at=getattr(engine, "start_time", None))
    platform_deploy.record_rollback_outcomes()

    if not cronjobs.converge_enabled():
        return "disabled"
    # This node installs the repaired desired state immediately below. Every
    # other node also runs this startup hook after a platform deployment, and
    # the periodic sweep remains the crash backstop. Suppress the model-layer
    # broadcast here so startup retains its local, publish-nothing contract.
    auth_result = webapp_auth_routes.reconcile_all(publisher=lambda pool: None)
    logit.info(
        "edge: hosted-auth startup reconciliation "
        f"checked={auth_result['checked']} repaired={auth_result['repaired']} "
        f"failed={len(auth_result['failed'])}")
    logit.info(f"edge: startup convergence on {engine.runner_id}")
    return _converge_pools(cronjobs.converge_pools(), "startup")


# ----------------------------------------------------------------------
# WebApp release deploys
# ----------------------------------------------------------------------

def webapp_deploy_node(job):
    """Install and prove one WebApp deployment on this targeted runner."""
    from mojo.apps.edge.services import webapp_deploy

    return webapp_deploy.install_node(job)


def webapp_deploy_orchestrate(job):
    """Wait for active runners and restore prior state on partial failure."""
    from mojo.apps.edge.services import webapp_deploy

    deployment_id = (job.payload or {}).get("deployment")
    return webapp_deploy.orchestrate(deployment_id)


def webapp_onboarding_advance(job):
    """Advance one leased onboarding operation from durable intent."""
    from mojo.apps.edge.services import webapp_onboarding

    operation_id = (job.payload or {}).get("operation")
    return webapp_onboarding.advance(operation_id, owner=job.pk)


# ----------------------------------------------------------------------
# fleet code deploy (maestro item #1458)
# ----------------------------------------------------------------------
#
# Project-owned update scripts return after nginx and the candidate API pass.
# The parent records the result, lets its job finish normally, then detaches an
# engine recycle. The orchestrator still uses a canary and updates itself last;
# deploy jobs remain non-retrying because repeating a host transaction is not a
# safe generic job retry.

# Seconds between polls while the canary proves the release, and while each
# later API node comes back.
# A module constant so tests can shrink it.
DEPLOY_POLL_INTERVAL = 3.0

# How far past deploy.SCRIPT_TIMEOUT a started node job may still be settling:
# deploy._run's own rollback grace, plus room for clock skew between servers.
RESTART_MARGIN = 120

# A server's engine is stopped about two seconds after its node job ends, and
# killed two seconds later (_recycle_command). This covers that window.
ENGINE_RECYCLE_WINDOW = 15
OPEN_JOB_STATES = ("pending", "running")


@acme_hub_deploy.guarded
def _publish_deploy_node(runner_id, sha, framework, migrate, deployment_id,
                         api_cohort=True, capacity_operation=None):
    from mojo.apps import jobs
    from mojo.apps.edge.services import deploy
    from mojo.apps.edge.services import platform_deploy

    acme_hub_deploy.check_dispatch(
        deployment_id, sha, framework, runner_id, migrate, api_cohort,
        capacity_operation=capacity_operation)
    try:
        job_id = jobs.publish(
            func=deploy.DEPLOY_NODE_JOB,
            # `runner` names the ONE node this row was published for. The
            # channel already says it, but a channel is routing — it is what
            # the engine claimed from, and `runner_id` is then overwritten by
            # whichever engine did the claiming. The payload is the published
            # intent and nothing rewrites it, so it is what
            # platform_deploy.close_handoff_job matches on to close its own
            # row and never a fleet peer's.
            payload=dict(
                sha=sha, framework=framework, migrate=bool(migrate),
                deployment=str(deployment_id), runner=str(runner_id),
                api_cohort=bool(api_cohort), capacity_operation=capacity_operation),
            channel=runner_id,
            max_retries=0,
            expires_in=deploy.canary_timeout())
    except Exception:
        platform_deploy.evidence(
            deployment_id, runner_id, "publish_failed",
            detail={"migrate": bool(migrate)})
        raise
    platform_deploy.evidence(
        deployment_id, runner_id, "dispatched",
        detail={"migrate": bool(migrate), "job": str(job_id)})
    return job_id


@acme_hub_deploy.guarded
def deploy_orchestrate(job):
    """Drive one fleet deploy: canary first, then the other API nodes one at a
    time, then the other node types together, self last (D4).

    The target snapshot taken at the top is the deploy — decisions never
    re-read it. A webhook overwriting the target mid-deploy is picked up by
    the chain check at the terminal, which is what makes "converge on the
    newest commit, once" true instead of aspirational. Before every dispatch
    the target is checked too, so a replaced release tells nobody else.
    """
    import time as _time

    from mojo.apps import jobs
    from mojo.apps.edge.services import deploy
    from mojo.apps.edge.services import platform_deploy

    payload = job.payload or {}
    deployment_id = platform_deploy.deployment_id(payload.get("deployment"))
    record = platform_deploy.get(deployment_id)
    if record is None or not deploy.is_valid_sha(record.sha):
        logit.warn("edge deploy: orchestrate fired with no usable target")
        return "no_target"
    sha = record.sha
    if record.status != "requested":
        # Another copy of this job already began the release, or it has ended.
        # Judged before the target and the lease are read: from here on, even
        # a failure would clear the lease of the copy that is driving.
        logit.info(
            f"edge deploy {sha}: already {record.status}, not started again")
        return f"not_started:{sha}"
    me = job.runner_id or deploy.local_runner_id()
    runners = list(record.frozen_roster or [])
    raw_api = (record.detail or {}).get("api_roster")
    api_runners = list(raw_api) if isinstance(raw_api, list) else list(runners)
    api_runners = [runner for runner in api_runners if runner in set(runners)]

    target = deploy.get_target()
    status = deploy.get_status()
    # A successor is judged first, from whichever key still exists: one key
    # can be gone (this deploy's lease expired after a newer target was
    # recorded, or the newer deploy holds the lease and the target expired)
    # and the other still names the deploy that took over.
    target_moved = bool(target) and target.get("deployment") != deployment_id
    lease_taken = bool(status) and status.get("deployment") != deployment_id
    if target_moved or lease_taken:
        if not platform_deploy.transition(
                deployment_id, "superseded", {"reason": "target_moved_before_start"},
                expected=["requested"]):
            return _not_started(sha)
        if target_moved:
            return _deploy_terminal(
                sha, me, framework=None, released=False,
                deployment_id=deployment_id)
        return "superseded"
    if not target or not status:
        # Nothing took the plane — the coordination keys simply expired (or
        # Redis was flushed) while this job waited for a worker. Calling that
        # "superseded" hides a stall behind a word that means a newer deploy
        # exists; say what happened and let the operator retry.
        diagnosis, report = _lease_expired(sha, waiting_on=None)
        return _deploy_terminal(
            sha, me, framework=None, released=False,
            deployment_id=deployment_id, reason="lease_expired_before_start",
            diagnosis=diagnosis, report=report, unstarted=True)
    # The lease was armed when the push arrived; every second this job spent
    # queued has already been taken off it. Start the canary window fresh.
    if not deploy.touch_unstarted(deployment_id):
        return _not_started(sha)

    if not runners:
        return _deploy_terminal(
            sha, me, framework=None, released=False,
            deployment_id=deployment_id, unstarted=True,
            report=(f"deploy {sha}: frozen edge runner roster was empty",
                    "Edge deploy has no proven runner roster"))

    if not api_runners:
        return _deploy_terminal(
            sha, me, framework=None, released=False,
            deployment_id=deployment_id, unstarted=True,
            report=(f"deploy {sha}: frozen deployment roster has no API runner",
                    "Edge deploy has no API migration canary"))

    # Before the framework is resolved and the row leaves `requested`: nothing
    # about this release has started while it waits. Asked even with one API
    # server on the roster: another may be missing because it is restarting.
    outcome, why = _await_earlier_restarts(
        deployment_id, sha, me, api_runners, payload)
    if outcome == HANDED_OVER:
        return f"handed_over:{sha}"
    if outcome != LEASE_HELD:
        return _stop_rollout(
            sha, me, None, deployment_id, outcome, why,
            stage="before_start", not_told=runners, unstarted=True)

    try:
        framework = deploy.resolve_framework_version()
    except deploy.FrameworkPinError as err:
        # The operator's own hold is unusable. This is NOT a provider failure
        # and must not read like one: the cure is a settings change, not a
        # retry, so the incident names the setting and says which way it is
        # broken. The stored value never travels — it is operator-written data
        # on an operator-facing surface.
        message = (
            f"deploy {sha}: EDGE_FRAMEWORK_VERSION is set to 'hold' but this "
            "fleet has no converged deployment to hold at"
            if getattr(err, "reason", "") == "hold_without_converged" else
            f"deploy {sha}: EDGE_FRAMEWORK_VERSION is not a usable version "
            "— refusing to deploy")
        return _deploy_terminal(
            sha, me, framework=None, released=False,
            deployment_id=deployment_id, unstarted=True,
            report=(message, "Edge deploy framework pin is unusable"))
    except Exception as err:
        # C1: a deploy that cannot pin the framework version fails loudly
        # rather than letting each node resolve "latest" at its own moment.
        from mojo.apps.account.services.setup_safety import failure_metadata
        failure = failure_metadata(err, "edge.deploy.framework_resolution")
        return _deploy_terminal(
            sha, me, framework=None, released=False,
            deployment_id=deployment_id, unstarted=True,
            report=(f"deploy {sha}: framework version resolution failed "
                    f"(error={failure['exception_class']})",
                    "Edge deploy failed before it started"))

    # The claim: two copies can both have waited above while the row was still
    # `requested`. Only the one that moves it tells anybody, and only its framework
    # version is the release's. Every exit above ends the attempt under the same
    # condition, or a late copy could fail a release that is running.
    if not platform_deploy.transition(
            deployment_id, "canary", {"runner": me}, expected=["requested"],
            framework=framework):
        return _not_started(sha)
    if len(api_runners) == 1:
        # A specialized peer can consume the orchestrator job too. In both
        # cases only the replacement API engine may release the other nodes.
        canary = api_runners[0]
        outcome, result = _dispatch_node(
            canary, sha, framework, True, deployment_id, True, "before_start")
        if outcome != DISPATCHED:
            return _stop_rollout(
                sha, me, framework, deployment_id, outcome, result,
                stage="before_start", runner=canary,
                not_told=[runner for runner in runners if runner != canary])
        logit.info(f"edge deploy {sha}: sole API canary queued on {canary}")
        return f"single:{sha}" if len(runners) == 1 else f"single-api:{sha}"

    canary = deploy.pick_canary(api_runners, me)
    outcome, canary_job = _dispatch_node(
        canary, sha, framework, True, deployment_id, True, "before_start")
    if outcome != DISPATCHED:
        return _stop_rollout(
            sha, me, framework, deployment_id, outcome, canary_job,
            stage="before_start", runner=canary,
            not_told=[runner for runner in runners if runner != canary])
    logit.info(f"edge deploy {sha}: canary {canary} told to migrate")

    deadline = _time.time() + deploy.canary_timeout()
    outcome = None
    lease_lost = False
    target_moved = False
    while _time.time() < deadline:
        lease, status = _check_lease(deployment_id, sha, "mid_canary")
        if lease == LEASE_MOVED:
            target_moved = True
            break
        if lease == LEASE_LOST:
            lease_lost = True
            break
        if lease == LEASE_TAKEN:
            return f"superseded:{sha}"
        if (status.get("sha") == sha
                and status.get("state") in deploy.TERMINAL_STATES):
            outcome = status
            break
        # Still ours and still running: keep the lease alive for as long as
        # this orchestrator is alive to drive it.
        deploy.touch_status(deployment_id)
        _time.sleep(DEPLOY_POLL_INTERVAL)

    released = bool(outcome and outcome.get("state") == deploy.STATUS_DEPLOYING)
    reason = "canary_not_proven"
    diagnosis = report = None
    if released:
        successor = deploy.get_target() or {}
        if successor and successor.get("deployment") != deployment_id:
            return _deploy_terminal(sha, me, framework, released=False,
                                    deployment_id=deployment_id,
                                    reason="target_moved_mid_canary")
        platform_deploy.transition(
            deployment_id, "fleet", {"canary": canary, "proven": True})
        # The release is proven. Tell the START-of-deploy snapshot, minus the
        # canary and me — a re-read here would miss nodes whose engines are
        # cycling and silently leave them on the old release.
        waiting = [runner for runner in runners if runner not in (canary, me)]
        api_fleet = [runner for runner in waiting if runner in set(api_runners)]
        other_fleet = [runner for runner in waiting if runner not in set(api_runners)]
        updated, updating = [canary], []
        queue = api_fleet + other_fleet
        for index, runner_id in enumerate(queue):
            is_api = runner_id in set(api_runners)
            outcome, result = _dispatch_node(
                runner_id, sha, framework, False, deployment_id, is_api,
                "mid_fleet")
            if outcome == DISPATCHED and is_api:
                # The restart takes that API node out of service, so nobody
                # else is told until it answers again.
                outcome, result = _await_fleet_node(
                    deployment_id, sha, runner_id, result)
            if outcome == NODE_BACK:
                updated.append(runner_id)
            elif outcome == DISPATCHED:
                updating.append(runner_id)
            else:
                # Everyone still on the old release stays there, self included.
                not_told = queue[index + 1:]
                if me in runners:
                    not_told.append(me)
                return _stop_rollout(
                    sha, me, framework, deployment_id, outcome, result,
                    stage="mid_fleet", runner=runner_id, updated=updated,
                    updating=updating, not_told=not_told)
        logit.info(
            f"edge deploy {sha}: {len(api_fleet)} API node(s) updated one at a "
            f"time, then released to {len(other_fleet)} other node(s)")
    elif target_moved:
        reason = "target_moved_mid_canary"
    elif lease_lost:
        reason = "lease_expired_mid_canary"
        diagnosis, report = _lease_expired(sha, waiting_on=canary)
    else:
        if outcome:
            detail = deploy.failure_phase(outcome.get("detail"))
        else:
            # A silent canary is one of two very different things: a node
            # that ran the script and died, or a job that never got a worker.
            # The Job row tells them apart, and the operator needs to know
            # which before deciding whether to retry or to free the engine.
            diagnosis = _node_job_diagnosis(canary_job, canary)
            detail = (f"canary did not report within "
                      f"{deploy.canary_timeout()}s ({diagnosis['summary']})")
        report = (
            f"deploy {sha}: canary {canary} did not prove the release: {detail}",
            "Edge deploy canary failed")

    return _deploy_terminal(
        sha, me, framework=framework, released=released,
        deployment_id=deployment_id, reason=reason, diagnosis=diagnosis,
        report=report)


# What one look at the coordination lease means to the orchestrator.
LEASE_HELD = "held"
LEASE_MOVED = "moved"
LEASE_LOST = "lost"
LEASE_TAKEN = "taken"
# The attempt itself has begun, or ended, through another copy of this job.
NOT_OURS = "not_ours"

# How telling a node, or waiting for one, ends besides the lease answers above.
DISPATCHED = "dispatched"
DISPATCH_FAILED = "dispatch_failed"
NODE_BACK = "back"
NODE_FAILED = "failed"
RESTART_UNRESOLVED = "restart_unresolved"
HANDED_OVER = "handed_over"


def _not_started(sha):
    """Leave a release to the copy of this job that began or ended it."""
    logit.info(f"edge deploy {sha}: another orchestrator has it, leaving")
    return f"not_started:{sha}"


def _check_lease(deployment_id, sha, stage, expected=None):
    """Does this deploy still drive the fleet? Returns ``(answer, status)``.

    One rule set for every wait; ``stage`` (``before_start``, ``mid_canary``
    or ``mid_fleet``) only names it in what gets recorded. A supersession is
    written to the durable row here, while it is seen. With ``expected``, only
    while the row is in one of those statuses; otherwise ``NOT_OURS``.
    """
    from mojo.apps.edge.services import deploy
    from mojo.apps.edge.services import platform_deploy

    status = deploy.get_status()
    if not status:
        newer = deploy.get_target()
        if newer and newer.get("deployment") != deployment_id:
            # The lease is gone but a newer target is recorded: that is a
            # successor, not a stall. Recorded here, while it is seen: the
            # target key can be gone again by the terminal's own read, and
            # a superseded row is not changed by the failure path. The
            # terminal's chain check starts the newer one if it is still
            # the target.
            moved = platform_deploy.transition(
                deployment_id, "superseded",
                {"reason": f"target_moved_{stage}",
                 "next_deployment": newer.get("deployment")}, expected=expected)
            return NOT_OURS if expected and not moved else LEASE_MOVED, None
        # The lease expired (or was flushed) and NOBODY holds it: there is
        # no newer deploy, so this is a stall to report, not a
        # supersession to stand down from. Before #4857 this branch was
        # folded into the one below and a 15-minute queue wait ended as
        # "superseded" with no incident, no failure and no successor.
        return LEASE_LOST, None
    if status.get("deployment") != deployment_id:
        # The lease belongs to someone else: this deploy has been
        # superseded and is no longer the one driving the fleet. Waiting
        # out the timeout to then declare the node "silent" would file a
        # false incident and, worse, chain a fresh orchestrate on top of the
        # deploy that took the lease. Leave quietly instead — no incident,
        # no chain, no self-update.
        moved = platform_deploy.transition(
            deployment_id, "superseded", {"reason": "lease_superseded"},
            expected=expected)
        if expected and not moved:
            return NOT_OURS, status
        logit.info(
            f"edge deploy {sha}: lease superseded {stage}, standing down")
        return LEASE_TAKEN, status
    return LEASE_HELD, status


def _newer_target(deployment_id):
    """The recorded target, when it is another deployment's."""
    from mojo.apps.edge.services import deploy

    target = deploy.get_target()
    if target and target.get("deployment") != deployment_id:
        return target
    return None


def _still_requested(deployment_id):
    """Has no copy of this job begun or ended the release yet?"""
    from mojo.apps.edge.services import platform_deploy

    row = platform_deploy.get(deployment_id)
    return row is not None and row.status == "requested"


def _target_moved(deployment_id, stage):
    """Has a newer release been recorded? Writes the supersession if so.

    A push during a rollout changes only the target; the lease stays with the
    running deploy, whose terminal starts the newer one. This deploy must stop
    telling nodes at that point: `check_dispatch` refuses them anyway.
    """
    from mojo.apps.edge.services import platform_deploy

    newer = _newer_target(deployment_id)
    if not newer:
        return False
    platform_deploy.transition(
        deployment_id, "superseded",
        {"reason": f"target_moved_{stage}",
         "next_deployment": newer.get("deployment")})
    return True


def _dispatch_node(runner, sha, framework, migrate, deployment_id, api_cohort,
                   stage):
    """Tell one node, unless this release was replaced.

    Returns ``(DISPATCHED, job id)``, ``(LEASE_MOVED, None)`` or
    ``(DISPATCH_FAILED, why)``. It never raises for a refused or failed
    publish: an exception here would leave the lease held with nobody driving.
    """
    from mojo.apps.account.services.setup_safety import failure_metadata

    if _target_moved(deployment_id, stage):
        return LEASE_MOVED, None
    try:
        return DISPATCHED, _publish_deploy_node(
            runner, sha, framework, migrate=migrate,
            deployment_id=deployment_id, api_cohort=api_cohort)
    except Exception as err:
        # The guard reads the target again; a push between the two reads is a
        # replaced release, not a broken dispatch.
        if _target_moved(deployment_id, stage):
            return LEASE_MOVED, None
        error = failure_metadata(err, "edge.deploy.dispatch")["exception_class"]
        return DISPATCH_FAILED, {
            "state": DISPATCH_FAILED, "error": error,
            "summary": f"it could not be told to update (error={error})"}


def _restart_deadline(job):
    """When a node job can no longer be restarting its server."""
    from datetime import timedelta

    from mojo.apps.edge.services import deploy

    return (job.started_at or job.created) + timedelta(
        seconds=deploy.SCRIPT_TIMEOUT + RESTART_MARGIN)


def _just_finished(now):
    """Node jobs whose engine may not have been killed and restarted yet."""
    from datetime import timedelta

    from django.db.models import Q

    return Q(started_at__isnull=False,
             finished_at__gte=now - timedelta(seconds=ENGINE_RECYCLE_WINDOW))


def _lost_jobs(jobs):
    """Ids of node jobs closed by somebody other than the engine running them.

    An engine that comes back closes its predecessor's jobs without knowing
    how they went. The update runs in its own systemd unit, so it may not have
    noticed that the engine died.

    The reaper saves its reason on the job and adds the event separately, so
    the event can be missing. The event still counts on its own: a server on
    another django-mojo version may word the reason differently.
    """
    from mojo.apps.jobs import REAPED_JOB_ERROR
    from mojo.apps.jobs.models import JobEvent

    started = [job for job in jobs if job.started_at]
    lost = {job.pk for job in started if job.status == "expired"
            or (job.status == "failed" and job.last_error == REAPED_JOB_ERROR)}
    failed = [job.pk for job in started
              if job.status == "failed" and job.pk not in lost]
    if failed:
        lost.update(JobEvent.objects.filter(
            job_id__in=failed, event="failed",
            details__reason="reaper_max_retries_exceeded",
        ).values_list("job_id", flat=True))
    return lost


def _update_reported_over(job):
    """Has the server itself said how a lost job's update ended?

    `identity_mismatch` does not count: Admin Verify can write it while the
    update is still running.
    """
    from mojo.apps.edge.services import platform_deploy

    observed = platform_deploy.latest_evidence(
        (job.payload or {}).get("deployment"), job.channel) or {}
    state = observed.get("state")
    return state in platform_deploy.UPDATED_EVIDENCE_STATES or state == "failed"


def _earlier_restarts(deployment_id, api_runners, since):
    """Other releases' node jobs that may still have an API server out.

    Returns ``(job, unfinished)`` pairs. An unfinished job may still be
    restarting its server; a finished one only counts until its engine has
    been killed: a node job claimed in that window would lose the engine that
    reports it.

    Looks at every server, not just ``api_runners``: one whose engine stopped
    reporting is missing from the new release's roster, but its update may
    still be running. Read from the Job rows, not node evidence, which an Admin
    Verify can overwrite. The one exception is a lost job, see `_lost_jobs`.

    One that expired in the queue without ever starting never runs, and an
    unfinished one already past its deadline at ``since`` is ignored so that a
    job nobody will ever close cannot block every later release.
    """
    from datetime import timedelta

    from django.db.models import Q
    from django.utils import timezone

    from mojo.apps.edge.services import deploy
    from mojo.apps.jobs.models import Job

    now = timezone.now()
    oldest = since - timedelta(seconds=deploy.SCRIPT_TIMEOUT + RESTART_MARGIN)
    recent = (Q(started_at__gt=oldest)
              | Q(started_at__isnull=True, created__gt=oldest))
    rows = Job.objects.filter(
        (Q(status__in=OPEN_JOB_STATES) & recent)
        | Q(status__in=("failed", "expired"), started_at__gt=oldest)
        | _just_finished(now),
        func=deploy.DEPLOY_NODE_JOB).order_by("created")
    jobs = []
    for job in rows:
        payload = job.payload or {}
        if (payload.get("deployment") == deployment_id
                or not payload.get("api_cohort", True)):
            continue
        if payload.get("capacity_operation") and job.channel not in api_runners:
            # A server being added is not serving yet.
            continue
        if list(api_runners) == [job.channel]:
            # The only API server this release can tell: updating it again
            # takes no second one out.
            continue
        jobs.append(job)
    lost = _lost_jobs(jobs)
    found = []
    for job in jobs:
        if job.status in OPEN_JOB_STATES:
            # A pending job can have started: the Jobs admin can put a lost
            # one back in the queue, and its update may still be running.
            unfinished = not (job.status == "pending" and not job.started_at
                              and job.expires_at and job.expires_at <= now)
        else:
            unfinished = job.pk in lost and not _update_reported_over(job)
        if unfinished and _restart_deadline(job) > since:
            found.append((job, True))
        elif job.finished_at and job.finished_at >= now - timedelta(
                seconds=ENGINE_RECYCLE_WINDOW):
            found.append((job, False))
    return found


def _recycling(runner):
    """Has this server's engine a node job running, or only just finished?"""
    from datetime import timedelta

    from django.db.models import Q
    from django.utils import timezone

    from mojo.apps.edge.services import deploy
    from mojo.apps.jobs.models import Job

    now = timezone.now()
    oldest = now - timedelta(seconds=deploy.SCRIPT_TIMEOUT + RESTART_MARGIN)
    return Job.objects.filter(
        Q(status="running", started_at__gte=oldest)
        | _just_finished(now),
        func=deploy.DEPLOY_NODE_JOB, channel=runner).exists()


def _await_earlier_restarts(deployment_id, sha, me, api_runners, payload):
    """Wait until no other release can still be restarting an API node.

    An earlier release ends before its last restart does: it halts on a node
    that is merely slow, and it tells its own server after giving up the lease.
    Telling a canary then would take a second API node out.

    Returns ``(LEASE_HELD, None)`` when the fleet is settled, a lease answer,
    ``(NOT_OURS, None)`` when another copy of this job has the release,
    ``(RESTART_UNRESOLVED, why)``, ``(DISPATCH_FAILED, why)``, or
    ``(HANDED_OVER, None)``. The last is for a server that is itself being
    updated: its engine is killed seconds after its node job ends, taking this
    job with it, so another API server's engine does the waiting.
    """
    import time as _time
    from datetime import datetime, timezone as _timezone

    from django.utils import timezone

    from mojo.apps import jobs
    from mojo.apps.account.services.setup_safety import failure_metadata
    from mojo.apps.edge.services import deploy
    from mojo.apps.edge.services import platform_deploy

    # A handed-over job keeps the original start: the deadline rule below is
    # about when the RELEASE began to wait, not which engine is waiting.
    try:
        since = datetime.fromtimestamp(
            float(payload["waiting_since"]), tz=_timezone.utc)
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        since = timezone.now()
    noted = False
    while True:
        if noted:
            # The first pass needs neither: the orchestrator checked both keys
            # just before calling this.
            # Neither may end a release that another copy of this job has begun.
            if not _still_requested(deployment_id):
                return NOT_OURS, None
            lease, _status = _check_lease(
                deployment_id, sha, "before_start", expected=["requested"])
            if lease != LEASE_HELD:
                return lease, None
            newer = _newer_target(deployment_id)
            if newer:
                moved = platform_deploy.transition(
                    deployment_id, "superseded",
                    {"reason": "target_moved_before_start",
                     "next_deployment": newer.get("deployment")},
                    expected=["requested"])
                return LEASE_MOVED if moved else NOT_OURS, None
        if me in api_runners and _recycling(me):
            peer = next((runner for runner in api_runners
                         if runner != me and not _recycling(runner)), None)
            if peer:
                if not deploy.touch_unstarted(deployment_id):
                    return NOT_OURS, None
                try:
                    jobs.publish(
                        func=deploy.DEPLOY_ORCHESTRATE_JOB,
                        payload=dict(sha=sha, deployment=deployment_id,
                                     waiting_since=since.timestamp()),
                        channel=peer, max_retries=0,
                        expires_in=deploy.canary_timeout())
                except Exception as err:
                    # The job may have been queued all the same. Waiting on
                    # here could then drive the release twice; stopping cannot.
                    error = failure_metadata(
                        err, "edge.deploy.hand_over")["exception_class"]
                    return DISPATCH_FAILED, {
                        "state": DISPATCH_FAILED, "error": error,
                        "summary": ("the release could not be handed to "
                                    f"{peer} (error={error})")}
                logit.info(
                    f"edge deploy {sha}: {me} is restarting, {peer} takes over")
                return HANDED_OVER, None
        waiting = _earlier_restarts(deployment_id, api_runners, since)
        if not waiting:
            return LEASE_HELD, None
        now = timezone.now()
        for job, unfinished in waiting:
            # A finished job is only waiting for its engine, never unresolved.
            if unfinished and _restart_deadline(job) <= now:
                return RESTART_UNRESOLVED, {
                    "state": RESTART_UNRESOLVED, "runner": job.channel,
                    "node_job": job.pk,
                    "earlier_deployment": (job.payload or {}).get("deployment")}
        if not noted:
            noted = True
            names = sorted({job.channel for job, _unfinished in waiting})
            if not platform_deploy.transition(
                    deployment_id, "requested",
                    {"reason": "waiting_for_earlier_restart", "waiting_on": names},
                    expected=["requested"]):
                return NOT_OURS, None
            logit.info(
                f"edge deploy {sha}: waiting for an earlier restart of "
                f"{', '.join(names)}")
        if not deploy.touch_unstarted(deployment_id):
            return NOT_OURS, None
        _time.sleep(DEPLOY_POLL_INTERVAL)


def _await_fleet_node(deployment_id, sha, runner, job_id):
    """Wait until one API node is back in service. Returns ``(outcome, why)``.

    The node's own durable evidence decides. ``deploying`` is written only
    after its update script returned, which for an API node means nginx took
    the candidate and the restarted API answered exactly HTTP 200.

    A recorded failure always wins over the lease: a node that fails after its
    restart writes its evidence and then clears the lease, and that is a failed
    node, not a lost lease. So it is read first, and once more when the lease
    turns out not to be ours, in case both writes landed between the reads. A
    node that is back still needs the lease to be ours, or the next node would
    be told by a deploy that no longer drives the fleet.
    """
    import time as _time

    from mojo.apps.edge.services import deploy
    from mojo.apps.edge.services import platform_deploy

    deadline = _time.time() + deploy.canary_timeout()
    while True:
        state, failed = _node_state(deployment_id, runner)
        if failed:
            return NODE_FAILED, failed
        lease, _status = _check_lease(deployment_id, sha, "mid_fleet")
        if lease != LEASE_HELD:
            _state, failed = _node_state(deployment_id, runner)
            return (NODE_FAILED, failed) if failed else (lease, None)
        if state in platform_deploy.UPDATED_EVIDENCE_STATES:
            return NODE_BACK, None
        if _time.time() >= deadline:
            why = _node_job_diagnosis(job_id, runner, role="node")
            why["summary"] = (f"it did not report within "
                              f"{deploy.canary_timeout()}s ({why['summary']})")
            return NODE_FAILED, why
        deploy.touch_status(deployment_id)
        _time.sleep(DEPLOY_POLL_INTERVAL)


def _node_state(deployment_id, runner):
    """A node's evidence state, and its failure diagnosis when it failed."""
    from mojo.apps.edge.services import platform_deploy

    observed = platform_deploy.latest_evidence(deployment_id, runner) or {}
    state = observed.get("state")
    if state not in platform_deploy.TERMINAL_EVIDENCE_STATES:
        return state, None
    detail = observed.get("detail") or {}
    phase = detail.get("phase") or detail.get("reason") or state
    return state, {"state": state, "phase": phase,
                   "summary": f"its update failed (phase={phase})"}


def _stop_rollout(sha, me, framework, deployment_id, outcome, why, stage,
                  runner="", updated=(), updating=(), not_told=(), unstarted=False):
    """End a release that may not tell anyone else, through the terminal.

    ``outcome`` is any answer other than "carry on". A replaced release is
    quiet; everything else files one incident saying who runs what.
    ``unstarted`` is for the terminal.
    """
    if outcome == NOT_OURS:
        return _not_started(sha)
    if outcome == LEASE_TAKEN:
        return f"superseded:{sha}"
    diagnosis = report = None
    if outcome == LEASE_MOVED:
        reason = f"target_moved_{stage}"
        # Whoever saw the newer target has recorded it on the row already.
        unstarted = False
    elif outcome == LEASE_LOST:
        reason = f"lease_expired_{stage}"
        diagnosis, report = _lease_expired(
            sha, waiting_on=runner, updated=updated,
            not_dispatched=not_told, earlier_restart=not runner)
    elif outcome == RESTART_UNRESOLVED:
        reason = "previous_restart_unresolved"
        diagnosis = dict(why, summary=(
            f"an earlier release's update of {why['runner']} never finished"))
        report = (
            f"deploy {sha}: not started, because {diagnosis['summary']} "
            f"(deployment {why['earlier_deployment']}). No node was told to "
            f"update. Check that {why['runner']} is serving, then retry",
            "Edge deploy blocked by an earlier restart")
    else:
        reason = ("dispatch_failed" if outcome == DISPATCH_FAILED
                  else "fleet_node_failed")
        diagnosis, report = _rollout_halted(
            sha, runner or me, why, updated, updating, not_told)
    return _deploy_terminal(
        sha, me, framework=framework, released=False,
        deployment_id=deployment_id, reason=reason, diagnosis=diagnosis,
        report=report, unstarted=unstarted)


def _report(deployment_id, message, title):
    """File one deploy incident and link it to its attempt."""
    from mojo.apps.edge.services import platform_deploy
    from mojo.apps.incident import reporter

    event = reporter.report_event(
        message, title=title, category="edge_deploy", level=7)
    platform_deploy.add_link(deployment_id, "incident_events", event.pk)
    logit.warn(f"edge {message}")


def _rollout_halted(sha, runner, why, updated, updating, not_dispatched):
    """The diagnosis and the incident of a rollout stopped at one node.

    The fleet may now be mixed on purpose: the incident says who runs what,
    and the Admin **Retry same SHA** converges it once the node is fixed.
    ``updating`` are non-API nodes already told, whose result nobody awaits.
    """
    told = f"Told and not awaited: {', '.join(updating)}. " if updating else ""
    report = (
        f"deploy {sha}: rollout stopped at node {runner}: {why['summary']}. "
        f"On the new release: {', '.join(updated) or 'none'}. {told}"
        f"Never told, still on the old release: {', '.join(not_dispatched) or 'none'}. "
        f"Retry the deployment once {runner} is fixed",
        "Edge deploy halted")
    diagnosis = dict(why, runner=runner, updated=list(updated),
                     not_dispatched=list(not_dispatched))
    if updating:
        diagnosis["updating"] = list(updating)
    return diagnosis, report


def _node_job_diagnosis(job_id, runner, role="canary"):
    """Why a node never reported, from its own Job row.

    ``never_started`` is the queue-starvation signature (item #4857): the
    job sat pending on the node's box-direct channel until it expired,
    because every worker there was busy. ``started`` means the node took
    the job and the update script is what went quiet. ``role`` is ``canary``
    or, for a later API node, ``node``.
    """
    from mojo.apps.jobs.models import Job

    key = f"{role}_job"
    row = Job.objects.filter(pk=str(job_id or "")).first()
    if row is None:
        return {key: str(job_id or ""), "state": "unknown",
                "summary": f"{role} job record not found"}
    if row.started_at is None:
        return {
            key: row.pk, "state": "never_started",
            "job_status": row.status,
            "summary": (f"{role} job never started on {runner} — job status "
                        f"{row.status}; its engine had no free worker")}
    return {
        key: row.pk, "state": "started", "job_status": row.status,
        "summary": (f"{role} job started on {runner} at "
                    f"{row.started_at.isoformat()} but reported no result "
                    f"(job status {row.status})")}


def _lease_expired(sha, waiting_on=None, updated=None,
                   not_dispatched=None, earlier_restart=False):
    """The diagnosis and the incident of a lease that expired with no successor.

    An actionable incident, not a silent stand-down: nothing will retry on
    its own, and the cure is an Admin **Retry same SHA** once the reason for
    the stall is known. Before the canary was told anything the whole fleet is
    on the previous release; after, the canary alone may still be updating.
    ``updated`` is given only while an API fleet node is awaited: the nodes
    already on the new release, with ``not_dispatched`` those never told.
    ``earlier_restart`` means it expired while an earlier release's restart was
    being waited out, before this release told anyone.

    The durable reasons are ``lease_expired_before_start``,
    ``lease_expired_mid_canary`` and ``lease_expired_mid_fleet`` (status
    ``failed``). They are deliberately not
    the sweep's ``coordination_lease_expired`` (status ``unknown``), which is
    a deployment nobody was driving at all.
    """
    from mojo.apps.edge.services import deploy

    stage = (f"while waiting for canary {waiting_on}" if waiting_on
             else "before the orchestrator got a worker")
    fleet = (f"canary {waiting_on} was told to update and may still be doing "
             f"so; no other node was released" if waiting_on
             else "no node was told to update")
    if earlier_restart:
        stage = "while waiting for an earlier release's restart to finish"
    elif updated:
        stage = f"while waiting for API node {waiting_on}"
        fleet = (f"{waiting_on} was told to update and may still be doing so; "
                 f"on the new release: {', '.join(updated)}; never told: "
                 f"{', '.join(not_dispatched or []) or 'none'}")
    report = (
        f"deploy {sha}: coordination lease expired {stage} and no newer "
        f"deploy took over — {fleet}; "
        f"retry the deployment once the job queue is clear",
        "Edge deploy lost its coordination lease")
    return {"state": "lease_expired", "waiting_on": waiting_on or "",
            "status_ttl": deploy.status_ttl(),
            "summary": f"coordination lease expired {stage}"}, report


def _start_successor(sha, deployment_id, target):
    """Publish the newer target's orchestrator, unless somebody else has it.

    A receiver that recorded the target may be claiming the lease right now,
    and so may the sweep that resumes a stranded target. The claim is atomic
    and only its winner publishes: two orchestrators for one deployment would
    each tell a different first server.

    This terminal may have stalled since it read the target. So it starts only an
    attempt that nobody has queued, or whose process died and any job it left has
    expired. That is read before the lease is claimed.
    """
    from mojo.apps.edge.services import deploy
    from mojo.apps.edge.services import platform_deploy

    newer = target.get("deployment")
    row = platform_deploy.get(newer)
    seen = platform_deploy.queue_note(row) if row else None
    if seen and not platform_deploy.recoverable(row):
        logit.info(
            f"edge deploy {sha}: target {target['sha']} was already queued, "
            "leaving it")
        deploy.clear_status(deployment_id)
        return
    claim = deploy.claim_successor(
        target["sha"], deployment_id=newer, ending=deployment_id)
    if not claim:
        logit.info(
            f"edge deploy {sha}: target {target['sha']} is already armed, "
            "leaving it to its own orchestrator")
        return
    if not deploy.publish_orchestrator(
            target["sha"], newer, "orchestrator_chained", claim, seen):
        # This terminal stalled. That deployment has already been queued or has
        # run, and starting it again would restart a server beside its own last
        # one. Or its target or this claim is gone, and the sweep starts it.
        logit.info(
            f"edge deploy {sha}: target {target['sha']} is not started here, "
            "it already was or its target or lease is gone")
        return
    logit.info(f"edge deploy {sha}: target moved to {target['sha']}, chained")


def _deploy_terminal(sha, me, framework, released, deployment_id,
                     reason="canary_not_proven", diagnosis=None, report=None,
                     unstarted=False):
    """The orchestrator's terminal, in D4's order: chain check, clear status,
    then — on a released deploy only — update self, fire-and-forget.

    ``reason``/``diagnosis`` name why an unreleased deploy failed; the durable
    row carries them so the Admin shows a lease expiry as what it was.
    ``report`` is the incident to file, as ``(message, title)``.

    ``unstarted`` is for a job that has not moved the attempt to ``canary``. Another
    copy of it may have. So it first ends the attempt, only while that is still
    ``requested``. If it cannot, it changes nothing: no lease, incident or successor."""
    from mojo.apps.edge.services import deploy
    from mojo.apps.edge.services import platform_deploy

    if report and not unstarted:
        _report(deployment_id, *report)
    detail = {"reason": reason}
    if diagnosis:
        detail["diagnosis"] = diagnosis
    current = deploy.get_target()
    moved = bool(current and deploy.is_valid_sha(current.get("sha") or "")
                 and current.get("deployment") != deployment_id)
    replaced = {"next_deployment": current.get("deployment")} if moved else None
    if unstarted:
        if not platform_deploy.transition(
                deployment_id, "superseded" if moved else "failed",
                replaced or detail, expected=["requested"]):
            return _not_started(sha)
        if report:
            _report(deployment_id, *report)
    if moved:
        # A push landed while this deploy ran. Chain a fresh orchestrate — the
        # new deploy moves everyone, including this node, so the stale
        # self-update is skipped.
        if not unstarted:
            platform_deploy.transition(deployment_id, "superseded", replaced)
        _start_successor(sha, deployment_id, current)
        return f"chained:{current['sha']}"

    deploy.clear_status(deployment_id)
    if released and framework:
        # Canary proof releases the fleet, but it is not fleet convergence.
        # Keep the row active until the delayed reconciler collects UUID/SHA
        # proof from every restarted runner.
        platform_deploy.transition(
            deployment_id, "fleet", {"canary_proven": True,
                                      "verification": "pending"})
        record = platform_deploy.get(deployment_id)
        roster = list(record.frozen_roster or []) if record else []
        raw_api = (record.detail or {}).get("api_roster") if record else None
        api_roster = list(raw_api) if isinstance(raw_api, list) else list(roster)
        if me in set(roster):
            outcome, why = _dispatch_node(
                me, sha, framework, False, deployment_id,
                me in set(api_roster), "mid_fleet")
            if outcome != DISPATCHED:
                return _stop_rollout(
                    sha, me, framework, deployment_id, outcome, why,
                    stage="mid_fleet", runner=me,
                    updated=[r for r in roster if r != me and r in set(api_roster)],
                    updating=[r for r in roster if r != me and r not in set(api_roster)])
        return f"released:{sha}"
    if not unstarted and not platform_deploy.transition(
            deployment_id, "failed", detail):
        # Already terminal. A deploy recorded as superseded when its successor
        # was seen stays that, even though the successor's target is gone.
        record = platform_deploy.get(deployment_id)
        if record is not None and record.status == "superseded":
            return f"superseded:{sha}"
    return f"failed:{sha}"


def _node_deploy_failed(deployment_id, sha, job, migrate, phase, message,
                        detail=None, title="Edge deploy node failed"):
    """Report ONE node's deploy failure on every surface that has to see it.

    Called for every parent-observed failure: unconfigured, an unexecutable
    script, a timeout, or a nonzero exit. Assumes
    nothing about how far the deploy got — in particular it does not require
    that `deploy._run` was ever reached.

    Order matters: incident and durable evidence first, and the deploy LEASE
    only when this node was migrating. A fleet node's failure must never touch
    the deploy status — the release is already proven and one node falling
    behind is not a fleet failure. When the migrating node's CAS lands, the
    durable row is closed too. The legacy management command uses the same
    state transition during the one-generation adoption bridge.
    """
    from mojo.apps.edge.services import deploy
    from mojo.apps.edge.services import platform_deploy
    from mojo.apps.incident import reporter

    event = reporter.report_event(
        message, title=title, category="edge_deploy", level=7)
    platform_deploy.add_link(deployment_id, "incident_events", event.pk)
    platform_deploy.evidence(
        deployment_id, job.runner_id or deploy.local_runner_id(),
        "failed", detail=detail or {"phase": phase})
    if not migrate:
        return
    if deploy.set_status(
            deploy.STATUS_FAILED, sha, detail=phase,
            deployment_id=deployment_id):
        platform_deploy.transition(
            deployment_id, "failed", {"phase": phase, "source": "node_report"})


def _recycle_command():
    """The detached shell that retires this node's job processes.

    Bare `stop` on purpose — jobman's bare verb walks engine then scheduler
    (item #3429). Fixed non-interactive sudo preserves authority over any stale
    root-owned component. The installed every-minute cron entry owns `start`:
    launching from cron gives the new JobEngine a fresh, independently auditable
    origin instead of inheriting the retiring engine's audit session. Every
    bounded outcome is written to the journal through fixed `/usr/bin/logger`.
    """
    return (
        'if (/usr/bin/systemctl is-active --quiet crond.service '
        '|| /usr/bin/systemctl is-active --quiet cron.service) '
        '&& (cd / && /usr/bin/sudo -n -- /usr/bin/python3 -E -P '
        '-m mojo.deploy.jobman stop --root "$1" --grace 2); then '
        '/usr/bin/logger -t mojo-deploy-recycle -- '
        '"job engine and scheduler stopped for cron restart"; '
        'else rc=$?; /usr/bin/logger -p user.err -t mojo-deploy-recycle -- '
        '"job process recycle refused or failed (exit $rc)"; exit "$rc"; fi')


def _recycle_engine_after_return(fd=None, deployment_id=None, sha=None,
                                 runner=None, snapshot=None):
    """Detach the recycle so the current job can finish normally."""
    import os
    import subprocess

    from django.conf import settings as django_settings

    # Unit-test engines must never terminate themselves. Production projects
    # run DEBUG=False; the detached process is then adopted outside this job's
    # process group before it stops and starts the engine.
    if django_settings.DEBUG:
        return
    root = django_settings.PROJECT_ROOT
    if fd is not None:
        from mojo.apps.edge.services import deploy_handoff
        command = ["bash", "-c", _recycle_command(), "deploy-recycle", root]
        return deploy_handoff.schedule_stop(
            fd, command, deployment_id, sha, runner, snapshot)
    subprocess.Popen(
        ["bash", "-c", "sleep 2; " + _recycle_command(), "deploy-recycle", root],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, start_new_session=True,
        env=os.environ.copy())


@acme_hub_deploy.guarded
def deploy_node(job):
    """Run the update script on THIS node (D4).

    Success returns only after the script's nginx and exact-200 checks. This
    parent then records evidence/status and schedules the engine recycle.
    A late reporting failure cannot undo a proven local installation.
    """
    import os

    from mojo.apps.edge.services import deploy
    from mojo.apps.edge.services import platform_deploy

    payload = job.payload or {}
    sha = payload.get("sha") or ""
    framework = payload.get("framework") or ""
    migrate = bool(payload.get("migrate"))
    api_cohort = bool(payload.get("api_cohort", True))
    deployment_id = payload.get("deployment") or ""
    deployment_id = platform_deploy.deployment_id(deployment_id)
    if not deployment_id:
        raise RuntimeError("refusing platform deploy without deployment UUID")
    record = platform_deploy.get(deployment_id)
    if record is None or record.sha != sha:
        raise RuntimeError("refusing platform deploy with mismatched deployment UUID")

    runner = job.runner_id or deploy.local_runner_id()
    try:
        node_type = deploy.local_node_type()
    except ValueError:
        _node_deploy_failed(
            deployment_id, sha, job, migrate, phase="preflight_failed",
            message=f"deploy {deployment_id} ({sha}): local node type is invalid")
        raise RuntimeError("EDGE_DEPLOY_NODE_TYPE is invalid") from None
    if api_cohort != (node_type == "api"):
        _node_deploy_failed(
            deployment_id, sha, job, migrate, phase="preflight_failed",
            message=(
                f"deploy {deployment_id} ({sha}): routing cohort does not "
                f"match local node type {node_type} on {runner}"))
        raise RuntimeError("deployment cohort does not match local node type")
    if migrate and node_type != "api":
        _node_deploy_failed(
            deployment_id, sha, job, migrate, phase="preflight_failed",
            message=f"deploy {deployment_id} ({sha}): non-API node refused migration")
        raise RuntimeError("only API nodes may migrate")
    argv_base = deploy.deploy_script_argv()
    if not argv_base:
        _node_deploy_failed(
            deployment_id, sha, job, migrate, phase="unconfigured",
            message=(
                f"deploy {deployment_id} ({sha}): EDGE_DEPLOY_SCRIPT is not configured on this node "
                "— refusing to deploy"),
            title="Edge deploy node unconfigured")
        raise RuntimeError("EDGE_DEPLOY_SCRIPT is not configured")
    # An explicitly-pathed script that is not executable fails identically on
    # every node in the fleet, so catch it here rather than letting each node
    # discover it as an OSError from exec. Bare command names are SKIPPED:
    # os.access does no PATH resolution, so probing "sudo" would refuse every
    # deploy on the documented ["sudo", "-n", "..."] configuration. The OSError
    # catch below is the backstop for those.
    if os.sep in argv_base[0] and not os.access(argv_base[0], os.X_OK):
        _node_deploy_failed(
            deployment_id, sha, job, migrate, phase="preflight_failed",
            message=(
                f"deploy {deployment_id} ({sha}): EDGE_DEPLOY_SCRIPT is not "
                f"executable on {runner}: {argv_base[0]} — the update script "
                "must ship committed 100755 (git update-index --chmod=+x)"))
        raise RuntimeError("EDGE_DEPLOY_SCRIPT is not executable")
    # Defense-in-depth before anything enters a subprocess argv. There is no
    # shell, but argv hygiene is cheap and the values crossed a webhook.
    if not deploy.is_valid_sha(sha):
        raise RuntimeError(f"refusing to deploy an invalid sha: {sha!r}")
    if not deploy.is_valid_version(framework):
        raise RuntimeError(f"refusing to deploy an invalid framework version: {framework!r}")

    argv = list(argv_base) + [
        "--sha", sha, "--framework", framework,
        "--deployment", deployment_id, "--node-type", node_type]
    if migrate:
        argv.append("--migrate")
    if (migrate and not payload.get("capacity_operation")
            and platform_deploy.sole_api_runner(record, runner)):
        # Only this rollout has no separate orchestrator waiting on the
        # canary. The scheduler must not act as its replacement engine.
        from contextlib import ExitStack

        with ExitStack() as stack:
            try:
                fd = stack.enter_context(platform_deploy.local_handoff(deployment_id))
            except BlockingIOError:
                # A second copy cannot report failure on the live parent's behalf.
                raise RuntimeError("duplicate deployment handoff") from None
            except deploy.COORDINATION_ERRORS + (ValueError,):
                _node_deploy_failed(
                    deployment_id, sha, job, migrate, phase="preflight_failed",
                    message=f"deploy {deployment_id}: cannot acquire local handoff on {runner}")
                raise RuntimeError("deployment handoff unavailable") from None
            return _run_node_update(job, argv, record, node_type, runner, fd)
    return _run_node_update(job, argv, record, node_type, runner)


def _run_node_update(job, argv, record, node_type, runner, fd=None):
    import errno as _errno
    import subprocess

    from mojo.apps.edge.services import deploy, deploy_handoff, readiness

    payload = job.payload
    migrate = bool(payload.get("migrate"))
    deployment_id, sha = str(record.pk), record.sha
    logit.info(
        f"edge deploy {deployment_id} ({sha}): running update script "
        f"(migrate={migrate}, node_type={node_type})")
    try:
        try:
            acme_hub_deploy.before_spawn(job)
        except Exception:
            _node_deploy_failed(
                deployment_id, sha, job, migrate, phase="preflight_failed",
                message=f"deploy {deployment_id} ({sha}): deployment admission refused")
            raise RuntimeError("deployment_admission_refused") from None
        snapshot = readiness.publication_snapshot() if fd is not None else None
        result = deploy._run(argv)
    except OSError as err:
        # The script never started: wrong mode, wrong interpreter, gone
        # between the preflight and here. errno names are framework-owned
        # vocabulary; the OSError's own message is not and never travels.
        code = _errno.errorcode.get(err.errno, "unknown")
        _node_deploy_failed(
            deployment_id, sha, job, migrate, phase="exec_failed",
            message=(
                f"deploy {deployment_id} ({sha}): update script could not be "
                f"executed ({code}): {argv[0]} on {runner}"))
        raise RuntimeError(f"update script could not be executed: {code}") from None
    except subprocess.TimeoutExpired as err:
        # The transaction may already have committed before a callback hung.
        if fd is not None and readiness.published_api_update(snapshot, deployment_id, sha):
            deploy_handoff.report(deployment_id, runner, "late_script_timeout")
            return _finish_node_update(job, record, node_type, runner, fd, snapshot)
        # A killed script leaves nothing but its output, so the bounded
        # redacted tail is the whole diagnosis — evidence only, never the
        # incident.
        _node_deploy_failed(
            deployment_id, sha, job, migrate, phase="script_timeout",
            message=(
                f"deploy {deployment_id} ({sha}): update script timed out on "
                f"{runner} after {deploy.SCRIPT_TIMEOUT}s "
                "(phase=script_timeout)"),
            detail={"phase": "script_timeout",
                    "stderr_tail": deploy.stderr_tail(err.stderr)})
        raise RuntimeError("update script timed out") from None
    if (result.returncode and fd is not None
            and readiness.published_api_update(snapshot, deployment_id, sha)):
        # The compatibility callback runs after the commit point. Exit 3
        # alone is ambiguous: it can also mean an identity mismatch.
        deploy_handoff.report(deployment_id, runner, "late_script_exit")
    elif result.returncode:
        # stdout/stderr may contain echoed credentials. Only the bounded,
        # per-line sanitized tail becomes durable evidence; nothing raw
        # reaches an incident or Redis.
        _node_deploy_failed(
            deployment_id, sha, job, migrate, phase="update_script",
            message=(
                f"deploy {deployment_id} ({sha}): update script failed on "
                f"{job.runner_id or 'this node'} "
                f"(phase=update_script, exit={result.returncode})"),
            detail={"phase": "update_script", "exit": result.returncode,
                    "stderr_tail": deploy.stderr_tail(result.stderr)})
        raise RuntimeError(f"update script exited {result.returncode}")

    return _finish_node_update(job, record, node_type, runner, fd, snapshot)


def _finish_node_update(job, record, node_type, runner, fd, snapshot):
    from mojo.apps.edge.services import deploy, deploy_handoff, platform_deploy

    deployment_id, sha = str(record.pk), record.sha
    payload = job.payload
    migrate = bool(payload.get("migrate"))
    # The script returns only after nginx accepted the candidate and its API
    # answered HTTP 200. Record that terminal result here, after the process
    # has returned, without asking candidate Django to coordinate its deploy.
    # A node being added is never in that closed deployment's roster: admission
    # checked it against its capacity operation instead, and the add reads this
    # job's row.
    record_evidence = not payload.get("capacity_operation")
    if fd is not None:
        # The callback may already have written exact proof, or rejected
        # this deployment. Never overwrite either decision with empty proof.
        current = platform_deploy.get(deployment_id)
        if not current or current.status in ("failed", "superseded"):
            deploy_handoff.report(deployment_id, runner, "candidate_rejected")
            raise RuntimeError("canary deploy was rejected")
        observed = platform_deploy._local_evidence(current, runner) or {}
        record_evidence = not platform_deploy.proof_matches(current, observed.get("proof"))
    if record_evidence and not platform_deploy.evidence(
            deployment_id, runner, deploy.STATUS_DEPLOYING,
            detail={"node_type": node_type}):
        raise RuntimeError("local runner is not in the deployment roster")
    if fd is not None:
        if deploy_handoff.report_status(deployment_id, sha, runner, snapshot):
            _recycle_engine_after_return(fd, deployment_id, sha, runner, snapshot)
    elif migrate and not deploy.set_status(
            deploy.STATUS_DEPLOYING, sha, deployment_id=deployment_id):
        raise RuntimeError("canary deploy no longer owns the armed lease")
    elif node_type == "api":
        _recycle_engine_after_return()
    return f"completed:{sha}"
