"""Split out of tests/test_edge/15_deploy_orchestrate.py (maestro #1839).

These tests patch shared production surfaces — mojo.apps.jobs (get_runners)
and mojo.apps.incident.reporter (report_event) — which are process-global, so
they are unsafe under the parallel default tier even though test_edge itself
is serial. The seams, channel discipline and capture_publishes scoping are
exactly the source module's; see its docstring.
"""
import subprocess
from unittest import mock
import uuid

from testit import helpers as th


CHANNEL = "testit_edge_deploy"


SHA_A = "a" * 40


SHA_B = "b" * 40


FRAMEWORK = "9.9.9"


CANARY_ID = "0000-canary-engine"


FLEET_ID = "zzzz-fleet-engine"


DEAD_ID = "0000-dead-engine"


class FakeProc:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _deploy_publish(call):
    """capture_publishes predicate: only the deploy plane's own publishes."""
    from mojo.apps.edge.services import deploy

    return call.get("func") in (deploy.DEPLOY_NODE_JOB,
                                deploy.DEPLOY_ORCHESTRATE_JOB)


def _channels(calls):
    return [c.get("channel") for c in calls]


def _node_calls(calls):
    from mojo.apps.edge.services import deploy

    return [c for c in calls if c.get("func") == deploy.DEPLOY_NODE_JOB]


def _runners(*alive_ids, dead=()):
    out = [dict(runner_id=r, alive=True) for r in alive_ids]
    out.extend(dict(runner_id=r, alive=False) for r in dead)
    return out


def _drain(opts):
    """Run the queued deploy job(s) with the real Job calling convention."""
    from mojo.apps.jobs.job_engine import load_job_function
    from mojo.apps.jobs.models import Job
    from mojo.apps.edge.models import PlatformDeployment
    from mojo.apps.edge.services import deploy
    # These direct node fixtures model the already-admitted frozen node phase;
    # orchestrator fixtures still start requested and freeze in production code.
    for fixture in Job.objects.filter(channel=CHANNEL, status="pending", func=deploy.DEPLOY_NODE_JOB):
        payload = dict(fixture.payload)
        payload.setdefault("runner", opts.me)
        Job.objects.filter(pk=fixture.pk).update(payload=payload)
        PlatformDeployment.objects.filter(pk=payload["deployment"], status="requested").update(
            framework_version=payload["framework"], status="canary" if payload.get("migrate") else "fleet")
    def loader(path):
        function = load_job_function(path)
        def run(job):
            try:
                return function(job)
            except Exception as error:
                Job.objects.filter(pk=job.pk).update(last_error=type(error).__name__ + ": " + str(error))
                raise
        return run
    return th.run_pending_jobs(channel=CHANNEL, loader=loader)


@th.django_unit_setup()
def setup_orchestrate(opts):
    from mojo.apps.edge.services import deploy
    from mojo.apps.edge.models import PlatformDeployment
    from mojo.apps.jobs.models import Job

    deploy.get_client().delete(deploy.TARGET_KEY, deploy.STATUS_KEY)
    PlatformDeployment.objects.all().delete()
    Job.objects.filter(channel=CHANNEL).delete()
    opts.me = deploy.local_runner_id()


def _arm(sha, roster, actor="test", api_roster=None):
    from mojo.apps.edge.models import PlatformDeployment
    from mojo.apps.edge.services import deploy
    row = PlatformDeployment.objects.create(
        sha=sha, actor=actor, source="test", request_key=str(uuid.uuid4()),
        frozen_roster=list(roster), transitions=[],
        detail={} if api_roster is None else {"api_roster": list(api_roster)})
    deploy.set_target(sha, actor=actor, deployment_id=row.pk)
    deploy.arm_status(sha, deployment_id=row.pk)
    return row


def _publish_orchestrate(sha, deployment):
    from mojo.apps import jobs
    from mojo.apps.edge.services import deploy

    return jobs.publish(
        func=deploy.DEPLOY_ORCHESTRATE_JOB,
        payload=dict(sha=sha, deployment=str(deployment.pk)), channel=CHANNEL)


def _node_payload(opts, sha, migrate):
    from mojo.apps.edge.models import PlatformDeployment
    row = PlatformDeployment.objects.create(
        sha=sha, actor="test", source="test", request_key=str(uuid.uuid4()),
        frozen_roster=[opts.me], framework_version=FRAMEWORK, status="canary" if migrate else "fleet", transitions=[])
    return dict(
        sha=sha, framework=FRAMEWORK, migrate=bool(migrate),
        deployment=str(row.pk), runner=opts.me), row


@th.django_unit_test("single-runner fleet: local canary update, fire-and-forget")
def test_single_runner(opts):
    import mojo.apps.jobs as jobs_module
    from mojo.apps.edge.services import deploy

    deployment = _arm(SHA_A, [opts.me])
    _publish_orchestrate(SHA_A, deployment)

    with th.capture_publishes(_deploy_publish) as calls, \
         mock.patch.object(jobs_module, "get_runners",
                           return_value=_runners(opts.me)), \
         mock.patch.object(deploy, "resolve_framework_version",
                           return_value=FRAMEWORK):
        ran = _drain(opts)

    th.assert_eq(ran, 1, f"the orchestrate job must have executed, ran={ran}")
    th.assert_eq(len(calls), 1,
                 f"a single-runner fleet publishes exactly one node job, got {calls!r}")
    call = calls[0]
    th.assert_eq(call["channel"], opts.me, "the local node must be the target")
    th.assert_true(call["payload"]["migrate"],
                   "the single node runs the migrating update")
    th.assert_eq(call["payload"]["sha"], SHA_A, "the pinned sha must travel in the payload")
    th.assert_eq(call["payload"]["framework"], FRAMEWORK,
                 "the pinned framework version must travel in the payload")
    th.assert_eq(call["max_retries"], 0,
                 "deploy jobs publish max_retries=0 — a redelivery re-runs an update")
    th.assert_true(call.get("expires_in"),
                   "deploy jobs must expire rather than fire hours late")
    deploy.clear_status(deployment.pk)


@th.django_unit_test("canary failure: no fleet node is ever told, incident filed, status cleared")
def test_canary_failure(opts):
    import mojo.apps.incident.reporter as reporter_module
    import mojo.apps.jobs as jobs_module
    from mojo.apps.edge.services import deploy

    deployment = _arm(SHA_A, [CANARY_ID, opts.me, FLEET_ID])
    # The canary already reported failure; the poll sees it immediately.
    deploy.set_status(
        deploy.STATUS_FAILED, SHA_A, detail="sanity check failed: local request",
        deployment_id=deployment.pk)
    _publish_orchestrate(SHA_A, deployment)

    incidents = mock.Mock()
    with th.capture_publishes(_deploy_publish) as calls, \
         mock.patch.object(jobs_module, "get_runners",
                           return_value=_runners(CANARY_ID, opts.me, FLEET_ID)), \
         mock.patch.object(deploy, "resolve_framework_version",
                           return_value=FRAMEWORK), \
         mock.patch.object(reporter_module, "report_event", incidents):
        _drain(opts)

    th.assert_eq(len(_node_calls(calls)), 1,
                 f"only the canary may ever have been told, got {calls!r}")
    th.assert_eq(_node_calls(calls)[0]["channel"], CANARY_ID,
                 "the one node publish must be the canary")
    th.assert_true(incidents.called, "a canary failure must file an incident")
    th.assert_eq(incidents.call_args.kwargs.get("level"), 7,
                 f"canary failure is a level-7 incident, got {incidents.call_args!r}")
    th.assert_in("update_failed", incidents.call_args.args[0],
                 "the canary failure must use a fixed incident phase")
    th.assert_true("local request" not in incidents.call_args.args[0],
                   "raw canary output reached incident evidence")
    th.assert_eq(deploy.get_status(), None,
                 "the terminal path must clear the status so the next push starts clean")


@th.django_unit_test("canary success: fleet told the same pins, self told LAST, status cleared")
def test_canary_success_flow(opts):
    import mojo.apps.jobs as jobs_module
    from mojo.apps.edge import asyncjobs
    from mojo.apps.edge.services import deploy

    deployment = _arm(SHA_A, [CANARY_ID, opts.me, FLEET_ID])
    deploy.set_status(
        deploy.STATUS_DEPLOYING, SHA_A, deployment_id=deployment.pk)
    _publish_orchestrate(SHA_A, deployment)
    fleet = FakeFleet(deployment, [CANARY_ID, FLEET_ID, opts.me])

    get_runners = mock.Mock(return_value=_runners(CANARY_ID, opts.me, FLEET_ID,
                                                  dead=(DEAD_ID,)))
    with th.capture_publishes(_deploy_publish) as calls, \
         mock.patch.object(jobs_module, "get_runners", get_runners), \
         mock.patch.object(deploy, "resolve_framework_version",
                           return_value=FRAMEWORK), \
         mock.patch.object(deploy, "touch_status", side_effect=fleet.touch), \
         mock.patch.object(asyncjobs, "DEPLOY_POLL_INTERVAL", 0), \
         mock.patch.object(asyncjobs, "_publish_deploy_node",
                           side_effect=fleet.publish):
        _drain(opts)

    node_calls = _node_calls(calls)
    th.assert_eq(
        [c["channel"] for c in node_calls], [CANARY_ID, FLEET_ID, opts.me],
        f"order must be canary, fleet, SELF LAST — got {_channels(calls)!r}")
    th.assert_true(node_calls[0]["payload"]["migrate"],
                   "only the canary migrates")
    th.assert_true(not node_calls[1]["payload"]["migrate"],
                   "fleet nodes must not migrate")
    th.assert_true(not node_calls[2]["payload"]["migrate"],
                   "the orchestrator's own update must not migrate")
    for call in node_calls:
        th.assert_eq(call["payload"]["sha"], SHA_A,
                     f"every node must be told the SAME commit, got {call!r}")
        th.assert_eq(call["payload"]["framework"], FRAMEWORK,
                     f"every node must be told the SAME framework version, got {call!r}")
        th.assert_eq(call["max_retries"], 0,
                     f"every deploy publish is max_retries=0, got {call!r}")
        th.assert_true(call.get("expires_in"),
                       f"every deploy publish carries an expiry, got {call!r}")
    th.assert_true(DEAD_ID not in _channels(calls),
                   "a dead runner must never be told to deploy")
    th.assert_eq(get_runners.call_count, 0,
                 "orchestration must use the durable frozen roster, never a live re-read")
    th.assert_eq(deploy.get_status(), None,
                 "the multi-node terminal must delete the status")
    deployment.refresh_from_db()
    th.assert_eq(deployment.status, "fleet",
                 "canary proof was mislabeled as healthy fleet verification")
    th.assert_true(deployment.finished is None,
                   "fleet dispatch became terminal before restarted-node proof")


@th.django_unit_test("mixed fleet migrates on API canary and types every fan-out")
def test_mixed_fleet_uses_api_canary(opts):
    import mojo.apps.jobs as jobs_module
    from mojo.apps.edge.services import deploy

    deployment = _arm(
        SHA_A, [CANARY_ID, FLEET_ID, opts.me],
        api_roster=[CANARY_ID])
    deploy.set_status(
        deploy.STATUS_DEPLOYING, SHA_A, deployment_id=deployment.pk)
    _publish_orchestrate(SHA_A, deployment)

    with th.capture_publishes(_deploy_publish) as calls, \
         mock.patch.object(jobs_module, "get_runners") as live_read, \
         mock.patch.object(deploy, "resolve_framework_version",
                           return_value=FRAMEWORK):
        _drain(opts)

        # A specialized process won the orchestrator job. Even a terminal
        # callback cannot release its peers until the API handoff finishes.
        th.assert_eq([call["channel"] for call in _node_calls(calls)], [CANARY_ID],
                     "the peer orchestrator must defer to the replacement API engine")
        from mojo.apps.edge.services import platform_deploy, readiness
        proof = {"platform_deployment": str(deployment.pk), "platform_sha": SHA_A,
                 "node_type": "api"}
        outcome = {"deployment": str(deployment.pk), "sha": SHA_A,
                   "node_type": "api", "status": "completed"}
        with mock.patch.object(deploy, "local_runner_id", return_value=CANARY_ID), \
             mock.patch.object(readiness, "_read_deploy_outcome", return_value=outcome), \
             mock.patch.object(readiness, "local_node_proof", return_value=proof):
            platform_deploy.finalize_post_restart()
            platform_deploy.finalize_post_restart()

    node_calls = _node_calls(calls)
    th.assert_eq([call["channel"] for call in node_calls],
                 [CANARY_ID, FLEET_ID, opts.me],
                 "the API canary must release specialized nodes before self")
    th.assert_eq(
        [(call["payload"]["migrate"], call["payload"]["api_cohort"])
         for call in node_calls],
        [(True, True), (False, False), (False, False)],
        "routing must carry the frozen API boundary without a type RPC")
    th.assert_eq(live_read.call_count, 0,
                 "the frozen typed roster must not be rediscovered mid-deploy")


@th.django_unit_test("a specialized-only roster fails before resolving or mutating")
def test_no_api_canary_refuses_deploy(opts):
    import mojo.apps.incident.reporter as reporter_module
    from mojo.apps.edge.services import deploy

    deployment = _arm(SHA_A, [FLEET_ID], api_roster=[])
    _publish_orchestrate(SHA_A, deployment)
    incidents = mock.Mock(return_value=mock.Mock(pk=2815))
    resolve = mock.Mock(return_value=FRAMEWORK)
    with th.capture_publishes(_deploy_publish) as calls, \
         mock.patch.object(deploy, "resolve_framework_version", resolve), \
         mock.patch.object(reporter_module, "report_event", incidents):
        _drain(opts)

    th.assert_eq(_node_calls(calls), [],
                 "a migration-dependent release must not touch an API-free roster")
    th.assert_eq(resolve.call_count, 0,
                 "refusal must precede framework or node mutation")
    deployment.refresh_from_db()
    th.assert_eq(deployment.status, "failed",
                 "the refused attempt must be durably terminal")


@th.django_unit_test("canary timeout: failed + incident, fleet untouched")
def test_canary_timeout(opts):
    import mojo.apps.incident.reporter as reporter_module
    import mojo.apps.jobs as jobs_module
    from mojo.apps.edge import asyncjobs
    from mojo.apps.edge.services import deploy

    deployment = _arm(SHA_A, [CANARY_ID, opts.me, FLEET_ID])
    _publish_orchestrate(SHA_A, deployment)  # canary remains silent

    incidents = mock.Mock()
    with th.capture_publishes(_deploy_publish) as calls, \
         mock.patch.object(jobs_module, "get_runners",
                           return_value=_runners(CANARY_ID, opts.me, FLEET_ID)), \
         mock.patch.object(deploy, "resolve_framework_version",
                           return_value=FRAMEWORK), \
         mock.patch.object(deploy, "canary_timeout", return_value=1), \
         mock.patch.object(asyncjobs, "DEPLOY_POLL_INTERVAL", 0.05), \
         mock.patch.object(reporter_module, "report_event", incidents):
        _drain(opts)

    th.assert_eq(len(_node_calls(calls)), 1,
                 f"a timed-out canary must leave the fleet untouched, got {calls!r}")
    th.assert_true(incidents.called, "a canary timeout must file an incident")
    th.assert_in("did not report", incidents.call_args.args[0],
                 f"the incident must say the canary went silent, got {incidents.call_args!r}")
    th.assert_eq(deploy.get_status(), None,
                 "the timeout terminal must still clear the status")


@th.django_unit_test("a target overwritten mid-deploy is chained, and the stale self-update skipped")
def test_chain_on_moved_target(opts):
    import mojo.apps.jobs as jobs_module
    from mojo.apps.edge.services import deploy

    deployment = _arm(SHA_A, [CANARY_ID, opts.me, FLEET_ID])
    _publish_orchestrate(SHA_A, deployment)

    original_status = deploy.get_status
    reads = []
    def status_with_push(*args, **kwargs):
        reads.append(1)
        if len(reads) == 2:
            _arm(SHA_B, [CANARY_ID, opts.me, FLEET_ID], actor="github:later")
            return dict(state=deploy.STATUS_DEPLOYING, sha=SHA_A, deployment=str(deployment.pk))
        return original_status(*args, **kwargs)

    with th.capture_publishes(_deploy_publish) as calls, \
         mock.patch.object(jobs_module, "get_runners",
                           return_value=_runners(CANARY_ID, opts.me, FLEET_ID)), \
         mock.patch.object(deploy, "resolve_framework_version",
                           return_value=FRAMEWORK), \
         mock.patch.object(deploy, "get_status", side_effect=status_with_push):
        _drain(opts)

    channels = [c["channel"] for c in _node_calls(calls)]
    th.assert_eq(channels, [CANARY_ID],
                 f"only the canary admitted before supersession may have been dispatched — got {channels!r}")
    chained = [c for c in calls
               if c.get("func") == deploy.DEPLOY_ORCHESTRATE_JOB]
    th.assert_eq(len(chained), 1,
                 f"the moved target must chain exactly one fresh orchestrate, got {calls!r}")
    th.assert_eq(chained[-1]["payload"]["sha"], SHA_B,
                 "the chained deploy must carry the NEW target")
    status = deploy.get_status()
    th.assert_true(status and status["sha"] == SHA_B
                   and status["state"] == deploy.STATUS_MIGRATING,
                   f"the chain must re-arm the status for the new deploy, got {status!r}")
    deploy.clear_status(status["deployment"])


@th.django_unit_test("orchestrate: a lease stolen mid-canary stands down, quietly and promptly")
def test_poll_loop_supersession(opts):
    """Before this, a superseded orchestrator kept polling for a canary that
    was never going to report — then filed a false 'canary went silent'
    incident and chained a fresh orchestrate ON TOP of the deploy that had
    taken the lease. It must leave instead: no incident, no chain, no
    self-update, and without burning the canary timeout first."""
    import time as _time

    import mojo.apps.incident.reporter as reporter_module
    import mojo.apps.jobs as jobs_module
    from mojo.apps.edge import asyncjobs
    from mojo.apps.edge.services import deploy

    deployment = _arm(SHA_A, [CANARY_ID, opts.me, FLEET_ID])
    _publish_orchestrate(SHA_A, deployment)
    thief = str(uuid.uuid4())
    reads = []

    def stolen_lease(*args, **kwargs):
        reads.append(1)
        if len(reads) == 1:
            # The pre-flight read: this deploy still owns the lease.
            return dict(state=deploy.STATUS_MIGRATING, sha=SHA_A,
                        deployment=str(deployment.pk))
        return dict(state=deploy.STATUS_MIGRATING, sha=SHA_B, deployment=thief)

    incidents = mock.Mock(return_value=mock.Mock(pk=1997))
    started = _time.time()
    with th.capture_publishes(_deploy_publish) as calls, \
         mock.patch.object(jobs_module, "get_runners",
                           return_value=_runners(CANARY_ID, opts.me, FLEET_ID)), \
         mock.patch.object(deploy, "resolve_framework_version",
                           return_value=FRAMEWORK), \
         mock.patch.object(deploy, "canary_timeout", return_value=120), \
         mock.patch.object(asyncjobs, "DEPLOY_POLL_INTERVAL", 0.05), \
         mock.patch.object(deploy, "get_status", side_effect=stolen_lease), \
         mock.patch.object(reporter_module, "report_event", incidents):
        _drain(opts)
    elapsed = _time.time() - started

    th.assert_true(elapsed < 10,
                   f"a superseded orchestrator must break out at once, not wait "
                   f"out the canary timeout — took {elapsed:.1f}s")
    th.assert_eq(len(_node_calls(calls)), 1,
                 f"only the canary may ever have been told, got {calls!r}")
    th.assert_true(not incidents.called,
                   f"supersession is not a canary failure and must file no "
                   f"incident, got {incidents.call_args_list!r}")
    chained = [c for c in calls if c.get("func") == deploy.DEPLOY_ORCHESTRATE_JOB]
    th.assert_eq(chained, [],
                 f"a superseded deploy must not chain a second orchestrate on "
                 f"top of the deploy that took the lease, got {chained!r}")
    deployment.refresh_from_db()
    th.assert_eq(deployment.status, "superseded",
                 f"the stood-down attempt must be recorded superseded, "
                 f"got {deployment.status}")
    deploy.clear_status(deployment.pk)


@th.django_unit_test("framework resolution failure fails the deploy before any node is told")
def test_resolution_failure_fails_deploy(opts):
    import mojo.apps.incident.reporter as reporter_module
    import mojo.apps.jobs as jobs_module
    from mojo.apps.edge.services import deploy

    deployment = _arm(SHA_A, [CANARY_ID, opts.me])
    _publish_orchestrate(SHA_A, deployment)

    incidents = mock.Mock()
    with th.capture_publishes(_deploy_publish) as calls, \
         mock.patch.object(jobs_module, "get_runners",
                           return_value=_runners(CANARY_ID, opts.me)), \
         mock.patch.object(deploy, "resolve_framework_version",
                           side_effect=ValueError(
                               "provider password=framework-sentinel")), \
         mock.patch.object(reporter_module, "report_event", incidents):
        _drain(opts)

    th.assert_eq(_node_calls(calls), [],
                 "an unpinned deploy must never reach a node (C1)")
    th.assert_true(incidents.called, "the failed resolution must file an incident")
    th.assert_true("framework-sentinel" not in incidents.call_args.args[0],
                   "provider exception messages must never enter incidents")
    deployment.refresh_from_db()
    th.assert_true("framework-sentinel" not in str(deployment.transitions),
                   "provider exception messages must never enter the journal")
    th.assert_eq(deploy.get_status(), None,
                 "the failed deploy must clear the status for the next push")


