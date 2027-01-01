"""Exercise real canary leases and callbacks without changing the host."""
import io
import json
import os
import subprocess
import tempfile
import uuid
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from testit import helpers as th


SHA = "a" * 40


@contextmanager
def _canary(mixed=False):
    from django.utils import timezone
    from mojo.apps.edge import asyncjobs
    from mojo.apps.edge.models import PlatformDeployment
    from mojo.apps.edge.services import deploy, readiness
    from mojo.apps.jobs.models import Job

    runner = deploy.local_runner_id()
    row = PlatformDeployment.objects.create(
        sha=SHA, status="canary", frozen_roster=[runner, "peer-engine"] if mixed else [runner],
        detail={"api_roster": [runner]}, actor="test", source="test",
        framework_version="1.47.2", request_key=str(uuid.uuid4()), transitions=[])
    owner = str(row.pk)
    payload = dict(runner=runner, deployment=owner, sha=SHA, framework="1.47.2",
                   migrate=True, api_cohort=True)
    job = Job.objects.create(
        id=uuid.uuid4().hex, channel=runner, runner_id=runner, status="running",
        started_at=timezone.now(), func=deploy.DEPLOY_NODE_JOB, payload=payload)
    try:
        deploy.set_target(SHA, actor="test", deployment_id=row.pk)
        assert deploy.arm_status(SHA, deployment_id=row.pk, force=True), "test lease was not armed"
        with tempfile.TemporaryDirectory() as root, \
                mock.patch.dict(os.environ, {"MOJO_DEPLOY_IDENTITY_READY": "3"}), \
                mock.patch.object(deploy, "deploy_script_argv", return_value=["test-update"]), \
                mock.patch.object(deploy, "_run") as script, \
                mock.patch.multiple(readiness, IDENTITY_ROOT=Path(root), OUTCOME_ROOT=Path(root)), \
                mock.patch("mojo.apps.incident.reporter.report_event",
                           return_value=SimpleNamespace(pk=1)) as incident, \
                mock.patch.object(asyncjobs, "_publish_deploy_node") as dispatch:
            yield SimpleNamespace(
                row=row, job=job, runner=runner, owner=owner, folder=Path(root),
                script=script, incident=incident, dispatch=dispatch)
    finally:
        deploy.clear_status(row.pk)
        deploy.get_client().delete(deploy.TARGET_KEY)
        job.delete()
        row.delete()


def _publish(canary):
    identity = dict(sha=SHA, deployment=canary.owner, node_type="api")
    (canary.folder / "deploy_outcome.json").write_text(json.dumps(
        dict(identity, schema=1, status="completed", detail="")))
    (canary.folder / "deploy_identity.json").write_text(json.dumps(dict(identity, schema=3)))


def _callback(canary):
    from mojo.apps.edge.management.commands.deploy_status import Command

    try:
        Command(stdout=io.StringIO(), stderr=io.StringIO()).handle(
            action="set", state="deploying", sha=SHA, deployment=canary.owner)
    except SystemExit as exc:
        return exc.code
    return 0


@th.django_unit_test("Sweeps after publication and before the parent write cannot steal a restart")
def test_published_canary(opts):
    from mojo.apps.edge import asyncjobs
    from mojo.apps.edge.services import deploy, platform_deploy

    original_cas = deploy.set_status
    for timing in ("control", "before callback", "after callback", "parent only", "mixed"):
        with _canary(mixed=timing == "mixed") as c:
            sweeps = []

            def sweep():
                c.job.refresh_from_db()
                sweeps.append(c.job.status)
                platform_deploy.reconcile_stale()
                c.row.refresh_from_db()
                assert c.row.status in ("canary", "verified"), (timing, c.row.status)
                assert (deploy.get_status() or {}).get("deployment") == c.owner, timing
                assert not c.dispatch.called, timing

            def script(argv):
                _publish(c)
                if timing in ("before callback", "mixed"):
                    sweep()
                if timing != "parent only":
                    assert _callback(c) == 0, timing
                return subprocess.CompletedProcess(argv, 0, "", "")

            def cas(state, *args, **kwargs):
                sweep()
                return original_cas(state, *args, **kwargs)

            def update(argv):
                result = script(argv)
                if timing in ("after callback", "parent only"):
                    # Only intercept the parent write, never the callback's.
                    status.side_effect = cas
                return result

            c.script.side_effect = update
            with mock.patch.object(deploy, "set_status", side_effect=original_cas) as status, \
                    mock.patch.object(asyncjobs, "_recycle_engine_after_return") as recycle:
                assert asyncjobs.deploy_node(c.job) == f"completed:{SHA}"
            expected = [] if timing == "control" else [
                "completed" if timing == "after callback" else "running"]
            assert sweeps == expected, (timing, sweeps)
            assert recycle.call_count == 1 and not c.incident.called, timing
            assert not c.dispatch.called, timing
            platform_deploy.reconcile_stale()
            platform_deploy.reconcile_stale()
            c.row.refresh_from_db()
            assert c.row.status == ("fleet" if timing == "mixed" else "converged")
            assert c.dispatch.call_count == int(timing == "mixed")
            assert deploy.get_status() is None


