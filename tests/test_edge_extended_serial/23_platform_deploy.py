"""Split out of tests/test_edge/23_platform_deploy.py (maestro #1839).

These tests patch shared production surfaces (mojo.apps.jobs.publish /
get_runners_bounded, mojo.apps.jobs.manager.JobManager,
mojo.apps.incident.reporter) — process-global, so unsafe under the parallel
default tier.
"""

import os
import subprocess
import sys
import tempfile
import uuid
from contextlib import ExitStack, contextmanager
from datetime import timedelta
from pathlib import Path
from unittest import mock

from testit import helpers as th


SHA = "8" * 40


@th.django_unit_setup()
def setup_platform_deploy(opts):
    from mojo.apps.edge.models import PlatformDeployment
    from mojo.apps.edge.services import deploy
    PlatformDeployment.objects.all().delete()
    deploy.get_client().delete(deploy.TARGET_KEY, deploy.STATUS_KEY)


def _clean_deploy_state():
    from mojo.apps.edge.models import PlatformDeployment
    from mojo.apps.edge.services import deploy
    PlatformDeployment.objects.all().delete()
    deploy.get_client().delete(deploy.TARGET_KEY, deploy.STATUS_KEY)


def _attempt(status, roster=("edge-a-engine",)):
    from mojo.apps.edge.models import PlatformDeployment
    return PlatformDeployment.objects.create(
        sha=SHA, actor="test", source="test", request_key=str(uuid.uuid4()),
        frozen_roster=list(roster), status=status, transitions=[])


_SAME_AS_CHANNEL = object()


def _node_job(deployment, channel=None, status="running", runner_id=None,
              payload_runner=_SAME_AS_CHANNEL):
    """A `deploy_node` job as the orchestrator publishes it, plus the in-flight
    ZSET entry the engine would normally remove when the job ends.

    `channel` defaults to this box's runner id — that is what a row belonging
    to this node looks like — and `runner_id` defaults to the channel, since
    the orchestrator publishes to the target runner's own channel and the
    engine that claims the row stamps its own id. All three of channel,
    `runner_id` and `payload["runner"]` are separable so each matcher can be
    exercised alone; `payload_runner=None` publishes a row from BEFORE the
    payload carried a runner, which is what the compatibility match exists
    for."""
    from mojo.apps.jobs.adapters import get_adapter
    from mojo.apps.jobs.keys import JobKeys
    from mojo.apps.jobs.models import Job
    from mojo.apps.edge.services import deploy

    if channel is None:
        channel = deploy.local_runner_id()
    payload = {"sha": SHA, "deployment": str(deployment)}
    if payload_runner is _SAME_AS_CHANNEL:
        payload_runner = channel
    if payload_runner is not None:
        payload["runner"] = payload_runner
    job = Job.objects.create(
        id=uuid.uuid4().hex, channel=channel, func=deploy.DEPLOY_NODE_JOB,
        status=status, runner_id=channel if runner_id is None else runner_id,
        payload=payload)
    get_adapter().zadd(JobKeys().processing(channel), {job.id: 1})
    return job


def _clean_node_jobs():
    from mojo.apps.jobs.models import Job, JobEvent
    from mojo.apps.edge.services import deploy

    JobEvent.objects.filter(job__func=deploy.DEPLOY_NODE_JOB).delete()
    Job.objects.filter(func=deploy.DEPLOY_NODE_JOB).delete()


@th.django_unit_test("API and specialized deploy channels freeze one typed roster")
def test_exact_edge_roster(opts):
    from mojo.apps.edge.services import platform_deploy
    api_rows = [
        {"runner_id": "edge-b-engine", "alive": True},
        {"runner_id": "edge-a-engine", "alive": True},
        {"runner_id": "dead-engine", "alive": False},
    ]
    specialized_rows = [
        {"runner_id": "sites-engine", "alive": True},
        {"runner_id": "edge-b-engine", "alive": True},
    ]
    with mock.patch(
            "mojo.apps.jobs.get_runners_bounded",
            side_effect=lambda **kw: api_rows if kw["channel"] == "edge"
            else specialized_rows) as get_runners:
        roster, api = platform_deploy.edge_roster(with_api=True)
    th.assert_eq(roster, ["edge-a-engine", "edge-b-engine", "sites-engine"],
                 "the webhook must freeze both deployment cohorts")
    th.assert_eq(api, ["edge-a-engine", "edge-b-engine"],
                 "a duplicate specialized consumer remains classified API")
    th.assert_eq([call.kwargs["channel"] for call in get_runners.call_args_list],
                 ["edge", "platform-deploy"],
                 "roster discovery must use only the two fixed channels")