@th.django_unit_test("deploy_node: refuses to run when EDGE_DEPLOY_SCRIPT is not configured")
def test_node_unconfigured(opts):
    import mojo.apps.incident.reporter as reporter_module
    from mojo.apps import jobs
    from mojo.apps.edge.services import deploy
    from mojo.apps.jobs.models import Job

    payload, deployment = _node_payload(opts, SHA_A, True)
    job_id = jobs.publish(
        func=deploy.DEPLOY_NODE_JOB,
        payload=payload,
        channel=CHANNEL)
    incidents = mock.Mock()
    with mock.patch.object(reporter_module, "report_event", incidents), \
         mock.patch.object(deploy, "deploy_script_argv", return_value=None):
        _drain(opts)

    row = Job.objects.get(id=job_id)
    th.assert_eq(row.status, "failed",
                 f"an unconfigured node must fail the job loudly, got {row.status}")
    th.assert_true(incidents.called,
                   "the refusal must be an incident, not a silent skip")
    th.assert_in("EDGE_DEPLOY_SCRIPT", incidents.call_args.args[0],
                 "the incident must name the missing setting")


@th.django_unit_test("deploy_node refuses routing/local lifecycle disagreement")
def test_node_type_mismatch_stops_before_shell(opts):
    from mojo.apps import jobs
    from mojo.apps.edge.services import deploy
    from mojo.apps.jobs.models import Job

    payload, deployment = _node_payload(opts, SHA_A, False)
    payload["api_cohort"] = True
    job_id = jobs.publish(
        func=deploy.DEPLOY_NODE_JOB, payload=payload, channel=CHANNEL)
    ran = mock.Mock(return_value=FakeProc(0))
    with mock.patch.object(deploy, "local_node_type", return_value="sites"), \
         mock.patch.object(deploy, "deploy_script_argv", return_value=["/bin/echo"]), \
         mock.patch.object(deploy, "_run", ran):
        _drain(opts)

    th.assert_eq(Job.objects.get(pk=job_id).status, "failed",
                 "an edge/API job on a Sites node must fail loudly")
    th.assert_eq(ran.call_count, 0,
                 "cohort mismatch must be refused before checkout or pip")


@th.django_unit_test("deploy_node: a fleet-node failure is an incident, never a rollback")
def test_node_failure_no_rollback(opts):
    import mojo.apps.incident.reporter as reporter_module
    from mojo.apps import jobs
    from mojo.apps.edge.services import deploy
    from mojo.apps.jobs.models import Job

    deployment = _arm(SHA_A, [opts.me])
    type(deployment).objects.filter(pk=deployment.pk).update(framework_version=FRAMEWORK, status="fleet")
    payload = dict(
        sha=SHA_A, framework=FRAMEWORK, migrate=False,
        deployment=str(deployment.pk), runner=opts.me)
    job_id = jobs.publish(
        func=deploy.DEPLOY_NODE_JOB,
        payload=payload,
        channel=CHANNEL)
    incidents = mock.Mock()
    with th.capture_publishes(_deploy_publish) as calls, \
         mock.patch.object(deploy, "deploy_script_argv",
                           return_value=["/bin/echo"]), \
         mock.patch.object(deploy, "_run",
                           return_value=FakeProc(
                               23,
                               stderr="password=sentinel-secret pip exploded\n"
                                      "collecting wheels for numpy\n")), \
         mock.patch.object(reporter_module, "report_event", incidents):
        _drain(opts)

    row = Job.objects.get(id=job_id)
    th.assert_eq(row.status, "failed", f"the node job must fail, got {row.status}")
    th.assert_true(incidents.called, "the failed node must appear on the dashboard (D7)")
    incident_message = incidents.call_args.args[0]
    th.assert_in("phase=update_script, exit=23", incident_message,
                 "the incident must retain fixed phase and exit metadata")
    th.assert_true("sentinel-secret" not in incident_message,
                   "raw process output must never enter an incident")
    th.assert_true("numpy" not in incident_message,
                   "the stderr tail is evidence only — it must never enter an incident")
    deployment.refresh_from_db()
    th.assert_true("sentinel-secret" not in str(deployment.node_evidence),
                   "raw process output must never enter durable evidence")
    tail = [(item.get("detail") or {}).get("stderr_tail")
            for item in (deployment.node_evidence or [])]
    tail = [entry for entry in tail if entry]
    th.assert_eq(tail, [["[redacted]", "collecting wheels for numpy"]],
                 f"the tail must redact per line and keep the benign one "
                 f"verbatim, got {tail!r}")
    th.assert_eq(calls, [],
                 "one node's failure after release must not publish anything — no rollback")
    status = deploy.get_status()
    th.assert_true(status and status["sha"] == SHA_A,
                   f"a fleet-node failure must not touch the deploy status, got {status!r}")
    deploy.clear_status(deployment.pk)


@th.django_unit_test("deploy_node: a script that cannot be executed is reported, not swallowed")
def test_node_exec_failure_is_reported(opts):
    """Regression: the update script exists but the engine user cannot exec it
    (a shim committed 0644). `_run` raises before any process starts, so the
    old code let the exception escape with no incident, no evidence, and a
    lease left `migrating` until its TTL — an invisible deploy."""
    import errno

    import mojo.apps.incident.reporter as reporter_module
    from mojo.apps import jobs
    from mojo.apps.edge.services import deploy
    from mojo.apps.jobs.models import Job

    deployment = _arm(SHA_A, [opts.me])
    job_id = jobs.publish(
        func=deploy.DEPLOY_NODE_JOB,
        payload=dict(sha=SHA_A, framework=FRAMEWORK, migrate=True,
                     deployment=str(deployment.pk)),
        channel=CHANNEL)
    incidents = mock.Mock(return_value=mock.Mock(pk=1997))
    with th.capture_publishes(_deploy_publish), \
         mock.patch.object(deploy, "deploy_script_argv", return_value=["/bin/echo"]), \
         mock.patch.object(deploy, "_run", side_effect=PermissionError(
             errno.EACCES, "password=exec-sentinel denied")), \
         mock.patch.object(reporter_module, "report_event", incidents):
        _drain(opts)

    row = Job.objects.get(id=job_id)
    th.assert_eq(row.status, "failed",
                 f"an unexecutable script must fail the node job, got {row.status}")
    th.assert_true(incidents.called,
                   "a script that cannot be executed must file an incident")
    th.assert_eq(incidents.call_args.kwargs.get("level"), 7,
                 f"an exec failure is a level-7 incident, got {incidents.call_args!r}")
    message = incidents.call_args.args[0]
    th.assert_in("EACCES", message,
                 f"the incident must name the errno so an operator can act, got {message!r}")
    th.assert_in("/bin/echo", message,
                 f"the incident must name the script that could not run, got {message!r}")
    th.assert_true("exec-sentinel" not in message,
                   "raw OSError text must never enter an incident")

    deployment.refresh_from_db()
    phases = [(item.get("detail") or {}).get("phase")
              for item in (deployment.node_evidence or [])]
    th.assert_in("exec_failed", phases,
                 f"the failure must land as durable node evidence, got {phases!r}")
    th.assert_true("exec-sentinel" not in str(deployment.node_evidence),
                   "raw OSError text must never enter durable evidence")
    th.assert_eq(deployment.status, "failed",
                 f"a migrating node's exec failure must close the attempt, "
                 f"got {deployment.status}")
    status = deploy.get_status()
    th.assert_true(status and status.get("state") == deploy.STATUS_FAILED,
                   f"the migrating node must release the lease as failed, got {status!r}")
    th.assert_eq((status or {}).get("detail"), "exec_failed",
                 f"the lease must carry the fixed exec phase, got {status!r}")
    deploy.clear_status(deployment.pk)


@th.django_unit_test("deploy_node: a timed-out script reports a redacted stderr tail")
def test_node_timeout_is_reported(opts):
    """Regression: `_run` kills the script at SCRIPT_TIMEOUT and raises. The old
    code swallowed that the same way as an exec failure. The tail matters
    because a timeout leaves nothing else to look at — and on POSIX
    TimeoutExpired carries BYTES despite text=True, so it must be decoded
    before it is split and sanitized."""
    import mojo.apps.incident.reporter as reporter_module
    from mojo.apps import jobs
    from mojo.apps.edge.services import deploy
    from mojo.apps.jobs.models import Job

    deployment = _arm(SHA_A, [opts.me])
    job_id = jobs.publish(
        func=deploy.DEPLOY_NODE_JOB,
        payload=dict(sha=SHA_A, framework=FRAMEWORK, migrate=True,
                     deployment=str(deployment.pk)),
        channel=CHANNEL)
    timeout = subprocess.TimeoutExpired(
        cmd=["/bin/echo"], timeout=900, output=b"",
        stderr=b"password=timeout-sentinel\ncollecting wheels for numpy\n")
    incidents = mock.Mock(return_value=mock.Mock(pk=1997))
    with th.capture_publishes(_deploy_publish), \
         mock.patch.object(deploy, "deploy_script_argv", return_value=["/bin/echo"]), \
         mock.patch.object(deploy, "_run", side_effect=timeout), \
         mock.patch.object(reporter_module, "report_event", incidents):
        _drain(opts)

    row = Job.objects.get(id=job_id)
    th.assert_eq(row.status, "failed",
                 f"a timed-out script must fail the node job, got {row.status}")
    th.assert_true(incidents.called, "a script timeout must file an incident")
    message = incidents.call_args.args[0]
    th.assert_true("timeout-sentinel" not in message,
                   "raw process output must never enter an incident")

    deployment.refresh_from_db()
    entries = [item for item in (deployment.node_evidence or [])
               if (item.get("detail") or {}).get("phase") == "script_timeout"]
    th.assert_eq(len(entries), 1,
                 f"the timeout must land as durable node evidence, "
                 f"got {deployment.node_evidence!r}")
    tail = (entries[0].get("detail") or {}).get("stderr_tail") or []
    th.assert_true("timeout-sentinel" not in str(tail),
                   f"a credential-shaped stderr line must be redacted, got {tail!r}")
    th.assert_in("[redacted]", tail,
                 f"the credential line must survive as a redaction marker, got {tail!r}")
    th.assert_in("collecting wheels for numpy", tail,
                 f"a benign stderr line must survive decoded and verbatim, got {tail!r}")
    status = deploy.get_status()
    th.assert_eq((status or {}).get("detail"), "script_timeout",
                 f"the lease must carry the fixed timeout phase, got {status!r}")
    deploy.clear_status(deployment.pk)


@th.django_unit_test("deploy_node: a FLEET node's reported failure never touches the lease")
def test_node_fleet_failure_leaves_lease_alone(opts):
    """The invariant the new reporting had to preserve: the canary already
    proved this release, so one fleet node failing is an incident about that
    node — not a failed deploy. Only a migrating node may write the lease."""
    import mojo.apps.incident.reporter as reporter_module
    from mojo.apps import jobs
    from mojo.apps.edge.services import deploy

    deployment = _arm(SHA_A, [opts.me])
    jobs.publish(
        func=deploy.DEPLOY_NODE_JOB,
        payload=dict(sha=SHA_A, framework=FRAMEWORK, migrate=False,
                     deployment=str(deployment.pk)),
        channel=CHANNEL)
    timeout = subprocess.TimeoutExpired(cmd=["/bin/echo"], timeout=900)
    incidents = mock.Mock(return_value=mock.Mock(pk=1997))
    with th.capture_publishes(_deploy_publish) as calls, \
         mock.patch.object(deploy, "deploy_script_argv", return_value=["/bin/echo"]), \
         mock.patch.object(deploy, "_run", side_effect=timeout), \
         mock.patch.object(reporter_module, "report_event", incidents):
        _drain(opts)

    th.assert_true(incidents.called,
                   "a fleet node's timeout must still be visible as an incident")
    th.assert_eq(calls, [],
                 f"a fleet node's failure must publish nothing — no rollback, got {calls!r}")
    status = deploy.get_status()
    th.assert_true(status and status.get("state") == deploy.STATUS_MIGRATING,
                   f"a non-migrating node must not touch the deploy status, got {status!r}")
    deployment.refresh_from_db()
    th.assert_true(deployment.status != "failed",
                   f"one fleet node must not close the whole attempt, "
                   f"got {deployment.status}")
    deploy.clear_status(deployment.pk)


@th.django_unit_test("deploy_node: a non-executable script is refused before it is run")
def test_node_preflight_executability(opts):
    """A shim committed 0644 is the shape of this failure. An explicit path is
    probed up front and named; a BARE command name (the documented
    ["sudo", "-n", ...] argv) must skip the probe entirely — os.access does no
    PATH resolution, so probing it would refuse every configured deploy."""
    import os
    import tempfile

    import mojo.apps.incident.reporter as reporter_module
    from mojo.apps import jobs
    from mojo.apps.edge.services import deploy
    from mojo.apps.jobs.models import Job

    handle, script = tempfile.mkstemp(prefix="deploy-shim-", suffix=".sh")
    os.close(handle)
    os.chmod(script, 0o644)
    try:
        deployment = _arm(SHA_A, [opts.me])
        job_id = jobs.publish(
            func=deploy.DEPLOY_NODE_JOB,
            payload=dict(sha=SHA_A, framework=FRAMEWORK, migrate=True,
                         deployment=str(deployment.pk)),
            channel=CHANNEL)
        ran = []
        incidents = mock.Mock(return_value=mock.Mock(pk=1997))
        with th.capture_publishes(_deploy_publish), \
             mock.patch.object(deploy, "deploy_script_argv", return_value=[script]), \
             mock.patch.object(deploy, "_run",
                               side_effect=lambda argv: ran.append(list(argv))), \
             mock.patch.object(reporter_module, "report_event", incidents):
            _drain(opts)

        th.assert_eq(ran, [],
                     f"a non-executable script must never be run, got {ran!r}")
        th.assert_eq(Job.objects.get(id=job_id).status, "failed",
                     "the refused deploy must fail the node job")
        message = incidents.call_args.args[0]
        th.assert_in("not executable", message,
                     f"the incident must name the refusal, got {message!r}")
        th.assert_in(script, message,
                     f"the incident must name the script, got {message!r}")
        th.assert_in("--chmod=+x", message,
                     f"the incident must carry the cure, got {message!r}")
        deployment.refresh_from_db()
        phases = [(item.get("detail") or {}).get("phase")
                  for item in (deployment.node_evidence or [])]
        th.assert_in("preflight_failed", phases,
                     f"the refusal must land as durable evidence, got {phases!r}")
        deploy.clear_status(deployment.pk)

        # A bare command name carries no path separator: skip the probe.
        sudo_deployment = _arm(SHA_B, [opts.me])
        jobs.publish(
            func=deploy.DEPLOY_NODE_JOB,
            payload=dict(sha=SHA_B, framework=FRAMEWORK, migrate=False,
                         deployment=str(sudo_deployment.pk)),
            channel=CHANNEL)
        with th.capture_publishes(_deploy_publish), \
             mock.patch.object(deploy, "deploy_script_argv",
                               return_value=["sudo", "-n", script]), \
             mock.patch.object(deploy, "_run",
                               side_effect=lambda argv: ran.append(list(argv)) or FakeProc(0)):
            _drain(opts)
        th.assert_eq(len(ran), 1,
                     f"a sudo-shaped argv must pass preflight and reach the "
                     f"script, got {ran!r}")
        th.assert_eq(ran[0][:3], ["sudo", "-n", script],
                     f"the configured argv base must travel unchanged, got {ran!r}")
        deploy.clear_status(sudo_deployment.pk)
    finally:
        os.unlink(script)


@th.django_unit_test("deploy_node: an unconfigured node reports through the same helper")
def test_node_unconfigured_reports_failure(opts):
    """The refusal predates this item; what it never did was leave a trace
    anywhere except the incident — no evidence, and a migrating node's lease
    held `migrating` until its TTL."""
    import mojo.apps.incident.reporter as reporter_module
    from mojo.apps import jobs
    from mojo.apps.edge.services import deploy

    deployment = _arm(SHA_A, [opts.me])
    jobs.publish(
        func=deploy.DEPLOY_NODE_JOB,
        payload=dict(sha=SHA_A, framework=FRAMEWORK, migrate=True,
                     deployment=str(deployment.pk)),
        channel=CHANNEL)
    incidents = mock.Mock(return_value=mock.Mock(pk=1997))
    with th.capture_publishes(_deploy_publish), \
         mock.patch.object(deploy, "deploy_script_argv", return_value=None), \
         mock.patch.object(reporter_module, "report_event", incidents):
        _drain(opts)

    message = incidents.call_args.args[0]
    th.assert_in("EDGE_DEPLOY_SCRIPT", message,
                 f"the incident must still name the missing setting, got {message!r}")
    th.assert_eq(incidents.call_args.kwargs.get("title"),
                 "Edge deploy node unconfigured",
                 f"the unconfigured incident keeps its own title, got {incidents.call_args!r}")
    deployment.refresh_from_db()
    phases = [(item.get("detail") or {}).get("phase")
              for item in (deployment.node_evidence or [])]
    th.assert_in("unconfigured", phases,
                 f"the refusal must land as durable evidence, got {phases!r}")
    th.assert_eq(deployment.status, "failed",
                 f"a migrating node's refusal must close the attempt, "
                 f"got {deployment.status}")
    status = deploy.get_status()
    th.assert_eq((status or {}).get("detail"), "unconfigured",
                 f"the lease must be released as failed, got {status!r}")
    deploy.clear_status(deployment.pk)


# ----------------------------------------------------------------------
# lease expiry vs supersession (maestro #4857)
# ----------------------------------------------------------------------
#
# Production, 2026-09-18: the orchestrate job waited 9 minutes for a worker,
# the canary job never got one, and the 15-minute lease armed at webhook time
# expired mid-canary. The poll loop read the missing lease as "someone else
# took the plane" and recorded the attempt superseded — no incident, no
# failure, no successor, fleet still on the old release.


def _orchestrate_patches(opts, incidents, **extra):
    """The shared patch set: roster, framework pin, fast poll, incident sink."""
    import mojo.apps.incident.reporter as reporter_module
    import mojo.apps.jobs as jobs_module
    from mojo.apps.edge import asyncjobs
    from mojo.apps.edge.services import deploy

    patches = [
        mock.patch.object(jobs_module, "get_runners",
                          return_value=_runners(CANARY_ID, opts.me, FLEET_ID)),
        mock.patch.object(deploy, "resolve_framework_version",
                          return_value=FRAMEWORK),
        mock.patch.object(asyncjobs, "DEPLOY_POLL_INTERVAL", 0.05),
        mock.patch.object(reporter_module, "report_event", incidents),
    ]
    for name, value in extra.items():
        patches.append(mock.patch.object(deploy, name, **value))
    return patches


def _last_transition(deployment):
    deployment.refresh_from_db()
    return (deployment.transitions or [])[-1]


@th.django_unit_test("orchestrate: a lease that expired with NO successor is a failure with an incident, not a supersession")
def test_lease_expired_without_successor_is_failure(opts):
    import contextlib
    import time as _time

    from mojo.apps.edge.services import deploy

    deployment = _arm(SHA_A, [CANARY_ID, opts.me, FLEET_ID])
    _publish_orchestrate(SHA_A, deployment)
    reads = []

    def expired_lease(*args, **kwargs):
        reads.append(1)
        if len(reads) == 1:
            # The pre-flight read: this deploy still owns the lease.
            return dict(state=deploy.STATUS_MIGRATING, sha=SHA_A,
                        deployment=str(deployment.pk))
        return None  # gone — expired or flushed, nobody armed anything

    incidents = mock.Mock(return_value=mock.Mock(pk=4857))
    started = _time.time()
    with contextlib.ExitStack() as stack:
        calls = stack.enter_context(th.capture_publishes(_deploy_publish))
        for patch in _orchestrate_patches(
                opts, incidents,
                canary_timeout=dict(return_value=120),
                get_status=dict(side_effect=expired_lease)):
            stack.enter_context(patch)
        _drain(opts)
    elapsed = _time.time() - started

    th.assert_true(elapsed < 10,
                   f"a lost lease must be reported at once, not after the "
                   f"canary timeout — took {elapsed:.1f}s")
    th.assert_eq(len(_node_calls(calls)), 1,
                 f"only the canary may ever have been told, got {calls!r}")
    chained = [c for c in calls if c.get("func") == deploy.DEPLOY_ORCHESTRATE_JOB]
    th.assert_eq(chained, [],
                 f"nothing took the lease, so there is nothing to chain, got {chained!r}")
    deployment.refresh_from_db()
    th.assert_eq(deployment.status, "failed",
                 f"an expired lease with no successor is a FAILED attempt, "
                 f"got {deployment.status!r}")
    last = _last_transition(deployment)
    th.assert_eq(last["detail"].get("reason"), "lease_expired_mid_canary",
                 f"the failure must name the lease expiry, got {last!r}")
    th.assert_in("may still be", incidents.call_args.args[0],
                 f"mid-canary, the incident must not claim the whole fleet is "
                 f"on the previous release, got {incidents.call_args!r}")
    th.assert_eq((last["detail"].get("diagnosis") or {}).get("waiting_on"), CANARY_ID,
                 f"the diagnosis must say which canary was being waited on, got {last!r}")
    th.assert_true(incidents.called,
                   "a lost lease must file an incident — the fleet is stuck on "
                   "the old release and nothing will retry by itself")
    message = incidents.call_args.args[0]
    th.assert_in("lease expired", message,
                 f"the incident must say the lease expired, got {message!r}")
    th.assert_in("retry", message,
                 f"the incident must tell the operator what to do, got {message!r}")


