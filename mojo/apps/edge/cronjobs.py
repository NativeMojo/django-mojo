"""
edge scheduled work.

A thin dispatcher, same shape as every other app's cronjobs module: publish and
return. The install itself is filesystem- and subprocess-bound and must not
occupy whatever process the cron matcher fires on.

**The sweep is what makes convergence a property rather than a hope.** The
broadcast in `services/certs.py` and the one this app publishes on a vhost
change are both best-effort: a node that was down, booted from an AMI, or had
its runner stopped never saw them. This timer is how it catches up without
anyone maintaining a node inventory.
"""

from mojo.decorators.cron import schedule
from mojo.apps import jobs
from mojo.helpers import logit
from mojo.helpers.settings import settings

logger = logit.get_logger("edge", "edge.log")


CONVERGE_JOB = "mojo.apps.edge.asyncjobs.converge"
EDGE_CHANNEL = "edge"


def converge_pools():
    return settings.get("EDGE_POOLS", ["default"], kind="list") or ["default"]


def converge_enabled():
    """Whether this deployment runs the vhost-convergence sweep at all.

    `get_static` (settings-file-only) on purpose: this is deploy-time posture,
    and a DB-writable `Setting` row must not be able to switch fleet
    convergence off. Default True — existing edge deployments see no change.
    Deployments that install this app ONLY for the fleet-deploy plane (the
    django-mojo-skeleton pattern: `deploy_node`, `migrate_locked`,
    `deploy_status`, the webhook) set it False so the sweep never publishes
    onto an `edge` channel none of their runners consume.
    """
    return bool(settings.get_static("EDGE_CONVERGE_ENABLED", True))


# The cron field values MUST be strings. `minutes=10` raises a TypeError inside
# the matcher and the job then silently never runs — see mojo/helpers/cron.py.
#
# Deliberately NOT per_node=True, despite converging per-node state. The
# fan-out lives in the publish below (broadcast=True), which reaches every
# runner from whichever node dispatches it. Marking the dispatcher per_node
# would have all N nodes each broadcast to all N runners — N² sweeps a cycle.
@schedule(minutes="*/10")
def converge_edge():
    """Queue a convergence sweep on every runner in the fleet."""
    if not converge_enabled():
        return "disabled"
    return jobs.publish(
        func=CONVERGE_JOB,
        payload={"pools": converge_pools()},
        channel=EDGE_CHANNEL,
        broadcast=True)


# Daily at 06:40 — warm the published-version cache. The Admin dashboard reads
# framework_version.status() on page load; without a warm cache the first
# operator of the day pays a live PyPI request inside a bounded collector.
@schedule(minutes="40", hours="6")
def warm_framework_version():
    from mojo.apps.edge.services import framework_version
    result = framework_version.status()
    return f"installed={result['installed']} latest={result['latest'] or 'unknown'}"


@schedule(minutes="*/5")
def reconcile_platform_deployments():
    """Resume a stranded target, request what was lost, close what was abandoned.

    Resume runs before the rest, deliberately: it is the only thing that can move
    a fleet whose deploy never started, and it reads the same rows the closer is
    about to age out. Reversed, the closer would mark the stranded attempt
    `unknown` and resume would find nothing to resume. The branch check comes
    between them: after resume, so a target that only lost its orchestrator is
    not requested twice. Its failure never stops the closer. Recovering a lost
    target comes first of all, because resume starts what it writes.
    """
    from mojo.apps.edge.services import deploy
    from mojo.apps.edge.services import deploy_head
    from mojo.apps.edge.services import platform_deploy
    recovered = _guarded("target recovery", deploy.recover_lost_target)
    sha = deploy.resume_stranded_target()
    head = _guarded("branch check", deploy.reconcile_branch_head)
    reconciled = platform_deploy.reconcile_stale()
    # Last, so it judges the attempts as this sweep leaves them.
    late = _guarded("lag report", deploy_head.report_lag)
    return (f"reconciled={reconciled} recovered={recovered or 'none'} "
            f"resumed={sha or 'none'} head={head} lag_incidents={late}")


def _guarded(name, func):
    try:
        return func()
    except Exception as err:
        logger.error(f"deploy {name} failed (error={type(err).__name__})")
        return "error"