@th.django_unit_test("edge roster overflow fails closed instead of omitting nodes")
def test_edge_roster_overflow(opts):
    from mojo.apps.edge.services import platform_deploy
    with mock.patch(
            "mojo.apps.jobs.get_runners_bounded",
            side_effect=RuntimeError("runner_roster_overflow")):
        with th.assert_raises(RuntimeError):
            platform_deploy.edge_roster()


@th.django_unit_test("creation preserves a 33-of-128 API cohort without sanitizer truncation")
def test_full_api_cohort_is_persisted(opts):
    from mojo.apps.edge.services import platform_deploy

    api = [f"api-{index:03d}-engine" for index in range(33)]
    specialized = [f"sites-{index:03d}-engine" for index in range(95)]
    roster = api + specialized
    with mock.patch.object(
            platform_deploy, "edge_roster", return_value=(roster, api)):
        row, replayed = platform_deploy.create(
            "e" * 40, actor="typed-roster-test", source="test")
    th.assert_true(not replayed, "a fresh typed roster unexpectedly replayed")
    th.assert_eq(len(row.frozen_roster), 128,
                 "the bounded union lost specialized runners")
    th.assert_eq(row.detail.get("api_roster"), api,
                 "the generic detail sanitizer truncated the migration cohort")


@th.django_unit_test("resume_stranded_target republishes exactly one wedged deploy")
def test_resume_stranded_target(opts):
    """The TTL wedge: something armed the lease and died before publishing an
    orchestrator. The target is recorded, the row says `requested`, and
    nothing was ever going to move it — the fleet sat on the old commit until
    a human pushed again."""
    from mojo.apps.edge.services import deploy

    # Nothing armed, target names a `requested` row: resume it.
    _clean_deploy_state()
    stranded = _attempt("requested")
    deploy.set_target(SHA, actor="test", deployment_id=stranded.pk)
    with mock.patch("mojo.apps.jobs.publish") as publish:
        resumed = deploy.resume_stranded_target()
    th.assert_eq(resumed, SHA, f"the stranded target must be resumed, got {resumed!r}")
    th.assert_eq(publish.call_count, 1,
                 f"exactly one orchestrate must be republished, got {publish.call_args_list!r}")
    th.assert_eq(publish.call_args.kwargs["func"], deploy.DEPLOY_ORCHESTRATE_JOB,
                 f"the republished job must be the orchestrator, got {publish.call_args!r}")
    th.assert_eq(publish.call_args.kwargs["payload"],
                 {"sha": SHA, "deployment": str(stranded.pk)},
                 f"the republish must carry the stranded attempt, got {publish.call_args!r}")
    th.assert_eq(publish.call_args.kwargs["max_retries"], 0,
                 "a redelivered orchestrator would double-drive the protocol")
    th.assert_true(publish.call_args.kwargs.get("expires_in"),
                   "the republished orchestrate must expire like any deploy job")
    status = deploy.get_status()
    th.assert_true(status and status["deployment"] == str(stranded.pk),
                   f"resuming must claim the lease atomically, got {status!r}")
    stranded.refresh_from_db()
    th.assert_eq(stranded.transitions[-1]["detail"]["reason"], "stranded_target",
                 f"the resume must be journalled, got {stranded.transitions[-1]!r}")

    # The claim is what stops a second sweep (or a second node) republishing.
    with mock.patch("mojo.apps.jobs.publish") as publish:
        th.assert_eq(deploy.resume_stranded_target(), None,
                     "a resumed deploy must not be resumed again while it runs")
    th.assert_eq(publish.call_count, 0,
                 f"the live lease must stop a duplicate republish, got {publish.call_args_list!r}")

    # A row that is already past `requested` is not stranded, it is running.
    _clean_deploy_state()
    running = _attempt("canary")
    deploy.set_target(SHA, actor="test", deployment_id=running.pk)
    with mock.patch("mojo.apps.jobs.publish") as publish:
        th.assert_eq(deploy.resume_stranded_target(), None,
                     "an attempt past `requested` is in flight, not stranded")
    th.assert_eq(publish.call_count, 0, "a canary-stage attempt must not be republished")

    # Neither is a terminal one.
    _clean_deploy_state()
    done = _attempt("failed")
    deploy.set_target(SHA, actor="test", deployment_id=done.pk)
    with mock.patch("mojo.apps.jobs.publish") as publish:
        th.assert_eq(deploy.resume_stranded_target(), None,
                     "a terminal attempt must never be republished")
    th.assert_eq(publish.call_count, 0, "a closed attempt must not be republished")
    _clean_deploy_state()