@contextmanager
def _engine(c, debug=False):
    """Capture the delay and the privileged stop. No timer or host command runs."""
    from django.conf import settings
    from mojo.apps.edge.services import deploy_handoff
    from mojo.apps.jobs.execution_context import execution

    c.shutdown = mock.Mock()
    with mock.patch.object(settings, "DEBUG", debug), \
            mock.patch.object(deploy_handoff.threading, "Timer") as c.timer, \
            mock.patch.object(deploy_handoff, "_cron_active", return_value=True) as c.cron, \
            mock.patch.object(deploy_handoff.subprocess, "run") as c.stop, \
            mock.patch.object(deploy_handoff.connections, "close_all"), \
            execution(c.job.pk, c.job.func, 1, c.runner, c.runner, shutdown=c.shutdown):
        c.stop.return_value = subprocess.CompletedProcess([], 0)
        yield


@th.django_unit_test("Only fresh committed updates can drain after losing their lease")
def test_lost_lease(opts):
    from mojo.apps.edge import asyncjobs
    from mojo.apps.edge.services import deploy

    for timing in ("callback", "parent", "stale", "no proof", "foreign", "rejected", "no cron", "debug"):
        with _canary() as c, _engine(c, debug=timing == "debug"):
            if timing == "no cron":
                c.cron.return_value = False
            if timing == "stale":
                _publish(c)
            successor = str(uuid.uuid4())

            def script(argv):
                if timing not in ("stale", "no proof"):
                    _publish(c)
                deploy.clear_status(c.owner)
                if timing == "foreign":
                    deploy.arm_status(SHA, deployment_id=successor)
                if timing == "rejected":
                    (c.folder / "deploy_identity.invalid").touch()
                code = 0 if timing in ("parent", "foreign", "no cron", "debug") else 3
                if timing == "callback":
                    assert _callback(c) == 3
                return subprocess.CompletedProcess(argv, code, "", "password=sentinel")

            c.script.side_effect = script
            try:
                if timing in ("callback", "parent"):
                    assert asyncjobs.deploy_node(c.job) == f"completed:{SHA}"
                    c.shutdown.assert_called_once_with()
                else:
                    with th.assert_raises(RuntimeError):
                        asyncjobs.deploy_node(c.job)
                    assert not c.shutdown.called, timing
                assert not c.timer.called and not c.stop.called, timing
                assert c.incident.call_count == 1, timing
                c.row.refresh_from_db()
                assert len(c.row.diagnosis) == 1, timing
                assert "sentinel" not in str(c.row.diagnosis)
                if timing in ("stale", "no proof", "rejected"):
                    assert c.row.node_evidence[0]["state"] == "failed"
                else:
                    assert c.row.node_evidence[0]["state"] == "deploying"
                    assert c.row.diagnosis[0]["detail"]["phase"] == "restart_handoff"
                if timing == "foreign":
                    assert deploy.get_status()["deployment"] == successor
                else:
                    assert deploy.get_status() is None
            finally:
                deploy.clear_status(successor)


@th.django_unit_test("Delayed stops recheck the owner and keep the lock until stop or refusal")
def test_delayed_stop(opts):
    from mojo.apps.edge import asyncjobs
    from mojo.apps.edge.services import deploy, platform_deploy

    from django.utils import timezone
    from mojo.apps.jobs.models import Job

    for timing in ("owned", "queued", "foreign", "claimed", "superseded", "expired", "refused", "debug"):
        with _canary() as c, _engine(c, debug=timing == "debug"):
            def script(argv):
                _publish(c)
                return subprocess.CompletedProcess(argv, 0, "", "")

            c.script.side_effect = script
            asyncjobs.deploy_node(c.job)
            if timing == "debug":
                assert not c.timer.called and not c.stop.called and not c.shutdown.called
                continue
            c.timer.return_value.start.assert_called_once_with()
            delay, finish = c.timer.call_args.args
            assert delay == 2
            args = c.timer.call_args.kwargs["args"]
            successor = str(uuid.uuid4())
            claimed = None
            try:
                assert platform_deploy.finalize_post_restart() is None
                assert deploy.get_status()["deployment"] == c.owner
                if timing == "queued":
                    deploy.set_target("b" * 40, actor="next", deployment_id=successor)
                if timing == "foreign":
                    deploy.arm_status(SHA, force=True, deployment_id=successor)
                if timing == "claimed":
                    claimed = Job.objects.create(
                        id=uuid.uuid4().hex, channel=c.runner, runner_id=c.runner,
                        status="running", started_at=timezone.now(), func=deploy.DEPLOY_NODE_JOB,
                        payload=dict(c.job.payload, deployment=successor))
                if timing == "superseded":
                    platform_deploy.transition(c.owner, "superseded")
                if timing == "expired":
                    deploy.clear_status(c.owner)
                if timing == "refused":
                    c.stop.return_value = subprocess.CompletedProcess([], 1)
                finish(*args)
                assert c.stop.call_count == int(timing in ("owned", "queued", "refused")), timing
                assert c.shutdown.call_count == int(timing == "expired"), timing
                assert c.incident.call_count == int(timing not in ("owned", "queued")), timing
                if c.stop.called:
                    assert c.stop.call_args.kwargs["pass_fds"] == (args[0],)
                    assert c.stop.call_args.kwargs["start_new_session"]
                    command = c.stop.call_args.args[0]
                    assert command[:4] == ["/usr/bin/timeout", "-k", "3", "20"]
                    assert "sleep" not in command[-3]
                    assert c.stop.call_args.kwargs["timeout"] == 25
                if timing == "foreign":
                    assert deploy.get_status()["deployment"] == successor
                with platform_deploy.local_handoff(c.owner):
                    pass
            finally:
                if claimed:
                    claimed.delete()
                deploy.clear_status(successor)