@th.django_unit_test("orchestrate: the lease is renewed while waiting, so queue delay never counts against the canary")
def test_orchestrator_renews_lease_while_waiting(opts):
    """A lease armed at webhook time with 1s left must survive a 3s canary
    wait: the orchestrator renews it on arrival and on every poll. Before
    #4857 it expired ~1s in and the attempt ended 'superseded'."""
    import contextlib
    import time as _time

    from mojo.apps.edge.services import deploy

    deployment = _arm(SHA_A, [CANARY_ID, opts.me, FLEET_ID])
    _publish_orchestrate(SHA_A, deployment)  # canary remains silent
    # The push armed the lease long ago; the orchestrate job sat in the queue
    # and only 1s of the lease is left when it finally gets a worker.
    deploy.get_client().expire(deploy.STATUS_KEY, 1)
    _time.sleep(0.6)

    incidents = mock.Mock(return_value=mock.Mock(pk=4857))
    with contextlib.ExitStack() as stack:
        calls = stack.enter_context(th.capture_publishes(_deploy_publish))
        for patch in _orchestrate_patches(
                opts, incidents,
                canary_timeout=dict(return_value=3),
                status_ttl=dict(return_value=1)):
            stack.enter_context(patch)
        _drain(opts)

    th.assert_eq(len(_node_calls(calls)), 1,
                 f"a silent canary must leave the fleet untouched, got {calls!r}")
    deployment.refresh_from_db()
    th.assert_eq(deployment.status, "failed",
                 f"a silent canary is a failed attempt, got {deployment.status!r}")
    last = _last_transition(deployment)
    th.assert_eq(last["detail"].get("reason"), "canary_not_proven",
                 f"the lease must have outlived the canary wait — a lease "
                 f"expiry here means it was not renewed, got {last!r}")
    th.assert_true(incidents.called, "a canary timeout must file an incident")
    th.assert_in("did not report", incidents.call_args.args[0],
                 f"the incident must be the canary timeout, not a lease loss, "
                 f"got {incidents.call_args!r}")
    th.assert_eq(deploy.get_status(), None,
                 "the timeout terminal must still clear the status")


@th.django_unit_test("orchestrate: a canary job that never got a worker is named as such in the incident")
def test_canary_never_started_is_diagnosed(opts):
    import contextlib
    import uuid as _uuid

    from mojo.apps.edge.services import deploy
    from mojo.apps.jobs.models import Job

    deployment = _arm(SHA_A, [CANARY_ID, opts.me, FLEET_ID])
    _publish_orchestrate(SHA_A, deployment)
    # The canary's job row as production showed it: expired before execution,
    # attempt 0, never started — every worker on that node was busy.
    canary_job = Job.objects.create(
        id=_uuid.uuid4().hex, channel=CANARY_ID, func=deploy.DEPLOY_NODE_JOB,
        payload={"sha": SHA_A}, status="expired", attempt=0)
    canary_job_id = canary_job.pk  # delete() below clears .pk

    incidents = mock.Mock(return_value=mock.Mock(pk=4857))
    try:
        with contextlib.ExitStack() as stack:
            stack.enter_context(
                th.capture_publishes(_deploy_publish, result=canary_job_id))
            for patch in _orchestrate_patches(
                    opts, incidents, canary_timeout=dict(return_value=1)):
                stack.enter_context(patch)
            _drain(opts)
    finally:
        canary_job.delete()

    th.assert_true(incidents.called, "a canary timeout must file an incident")
    message = incidents.call_args.args[0]
    th.assert_in("never started", message,
                 f"the incident must say the canary job never got a worker, "
                 f"got {message!r}")
    th.assert_in(CANARY_ID, message,
                 f"the incident must name the starved node, got {message!r}")
    last = _last_transition(deployment)
    diagnosis = last["detail"].get("diagnosis") or {}
    th.assert_eq(diagnosis.get("state"), "never_started",
                 f"the durable row must carry the same diagnosis, got {last!r}")
    th.assert_eq(diagnosis.get("canary_job"), canary_job_id,
                 f"the diagnosis must point at the canary job, got {diagnosis!r}")
    th.assert_eq(deploy.get_status(), None,
                 "the timeout terminal must still clear the status")


@th.django_unit_test("orchestrate: coordination that expired before the orchestrator ran is reported, not called superseded")
def test_preflight_expired_coordination_is_failure(opts):
    import contextlib

    from mojo.apps.edge.services import deploy

    deployment = _arm(SHA_A, [CANARY_ID, opts.me, FLEET_ID])
    _publish_orchestrate(SHA_A, deployment)
    # Both keys expired while the job sat in the queue; nobody re-armed.
    deploy.get_client().delete(deploy.TARGET_KEY, deploy.STATUS_KEY)

    incidents = mock.Mock(return_value=mock.Mock(pk=4857))
    with contextlib.ExitStack() as stack:
        calls = stack.enter_context(th.capture_publishes(_deploy_publish))
        for patch in _orchestrate_patches(opts, incidents):
            stack.enter_context(patch)
        _drain(opts)

    th.assert_eq(calls, [], f"no node may be told without a lease, got {calls!r}")
    deployment.refresh_from_db()
    th.assert_eq(deployment.status, "failed",
                 f"expired coordination with no successor is a failure, "
                 f"got {deployment.status!r}")
    th.assert_eq(_last_transition(deployment)["detail"].get("reason"),
                 "lease_expired_before_start",
                 f"the failure must name the expiry, got {_last_transition(deployment)!r}")
    th.assert_true(incidents.called, "expired coordination must file an incident")
    th.assert_in("before the orchestrator", incidents.call_args.args[0],
                 f"the incident must say the lease died before the orchestrator "
                 f"ran, got {incidents.call_args!r}")


@th.django_unit_test("touch_status renews only the lease it owns, and never creates one")
def test_touch_status_is_owner_gated(opts):
    from mojo.apps.edge.services import deploy

    th.assert_eq(deploy.touch_status("nobody"), False,
                 "touching with no lease armed must not create one")
    th.assert_eq(deploy.get_status(), None,
                 "touching with no lease armed must leave the key absent")

    deployment = _arm(SHA_A, [CANARY_ID, opts.me])
    client = deploy.get_client()
    client.expire(deploy.STATUS_KEY, 5)
    th.assert_eq(deploy.touch_status("someone-else"), False,
                 "a foreign deployment must not be able to renew the lease")
    th.assert_true(client.ttl(deploy.STATUS_KEY) <= 5,
                   f"a refused touch must not move the expiry, ttl={client.ttl(deploy.STATUS_KEY)}")
    th.assert_eq(deploy.touch_status(deployment.pk), True,
                 "the owner must be able to renew its own lease")
    th.assert_true(client.ttl(deploy.STATUS_KEY) > 5,
                   f"a renewed lease must carry a full TTL, ttl={client.ttl(deploy.STATUS_KEY)}")
    status = deploy.get_status()
    th.assert_eq((status or {}).get("deployment"), str(deployment.pk),
                 f"renewing must not rewrite the lease body, got {status!r}")
    deploy.clear_status(deployment.pk)


@th.django_unit_test("touch_status extends the target with the lease, and never creates one")
def test_touch_status_extends_target(opts):
    from mojo.apps.edge.services import deploy

    deployment = _arm(SHA_A, [CANARY_ID, opts.me])
    client = deploy.get_client()
    # A push recorded onto this running deploy: the target names another row.
    deploy.set_target(SHA_B, actor="test", deployment_id=str(uuid.uuid4()))
    for key in (deploy.STATUS_KEY, deploy.TARGET_KEY):
        client.expire(key, 5)
    th.assert_eq(deploy.touch_status("someone-else"), False,
                 "a foreign deployment renews nothing")
    for key in (deploy.STATUS_KEY, deploy.TARGET_KEY):
        th.assert_true(client.ttl(key) <= 5,
                       f"a refused touch must not move an expiry, {key} ttl={client.ttl(key)}")
    th.assert_eq(deploy.touch_status(deployment.pk), True, "the owner renews")
    th.assert_true(client.ttl(deploy.TARGET_KEY) > 5,
                   f"the target must be extended with the lease, ttl={client.ttl(deploy.TARGET_KEY)}")
    th.assert_eq((deploy.get_target() or {}).get("sha"), SHA_B,
                 "extending must not rewrite the target")

    client.delete(deploy.TARGET_KEY)
    th.assert_eq(deploy.touch_status(deployment.pk), True,
                 "a missing target does not stop the lease renewal")
    th.assert_eq(deploy.get_target(), None, "a touch must never create a target")
    deploy.clear_status(deployment.pk)


@th.django_unit_test("orchestration is published on priority only when a live engine consumes it, else on default")
def test_orchestrate_channel_falls_back_to_default(opts):
    import contextlib
    from mojo.apps.edge.services import deploy, platform_deploy

    def resumed_channel(roster):
        deployment = _arm(SHA_A, [CANARY_ID, opts.me])
        deploy.get_client().delete(deploy.STATUS_KEY)  # stranded: target, no lease
        with contextlib.ExitStack() as stack:
            calls = stack.enter_context(th.capture_publishes(_deploy_publish))
            stack.enter_context(mock.patch.object(platform_deploy, "_channel_roster", roster))
            resumed = deploy.resume_stranded_target()
        th.assert_eq(resumed, SHA_A, f"the stranded target must be resumed, got {resumed!r}")
        th.assert_eq(len(calls), 1, f"exactly one orchestrate is published, got {calls!r}")
        deploy.get_client().delete(deploy.TARGET_KEY, deploy.STATUS_KEY)
        deployment.delete()
        return calls[0].get("channel")

    seen = []

    def nobody(channel):
        seen.append(channel)
        return []

    th.assert_eq(resumed_channel(nobody), "default",
                 "with no live engine on priority the deploy must still be "
                 "published where engines listen")
    th.assert_eq(seen, ["priority"], f"the roster asked about is priority's, got {seen}")
    th.assert_eq(resumed_channel(lambda channel: ["some-engine"]), "priority",
                 "with a live engine on priority the deploy rides the reserved channel")

    def broken(channel):
        raise RuntimeError("roster unavailable")

    th.assert_eq(resumed_channel(broken), "default",
                 "an unreadable roster must fall back to the channel that always worked")


@th.django_unit_test("the stale sweep files one incident for a deployment that was never orchestrated, and none for one that was")
def test_sweep_reports_never_orchestrated(opts):
    import datetime
    import mojo.apps.incident.reporter as reporter_module
    from django.utils import timezone
    from mojo.apps.edge.models import PlatformDeployment
    from mojo.apps.edge.services import deploy, platform_deploy

    deploy.get_client().delete(deploy.TARGET_KEY, deploy.STATUS_KEY)
    old = timezone.now() - datetime.timedelta(seconds=deploy.status_ttl() + 600)

    def aged(status):
        row = PlatformDeployment.objects.create(
            sha=SHA_A, actor="test", source="test", request_key=str(uuid.uuid4()),
            frozen_roster=[CANARY_ID, opts.me], transitions=[], status=status)
        PlatformDeployment.objects.filter(pk=row.pk).update(modified=old)
        return row

    never = aged(PlatformDeployment.STATUS_REQUESTED)
    driven = aged(PlatformDeployment.STATUS_CANARY)

    incidents = mock.Mock(return_value=mock.Mock(pk=4857))
    with mock.patch.object(reporter_module, "report_event", incidents):
        platform_deploy.reconcile_stale(verify_fleet=lambda *args, **kwargs: None)
        first = incidents.call_count
        platform_deploy.reconcile_stale(verify_fleet=lambda *args, **kwargs: None)

    for row in (never, driven):
        row.refresh_from_db()
        th.assert_eq(row.status, "unknown",
                     f"an aged-out deployment nobody drives ends unknown, got {row.status!r}")
        th.assert_eq(_last_transition(row)["detail"].get("reason"),
                     "coordination_lease_expired",
                     f"the sweep keeps its own reason, got {_last_transition(row)!r}")
    th.assert_eq(first, 1,
                 f"exactly one incident: the never-orchestrated deployment, got {incidents.call_args_list!r}")
    th.assert_eq(incidents.call_count, 1,
                 "a second sweep must not report the same deployment again")
    th.assert_in("never orchestrated", incidents.call_args.args[0],
                 f"the incident must say no orchestrator ran, got {incidents.call_args!r}")
    th.assert_in("4857", [str(v) for v in (never.links or {}).get("incident_events", [])],
                 f"the incident must be linked on the deployment, got {never.links!r}")
    th.assert_eq((driven.links or {}).get("incident_events", []), [],
                 f"a deployment that reached its canary is not this incident, got {driven.links!r}")
    PlatformDeployment.objects.filter(pk__in=[never.pk, driven.pk]).delete()


# --- #4857 review 84971: a successor named by only one coordination key ------
#
# The expiry report ran whenever either key was missing, before the key that
# was still there was asked who owns the plane. A deploy that had been
# replaced was then reported as "no newer deploy took over".


def _successor(opts):
    """A second deployment row, not armed: the test stores the one key it wants."""
    from mojo.apps.edge.models import PlatformDeployment
    return PlatformDeployment.objects.create(
        sha=SHA_B, actor="test", source="test", request_key=str(uuid.uuid4()),
        frozen_roster=[CANARY_ID, opts.me, FLEET_ID], transitions=[], detail={})


@th.django_unit_test("orchestrate: a newer target with no lease left is a supersession, not an expiry")
def test_preflight_newer_target_without_lease_is_superseded(opts):
    import contextlib

    from mojo.apps.edge.services import deploy

    deployment = _arm(SHA_A, [CANARY_ID, opts.me, FLEET_ID])
    _publish_orchestrate(SHA_A, deployment)
    newer = _successor(opts)
    # A's lease expired in the queue after B was recorded as the next target.
    deploy.get_client().delete(deploy.STATUS_KEY)
    deploy.set_target(SHA_B, actor="test", deployment_id=newer.pk)

    incidents = mock.Mock(return_value=mock.Mock(pk=4857))
    with contextlib.ExitStack() as stack:
        calls = stack.enter_context(th.capture_publishes(_deploy_publish))
        for patch in _orchestrate_patches(opts, incidents):
            stack.enter_context(patch)
        _drain(opts)

    th.assert_true(not incidents.called,
                   f"a deploy replaced by a newer one files no incident, "
                   f"got {incidents.call_args_list!r}")
    deployment.refresh_from_db()
    th.assert_eq(deployment.status, "superseded",
                 f"a newer target means superseded, got {deployment.status!r}")
    th.assert_eq(_node_calls(calls), [],
                 f"the replaced deploy must tell no node, got {calls!r}")
    chained = [c for c in calls if c.get("func") == deploy.DEPLOY_ORCHESTRATE_JOB]
    th.assert_eq([c["payload"].get("deployment") for c in chained], [str(newer.pk)],
                 f"the newer target is started once, got {chained!r}")
    th.assert_eq((deploy.get_status() or {}).get("deployment"), str(newer.pk),
                 "and the lease is armed for the newer deployment")
    deploy.get_client().delete(deploy.TARGET_KEY, deploy.STATUS_KEY)


@th.django_unit_test("orchestrate: a newer deploy's lease with no target left is a supersession, and its lease is kept")
def test_preflight_newer_lease_without_target_is_superseded(opts):
    import contextlib

    from mojo.apps.edge.services import deploy

    deployment = _arm(SHA_A, [CANARY_ID, opts.me, FLEET_ID])
    _publish_orchestrate(SHA_A, deployment)
    newer = _successor(opts)
    # B holds the lease; the target key is gone.
    deploy.arm_status(SHA_B, force=True, deployment_id=newer.pk)
    deploy.get_client().delete(deploy.TARGET_KEY)

    incidents = mock.Mock(return_value=mock.Mock(pk=4857))
    with contextlib.ExitStack() as stack:
        calls = stack.enter_context(th.capture_publishes(_deploy_publish))
        for patch in _orchestrate_patches(opts, incidents):
            stack.enter_context(patch)
        _drain(opts)

    th.assert_true(not incidents.called,
                   f"a deploy whose lease a newer one took files no incident, "
                   f"got {incidents.call_args_list!r}")
    deployment.refresh_from_db()
    th.assert_eq(deployment.status, "superseded",
                 f"a lease held by a newer deploy means superseded, not failed, "
                 f"got {deployment.status!r}")
    th.assert_eq(calls, [], f"nothing is told and nothing is chained, got {calls!r}")
    th.assert_eq((deploy.get_status() or {}).get("deployment"), str(newer.pk),
                 "the newer deployment keeps its lease")
    deploy.get_client().delete(deploy.TARGET_KEY, deploy.STATUS_KEY)


@th.django_unit_test("orchestrate: a lease lost mid-canary with a newer target recorded is a supersession, not an expiry")
def test_mid_canary_lost_lease_with_newer_target_is_superseded(opts):
    import contextlib

    from mojo.apps.edge.services import deploy

    deployment = _arm(SHA_A, [CANARY_ID, opts.me, FLEET_ID])
    _publish_orchestrate(SHA_A, deployment)
    newer = _successor(opts)
    reads = []

    def expired_after_a_push(*args, **kwargs):
        reads.append(1)
        if len(reads) == 1:
            # The pre-flight read: this deploy still owns the lease.
            return dict(state=deploy.STATUS_MIGRATING, sha=SHA_A,
                        deployment=str(deployment.pk))
        if len(reads) == 2:
            # While the canary works, a push records B and A's lease expires.
            deploy.get_client().delete(deploy.STATUS_KEY)
            deploy.set_target(SHA_B, actor="test", deployment_id=newer.pk)
        return None

    incidents = mock.Mock(return_value=mock.Mock(pk=4857))
    with contextlib.ExitStack() as stack:
        calls = stack.enter_context(th.capture_publishes(_deploy_publish))
        for patch in _orchestrate_patches(
                opts, incidents,
                canary_timeout=dict(return_value=120),
                get_status=dict(side_effect=expired_after_a_push)):
            stack.enter_context(patch)
        _drain(opts)

    th.assert_true(not incidents.called,
                   f"a deploy replaced mid-canary files no lease incident, "
                   f"got {incidents.call_args_list!r}")
    deployment.refresh_from_db()
    th.assert_eq(deployment.status, "superseded",
                 f"a newer target means superseded, got {deployment.status!r}")
    chained = [c for c in calls if c.get("func") == deploy.DEPLOY_ORCHESTRATE_JOB]
    th.assert_eq([c["payload"].get("deployment") for c in chained], [str(newer.pk)],
                 f"the newer target is started once, got {chained!r}")
    deploy.get_client().delete(deploy.TARGET_KEY, deploy.STATUS_KEY)


@th.django_unit_test("orchestrate: a successor seen mid-canary stays a supersession when its target key is gone at the end")
def test_mid_canary_successor_whose_target_then_disappears_is_superseded(opts):
    import contextlib

    from mojo.apps.edge.services import deploy

    deployment = _arm(SHA_A, [CANARY_ID, opts.me, FLEET_ID])
    _publish_orchestrate(SHA_A, deployment)
    newer = _successor(opts)
    reads = []
    read_target = deploy.get_target
    seen = []

    def expired_after_a_push(*args, **kwargs):
        reads.append(1)
        if len(reads) == 1:
            return dict(state=deploy.STATUS_MIGRATING, sha=SHA_A,
                        deployment=str(deployment.pk))
        if len(reads) == 2:
            deploy.get_client().delete(deploy.STATUS_KEY)
            deploy.set_target(SHA_B, actor="test", deployment_id=newer.pk)
        return None

    def target_gone_once_seen(*args, **kwargs):
        if seen:
            # The read after the one that showed B: the key expired, or Redis
            # was flushed, between the canary loop and the terminal.
            deploy.get_client().delete(deploy.TARGET_KEY)
            return None
        current = read_target(*args, **kwargs)
        if current and current.get("deployment") == str(newer.pk):
            seen.append(1)
        return current

    incidents = mock.Mock(return_value=mock.Mock(pk=4857))
    with contextlib.ExitStack() as stack:
        calls = stack.enter_context(th.capture_publishes(_deploy_publish))
        for patch in _orchestrate_patches(
                opts, incidents,
                canary_timeout=dict(return_value=120),
                get_status=dict(side_effect=expired_after_a_push),
                get_target=dict(side_effect=target_gone_once_seen)):
            stack.enter_context(patch)
        _drain(opts)

    th.assert_eq(seen, [1], "this test needs the canary loop to have seen the newer target")
    th.assert_true(not incidents.called,
                   f"a deploy replaced mid-canary files no incident, "
                   f"got {incidents.call_args_list!r}")
    deployment.refresh_from_db()
    last = (deployment.transitions or [{}])[-1]
    th.assert_eq(deployment.status, "superseded",
                 f"a successor that was seen means superseded even when its target key "
                 f"is gone at the end, got {deployment.status!r} {last!r}")
    th.assert_eq((last.get("detail") or {}).get("next_deployment"), str(newer.pk),
                 "the row names the deployment that replaced it")
    chained = [c for c in calls if c.get("func") == deploy.DEPLOY_ORCHESTRATE_JOB]
    th.assert_eq(chained, [], f"with no target left nothing is chained, got {chained!r}")
    newer.refresh_from_db()
    th.assert_true(newer.status not in ("failed", "superseded"),
                   f"the newer deployment's own row is untouched, got {newer.status!r}")
    deploy.get_client().delete(deploy.TARGET_KEY, deploy.STATUS_KEY)