@th.django_unit_test(
    "post-restart finalizer clears exact terminal owners and resumes one successor")
def test_post_restart_finalizer_and_successor_resume(opts):
    from mojo.apps.edge.models import PlatformDeployment
    from mojo.apps.edge.services import deploy, platform_deploy, readiness

    _clean_deploy_state()
    runner = deploy.local_runner_id()
    finished = _attempt(PlatformDeployment.STATUS_VERIFIED, roster=(runner,))
    platform_deploy.evidence(
        finished.pk, runner, deploy.STATUS_DEPLOYING,
        proof={"platform_deployment": str(finished.pk), "platform_sha": SHA})
    deploy.arm_status(SHA, deployment_id=finished.pk)
    deploy.set_status(deploy.STATUS_DEPLOYING, SHA, deployment_id=finished.pk)

    successor = PlatformDeployment.objects.create(
        sha="9" * 40, actor="test", source="test", request_key=str(uuid.uuid4()),
        frozen_roster=[runner], status=PlatformDeployment.STATUS_REQUESTED,
        transitions=[])
    deploy.set_target(successor.sha, actor="next", deployment_id=successor.pk)
    proof = {"platform_deployment": str(finished.pk), "platform_sha": SHA}
    with mock.patch.object(readiness, "local_node_proof", return_value=proof), \
         mock.patch("mojo.apps.jobs.publish") as publish:
        result = platform_deploy.finalize_post_restart()
        again = platform_deploy.finalize_post_restart()

    th.assert_eq(result, str(finished.pk),
                 f"the exact terminal owner was not finalized: {result!r}")
    th.assert_eq(again, None,
                 f"a second startup finalized or resumed twice: {again!r}")
    finished.refresh_from_db()
    th.assert_eq(finished.status, PlatformDeployment.STATUS_CONVERGED,
                 f"matching restarted proof did not converge: {finished.status}")
    status = deploy.get_status()
    th.assert_eq((status or {}).get("deployment"), str(successor.pk),
                 f"the successor was not armed after exact cleanup: {status!r}")
    th.assert_eq(publish.call_count, 1,
                 f"the successor must publish exactly once: {publish.call_args_list!r}")
    th.assert_eq(publish.call_args.kwargs["payload"],
                 {"sha": successor.sha, "deployment": str(successor.pk)},
                 f"the successor publish carried the wrong attempt: {publish.call_args!r}")
    _clean_deploy_state()


@contextmanager
def _local_canary(peers=(), published=True):
    """Real deployment, lease and target. No host manifests or actual dispatch."""
    from django.conf import settings
    from mojo.apps.edge.services import deploy, readiness
    from mojo.apps.jobs.models import Job

    _clean_deploy_state()
    runner = deploy.local_runner_id()
    row = _attempt("canary", (runner, *peers))
    row.detail = {"api_roster": [runner]}
    row.framework_version = "1.47.2"
    row.save(update_fields=["detail", "framework_version"])
    owner = str(row.pk)
    deploy.set_target(SHA, deployment_id=owner)
    th.assert_true(deploy.arm_status(SHA, deployment_id=owner), "arm the local canary")
    outcome = {"deployment": owner, "sha": SHA, "node_type": "api", "status": "completed"}
    proof = {"platform_deployment": owner, "platform_sha": SHA, "node_type": "api"}
    try:
        with tempfile.TemporaryDirectory() as root, \
             mock.patch.object(settings, "VAR_ROOT", Path(root)), \
             mock.patch.object(readiness, "_read_deploy_outcome",
                               return_value=outcome if published else {}), \
             mock.patch.object(readiness, "local_node_proof", return_value=proof), \
             th.capture_publishes(lambda call: call["func"] in (
                 deploy.DEPLOY_NODE_JOB, deploy.DEPLOY_ORCHESTRATE_JOB)) as calls:
            yield row, runner, calls
    finally:
        Job.objects.filter(func=deploy.DEPLOY_NODE_JOB, payload__deployment=owner).delete()
        _clean_deploy_state()


