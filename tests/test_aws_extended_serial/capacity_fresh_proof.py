"""An added node is proven by the deploy job published for THIS add (#9334).

A clone's disk is an image of a fleet member, so before its own deploy has run
it already answers ``local_node_proof`` with the fleet's deployment and sha.
Every fake node here gives that matching answer: what decides the outcome is
the deploy job's own database row, which no disk image can carry.

The add also outlives its database connection: a session dropped while the
clone boots or deploys is reopened, and proves nothing by itself (#15868).

Serial: these patch ``get_manager``, ``_publish_deploy_node`` and the
``mojo.helpers.aws`` modules, which every other test shares.
"""

import uuid
from contextlib import ExitStack
from types import SimpleNamespace
from unittest import mock

from testit import helpers as th


ACTOR = "capacity-fresh-proof-test"
SHA = "e" * 40
FRAMEWORK = "1.13.0"
SOURCE = "i-0a1b2c3d4e5f60011"
CLONE = "i-0a1b2c3d4e5f60044"
CLONE_RUNNER = "mojo-api-a-0a1b2c3d4e5f60044-engine"
OTHER_RUNNER = "edge-a-engine"
GROUP_ARN = ("arn:aws:elasticloadbalancing:us-east-1:123456789012:"
             "targetgroup/mojo-api/abcdef0123456789")


@th.django_unit_setup()
def setup_fresh_proof(opts):
    from mojo.apps.edge.models import PlatformDeployment
    from mojo.apps.jobs.models import Job

    PlatformDeployment.objects.filter(actor=ACTOR).delete()
    Job.objects.filter(channel=CLONE_RUNNER).delete()


def _converged_row():
    """The fleet's last converged deployment. The clone is not in its roster."""
    from mojo.apps.edge.models import PlatformDeployment
    from mojo.apps.edge.services import platform_deploy

    with mock.patch.object(platform_deploy, "edge_roster",
                           return_value=[OTHER_RUNNER]):
        row, _ = platform_deploy.create(SHA, actor=ACTOR, source="test")
    platform_deploy.transition(
        row.pk, PlatformDeployment.STATUS_CONVERGED, framework=FRAMEWORK)
    return platform_deploy.get(row.pk)


def _operation(phase, runner=CLONE_RUNNER):
    from mojo.apps.aws.services import capacity

    record = capacity._new_operation(
        capacity.ACTION_ADD_NODE, SOURCE, None, "testit_fresh_proof",
        {"runner_id": runner, "instance_id": CLONE})
    record["phase"] = phase
    capacity._persist(record)
    return record


def _drop_connection():
    """End this thread's database session from a second one, as a failover would."""
    from django.db import connection

    connection.ensure_connection()
    pid = connection.connection.info.backend_pid
    other = connection.copy()
    try:
        with other.cursor() as cursor:
            # The timeout (ms) waits for the exit. Without one, true only means
            # the signal was sent.
            cursor.execute("SELECT pg_terminate_backend(%s, 5000)", [pid])
            ended = cursor.fetchone()[0]
    finally:
        other.close()
    assert ended is True, f"database session {pid} did not end within 5 seconds"