@th.django_unit_test("the stale sweep files one incident when two sweeps hold the same snapshot")
def test_overlapping_sweeps_report_once(opts):
    """Two sweeps read the same requested row before either closes it: the
    cron claim fails open, and a slow sweep can overlap the next minute's.
    The second sweep runs here, whole, inside the first one, after the first
    has taken its snapshot and just before it closes the row."""
    import datetime
    import mojo.apps.incident.reporter as reporter_module
    from django.utils import timezone
    from mojo.apps.edge.models import PlatformDeployment
    from mojo.apps.edge.services import deploy, platform_deploy

    deploy.get_client().delete(deploy.TARGET_KEY, deploy.STATUS_KEY)
    old = timezone.now() - datetime.timedelta(seconds=deploy.status_ttl() + 600)
    never = PlatformDeployment.objects.create(
        sha=SHA_A, actor="test", source="test", request_key=str(uuid.uuid4()),
        frozen_roster=[CANARY_ID, opts.me], transitions=[
            {"status": "requested", "detail": {"queue": deploy.QUEUED_BY_RECEIVER}}],
        status=PlatformDeployment.STATUS_REQUESTED)
    PlatformDeployment.objects.filter(pk=never.pk).update(modified=old)

    real_transition = platform_deploy.transition
    inner = []

    def other_sweep_gets_there_first(*args, **kwargs):
        # The first transition asked for is the outer sweep's, on the row it
        # snapshotted. Before it runs, the other sweep runs whole.
        if not inner:
            inner.append(None)  # set first: the other sweep transitions too
            inner[0] = platform_deploy.reconcile_stale(
                verify_fleet=lambda *a, **k: None)
        return real_transition(*args, **kwargs)

    incidents = mock.Mock(return_value=mock.Mock(pk=4857))
    with mock.patch.object(reporter_module, "report_event", incidents), \
         mock.patch.object(platform_deploy, "transition",
                           side_effect=other_sweep_gets_there_first):
        outer = platform_deploy.reconcile_stale(verify_fleet=lambda *a, **k: None)

    th.assert_eq(inner, [1], f"the sweep that got there first closes the row, got {inner!r}")
    th.assert_eq(outer, 0, f"the sweep holding the stale snapshot changes nothing, got {outer!r}")
    th.assert_eq(incidents.call_count, 1,
                 f"two overlapping sweeps must file one incident, got {incidents.call_args_list!r}")
    never.refresh_from_db()
    unknown = [t for t in (never.transitions or []) if t.get("status") == "unknown"]
    th.assert_eq(len(unknown), 1,
                 f"and record one transition to unknown, got {never.transitions!r}")
    PlatformDeployment.objects.filter(pk=never.pk).delete()


# ----------------------------------------------------------------------
# one API server at a time after the canary (maestro #14801)
# ----------------------------------------------------------------------
#
# The released branch used to publish to every remaining runner back to back,
# and the terminal then published the orchestrator's own update at once: with
# four API servers, three were out of service together.

API_A = "1111-api-engine"
API_B = "2222-api-engine"
SITES_ID = "3333-sites-engine"


class FakeFleet:
    """Nodes that come back only when the orchestrator polls for them.

    ``deploy.touch_status`` is the hook: the orchestrator renews its lease on
    every poll, just before it sleeps. Each renewal lets the OLDEST node still
    out report its result, so an orchestrator that publishes without waiting
    is caught with two API nodes out. The canary is proven by the lease the
    test arms, so it reports as soon as it is told.
    """

    def __init__(self, deployment, api_roster, results=None, on_poll=None):
        from mojo.apps.edge import asyncjobs
        from mojo.apps.edge.services import deploy

        self.deployment = deployment
        self.api_roster = set(api_roster)
        self.results = dict(results or {})
        self.on_poll = on_poll
        self.told = []
        self.out = []
        self.out_at_publish = []
        self._publish = asyncjobs._publish_deploy_node
        self._touch = deploy.touch_status

    def report(self, runner, state):
        from mojo.apps.edge.services import platform_deploy

        detail = {"phase": "update_script"} if state == "failed" else {}
        platform_deploy.evidence(
            self.deployment.pk, runner, state, detail=detail)

    def publish(self, runner_id, *args, **kwargs):
        job_id = self._publish(runner_id, *args, **kwargs)
        self.told.append(runner_id)
        if kwargs.get("migrate"):
            self.report(runner_id, "deploying")
        elif runner_id in self.api_roster:
            self.out.append(runner_id)
        self.out_at_publish.append((runner_id, list(self.out)))
        return job_id

    def touch(self, *args, **kwargs):
        renewed = self._touch(*args, **kwargs)
        if self.out:
            if self.on_poll:
                self.on_poll(self)
            else:
                runner = self.out[0]
                state = self.results.get(runner, "deploying")
                if state != "silent":
                    self.out.pop(0)
                    self.report(runner, state)
        return renewed


def _run_fleet(opts, deployment, fleet, incidents, **extra):
    """Drive one orchestrate job against a FakeFleet, canary already proven."""
    import contextlib

    from mojo.apps.edge import asyncjobs
    from mojo.apps.edge.services import deploy

    deploy.set_status(
        deploy.STATUS_DEPLOYING, SHA_A, deployment_id=deployment.pk)
    _publish_orchestrate(SHA_A, deployment)
    with contextlib.ExitStack() as stack:
        calls = stack.enter_context(th.capture_publishes(_deploy_publish))
        for patch in _orchestrate_patches(
                opts, incidents,
                touch_status=dict(side_effect=fleet.touch), **extra):
            stack.enter_context(patch)
        stack.enter_context(mock.patch.object(
            asyncjobs, "DEPLOY_POLL_INTERVAL", 0))
        stack.enter_context(mock.patch.object(
            asyncjobs, "_publish_deploy_node", side_effect=fleet.publish))
        _drain(opts)
    deployment.refresh_from_db()
    return calls


def _evidence_states(deployment):
    return {item["runner"]: item["state"]
            for item in (deployment.node_evidence or [])}


@th.django_unit_test("four API servers: no two are ever out of service together")
def test_api_fleet_updates_one_at_a_time(opts):
    from mojo.apps.edge.services import deploy

    api = [CANARY_ID, API_A, API_B, opts.me]
    for label, roster, expected in (
            ("API only", api, [CANARY_ID, API_A, API_B, opts.me]),
            # The other node type sits FIRST in the roster: only the sequence,
            # not roster order, can put it after the last API node.
            ("mixed", [SITES_ID] + api,
             [CANARY_ID, API_A, API_B, SITES_ID, opts.me])):
        deployment = _arm(SHA_A, roster, api_roster=api)
        fleet = FakeFleet(deployment, api)
        incidents = mock.Mock(return_value=mock.Mock(pk=14801))
        _run_fleet(opts, deployment, fleet, incidents)

        for runner, out in fleet.out_at_publish:
            th.assert_true(
                len(out) <= 1,
                f"{label}: telling {runner} left {len(out)} API servers out "
                f"together: {out!r}")
        th.assert_eq(fleet.told, expected,
                     f"{label}: canary, API servers in roster order, other "
                     f"nodes, then the orchestrator — got {fleet.told!r}")
        th.assert_true(not incidents.called,
                       f"{label}: a clean rollout files no incident, "
                       f"got {incidents.call_args_list!r}")
        th.assert_eq(deployment.status, "fleet",
                     f"{label}: a released fleet awaits verification, "
                     f"got {deployment.status!r}")
        th.assert_eq(deploy.get_status(), None,
                     f"{label}: the terminal must clear the lease")


@th.django_unit_test("a failed API server stops the rollout and leaves the rest on the old release")
def test_failed_api_node_stops_rollout(opts):
    from mojo.apps.edge.services import deploy

    api = [CANARY_ID, API_A, API_B, opts.me]
    deployment = _arm(SHA_A, api + [SITES_ID], api_roster=api)
    fleet = FakeFleet(deployment, api, results={API_A: "failed"})
    incidents = mock.Mock(return_value=mock.Mock(pk=14801))
    _run_fleet(opts, deployment, fleet, incidents)

    th.assert_eq(fleet.told, [CANARY_ID, API_A],
                 f"nobody may be told after {API_A} failed, got {fleet.told!r}")
    states = _evidence_states(deployment)
    for runner in (API_B, SITES_ID, opts.me):
        th.assert_true(runner not in states,
                       f"{runner} was never told, yet has evidence {states!r}")
    th.assert_eq(deployment.status, "failed",
                 f"a halted rollout is a failed attempt, got {deployment.status!r}")
    last = _last_transition(deployment)
    th.assert_eq(last["detail"].get("reason"), "fleet_node_failed",
                 f"the row must say a fleet node stopped it, got {last!r}")
    diagnosis = last["detail"].get("diagnosis") or {}
    th.assert_eq(
        (diagnosis.get("runner"), diagnosis.get("phase"),
         diagnosis.get("updated"), diagnosis.get("not_dispatched")),
        (API_A, "update_script", [CANARY_ID], [API_B, SITES_ID, opts.me]),
        f"the diagnosis must split the fleet by release, got {diagnosis!r}")
    th.assert_eq(incidents.call_count, 1,
                 f"exactly one halt incident, got {incidents.call_args_list!r}")
    message = incidents.call_args.args[0]
    for runner in (CANARY_ID, API_A, API_B, SITES_ID, opts.me):
        th.assert_in(runner, message,
                     f"the incident must account for {runner}, got {message!r}")
    th.assert_eq(
        (incidents.call_args.kwargs.get("title"),
         incidents.call_args.kwargs.get("category"),
         incidents.call_args.kwargs.get("level")),
        ("Edge deploy halted", "edge_deploy", 7),
        f"got {incidents.call_args!r}")
    th.assert_in("14801", (deployment.links or {}).get("incident_events") or [],
                 f"the incident must be linked to the row, got {deployment.links!r}")
    th.assert_eq(deploy.get_status(), None, "the halt must clear the lease")


@th.django_unit_test("an API server that never reports stops the rollout, diagnosed from its job")
def test_silent_api_node_stops_rollout(opts):
    from mojo.apps.edge.services import deploy
    from mojo.apps.jobs.models import Job

    api = [CANARY_ID, API_A, API_B, opts.me]
    deployment = _arm(SHA_A, api, api_roster=api)
    fleet = FakeFleet(deployment, api, results={API_A: "silent"})
    node_job = Job.objects.create(
        id=uuid.uuid4().hex, channel=API_A, func=deploy.DEPLOY_NODE_JOB,
        payload={"sha": SHA_A}, status="expired", attempt=0)
    node_job_id = node_job.pk
    publish = fleet._publish

    def publish_as_expired_job(runner_id, *args, **kwargs):
        publish(runner_id, *args, **kwargs)
        return node_job_id

    fleet._publish = publish_as_expired_job
    incidents = mock.Mock(return_value=mock.Mock(pk=14801))
    try:
        _run_fleet(opts, deployment, fleet, incidents,
                   canary_timeout=dict(return_value=1))
    finally:
        node_job.delete()

    th.assert_eq(fleet.told, [CANARY_ID, API_A],
                 f"a silent API server must stop the rollout, got {fleet.told!r}")
    last = _last_transition(deployment)
    th.assert_eq(last["detail"].get("reason"), "fleet_node_failed",
                 f"got {last!r}")
    diagnosis = last["detail"].get("diagnosis") or {}
    th.assert_eq((diagnosis.get("state"), diagnosis.get("node_job")),
                 ("never_started", node_job_id),
                 f"the diagnosis must come from the node's own job, got {diagnosis!r}")
    th.assert_eq(incidents.call_count, 1,
                 f"exactly one halt incident, got {incidents.call_args_list!r}")
    th.assert_in("never started", incidents.call_args.args[0],
                 f"got {incidents.call_args!r}")
    th.assert_eq(deploy.get_status(), None, "the halt must clear the lease")


@th.django_unit_test("a newer deploy taking the lease mid-fleet stops this one quietly")
def test_mid_fleet_lease_taken_stands_down(opts):
    from mojo.apps.edge.services import deploy

    api = [CANARY_ID, API_A, API_B, opts.me]
    deployment = _arm(SHA_A, api, api_roster=api)
    newer = _successor(opts)

    def taken(fleet):
        # A reports healthy in the same poll: being back is not enough to
        # carry on once another deploy drives the fleet.
        fleet.report(fleet.out.pop(0), "deploying")
        deploy.set_target(SHA_B, actor="test", deployment_id=newer.pk)
        deploy.arm_status(SHA_B, force=True, deployment_id=newer.pk)

    fleet = FakeFleet(deployment, api, on_poll=taken)
    incidents = mock.Mock(return_value=mock.Mock(pk=14801))
    calls = _run_fleet(opts, deployment, fleet, incidents)

    th.assert_eq(fleet.told, [CANARY_ID, API_A],
                 f"nobody may be told after the lease moved, got {fleet.told!r}")
    th.assert_true(not incidents.called,
                   f"a supersession is not a failure, got {incidents.call_args_list!r}")
    th.assert_eq(deployment.status, "superseded", f"got {deployment.status!r}")
    chained = [c for c in calls if c.get("func") == deploy.DEPLOY_ORCHESTRATE_JOB]
    th.assert_eq(chained, [],
                 f"the newer deploy already runs; nothing to chain, got {chained!r}")
    th.assert_eq((deploy.get_status() or {}).get("deployment"), str(newer.pk),
                 "the newer deploy must keep its lease")
    deploy.get_client().delete(deploy.TARGET_KEY, deploy.STATUS_KEY)


@th.django_unit_test("a lease lost mid-fleet: chained when a newer target exists, reported when none does")
def test_mid_fleet_lease_lost(opts):
    from mojo.apps.edge.services import deploy

    api = [CANARY_ID, API_A, API_B, opts.me]
    for has_newer in (True, False):
        deployment = _arm(SHA_A, api, api_roster=api)
        newer = _successor(opts) if has_newer else None

        def lost(fleet):
            deploy.get_client().delete(deploy.STATUS_KEY)
            if newer:
                deploy.set_target(SHA_B, actor="test", deployment_id=newer.pk)

        fleet = FakeFleet(deployment, api, on_poll=lost)
        incidents = mock.Mock(return_value=mock.Mock(pk=14801))
        calls = _run_fleet(opts, deployment, fleet, incidents)

        th.assert_eq(fleet.told, [CANARY_ID, API_A],
                     f"newer={has_newer}: the rollout must stop, got {fleet.told!r}")
        chained = [c["payload"].get("deployment") for c in calls
                   if c.get("func") == deploy.DEPLOY_ORCHESTRATE_JOB]
        last = _last_transition(deployment)
        if has_newer:
            th.assert_eq(deployment.status, "superseded", f"got {last!r}")
            th.assert_eq(chained, [str(newer.pk)],
                         f"the newer target is started once, got {chained!r}")
            th.assert_true(not incidents.called,
                           f"got {incidents.call_args_list!r}")
        else:
            th.assert_eq(deployment.status, "failed", f"got {last!r}")
            th.assert_eq(last["detail"].get("reason"), "lease_expired_mid_fleet",
                         f"got {last!r}")
            th.assert_eq((last["detail"].get("diagnosis") or {}).get("waiting_on"),
                         API_A, f"got {last!r}")
            th.assert_eq(chained, [], f"nothing to chain, got {chained!r}")
            message = incidents.call_args.args[0]
            for runner in (CANARY_ID, API_A, API_B, opts.me):
                th.assert_in(runner, message,
                             f"the incident must account for {runner}, got {message!r}")
        deploy.get_client().delete(deploy.TARGET_KEY, deploy.STATUS_KEY)


@th.django_unit_test("a node that failed and cleared the lease is a failed node, not a lost lease")
def test_mid_fleet_failure_outranks_cleared_lease(opts):
    from mojo.apps.edge.services import deploy

    api = [CANARY_ID, API_A, API_B, opts.me]
    deployment = _arm(SHA_A, api, api_roster=api)

    def failed_after_restart(fleet):
        # platform_deploy._finalize_local_outcome's order: evidence, then lease.
        fleet.report(fleet.out.pop(0), "failed")
        deploy.clear_status(deployment.pk)

    fleet = FakeFleet(deployment, api, on_poll=failed_after_restart)
    incidents = mock.Mock(return_value=mock.Mock(pk=14801))
    _run_fleet(opts, deployment, fleet, incidents)

    th.assert_eq(fleet.told, [CANARY_ID, API_A], f"got {fleet.told!r}")
    last = _last_transition(deployment)
    th.assert_eq(last["detail"].get("reason"), "fleet_node_failed",
                 f"the node's own failure is the story, got {last!r}")
    th.assert_eq([c.kwargs.get("title") for c in incidents.call_args_list],
                 ["Edge deploy halted"],
                 f"got {incidents.call_args_list!r}")


# ----------------------------------------------------------------------
# an earlier restart still running, a push mid-rollout, a refused dispatch
# (review of #14801)
# ----------------------------------------------------------------------


def _node_job(runner, deployment, status="running", age=0, **fields):
    """The durable row of a node job another release published for `runner`."""
    from datetime import timedelta

    from django.utils import timezone

    from mojo.apps.edge.services import deploy
    from mojo.apps.jobs.models import Job

    began = timezone.now() - timedelta(seconds=age)
    return Job.objects.create(
        id=uuid.uuid4().hex, channel=runner, func=deploy.DEPLOY_NODE_JOB,
        payload={"sha": deployment.sha, "deployment": str(deployment.pk),
                 "runner": runner},
        status=status, attempt=1,
        started_at=None if status in ("pending", "expired") else began, **fields)


def _finish(job, ago=0):
    from datetime import timedelta

    from django.utils import timezone

    type(job).objects.filter(pk=job.pk).update(
        status="completed",
        finished_at=timezone.now() - timedelta(seconds=ago))


def _restarting(runners):
    """Servers with a node job running, or whose engine is about to be killed."""
    from datetime import timedelta

    from django.db.models import Q
    from django.utils import timezone

    from mojo.apps.edge import asyncjobs
    from mojo.apps.edge.services import deploy
    from mojo.apps.jobs.models import Job

    killed = timezone.now() - timedelta(seconds=asyncjobs.ENGINE_RECYCLE_WINDOW)
    return sorted(Job.objects.filter(
        Q(status="running") | Q(finished_at__gt=killed),
        func=deploy.DEPLOY_NODE_JOB,
        channel__in=list(runners)).values_list("channel", flat=True))


def _clear_node_jobs(opts):
    from mojo.apps.edge.services import deploy
    from mojo.apps.jobs.models import Job

    Job.objects.filter(
        func=deploy.DEPLOY_NODE_JOB,
        channel__in=[CANARY_ID, API_A, API_B, SITES_ID, opts.me]).delete()
    deploy.get_client().delete(deploy.TARGET_KEY, deploy.STATUS_KEY)


def _push(sha, roster):
    """A push recorded while another release holds the lease: target only."""
    from mojo.apps.edge.models import PlatformDeployment
    from mojo.apps.edge.services import deploy

    row = PlatformDeployment.objects.create(
        sha=sha, actor="test", source="test", request_key=str(uuid.uuid4()),
        frozen_roster=list(roster), transitions=[],
        detail={"api_roster": [r for r in roster if r != SITES_ID]})
    deploy.set_target(sha, actor="test", deployment_id=row.pk)
    return row


def _orchestrate_on(opts, runner, payload, fleet, incidents, **extra):
    """Run one orchestrate payload as `runner`'s engine would."""
    import contextlib

    from mojo.apps.edge import asyncjobs

    job = mock.Mock(payload=dict(payload), runner_id=runner)
    with contextlib.ExitStack() as stack:
        calls = stack.enter_context(th.capture_publishes(_deploy_publish))
        for patch in _orchestrate_patches(
                opts, incidents,
                touch_status=dict(side_effect=fleet.touch), **extra):
            stack.enter_context(patch)
        stack.enter_context(mock.patch.object(
            asyncjobs, "DEPLOY_POLL_INTERVAL", 0))
        stack.enter_context(mock.patch.object(
            asyncjobs, "_publish_deploy_node", side_effect=fleet.publish))
        asyncjobs.deploy_orchestrate(job)
    fleet.deployment.refresh_from_db()
    return calls


def _chained(calls):
    from mojo.apps.edge.services import deploy

    return [c for c in calls if c.get("func") == deploy.DEPLOY_ORCHESTRATE_JOB]


class WaitingFleet(FakeFleet):
    """A fleet whose earlier restart ends after a few polls.

    A few polls later that server's engine has been killed and is back: the
    job's finish time is moved past the window, so no test sleeps through it.
    Proves the canary itself when told, since the lease this release arms is
    not pre-set, and records which servers were still restarting at every
    dispatch.
    """

    def __init__(self, deployment, api_roster, earlier=None, polls=3, **kwargs):
        super().__init__(deployment, api_roster, **kwargs)
        self.earlier = earlier
        self.polls = polls
        self.waited = 0
        self.restarting_at_publish = []

    def publish(self, runner_id, *args, **kwargs):
        from mojo.apps.edge.services import deploy

        self.restarting_at_publish.append(
            (runner_id, _restarting(self.api_roster)))
        job_id = super().publish(runner_id, *args, **kwargs)
        if kwargs.get("migrate"):
            deploy.set_status(deploy.STATUS_DEPLOYING, self.deployment.sha,
                              deployment_id=self.deployment.pk)
        return job_id

    def touch(self, *args, **kwargs):
        from mojo.apps.edge import asyncjobs

        if self.earlier is not None and not self.told:
            self.waited += 1
            if self.waited == self.polls:
                _finish(self.earlier)
            elif self.waited == self.polls * 2:
                _finish(self.earlier, ago=asyncjobs.ENGINE_RECYCLE_WINDOW + 1)
        return super().touch(*args, **kwargs)


