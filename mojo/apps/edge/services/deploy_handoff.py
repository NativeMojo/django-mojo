"""Retire a sole API canary without stopping a later deployment's engine."""
import os
import subprocess
import threading

from django.db import connections

from mojo.apps.edge.services import deploy, platform_deploy, readiness
from mojo.apps.jobs import execution_context
from mojo.helpers import logit


def report(deployment_id, runner, reason):
    """Keep installation proof intact. Journal a coordination failure only once."""
    from mojo.apps.edge.asyncjobs import _report

    try:
        if platform_deploy.record_diagnosis(
                deployment_id, runner,
                detail={"phase": "restart_handoff", "reason": reason}):
            _report(deployment_id,
                    f"deploy {deployment_id}: check the job worker restart on "
                    f"{runner} ({reason})", "Edge deploy restart handoff")
    except Exception:
        # An incident outage must not strand the engine on the previous release.
        logit.error(f"edge deploy {deployment_id}: restart handoff alert failed ({reason})")


def _retirement(deployment_id, sha, runner):
    """A queued push can wait behind our lease. A running successor cannot."""
    from mojo.apps.edge.models import PlatformDeployment
    from mojo.apps.jobs.models import Job

    row = platform_deploy.get(deployment_id)
    if (not row or row.sha != sha or runner not in (row.frozen_roster or [])
            or row.status in ("failed", "superseded")):
        return "refuse"
    if PlatformDeployment.objects.filter(
            created__gt=row.created, status__in=("canary", "fleet"),
            frozen_roster__contains=[runner]).exists():
        return "refuse"
    if Job.objects.filter(
            func=deploy.DEPLOY_NODE_JOB, status="running", started_at__gte=row.created,
            payload__runner=runner).exclude(payload__deployment=deployment_id).exists():
        return "refuse"
    lease = deploy.get_status()
    if lease:
        if (lease.get("deployment") == deployment_id and lease.get("sha") == sha
                and lease.get("state") == deploy.STATUS_DEPLOYING):
            return "stop"
        return "refuse"
    target = deploy.get_target() or {}
    if target and target.get("deployment") != deployment_id:
        return "refuse"
    return "drain"


def retire_without_lease(deployment_id, sha, runner, snapshot):
    return _drain_or_refuse(_retirement(deployment_id, sha, runner),
                            deployment_id, sha, runner, snapshot,
                            execution_context._current_shutdown())


def _drain_or_refuse(decision, deployment_id, sha, runner, snapshot, shutdown):
    """Only this engine can drain. Never ask jobman to stop an unowned PID."""
    from django.conf import settings

    if (decision == "drain"
            and readiness.published_api_update(snapshot, deployment_id, sha)
            and shutdown and not settings.DEBUG):
        shutdown()
        report(deployment_id, runner, "lease_lost_draining")
        return True
    report(deployment_id, runner, "retirement_refused")
    return False


def _stop_if_owned(fd, command, deployment_id, sha, runner, snapshot, shutdown):
    """Run in the retiring engine, still unprivileged, after the job returns."""
    try:
        decision = _retirement(deployment_id, sha, runner)
        if decision != "stop":
            _drain_or_refuse(decision, deployment_id, sha, runner, snapshot, shutdown)
            return
        # The detached shell keeps our open file description even if jobman
        # kills this process. The updater never gets this descriptor.
        result = subprocess.run(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, pass_fds=(fd,), start_new_session=True)
        if result.returncode:
            report(deployment_id, runner, "stop_failed")
    except Exception:
        report(deployment_id, runner, "stop_refused")
    finally:
        os.close(fd)
        connections.close_all()


def schedule_stop(fd, command, deployment_id, sha, runner, snapshot):
    """Transfer the guard to the delayed check before the job lets go of it."""
    shutdown = execution_context._current_shutdown()
    guard = os.dup(fd)
    try:
        timer = threading.Timer(2, _stop_if_owned, args=(
            guard, command, deployment_id, sha, runner, snapshot, shutdown))
        timer.daemon = True
        timer.start()
    except Exception:
        os.close(guard)
        report(deployment_id, runner, "scheduling_failed")
        raise