def _running_job(row, runner):
    from django.utils import timezone
    from mojo.apps.edge.services import deploy
    from mojo.apps.jobs.models import Job

    return Job.objects.create(
        id=uuid.uuid4().hex, func=deploy.DEPLOY_NODE_JOB, status="running",
        channel=runner, runner_id=runner, started_at=timezone.now(),
        payload={"deployment": str(row.pk), "sha": SHA, "runner": runner,
                 "api_cohort": True, "migrate": True})


@th.django_unit_test("the last inherited descriptor keeps a handoff live until process death")
def test_handoff_child_exit(opts):
    from mojo.apps.edge.services import deploy, platform_deploy, readiness

    with _local_canary() as (row, runner, calls), ExitStack() as cleanup:
        job = _running_job(row, runner)
        with platform_deploy.local_handoff(row.pk) as fd:
            inode = os.fstat(fd).st_ino
            th.assert_true(not os.get_inheritable(fd), "ordinary exec must drop the guard")
            child = cleanup.enter_context(subprocess.Popen(
                [sys.executable, "-c", "import os; os.read(0, 1); os._exit(0)"],
                pass_fds=(fd,), stdin=subprocess.PIPE))

        with th.assert_raises(BlockingIOError), platform_deploy.local_handoff(row.pk):
            pass
        platform_deploy.reconcile_stale()
        row.refresh_from_db()
        job.refresh_from_db()
        th.assert_eq((row.status, row.node_evidence, job.status,
                      deploy.get_status()["deployment"], readiness._read_deploy_outcome.call_count),
                     ("canary", [], "running", str(row.pk), 0),
                     "the detached child must exclude even the outcome reader")
        child.stdin.close()
        th.assert_eq(child.wait(timeout=5), 0, "the last guard holder exited")
        platform_deploy.reconcile_stale()
        row.refresh_from_db()
        job.refresh_from_db()
        th.assert_eq((row.status, job.status, deploy.get_status(), calls),
                     ("converged", "completed", None, []),
                     "a dead guarded parent cannot be kept alive by its orphaned job")
        with platform_deploy.local_handoff(uuid.uuid4()) as fd:
            th.assert_eq(os.fstat(fd).st_ino, inode, "all attempts use one stable inode")


@th.django_unit_test("the callback-only fallback waits for a guarded parent")
def test_handoff_terminal_lease(opts):
    from mojo.apps.edge.services import deploy, platform_deploy

    with _local_canary(published=False) as (row, runner, _):
        platform_deploy.evidence(row.pk, runner, "deploying")
        deploy.set_status(deploy.STATUS_DEPLOYING, SHA, deployment_id=row.pk)
        with platform_deploy.local_handoff(row.pk):
            th.assert_eq(platform_deploy.finalize_post_restart(), None,
                         "terminal intent alone must not close a live parent")
            th.assert_eq(deploy.get_status()["deployment"], str(row.pk),
                         "the callback must keep its lease through restart scheduling")
        th.assert_eq(platform_deploy.finalize_post_restart(), str(row.pk),
                     "without a manifest, terminal intent and matching proof still recover")
        row.refresh_from_db()
        th.assert_eq((row.status, deploy.get_status()), ("converged", None),
                     "the replacement closes the exact terminal lease")


@th.django_unit_test("callback-only mixed deployments need exact local API proof before peer release")
def test_handoff_mixed_terminal_lease(opts):
    from mojo.apps.edge.services import deploy, platform_deploy, readiness

    with _local_canary(peers=("sites-engine",), published=False) as (row, runner, calls):
        platform_deploy.evidence(row.pk, runner, "deploying")
        deploy.set_status(deploy.STATUS_DEPLOYING, SHA, deployment_id=row.pk)
        with platform_deploy.local_handoff(row.pk):
            assert platform_deploy.finalize_post_restart() is None
        with mock.patch.object(readiness, "local_node_proof", return_value={
                "platform_sha": SHA, "platform_deployment": str(row.pk), "node_type": "sites"}):
            assert platform_deploy.finalize_post_restart() is None
        assert not calls
        assert platform_deploy.finalize_post_restart() == str(row.pk)
        assert platform_deploy.finalize_post_restart() is None
        row.refresh_from_db()
        assert row.status == "fleet" and deploy.get_status() is None
        assert [call["channel"] for call in calls] == ["sites-engine"]