@th.django_unit_test("Late timeouts and ambiguous status writes preserve the installed API")
def test_unconfirmed_report(opts):
    from mojo.apps.edge import asyncjobs
    from mojo.apps.edge.services import deploy

    original = deploy.set_status
    for timing in ("timeout", "lost reply", "lost write", "unavailable"):
        with _canary() as c:
            def script(argv):
                _publish(c)
                if timing == "timeout":
                    raise subprocess.TimeoutExpired(argv, 5)
                return subprocess.CompletedProcess(argv, 0, "", "")

            def write(*args, **kwargs):
                if timing == "lost reply":
                    original(*args, **kwargs)
                if timing == "unavailable" or (status.call_count == 1 and timing != "timeout"):
                    raise ConnectionError("redis credential sentinel")
                return original(*args, **kwargs)

            c.script.side_effect = script
            with mock.patch.object(deploy, "set_status", side_effect=write) as status, \
                    mock.patch.object(asyncjobs, "_recycle_engine_after_return") as recycle:
                if timing == "unavailable":
                    with th.assert_raises(RuntimeError):
                        asyncjobs.deploy_node(c.job)
                    assert not recycle.called
                else:
                    asyncjobs.deploy_node(c.job)
                    assert recycle.call_count == 1
                    assert deploy.get_status()["state"] == deploy.STATUS_DEPLOYING
                assert c.incident.call_count == 1
                assert "sentinel" not in str(c.incident.call_args)
                c.row.refresh_from_db()
                assert c.row.node_evidence[0]["state"] == "deploying"


@th.django_unit_test("A successor keeps its lease while an old API parent releases its lock")
def test_wait_for_predecessor(opts):
    from contextlib import ExitStack
    from mojo.apps.edge import asyncjobs
    from mojo.apps.edge.services import deploy, platform_deploy

    from redis.exceptions import ConnectionError as RedisConnectionError

    for timing in ("wait", "lease moved", "timeout", "renewal error"):
        with _canary() as c, ExitStack() as prior:
            prior.enter_context(platform_deploy.local_handoff(uuid.uuid4()))
            successor = str(uuid.uuid4())

            def release(seconds):
                assert not c.script.called
                if timing == "lease moved":
                    deploy.arm_status(SHA, force=True, deployment_id=successor)
                prior.close()

            c.script.return_value = subprocess.CompletedProcess([], 0)
            renewal = RedisConnectionError("sentinel") if timing == "renewal error" else deploy.touch_status
            try:
                with mock.patch("time.sleep", side_effect=release), \
                        mock.patch.object(deploy, "touch_status", side_effect=renewal), \
                        mock.patch.object(deploy, "SCRIPT_TIMEOUT", -120 if timing == "timeout" else 120), \
                        mock.patch.object(asyncjobs, "_recycle_engine_after_return") as recycle:
                    if timing == "wait":
                        asyncjobs.deploy_node(c.job)
                        assert c.script.call_count == recycle.call_count == 1
                        assert deploy.get_status()["deployment"] == c.owner
                    else:
                        with th.assert_raises(RuntimeError):
                            asyncjobs.deploy_node(c.job)
                        assert not c.script.called and not recycle.called
                        assert c.incident.call_count == 1
                        assert "sentinel" not in str(c.incident.call_args)
                        if timing == "lease moved":
                            assert deploy.get_status()["deployment"] == successor
            finally:
                deploy.clear_status(successor)


@th.django_unit_test("A peer scheduler spares the active sole API parent's exact job")
def test_peer_sweep(opts):
    from mojo.apps.edge.services import deploy, platform_deploy

    with _canary(mixed=True) as c:
        deploy.set_status(deploy.STATUS_FAILED, SHA, deployment_id=c.owner)
        with mock.patch.object(deploy, "local_runner_id", return_value="peer-engine"):
            platform_deploy.reconcile_stale()
        c.row.refresh_from_db()
        assert c.row.status == "canary"
        assert deploy.get_status()["deployment"] == c.owner