@th.django_unit_test("a timed-out server still restarting holds back the next release until its job ends")
def test_next_release_waits_for_a_timed_out_restart(opts):
    from mojo.apps.edge.services import deploy

    _clear_node_jobs(opts)
    api = [CANARY_ID, API_A, API_B, opts.me]
    first = _arm(SHA_A, api, api_roster=api)
    node_job = _node_job(API_A, first)
    pushed = []

    def push_once(fleet):
        # A stays silent; a push lands while it is out.
        if not pushed:
            pushed.append(_push(SHA_B, api))

    fleet = FakeFleet(first, api, on_poll=push_once)
    publish = fleet._publish
    fleet._publish = lambda *a, **k: (publish(*a, **k), node_job.pk)[1]
    halted = mock.Mock(return_value=mock.Mock(pk=14801))
    calls = _run_fleet(opts, first, fleet, halted,
                       canary_timeout=dict(return_value=1))
    try:
        th.assert_eq(fleet.told, [CANARY_ID, API_A], f"got {fleet.told!r}")
        th.assert_eq([c.kwargs.get("title") for c in halted.call_args_list],
                     ["Edge deploy halted"], f"got {halted.call_args_list!r}")
        th.assert_in("14801", (first.links or {}).get("incident_events") or [],
                     "the halt must stay linked to the replaced release")
        th.assert_eq(first.status, "superseded", f"got {first.status!r}")
        chained = _chained(calls)
        th.assert_eq([c["payload"]["deployment"] for c in chained],
                     [str(pushed[0].pk)], f"the push starts once, got {chained!r}")

        second = WaitingFleet(pushed[0], api, earlier=node_job)
        incidents = mock.Mock(return_value=mock.Mock(pk=14802))
        _orchestrate_on(opts, opts.me, chained[0]["payload"], second, incidents)
        th.assert_eq(second.restarting_at_publish[0], (CANARY_ID, []),
                     f"the next release told a server while {API_A} was still "
                     f"restarting: {second.restarting_at_publish!r}")
        th.assert_eq(second.told, [CANARY_ID, API_A, API_B, opts.me],
                     f"once {API_A}'s job ends the release runs, got {second.told!r}")
        th.assert_true(not incidents.called, f"got {incidents.call_args_list!r}")
    finally:
        _clear_node_jobs(opts)


@th.django_unit_test("an earlier restart that never ends fails the release before anyone is told, and a retry proceeds")
def test_unresolved_restart_fails_once_and_retry_proceeds(opts):
    from mojo.apps.edge import asyncjobs
    from mojo.apps.edge.services import deploy

    _clear_node_jobs(opts)
    api = [CANARY_ID, API_A, API_B, opts.me]
    limit = deploy.SCRIPT_TIMEOUT + getattr(asyncjobs, "RESTART_MARGIN", 120)
    try:
        # One second short of the limit: it passes while the release waits.
        earlier = _arm(SHA_B, api, api_roster=api)
        _node_job(API_A, earlier, age=limit - 1)
        deploy.clear_status(earlier.pk)
        blocked = _arm(SHA_A, api, api_roster=api)
        fleet = WaitingFleet(blocked, api)
        incidents = mock.Mock(return_value=mock.Mock(pk=14803))
        _orchestrate_on(opts, opts.me, {"deployment": str(blocked.pk)},
                        fleet, incidents)
        th.assert_eq(fleet.told, [], f"nobody may be told, got {fleet.told!r}")
        last = _last_transition(blocked)
        th.assert_eq((blocked.status, last["detail"].get("reason")),
                     ("failed", "previous_restart_unresolved"), f"got {last!r}")
        th.assert_eq(incidents.call_count, 1, f"got {incidents.call_args_list!r}")
        th.assert_in(API_A, incidents.call_args.args[0],
                     f"the incident must name the server, got {incidents.call_args!r}")
        th.assert_eq(deploy.get_status(), None, "the lease must be released")

        retry = _arm(SHA_A, api, api_roster=api)
        again = WaitingFleet(retry, api)
        incidents = mock.Mock(return_value=mock.Mock(pk=14804))
        _orchestrate_on(opts, opts.me, {"deployment": str(retry.pk)},
                        again, incidents)
        th.assert_eq(again.told, [CANARY_ID, API_A, API_B, opts.me],
                     f"a job already past the limit must not block a retry, "
                     f"got {again.told!r}")
        th.assert_true(not incidents.called, f"got {incidents.call_args_list!r}")
    finally:
        _clear_node_jobs(opts)


@th.django_unit_test("a new release waits for the previous release's last server to finish updating itself")
def test_next_release_waits_for_the_previous_orchestrator(opts):
    from mojo.apps.edge.services import deploy

    api = [CANARY_ID, API_A, API_B, opts.me]
    for runner in (API_A, opts.me):
        _clear_node_jobs(opts)
        try:
            # The previous release cleared its lease, then told its own server.
            previous = _arm(SHA_B, api, api_roster=api)
            deploy.clear_status(previous.pk)
            node_job = _node_job(opts.me, previous)
            current = _arm(SHA_A, api, api_roster=api)
            fleet = WaitingFleet(current, api, earlier=node_job)
            incidents = mock.Mock(return_value=mock.Mock(pk=14805))
            payload = {"sha": SHA_A, "deployment": str(current.pk)}
            calls = _orchestrate_on(opts, runner, payload, fleet, incidents)
            if runner == opts.me:
                # This engine is killed seconds after its own update ends, so
                # the wait has to move to a server that is not restarting.
                th.assert_eq(fleet.told, [],
                             f"told a server while {opts.me} was restarting: "
                             f"{fleet.restarting_at_publish!r}")
                moved = _chained(calls)
                th.assert_eq([c["channel"] for c in moved], [CANARY_ID],
                             f"one hand-over to a free API server, got {moved!r}")
                th.assert_eq((deploy.get_status() or {}).get("deployment"),
                             str(current.pk), "the lease travels with the release")
                fleet.waited = 0
                calls = _orchestrate_on(opts, CANARY_ID, moved[0]["payload"],
                                        fleet, incidents)
                th.assert_eq(_chained(calls), [], "it is handed over only once")
            th.assert_eq(fleet.restarting_at_publish[0][1], [],
                         f"told a server while {opts.me} was restarting: "
                         f"{fleet.restarting_at_publish!r}")
            th.assert_eq(sorted(fleet.told), sorted(api),
                         f"every server is updated once, got {fleet.told!r}")
            th.assert_true(not incidents.called, f"got {incidents.call_args_list!r}")
        finally:
            _clear_node_jobs(opts)


@th.django_unit_test("finished, expired and long-dead node jobs never hold a release back")
def test_settled_node_jobs_do_not_hold_a_release(opts):
    from datetime import timedelta

    from django.utils import timezone

    from mojo.apps.edge.services import deploy

    _clear_node_jobs(opts)
    api = [CANARY_ID, API_A, API_B, opts.me]
    try:
        previous = _arm(SHA_B, api, api_roster=api)
        deploy.clear_status(previous.pk)
        past = timezone.now() - timedelta(minutes=5)
        _node_job(API_A, previous, status="completed", age=600, finished_at=past)
        _node_job(API_A, previous, status="expired", finished_at=past)
        _node_job(API_B, previous, status="pending", expires_at=past)
        _node_job(API_B, previous, age=deploy.SCRIPT_TIMEOUT + 3600)
        current = _arm(SHA_A, api, api_roster=api)
        fleet = WaitingFleet(current, api)
        incidents = mock.Mock(return_value=mock.Mock(pk=14806))
        _orchestrate_on(opts, opts.me, {"deployment": str(current.pk)},
                        fleet, incidents)
        th.assert_eq(fleet.told, [CANARY_ID, API_A, API_B, opts.me],
                     f"got {fleet.told!r}")
        th.assert_true(not incidents.called, f"got {incidents.call_args_list!r}")
    finally:
        _clear_node_jobs(opts)


WHILE_A_IS_OUT = "while A is out"


def _push_mid_rollout(opts, label, roster, told, moment):
    """One rollout with a push landing at `moment`; the lease is not touched.

    `moment` is WHILE_A_IS_OUT, or the runner whose dispatch check it lands in.
    """
    from mojo.apps.edge.services import deploy

    deploy.get_client().delete(deploy.TARGET_KEY, deploy.STATUS_KEY)
    in_api = [runner for runner in roster if runner != SITES_ID]
    deployment = _arm(SHA_A, roster, api_roster=in_api)
    pushed = []

    def back_after_push(fleet):
        pushed.append(_push(SHA_B, roster))
        fleet.report(fleet.out.pop(0), "deploying")

    fleet = FakeFleet(
        deployment, in_api,
        on_poll=back_after_push if moment == WHILE_A_IS_OUT else None)
    publish = fleet._publish

    def push_then_publish(runner_id, *args, **kwargs):
        # Between the orchestrator's own look at the target and the guard.
        if runner_id == moment:
            pushed.append(_push(SHA_B, roster))
        return publish(runner_id, *args, **kwargs)

    fleet._publish = push_then_publish
    incidents = mock.Mock(return_value=mock.Mock(pk=14807))
    calls = _run_fleet(opts, deployment, fleet, incidents)

    th.assert_eq(fleet.told, told, f"{label}: got {fleet.told!r}")
    th.assert_eq(deployment.status, "superseded",
                 f"{label}: the replaced release must end, got {deployment.status!r}")
    reasons = [(item.get("detail") or {}).get("reason")
               for item in deployment.transitions]
    th.assert_in("target_moved_mid_fleet", reasons, f"{label}: got {reasons!r}")
    th.assert_eq([c["payload"]["deployment"] for c in _chained(calls)],
                 [str(pushed[0].pk)],
                 f"{label}: the newer release starts once, got {calls!r}")
    th.assert_eq((deploy.get_status() or {}).get("deployment"),
                 str(pushed[0].pk), f"{label}: the newer release owns the lease")
    th.assert_true(not incidents.called,
                   f"{label}: got {incidents.call_args_list!r}")
    deploy.get_client().delete(deploy.TARGET_KEY, deploy.STATUS_KEY)


@th.django_unit_test("a push mid-rollout with API servers left stops it and starts the newer release once")
def test_push_mid_rollout_api_left(opts):
    _push_mid_rollout(opts, "API servers left", [CANARY_ID, API_A, API_B, opts.me],
                      [CANARY_ID, API_A], WHILE_A_IS_OUT)


@th.django_unit_test("a push mid-rollout with only other nodes left stops it and starts the newer release once")
def test_push_mid_rollout_other_left(opts):
    _push_mid_rollout(opts, "only other nodes left",
                      [CANARY_ID, API_A, SITES_ID, opts.me],
                      [CANARY_ID, API_A], WHILE_A_IS_OUT)


@th.django_unit_test("a push landing inside the dispatch check is a replaced release, not a broken one")
def test_push_during_dispatch_check(opts):
    for label, roster, moment in (
            ("API server", [CANARY_ID, API_A, API_B, opts.me], API_B),
            ("other node", [CANARY_ID, API_A, SITES_ID, opts.me], SITES_ID),
            ("the orchestrator itself", [CANARY_ID, API_A, opts.me], opts.me)):
        _push_mid_rollout(opts, label, roster, [CANARY_ID, API_A], moment)


@th.django_unit_test("a dispatch that fails halts the release and never strands the lease")
def test_dispatch_error_halts_and_releases_the_lease(opts):
    from mojo.apps.edge.services import deploy

    api = [CANARY_ID, API_A, opts.me]
    roster = api + [SITES_ID]
    for broken, told in ((CANARY_ID, []), (API_A, [CANARY_ID]),
                         (SITES_ID, [CANARY_ID, API_A]),
                         (opts.me, [CANARY_ID, API_A, SITES_ID])):
        _clear_node_jobs(opts)
        deployment = _arm(SHA_A, roster, api_roster=api)
        fleet = FakeFleet(deployment, api)
        publish = fleet._publish

        def refuse(runner_id, *args, **kwargs):
            if runner_id == broken:
                raise RuntimeError("redis password=dispatch-sentinel")
            return publish(runner_id, *args, **kwargs)

        fleet._publish = refuse
        incidents = mock.Mock(return_value=mock.Mock(pk=14808))
        calls = _run_fleet(opts, deployment, fleet, incidents)

        th.assert_eq(fleet.told, told, f"{broken}: got {fleet.told!r}")
        th.assert_eq(deploy.get_status(), None, f"{broken}: the lease was left held")
        last = _last_transition(deployment)
        th.assert_eq((deployment.status, last["detail"].get("reason")),
                     ("failed", "dispatch_failed"), f"{broken}: got {last!r}")
        th.assert_eq([c.kwargs.get("title") for c in incidents.call_args_list],
                     ["Edge deploy halted"], f"{broken}: got {incidents.call_args_list!r}")
        th.assert_in(broken, incidents.call_args.args[0], f"got {incidents.call_args!r}")
        th.assert_true("sentinel" not in str(incidents.call_args_list)
                       and "sentinel" not in str(deployment.transitions),
                       "provider exception text must never be recorded")
        th.assert_eq(_chained(calls), [], f"{broken}: nothing to chain")


@th.django_unit_test("a failure recorded between the evidence read and the lease read is still the node's failure")
def test_failure_between_evidence_and_lease_reads(opts):
    from mojo.apps.edge.services import deploy, platform_deploy

    _clear_node_jobs(opts)
    api = [CANARY_ID, API_A, API_B, opts.me]
    deployment = _arm(SHA_A, api, api_roster=api)
    fleet = FakeFleet(deployment, api, results={API_A: "silent"})
    read = platform_deploy.latest_evidence
    failed = []

    def read_then_fail(value, runner):
        observed = read(value, runner)
        if runner == API_A and not failed:
            # _finalize_local_outcome's order: evidence, row, lease.
            failed.append(1)
            fleet.report(API_A, "failed")
            platform_deploy.transition(
                deployment.pk, "failed", {"reason": "post_restart_failed"})
            deploy.clear_status(deployment.pk)
        return observed

    incidents = mock.Mock(return_value=mock.Mock(pk=14809))
    with mock.patch.object(platform_deploy, "latest_evidence",
                           side_effect=read_then_fail):
        _run_fleet(opts, deployment, fleet, incidents)

    th.assert_eq(fleet.told, [CANARY_ID, API_A], f"got {fleet.told!r}")
    th.assert_eq([c.kwargs.get("title") for c in incidents.call_args_list],
                 ["Edge deploy halted"],
                 f"a failed node is not a lost lease, got {incidents.call_args_list!r}")
    reasons = [(item.get("detail") or {}).get("reason")
               for item in deployment.transitions]
    th.assert_true("lease_expired_mid_fleet" not in reasons, f"got {reasons!r}")


@th.django_unit_test("a failed API server files its own event and one halt event, no more")
def test_failed_api_node_files_two_events(opts):
    from mojo.apps.edge import asyncjobs

    _clear_node_jobs(opts)
    api = [CANARY_ID, API_A, API_B, opts.me]
    deployment = _arm(SHA_A, api, api_roster=api)

    def fail_for_real(fleet):
        runner = fleet.out.pop(0)
        asyncjobs._node_deploy_failed(
            str(deployment.pk), SHA_A, mock.Mock(runner_id=runner), False,
            phase="update_script", message=f"update script failed on {runner}")

    fleet = FakeFleet(deployment, api, on_poll=fail_for_real)
    incidents = mock.Mock(side_effect=[mock.Mock(pk=14810), mock.Mock(pk=14811)])
    _run_fleet(opts, deployment, fleet, incidents)

    th.assert_eq([c.kwargs.get("title") for c in incidents.call_args_list],
                 ["Edge deploy node failed", "Edge deploy halted"],
                 f"got {incidents.call_args_list!r}")
    th.assert_eq((deployment.links or {}).get("incident_events"),
                 ["14810", "14811"], f"got {deployment.links!r}")


@th.django_unit_test("a release replaced, or losing its lease, while it waits for an earlier restart tells nobody")
def test_release_ends_while_waiting_for_earlier_restart(opts):
    from mojo.apps.edge.services import deploy

    api = [CANARY_ID, API_A, API_B, opts.me]
    for event, status, reason in (
            ("push", "superseded", "target_moved_before_start"),
            ("lease lost", "failed", "lease_expired_before_start")):
        _clear_node_jobs(opts)
        try:
            previous = _arm(SHA_B, api, api_roster=api)
            deploy.clear_status(previous.pk)
            _node_job(API_A, previous)
            current = _arm(SHA_A, api, api_roster=api)
            fleet = WaitingFleet(current, api)
            touch, pushed, polls = fleet.touch, [], []

            def during_the_wait(*args, **kwargs):
                renewed = touch(*args, **kwargs)
                polls.append(1)
                if len(polls) == 3 and event == "push":
                    pushed.append(_push(SHA_B, api))
                elif len(polls) == 3:
                    deploy.get_client().delete(deploy.STATUS_KEY)
                return renewed

            fleet.touch = during_the_wait
            incidents = mock.Mock(return_value=mock.Mock(pk=14812))
            calls = _orchestrate_on(
                opts, opts.me, {"deployment": str(current.pk)}, fleet, incidents)
            th.assert_eq(fleet.told, [], f"{event}: got {fleet.told!r}")
            reasons = [(item.get("detail") or {}).get("reason")
                       for item in current.transitions]
            th.assert_eq(current.status, status, f"{event}: got {reasons!r}")
            th.assert_in(reason, reasons, f"{event}: got {reasons!r}")
            th.assert_in("waiting_for_earlier_restart", reasons,
                         f"{event}: the wait must be visible, got {reasons!r}")
            th.assert_eq([c["payload"]["deployment"] for c in _chained(calls)],
                         [str(row.pk) for row in pushed], f"{event}: got {calls!r}")
            th.assert_eq(incidents.call_count, 0 if pushed else 1,
                         f"{event}: got {incidents.call_args_list!r}")
        finally:
            _clear_node_jobs(opts)


def _just_restarted_canary(opts, runner):
    """A push during the previous release's last step, with two API servers.

    The server that just restarted is always the next canary. `runner` picks
    the release up.
    """
    from mojo.apps.edge.services import deploy

    api = [CANARY_ID, opts.me]
    _clear_node_jobs(opts)
    try:
        previous = _arm(SHA_B, api, api_roster=api)
        deploy.clear_status(previous.pk)
        node_job = _node_job(CANARY_ID, previous)
        _finish(node_job)
        current = _arm(SHA_A, api, api_roster=api)
        fleet = WaitingFleet(current, api, earlier=node_job)
        incidents = mock.Mock(return_value=mock.Mock(pk=14813))
        calls = _orchestrate_on(
            opts, runner, {"deployment": str(current.pk)}, fleet, incidents)
        if runner == CANARY_ID:
            th.assert_eq(fleet.told, [], f"got {fleet.told!r}")
            moved = _chained(calls)
            th.assert_eq([c["channel"] for c in moved], [opts.me],
                         f"the restarting server hands over, got {moved!r}")
            fleet.waited = 0
            _orchestrate_on(opts, opts.me, moved[0]["payload"], fleet, incidents)
        th.assert_eq(fleet.restarting_at_publish,
                     [(CANARY_ID, []), (opts.me, [])],
                     "a server was told while an engine was about to be killed")
        th.assert_true(not incidents.called, f"got {incidents.call_args_list!r}")
    finally:
        _clear_node_jobs(opts)


@th.django_unit_test("the other server waits until a just-updated server's engine has been killed")
def test_other_server_waits_for_the_engine(opts):
    _just_restarted_canary(opts, opts.me)


@th.django_unit_test("a just-updated server hands over, and is not told until its engine has been killed")
def test_restarting_server_hands_over_and_is_waited_for(opts):
    _just_restarted_canary(opts, CANARY_ID)


@th.django_unit_test("a finished restart is waited out, never unresolved, however long ago it started")
def test_finished_restart_is_never_unresolved(opts):
    from mojo.apps.edge.services import deploy

    _clear_node_jobs(opts)
    api = [CANARY_ID, API_A, opts.me]
    try:
        previous = _arm(SHA_B, api, api_roster=api)
        deploy.clear_status(previous.pk)
        node_job = _node_job(API_A, previous, age=deploy.SCRIPT_TIMEOUT + 3600)
        _finish(node_job)
        current = _arm(SHA_A, api, api_roster=api)
        fleet = WaitingFleet(current, api, earlier=node_job)
        incidents = mock.Mock(return_value=mock.Mock(pk=14814))
        _orchestrate_on(opts, opts.me, {"deployment": str(current.pk)},
                        fleet, incidents)
        reasons = [(item.get("detail") or {}).get("reason")
                   for item in current.transitions]
        th.assert_true("previous_restart_unresolved" not in reasons
                       and not incidents.called,
                       f"got {reasons!r}, {incidents.call_args_list!r}")
        th.assert_eq(fleet.restarting_at_publish,
                     [(runner, []) for runner in (CANARY_ID, API_A, opts.me)],
                     "it is waited out, then everyone is told once")
    finally:
        _clear_node_jobs(opts)