def _add(job_status, job_runner=CLONE_RUNNER, job_operation=None,
         proofs=None, wait=0.2, drop_in=None):
    """Run one whole add whose deploy job ended up as described.

    ``drop_in`` names the phase whose first wait loses the database connection.

    Returns ``(record, registered, polls, job_id)``: the operation record, the
    number of balancer registrations, how often the ladder slept, and the id
    of the deploy job's row.
    """
    from mojo.apps.aws.services import capacity
    from mojo.apps.edge.services import deploy
    from mojo.apps.jobs.models import Job
    from mojo.helpers.aws import ec2 as ec2_helper
    from mojo.helpers.aws import elbv2 as elbv2_helper
    from django.db import connection

    row = _converged_row()
    record = {
        "schema_version": 1, "id": str(uuid.uuid4()),
        "action": capacity.ACTION_ADD_NODE, "resource": SOURCE, "actor": None,
        "started": "", "state": "running", "phase": "capturing",
        "phases": list(capacity.PHASES[capacity.ACTION_ADD_NODE]),
        "message": "requested", "error_code": None, "warnings": [],
        "detail": {"source_instance": SOURCE, "source_name": "mojo-api-a",
                   "target_groups": [{"arn": GROUP_ARN, "name": "mojo-api",
                                      "port": 443}]},
        "claim": "test-claim",
    }
    source = {"instance_id": SOURCE, "name": "mojo-api-a", "state": "running",
              "subnet_id": "subnet-0aaa"}
    job_id = uuid.uuid4().hex

    def publish(runner_id, sha, framework, migrate, deployment_id,
                capacity_operation=None, **kwargs):
        Job.objects.create(
            id=job_id, channel=runner_id, func=deploy.DEPLOY_NODE_JOB,
            status=job_status, runner_id=job_runner,
            payload={"sha": sha, "deployment": str(deployment_id),
                     "runner": runner_id,
                     "capacity_operation": job_operation or capacity_operation})
        return job_id

    # What the image already says about itself, whatever the job did.
    inherited = {"status": "success", "result": {
        "platform_deployment": str(row.pk), "platform_sha": SHA,
        "node_id": CLONE}}
    manager = mock.Mock()
    manager.execute_on_runner.side_effect = (
        proofs(inherited) if proofs else lambda *a, **k: inherited)

    with ExitStack() as stack:
        for patch in (
                mock.patch.object(capacity, "_write_operation",
                                  side_effect=lambda r: r),
                mock.patch.object(capacity, "_persist",
                                  side_effect=lambda r, **kw: r),
                mock.patch.object(capacity, "invalidate"),
                mock.patch.object(capacity, "_release"),
                mock.patch.object(capacity, "_await_runner", return_value=True),
                mock.patch.object(capacity, "_await_healthy", return_value=True),
                mock.patch.object(capacity, "_egress_enabled", return_value=False),
                mock.patch.object(capacity, "_extend_topology"),
                mock.patch.object(capacity, "_converge_pools"),
                mock.patch.object(capacity, "PROOF_MARGIN", wait),
                mock.patch.object(deploy, "canary_timeout", return_value=0),
                mock.patch.object(
                    ec2_helper, "instance_facts",
                    side_effect=lambda value, **kw: dict(source, instance_id=value)),
                mock.patch.object(ec2_helper, "find_reusable_image",
                                  return_value={"image_id": "ami-0new",
                                                "age_days": 2}),
                mock.patch.object(ec2_helper, "launch_clone", return_value=CLONE),
                mock.patch("mojo.apps.edge.asyncjobs._publish_deploy_node",
                           side_effect=publish),
                mock.patch("mojo.apps.jobs.manager.get_manager",
                           return_value=manager)):
            stack.enter_context(patch)
        dropped = []

        def sleep(*args):
            if record["phase"] == drop_in and not dropped:
                dropped.append(drop_in)
                _drop_connection()

        slept = stack.enter_context(
            mock.patch.object(capacity, "_sleep", side_effect=sleep))
        registered = stack.enter_context(
            mock.patch.object(elbv2_helper, "register_target"))
        try:
            capacity._run_add_node(record)
        finally:
            if drop_in:
                # No later test may inherit the dead connection.
                connection.close()
    assert not drop_in or dropped, f"the connection was never dropped in {drop_in}"
    return record, registered.call_count, slept.call_count, job_id


def _assert_refused(record, registered, why):
    assert registered == 0, f"{why}: the clone was registered behind the balancer"
    assert record["state"] == "failed" and record["error_code"] == "proof_timeout", \
        f"{why}: the add did not fail as proof_timeout: {record}"


@th.django_unit_test("the identity a clone inherited proves nothing while its deploy is unfinished")
def test_inherited_identity_is_not_proof(opts):
    for status in ("pending", "running"):
        record, registered, _, _ = _add(status)
        _assert_refused(record, registered, f"deploy job still {status}")


@th.django_unit_test("a clone whose own deploy job completed is registered")
def test_completed_deploy_is_proof(opts):
    record, registered, _, _ = _add("completed")
    assert record["state"] == "done", f"a proven clone did not finish: {record}"
    assert registered == 1, f"a proven clone was registered {registered} times"