@th.django_unit_test("failure and expiry sweeps spare only the guarded canary")
def test_handoff_stale_ownership(opts):
    from django.utils import timezone
    from mojo.apps.edge.models import PlatformDeployment
    from mojo.apps.edge.services import deploy, platform_deploy

    with _local_canary(peers=("sites-engine",), published=False) as (row, runner, calls):
        other = _attempt("canary", (runner,))
        past = timezone.now() - timedelta(seconds=max(60, deploy.status_ttl()) + 60)
        PlatformDeployment.objects.filter(pk__in=[row.pk, other.pk]).update(modified=past)
        deploy.set_status(deploy.STATUS_FAILED, SHA, deployment_id=row.pk)
        with platform_deploy.local_handoff(row.pk):
            th.assert_eq(platform_deploy.reconcile_stale(), 1, "expire only the unrelated row")
            row.refresh_from_db()
            other.refresh_from_db()
            th.assert_eq((row.status, other.status, deploy.get_status()["deployment"]),
                         ("canary", "unknown", str(row.pk)), "leave a busy failed lease intact")
            deploy.clear_status(row.pk)
            th.assert_eq(platform_deploy.reconcile_stale(), 0,
                         "a vanished lease cannot age out the guarded canary")
        th.assert_eq(platform_deploy.reconcile_stale(), 1, "expiry resumes once the parent exits")
        row.refresh_from_db()
        th.assert_eq((row.status, calls), ("unknown", []), "no proof means no fleet release")


@th.django_unit_test("an old parent receives bounded running and closed-job grace")
def test_legacy_handoff_grace(opts):
    from django.utils import timezone
    from mojo.apps.edge.services import deploy, platform_deploy

    with _local_canary() as (row, runner, _):
        job = _running_job(row, runner)
        th.assert_eq(platform_deploy.finalize_post_restart(), None,
                     "the scheduler must spare an old engine's running job")
        th.assert_eq(platform_deploy.close_handoff_job(row.pk), 1,
                     "the old callback can finish its job before the parent returns")
        deploy.set_status(deploy.STATUS_DEPLOYING, SHA, deployment_id=row.pk)
        platform_deploy.evidence(row.pk, runner, "deploying")
        th.assert_eq(platform_deploy.finalize_post_restart(), None,
                     "neither outcome nor terminal fallback may bypass callback grace")
        th.assert_eq(deploy.get_status()["deployment"], str(row.pk), "keep the parent lease")
        job.refresh_from_db()
        th.assert_eq(platform_deploy.finalize_post_restart(
            engine_started_at=job.finished_at + timedelta(seconds=1)), str(row.pk),
            "a known replacement can finalize immediately")

    for status in ("running", "completed"):
        with _local_canary() as (row, runner, _):
            job = _running_job(row, runner)
            job.status = status
            job.started_at = timezone.now() - timedelta(seconds=deploy.SCRIPT_TIMEOUT + 121)
            if status == "completed":
                job.finished_at = timezone.now() - timedelta(seconds=16)
            job.save(update_fields=["status", "started_at", "finished_at"])
            th.assert_eq(platform_deploy.finalize_post_restart(), str(row.pk),
                         f"an abandoned {status} job cannot hold the deployment forever")


@th.django_unit_test("only published local intent for this deployment can delay adoption")
def test_legacy_handoff_exact_runner(opts):
    from mojo.apps.edge.services import deploy, platform_deploy

    with _local_canary(published=False) as (row, runner, _):
        other = _attempt("canary", (runner,))
        _running_job(other, runner)
        foreign = _running_job(row, "other-engine")
        foreign.runner_id = runner
        foreign.save(update_fields=["runner_id"])
        platform_deploy.evidence(row.pk, runner, "deploying")
        deploy.set_status(deploy.STATUS_DEPLOYING, SHA, deployment_id=row.pk)
        try:
            th.assert_eq(platform_deploy.finalize_post_restart(), str(row.pk),
                         "neither the claimant nor another UUID can hold the local lease")
        finally:
            from mojo.apps.jobs.models import Job
            Job.objects.filter(payload__deployment=str(other.pk)).delete()