# ----------------------------------------------------------------------
# one orchestrator per release (second review of #14801)
# ----------------------------------------------------------------------


def _race_the_terminal(opts, receive, before_claim=None):
    """The old release's final self-update against a real receiver.

    The old release clears its lease; `receive` then records its target and
    is held at its lease claim. The old release's own dispatch sees the new
    target and re-enters the terminal. With `before_claim`, the receiver is
    let through just before the terminal takes the lease, and `before_claim`
    gets the new deployment; without it the terminal goes first.

    Returns the old row, the new row, every publish, and what the receiver
    answered.
    """
    import contextlib
    import threading

    from django.db import connection

    from mojo.apps.edge.services import deploy, platform_deploy

    _clear_node_jobs(opts)
    api = [CANARY_ID, API_A, API_B, opts.me]
    old = _arm(SHA_A, api, api_roster=api)
    fleet = FakeFleet(old, api)
    at_claim, go = threading.Event(), threading.Event()
    answers, errors, settled = [], [], []

    def receiver():
        try:
            answers.append(receive(old))
        except Exception as err:
            errors.append(err)
        finally:
            at_claim.set()
            connection.close()

    thread = threading.Thread(target=receiver, daemon=True)
    arm, clear = deploy.arm_status, deploy.clear_status

    def finish_receiver():
        go.set()
        thread.join(20)
        th.assert_true(not thread.is_alive(), "the receiver never finished")

    def clear_then_receive(deployment_id=None, claim=None):
        cleared = clear(deployment_id, claim=claim)
        if str(deployment_id) == str(old.pk) and thread.ident is None:
            thread.start()
            th.assert_true(at_claim.wait(20), "the receiver never got to its claim")
        return cleared

    def terminal_takes_the_lease(real):
        def take(*args, **kwargs):
            if before_claim is not None and not settled:
                settled.append(1)
                finish_receiver()
                before_claim(platform_deploy.get(
                    deploy.get_target()["deployment"]))
            return real(*args, **kwargs)
        return take

    terminal_arm = terminal_takes_the_lease(arm)

    def arm_or_wait(*args, **kwargs):
        if threading.current_thread() is thread:
            at_claim.set()
            go.wait(20)
            return arm(*args, **kwargs)
        return terminal_arm(*args, **kwargs)

    incidents = mock.Mock(return_value=mock.Mock(pk=14815))
    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.object(deploy, "clear_status", clear_then_receive))
        stack.enter_context(mock.patch.object(deploy, "arm_status", arm_or_wait))
        if hasattr(deploy, "claim_successor"):
            stack.enter_context(mock.patch.object(
                deploy, "claim_successor",
                terminal_takes_the_lease(deploy.claim_successor)))
        stack.enter_context(mock.patch.object(
            platform_deploy, "edge_roster", return_value=(list(api), list(api))))
        stack.callback(go.set)
        # Outlives the old release's run, to see a receiver that finishes
        # last. The old release's own job is really queued.
        calls = stack.enter_context(th.capture_publishes(
            lambda call: _deploy_publish(call) and call.get("channel") != CHANNEL))
        _run_fleet(opts, old, fleet, incidents)
        finish_receiver()
    th.assert_eq(errors, [], f"the receiver raised {errors!r}")
    th.assert_eq(fleet.told, [CANARY_ID, API_A, API_B],
                 f"the old release told its fleet, not itself, got {fleet.told!r}")
    th.assert_true(not incidents.called, f"got {incidents.call_args_list!r}")
    return old, platform_deploy.get(deploy.get_target()["deployment"]), calls, answers


def _push_received(old):
    from mojo.apps.edge.services import deploy

    return deploy.request_deploy(
        SHA_B, actor="test", source="test", idempotency_key=str(uuid.uuid4()))


def _retry_received(old):
    from mojo.apps.edge.services import platform_deploy

    return platform_deploy.same_sha_retry(
        old, actor="test", idempotency_key=str(uuid.uuid4()))


def _one_orchestrator(opts, receive, before_claim):
    """Whoever claims first, the new release starts once and tells one canary."""
    from mojo.apps.edge.services import deploy

    try:
        old, new, calls, _answers = _race_the_terminal(opts, receive, before_claim)
        th.assert_true(new.pk != old.pk, "the receiver opens its own deployment")
        chained = _chained(calls)
        th.assert_eq([c["payload"]["deployment"] for c in chained], [str(new.pk)],
                     f"one orchestrator for one release, got {chained!r}")
        th.assert_eq(old.status, "superseded", f"got {old.status!r}")
        th.assert_eq((deploy.get_status() or {}).get("deployment"), str(new.pk),
                     "the new release holds the lease")

        fleet = WaitingFleet(new, new.frozen_roster)
        incidents = mock.Mock(return_value=mock.Mock(pk=14816))
        told = _orchestrate_on(opts, opts.me, chained[0]["payload"], fleet, incidents)
        th.assert_eq([c["channel"] for c in _node_calls(told) if c["payload"]["migrate"]],
                     [CANARY_ID], f"one first server is told, got {told!r}")
        th.assert_eq(fleet.told, [CANARY_ID, API_A, API_B, opts.me],
                     f"every server is told once, got {fleet.told!r}")
        th.assert_true(not incidents.called, f"got {incidents.call_args_list!r}")
    finally:
        _clear_node_jobs(opts)


@th.django_unit_test("a push that claims the lease before the ending release does starts one orchestrator")
def test_push_claims_before_the_terminal(opts):
    _one_orchestrator(opts, _push_received, before_claim=lambda new: None)


@th.django_unit_test("Retry same SHA that claims the lease before the ending release does starts one orchestrator")
def test_retry_claims_before_the_terminal(opts):
    _one_orchestrator(opts, _retry_received, before_claim=lambda new: None)


@th.django_unit_test("an ending release that claims the lease before the receiver does starts one orchestrator")
def test_terminal_claims_before_the_receiver(opts):
    for receive in (_push_received, _retry_received):
        _one_orchestrator(opts, receive, before_claim=None)


@th.django_unit_test("an ending release that stalls until the new one has run does not start it again")
def test_stalled_terminal_does_not_restart_the_new_release(opts):
    from mojo.apps.edge import asyncjobs
    from mojo.apps.edge.services import deploy

    ran = []
    # Taken before the old release's fleet patches them: the new release runs
    # nested inside the old one and must not report to its fleet.
    publish, touch = asyncjobs._publish_deploy_node, deploy.touch_status

    def run_it(new):
        fleet = WaitingFleet(new, new.frozen_roster)
        fleet._publish, fleet._touch = publish, touch
        _orchestrate_on(opts, opts.me, {"deployment": str(new.pk)}, fleet,
                        mock.Mock(return_value=mock.Mock(pk=14817)))
        ran.append((new.status, list(fleet.told), deploy.get_status()))

    try:
        _old, new, calls, answers = _race_the_terminal(opts, _push_received, run_it)
        th.assert_eq(answers, [True], "the receiver started the new release")
        th.assert_eq(ran, [("fleet", [CANARY_ID, API_A, API_B, opts.me], None)],
                     f"the new release ran to its own last restart, got {ran!r}")
        th.assert_eq([c["payload"]["deployment"] for c in _chained(calls)],
                     [str(new.pk)], f"it is not started again, got {_chained(calls)!r}")
        th.assert_eq(new.status, "fleet", f"its row is left alone, got {new.status!r}")
        th.assert_eq(deploy.get_status(), None, "no lease is left behind")
    finally:
        _clear_node_jobs(opts)


@th.django_unit_test("a new release the ending one cannot publish is failed and leaves no lease")
def test_terminal_publish_failure_rolls_back(opts):
    from mojo.apps.edge import asyncjobs
    from mojo.apps.edge.services import deploy

    _clear_node_jobs(opts)
    api = [CANARY_ID, API_A, opts.me]
    try:
        old = _arm(SHA_A, api, api_roster=api)
        new = _push(SHA_B, api)
        raised = None
        with th.capture_publishes(
                _deploy_publish,
                side_effect=RuntimeError("redis password=chain-sentinel")) as calls:
            try:
                asyncjobs._deploy_terminal(
                    SHA_A, opts.me, framework=None, released=False,
                    deployment_id=str(old.pk))
            except Exception as err:
                raised = err
        new.refresh_from_db()
        th.assert_eq(len(_chained(calls)), 1, f"got {calls!r}")
        last = (new.transitions or [{}])[-1]
        th.assert_eq((new.status, (last.get("detail") or {}).get("reason")),
                     ("failed", "orchestrator_publish_failed"), f"got {last!r}")
        th.assert_eq(deploy.get_status(), None, "no lease is left behind")
        th.assert_true(isinstance(raised, deploy.DeploymentCoordinationError)
                       and "sentinel" not in str(raised),
                       f"the job fails without provider text, got {raised!r}")
    finally:
        _clear_node_jobs(opts)


@th.django_unit_test("a hand-over nobody picks up tells nobody, is reported, and a retry goes through")
def test_unclaimed_hand_over_is_reported_and_retried(opts):
    import datetime

    import mojo.apps.incident.reporter as reporter_module
    from django.utils import timezone

    from mojo.apps.edge.models import PlatformDeployment
    from mojo.apps.edge.services import deploy, platform_deploy

    _clear_node_jobs(opts)
    api = [CANARY_ID, API_A, opts.me]
    try:
        previous = _arm(SHA_B, api, api_roster=api)
        deploy.clear_status(previous.pk)
        node_job = _node_job(opts.me, previous)
        current = _arm(SHA_A, api, api_roster=api)
        platform_deploy.transition(
            current.pk, "requested", {"queue": deploy.QUEUED_BY_RECEIVER})
        fleet = WaitingFleet(current, api)
        incidents = mock.Mock(return_value=mock.Mock(pk=14818))
        calls = _orchestrate_on(
            opts, opts.me, {"deployment": str(current.pk)}, fleet, incidents)
        th.assert_eq([c["channel"] for c in _chained(calls)], [CANARY_ID],
                     f"handed to a free API server, got {calls!r}")
        th.assert_true(_chained(calls)[0].get("expires_in"), "the hand-over can expire")

        # The chosen server never has a free worker: the job expires, and the
        # lease and target, renewed together at the hand-over, expire after it.
        th.assert_eq(deploy.resume_stranded_target(), None,
                     "a live lease is not taken from whoever may still run")
        deploy.get_client().delete(deploy.TARGET_KEY, deploy.STATUS_KEY)
        _finish(node_job, ago=600)
        PlatformDeployment.objects.filter(pk=current.pk).update(
            modified=timezone.now() - datetime.timedelta(
                seconds=deploy.status_ttl() + 600))
        with mock.patch.object(reporter_module, "report_event", incidents), \
             th.capture_publishes(_deploy_publish) as swept:
            th.assert_eq(deploy.resume_stranded_target(), None, "nothing to resume")
            platform_deploy.reconcile_stale(verify_fleet=lambda *a, **k: None)
        current.refresh_from_db()
        th.assert_eq((current.status, swept, fleet.told), ("unknown", [], []),
                     "the release ends with nobody told")
        th.assert_eq([c.kwargs.get("title") for c in incidents.call_args_list],
                     ["Edge deploy was never orchestrated"],
                     f"got {incidents.call_args_list!r}")

        with mock.patch.object(platform_deploy, "edge_roster",
                               return_value=(list(api), list(api))), \
             th.capture_publishes(_deploy_publish) as retried:
            retry = _retry_received(current)
        th.assert_eq(len(_chained(retried)), 1, f"got {retried!r}")
        again = WaitingFleet(retry, api)
        _orchestrate_on(opts, opts.me, _chained(retried)[0]["payload"], again, incidents)
        th.assert_eq(again.told, [CANARY_ID, API_A, opts.me], f"got {again.told!r}")
    finally:
        _clear_node_jobs(opts)


# --- the other two starters: the receiver and the stranded-target sweep -----


def _at_transition(detail_key, detail_value, before):
    """Run `before(deployment)` once, just before a matching row note is written."""
    from mojo.apps.edge.services import platform_deploy

    real, done = platform_deploy.transition, []

    def write(value, status, detail=None, **kwargs):
        if not done and (detail or {}).get(detail_key) == detail_value:
            done.append(1)
            before(platform_deploy.get(value))
        return real(value, status, detail, **kwargs)

    return mock.patch.object(platform_deploy, "transition", write)


def _at_claim(before):
    """Run `before(deployment)` once, just before a starter claims the lease."""
    from mojo.apps.edge.services import deploy, platform_deploy

    real, done = deploy.arm_status, []

    def arm(sha, force=False, deployment_id=None):
        if not done:
            done.append(1)
            before(platform_deploy.get(deployment_id))
        return real(sha, force=force, deployment_id=deployment_id)

    return mock.patch.object(deploy, "arm_status", arm)


def _receiving(api):
    from mojo.apps.edge.services import platform_deploy

    return mock.patch.object(
        platform_deploy, "edge_roster", return_value=(list(api), list(api)))


def _release_runs(opts, told):
    """A `before` that runs the whole release, through its own last restart."""
    def run(deployment):
        fleet = WaitingFleet(deployment, deployment.frozen_roster)
        _orchestrate_on(opts, opts.me, {"deployment": str(deployment.pk)}, fleet,
                        mock.Mock(return_value=mock.Mock(pk=14819)))
        told.append(list(fleet.told))
    return run


def _chained_then_runs(opts, told):
    """The ending release starts this target, and it runs, while a starter stalls."""
    from mojo.apps.edge.services import deploy

    run = _release_runs(opts, told)

    def before(deployment):
        th.assert_true(deploy.claim_successor(
            deployment.sha, deployment.pk, ending=None), "the ending release claims")
        run(deployment)
    return before


def _stalled_receiver(opts, stall):
    from mojo.apps.edge.models import PlatformDeployment
    from mojo.apps.edge.services import deploy

    _clear_node_jobs(opts)
    api, told = [CANARY_ID, API_A, API_B, opts.me], []
    try:
        with _receiving(api), stall(_chained_then_runs(opts, told)), \
             th.capture_publishes(_deploy_publish) as calls:
            started = _push_received(None)
        row = PlatformDeployment.objects.latest("created")
        th.assert_eq(told, [api], "every server is told once")
        th.assert_eq(_chained(calls), [], "it must not start again")
        th.assert_eq((started, row.status, deploy.get_status()), (False, "fleet", None),
                     "this call started nothing, and no lease is left behind")
    finally:
        _clear_node_jobs(opts)


@th.django_unit_test("a receiver that stalls before its claim until its release has run does not start it again")
def test_receiver_stalled_before_its_claim(opts):
    _stalled_receiver(opts, _at_claim)


@th.django_unit_test("a receiver that stalls before noting its target until its release has run does not start it again")
def test_receiver_stalled_before_its_note(opts):
    _stalled_receiver(opts, lambda before: _at_transition(
        "coordination", "target_recorded", before))


@th.django_unit_test("a stranded-target sweep that stalls until the release has run does not start it again")
def test_stalled_sweep_does_not_restart_the_release(opts):
    from mojo.apps.edge.services import deploy

    _clear_node_jobs(opts)
    api = [CANARY_ID, API_A, API_B, opts.me]
    try:
        row, told = _push(SHA_B, api), []
        with _at_claim(_chained_then_runs(opts, told)), \
             th.capture_publishes(_deploy_publish) as calls:
            resumed = deploy.resume_stranded_target()
        row.refresh_from_db()
        th.assert_eq(told, [api], "every server is told once")
        th.assert_eq(_chained(calls), [], "it must not start again")
        th.assert_eq((resumed, row.status, deploy.get_status()), (None, "fleet", None),
                     "nothing is resumed, and no lease is left behind")
    finally:
        _clear_node_jobs(opts)


@th.django_unit_test("a receiver that finishes late never sets a running release back")
def test_late_receiver_leaves_a_running_release_alone(opts):
    from mojo.apps.edge import asyncjobs
    from mojo.apps.edge.models import PlatformDeployment
    from mojo.apps.edge.services import platform_deploy

    _clear_node_jobs(opts)
    api = [CANARY_ID, API_A, opts.me]

    def reaches_its_canary(deployment):
        platform_deploy.transition(
            deployment.pk, "canary", {"runner": opts.me}, framework=FRAMEWORK)

    try:
        with _receiving(api), \
             _at_transition("queue", "orchestrator_published", reaches_its_canary), \
             th.capture_publishes(_deploy_publish) as calls:
            started = _push_received(None)
            row = PlatformDeployment.objects.latest("created")
            th.assert_eq(row.status, "canary", f"set back to {row.status!r}")
            asyncjobs._publish_deploy_node(
                API_A, SHA_B, FRAMEWORK, migrate=False,
                deployment_id=str(row.pk), api_cohort=True)
        th.assert_eq(started, True, "this call did start the release")
        th.assert_eq([c["channel"] for c in _node_calls(calls)], [API_A],
                     f"the next server can still be told, got {calls!r}")
    finally:
        _clear_node_jobs(opts)


@th.django_unit_test("the sweep does not restart a release that finished before its receiver did")
def test_sweep_leaves_a_release_that_outran_its_receiver(opts):
    from mojo.apps.edge.models import PlatformDeployment
    from mojo.apps.edge.services import deploy

    _clear_node_jobs(opts)
    api = [CANARY_ID, API_A, API_B, opts.me]
    try:
        told = []
        with _receiving(api), \
             _at_transition("queue", "orchestrator_published", _release_runs(opts, told)), \
             th.capture_publishes(_deploy_publish) as calls:
            started = _push_received(None)
            resumed = deploy.resume_stranded_target()
        row = PlatformDeployment.objects.latest("created")
        th.assert_eq((started, told), (True, [api]), "the release ran once")
        th.assert_eq((resumed, len(_chained(calls))), (None, 1),
                     f"the sweep starts nothing, got {_chained(calls)!r}")
        th.assert_eq(row.status, "fleet", f"got {row.status!r}")
    finally:
        _clear_node_jobs(opts)


@th.django_unit_test("a replayed push says started only when its own orchestrator was really published")
def test_replayed_push_reports_what_happened(opts):
    import contextlib
    import datetime

    from django.utils import timezone

    from mojo.apps.edge import asyncjobs
    from mojo.apps.edge.models import PlatformDeployment
    from mojo.apps.edge.services import deploy, platform_deploy

    api = [CANARY_ID, API_A, opts.me]

    def push_twice(expected, label, broken=None, *patches):
        key = str(uuid.uuid4())

        def push():
            return deploy.request_deploy(
                SHA_B, actor="test", source="test", idempotency_key=key)

        _clear_node_jobs(opts)
        with contextlib.ExitStack() as stack:
            stack.enter_context(_receiving(api))
            stack.enter_context(th.capture_publishes(_deploy_publish, side_effect=broken))
            for patch in patches:
                stack.enter_context(patch)
            try:
                first = push()
            except deploy.DeploymentCoordinationError:
                first = "raised"
        with _receiving(api), th.capture_publishes(_deploy_publish) as calls:
            again = push()
        th.assert_eq((first, again), expected, label)
        th.assert_eq(calls, [], f"{label}: a replay publishes nothing")

    def ran(deployment):
        platform_deploy.transition(deployment.pk, "canary", {"runner": opts.me})

    def replaced(deployment):
        platform_deploy.transition(
            deployment.pk, "superseded", {"reason": "target_moved_before_start"})

    try:
        push_twice((True, True), "started")
        push_twice((True, True), "started, and at its canary before the note", None,
                   _at_transition("queue", "orchestrator_published", ran))
        push_twice((True, True), "started, and replaced before the note", None,
                   _at_transition("queue", "orchestrator_published", replaced))
        push_twice(("raised", False), "the publish failed", RuntimeError("queue down"))

        # Recorded onto a live release, then started and run by that one.
        key = str(uuid.uuid4())
        _clear_node_jobs(opts)
        ending = _arm(SHA_A, api, api_roster=api)
        with _receiving(api), th.capture_publishes(_deploy_publish):
            first = deploy.request_deploy(
                SHA_B, actor="test", source="test", idempotency_key=key)
            row = PlatformDeployment.objects.latest("created")
            asyncjobs._start_successor(
                SHA_A, str(ending.pk), {"sha": SHA_B, "deployment": str(row.pk)})
            platform_deploy.transition(row.pk, "canary", {"runner": opts.me})
            again = deploy.request_deploy(
                SHA_B, actor="test", source="test", idempotency_key=key)
        th.assert_eq((first, again), (False, False),
                     "another release started it, not this push")

        # Died between its claim and its publish, and something newer was
        # requested since, so the stale sweep closed it.
        class Died(BaseException):
            pass

        key = str(uuid.uuid4())
        _clear_node_jobs(opts)
        with _receiving(api), th.capture_publishes(_deploy_publish, side_effect=Died()):
            try:
                deploy.request_deploy(
                    SHA_B, actor="test", source="test", idempotency_key=key)
            except Died:
                pass
        row = PlatformDeployment.objects.latest("created")
        PlatformDeployment.objects.create(
            sha=SHA_A, source="test", request_key=str(uuid.uuid4()),
            frozen_roster=[], status="converged")
        deploy.get_client().delete(deploy.TARGET_KEY, deploy.STATUS_KEY)
        PlatformDeployment.objects.filter(pk=row.pk).update(
            modified=timezone.now() - datetime.timedelta(
                seconds=deploy.status_ttl() + 600))
        with mock.patch("mojo.apps.incident.reporter.report_event",
                        return_value=mock.Mock(pk=14820)):
            platform_deploy.reconcile_stale(verify_fleet=lambda *a, **k: None)
        row.refresh_from_db()
        th.assert_eq(row.status, "unknown", f"got {row.status!r}")
        with _receiving(api):
            again = deploy.request_deploy(
                SHA_B, actor="test", source="test", idempotency_key=key)
        th.assert_eq(again, False, "nothing was ever published for it")
    finally:
        _clear_node_jobs(opts)