@th.django_unit_test("a deploy job completed by another runner does not prove the clone")
def test_other_runner_is_not_proof(opts):
    record, registered, _, _ = _add("completed", job_runner=OTHER_RUNNER)
    _assert_refused(record, registered, "deploy job completed elsewhere")


@th.django_unit_test("a deploy job from another add does not prove this one")
def test_other_operation_is_not_proof(opts):
    record, registered, _, _ = _add("completed", job_operation=str(uuid.uuid4()))
    _assert_refused(record, registered, "deploy job of another operation")


@th.django_unit_test("a deploy job that ended without completing fails the add at once")
def test_ended_deploy_fails_fast(opts):
    for status in ("failed", "expired", "canceled"):
        # A minute to wait, so returning after a few polls is not the deadline.
        record, registered, polls, job_id = _add(status, wait=60)
        _assert_refused(record, registered, f"deploy job {status}")
        assert polls <= 3, f"deploy job {status}: the add kept waiting ({polls} polls)"
        assert record["detail"].get("failure") == {"deploy_job": status}, \
            f"the record does not say the deploy job was {status}: {record['detail']}"
        assert record["detail"].get("deploy_job") == job_id, \
            f"the record does not name the deploy job: {record['detail']}"


@th.django_unit_test("the clone's deploy is admitted while the add is proving")
def test_admitted_while_proving(opts):
    from mojo.apps.edge.services import acme_hub_deploy

    row = _converged_row()
    for phase in ("converging", "proving"):
        admitted = acme_hub_deploy.check_dispatch(
            row.pk, SHA, FRAMEWORK, CLONE_RUNNER, False, True,
            capacity_operation=_operation(phase)["id"])
        assert admitted.pk == row.pk, f"phase {phase} admitted another deployment"


@th.django_unit_test("no other phase and no other runner is admitted")
def test_admission_stays_narrow(opts):
    from mojo.apps.edge.services import acme_hub_deploy

    row = _converged_row()
    for phase, runner in (("booting", CLONE_RUNNER), ("registering", CLONE_RUNNER),
                          ("proving", OTHER_RUNNER)):
        try:
            acme_hub_deploy.check_dispatch(
                row.pk, SHA, FRAMEWORK, runner, False, True,
                capacity_operation=_operation(phase)["id"])
        except Exception as error:
            assert "capacity_admission_unavailable" in str(error), \
                f"phase {phase}, runner {runner}: refused for another reason: {error!r}"
        else:
            raise AssertionError(f"phase {phase}, runner {runner} was admitted")


def _deploy_node(row, capacity_operation=None):
    """Run the node half as the clone, with an update script that succeeds."""
    from mojo.apps.edge import asyncjobs
    from mojo.apps.edge.services import deploy

    job = SimpleNamespace(
        id=uuid.uuid4().hex, runner_id=CLONE_RUNNER, channel=CLONE_RUNNER,
        payload={"sha": SHA, "framework": FRAMEWORK, "migrate": False,
                 "deployment": str(row.pk), "runner": CLONE_RUNNER,
                 "api_cohort": True, "capacity_operation": capacity_operation})
    done = SimpleNamespace(returncode=0, stdout="", stderr="")
    with mock.patch.object(deploy, "local_node_type", return_value="api"), \
            mock.patch.object(deploy, "deploy_script_argv",
                              return_value=["/bin/echo"]), \
            mock.patch.object(deploy, "_run", return_value=done) as ran, \
            mock.patch.object(asyncjobs, "_recycle_engine_after_return") as recycled:
        return asyncjobs.deploy_node(job), ran.call_count, recycled.call_count


@th.django_unit_test("the clone's deploy completes though the closed roster never named it")
def test_capacity_deploy_completes_outside_the_roster(opts):
    row = _converged_row()
    for phase in ("converging", "proving"):
        result, ran, recycled = _deploy_node(row, _operation(phase)["id"])
        assert result == f"completed:{SHA}", f"phase {phase}: deploy returned {result!r}"
        assert ran == 1, f"phase {phase}: the update script ran {ran} times"
        assert recycled == 1, f"phase {phase}: the job engine was not restarted"
    row.refresh_from_db()
    assert row.frozen_roster == [OTHER_RUNNER], \
        f"the add changed a closed deployment's roster: {row.frozen_roster}"


