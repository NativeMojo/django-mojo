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


def report_status(deployment_id, sha, runner, snapshot):
    """True schedules the normal stop. False means this engine is draining."""
    try:
        if deploy.set_status(deploy.STATUS_DEPLOYING, sha, deployment_id=deployment_id):
            return True
    except Exception:
        # Redis may have applied the write and lost only the reply. A repeat
        # is safe only for our own still-migrating lease and fresh publication.
        report(deployment_id, runner, "status_unconfirmed")
        try:
            current = deploy.get_status() or {}
            if (current.get("deployment") == deployment_id and current.get("sha") == sha
                    and readiness.published_api_update(snapshot, deployment_id, sha)):
                if current.get("state") == deploy.STATUS_DEPLOYING:
                    return True
                if current.get("state") == deploy.STATUS_MIGRATING and deploy.set_status(
                        deploy.STATUS_DEPLOYING, sha, deployment_id=deployment_id):
                    return True
        except Exception:
            raise RuntimeError("could not confirm deployment status") from None
    try:
        decision = _retirement(deployment_id, sha, runner)
    except Exception:
        report(deployment_id, runner, "ownership_unknown")
        raise RuntimeError("cannot verify deployment owner") from None
    if _drain_or_refuse(decision, deployment_id, sha, runner, snapshot):
        return False
    raise RuntimeError("canary deploy no longer owns the armed lease")


def _cron_active():
    try:
        return subprocess.run(
            ["/usr/bin/systemctl", "is-active", "--quiet", "crond.service", "cron.service"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=5).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _drain_or_refuse(decision, deployment_id, sha, runner, snapshot, shutdown=None):
    """Only this engine can drain. Never ask jobman to stop an unowned PID."""
    from django.conf import settings

    if (decision == "drain" and not settings.DEBUG
            and readiness.published_api_update(snapshot, deployment_id, sha)
            and _cron_active()):
        if shutdown is not None:
            shutdown()
            draining = True
        else:
            draining = execution_context.request_engine_shutdown()
        if draining:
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
            ["/usr/bin/timeout", "-k", "3", "20", *command],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            pass_fds=(fd,), start_new_session=True, timeout=25)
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
