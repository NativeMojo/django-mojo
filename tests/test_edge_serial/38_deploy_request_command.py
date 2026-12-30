"""
The operator deploy trigger that needs no HTTP: ``manage.py deploy_request``.

Runs the command the way a shell does (``run_from_argv``), because its exit code
is part of the contract. Coordination is the checkout's REAL Redis; only the
orchestrate publish is captured, so no test here starts a deploy.
"""
import io
import json
import uuid
from unittest import mock

from testit import helpers as th
from tests.test_edge._helpers import declare_edge_runner

SHA_A = "a" * 40
SHA_B = "b" * 40


@th.django_unit_setup()
def setup_deploy_request(opts):
    _reset()


def _reset():
    from mojo.apps.edge.models import PlatformDeployment
    from mojo.apps.edge.services import deploy

    deploy.get_client().delete(deploy.TARGET_KEY, deploy.STATUS_KEY)
    PlatformDeployment.objects.all().delete()
    declare_edge_runner()


def _run(*args, publish_error=None):
    """Run the command. Returns (exit code, printed JSON or None, publishes)."""
    from mojo.apps.edge.management.commands import deploy_request
    from mojo.apps.edge.services import deploy

    out, code = io.StringIO(), 0
    with th.capture_publishes(
            lambda call: call["func"] == deploy.DEPLOY_ORCHESTRATE_JOB,
            side_effect=publish_error) as calls:
        try:
            deploy_request.Command(stdout=out, stderr=io.StringIO()).run_from_argv(
                ["manage.py", "deploy_request", *args])
        except SystemExit as err:
            code = err.code or 0
    text = out.getvalue().strip()
    return code, json.loads(text) if text else None, calls


def _rows():
    from mojo.apps.edge.models import PlatformDeployment

    return PlatformDeployment.objects.order_by("created")


@th.django_unit_test("deploy_request --sha starts one deploy and prints its deployment UUID")
def test_starts_a_deploy(opts):
    _reset()
    code, said, calls = _run("--sha", SHA_A.upper())
    th.assert_eq(code, 0, f"a started deploy exits 0, got {code} {said!r}")
    row = _rows().get()
    th.assert_eq((said["result"], said["deployment"], said["sha"]),
                 ("started", str(row.pk), SHA_A), f"got {said!r}")
    th.assert_eq((row.sha, row.source, row.status),
                 (SHA_A, "operator_cli", "requested"), "the durable row")
    th.assert_true(row.actor.startswith("cli:") and len(row.actor) > 4,
                   f"the row names the shell account, got {row.actor!r}")
    th.assert_eq([call["payload"]["deployment"] for call in calls], [str(row.pk)],
                 "exactly one orchestrator is published, for this row")


@th.django_unit_test("deploy_request during a deploy records the newest commit and still exits 0")
def test_records_onto_a_running_deploy(opts):
    from mojo.apps.edge.services import deploy

    _reset()
    _run("--sha", SHA_A)
    code, said, calls = _run("--sha", SHA_B)
    th.assert_eq((code, said["result"], calls), (0, "recorded", []), f"got {said!r}")
    th.assert_eq(deploy.get_target()["deployment"], said["deployment"],
                 "the newest commit is what runs next")


@th.django_unit_test("deploy_request with the same --idempotency-key replays one attempt")
def test_replays_one_attempt(opts):
    _reset()
    _code, first, _calls = _run("--sha", SHA_A, "--idempotency-key", "ssm-1")
    code, again, calls = _run("--sha", SHA_A, "--idempotency-key", "ssm-1")
    th.assert_eq((code, again["result"], again["deployment"]),
                 (0, "replayed", first["deployment"]), f"got {again!r}")
    th.assert_eq((calls, _rows().count()), ([], 1), "nothing new is started")

    code, _said, _calls = _run("--sha", SHA_A)
    th.assert_eq((code, _rows().count()), (0, 2),
                 "without a key every call is a new attempt")


@th.django_unit_test("deploy_request refuses a key already used for another commit")
def test_key_belongs_to_one_commit(opts):
    _reset()
    _run("--sha", SHA_A, "--idempotency-key", "ssm-1")
    code, said, calls = _run("--sha", SHA_B, "--idempotency-key", "ssm-1")
    th.assert_eq((code, said, calls), (2, None, []),
                 "reporting the other commit's deploy as this one would mislead")
    th.assert_eq([row.sha for row in _rows()], [SHA_A], "no row is added")