@th.django_unit_test("a fleet deploy still refuses a runner outside its roster")
def test_fleet_deploy_keeps_the_roster_check(opts):
    from mojo.apps.edge.services import acme_hub_deploy

    row = _converged_row()
    # Past admission, which refuses this runner first: the check under test is
    # the one after the script.
    with mock.patch.object(acme_hub_deploy, "before_spawn"):
        try:
            _deploy_node(row)
        except RuntimeError as error:
            assert "not in the deployment roster" in str(error), \
                f"refused for another reason: {error!r}"
        else:
            raise AssertionError("a fleet deploy completed outside its roster")


@th.django_unit_test("a proof call lost to the engine restart is asked again")
def test_proof_survives_the_engine_restart(opts):
    def proofs(inherited):
        return [ConnectionError("engine restarting"), inherited]

    record, registered, _, _ = _add("completed", proofs=proofs, wait=60)
    assert record["state"] == "done", f"one lost proof call failed the add: {record}"
    assert registered == 1, f"the clone was registered {registered} times"


@th.django_unit_test("a connection dropped while the clone deploys does not refuse a good clone")
def test_dropped_while_proving(opts):
    record, registered, _, _ = _add("completed", drop_in="proving", wait=2)
    assert record["state"] == "done", \
        f"a proven clone was refused after a dropped connection: {record}"
    assert registered == 1, f"the clone was registered {registered} times"


@th.django_unit_test("a dropped connection never lets an unproven clone in")
def test_dropped_is_not_proof(opts):
    for why, job in (
            ("deploy job still running", {"job_status": "running"}),
            ("deploy job completed elsewhere",
             {"job_status": "completed", "job_runner": OTHER_RUNNER}),
            ("deploy job of another operation",
             {"job_status": "completed", "job_operation": str(uuid.uuid4())})):
        record, registered, _, _ = _add(drop_in="proving", wait=1, **job)
        _assert_refused(record, registered, f"dropped connection, {why}")


@th.django_unit_test("a failed deploy still ends the add at once after a dropped connection")
def test_dropped_then_failed_deploy(opts):
    record, registered, polls, _ = _add("failed", drop_in="proving", wait=2)
    _assert_refused(record, registered, "dropped connection, deploy job failed")
    assert record["detail"].get("failure") == {"deploy_job": "failed"}, \
        f"the record does not say the deploy job failed: {record['detail']}"
    assert polls <= 5, f"the add kept waiting for a failed deploy ({polls} polls)"


@th.django_unit_test("a connection dropped while the clone boots does not fail the add")
def test_dropped_while_booting(opts):
    record, registered, _, _ = _add("completed", drop_in="launching", wait=2)
    assert record["state"] == "done", \
        f"a good clone was refused after a dropped connection: {record}"
    assert registered == 1, f"the clone was registered {registered} times"


@th.django_unit_test("failed reads of the deploy job are logged once, without the error's text")
def test_failed_reads_are_logged_once(opts):
    from django.db import OperationalError
    from mojo.apps.aws.services import capacity
    from mojo.apps.jobs.models import Job

    read, failures = Job.objects.filter, []

    def flaky(*args, **kwargs):
        if len(failures) < 3:
            failures.append(True)
            raise OperationalError("could not connect to db.internal.example")
        return read(*args, **kwargs)

    with mock.patch.object(Job.objects, "filter", side_effect=flaky), \
            mock.patch.object(capacity.logger, "warning") as warned:
        record, registered, _, job_id = _add("completed", wait=60)
    assert record["state"] == "done" and registered == 1, \
        f"three failed reads refused a good clone: {record}"
    assert len(failures) == 3, f"the read failed {len(failures)} times, not 3"
    lines = [call.args[0] % call.args[1:] for call in warned.call_args_list]
    assert len(lines) == 1, f"expected one warning, got {len(lines)}: {lines}"
    assert job_id in lines[0] and "OperationalError" in lines[0], \
        f"the warning does not name the job and the error: {lines[0]}"
    assert "db.internal" not in lines[0], \
        f"the warning carries the error's text: {lines[0]}"