@th.django_unit_test("only the mixed canary transition winner publishes peers")
def test_mixed_handoff_winner(opts):
    from mojo.apps.edge.services import deploy, platform_deploy

    with _local_canary(peers=("sites-engine",)) as (row, runner, calls):
        real_transition = platform_deploy.transition

        def lose_race(owner, status, *args, **kwargs):
            if status == "fleet":
                real_transition(owner, "fleet", expected=["canary"])
            return real_transition(owner, status, *args, **kwargs)

        with mock.patch.object(platform_deploy, "transition", side_effect=lose_race):
            platform_deploy.finalize_post_restart()
        th.assert_eq((calls, deploy.get_status()["deployment"]), ([], str(row.pk)),
                     "the loser must leave the winner's work and lease alone")

    with _local_canary(peers=("sites-engine",)) as (row, runner, calls):
        platform_deploy.finalize_post_restart()
        platform_deploy.finalize_post_restart()
        row.refresh_from_db()
        th.assert_eq((row.status, deploy.get_status(), len(calls)), ("fleet", None, 1),
                     "repeated finalization releases one peer once")
        th.assert_eq((calls[0]["channel"], calls[0]["payload"]["api_cohort"]),
                     ("sites-engine", False), "release only the specialized peer")


@th.django_unit_test("a moved mixed target hands over without sending stale peer jobs")
def test_mixed_handoff_replaced(opts):
    from mojo.apps.edge.services import deploy, platform_deploy

    for armed in (False, True):
        with _local_canary(peers=("sites-engine",)) as (row, runner, calls):
            successor = _attempt("requested", (runner,))
            deploy.set_target(SHA, deployment_id=successor.pk)
            if armed:
                deploy.arm_status(SHA, deployment_id=successor.pk, force=True)
            platform_deploy.finalize_post_restart()
            row.refresh_from_db()
            th.assert_eq((row.status, deploy.get_status()["deployment"]),
                         ("superseded", str(successor.pk)),
                         "the newer same-SHA owner keeps or wins the lease")
            th.assert_eq([(call["func"], call["payload"]["deployment"]) for call in calls],
                         [] if armed else [(deploy.DEPLOY_ORCHESTRATE_JOB, str(successor.pk))],
                         "only a queued successor needs an orchestrator, never a stale peer")
    with _local_canary(peers=("sites-engine",)) as (row, runner, calls):
        deploy.get_client().delete(deploy.TARGET_KEY)
        platform_deploy.finalize_post_restart()
        th.assert_eq(calls, [], "an absent target authorizes no peer release")
        deploy.clear_status(row.pk)
        from django.utils import timezone
        row.modified = timezone.now() - timedelta(seconds=max(60, deploy.status_ttl()) + 60)
        type(row).objects.filter(pk=row.pk).update(modified=row.modified)
        platform_deploy.reconcile_stale()
        row.refresh_from_db()
        th.assert_eq(row.status, "unknown", "repeated proof cannot keep a stranded canary live")


@th.django_unit_test("an empty frozen roster cannot fall back to the local node")
def test_empty_roster_fails_closed(opts):
    from mojo.apps.edge import asyncjobs
    from mojo.apps.edge.services import deploy, platform_deploy
    with mock.patch("mojo.apps.jobs.get_runners_bounded", return_value=[]):
        row, _ = platform_deploy.create(SHA, source="test")
    assert row.status == "failed"
    assert row.detail["reason"] == "roster_unavailable"
    deploy.set_target(SHA, deployment_id=row.pk)
    deploy.arm_status(SHA, deployment_id=row.pk)
    job = mock.Mock(payload={"deployment": str(row.pk)}, runner_id="local-engine")
    incident = mock.Mock(pk=1818)
    with mock.patch(
            "mojo.apps.incident.reporter.report_event", return_value=incident), \
         mock.patch("mojo.apps.jobs.publish") as publish:
        result = asyncjobs.deploy_orchestrate(job)
    assert result == f"not_started:{SHA}"
    assert not publish.called
    row.refresh_from_db()
    assert row.status == "failed"
    _clean_deploy_state()