@th.django_unit_test("a failed publish leaves the row failed and no lease, whoever was starting it")
def test_every_starter_rolls_back_a_failed_publish(opts):
    from mojo.apps.edge import asyncjobs
    from mojo.apps.edge.models import PlatformDeployment
    from mojo.apps.edge.services import deploy

    api = [CANARY_ID, API_A, opts.me]

    def receiver():
        with _receiving(api):
            _push_received(None)

    def sweep():
        _push(SHA_B, api)
        th.assert_eq(deploy.resume_stranded_target(), None, "the sweep stays quiet")

    def terminal():
        ending = _arm(SHA_A, api, api_roster=api)
        row = _push(SHA_B, api)
        asyncjobs._start_successor(
            SHA_A, str(ending.pk), {"sha": SHA_B, "deployment": str(row.pk)})

    try:
        for starter, raises in ((receiver, True), (sweep, False), (terminal, True)):
            _clear_node_jobs(opts)
            raised = None
            with th.capture_publishes(
                    _deploy_publish,
                    side_effect=RuntimeError("redis password=start-sentinel")) as calls:
                try:
                    starter()
                except deploy.DeploymentCoordinationError as err:
                    raised = err
            who = starter.__name__
            row = PlatformDeployment.objects.latest("created")
            last = row.transitions[-1]
            th.assert_eq(len(_chained(calls)), 1, f"{who}: got {calls!r}")
            th.assert_eq(bool(raised), raises, f"{who}: got {raised!r}")
            th.assert_eq((row.status, (last.get("detail") or {}).get("reason")),
                         ("failed", "orchestrator_publish_failed"), f"{who}: got {last!r}")
            th.assert_eq(deploy.get_status(), None, f"{who}: the lease was left held")
            th.assert_true("sentinel" not in str(row.transitions) + str(raised),
                           f"{who}: provider text must never be recorded")
    finally:
        _clear_node_jobs(opts)


@th.django_unit_test("a starter that cannot read its row gives the lease back, and the sweep starts the release")
def test_unreadable_row_releases_the_claim(opts):
    from mojo.apps.edge.models import PlatformDeployment
    from mojo.apps.edge.services import deploy

    _clear_node_jobs(opts)
    api = [CANARY_ID, API_A, opts.me]

    def database_gone(deployment):
        raise RuntimeError("could not connect: password=row-sentinel")

    raised = None
    try:
        with _receiving(api), _at_transition("queue", "publishing", database_gone), \
             th.capture_publishes(_deploy_publish) as calls:
            try:
                _push_received(None)
            except deploy.DeploymentCoordinationError as err:
                raised = err
        row = PlatformDeployment.objects.latest("created")
        th.assert_true(raised is not None and "sentinel" not in str(raised),
                       f"the caller is told, without provider text, got {raised!r}")
        th.assert_eq((calls, row.status, deploy.get_status()), ([], "requested", None),
                     "nothing is published and the lease is free")
        with th.capture_publishes(_deploy_publish) as calls:
            resumed = deploy.resume_stranded_target()
        th.assert_eq((resumed, len(_chained(calls))), (SHA_B, 1), f"got {calls!r}")
    finally:
        _clear_node_jobs(opts)


# --- the orchestrator itself: one deployment begins once -------------------


def _retried_by_hand(opts, deployment, fleet, incidents):
    """Retry a dead orchestrator job as the Jobs admin does, and run the copy."""
    from datetime import timedelta

    from django.utils import timezone

    from mojo.apps.edge.services import deploy
    from mojo.apps.jobs.models import Job
    from mojo.apps.jobs.services.job_actions import JobActionsService

    now = timezone.now()
    dead = Job.objects.create(
        id=uuid.uuid4().hex, channel=CHANNEL, func=deploy.DEPLOY_ORCHESTRATE_JOB,
        payload={"sha": deployment.sha, "deployment": str(deployment.pk)},
        status="failed", attempt=1, started_at=now - timedelta(seconds=60),
        finished_at=now)
    try:
        answer = JobActionsService.retry_job(dead)
        th.assert_true(answer.get("status"), f"the retry was refused: {answer!r}")
        copy = Job.objects.get(pk=answer["new_job_id"])
        th.assert_eq((copy.func, copy.payload), (dead.func, dead.payload),
                     "the copy asks for the same release")
        return _orchestrate_on(opts, opts.me, copy.payload, fleet, incidents)
    finally:
        Job.objects.filter(
            channel=CHANNEL, func=deploy.DEPLOY_ORCHESTRATE_JOB).delete()


def _retried_mid_release(opts, status, newer=False):
    """A copy that starts after the release did changes nothing at all."""
    from mojo.apps.edge.services import deploy, platform_deploy

    _clear_node_jobs(opts)
    api = [CANARY_ID, API_A, API_B, opts.me]
    try:
        row = _arm(SHA_A, api, api_roster=api)
        platform_deploy.transition(
            row.pk, "canary", {"runner": opts.me}, expected=["requested"],
            framework=FRAMEWORK)
        if status == "fleet":
            platform_deploy.transition(row.pk, "fleet", {"canary": CANARY_ID})
        _node_job(API_A if status == "fleet" else CANARY_ID, row)
        successor = _push(SHA_B, api) if newer else None
        row.refresh_from_db()
        before = (row.status, row.transitions, row.links,
                  deploy.get_status(), deploy.get_target())
        fleet = WaitingFleet(row, api)
        incidents = mock.Mock(return_value=mock.Mock(pk=14821))
        calls = _retried_by_hand(opts, row, fleet, incidents)
        th.assert_eq((fleet.told, calls), ([], []),
                     "the copy tells no server and starts no other release")
        after = (row.status, row.transitions, row.links,
                 deploy.get_status(), deploy.get_target())
        th.assert_eq(after, before, "the row, the lease and the target are untouched")
        th.assert_true(not incidents.called, f"got {incidents.call_args_list!r}")
        if successor is not None:
            successor.refresh_from_db()
            th.assert_eq((successor.status, successor.transitions), ("requested", []),
                         "the newer release still waits for the running one")
    finally:
        _clear_node_jobs(opts)


@th.django_unit_test("an orchestrator job retried by hand while a later server restarts tells nobody")
def test_job_retried_mid_fleet(opts):
    _retried_mid_release(opts, "fleet")


@th.django_unit_test("an orchestrator job retried by hand while the first server restarts tells nobody")
def test_job_retried_mid_canary(opts):
    _retried_mid_release(opts, "canary")


@th.django_unit_test("an orchestrator job retried by hand with a newer push waiting supersedes and starts nothing")
def test_job_retried_with_a_newer_target(opts):
    for status in ("canary", "fleet"):
        _retried_mid_release(opts, status, newer=True)


@th.django_unit_test("two orchestrators of one release that both waited: one tells a first server, the other leaves")
def test_two_waiting_copies_start_once(opts):
    from mojo.apps.edge import asyncjobs
    from mojo.apps.edge.services import deploy

    class EngineDied(BaseException):
        """Ends the winner just after it told its first server."""

    class DiesAfterTelling(WaitingFleet):
        def publish(self, *args, **kwargs):
            super().publish(*args, **kwargs)
            raise EngineDied()

    _clear_node_jobs(opts)
    api = [CANARY_ID, API_A, API_B, opts.me]
    claimed = []
    try:
        previous = _arm(SHA_B, api, api_roster=api)
        deploy.clear_status(previous.pk)
        earlier = _node_job(API_A, previous)
        row = _arm(SHA_A, api, api_roster=api)
        payload = {"deployment": str(row.pk)}
        incidents = mock.Mock(return_value=mock.Mock(pk=14822))
        winner = DiesAfterTelling(row, api)

        class Overtaken(WaitingFleet):
            """While this copy waits, the other one's wait ends and it starts."""

            def touch(self, *args, **kwargs):
                renewed = super().touch(*args, **kwargs)
                row.refresh_from_db()
                waiting = (row.transitions or [{}])[-1].get("detail") or {}
                if not claimed and waiting.get("reason") == "waiting_for_earlier_restart":
                    _finish(earlier, ago=asyncjobs.ENGINE_RECYCLE_WINDOW + 1)
                    try:
                        _orchestrate_on(opts, CANARY_ID, payload, winner, incidents)
                    except EngineDied:
                        pass
                    row.refresh_from_db()
                    claimed.append((row.status, row.transitions, deploy.get_status()))
                return renewed

        loser = Overtaken(row, api)
        _orchestrate_on(opts, opts.me, payload, loser, incidents)
        th.assert_eq((len(claimed), winner.told), (1, [API_A]),
                     "the first to finish waiting tells the first server")
        th.assert_eq(loser.told, [], "the other copy tells nobody")
        th.assert_eq((row.status, row.transitions, deploy.get_status()), claimed[0],
                     "it leaves the row and the lease as the winner left them")
        th.assert_eq(row.status, "canary", f"got {row.status!r}")
        th.assert_true(not incidents.called, f"got {incidents.call_args_list!r}")
    finally:
        _clear_node_jobs(opts)


@th.django_unit_test("an orchestrator job retried by hand before its release started runs it once")
def test_job_retried_before_the_release_started(opts):
    _clear_node_jobs(opts)
    api = [CANARY_ID, API_A, API_B, opts.me]
    try:
        row = _arm(SHA_A, api, api_roster=api)
        fleet = WaitingFleet(row, api)
        incidents = mock.Mock(return_value=mock.Mock(pk=14823))
        _retried_by_hand(opts, row, fleet, incidents)
        th.assert_eq((fleet.told, row.status), (api, "fleet"),
                     "every server is told once")
        th.assert_true(not incidents.called, f"got {incidents.call_args_list!r}")
        again = WaitingFleet(row, api)
        _retried_by_hand(opts, row, again, incidents)
        th.assert_eq(again.told, [], "a second retry tells nobody")
    finally:
        _clear_node_jobs(opts)


# --- an earlier restart on a server that went silent (review 336875) --------


def _reap(job, lose_event=False):
    """One pass of the real job reaper, as that server's new engine runs it.

    `lose_event` fails only the insert of the event that follows the job's own
    save, then runs a second, clean pass.
    """
    import contextlib
    import time

    from django.db import OperationalError

    from mojo.apps.jobs.models import JobEvent

    from mojo.apps.jobs.job_engine import JobEngine

    class OnePass:
        stopped = False

        def is_set(self):
            return self.stopped

        def wait(self, seconds):
            self.stopped = True

    broken = mock.patch.object(
        JobEvent.objects, "create", side_effect=OperationalError("connection lost"))
    engine = JobEngine(channels=[job.channel], max_workers=1)
    processing = engine.keys.processing(job.channel)
    try:
        for fault in ([broken] if lose_event else []) + [contextlib.nullcontext()]:
            engine.redis.zadd(processing, {job.pk: int(time.time() * 1000) - 3600000})
            engine.redis.delete(engine.keys.reaper_lock(job.channel))
            engine.running, engine.stop_event = True, OnePass()
            with fault:
                engine._reaper_loop()
    finally:
        engine.running = False
        engine.executor.shutdown(wait=True)
        engine.redis.delete(processing, engine.keys.reaper_lock(job.channel))
    job.refresh_from_db()


def _age_finish(job, seconds=60):
    from datetime import timedelta

    from django.utils import timezone

    type(job).objects.filter(pk=job.pk).update(
        finished_at=timezone.now() - timedelta(seconds=seconds))
    job.refresh_from_db()


def _halted_with_one_out(opts, runner=API_A, **job_fields):
    """A release that gave up on `runner`, whose update is still running."""
    from mojo.apps.edge.services import deploy, platform_deploy

    _clear_node_jobs(opts)
    api = [CANARY_ID, API_A, API_B, opts.me]
    halted = _arm(SHA_A, api, api_roster=api)
    job_fields.setdefault("age", 605)
    node_job = _node_job(runner, halted, **job_fields)
    platform_deploy.evidence(halted.pk, runner, "dispatched")
    platform_deploy.transition(halted.pk, "failed", {"reason": "fleet_node_failed"})
    deploy.clear_status(halted.pk)
    return halted, node_job


def _retried_with(opts, halted, visible):
    """The real Retry same SHA, with only `visible` API servers reporting."""
    from mojo.apps.edge.services import platform_deploy

    with mock.patch.object(platform_deploy, "edge_roster",
                           return_value=(list(visible), list(visible))), \
         th.capture_publishes(_deploy_publish) as calls:
        retry = platform_deploy.same_sha_retry(
            halted, actor="test", idempotency_key=str(uuid.uuid4()))
    th.assert_eq(len(_chained(calls)), 1, f"the retry starts once, got {calls!r}")
    return retry, _chained(calls)[0]["payload"]


class SilentServerFleet(WaitingFleet):
    """Notes who may still be restarting, silent servers included."""

    def __init__(self, deployment, api_roster, **kwargs):
        super().__init__(deployment, api_roster, **kwargs)
        self.settled_by = None

    def publish(self, runner_id, *args, **kwargs):
        result = super().publish(runner_id, *args, **kwargs)
        self.restarting_at_publish[-1] = (
            runner_id, _restarting([CANARY_ID, API_A, API_B]))
        return result

    def touch(self, *args, **kwargs):
        if self.settled_by is not None and not self.told:
            self.waited += 1
            if self.waited == self.polls:
                self.settled_by()
        return super().touch(*args, **kwargs)


def _incident_sink():
    return mock.Mock(return_value=mock.Mock(pk=14830))


def _silent_server_holds_release(opts, visible):
    try:
        halted, node_job = _halted_with_one_out(opts)
        retry, payload = _retried_with(opts, halted, visible)
        fleet = SilentServerFleet(retry, visible, earlier=node_job)
        incidents = _incident_sink()
        _orchestrate_on(opts, opts.me, payload, fleet, incidents)
        th.assert_eq(
            fleet.restarting_at_publish, [(runner, []) for runner in visible],
            f"{len(visible)} visible: told a server while {API_A} was restarting")
        th.assert_true(fleet.waited >= fleet.polls * 2,
                       "it waited out the job and then the engine window")
        waits = [(item.get("detail") or {}).get("waiting_on")
                 for item in retry.transitions]
        th.assert_in([API_A], waits, f"the row names the server, got {waits!r}")
        th.assert_true(not incidents.called, f"got {incidents.call_args_list!r}")
    finally:
        _clear_node_jobs(opts)


@th.django_unit_test("a server that went silent mid-update still holds the next release until its job ends")
def test_silent_server_holds_release_three_visible(opts):
    _silent_server_holds_release(opts, [CANARY_ID, API_B, opts.me])


@th.django_unit_test("a silent server holds the next release even when only one API server is still visible")
def test_silent_server_holds_release_one_visible(opts):
    _silent_server_holds_release(opts, [opts.me])


def _silent_server_never_ends(opts, visible):
    from mojo.apps.edge import asyncjobs
    from mojo.apps.edge.services import deploy

    limit = deploy.SCRIPT_TIMEOUT + asyncjobs.RESTART_MARGIN
    try:
        halted, _job = _halted_with_one_out(opts, age=limit - 1)
        retry, payload = _retried_with(opts, halted, visible)
        fleet, incidents = SilentServerFleet(retry, visible), _incident_sink()
        _orchestrate_on(opts, opts.me, payload, fleet, incidents)
        th.assert_eq(fleet.told, [], f"nobody may be told, got {fleet.told!r}")
        last = _last_transition(retry)
        th.assert_eq((retry.status, last["detail"].get("reason")),
                     ("failed", "previous_restart_unresolved"), f"got {last!r}")
        th.assert_eq([c.kwargs.get("title") for c in incidents.call_args_list],
                     ["Edge deploy blocked by an earlier restart"],
                     f"got {incidents.call_args_list!r}")
        th.assert_in(API_A, incidents.call_args.args[0], "it names the server")

        again, payload = _retried_with(opts, retry, visible)
        fleet, incidents = SilentServerFleet(again, visible), _incident_sink()
        _orchestrate_on(opts, opts.me, payload, fleet, incidents)
        th.assert_eq(fleet.told, visible, f"the next retry runs, got {fleet.told!r}")
        th.assert_true(not incidents.called, f"got {incidents.call_args_list!r}")
    finally:
        _clear_node_jobs(opts)


@th.django_unit_test("a silent server whose update never ends fails the release at the limit, and the next retry goes through")
def test_silent_server_never_ends_three_visible(opts):
    _silent_server_never_ends(opts, [CANARY_ID, API_B, opts.me])


@th.django_unit_test("the same limit holds when only one API server is still visible")
def test_silent_server_never_ends_one_visible(opts):
    _silent_server_never_ends(opts, [opts.me])


def _reaped(opts, status, age=605, lose_event=False):
    """A halted release whose server is back, its update's job closed by the reaper."""
    from datetime import timedelta

    from django.utils import timezone

    from mojo.apps.jobs.models import JobEvent

    # The node job's own expiry decides which of its two endings the reaper writes.
    expiry = timedelta(seconds=-5 if status == "expired" else 600)
    halted, node_job = _halted_with_one_out(
        opts, age=age, expires_at=timezone.now() + expiry)
    _reap(node_job, lose_event)
    th.assert_eq(node_job.status, status, "the reaper closes the lost job")
    events = JobEvent.objects.filter(job=node_job, event=status).count()
    th.assert_eq(events, 0 if lose_event else 1, "the reaper's own event")
    _age_finish(node_job)
    return halted, node_job


def _reaped_job_holds_until_the_report(opts, status, lose_event=False, change=None):
    from mojo.apps.edge.services import platform_deploy

    api = [CANARY_ID, API_A, API_B, opts.me]
    for state in ("deploying", "identity_pending", "proven", "failed"):
        try:
            halted, node_job = _reaped(opts, status, lose_event=lose_event)
            if change:
                change(node_job)
            retry, payload = _retried_with(opts, halted, api)
            fleet, incidents = SilentServerFleet(retry, api), _incident_sink()
            told_at_report = []

            def report():
                told_at_report.append(list(fleet.told))
                # What Admin Verify can write while the update still runs.
                platform_deploy.evidence(halted.pk, API_A, "identity_mismatch")

            def settle():
                report()
                fleet.waited, fleet.settled_by = 0, lambda: (
                    told_at_report.append(list(fleet.told)),
                    platform_deploy.evidence(halted.pk, API_A, state))

            fleet.settled_by = settle
            _orchestrate_on(opts, opts.me, payload, fleet, incidents)
            label = f"closed as {status}, then reported {state}"
            th.assert_eq(told_at_report, [[], []],
                         f"{label}: nobody is told before the report")
            th.assert_eq(fleet.told, api, f"{label}: then everyone is, once")
            th.assert_true(not incidents.called,
                           f"{label}: got {incidents.call_args_list!r}")
        finally:
            _clear_node_jobs(opts)


@th.django_unit_test("a node job the reaper closed as failed is lost, not over: the next release waits for the server's report")
def test_job_reaped_as_failed_holds(opts):
    _reaped_job_holds_until_the_report(opts, "failed")


@th.django_unit_test("a node job the reaper closed as expired is lost, not over: the next release waits for the server's report")
def test_job_reaped_as_expired_holds(opts):
    _reaped_job_holds_until_the_report(opts, "expired")


def _reaped_job_keeps_the_limit(opts, status, lose_event=False):
    from mojo.apps.edge import asyncjobs
    from mojo.apps.edge.services import deploy

    api = [CANARY_ID, API_A, API_B, opts.me]
    limit = deploy.SCRIPT_TIMEOUT + asyncjobs.RESTART_MARGIN
    try:
        halted, _job = _reaped(opts, status, age=limit - 2, lose_event=lose_event)
        retry, payload = _retried_with(opts, halted, api)
        fleet, incidents = SilentServerFleet(retry, api), _incident_sink()
        _orchestrate_on(opts, opts.me, payload, fleet, incidents)
        last = _last_transition(retry)
        th.assert_eq((fleet.told, last["detail"].get("reason")),
                     ([], "previous_restart_unresolved"), f"{status}: got {last!r}")
        th.assert_eq(incidents.call_count, 1,
                     f"{status}: got {incidents.call_args_list!r}")

        again, payload = _retried_with(opts, retry, api)
        fleet, incidents = SilentServerFleet(again, api), _incident_sink()
        _orchestrate_on(opts, opts.me, payload, fleet, incidents)
        th.assert_eq((fleet.told, incidents.called), (api, False),
                     f"{status}: a job past the limit is ignored")
    finally:
        _clear_node_jobs(opts)


@th.django_unit_test("a job reaped as failed that nobody reports on fails the release at the limit, and is ignored after it")
def test_reaped_job_keeps_the_limit_failed(opts):
    _reaped_job_keeps_the_limit(opts, "failed")


@th.django_unit_test("a job reaped as expired that nobody reports on fails the release at the limit, and is ignored after it")
def test_reaped_job_keeps_the_limit_expired(opts):
    _reaped_job_keeps_the_limit(opts, "expired")


# --- a lost job is still recognized (review 336902) -------------------------