@th.django_unit_test("deploy_request exits 3 when a deploy cannot be coordinated, and names the durable row")
def test_exit_3_when_coordination_is_down(opts):
    from mojo.apps.edge.services import deploy, platform_deploy

    down = ConnectionError("redis://:secret@10.0.0.1 refused")
    cases = {
        "coordination_unavailable": (
            mock.patch.object(deploy, "set_target", side_effect=down), None),
        "roster_unavailable": (
            mock.patch.object(platform_deploy, "edge_roster", side_effect=down), None),
        "orchestrator_publish_failed": (
            mock.patch.object(deploy, "logger"), down),
    }
    for reason, (fault, publish_error) in cases.items():
        _reset()
        key = str(uuid.uuid4())
        with fault:
            code, said, _calls = _run(
                "--sha", SHA_A, "--idempotency-key", key, publish_error=publish_error)
        row = _rows().get()
        th.assert_eq((code, said["result"], said["deployment"], said["reason"]),
                     (3, "unavailable", str(row.pk), reason), f"{reason}: {said!r}")
        th.assert_eq(row.status, "failed", f"{reason}: the attempt is on record")
        th.assert_true("secret" not in json.dumps(said),
                       f"{reason}: the provider's error text is not printed")

        code, said, calls = _run("--sha", SHA_A, "--idempotency-key", key)
        th.assert_eq((code, said["result"], said["deployment"], calls),
                     (3, "unavailable", str(row.pk), []),
                     f"{reason}: replaying a dead attempt is not a success")


@th.django_unit_test("deploy_request exits 3 when the row cannot be started and is left for the sweep")
def test_exit_3_when_the_journal_is_down(opts):
    from mojo.apps.edge.services import deploy

    _reset()
    with mock.patch.object(
            deploy, "publish_orchestrator",
            side_effect=deploy.DeploymentCoordinationError("journal")):
        code, said, _calls = _run("--sha", SHA_A)
    row = _rows().get()
    th.assert_eq((code, said["result"], said["deployment"], said["status"]),
                 (3, "unavailable", str(row.pk), "requested"), f"got {said!r}")


@th.django_unit_test("deploy_request exits 2 on a call it cannot act on, and changes nothing")
def test_exit_2_on_usage(opts):
    _reset()
    for args in ((), ("--sha", "main"), ("--sha", "abc12"), ("--sha", ""),
                 ("--sha", SHA_A, "--status"),
                 ("--status", "--idempotency-key", "k")):
        with mock.patch("sys.stderr", io.StringIO()):
            code, said, calls = _run(*args)
        th.assert_eq((code, said, calls), (2, None, []), f"{args!r}")
    th.assert_eq(_rows().count(), 0, "no attempt is recorded")


@th.django_unit_test("deploy_request --status reports what is running without starting anything")
def test_status_reads_only(opts):
    from mojo.apps.edge.services import deploy, platform_deploy

    _reset()
    code, said, _calls = _run("--status")
    th.assert_eq((code, said["target"], said["lease"], said["active"],
                  said["latest"], said["converged"]),
                 (0, None, None, [], None, None), f"nothing yet, got {said!r}")

    _code, old, _calls = _run("--sha", SHA_A)
    platform_deploy.transition(old["deployment"], "converged")
    deploy.clear_status(old["deployment"])
    _code, new, _calls = _run("--sha", SHA_B)
    before = _rows().count()
    code, said, calls = _run("--status")
    th.assert_eq((code, calls, _rows().count()), (0, [], before), "it only reads")
    th.assert_eq((said["branch"], said["target"]["deployment"],
                  said["lease"]["deployment"]),
                 ("main", new["deployment"], new["deployment"]), f"got {said!r}")
    th.assert_eq([item["deployment"] for item in said["active"]], [new["deployment"]],
                 "a running deploy is what an operator must see first")
    th.assert_eq((said["latest"]["sha"], said["latest"]["source"],
                  said["converged"]["sha"]), (SHA_B, "operator_cli", SHA_A), f"got {said!r}")


@th.django_unit_test("deploy_request --status still reads the durable rows while Redis is down")
def test_status_without_redis(opts):
    from mojo.apps.edge.services import deploy

    _reset()
    with mock.patch.object(deploy, "set_target", side_effect=OSError("down")):
        _run("--sha", SHA_A)
    with mock.patch.object(deploy, "get_client", side_effect=OSError("down")):
        code, said, _calls = _run("--status")
    th.assert_eq((code, said["coordination"], said["target"]),
                 (0, "unavailable", None), f"got {said!r}")
    th.assert_eq((said["latest"]["status"], said["latest"]["reason"]),
                 ("failed", "coordination_unavailable"), f"got {said!r}")