@th.django_unit_test("publish failure is durable and contains no provider detail")
def test_publish_failure_durable(opts):
    from mojo.apps.edge.models import PlatformDeployment
    from mojo.apps.edge.services import deploy
    with mock.patch("mojo.apps.jobs.get_runners_bounded", return_value=[{
            "runner_id": "edge-engine", "alive": True}]), \
         mock.patch("mojo.apps.jobs.publish", side_effect=RuntimeError("redis password=secret")):
        with th.assert_raises(RuntimeError):
            deploy.request_deploy(SHA, actor="test", source="test")
    row = PlatformDeployment.objects.latest("created")
    assert row.status == "failed"
    assert "secret" not in str(row.transitions).lower()
    assert row.transitions[-1]["detail"]["reason"] == "orchestrator_publish_failed"


@th.django_unit_test("runner roster failure is durable and fails closed")
def test_roster_failure_durable(opts):
    from mojo.apps.edge.models import PlatformDeployment
    from mojo.apps.edge.services import deploy
    with mock.patch(
            "mojo.apps.jobs.get_runners_bounded",
            side_effect=RuntimeError("password=roster-sentinel")):
        with th.assert_raises(deploy.DeploymentCoordinationError):
            deploy.request_deploy(SHA, actor="test", source="test")
    row = PlatformDeployment.objects.latest("created")
    assert row.status == "failed" and row.finished is not None
    assert row.detail == {"reason": "roster_unavailable"}
    assert "roster-sentinel" not in str(row.transitions)


@th.django_unit_test("verification refuses proof for another deployment UUID")
def test_verify_uuid_mismatch(opts):
    from mojo.apps.edge.services import platform_deploy
    with mock.patch("mojo.apps.jobs.get_runners_bounded", return_value=[{
            "runner_id": "edge-a-engine", "alive": True}]):
        row, _ = platform_deploy.create(SHA, source="test")
    row.frozen_roster = ["edge-a-engine"]
    row.save(update_fields=["frozen_roster"])
    response = {"status": "success", "result": {
        "platform_sha": SHA,
        "platform_deployment": str(uuid.uuid4()),
    }}
    with mock.patch(
            "mojo.apps.jobs.manager.JobManager.execute_on_runner",
            return_value=response):
        result = platform_deploy.verify(row.pk)
    assert result.status == "unknown"
    assert result.node_evidence[0]["state"] == "unavailable"


@th.django_unit_test("verify() preserves the terminal failure diagnosis")
def test_verify_preserves_diagnosis(opts):
    """The headline regression (item 2225): node_evidence is latest-per-runner,
    so an Admin clicking Verify on a FAILED deploy used to replace the only
    copy of the failure (phase + stderr tail) with `unavailable` — destroying
    the evidence the button was pressed to inspect. The immutable `diagnosis`
    journal is what must survive that."""
    from mojo.apps.edge.services import platform_deploy

    _clean_deploy_state()
    with mock.patch("mojo.apps.jobs.get_runners_bounded", return_value=[{
            "runner_id": "edge-a-engine", "alive": True}]):
        row, _ = platform_deploy.create(SHA, source="test")
    th.assert_true(platform_deploy.evidence(
        row.pk, "edge-a-engine", "failed",
        detail={"phase": "post_deploy_migrate",
                "stderr_tail": ["FATAL: migration command refused schema drift"]}),
        "the frozen-roster runner's failure report must land")
    platform_deploy.transition(
        row.pk, "failed", {"phase": "post_deploy_migrate", "source": "node_report"})

    with mock.patch(
            "mojo.apps.jobs.manager.JobManager.execute_on_runner",
            return_value=None):
        result = platform_deploy.verify(row.pk)

    th.assert_eq(result.node_evidence[0]["state"], "unavailable",
                 "verify must still record the live observation it made")
    th.assert_eq(result.status, "failed",
                 f"verify must never move a terminal row, got {result.status}")
    entries = [item for item in (result.diagnosis or [])
               if isinstance(item, dict)]
    th.assert_true(entries,
                   "verify() destroyed the terminal failure diagnosis")
    first = entries[0]
    th.assert_eq(first.get("kind"), "failure",
                 f"the first diagnosis entry must be the failure, got {first!r}")
    th.assert_eq(first.get("runner"), "edge-a-engine",
                 f"the diagnosis must name the failed runner, got {first!r}")
    detail = first.get("detail") or {}
    th.assert_eq(detail.get("phase"), "post_deploy_migrate",
                 f"the failure phase must survive verify, got {detail!r}")
    th.assert_eq(detail.get("stderr_tail"),
                 ["FATAL: migration command refused schema drift"],
                 f"the stderr tail must survive verify, got {detail!r}")
    th.assert_true(first.get("at"),
                   f"the diagnosis entry must carry its timestamp, got {first!r}")
    _clean_deploy_state()