@th.django_unit_test("a job reaped while its event could not be saved still holds the next release until the report")
def test_job_reaped_without_its_event_holds(opts):
    _reaped_job_holds_until_the_report(opts, "failed", lose_event=True)


@th.django_unit_test("a job reaped without its event that nobody reports on fails the release at the limit, and is ignored after it")
def test_reaped_job_keeps_the_limit_without_its_event(opts):
    _reaped_job_keeps_the_limit(opts, "failed", lose_event=True)


@th.django_unit_test("a job reaped by a server whose django-mojo words the reason differently still holds")
def test_job_reaped_with_other_wording_holds(opts):
    def reword(job):
        type(job).objects.filter(pk=job.pk).update(last_error="max retries exceeded")

    _reaped_job_holds_until_the_report(opts, "failed", change=reword)


@th.django_unit_test("a reaped job put back in the queue after its expiry had started, so it still holds the next release")
def test_reaped_job_reset_after_its_expiry_holds(opts):
    import inspect
    from datetime import timedelta
    from types import SimpleNamespace

    from django.db import transaction
    from django.utils import timezone

    from mojo.apps.edge.services import platform_deploy
    from mojo.apps.jobs.job_engine import JobEngine
    from mojo.apps.jobs.rest import control

    api = [CANARY_ID, API_A, API_B, opts.me]
    engine = JobEngine(channels=[API_A], max_workers=1)
    try:
        halted, node_job = _reaped(opts, "failed")
        began = node_job.started_at
        type(node_job).objects.filter(pk=node_job.pk).update(
            expires_at=timezone.now() - timedelta(seconds=5))
        # The Jobs admin's bulk reset, without its permission wrapper.
        inspect.unwrap(control.on_reset_failed_jobs)(
            SimpleNamespace(DATA={"channel": API_A}))
        node_job.refresh_from_db()
        th.assert_eq((node_job.status, node_job.started_at, node_job.last_error),
                     ("pending", began, ""), "the reset keeps only the start time")

        retry, payload = _retried_with(opts, halted, api)
        fleet, incidents = SilentServerFleet(retry, api), _incident_sink()
        told_before = []

        def report():
            told_before.append(list(fleet.told))
            platform_deploy.evidence(halted.pk, API_A, "deploying")

        def engine_takes_it():
            # The server's engine picks the job up and finds it expired.
            told_before.append(list(fleet.told))
            engine.execute_job(API_A, node_job.pk)
            node_job.refresh_from_db()
            _age_finish(node_job)
            fleet.waited, fleet.settled_by = 0, report

        # The renewal that this fleet acts on can hold the attempt's row. Another
        # server's engine works beside it, on a connection of its own.
        fleet.settled_by = lambda: transaction.on_commit(engine_takes_it)
        _orchestrate_on(opts, opts.me, payload, fleet, incidents)
        th.assert_eq(node_job.status, "expired", "the engine did not run it again")
        th.assert_eq(told_before, [[], []], "nobody is told before the report")
        th.assert_eq(fleet.told, api, "then everyone is, once")
        th.assert_true(not incidents.called, f"got {incidents.call_args_list!r}")
    finally:
        engine.executor.shutdown(wait=True)
        engine.redis.delete(engine.keys.queue(API_A), engine.keys.processing(API_A))
        _clear_node_jobs(opts)


@th.django_unit_test("Admin Verify on the earlier release ends the wait once the lost server proves it runs that release")
def test_verify_on_the_earlier_release_ends_the_wait(opts):
    from mojo.apps.edge.services import platform_deploy

    api = [CANARY_ID, API_A, API_B, opts.me]
    try:
        halted, _job = _reaped(opts, "failed")
        retry, payload = _retried_with(opts, halted, api)
        fleet, incidents = SilentServerFleet(retry, api), _incident_sink()
        told_before = []

        def verify_with(sha):
            def answer(manager, runner, *args, **kwargs):
                if runner != API_A:
                    return None
                return {"status": "success", "result": {
                    "platform_sha": sha, "platform_deployment": str(halted.pk)}}

            told_before.append(list(fleet.told))
            with mock.patch("mojo.apps.jobs.manager.JobManager.execute_on_runner",
                            autospec=True, side_effect=answer):
                platform_deploy.verify(halted.pk)

        def still_updating():
            verify_with(SHA_B)
            fleet.waited, fleet.settled_by = 0, lambda: verify_with(SHA_A)

        fleet.settled_by = still_updating
        _orchestrate_on(opts, opts.me, payload, fleet, incidents)
        observed = platform_deploy.latest_evidence(halted.pk, API_A)
        th.assert_eq(observed.get("state"), "proven", f"got {observed!r}")
        th.assert_eq(told_before, [[], []],
                     "a server not yet on that release keeps the wait")
        th.assert_eq(fleet.told, api, "then everyone is told, once")
        halted.refresh_from_db()
        th.assert_eq(halted.status, "failed", "verify leaves the halted release alone")
        th.assert_true(not incidents.called, f"got {incidents.call_args_list!r}")
    finally:
        _clear_node_jobs(opts)


@th.django_unit_test("jobs that cannot take an API server out never hold a release back")
def test_unrelated_node_jobs_do_not_hold_a_release(opts):
    from datetime import timedelta

    from django.utils import timezone

    from mojo.apps.jobs.models import Job
    from mojo.apps.jobs.services.job_actions import JobActionsService

    visible = [CANARY_ID, API_B, opts.me]

    def with_payload(job, **extra):
        Job.objects.filter(pk=job.pk).update(payload=dict(job.payload, **extra))

    def other_node(halted, job):
        with_payload(job, api_cohort=False)

    def being_added(halted, job):
        with_payload(job, api_cohort=True, capacity_operation="op-1")

    def canceled_by_hand(halted, job):
        # The server is silent, so the Jobs admin closes the job at once.
        Job.objects.filter(pk=job.pk).update(runner_id=API_A)
        job.refresh_from_db()
        answer = JobActionsService.cancel_job(job)
        job.refresh_from_db()
        th.assert_eq((answer.get("status"), job.status), (True, "canceled"),
                     f"got {answer!r}")
        _age_finish(job)

    def never_started(halted, job):
        Job.objects.filter(pk=job.pk).update(
            status="expired", started_at=None,
            finished_at=timezone.now() - timedelta(seconds=60))

    def failed_by_its_own_engine(halted, job):
        _finish(job, ago=60)
        Job.objects.filter(pk=job.pk).update(status="failed")

    for settle in (other_node, being_added, canceled_by_hand, never_started,
                   failed_by_its_own_engine):
        try:
            halted, node_job = _halted_with_one_out(opts)
            settle(halted, node_job)
            retry, payload = _retried_with(opts, halted, visible)
            fleet, incidents = SilentServerFleet(retry, visible), _incident_sink()
            # Ends a wrong wait, so it fails below instead of lasting until the limit.
            fleet.settled_by = node_job.delete
            _orchestrate_on(opts, opts.me, payload, fleet, incidents)
            waits = [(item.get("detail") or {}).get("waiting_on")
                     for item in retry.transitions]
            th.assert_eq((fleet.told, [w for w in waits if w]), (visible, []),
                         f"{settle.__name__}: the release starts at once")
            th.assert_true(not incidents.called, f"got {incidents.call_args_list!r}")
        finally:
            _clear_node_jobs(opts)


@th.django_unit_test("a capacity job on a server the release will update still holds it")
def test_capacity_job_inside_the_roster_holds(opts):
    from mojo.apps.jobs.models import Job

    api = [CANARY_ID, API_A, API_B, opts.me]
    try:
        halted, node_job = _halted_with_one_out(opts)
        Job.objects.filter(pk=node_job.pk).update(
            payload=dict(node_job.payload, api_cohort=True, capacity_operation="op-1"))
        retry, payload = _retried_with(opts, halted, api)
        fleet, incidents = SilentServerFleet(retry, api, earlier=node_job), _incident_sink()
        _orchestrate_on(opts, opts.me, payload, fleet, incidents)
        th.assert_eq(fleet.restarting_at_publish, [(runner, []) for runner in api],
                     "it is waited for like any other")
    finally:
        _clear_node_jobs(opts)


@th.django_unit_test("a single-server fleet still updates itself, whatever its own earlier job says")
def test_single_server_is_not_held_by_its_own_job(opts):
    from mojo.apps.edge.services import deploy

    for own_job in (None, "running"):
        _clear_node_jobs(opts)
        try:
            halted = _arm(SHA_B, [opts.me], api_roster=[opts.me])
            deploy.clear_status(halted.pk)
            node_job = _node_job(opts.me, halted, age=605) if own_job else None
            row = _arm(SHA_A, [opts.me], api_roster=[opts.me])
            fleet, incidents = SilentServerFleet(row, [opts.me]), _incident_sink()
            fleet.settled_by = node_job.delete if node_job else None
            _orchestrate_on(opts, opts.me, {"deployment": str(row.pk)}, fleet, incidents)
            reasons = [(item.get("detail") or {}).get("reason")
                       for item in row.transitions]
            th.assert_eq((fleet.told, row.status, incidents.called),
                         ([opts.me], "canary", False), f"own job {own_job}")
            th.assert_true("waiting_for_earlier_restart" not in reasons,
                           f"own job {own_job}: it starts at once, got {reasons!r}")
        finally:
            _clear_node_jobs(opts)


# --- a late copy of the orchestrator job, and every way it can end ----------


def _direct_begin(row):
    """The other copy begins a release whose roster the late copy cannot use."""
    from mojo.apps.edge.services import platform_deploy

    platform_deploy.transition(
        row.pk, "canary", {"runner": CANARY_ID}, expected=["requested"])


def _leave_before_start(opts, case, other_began):
    """Run one job up to an exit before the canary. ``other_began`` decides whether
    another copy of it begins the release while this one is paused there.

    Returns what the job left behind, and what there was when it went on.
    """
    import contextlib

    from mojo.apps import jobs as jobs_module
    from mojo.apps.edge import asyncjobs
    from mojo.apps.edge.models import PlatformDeployment
    from mojo.apps.edge.services import deploy, platform_deploy

    class EngineDied(BaseException):
        """Ends the other copy just after it told its first server."""

    class DiesAfterTelling(WaitingFleet):
        def publish(self, *args, **kwargs):
            super().publish(*args, **kwargs)
            raise EngineDied()

    _clear_node_jobs(opts)
    api = [CANARY_ID, API_A, API_B, opts.me]
    waits = case.startswith("waiting")
    hands_over = case.startswith("hand-over")
    previous = _arm(SHA_B, api, api_roster=api)
    deploy.clear_status(previous.pk)
    earlier = None
    if waits or hands_over:
        earlier = _node_job(opts.me if hands_over else API_A, previous)
    roster = [] if case == "empty roster" else api
    row = _arm(SHA_A, roster, api_roster=[] if case == "no API server" else roster)
    incidents = mock.Mock(return_value=mock.Mock(pk=14868))
    winner, late = DiesAfterTelling(row, api), WaitingFleet(row, api)
    seen, pushed = {}, []

    def state():
        row.refresh_from_db()
        return (row.status, row.transitions, row.links, row.framework_version,
                deploy.get_status(), deploy.get_target(), incidents.call_count)

    def remaining():
        return [deploy.get_client().ttl(key)
                for key in (deploy.STATUS_KEY, deploy.TARGET_KEY)]

    def lose_keys(*keys):
        deploy.get_client().delete(*keys)

    def newer_lease():
        other = PlatformDeployment.objects.create(
            sha=SHA_B, source="test", request_key=str(uuid.uuid4()),
            frozen_roster=api, transitions=[])
        lose_keys(deploy.STATUS_KEY)
        deploy.arm_status(SHA_B, deployment_id=other.pk)

    def push():
        pushed.append(_push(SHA_B, api))

    def push_and_lose_the_lease():
        push()
        lose_keys(deploy.STATUS_KEY)

    def paused(event=None):
        """The other copy begins (or not), then ``event`` makes this one leave."""
        if seen:
            return
        seen["began"] = True
        if earlier is not None and other_began:
            _finish(earlier, ago=asyncjobs.ENGINE_RECYCLE_WINDOW + 1)
        if other_began and (not roster or case == "no API server"):
            _direct_begin(row)
        elif other_began:
            try:
                _orchestrate_on(
                    opts, CANARY_ID, {"deployment": str(row.pk)}, winner, incidents)
            except EngineDied:
                pass
        if event:
            event()
        # Little is left, so a renewal by the late copy shows.
        for key in (deploy.STATUS_KEY, deploy.TARGET_KEY):
            deploy.get_client().expire(key, 60)
        seen["state"], seen["remaining"] = state(), remaining()

    def at_call(number, name, event=None, module=deploy, after=False):
        """Pause at one call of a function: before it reads, or with its answer."""
        real, calls = getattr(module, name), []

        def wrapped(*args, **kwargs):
            calls.append(1)
            here = len(calls) == number
            if here and not after:
                paused(event)
            answer = real(*args, **kwargs)
            if here and after:
                paused(lambda: event(answer) if event else None)
            return answer
        return mock.patch.object(module, name, wrapped)

    def overdue(waiting):
        from datetime import timedelta
        for job, _unfinished in waiting:
            job.started_at -= timedelta(days=1)

    extra, patches = {}, contextlib.ExitStack()

    def resolves(answer):
        def resolve():
            paused()
            if isinstance(answer, Exception):
                raise answer
            return answer
        extra["resolve_framework_version"] = dict(side_effect=resolve)

    def hand_over_fails():
        real, published = jobs_module.publish, []

        def publish(*args, **kwargs):
            published.append(1)
            if len(published) > 1:
                return real(*args, **kwargs)
            paused()
            raise ConnectionError("down")
        patches.enter_context(mock.patch.object(jobs_module, "publish", publish))

    def touches():
        real, touched = late.touch, []

        def touch(*args, **kwargs):
            touched.append(1)
            if len(touched) == 2:
                hand_over_fails()
            return real(*args, **kwargs)
        late.touch = touch

    with patches:
        if case == "target moved":
            patches.enter_context(at_call(1, "get_target", push))
        elif case == "lease taken":
            patches.enter_context(at_call(1, "get_target", newer_lease))
        elif case == "lease expired":
            patches.enter_context(at_call(1, "get_target", lambda: lose_keys(
                deploy.TARGET_KEY, deploy.STATUS_KEY)))
        elif case in ("empty roster", "no API server"):
            patches.enter_context(at_call(1, "get_target"))
        elif case == "waiting, lease expired":
            patches.enter_context(at_call(
                2, "get_status", lambda: lose_keys(deploy.STATUS_KEY)))
        elif case == "waiting, lease expired behind a push":
            patches.enter_context(at_call(2, "get_status", push_and_lose_the_lease))
        elif case == "waiting, lease taken":
            patches.enter_context(at_call(2, "get_status", newer_lease))
        elif case == "waiting, target moved":
            patches.enter_context(at_call(2, "get_target", push))
        elif case == "waiting, restart unresolved":
            patches.enter_context(at_call(
                1, "_earlier_restarts", overdue, module=asyncjobs, after=True))
        elif case == "hand-over failed":
            touches()
        elif case == "first renewal":
            patches.enter_context(at_call(1, "get_status", after=True))
        elif case == "hand-over renewal":
            patches.enter_context(at_call(
                2, "_recycling", module=asyncjobs, after=True))
        elif case == "waiting renewal":
            patches.enter_context(at_call(
                1, "transition", module=platform_deploy, after=True))
        elif case == "framework pin unusable":
            resolves(deploy.FrameworkPinError("bad pin"))
        elif case == "framework lookup failed":
            resolves(TimeoutError("slow"))
        elif case == "another framework found":
            resolves("8.8.8")
        elif case == "about to begin":
            patches.enter_context(_at_transition(
                "runner", opts.me, lambda _row: paused()))
        else:
            raise AssertionError(case)
        calls = _orchestrate_on(
            opts, opts.me, {"deployment": str(row.pk)}, late, incidents, **extra)
        left, lifetimes = state(), remaining()
    th.assert_true("state" in seen, f"{case}: the job never came to that exit")
    return mock.Mock(
        left=left, before=seen["state"],
        renewed=any(now > was for now, was in zip(lifetimes, seen["remaining"])),
        late_told=late.told, migrated=winner.told,
        chained=[call["payload"]["deployment"] for call in _chained(calls)],
        pushed=[str(one.pk) for one in pushed], row=row)


# Where a job renews the lease and the target before the canary.
RENEWALS = ("first renewal", "hand-over renewal", "waiting renewal")

# How each exit ends an attempt that nobody else has begun: status, reason, incidents.
EXITS = {
    "target moved": ("superseded", "target_moved_before_start", 0),
    "lease taken": ("superseded", "target_moved_before_start", 0),
    "lease expired": ("failed", "lease_expired_before_start", 1),
    "empty roster": ("failed", "canary_not_proven", 1),
    "no API server": ("failed", "canary_not_proven", 1),
    "waiting, lease expired": ("failed", "lease_expired_before_start", 1),
    "waiting, lease expired behind a push": ("superseded", "target_moved_before_start", 0),
    "waiting, lease taken": ("superseded", "lease_superseded", 0),
    "waiting, target moved": ("superseded", "target_moved_before_start", 0),
    "waiting, restart unresolved": ("failed", "previous_restart_unresolved", 1),
    "hand-over failed": ("failed", "dispatch_failed", 1),
    "framework pin unusable": ("failed", "canary_not_proven", 1),
    "framework lookup failed": ("failed", "canary_not_proven", 1),
}


@th.django_unit_test("a late copy of an orchestrator job changes nothing about the release another copy began")
def test_late_copy_leaves_the_running_release_alone(opts):
    wrong = []
    try:
        for case in [*EXITS, *RENEWALS, "another framework found", "about to begin"]:
            try:
                end = _leave_before_start(opts, case, other_began=True)
            except Exception as err:
                wrong.append(f"{case}: raised {err!r}")
                continue
            if end.left != end.before:
                wrong.append(f"{case}: left {end.left!r}, was {end.before!r}")
            if end.renewed:
                wrong.append(f"{case}: it renewed the other copy's keys")
            if (end.late_told, end.chained) != ([], []):
                wrong.append(f"{case}: told {end.late_told!r}, chained {end.chained!r}")
            # The other copy ran on the first server, so it told the second one.
            began = ([], "") if case in ("empty roster", "no API server") else (
                [API_A], FRAMEWORK)
            if (end.migrated, end.left[3] or "", end.left[0]) != (*began, "canary"):
                wrong.append(f"{case}: one migrate command, got {end.migrated!r}, "
                             f"framework {end.left[3]!r}, {end.left[0]!r}")
    finally:
        _clear_node_jobs(opts)
    th.assert_eq(wrong, [], "the row, lease, target, incidents and framework stay")


@th.django_unit_test("a renewal before the canary holds the attempt's row, so nobody can begin it in between")
def test_early_renewals_hold_the_row(opts):
    import threading

    from django.db import DatabaseError, connection, transaction
    from mojo.apps.edge.models import PlatformDeployment
    from mojo.apps.edge.services import deploy

    def is_locked(row):
        found = []

        def look():
            try:
                with transaction.atomic():
                    PlatformDeployment.objects.select_for_update(nowait=True).get(pk=row.pk)
                found.append(False)
            except DatabaseError:
                found.append(True)
            finally:
                connection.close()
        thread = threading.Thread(target=look)
        thread.start()
        thread.join(10)
        return found[0]

    _clear_node_jobs(opts)
    try:
        api = [CANARY_ID, API_A, opts.me]
        for label, mine in (("waiting", False), ("handing over", True)):
            previous = _arm(SHA_B, api, api_roster=api)
            deploy.clear_status(previous.pk)
            _node_job(opts.me if mine else API_A, previous)
            row = _arm(SHA_A, api, api_roster=api)
            late, held = WaitingFleet(row, api), []
            real = late.touch

            def touch(*args, **kwargs):
                held.append(is_locked(row))
                if len(held) == 2 and not mine:
                    # Enough: the wait ends here.
                    PlatformDeployment.objects.filter(pk=row.pk).update(status="canary")
                return real(*args, **kwargs)
            late.touch = touch
            _orchestrate_on(opts, opts.me, {"deployment": str(row.pk)}, late,
                            mock.Mock(return_value=mock.Mock(pk=1868)))
            th.assert_eq(held, [True, True], f"{label}: locked at each renewal")
            _clear_node_jobs(opts)
            deploy.get_client().delete(deploy.STATUS_KEY, deploy.TARGET_KEY)
    finally:
        _clear_node_jobs(opts)


@th.django_unit_test("every exit before the canary still ends an attempt that nobody else has begun")
def test_single_job_still_ends_its_attempt(opts):
    from mojo.apps.edge.services import deploy

    try:
        for case, (status, reason, incidents) in EXITS.items():
            end = _leave_before_start(opts, case, other_began=False)
            reasons = [(item.get("detail") or {}).get("reason")
                       for item in end.left[1]]
            th.assert_eq((end.left[0], end.left[6], end.late_told),
                         (status, incidents, []), f"{case}: got {end.left!r}")
            th.assert_in(reason, reasons, f"{case}")
            th.assert_eq(bool(end.left[2].get("incident_events")), bool(incidents),
                         f"{case}: the incident is linked")
            th.assert_eq(end.chained, end.pushed, f"{case}: a newer push starts")
            lease = (deploy.get_status() or {}).get("deployment")
            th.assert_true(lease != str(end.row.pk), f"{case}: its lease is released")
    finally:
        _clear_node_jobs(opts)