@th.django_unit_test("a jobs-plane failure never propagates out of the handoff")
def test_close_handoff_job_swallows_failures(opts):
    """It runs on the deploy callback and on the rollback report. Neither may
    be blocked by a Redis or jobs problem — the same rule the incident
    reporter follows."""
    from mojo.apps.jobs.manager import JobManager
    from mojo.apps.edge.services import platform_deploy

    _clean_deploy_state()
    _clean_node_jobs()
    row = _attempt("canary")
    _node_job(row.pk)

    with mock.patch.object(JobManager, "release_inflight",
                           side_effect=RuntimeError("redis is down")):
        closed = platform_deploy.close_handoff_job(row.pk, "completed")

    th.assert_eq(closed, 0,
                 f"a failed handoff reports nothing closed rather than "
                 f"raising, got {closed}")
    _clean_node_jobs()
    _clean_deploy_state()


# ---------------------------------------------------------------------------
# Moved from tests/test_edge/23_platform_deploy.py (maestro #2558): these two
# assert the CONNECTION wiring itself, which is only observable by patching
# mojo.helpers.redis.get_bounded_connection / the redis client's settings
# singleton — process-global, so unsafe under the parallel default tier. The
# fail-closed discovery semantics stay in the default module through the
# `client=` seam on JobManager.get_runners_bounded.
# ---------------------------------------------------------------------------


@th.django_unit_test("bounded runner discovery ignores unrelated Redis keyspace size")
def test_bounded_runner_discovery_does_not_scan_global_keyspace(opts):
    import json
    from django.utils import timezone
    from mojo.apps.jobs.manager import JobManager

    client = mock.MagicMock()
    client.__enter__.return_value = client
    client.zcount.return_value = 0
    client.zrangebyscore.return_value = [b"mv1-engine", b"mv2-engine"]
    client.scan.side_effect = AssertionError(
        "runner discovery must not scan the shared Redis keyspace")
    pipe = client.pipeline.return_value
    pipe.execute.return_value = [json.dumps({
        "runner_id": name, "channels": ["edge"],
        "last_heartbeat": timezone.now().isoformat(),
    }) for name in ("mv1-engine", "mv2-engine")]
    manager = JobManager()
    with mock.patch(
            "mojo.helpers.redis.get_bounded_connection",
            return_value=client) as get_connection:
        rows = manager.get_runners_bounded(
            "edge", limit=2, max_scan_pages=1)
    assert [row["runner_id"] for row in rows] == [
        "mv1-engine", "mv2-engine"], \
        "dedicated roster lookup did not return both healthy edge runners"
    assert not client.scan.called, \
        "runner discovery still depends on unrelated Redis keyspace pages"
    assert get_connection.call_args.kwargs["read_from_replicas"] is False, \
        "fleet safety discovery allowed a replica-lagged roster read"
    assert client.zrangebyscore.call_args.args[0].endswith(
        "runner_registry:edge"), \
        "edge discovery read a global rather than channel-specific index"


@th.django_unit_test("bounded Redis safety reads can require the cluster primary")
def test_bounded_connection_primary_override(opts):
    from mojo.helpers.redis import client as redis_client

    def setting(name, default=None):
        if name == "REDIS_CLUSTER":
            return True
        if name == "REDIS_READ_FROM_REPLICAS":
            return "1"
        return default

    with mock.patch.object(redis_client.settings, "get_static",
                           side_effect=setting), \
         mock.patch.object(redis_client.RedisCluster,
                           "from_url") as from_url:
        redis_client.get_bounded_connection(read_from_replicas=False)
    assert from_url.call_args.kwargs["read_from_replicas"] is False, \
        "explicit primary-only safety read inherited replica settings"
