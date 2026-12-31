"""
Recovering a push that the webhook lost, through the five-minute sweep.

Every test drives ``cronjobs.reconcile_platform_deployments``, the function the
scheduler runs. Redis, the rows and the GitHub App installation are real; only
GitHub's HTTP answer, the orchestrate publish and the incident sink are replaced.
Time passes by moving stored times back, never by patching a clock.
"""
import contextlib
import json
import uuid
from datetime import timedelta
from unittest import mock

from objict import objict

from testit import helpers as th
from tests.test_edge._helpers import declare_edge_runner

SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_C = "c1" * 20
STATE_KEY = "edge:deploy:head"
INSTALL = 991868
SECRET_BODY = "ghs_should_never_be_kept"
SETTINGS = (
    "EDGE_DEPLOY_HEAD_CHECK", "EDGE_DEPLOY_REPOSITORY", "EDGE_DEPLOY_HEAD_SOURCE",
    "EDGE_DEPLOY_HEAD_RETRIES", "EDGE_DEPLOY_LAG_SLA", "EDGE_DEPLOY_BRANCH",
    "GITHUB_REPO", "GITHUB_WEBHOOK_SECRET", "EDGE_DEPLOY_STATUS_TTL",
    "EDGE_DEPLOY_CANARY_TIMEOUT")


@th.django_unit_setup()
def setup_head(opts):
    _reset()


def _reset():
    from django.utils import timezone
    from mojo.apps.edge.models import PlatformDeployment
    from mojo.apps.edge.services import deploy
    from mojo.apps.github.models import GitHubInstall

    deploy.get_client().delete(deploy.TARGET_KEY, deploy.STATUS_KEY, STATE_KEY)
    PlatformDeployment.objects.all().delete()
    GitHubInstall.objects.filter(group__isnull=True).delete()
    install = GitHubInstall.objects.create(installation_id=INSTALL, account_name="acme")
    install.set_secret("token", "ghs_test")
    install.token_expires_at = timezone.now() + timedelta(hours=8)
    install.save()
    declare_edge_runner()


@contextlib.contextmanager
def _configured(**overrides):
    """Static settings for one test, all others in SETTINGS removed.

    A webhook secret is configured unless the test says ``None``.
    """
    from django.conf import settings as dj_settings

    missing = object()
    saved = {name: getattr(dj_settings, name, missing) for name in SETTINGS}
    values = {"EDGE_DEPLOY_REPOSITORY": "acme/api",
              "GITHUB_WEBHOOK_SECRET": "configured", **overrides}
    try:
        for name in SETTINGS:
            if name in values:
                setattr(dj_settings, name, values[name])
            elif saved[name] is not missing:
                delattr(dj_settings, name)
        yield
    finally:
        for name, value in saved.items():
            if value is not missing:
                setattr(dj_settings, name, value)
            elif hasattr(dj_settings, name):
                delattr(dj_settings, name)


class GitHub:
    """GitHub's answer to "what is the head", and every question asked."""

    def __init__(self, sha=SHA_A, status=200, headers=None, body=None, before=None):
        self.sha, self.status, self.headers = sha, status, headers or {}
        self.body, self.before, self.calls = body, before, []

    def get(self, url, **kwargs):
        self.calls.append(objict(url=url, **kwargs))
        if self.before:
            self.before()
        if isinstance(self.status, Exception):
            raise self.status
        body = self.body
        if body is None:
            body = {"ref": "refs/heads/main",
                    "object": {"type": "commit", "sha": self.sha}}

        def as_json():
            if isinstance(body, str):
                raise ValueError(body)
            return body
        return mock.Mock(status_code=self.status, headers=self.headers,
                         text=SECRET_BODY, json=as_json)


@contextlib.contextmanager
def _world(github, publish_error=None, on_publish=None):
    """``on_publish`` runs once a job is queued, before ``publish_error`` is raised."""
    from mojo.apps.edge.services import deploy

    def orchestrates(call):
        ours = call["func"] == deploy.DEPLOY_ORCHESTRATE_JOB
        if ours and on_publish:
            on_publish(call["payload"]["deployment"])
        return ours

    reports = mock.Mock(side_effect=lambda *a, **k: mock.Mock(pk=len(reports.mock_calls)))
    with mock.patch("requests.get", github.get), \
            mock.patch("mojo.apps.incident.reporter.report_event", reports), \
            th.capture_publishes(
                orchestrates, side_effect=publish_error) as calls:
        yield objict(publishes=calls, reports=reports)


def _sweep(github=None, publish_error=None):
    from mojo.apps.edge import cronjobs

    declare_edge_runner()
    github = github or GitHub()
    with _world(github, publish_error) as world:
        world.said = cronjobs.reconcile_platform_deployments()
    return world


@contextlib.contextmanager
def _during(module, name, action, error=None):
    """Run ``action`` when ``module.name`` is next called, before it answers."""
    original, pending = getattr(module, name), [action]

    def interrupted(*args, **kwargs):
        if pending:
            pending.pop()()
            if error:
                raise error
        return original(*args, **kwargs)
    with mock.patch.object(module, name, interrupted):
        yield


def _push(sha, delivery):
    """GitHub's webhook delivers ``sha``."""
    from mojo.apps.edge.services import deploy

    return deploy.request_deploy(
        sha, source="github", source_delivery=delivery, return_deployment=True)


def _rows():
    from mojo.apps.edge.models import PlatformDeployment

    return list(PlatformDeployment.objects.order_by("created"))


def _row(sha, status, age=0, **kwargs):
    """One attempt that was made ``age`` minutes ago and has ended."""
    from django.utils import timezone
    from mojo.apps.edge.models import PlatformDeployment

    at = timezone.now() - timedelta(minutes=age)
    row = PlatformDeployment.objects.create(
        sha=sha, status=status, source=kwargs.pop("source", "github"),
        request_key=kwargs.pop("request_key", str(uuid.uuid4())),
        frozen_roster=[], finished=at, **kwargs)
    PlatformDeployment.objects.filter(pk=row.pk).update(created=at, modified=at)
    row.refresh_from_db()
    return row


def _failed(sha, reason, age=0, **kwargs):
    return _row(sha, "failed", age, transitions=[
        {"status": "requested", "detail": {}},
        {"status": "failed", "detail": {"reason": reason}}], **kwargs)


def _state():
    from mojo.apps.edge.services import deploy

    return json.loads(deploy.get_client().get(STATE_KEY) or "{}")


def _pass_time(**delta):
    """Let time pass: every stored time and row moves back."""
    from datetime import datetime
    from mojo.apps.edge.models import PlatformDeployment
    from mojo.apps.edge.services import deploy

    moved = timedelta(**delta)
    state = _state()
    for name, value in state.items():
        if name.endswith(("_at", "_seen", "_since", "_until")) and value:
            state[name] = (datetime.fromisoformat(value) - moved).isoformat()
    if state:
        deploy.get_client().set(STATE_KEY, json.dumps(state))
    target = deploy.get_target()
    if target and target.get("order"):
        target["order"] -= moved // timedelta(microseconds=1)
        deploy.get_client().set(deploy.TARGET_KEY, json.dumps(target), keepttl=True)
    for row in PlatformDeployment.objects.all():
        transitions = [
            dict(item, at=(datetime.fromisoformat(item["at"]) - moved).isoformat())
            if item.get("at") else item for item in row.transitions or []]
        PlatformDeployment.objects.filter(pk=row.pk).update(
            transitions=transitions,
            created=row.created - moved, modified=row.modified - moved,
            finished=row.finished - moved if row.finished else None)


def _finish(row, status):
    from mojo.apps.edge.services import deploy, platform_deploy

    platform_deploy.transition(row.pk, status)
    deploy.clear_status(row.pk)
    deploy.get_client().delete(deploy.TARGET_KEY)


@th.django_unit_test("a push whose webhook never reached Django is requested by the next due sweep, once")
def test_lost_webhook(opts):
    _reset()
    github = GitHub(headers={"ETag": '"v1"'})
    with _configured():
        world = _sweep(github)
        th.assert_eq(len(_rows()), 1, f"the lost push gets one attempt, got {world.said}")
        row = _rows()[0]
        th.assert_eq((row.sha, row.source, row.actor, row.status),
                     (SHA_A, "github_reconcile", "reconciler", "requested"), "the attempt")
        th.assert_eq(row.links.get("github_commit"),
                     f"https://github.com/acme/api/commit/{SHA_A}", "it links its commit")
        th.assert_eq([call["payload"]["deployment"] for call in world.publishes],
                     [str(row.pk)], "one orchestrator is published")
        asked = github.calls[0]
        th.assert_eq(asked.url, "https://api.github.com/repos/acme/api/git/ref/heads/main",
                     "only the configured branch is read")
        th.assert_eq((asked.timeout, asked.allow_redirects), ((5, 10), False),
                     "the read is bounded and follows no redirect")

        _pass_time(minutes=61)
        again = _sweep(github)
    th.assert_eq((len(github.calls), len(_rows()), again.publishes), (2, 1, []),
                 "finding the same head again requests nothing")


@th.django_unit_test("a webhook that arrives after the branch check replays its attempt")
def test_late_webhook_replays(opts):
    from mojo.apps.edge.services import deploy

    _reset()
    with _configured():
        _sweep()
        with _world(GitHub()) as world:
            started, row = deploy.request_deploy(
                SHA_A, source="github", source_delivery="late-1",
                idempotency_key="github:late-1", return_deployment=True)
    th.assert_eq((len(_rows()), row.source, started, world.publishes),
                 (1, "github_reconcile", True, []),
                 "the webhook reports the deploy that is already started")


@th.django_unit_test("a commit the webhook already delivered is not requested again")
def test_webhook_came_first(opts):
    from mojo.apps.edge.services import deploy

    _reset()
    with _configured():
        with _world(GitHub()):
            deploy.request_deploy(SHA_A, source="github", source_delivery="d-1")
        world = _sweep()
    th.assert_eq(([row.source for row in _rows()], world.publishes), (["github"], []),
                 f"one attempt per commit, got {world.said}")


@th.django_unit_test("a deploy requested by its short commit id counts as that commit")
def test_short_commit_id(opts):
    for status in ("converged", "requested", "partial", "unknown", "superseded"):
        _reset()
        _row(SHA_C[:7], status, source="external_api")
        with _configured():
            world = _sweep(GitHub(sha=SHA_C))
        th.assert_eq((len(_rows()), world.publishes), (1, []),
                     f"{status}: {SHA_C[:7]} is {SHA_C}, got {world.said}")


@th.django_unit_test("a push recorded while GitHub answers is never replaced by the older head")
def test_newer_push_wins(opts):
    from mojo.apps.edge.services import deploy

    _reset()
    with _configured():
        racing = GitHub(sha=SHA_A, before=lambda: deploy.request_deploy(
            SHA_B, source="github", source_delivery="d-2"))
        world = _sweep(racing)
        th.assert_eq([row.sha for row in _rows()], [SHA_B],
                     f"the older head is not requested, got {world.said}")
        th.assert_eq(deploy.get_target()["sha"], SHA_B, "the newer push stays the target")
        after = GitHub(sha=SHA_B)
        world = _sweep(after)
    th.assert_eq((len(after.calls), [row.sha for row in _rows()]), (1, [SHA_B]),
                 f"the next sweep reads again without waiting an hour, got {world.said}")


@th.django_unit_test("several pushes with no webhook request only the newest")
def test_rapid_pushes(opts):
    from mojo.apps.edge.services import deploy

    _reset()
    with _configured():
        _sweep(GitHub(sha=SHA_A))
        _pass_time(minutes=61)
        # Still rolling out when two more pushes are lost.
        deploy.touch_status(_rows()[0].pk)
        world = _sweep(GitHub(sha=SHA_C))
    th.assert_eq([row.sha for row in _rows()], [SHA_A, SHA_C],
                 f"the one in between is skipped, got {world.said}")
    th.assert_eq((deploy.get_target()["sha"], world.publishes), (SHA_C, []),
                 "it is recorded behind the running deploy, which chains it")


@th.django_unit_test("a request that failed on Redis, the queue or the roster is retried without reading GitHub")
def test_failed_request_is_retried(opts):
    for reason in ("coordination_unavailable", "orchestrator_publish_failed",
                   "roster_unavailable"):
        _reset()
        first = _failed(SHA_A, reason, age=6)
        github = GitHub()
        with _configured(EDGE_DEPLOY_HEAD_CHECK="off"):
            world = _sweep(github)
        rows = _rows()
        th.assert_eq(
            [(row.sha, row.source, row.retry_of_id) for row in rows[1:]],
            [(SHA_A, "reconcile_retry", first.pk)], f"{reason}: got {world.said}")
        th.assert_eq((len(world.publishes), github.calls), (1, []),
                     f"{reason}: started once, with no GitHub read")


@th.django_unit_test("a real webhook lost to a dead queue is deployed once the queue is back")
def test_queue_down_then_recovered(opts):
    from mojo.apps.edge.services import deploy

    _reset()
    with _configured():
        with _world(GitHub(), publish_error=ConnectionError("down")):
            try:
                deploy.request_deploy(SHA_A, source="github", source_delivery="d-3")
            except deploy.DeploymentCoordinationError:
                pass
        _pass_time(minutes=6)
        world = _sweep()
    th.assert_eq([(row.source, row.status) for row in _rows()],
                 [("github", "failed"), ("reconcile_retry", "requested")],
                 f"the push is not lost, got {world.said}")
    th.assert_eq(len(world.publishes), 1, "and it starts once")


@th.django_unit_test("a publish whose reply is lost after the deploy began leaves that deploy running")
def test_lost_publish_reply(opts):
    from mojo.apps.edge.services import deploy, platform_deploy

    for reached in (["canary"], ["canary", "fleet"]):
        _reset()

        def begin(deployment):
            for status in reached:
                platform_deploy.transition(deployment, status)
        with _configured():
            with _world(GitHub(), TimeoutError("no reply"), on_publish=begin):
                started, row = _push(SHA_A, "lost-reply")
            row.refresh_from_db()
            th.assert_eq((started, row.status), (True, reached[-1]),
                         f"it did start, got {row.transitions!r}")
            th.assert_eq((deploy.get_status() or {}).get("deployment"), str(row.pk),
                         "it keeps the lease")
            _pass_time(minutes=6)
            world = _sweep()
        th.assert_eq((len(_rows()), world.publishes), (1, []),
                     f"a running deploy is not requested again, got {world.said}")


@th.django_unit_test("a target write whose reply is lost after the deploy began does not fail it")
def test_lost_target_reply(opts):
    from mojo.apps.edge.services import deploy, platform_deploy

    _reset()
    original = deploy.set_target

    def lost(*args, **kwargs):
        original(*args, **kwargs)
        # The deploy that was ending, on another server, chained this target at once.
        _in_thread(lambda: platform_deploy.transition(
            kwargs["deployment_id"], "canary"))[0].join(20)
        raise TimeoutError("no reply")
    with _configured(), _world(GitHub()) as world:
        with mock.patch.object(deploy, "set_target", lost):
            started, row = _push(SHA_A, "lost-target")
    row.refresh_from_db()
    th.assert_eq((started, row.status, world.publishes), (False, "canary", []),
                 f"got {row.transitions!r}")


@th.django_unit_test("an old attempt marked failed after it had begun is never retried")
def test_progressed_history_is_not_retried(opts):
    for reached in ("canary", "fleet"):
        _reset()
        _row(SHA_A, "failed", 600, transitions=[
            {"status": "requested", "detail": {}}, {"status": reached, "detail": {}},
            {"status": "failed", "detail": {"reason": "orchestrator_publish_failed"}}])
        with _configured():
            world = _sweep()
        th.assert_eq((len(_rows()), world.publishes), (1, []), f"{reached}: got {world.said}")


@th.django_unit_test("a push that arrives while the sweep prepares its request stays the target")
def test_push_during_request(opts):
    from mojo.apps.edge.services import deploy, platform_deploy

    for moment in ((platform_deploy, "edge_roster"), (deploy, "set_target")):
        for path in ("branch check", "retry"):
            name = f"{path}, {moment[1]}"
            _reset()
            if path == "retry":
                _failed(SHA_A, "roster_unavailable", age=6)
            before = len(_rows())
            with _configured():
                with _during(*moment, lambda: _push(SHA_B, "newer")):
                    world = _sweep(GitHub(sha=SHA_A))
                pushed = _rows()[-1]
                th.assert_eq((deploy.get_target() or {}).get("deployment"), str(pushed.pk),
                             f"{name}: the push stays the target, got {world.said}")
                th.assert_eq([call["payload"]["deployment"] for call in world.publishes],
                             [str(pushed.pk)], f"{name}: only the push starts")
                th.assert_eq((pushed.sha, len(_rows())), (SHA_B, before + 1),
                             f"{name}: the refused request leaves no attempt")
                _finish(pushed, "converged")
                _pass_time(minutes=6)
                after = GitHub(sha=SHA_B)
                world = _sweep(after)
            th.assert_eq((len(after.calls), len(_rows()), world.publishes),
                         (1, before + 1, []),
                         f"{name}: the next sweep reads again and finds the push, "
                         f"got {world.said}")


def _push_without_roster(sha, delivery):
    """GitHub's webhook delivers ``sha`` while no runner can be read."""
    from mojo.apps.edge.services import deploy, platform_deploy

    with mock.patch.object(platform_deploy, "edge_roster", side_effect=RuntimeError("down")):
        try:
            _push(sha, delivery)
        except deploy.DeploymentCoordinationError:
            return
    raise AssertionError("the push was expected to fail")


def _in_thread(job):
    """Start ``job`` on its own database connection. Returns (thread, results)."""
    import threading
    from django.db import connection

    results = []

    def run():
        try:
            results.append(job())
        except BaseException as err:
            results.append(err)
        finally:
            connection.close()
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, results


def _assert_only_retry(name):
    """SHA_B was asked for last and failed: it gets the retry, SHA_A nothing."""
    before = len(_rows())
    _pass_time(minutes=6)
    world = _sweep(GitHub(sha=SHA_B))
    row = _rows()[-1]
    th.assert_eq((len(_rows()), row.sha, row.source, len(world.publishes)),
                 (before + 1, SHA_B, "reconcile_retry", 1),
                 f"{name}: SHA_B is retried once, got {world.said}")


@th.django_unit_test("a push that failed before it had a target still stops an older request")
def test_failed_push_during_request(opts):
    from mojo.apps.edge.services import deploy

    for path in ("branch check", "retry", "--head"):
        _reset()
        if path == "retry":
            _failed(SHA_A, "roster_unavailable", age=6)
        before = len(_rows())
        with _configured():
            # The request is recorded; its last check comes after this push.
            with _during(deploy, "claim_target", lambda: _push_without_roster(SHA_B, "b")):
                if path == "--head":
                    code, said, world = _command(GitHub(sha=SHA_A), "--head")
                    th.assert_eq((code, said["reason"]), (3, "newer_request"), f"got {said!r}")
                else:
                    world = _sweep(GitHub(sha=SHA_A))
            th.assert_eq((world.publishes, deploy.get_target()), ([], None),
                         f"{path}: SHA_A does not start")
            th.assert_eq(([row.sha for row in _rows()][before:]), [SHA_B],
                         f"{path}: only the push is left")
            _assert_only_retry(path)


@th.django_unit_test("a request that is taken back never hides a newer failed push from a sweep")
def test_withdrawal_hides_nothing(opts):
    import io
    import threading
    from django.core.management import call_command
    from mojo.apps.edge import cronjobs
    from mojo.apps.edge.services import deploy

    _reset()
    recorded, resume = threading.Event(), threading.Event()
    sweeper = threading.current_thread()
    original = deploy.claim_target

    def paused(*args, **kwargs):
        if threading.current_thread() is not sweeper:
            recorded.set()
            resume.wait(20)
        return original(*args, **kwargs)

    def command():
        try:
            call_command("deploy_request", "--head", stdout=io.StringIO())
        except SystemExit as err:
            return err.code

    def while_the_sweep_reads():
        _push_without_roster(SHA_B, "b")
        resume.set()
        command_thread[0].join(20)

    command_thread = [None]
    github = GitHub(sha=SHA_A)
    with _configured(), _world(github) as world, \
            mock.patch.object(deploy, "claim_target", paused):
        try:
            command_thread[0], results = _in_thread(command)
            th.assert_true(recorded.wait(20), f"the command was recorded, got {results!r}")
            github.before = while_the_sweep_reads
            said = cronjobs.reconcile_platform_deployments()
        finally:
            resume.set()
            command_thread[0].join(20)
    th.assert_eq((results, world.publishes, deploy.get_target()), ([3], [], None),
                 f"neither request for SHA_A starts, got {said}")
    th.assert_eq([row.sha for row in _rows()], [SHA_B], "only the push is left")
    with _configured():
        _assert_only_retry("sweep")


@th.django_unit_test("a push cannot be recorded between an older request's last check and its target")
def test_last_check_and_target_are_one_step(opts):
    from mojo.apps.edge.services import deploy

    _reset()
    started, early = [], []

    def push():
        started.extend(_in_thread(lambda: _push(SHA_B, "newer")[1].sha))
        started[0].join(1.5)
        early.extend(started[1])
    with _configured(), _during(deploy, "set_target", push):
        world = _sweep(GitHub(sha=SHA_A))
        started[0].join(20)
    th.assert_eq((early, started[1]), ([], [SHA_B]),
                 f"the push waits for the write, then is recorded, got {world.said}")
    th.assert_eq(([row.sha for row in _rows()], deploy.get_target()["sha"]),
                 ([SHA_A, SHA_B], SHA_B), "and as the later request it stays the target")


@contextlib.contextmanager
def _after_accepting(action):
    """Run ``action`` once the next request is recorded, before it has a target."""
    from mojo.apps.edge.services import platform_deploy

    original, pending = platform_deploy.create, [action]

    def paused(*args, **kwargs):
        result = original(*args, **kwargs)
        if pending:
            pending.pop()()
        return result
    with mock.patch.object(platform_deploy, "create", paused):
        yield


@th.django_unit_test("a request paused before its target never replaces a later request")
def test_paused_request_never_overtakes(opts):
    from mojo.apps.edge.services import deploy

    def by_sweep():
        _sweep(GitHub(sha=SHA_B))

    for source in ("github", "external_api", "operator_cli", "admin_retry"):
        for name, later, status in (
                ("a sweep", by_sweep, "requested"),
                ("a webhook", lambda: _push(SHA_B, "later"), "requested"),
                ("a webhook that fails", lambda: _push_without_roster(SHA_B, "later"), "failed")):
            what = f"{source}, then {name}"
            _reset()
            with _configured():
                with _world(GitHub()) as world, _after_accepting(later):
                    started, row = deploy.request_deploy(
                        SHA_A, source=source, idempotency_key="paused", return_deployment=True)
                first, second = _rows()
                th.assert_eq((first.sha, second.sha, second.status), (SHA_A, SHA_B, status),
                             f"{what}: both are recorded, in order")
                th.assert_eq((started, row.status, first.status), (False,) + ("superseded",) * 2,
                             f"{what}: the paused one reports that it did not start")
                th.assert_eq(first.transitions[-1]["detail"], {"reason": "newer_request"},
                             f"{what}: and why")
                th.assert_true(str(first.pk) not in [
                    call["payload"]["deployment"] for call in world.publishes],
                    f"{what}: SHA_A never publishes")
                target = (deploy.get_target() or {}).get("deployment")
                if status == "failed":
                    th.assert_eq(target, None, f"{what}: SHA_A is not the target")
                    _assert_only_retry(what)
                else:
                    th.assert_eq(target, str(second.pk), f"{what}: SHA_B stays the target")


@th.django_unit_test("deploy_request --sha exits 3 when a later request took over before it had a target")
def test_command_sha_overtaken(opts):
    _reset()
    with _configured(), _after_accepting(lambda: _push(SHA_B, "later")):
        code, said, world = _command(GitHub(), "--sha", SHA_A)
    th.assert_eq((code, said["result"], said["status"], said["reason"], len(world.publishes)),
                 (3, "unavailable", "superseded", "newer_request", 1), f"got {said!r}")


@th.django_unit_test("a target write that Redis executes late never replaces a later request's target")
def test_late_target_write(opts):
    from mojo.apps.edge.services import deploy

    _reset()
    client = deploy.get_client()
    newer, older = uuid.uuid4(), uuid.uuid4()
    th.assert_true(deploy.set_target(SHA_B, deployment_id=newer, order=2000001), "SHA_B lands")
    th.assert_eq(deploy.set_target(SHA_A, deployment_id=older, order=2000000), None,
                 "the late write is refused")
    th.assert_eq((deploy.get_target()["sha"], deploy.get_target()["order"]), (SHA_B, 2000001),
                 "and changes nothing")
    th.assert_true(deploy.set_target(SHA_B, deployment_id=newer, order=2000001),
                   "the same write again succeeds")
    for name, stored in (("no order", json.dumps({"sha": SHA_B})), ("not JSON", "{"),
                         ("not an object", "7"), ("a null order", '{"order": null}')):
        client.set(deploy.TARGET_KEY, stored)
        th.assert_true(deploy.set_target(SHA_A, deployment_id=older, order=1),
                       f"{name}: it is replaced")
    client.delete(deploy.TARGET_KEY)
    client.rpush(deploy.TARGET_KEY, "a list")
    th.assert_true(deploy.set_target(SHA_A, deployment_id=older, order=1), "a list: replaced")
    client.delete(deploy.TARGET_KEY)


@th.django_unit_test("a refused request that something already took up is kept")
def test_taken_up_attempt_is_never_deleted(opts):
    from mojo.apps.edge.services import deploy, platform_deploy

    def queued(row):
        platform_deploy.transition(row.pk, "requested", {"queue": deploy.QUEUE_PUBLISHING})

    def canary(row):
        platform_deploy.transition(row.pk, "canary")

    for name, taken_up, status in (("queued", queued, "requested"), ("canary", canary, "canary")):
        _reset()

        def refused(*args, **kwargs):
            taken_up(_rows()[-1])
            return False
        with _configured(), mock.patch.object(deploy, "claim_target", refused):
            world = _sweep(GitHub(sha=SHA_A))
        th.assert_eq(([(row.sha, row.status) for row in _rows()], world.publishes),
                     ([(SHA_A, status)], []), f"{name}: got {world.said}")


@th.django_unit_test("the order of requests is the database's, not that of the servers' clocks")
def test_server_clock_behind(opts):
    from django.utils import timezone

    real = timezone.now
    for behind in (timedelta(milliseconds=10), timedelta(hours=1), timedelta(hours=-1)):
        _reset()
        with _configured():
            _push_without_roster(SHA_A, "a")
            with mock.patch.object(timezone, "now", lambda: real() - behind):
                _push_without_roster(SHA_B, "b")
            th.assert_eq([row.sha for row in _rows()], [SHA_A, SHA_B], f"{behind}: the order")
            _pass_time(hours=2)
            world = _sweep(GitHub(sha=SHA_B))
        row = _rows()[-1]
        th.assert_eq((len(_rows()), row.sha, row.source, len(world.publishes)),
                     (3, SHA_B, "reconcile_retry", 1), f"{behind}: got {world.said}")

    _reset()
    with _configured(), _world(GitHub()):
        ahead = _row(SHA_A, "converged", age=-60)
        _started, row = _push(SHA_B, "after")
    row.refresh_from_db()
    th.assert_eq(row.created - ahead.created, timedelta(microseconds=1),
                 "a request is later even than an attempt from the future")


@contextlib.contextmanager
def _redis_repeats(script, between=None):
    """The first reply to ``script`` is lost and the client sends it again."""
    import redis

    original, pending = redis.Redis.eval, [between]

    def repeated(self, body, *args, **kwargs):
        result = original(self, body, *args, **kwargs)
        if body == script and pending:
            action = pending.pop()
            if action:
                action()
            result = original(self, body, *args, **kwargs)
        return result
    with mock.patch.object(redis.Redis, "eval", repeated):
        yield pending


@th.django_unit_test("a target write that Redis repeats keeps the attempt and starts one deploy")
def test_repeated_target_write(opts):
    from mojo.apps.edge.services import deploy, platform_deploy

    seen = []

    def begin(deployment):
        platform_deploy.transition(deployment, "canary")

    def claimed():
        seen.append(deploy.resume_stranded_target())

    def claimed_then_lost():
        claimed()
        deploy.get_client().delete(deploy.TARGET_KEY, deploy.STATUS_KEY)

    # In the last case the lock was lost while the client repeated its write.
    for name, between, sha, status, outcome in (
            ("no claim", None, SHA_A, "requested", f"requested:{SHA_A}"),
            ("claimed in between", claimed, SHA_A, "canary", f"requested:{SHA_A}"),
            ("claimed, then Redis lost it all", claimed_then_lost, SHA_A, "canary",
             f"requested:{SHA_A}"),
            ("another target in between", lambda: _push(SHA_B, "newer"), SHA_B, "requested",
             "newer_request")):
        _reset()
        with _configured(), _world(
                GitHub(), on_publish=begin if status == "canary" else None) as world, \
                _redis_repeats(deploy._SET_TARGET_LUA, between) as pending:
            said = deploy.reconcile_branch_head()
        th.assert_eq((pending, said), ([], outcome), f"{name}: the outcome")
        th.assert_eq([(row.sha, row.status) for row in _rows()], [(sha, status)],
                     f"{name}: one attempt is left")
        target = deploy.get_target()
        row = _rows()[0]
        th.assert_eq((target["sha"], target["deployment"]), (sha, str(row.pk)),
                     f"{name}: the target names a recorded attempt")
        th.assert_eq([call["payload"]["deployment"] for call in world.publishes], [str(row.pk)],
                     f"{name}: one deploy starts")
    th.assert_eq(seen, [SHA_A, SHA_A], "the stranded-target sweep did claim it each time")


@th.django_unit_test("a lease claim that Redis repeats still belongs to the deploy that made it")
def test_repeated_lease_claim(opts):
    from mojo.apps.edge.services import deploy

    _reset()
    with _configured(), _world(GitHub()) as world, _redis_repeats(deploy._ARM_STATUS_LUA):
        started, row = _push(SHA_A, "arm")
    th.assert_eq((started, [call["payload"]["deployment"] for call in world.publishes]),
                 (True, [str(row.pk)]), "it publishes its orchestrator")

    ending, successor = str(uuid.uuid4()), str(uuid.uuid4())
    deploy.arm_status(SHA_A, force=True, deployment_id=ending)
    with _redis_repeats(deploy._CLAIM_SUCCESSOR_LUA):
        th.assert_true(deploy.claim_successor(SHA_B, successor, ending),
                       "an ending deploy hands over")
    th.assert_true(not deploy.arm_status(SHA_C, deployment_id=uuid.uuid4()),
                   "a live lease is still never taken by another deploy")
    deploy.get_client().delete(deploy.STATUS_KEY)


@th.django_unit_test("a receiver that lost the lease to the sweep never clears it, even in the same microsecond")
def test_delayed_loser_keeps_the_lease(opts):
    from mojo.apps.edge.services import deploy, platform_deploy
    from mojo.helpers import dates

    _reset()
    moment = dates.utcnow()

    def begin(deployment):
        platform_deploy.transition(deployment, "canary")

    with _configured(), _world(GitHub(), on_publish=begin) as world, \
            mock.patch.object(deploy.dates, "utcnow", lambda: moment), \
            _during(deploy, "arm_status", deploy.resume_stranded_target):
        started, row = _push(SHA_A, "slow")
    row.refresh_from_db()
    th.assert_eq((started, row.status, len(world.publishes)), (False, "canary", 1),
                 "the sweep started it, once")
    th.assert_eq((deploy.get_status() or {}).get("deployment"), str(row.pk),
                 "and its lease survives")


@th.django_unit_test("a commit whose request was refused is still recovered by the sweep or its webhook")
def test_refused_commit_recovers(opts):
    from mojo.apps.edge.services import deploy, platform_deploy

    for path in ("sweep", "webhook"):
        _reset()
        with _configured():
            # An operator deploys an older commit; SHA_A is still the branch head.
            with _during(platform_deploy, "edge_roster", lambda: deploy.request_deploy(
                    SHA_B, source="external_api")):
                _sweep(GitHub(sha=SHA_A))
            _finish(_rows()[-1], "converged")
            _pass_time(minutes=6)
            if path == "sweep":
                world = _sweep(GitHub(sha=SHA_A))
            else:
                with _world(GitHub()) as world:
                    _push(SHA_A, "late")
        th.assert_eq(([row.sha for row in _rows()], len(world.publishes)),
                     ([SHA_B, SHA_A], 1), f"{path}: SHA_A is deployed next")


@th.django_unit_test("a sweep that loses the roster while a push arrives never retries over that push")
def test_push_during_failed_request(opts):
    from mojo.apps.edge.services import deploy, platform_deploy

    _reset()
    with _configured(EDGE_DEPLOY_HEAD_CHECK="hourly"):
        with _during(platform_deploy, "edge_roster", lambda: _push(SHA_B, "newer"),
                     error=RuntimeError("roster")):
            _sweep(GitHub(sha=SHA_A))
        _finish(_rows()[-1], "converged")
        _pass_time(minutes=6)
        world = _sweep(GitHub(sha=SHA_B))
        th.assert_eq(([row.sha for row in _rows()], world.publishes), ([SHA_B], []),
                     f"got {world.said}")

        # The same order with the queue down: SHA_B was asked for last.
        _reset()
        newer = _row(SHA_B, "converged", age=7)
        _failed(SHA_A, "orchestrator_publish_failed", age=6)
        deploy.set_target(SHA_B, deployment_id=newer.pk)
        world = _sweep(GitHub(sha=SHA_B))
    th.assert_eq((len(_rows()), world.publishes, deploy.get_target()["sha"]),
                 (2, [], SHA_B), f"got {world.said}")


@th.django_unit_test("two sweeps that overlap make one retry of a failed attempt")
def test_overlapping_sweeps_retry_once(opts):
    from mojo.apps.edge.services import deploy

    _reset()
    first = _failed(SHA_A, "orchestrator_publish_failed", age=6)
    down = ConnectionError("down")
    with _configured(EDGE_DEPLOY_HEAD_CHECK="off", EDGE_DEPLOY_HEAD_RETRIES=1):
        # The other sweep runs in full after this one has read the failed attempt.
        with _during(deploy, "head_retries", lambda: _sweep(publish_error=down)):
            world = _sweep(publish_error=down)
        th.assert_eq(([row.retry_of_id for row in _rows()], len(world.publishes)),
                     ([None, first.pk], 1), f"one failed parent, one child, got {world.said}")
        _pass_time(days=1)
        _sweep()
        th.assert_eq(len(_rows()), 2, "and the limit of one holds")


@th.django_unit_test("a failed attempt is retried only while it is still the newest")
def test_retry_claims_only_the_newest(opts):
    from mojo.apps.edge.services import deploy

    _reset()
    _failed(SHA_A, "coordination_unavailable", age=6)
    with _configured(EDGE_DEPLOY_HEAD_CHECK="off"):
        # The newer request fails before it can record a target.
        with _during(deploy, "head_retries",
                     lambda: _failed(SHA_B, "roster_unavailable")):
            world = _sweep()
        th.assert_eq(([row.sha for row in _rows()], world.publishes), ([SHA_A, SHA_B], []),
                     f"SHA_A must not follow SHA_B, got {world.said}")
        _pass_time(minutes=6)
        world = _sweep()
    th.assert_eq(([row.sha for row in _rows()], len(world.publishes)),
                 ([SHA_A, SHA_B, SHA_B], 1), f"SHA_B gets the retry, got {world.said}")


@th.django_unit_test("unreadable coordination requests nothing and uses up no retry")
def test_redis_unreadable(opts):
    from mojo.apps.edge.services import deploy

    _reset()
    _failed(SHA_A, "coordination_unavailable", age=600)
    client = deploy.get_client()
    client.rpush(STATE_KEY, "not a string")
    github = GitHub(sha=SHA_B)
    try:
        with _configured():
            world = _sweep(github)
    finally:
        client.delete(STATE_KEY)
    th.assert_eq((len(_rows()), github.calls, world.publishes), (1, [], []),
                 f"got {world.said}")


@th.django_unit_test("automatic retries back off and stop at the limit")
def test_retry_backoff_and_cap(opts):
    _reset()
    _failed(SHA_A, "orchestrator_publish_failed")
    down = ConnectionError("down")
    with _configured(EDGE_DEPLOY_HEAD_CHECK="off"):
        for made, minutes in enumerate((5, 10, 20, 40, 80)):
            _pass_time(minutes=minutes - 1)
            _sweep(publish_error=down)
            th.assert_eq(len(_rows()), made + 1, f"too early for retry {made + 1}")
            _pass_time(minutes=2)
            _sweep(publish_error=down)
            th.assert_eq(len(_rows()), made + 2, f"retry {made + 1} is made after {minutes} min")
        _pass_time(days=2)
        world = _sweep()
        th.assert_eq((len(_rows()), world.publishes), (6, []),
                     f"five retries, then a person decides, got {world.said}")

        # A person asks again and that fails too: a new request, new retries.
        _failed(SHA_A, "coordination_unavailable", age=6, source="operator_cli")
        world = _sweep()
    th.assert_eq((len(_rows()), len(world.publishes)), (8, 1),
                 f"it neither replays an old retry nor counts them, got {world.said}")


@th.django_unit_test("EDGE_DEPLOY_HEAD_RETRIES sets the limit, and 0 turns retries off")
def test_retry_limit_setting(opts):
    for limit, expected in ((0, 1), (1, 2)):
        _reset()
        _failed(SHA_A, "orchestrator_publish_failed", age=6)
        with _configured(EDGE_DEPLOY_HEAD_CHECK="off", EDGE_DEPLOY_HEAD_RETRIES=limit):
            _sweep(publish_error=ConnectionError("down"))
            _pass_time(days=1)
            _sweep(publish_error=ConnectionError("down"))
        th.assert_eq(len(_rows()), expected, f"limit {limit}")


@th.django_unit_test("an attempt that may have touched a server is never retried automatically")
def test_other_failures_are_left_alone(opts):
    for reason in ("node_reported_failed", "previous_restart_unresolved",
                   "fleet_node_failed", "dispatch_failed", "target_moved_mid_fleet",
                   "lease_expired_mid_canary"):
        _reset()
        _failed(SHA_A, reason, age=600)
        with _configured():
            world = _sweep()
        th.assert_eq((len(_rows()), world.publishes), (1, []), f"{reason}: got {world.said}")


@th.django_unit_test("a failed request is not retried once something newer was requested")
def test_newer_attempt_ends_the_retry(opts):
    _reset()
    _failed(SHA_A, "coordination_unavailable", age=30)
    _row(SHA_B, "converged", age=10)
    with _configured():
        world = _sweep(GitHub(sha=SHA_B))
    th.assert_eq((len(_rows()), world.publishes), (2, []),
                 f"an old commit must not follow a newer one, got {world.said}")


@th.django_unit_test("after a scheduler restart the stranded target resumes first, and nothing is requested twice")
def test_scheduler_restart(opts):
    from mojo.apps.edge.services import deploy, platform_deploy

    _reset()
    row, _replayed = platform_deploy.create(SHA_A, source="github", source_delivery="d-4")
    deploy.set_target(SHA_A, deployment_id=row.pk)
    # No lease and no orchestrator: the process died in between. No state either.
    with _configured():
        world = _sweep()
    th.assert_eq([call["payload"]["deployment"] for call in world.publishes], [str(row.pk)],
                 f"the recorded attempt is what starts, got {world.said}")
    th.assert_eq(len(_rows()), 1, "the branch check adds no second attempt")


class Killed(BaseException):
    """The process dies here: no error handler of the code under test runs."""


@contextlib.contextmanager
def _dies(module, name, after=False):
    """The process dies when ``module.name`` is called, or as soon as it returns."""
    original = getattr(module, name)

    def fatal(*args, **kwargs):
        if after:
            original(*args, **kwargs)
        raise Killed()
    with mock.patch.object(module, name, fatal):
        yield


# Where a request can die, and whether it dies holding the lease.
DEATHS = (
    ("before its target", "claim_target", False, False),
    ("with its target written", "claim_target", True, False),
    ("before its lease", "arm_status", False, False),
    ("with its lease taken", "arm_status", True, True),
    ("before its job is queued", "orchestrate_channel", False, True))


def _strand(sha, source, name, after):
    """Request ``sha`` and die at the named step. Returns its attempt."""
    from mojo.apps.edge.services import deploy

    try:
        with _dies(deploy, name, after):
            if source == "sweep":
                _sweep(GitHub(sha=sha))
            else:
                with _world(GitHub()):
                    _push(sha, f"lost-{sha[:7]}")
    except Killed:
        row = _rows()[-1]
        th.assert_eq((row.sha, row.status), (sha, "requested"), "the attempt was recorded")
        return row
    raise AssertionError(f"nothing died in {name}")


def _outage(**delta):
    """Time passes and nobody renews the target or the lease, so both expire."""
    from mojo.apps.edge.services import deploy

    deploy.get_client().delete(deploy.TARGET_KEY, deploy.STATUS_KEY)
    _pass_time(**delta)


def _begin(deployment):
    """The orchestrator takes the job at once."""
    from mojo.apps.edge.services import platform_deploy

    platform_deploy.transition(deployment, "canary", expected=["requested"])


def _started(world):
    return [call["payload"]["deployment"] for call in world.publishes]


@th.django_unit_test("a request whose process died at any step before its job was queued is started by the sweep, once")
def test_dead_request_is_started(opts):
    from mojo.apps.edge import cronjobs

    for source in ("webhook", "sweep"):
        for name, step, after, leased in DEATHS:
            what = f"{source}, dead {name}"
            _reset()
            with _configured():
                row = _strand(SHA_A, source, step, after)
                with _world(GitHub(), on_publish=_begin) as world:
                    _pass_time(minutes=5)
                    said = cronjobs.reconcile_platform_deployments()
                    th.assert_eq(_started(world), [] if leased else [str(row.pk)],
                                 f"{what}: after five minutes, got {said}")
                    if leased:
                        th.assert_true("recovered=none" in said, f"{what}: left alone, got {said}")
                        _outage(minutes=11)
                        said = cronjobs.reconcile_platform_deployments()
                        th.assert_eq(_started(world), [str(row.pk)],
                                     f"{what}: once its lease has run out, got {said}")
                    cronjobs.reconcile_platform_deployments()
                    th.assert_eq(_started(world), [str(row.pk)], f"{what}: and only once")
                row.refresh_from_db()
                th.assert_eq((len(_rows()), row.status), (1, "canary"), f"{what}: the same attempt")


@th.django_unit_test("a dead request is started however long no sweep ran")
def test_dead_request_after_a_day(opts):
    from mojo.apps.edge import cronjobs

    for check in ("hourly", "off"):
        for name, step, after, _leased in DEATHS:
            what = f"dead {name}, check {check}"
            _reset()
            with _configured(EDGE_DEPLOY_HEAD_CHECK=check):
                row = _strand(SHA_A, "webhook", step, after)
                _outage(days=1)
                with _world(GitHub(), on_publish=_begin) as world:
                    said = cronjobs.reconcile_platform_deployments()
            row.refresh_from_db()
            th.assert_eq((_started(world), row.status), ([str(row.pk)], "canary"),
                         f"{what}: got {said}")
            th.assert_eq([call for call in world.reports.mock_calls
                          if call.kwargs.get("category") == "edge_deploy"], [],
                         f"{what}: nothing is reported as never started")


@th.django_unit_test("a request that is seconds old is left to the process that is making it")
def test_young_request_is_left_alone(opts):
    from mojo.apps.edge.services import deploy

    _reset()
    with _configured():
        row = _strand(SHA_A, "webhook", "claim_target", False)
        world = _sweep()
        th.assert_eq((_started(world), deploy.get_target()), ([], None), f"got {world.said}")
        _pass_time(seconds=61)
        world = _sweep()
    th.assert_eq(_started(world), [str(row.pk)], f"a minute later it is started, got {world.said}")


@th.django_unit_test("an attempt that may have a job in the queue waits until that job has expired")
def test_possible_job_must_expire(opts):
    _reset()
    with _configured(EDGE_DEPLOY_STATUS_TTL=60, EDGE_DEPLOY_CANARY_TIMEOUT=1200):
        row = _strand(SHA_A, "webhook", "orchestrate_channel", False)
        _outage(minutes=18)
        world = _sweep()
        row.refresh_from_db()
        th.assert_eq((_started(world), row.status), ([], "requested"),
                     f"the stale check leaves it too, got {world.said}")
        _pass_time(minutes=3)
        world = _sweep()
    th.assert_eq(_started(world), [str(row.pk)], f"then it is started, got {world.said}")


@th.django_unit_test("an attempt that was queued but never began still needs a person")
def test_queued_attempt_is_not_recovered(opts):
    _reset()
    with _configured():
        with _world(GitHub()):
            _was_started, row = _push(SHA_A, "queued")
        _outage(minutes=16)
        world = _sweep()
        again = _sweep()
    row.refresh_from_db()
    th.assert_eq((row.status, world.publishes, again.publishes), ("unknown", [], []),
                 f"got {world.said}")
    th.assert_eq([call.kwargs["title"] for call in world.reports.mock_calls],
                 ["Edge deploy was never orchestrated"], "and is reported once")


@th.django_unit_test("a process that comes back after its request was recovered starts nothing and keeps the running lease")
def test_slow_process_comes_back(opts):
    from mojo.apps.edge import cronjobs
    from mojo.apps.edge.services import deploy

    for end in (None, "converged"):
        for step in ("claim_target", "arm_status", "publish_orchestrator"):
            what = f"paused at {step}, recovered deploy {end or 'running'}"
            _reset()

            def recover():
                _outage(minutes=16)
                cronjobs.reconcile_platform_deployments()
                if end:
                    _finish(_rows()[0], end)
            with _configured(), _world(GitHub(), on_publish=_begin) as world, \
                    _during(deploy, step, recover):
                started, row = _push(SHA_A, "slow")
            row.refresh_from_db()
            th.assert_eq((started, _started(world), row.status),
                         (False, [str(row.pk)], end or "canary"), f"{what}: one start")
            lease = (deploy.get_status() or {}).get("deployment")
            th.assert_eq(lease, None if end else str(row.pk),
                         f"{what}: the lease of a running deploy stays, a finished one leaves none")


@th.django_unit_test("a process that comes back just before it queues its job cannot start the deploy again")
def test_slow_publisher_comes_back(opts):
    from mojo.apps.edge import cronjobs
    from mojo.apps.edge.services import deploy, platform_deploy

    _reset()
    began = []

    def begin(deployment):
        began.append(platform_deploy.transition(deployment, "canary", expected=["requested"]))

    def recover():
        _outage(minutes=16)
        cronjobs.reconcile_platform_deployments()
    with _configured(), _world(GitHub(), on_publish=begin), \
            _during(deploy, "orchestrate_channel", recover):
        _was_started, row = _push(SHA_A, "slow")
    row.refresh_from_db()
    th.assert_eq((began, row.status), ([True, False], "canary"),
                 "both jobs are queued and the second finds the deploy already begun")
    th.assert_eq(deploy.get_status()["deployment"], str(row.pk), "the lease stays")


@th.django_unit_test("a push that arrives while a dead request is recovered wins")
def test_push_during_recovery(opts):
    from mojo.apps.edge.services import deploy

    for name, step, after, _leased in DEATHS:
        for moment in ("claim_target", "set_target"):
            what = f"dead {name}, push at {moment}"
            _reset()
            pushed = []
            with _configured():
                dead = _strand(SHA_A, "webhook", step, after)
                _outage(minutes=16)

                def push():
                    if moment == "claim_target":
                        pushed.append(_push(SHA_B, "newer")[1])
                    else:
                        # The write holds the lock, so this one waits for it.
                        pushed.append(_in_thread(lambda: _push(SHA_B, "newer")[1]))
                with _during(deploy, moment, push):
                    world = _sweep(GitHub(sha=SHA_B))
                if moment == "set_target":
                    pushed[0][0].join(20)
                    pushed = pushed[0][1]
            target = deploy.get_target()
            th.assert_eq((target["sha"], target["deployment"]), (SHA_B, str(pushed[0].pk)),
                         f"{what}: the push is the target, got {world.said}")
            if moment == "claim_target":
                th.assert_eq(_started(world), [str(pushed[0].pk)], f"{what}: only it starts")
            th.assert_eq([row.pk for row in _rows()], [dead.pk, pushed[0].pk], f"{what}: two attempts")


@th.django_unit_test("only the newest request is recovered")
def test_only_the_newest_is_recovered(opts):
    _reset()
    with _configured():
        _strand(SHA_A, "webhook", "claim_target", False)
        newest = _strand(SHA_B, "webhook", "claim_target", False)
        _outage(minutes=6)
        world = _sweep(GitHub(sha=SHA_B))
        th.assert_eq(_started(world), [str(newest.pk)], f"got {world.said}")

        _reset()
        _strand(SHA_A, "webhook", "claim_target", False)
        _row(SHA_B, "converged")
        _pass_time(minutes=6)
        world = _sweep(GitHub(sha=SHA_B))
    th.assert_eq(world.publishes, [], f"an older commit never follows a newer one, got {world.said}")


@th.django_unit_test("sweeps that overlap start a dead request once")
def test_overlapping_recoveries(opts):
    import threading
    from mojo.apps.edge import cronjobs
    from mojo.apps.edge.services import deploy

    for name, step, after, _leased in DEATHS:
        for moment in ("claim_target", "arm_status"):
            _reset()
            with _configured():
                row = _strand(SHA_A, "webhook", step, after)
                _outage(minutes=16)
                with _world(GitHub(), on_publish=_begin) as world, _during(
                        deploy, moment, cronjobs.reconcile_platform_deployments):
                    cronjobs.reconcile_platform_deployments()
            th.assert_eq(_started(world), [str(row.pk)], f"dead {name}, second sweep at {moment}")
            th.assert_eq(deploy.get_status()["deployment"], str(row.pk), "its lease stays")

    for _round in range(10):
        _reset()
        with _configured():
            row = _strand(SHA_A, "webhook", "claim_target", False)
            _outage(minutes=16)
            gate = threading.Barrier(3)

            def sweep():
                gate.wait(10)
                return cronjobs.reconcile_platform_deployments()
            with _world(GitHub(), on_publish=_begin) as world:
                sweeps = [_in_thread(sweep) for _ in range(3)]
                for thread, _said in sweeps:
                    thread.join(30)
            said = [result for _thread, results in sweeps for result in results]
            th.assert_true(len(said) == 3 and all(isinstance(one, str) for one in said), f"{said}")
        th.assert_eq(_started(world), [str(row.pk)], f"three at once, got {said}")
        th.assert_eq(deploy.get_status()["deployment"], str(row.pk), "its lease stays")


@th.django_unit_test("a dead request found during another deploy runs after it")
def test_recovery_behind_a_running_deploy(opts):
    from mojo.apps.edge import asyncjobs
    from mojo.apps.edge.services import deploy

    for name, step, after in (("before its target", "claim_target", False),
                              ("before its job is queued", "orchestrate_channel", False)):
        _reset()
        with _configured():
            running = _row(SHA_B, "canary", age=30)
            row = _strand(SHA_A, "webhook", step, after)
            _outage(minutes=16)
            deploy.arm_status(SHA_B, deployment_id=running.pk)
            world = _sweep()
            th.assert_eq((_started(world), deploy.get_status()["deployment"]),
                         ([], str(running.pk)), f"{name}: the running deploy is not disturbed")
            target = deploy.get_target() or {}
            th.assert_eq(target.get("deployment"), str(row.pk), f"{name}: it is next")
            again = _sweep()
            th.assert_eq(again.publishes, [], f"{name}: still waiting")
            with _world(GitHub(), on_publish=_begin) as world:
                asyncjobs._start_successor(SHA_B, str(running.pk), target)
        th.assert_eq(_started(world), [str(row.pk)], f"{name}: the ending deploy starts it")


@th.django_unit_test("a dead request survives sweeps that cannot use Redis")
def test_recovery_with_redis_down(opts):
    import redis
    from mojo.apps.edge.services import deploy

    down = mock.Mock(side_effect=redis.ConnectionError("down"))
    for name, step, after, _leased in DEATHS:
        for lost in ("get_client", "claim_target"):
            _reset()
            with _configured():
                row = _strand(SHA_A, "webhook", step, after)
                _outage(days=1)
                with mock.patch.object(deploy, lost, down):
                    try:
                        said = _sweep().said
                    except redis.ConnectionError as err:
                        said = repr(err)
                row.refresh_from_db()
                th.assert_eq(row.status, "requested", f"dead {name}, no {lost}: kept, got {said}")
                world = _sweep()
            th.assert_eq(_started(world), [str(row.pk)],
                         f"dead {name}, no {lost}: started when Redis is back, got {world.said}")


@th.django_unit_test("a recovered request whose publish fails gets the ordinary retry")
def test_recovery_publish_fails(opts):
    _reset()
    with _configured(EDGE_DEPLOY_HEAD_CHECK="off"):
        row = _strand(SHA_A, "webhook", "claim_target", False)
        _outage(minutes=6)
        _sweep(publish_error=ConnectionError("down"))
        row.refresh_from_db()
        th.assert_eq(row.status, "failed", "the attempt says so")
        _pass_time(minutes=6)
        world = _sweep()
    rows = _rows()
    th.assert_eq((len(rows), rows[-1].source, rows[-1].retry_of_id, _started(world)),
                 (2, "reconcile_retry", row.pk, [str(rows[-1].pk)]), f"got {world.said}")


# --- a starter that stalls while somebody else queues the attempt -----------


def _never_orchestrated(world):
    return [call for call in world.reports.mock_calls
            if call.kwargs.get("title") == "Edge deploy was never orchestrated"]


def _starters():
    """Everyone who can start an attempt, and each step it can stall at.

    ``prepare`` returns a function that makes this starter act.
    """
    from mojo.apps.edge import asyncjobs, cronjobs
    from mojo.apps.edge.services import deploy

    def recovery():
        _strand(SHA_A, "webhook", "claim_target", False)
        _outage(minutes=16)
        return cronjobs.reconcile_platform_deployments

    def resume():
        _strand(SHA_A, "webhook", "claim_target", True)
        _pass_time(minutes=5)
        return deploy.resume_stranded_target

    def receiver():
        return lambda: _push(SHA_A, "slow")

    def branch_check():
        return cronjobs.reconcile_platform_deployments

    def ending():
        running = _row(SHA_B, "canary", age=30)
        row = _strand(SHA_A, "webhook", "claim_target", True)
        target = deploy.get_target()
        th.assert_eq(target["deployment"], str(row.pk), "it is next")
        return lambda: asyncjobs._start_successor(SHA_B, str(running.pk), target)

    for prepare, steps in (
            (recovery, ("claim_target", "arm_status", "publish_orchestrator")),
            (resume, ("get_status", "arm_status", "publish_orchestrator")),
            (receiver, ("claim_target", "arm_status", "publish_orchestrator")),
            (branch_check, ("claim_target", "arm_status", "publish_orchestrator")),
            (ending, (None, "claim_successor", "publish_orchestrator"))):
        for step in steps:
            yield prepare, step


@th.django_unit_test("a starter that stalls while another one queues the attempt never queues it again")
def test_stalled_starter_queues_nothing(opts):
    from mojo.apps.edge import cronjobs
    from mojo.apps.edge.services import deploy

    wrong = []
    for prepare, step in _starters():
        what = f"{prepare.__name__} stalled at {step}"
        _reset()
        with _configured():
            with _world(GitHub()):
                act = prepare()
            with _world(GitHub()) as world:
                def meanwhile():
                    # The one stalled while resuming holds no lease yet at the first
                    # two steps, and the target is still there.
                    if prepare.__name__ == "resume" and step != "publish_orchestrator":
                        _pass_time(minutes=5)
                    else:
                        _outage(minutes=16)
                    cronjobs.reconcile_platform_deployments()
                    # Nobody takes up the job that it queued.
                    if len(world.publishes) != 1:
                        wrong.append(f"{what}: the other sweep queued {len(world.publishes)}")
                    _outage(minutes=16)
                if step is None:
                    meanwhile()
                    act()
                else:
                    with _during(deploy, step, meanwhile):
                        act()
                lease = deploy.get_status()
                _outage(minutes=16)
                cronjobs.reconcile_platform_deployments()
                cronjobs.reconcile_platform_deployments()
        rows = [row for row in _rows() if row.sha == SHA_A]
        got = (len(world.publishes), [row.status for row in rows],
               len(_never_orchestrated(world)), lease)
        if got != (1, ["unknown"], 1, None):
            wrong.append(f"{what}: got {got}")
    th.assert_eq(wrong, [], "one publication, then unknown with one incident, and no lease")


@th.django_unit_test("a receiver that wakes late does not end the attempt that was queued for it")
def test_late_receiver_keeps_the_queued_attempt(opts):
    from mojo.apps.edge import asyncjobs, cronjobs
    from mojo.apps.edge.services import deploy

    down = ConnectionError("down")
    for error in (None, down):
        for newer in (False, True):
            what = f"target write {'fails' if error else 'refused'}, newer push {newer}"
            _reset()
            pushed = []

            def meanwhile():
                _outage(minutes=16)
                cronjobs.reconcile_platform_deployments()
                if newer:
                    pushed.append(_push(SHA_B, "newer")[1])
            with _configured(), _world(GitHub(sha=SHA_B if newer else SHA_A)) as world:
                with _during(deploy, "claim_target", meanwhile, error):
                    started, row = _push(SHA_A, "slow")
                row.refresh_from_db()
                th.assert_eq((started, row.status, _started(world)),
                             (False, "requested", [str(row.pk)]), f"{what}: left as it was")
                th.assert_eq(deploy.get_status()["deployment"], str(row.pk),
                             f"{what}: its job still has its lease")
                if newer:
                    asyncjobs.deploy_orchestrate(mock.Mock(
                        payload=world.publishes[0]["payload"], runner_id="one"))
                    row.refresh_from_db()
                    th.assert_eq((row.status, _started(world)[1:]),
                                 ("superseded", [str(pushed[0].pk)]),
                                 f"{what}: its job hands over to the push at once")


@th.django_unit_test("a publish that fails late does not fail the attempt somebody else has queued")
def test_late_publish_failure_keeps_the_queued_attempt(opts):
    from mojo.apps.edge import cronjobs
    from mojo.apps.edge.services import deploy

    _reset()

    def meanwhile():
        _outage(minutes=16)
        cronjobs.reconcile_platform_deployments()
    with _configured(), _world(GitHub()) as world, \
            _during(deploy, "orchestrate_channel", meanwhile, ConnectionError("down")):
        started, row = _push(SHA_A, "slow")
    row.refresh_from_db()
    th.assert_eq((started, row.status, _started(world)), (False, "requested", [str(row.pk)]),
                 "the job that was queued can still begin it")
    th.assert_eq((deploy.get_status() or {}).get("deployment"), str(row.pk), "under its lease")


def _expire(*keys):
    """These keys run out in Redis itself, while nobody renews them."""
    import time
    from mojo.apps.edge.services import deploy

    client = deploy.get_client()
    for key in keys:
        client.pexpire(key, 20)
    deadline = time.monotonic() + 5
    while any(client.exists(key) for key in keys):
        th.assert_true(time.monotonic() < deadline, f"{keys} never expired")
        time.sleep(0.01)


def _lifetimes():
    from mojo.apps.edge.services import deploy

    return [deploy.get_client().ttl(key) for key in (deploy.STATUS_KEY, deploy.TARGET_KEY)]


@th.django_unit_test("a starter whose target or lease ran out queues nothing, and the next sweep starts the attempt once")
def test_starter_that_lost_its_keys(opts):
    from mojo.apps.edge import cronjobs
    from mojo.apps.edge.services import deploy

    target, lease = deploy.TARGET_KEY, deploy.STATUS_KEY
    wrong = []
    for prepare, step in _starters():
        if step in (None, "claim_target"):
            continue  # The target is not written yet, or not read yet.
        holds_lease = step == "publish_orchestrator"
        for lost in ((target,), (target, lease), (lease,)) if holds_lease else ((target,),):
            what = f"{prepare.__name__} at {step} loses {lost}"
            _reset()
            with _configured():
                with _world(GitHub()):
                    act = prepare()
                with _world(GitHub()) as world:
                    def meanwhile():
                        _expire(*lost)
                        _pass_time(minutes=16)
                    with _during(deploy, step, meanwhile):
                        act()
                    row = [one for one in _rows() if one.sha == SHA_A][0]
                    after = (_started(world), row.status, deploy.get_status())
                    noted = [item for item in row.transitions
                             if (item.get("detail") or {}).get("queue")]
                    if (after, noted) != (([], "requested", None), []):
                        wrong.append(f"{what}: left {after}, notes {noted}")
                    cronjobs.reconcile_platform_deployments()
                    cronjobs.reconcile_platform_deployments()
            if _started(world) != [str(row.pk)]:
                wrong.append(f"{what}: then queued {len(world.publishes)}")
    th.assert_eq(wrong, [], "nothing queued without both keys, then one start")


@th.django_unit_test("a starter whose lease somebody else has claimed since leaves it to them")
def test_starter_that_lost_its_claim(opts):
    from mojo.apps.edge.services import deploy

    for prepare, step in _starters():
        if step != "publish_orchestrator":
            continue
        for same in (True, False):
            what = f"{prepare.__name__}, claimed for the same attempt {same}"
            _reset()
            kept = {}
            with _configured():
                with _world(GitHub()):
                    act = prepare()
                other = None if same else _row(SHA_C, "canary", age=60)
                with _world(GitHub()) as world:
                    def claimed():
                        _expire(deploy.STATUS_KEY)
                        row = other or [one for one in _rows() if one.sha == SHA_A][0]
                        deploy.arm_status(row.sha, deployment_id=row.pk)
                        kept["lease"] = deploy.get_status()
                    with _during(deploy, step, claimed):
                        act()
            row = [one for one in _rows() if one.sha == SHA_A][0]
            noted = [item for item in row.transitions if (item.get("detail") or {}).get("queue")]
            th.assert_eq((_started(world), row.status, noted, deploy.get_status()),
                         ([], "requested", [], kept["lease"]), what)


def _maybe_queued():
    """An attempt whose process died while it published. Any job it left has expired."""
    from mojo.apps.edge.services import deploy

    row = _strand(SHA_A, "webhook", "orchestrate_channel", False)
    _pass_time(minutes=16)
    deploy.clear_status(row.pk)
    return row


@th.django_unit_test("an attempt that may have been queued is started again only while its own target is recorded")
def test_resume_needs_the_target(opts):
    from mojo.apps.edge.services import deploy

    for step in ("arm_status", "publish_orchestrator"):
        for expires in (False, True):
            what = f"at {step}, target expired {expires}"
            _reset()
            with _configured(), _world(GitHub()) as world:
                _maybe_queued()
                with _during(deploy, step, lambda: _expire(deploy.TARGET_KEY) if expires else None):
                    resumed = deploy.resume_stranded_target()
            th.assert_eq((resumed, len(world.publishes)), (None, 0) if expires else (SHA_A, 1), what)
            th.assert_eq(bool(deploy.get_status()), not expires, f"{what}: the lease goes with it")


@th.django_unit_test("an attempt that may have been queued is not started again once a newer push is the target")
def test_resume_of_a_replaced_attempt(opts):
    from mojo.apps.edge import cronjobs
    from mojo.apps.edge.services import deploy

    for step in ("arm_status", "publish_orchestrator"):
        _reset()
        kept = {}
        with _configured(), _world(GitHub(sha=SHA_B)) as world:
            _maybe_queued()

            def push():
                kept["row"] = _push(SHA_B, "newer")[1]
                kept["target"] = deploy.get_target()
            with _during(deploy, step, push):
                resumed = deploy.resume_stranded_target()
            th.assert_eq((resumed, deploy.get_target()), (None, kept["target"]),
                         f"at {step}: the push stays the target")
            cronjobs.reconcile_platform_deployments()
            cronjobs.reconcile_platform_deployments()
        th.assert_eq(_started(world), [str(kept["row"].pk)],
                     f"at {step}: only the push is queued, once")


@th.django_unit_test("an attempt that was never queued hands over to a push that arrives while it starts")
def test_push_after_the_lease(opts):
    from mojo.apps.edge import asyncjobs
    from mojo.apps.edge.services import deploy

    for prepare, step in _starters():
        if step != "publish_orchestrator":
            continue
        what = prepare.__name__
        _reset()
        pushed = []
        with _configured():
            with _world(GitHub()):
                act = prepare()
            with _world(GitHub()) as world:
                with _during(deploy, step, lambda: pushed.append(_push(SHA_C, "newer")[1])):
                    act()
                row = [one for one in _rows() if one.sha == SHA_A][0]
                th.assert_eq(_started(world), [str(row.pk)], f"{what}: it is queued")
                asyncjobs.deploy_orchestrate(mock.Mock(
                    payload=world.publishes[0]["payload"], runner_id="one"))
        row.refresh_from_db()
        th.assert_eq((row.status, _started(world)[1:]), ("superseded", [str(pushed[0].pk)]),
                     f"{what}: its job starts the push, once")


@th.django_unit_test("a publish gives the lease and the target their full time")
def test_publish_renews_both_keys(opts):
    from mojo.apps.edge.services import deploy

    _reset()
    with _configured(), _world(GitHub()) as world:
        _maybe_queued()

        def nearly_over():
            for key in (deploy.STATUS_KEY, deploy.TARGET_KEY):
                deploy.get_client().expire(key, 5)
        with _during(deploy, "publish_orchestrator", nearly_over):
            th.assert_eq(deploy.resume_stranded_target(), SHA_A, "it is resumed")
        th.assert_eq(len(world.publishes), 1, "and queued")
    th.assert_true(min(_lifetimes()) > deploy.status_ttl() - 60, f"got {_lifetimes()}")


@th.django_unit_test("Redis failing at the last check gives the claim back and loses nothing")
def test_redis_fails_at_the_last_check(opts):
    import redis
    from mojo.apps.edge import cronjobs
    from mojo.apps.edge.services import deploy

    real = deploy.get_bounded_connection

    @contextlib.contextmanager
    def failing(key, answers, *args, **kwargs):
        with real(*args, **kwargs) as client:
            def fails(*call):
                if key not in call:
                    return client.eval(*call)
                if answers:
                    client.eval(*call)
                raise redis.TimeoutError("slow")
            yield mock.Mock(eval=fails)

    for prepare, step in _starters():
        if step != "publish_orchestrator":
            continue
        for key, answers in ((deploy.TARGET_KEY, False), (deploy.TARGET_KEY, True),
                             (deploy.STATUS_KEY, False), (deploy.STATUS_KEY, True)):
            for expires in (False, True):
                what = f"{prepare.__name__} on {key}, reply lost {answers}, keys expire {expires}"
                _reset()
                with _configured(), contextlib.ExitStack() as broken:
                    with _world(GitHub()):
                        act = prepare()
                    with _world(GitHub()) as world:
                        def breaks():
                            broken.enter_context(mock.patch.object(
                                deploy, "get_bounded_connection",
                                lambda *a, **k: failing(key, answers, *a, **k)))
                        with _during(deploy, step, breaks):
                            try:
                                act()
                            except deploy.DeploymentCoordinationError:
                                pass
                        broken.close()
                        row = [one for one in _rows() if one.sha == SHA_A][0]
                        queued = [item for item in row.transitions
                                  if (item.get("detail") or {}).get("queue")]
                        th.assert_eq(
                            (_started(world), row.status, queued, deploy.get_status()),
                            ([], "requested", [], None), what)
                        if expires:
                            _outage(minutes=16)
                        cronjobs.reconcile_platform_deployments()
                        cronjobs.reconcile_platform_deployments()
                th.assert_eq(_started(world), [str(row.pk)], f"{what}: then started once")


@contextlib.contextmanager
def _between_the_checks(action):
    """Run ``action`` once, after a starter's target was checked and before its lease is."""
    from mojo.apps.edge.services import deploy

    real, pending = deploy.get_bounded_connection, [action]

    @contextlib.contextmanager
    def connection(*args, **kwargs):
        with real(*args, **kwargs) as client:
            def evaluate(script, count, *rest):
                if pending and rest[0] == deploy.STATUS_KEY:
                    pending.pop()()
                return client.eval(script, count, *rest)
            yield mock.Mock(wraps=client, eval=evaluate)
    with mock.patch.object(deploy, "get_bounded_connection", connection):
        yield
    th.assert_eq(pending, [], "the lease was checked, over the bounded connection")


def _queue_notes(row):
    return [item for item in row.transitions if (item.get("detail") or {}).get("queue")]


@th.django_unit_test("no Redis script of a deploy names more than one key, so a cluster runs them all")
def test_scripts_name_one_key(opts):
    import redis
    from mojo.apps.edge.services import deploy

    calls = []
    execute = redis.Redis.execute_command

    def recorded(self, *args, **options):
        if args[0] in ("EVAL", "EVALSHA"):
            calls.append((args[2], args[3]))
        return execute(self, *args, **options)

    def expect(what, act, *keys):
        del calls[:]
        with mock.patch.object(redis.Redis, "execute_command", recorded):
            act()
        th.assert_eq([key for count, key in calls if int(count) != 1], [], f"{what}: {calls}")
        # In this order: the scripts of the renewal or of the last check.
        th.assert_eq([key for _count, key in calls][-len(keys):], list(keys), f"{what}: {calls}")

    both = (deploy.TARGET_KEY, deploy.STATUS_KEY)
    for prepare, step in _starters():
        if step != "publish_orchestrator":
            continue
        _reset()
        with _configured():
            with _world(GitHub()):
                act = prepare()
            with _world(GitHub()) as world:
                expect(prepare.__name__, act, *both)
            row = [one for one in _rows() if one.sha == SHA_A][0]
            th.assert_eq(_started(world), [str(row.pk)], f"{prepare.__name__}: it is queued")
        for renew in (deploy.touch_status, deploy.touch_unstarted):
            for key in both:
                deploy.get_client().expire(key, 5)
            expect(renew.__name__, lambda: renew(row.pk), deploy.STATUS_KEY)
            th.assert_true(min(_lifetimes()) > 5, f"{renew.__name__} renews both: {_lifetimes()}")


@th.django_unit_test("a starter whose lease runs out between the two checks queues nothing, and a later sweep starts it once")
def test_lease_expires_between_the_checks(opts):
    from mojo.apps.edge import cronjobs
    from mojo.apps.edge.services import deploy

    for prepare, step in _starters():
        if step != "publish_orchestrator":
            continue
        what = prepare.__name__
        _reset()
        with _configured():
            with _world(GitHub()):
                act = prepare()
            with _world(GitHub()) as world:
                with _between_the_checks(lambda: _expire(deploy.STATUS_KEY)):
                    act()
                row = [one for one in _rows() if one.sha == SHA_A][0]
                th.assert_eq((_started(world), row.status, _queue_notes(row), deploy.get_status()),
                             ([], "requested", [], None), what)
                _pass_time(minutes=16)
                cronjobs.reconcile_platform_deployments()
                cronjobs.reconcile_platform_deployments()
        th.assert_eq(_started(world), [str(row.pk)], f"{what}: then started once")


@th.django_unit_test("a starter whose lease is claimed between the two checks does not renew it")
def test_lease_claimed_between_the_checks(opts):
    from mojo.apps.edge.services import deploy

    for prepare, step in _starters():
        if step != "publish_orchestrator":
            continue
        for same in (True, False):
            what = f"{prepare.__name__}, claimed for the same attempt {same}"
            _reset()
            kept = {}
            with _configured():
                with _world(GitHub()):
                    act = prepare()
                other = None if same else _row(SHA_C, "canary", age=60)
                with _world(GitHub()) as world:
                    def claimed():
                        _expire(deploy.STATUS_KEY)
                        row = other or [one for one in _rows() if one.sha == SHA_A][0]
                        deploy.arm_status(row.sha, deployment_id=row.pk)
                        kept["lease"] = deploy.get_status()
                        deploy.get_client().expire(deploy.STATUS_KEY, 60)
                    with _between_the_checks(claimed):
                        act()
            row = [one for one in _rows() if one.sha == SHA_A][0]
            th.assert_eq((_started(world), row.status, _queue_notes(row), deploy.get_status()),
                         ([], "requested", [], kept["lease"]), what)
            th.assert_true(0 < _lifetimes()[0] <= 60, f"{what}: its time, got {_lifetimes()}")


@th.django_unit_test("a push that arrives between the two checks is the one deploy that runs")
def test_push_between_the_checks(opts):
    from mojo.apps.edge import asyncjobs
    from mojo.apps.edge.services import deploy

    for prepare, step in _starters():
        if step != "publish_orchestrator":
            continue
        what = prepare.__name__
        _reset()
        pushed = []
        with _configured():
            with _world(GitHub()):
                act = prepare()
            with _world(GitHub()) as world, \
                    mock.patch.object(deploy, "resolve_framework_version", return_value="1.0.0"), \
                    mock.patch.object(asyncjobs, "_publish_deploy_node",
                                      return_value="captured") as told:
                with _between_the_checks(lambda: pushed.append(_push(SHA_C, "newer")[1])):
                    act()
                row = [one for one in _rows() if one.sha == SHA_A][0]
                # The first job hands over, and that queues the second.
                for index in range(2):
                    asyncjobs.deploy_orchestrate(mock.Mock(
                        payload=world.publishes[index]["payload"], runner_id="one"))
        row.refresh_from_db()
        pushed[0].refresh_from_db()
        th.assert_eq(_started(world), [str(row.pk), str(pushed[0].pk)], f"{what}: each once")
        th.assert_eq((row.status, pushed[0].status, told.call_count), ("superseded", "canary", 1),
                     f"{what}: only the push reaches a server")


@th.django_unit_test("a starter that freezes after the checks, past the lease, fails once and tells no server")
def test_freeze_after_the_checks(opts):
    from mojo.apps.edge import asyncjobs, cronjobs
    from mojo.apps.edge.services import deploy, platform_deploy

    real = platform_deploy.transition
    for prepare, step in _starters():
        if step != "publish_orchestrator":
            continue
        what = prepare.__name__
        _reset()
        froze = []

        def late(row_id, status, detail=None, **kwargs):
            if (detail or {}).get("queue") == deploy.QUEUE_PUBLISHING and not froze:
                froze.append(row_id)
                _expire(deploy.STATUS_KEY, deploy.TARGET_KEY)
            return real(row_id, status, detail, **kwargs)
        with _configured():
            with _world(GitHub()):
                act = prepare()
            with _world(GitHub()) as world, \
                    mock.patch.object(asyncjobs, "_publish_deploy_node") as told:
                with mock.patch.object(platform_deploy, "transition", late):
                    act()
                row = [one for one in _rows() if one.sha == SHA_A][0]
                th.assert_eq(_started(world), [str(row.pk)], f"{what}: one job")
                asyncjobs.deploy_orchestrate(mock.Mock(
                    payload=world.publishes[0]["payload"], runner_id="one"))
                row.refresh_from_db()
                th.assert_eq((row.status, platform_deploy.failure_reason(row)),
                             ("failed", "lease_expired_before_start"), what)
                th.assert_eq((world.reports.call_count, told.call_count), (1, 0),
                             f"{what}: one incident, no server told")
                _pass_time(days=1)
                cronjobs.reconcile_platform_deployments()
        tried = [one.pk for one in _rows() if one.sha == SHA_A]
        th.assert_eq((tried, _started(world)), ([row.pk], [str(row.pk)]),
                     f"{what}: a person retries it")


@th.django_unit_test("an attempt that may have been queued is not started again once another attempt at the same commit is the target")
def test_resume_of_an_attempt_that_was_retried(opts):
    from mojo.apps.edge import cronjobs
    from mojo.apps.edge.services import deploy

    for step in ("arm_status", "publish_orchestrator"):
        _reset()
        kept = {}
        with _configured(EDGE_DEPLOY_HEAD_CHECK="off"), _world(GitHub()) as world:
            row = _maybe_queued()

            def retry():
                try:
                    with _dies(deploy, "claim_target", True):
                        deploy.request_deploy(SHA_A, source="admin_retry", retry_of=row)
                except Killed:
                    kept["row"] = _rows()[-1]
                    kept["target"] = deploy.get_target()
            with _during(deploy, step, retry):
                resumed = deploy.resume_stranded_target()
            th.assert_true(kept["row"].pk != row.pk, "the retry is an attempt of its own")
            th.assert_eq((resumed, deploy.get_target(), deploy.get_status()),
                         (None, kept["target"], None), f"at {step}: the retry stays the target")
            cronjobs.reconcile_platform_deployments()
            cronjobs.reconcile_platform_deployments()
        th.assert_eq(_started(world), [str(kept["row"].pk)],
                     f"at {step}: only the retry is queued, once")


@contextlib.contextmanager
def _before_the_target_is_renewed(action):
    """Run ``action`` once, after ``touch_status`` renewed the lease and before the target."""
    from mojo.apps.edge.services import deploy

    real, pending = deploy.get_client, [action]

    def client():
        connection = real()

        def expire(key, seconds):
            if pending and key == deploy.TARGET_KEY:
                pending.pop()()
            return connection.expire(key, seconds)
        return mock.Mock(wraps=connection, expire=expire)
    with mock.patch.object(deploy, "get_client", client):
        yield
    th.assert_eq(pending, [], "the target was renewed")


def _older_deploys():
    """Each way an older deploy can renew the target of a newer one, SHA_B, too late.

    Yields a name and a function. That runs ``act``, which starts the newer attempt,
    while the older deploy stands still with its lease run out.
    """
    from mojo.apps.edge import cronjobs
    from mojo.apps.edge.services import deploy

    def push():
        _expire(deploy.STATUS_KEY, deploy.TARGET_KEY)
        _push(SHA_B, "newer")

    def starter(newer):
        with _during(deploy, "publish_orchestrator", lambda: newer(push)):
            _push(SHA_A, "older")

    def renewal(newer):
        _was_started, older = _push(SHA_A, "older")
        _begin(older.pk)
        with _before_the_target_is_renewed(lambda: newer(push)):
            deploy.touch_status(older.pk)

    def renewal_with_a_push_waiting(newer):
        _was_started, older = _push(SHA_A, "older")
        _begin(older.pk)
        th.assert_eq(_push(SHA_B, "newer")[0], False, "it waits behind the older deploy")

        def sweep():
            _expire(deploy.STATUS_KEY)
            cronjobs.reconcile_platform_deployments()
        with _before_the_target_is_renewed(lambda: newer(sweep)):
            deploy.touch_status(older.pk)
    return starter, renewal, renewal_with_a_push_waiting


@th.django_unit_test("an older deploy that renews a newer one's target late never gets it queued twice")
def test_late_renewal_of_a_newer_target(opts):
    from mojo.apps.edge import cronjobs
    from mojo.apps.edge.services import deploy

    wrong = []
    for older in _older_deploys():
        # What the newer attempt's own starter got done, and what must come of it.
        for state, dies_at, status, incidents in (
                ("queued", None, "unknown", 1),
                ("never queued", "arm_status", "requested", 0),
                ("died while publishing", "orchestrate_channel", "requested", 0)):
            for late in (True, False):
                what = f"{older.__name__}, newer {state}, renewed late {late}"
                _reset()

                def newer(act):
                    with _dies(deploy, dies_at) if dies_at else contextlib.nullcontext():
                        try:
                            act()
                        except Killed:
                            pass
                    for key in (deploy.STATUS_KEY, deploy.TARGET_KEY):
                        deploy.get_client().expire(key, 60)
                    if not late:
                        raise Killed()  # The control: the older deploy never comes back.
                with _configured(EDGE_DEPLOY_HEAD_CHECK="off"), _world(GitHub()) as world:
                    try:
                        older(newer)
                    except Killed:
                        pass
                    lease, target = _lifetimes()
                    th.assert_eq((lease <= 60, target > 60), (True, late),
                                 f"{what}: only the target is renewed, got {lease}, {target}")
                    # The newer attempt's own time runs out.
                    _expire(deploy.STATUS_KEY, *(() if late else (deploy.TARGET_KEY,)))
                    _pass_time(minutes=16)
                    cronjobs.reconcile_platform_deployments()
                    cronjobs.reconcile_platform_deployments()
                row = [one for one in _rows() if one.sha == SHA_B][0]
                got = (_started(world).count(str(row.pk)), row.status,
                       len([call for call in _never_orchestrated(world) if SHA_B in call.args[0]]))
                if got != (1, status, incidents):
                    wrong.append(f"{what}: {got}")
    th.assert_eq(wrong, [], "queued once, and closed with one incident if it never began")


@th.django_unit_test("a renewal whose lease changes hands before the target leaves the new lease alone")
def test_lease_changes_during_a_renewal(opts):
    from mojo.apps.edge.services import deploy

    for target_left in (True, False):
        _reset()
        kept = {}
        with _configured(), _world(GitHub()):
            _was_started, older = _push(SHA_A, "older")

            def changes():
                _expire(deploy.STATUS_KEY, deploy.TARGET_KEY)
                _push(SHA_B, "newer")
                if not target_left:
                    _expire(deploy.TARGET_KEY)
                kept["keys"] = (deploy.get_status(), deploy.get_target())
                deploy.get_client().expire(deploy.STATUS_KEY, 60)
            with _before_the_target_is_renewed(changes):
                deploy.touch_status(older.pk)
        th.assert_eq((deploy.get_status(), deploy.get_target()), kept["keys"],
                     f"target left {target_left}: neither is rewritten or created")
        th.assert_true(0 < _lifetimes()[0] <= 60, f"the lease keeps its time: {_lifetimes()}")


@th.django_unit_test("a push that waits behind a long deploy is kept by its renewals and starts when it ends")
def test_push_waits_behind_a_long_deploy(opts):
    from mojo.apps.edge import asyncjobs
    from mojo.apps.edge.services import deploy

    _reset()
    with _configured(), _world(GitHub()) as world:
        _was_started, running = _push(SHA_A, "running")
        _begin(running.pk)
        _was_started, waiting = _push(SHA_B, "waiting")
        for key in (deploy.STATUS_KEY, deploy.TARGET_KEY):
            deploy.get_client().expire(key, 5)
        th.assert_eq(deploy.touch_status(running.pk), True, "the running deploy renews")
        th.assert_true(min(_lifetimes()) > deploy.status_ttl() - 60, f"got {_lifetimes()}")
        asyncjobs._start_successor(SHA_A, str(running.pk), deploy.get_target())
    th.assert_eq(_started(world), [str(running.pk), str(waiting.pk)], "each is queued once")


@th.django_unit_test("the wait before a retry is the database's time, whatever the servers' clocks say")
def test_retry_wait_ignores_server_clocks(opts):
    from django.utils import timezone
    from mojo.apps.edge.services import deploy, platform_deploy

    real = timezone.now
    # A server with a wrong clock would not see the test's runner as alive.
    roster = mock.patch.object(platform_deploy, "edge_roster", return_value=(["one"], ["one"]))

    def clock(offset):
        return mock.patch.object(timezone, "now", lambda: real() + offset)

    hour = timedelta(hours=1)
    none = timedelta(0)
    for how in ("roster", "publish"):
        for failing, checking in ((-hour, none), (hour, none), (none, -hour), (none, hour),
                                  (hour, -hour), (-hour, hour)):
            what = f"{how}, failed at {failing}, checked at {checking}"
            _reset()
            with _configured(EDGE_DEPLOY_HEAD_CHECK="off"):
                with clock(failing):
                    if how == "roster":
                        _push_without_roster(SHA_A, "a")
                    else:
                        try:
                            with roster, _world(
                                    GitHub(), publish_error=ConnectionError("down")):
                                _push(SHA_A, "a")
                        except deploy.DeploymentCoordinationError:
                            pass
                failure = platform_deploy.failure_reason(_rows()[0])
                th.assert_eq(failure, "roster_unavailable" if how == "roster"
                             else "orchestrator_publish_failed", f"{what}: how it failed")
                _pass_time(minutes=4)
                with clock(checking):
                    early = _sweep()
                th.assert_eq(len(_rows()), 1, f"{what}: not after 4 minutes, got {early.said}")
                _pass_time(minutes=2)
                with clock(checking), roster:
                    due = _sweep()
                th.assert_eq(len(_started(due)), 1, f"{what}: after 6 minutes, got {due.said}")


@th.django_unit_test("deploy timings do not depend on the clock of the server that measures them")
def test_timings_ignore_server_clock(opts):
    from datetime import timedelta

    from django.utils import timezone
    from mojo.apps.edge.services import platform_deploy

    real = timezone.now
    for offset in (timedelta(hours=1), timedelta(hours=-1)):
        _reset()
        with mock.patch.object(platform_deploy, "edge_roster", return_value=(["one"], ["one"])):
            row, _replayed = platform_deploy.create(SHA_A, source="test")
        with mock.patch.object(timezone, "now", lambda: real() + offset):
            running = platform_deploy.serialize(row)["duration_seconds"]
            platform_deploy.transition(row.pk, "verified")
        th.assert_true(0 <= running < 60, f"{offset}: a running deploy's age, got {running}")
        with mock.patch.object(timezone, "now", lambda: real() + offset):
            th.assert_true(platform_deploy.record_engine_restart(row.pk), f"{offset}: recorded")
        row.refresh_from_db()
        spent = row.detail["phases"][-1]["ms"]
        th.assert_true(0 <= spent < 60000, f"{offset}: the restart, got {spent} ms")


@th.django_unit_test("the branch check cannot stop the stale sweep")
def test_failure_is_contained(opts):
    _reset()
    row = _row(SHA_B, "canary", age=60)
    with _configured(EDGE_DEPLOY_HEAD_RETRIES="many"):
        _failed(SHA_A, "coordination_unavailable", age=30)
        world = _sweep()
    row.refresh_from_db()
    th.assert_eq(row.status, "unknown", f"the abandoned attempt is closed, got {world.said}")


@th.django_unit_test("a branch that cannot be read starts nothing, and GitHub's words are not kept")
def test_unreadable_head(opts):
    import requests

    commit = {"type": "commit", "sha": SHA_A}
    for name, github, reason in (
            ("server error", GitHub(status=500), "http_500"),
            ("no such branch", GitHub(status=404), "http_404"),
            ("moved repository", GitHub(status=301), "http_301"),
            ("no access", GitHub(status=403), "http_403"),
            ("rate limit", GitHub(status=429, headers={"retry-after": "60"}), "rate_limited"),
            ("unasked 304", GitHub(status=304), "http_304"),
            ("network", GitHub(status=requests.ConnectionError(SECRET_BODY)), "unreachable"),
            ("not json", GitHub(body=SECRET_BODY), "invalid_response"),
            ("a list", GitHub(body=[SECRET_BODY]), "invalid_response"),
            ("short sha", GitHub(sha=SHA_A[:7]), "invalid_response"),
            ("zero sha", GitHub(sha="0" * 40), "invalid_response"),
            ("trailing newline", GitHub(sha=SHA_A + "\n"), "invalid_response"),
            ("not text", GitHub(sha=7), "invalid_response"),
            ("a tag", GitHub(body={"ref": "refs/heads/main", "object": {
                **commit, "type": "tag"}}), "invalid_response"),
            ("another branch", GitHub(body={
                "ref": "refs/heads/mainline", "object": commit}), "invalid_response")):
        _reset()
        with _configured():
            world = _sweep(github)
        th.assert_eq((_rows(), world.publishes), ([], []), f"{name}: got {world.said}")
        th.assert_eq(_state().get("error"), reason, f"{name}: the recorded reason")
        th.assert_true(SECRET_BODY not in json.dumps(_state()) + world.said,
                       f"{name}: the provider's own text is not stored")


@th.django_unit_test("the check reports not_configured without a repository or a global installation")
def test_not_configured(opts):
    from mojo.apps.github.models import GitHubInstall

    for name, settings in (("no repository", {"EDGE_DEPLOY_REPOSITORY": None}),
                           ("bad repository", {"EDGE_DEPLOY_REPOSITORY": "acme/../x"}),
                           ("no installation", {})):
        _reset()
        if name == "no installation":
            GitHubInstall.objects.filter(group__isnull=True).delete()
        github = GitHub()
        with _configured(**settings):
            _sweep(github)
        th.assert_eq((_state().get("error"), github.calls, _rows()),
                     ("not_configured", [], []), name)

    _reset()
    github = GitHub()
    with _configured(EDGE_DEPLOY_REPOSITORY=None, GITHUB_REPO="acme/fallback"):
        _sweep(github)
    th.assert_true("/repos/acme/fallback/" in github.calls[0].url,
                   f"GITHUB_REPO is the fallback, got {github.calls!r}")


@th.django_unit_test("a 304 keeps the known head, and another branch forgets it")
def test_conditional_read(opts):
    _reset()
    with _configured():
        _sweep(GitHub(headers={"ETag": '"v1"'}))
        _pass_time(minutes=61)
        unchanged = GitHub(status=304)
        world = _sweep(unchanged)
        th.assert_eq(unchanged.calls[0].headers.get("If-None-Match"), '"v1"',
                     "the second read is conditional")
        th.assert_eq((_state()["sha"], _state()["error"], len(_rows())), (SHA_A, None, 1),
                     f"a 304 is a good read, got {world.said}")
    other = GitHub(sha=SHA_B, body={
        "ref": "refs/heads/release/1", "object": {"type": "commit", "sha": SHA_B}})
    with _configured(EDGE_DEPLOY_BRANCH="release/1"):
        _sweep(other)
    th.assert_true(other.calls[0].url.endswith("/git/ref/heads/release/1"),
                   f"the new branch is read at once, got {other.calls!r}")
    th.assert_true("If-None-Match" not in other.calls[0].headers,
                   "main's tag says nothing about another branch")


@th.django_unit_test("GitHub's own pause is honored when it is longer than the interval")
def test_rate_limit_pause(opts):
    import time

    for headers in ({"retry-after": "7200"},
                    {"x-ratelimit-remaining": "0",
                     "x-ratelimit-reset": str(int(time.time()) + 7200)}):
        _reset()
        with _configured():
            _sweep(GitHub(status=403, headers=headers))
            _pass_time(minutes=61)
            early = GitHub()
            _sweep(early)
            _pass_time(minutes=61)
            later = GitHub()
            _sweep(later)
        th.assert_eq((len(early.calls), len(later.calls)), (0, 1), f"{headers!r}")


@th.django_unit_test("EDGE_DEPLOY_HEAD_CHECK sets the interval; an unknown value warns once and means hourly")
def test_interval(opts):
    from mojo.apps.edge.services import deploy_head

    for value, early, due in ((None, {"minutes": 59}, {"minutes": 2}),
                              ("daily", {"hours": 23}, {"minutes": 61}),
                              ("Hourly", {"minutes": 59}, {"minutes": 2}),
                              ("weekly", {"minutes": 59}, {"minutes": 2})):
        _reset()
        github = GitHub()
        settings = {} if value is None else {"EDGE_DEPLOY_HEAD_CHECK": value}
        deploy_head._warned.clear()
        with _configured(**settings), \
                mock.patch.object(deploy_head.logger, "warning") as warned:
            _sweep(github)
            _pass_time(**early)
            _sweep(github)
            th.assert_eq(len(github.calls), 1, f"{value}: read once within the interval")
            _pass_time(**due)
            _sweep(github)
            th.assert_eq(len(github.calls), 2, f"{value}: read again after it")
        th.assert_eq(warned.call_count, int(value == "weekly"), f"{value}: warnings")

    _reset()
    github = GitHub()
    with _configured(EDGE_DEPLOY_HEAD_CHECK="off"):
        _sweep(github)
        _pass_time(days=3)
        _sweep(github)
    th.assert_eq((github.calls, _rows()), ([], []), "off never reads and requests nothing")


@th.django_unit_test("with no setting, the branch is checked only where a webhook secret is configured")
def test_default_follows_the_webhook(opts):
    from mojo.apps.account.models import Setting

    for name, settings, check in (
            ("no webhook", {"GITHUB_WEBHOOK_SECRET": None}, "off"),
            ("empty secret", {"GITHUB_WEBHOOK_SECRET": ""}, "off"),
            ("webhook", {}, "hourly"),
            ("webhook, set to off", {"EDGE_DEPLOY_HEAD_CHECK": "off"}, "off"),
            ("no webhook, set to daily", {
                "GITHUB_WEBHOOK_SECRET": None, "EDGE_DEPLOY_HEAD_CHECK": "daily"}, "daily"),
            ("no webhook, set to hourly", {
                "GITHUB_WEBHOOK_SECRET": None, "EDGE_DEPLOY_HEAD_CHECK": "hourly"}, "hourly")):
        _reset()
        github = GitHub()
        with _configured(**settings):
            said = _status()["check"]
            _sweep(github)
        reads = int(check != "off")
        th.assert_eq((said, len(github.calls), len(_rows())), (check, reads, reads), name)

    # The receiver also accepts a secret kept in the database.
    _reset()
    Setting.set("GITHUB_WEBHOOK_SECRET", "configured")
    try:
        with _configured(GITHUB_WEBHOOK_SECRET=None):
            th.assert_eq(_status()["check"], "hourly", "a secret in the database counts")
    finally:
        setting = Setting.objects.filter(key="GITHUB_WEBHOOK_SECRET", group=None).first()
        setting.remove_from_cache()
        setting.delete()


@th.django_unit_test("a database Setting row cannot redirect the branch, the repository or the check")
def test_database_settings_are_ignored(opts):
    from mojo.apps.account.models import Setting

    rows = {"EDGE_DEPLOY_BRANCH": "evil", "EDGE_DEPLOY_REPOSITORY": "evil/repo",
            "GITHUB_REPO": "evil/repo", "EDGE_DEPLOY_HEAD_CHECK": "off",
            "EDGE_DEPLOY_HEAD_SOURCE": "git"}
    _reset()
    github = GitHub()
    try:
        for name, value in rows.items():
            Setting.set(name, value)
        with _configured():
            _sweep(github)
    finally:
        for name in rows:
            setting = Setting.objects.filter(key=name, group=None).first()
            if setting:
                setting.remove_from_cache()
                setting.delete()
    th.assert_eq([call.url for call in github.calls],
                 ["https://api.github.com/repos/acme/api/git/ref/heads/main"],
                 "only the settings file decides")


@th.django_unit_test("the git reader asks the checkout's origin for exactly one branch")
def test_git_reader(opts):
    import os
    import subprocess
    import tempfile

    from django.conf import settings as dj_settings
    from mojo.apps.edge.services import deploy_head

    def git(*args, cwd):
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
            cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()

    root = dj_settings.PROJECT_ROOT
    with tempfile.TemporaryDirectory() as base:
        origin, checkout = os.path.join(base, "origin"), os.path.join(base, "checkout")
        os.mkdir(origin)
        git("init", "-q", "-b", "main", cwd=origin)
        git("commit", "-q", "--allow-empty", "-m", "one", cwd=origin)
        git("clone", "-q", origin, checkout, cwd=base)
        git("commit", "-q", "--allow-empty", "-m", "two", cwd=origin)
        newest = git("rev-parse", "HEAD", cwd=origin)
        git("branch", "x/main", "HEAD~1", cwd=origin)
        try:
            dj_settings.PROJECT_ROOT = checkout
            with _configured(EDGE_DEPLOY_HEAD_SOURCE="git"):
                head = deploy_head.read_branch_head()
                th.assert_eq((head.ok, head.sha, head.reader), (True, newest, "git"),
                             f"the remote's head, not the checkout's, got {head!r}")
            with _configured(EDGE_DEPLOY_HEAD_SOURCE="git", EDGE_DEPLOY_BRANCH="gone"):
                head = deploy_head.read_branch_head()
                th.assert_eq((head.ok, head.reason), (False, "git_failed"), f"got {head!r}")
        finally:
            dj_settings.PROJECT_ROOT = root


def _command(github, *args):
    """Run ``manage.py deploy_request``. Returns (exit code, printed JSON, world)."""
    import io
    from mojo.apps.edge.management.commands import deploy_request

    out, code = io.StringIO(), 0
    declare_edge_runner()
    with _world(github) as world:
        try:
            deploy_request.Command(stdout=out, stderr=io.StringIO()).run_from_argv(
                ["manage.py", "deploy_request", *args])
        except SystemExit as err:
            code = err.code or 0
    return code, json.loads(out.getvalue()), world


@th.django_unit_test("deploy_request --head deploys the newest commit even when the check is off")
def test_command_head(opts):
    _reset()
    with _configured(EDGE_DEPLOY_HEAD_CHECK="off"):
        code, said, world = _command(GitHub(sha=SHA_B), "--head", "--idempotency-key", "k")
        th.assert_eq((code, said["result"], said["sha"], said["source"], len(world.publishes)),
                     (0, "started", SHA_B, "operator_cli", 1), f"got {said!r}")
        code, said, world = _command(GitHub(sha=SHA_B), "--head", "--idempotency-key", "k")
    th.assert_eq((code, said["result"], world.publishes), (0, "replayed", []), f"got {said!r}")


@th.django_unit_test("deploy_request --head exits 3 and starts nothing when the head is unreadable or already overtaken")
def test_command_head_unavailable(opts):
    from mojo.apps.edge.services import deploy

    _reset()
    with _configured():
        code, said, world = _command(GitHub(status=500), "--head")
        th.assert_eq((code, said["result"], said["reason"], said["deployment"], _rows()),
                     (3, "unavailable", "http_500", None, []), f"got {said!r}")
        racing = GitHub(sha=SHA_A, before=lambda: deploy.request_deploy(
            SHA_B, source="github", source_delivery="d-5"))
        code, said, world = _command(racing, "--head")
    th.assert_eq((code, said["reason"], [row.sha for row in _rows()]),
                 (3, "newer_request", [SHA_B]), f"got {said!r}")


@th.django_unit_test("deploy_request --head never replaces a push that arrives while it is being requested")
def test_command_head_refused(opts):
    from mojo.apps.edge.services import deploy, platform_deploy

    for moment in ((platform_deploy, "edge_roster"), (deploy, "set_target")):
        _reset()
        with _configured(), _during(*moment, lambda: _push(SHA_B, "newer")):
            code, said, world = _command(GitHub(sha=SHA_A), "--head")
        th.assert_eq((code, said["result"], said["reason"], said["deployment"]),
                     (3, "unavailable", "newer_request", None), f"{moment[1]}: got {said!r}")
        th.assert_eq(([row.sha for row in _rows()], deploy.get_target()["sha"],
                      len(world.publishes)), ([SHA_B], SHA_B, 1), f"{moment[1]}: only SHA_B")


@th.django_unit_test("deploy_request --head changes nothing when Redis cannot be read")
def test_command_head_without_redis(opts):
    from mojo.apps.edge.services import deploy

    _reset()
    deploy.get_client().rpush(deploy.TARGET_KEY, "not a string")
    try:
        with _configured():
            code, said, world = _command(GitHub(), "--head")
    finally:
        deploy.get_client().delete(deploy.TARGET_KEY)
    th.assert_eq((code, said["reason"], said["deployment"], _rows(), world.publishes),
                 (3, "coordination_unavailable", None, [], []), f"got {said!r}")


def _lag_reports(world):
    return [call for call in world.reports.mock_calls
            if call.kwargs.get("category") == "edge_deploy_lag"]


@th.django_unit_test("one incident per commit once the fleet is late, linked to its attempt")
def test_lag_incident(opts):
    _reset()
    _row(SHA_B, "converged", age=5000)
    with _configured():
        _sweep()
        _finish(_rows()[-1], "failed")
        _pass_time(minutes=119)
        world = _sweep()
        th.assert_eq(_lag_reports(world), [], f"not late yet, got {world.said}")
        _pass_time(minutes=2)
        world = _sweep()
        filed = _lag_reports(world)
        th.assert_eq(len(filed), 1, f"late now, got {world.said}")
        text = filed[0].args[0]
        th.assert_true(SHA_A in text and SHA_B in text and "failed" in text,
                       f"it names the commit, what is serving and the last result, got {text}")
        row = _rows()[-1]
        th.assert_eq((row.sha, bool(row.links.get("lag_incident")),
                      len(row.links.get("incident_events") or [])), (SHA_A, True, 1),
                     "the attempt links the incident")
        _pass_time(days=1)
        world = _sweep()
    th.assert_eq(_lag_reports(world), [], "and it is filed once")


@th.django_unit_test("a dead canary is not retried, and its lag is reported")
def test_dead_canary(opts):
    _reset()
    _row(SHA_B, "converged", age=5000)
    _failed(SHA_A, "node_reported_failed", age=125, source="github")
    with _configured():
        world = _sweep()
    th.assert_eq((len(_rows()), world.publishes, len(_lag_reports(world))), (2, [], 1),
                 f"a person has to look, got {world.said}")


@th.django_unit_test("a commit that is serving under its short id is not late")
def test_no_lag_for_short_id(opts):
    _reset()
    _row(SHA_C[:7], "converged", age=5000)
    with _configured():
        world = _sweep(GitHub(sha=SHA_C))
        _pass_time(days=2)
        world = _sweep(GitHub(sha=SHA_C))
        th.assert_eq((_lag_reports(world), _status()["lag_seconds"]), ([], 0),
                     f"got {world.said}")


@th.django_unit_test("a head read before the newest push is not used to call the fleet late")
def test_older_read_is_not_late(opts):
    _reset()
    with _configured():
        _sweep(GitHub(sha=SHA_A))
        _finish(_rows()[-1], "converged")
        _pass_time(minutes=30)
        # The webhook delivers the next push, and it goes live.
        _row(SHA_B, "converged")
        said = _status()
        th.assert_eq((said["desired"], said["lag_seconds"], said["overdue"]),
                     ({"sha": SHA_B, "from": "recorded"}, 0, False),
                     f"the fleet is ahead of the last read, got {said!r}")


@th.django_unit_test("the lag clock starts at the commit's first attempt, not its latest retry")
def test_lag_counts_from_first_attempt(opts):
    _reset()
    _row(SHA_A, "converged", age=9000)
    _row(SHA_B, "converged", age=5000)
    _failed(SHA_A, "node_reported_failed", age=90)
    _failed(SHA_A, "node_reported_failed", age=10)
    with _configured(EDGE_DEPLOY_HEAD_CHECK="off"):
        said = _status()
    th.assert_eq(said["lag_seconds"] // 60, 90,
                 f"nor at an attempt before the one that is serving, got {said!r}")


@th.django_unit_test("the default lag limit follows the check, and EDGE_DEPLOY_LAG_SLA overrides it")
def test_lag_limit(opts):
    _reset()
    for settings, seconds in (
            ({}, 7200), ({"EDGE_DEPLOY_HEAD_CHECK": "daily"}, 90000),
            ({"EDGE_DEPLOY_HEAD_CHECK": "off"}, 7200),
            ({"EDGE_DEPLOY_HEAD_CHECK": "daily", "EDGE_DEPLOY_LAG_SLA": 600}, 600)):
        with _configured(**settings):
            th.assert_eq(_status()["sla_seconds"], seconds, f"{settings!r}")

    _row(SHA_B, "converged", age=5000)
    _failed(SHA_A, "node_reported_failed", age=11)
    with _configured(EDGE_DEPLOY_LAG_SLA=600):
        th.assert_eq(len(_lag_reports(_sweep())), 1, "the override is what the alert uses")


@th.django_unit_test("with the check off, a recorded deploy that never converged is still reported")
def test_lag_with_check_off(opts):
    _reset()
    _row(SHA_B, "converged", age=5000)
    _failed(SHA_A, "fleet_node_failed", age=121)
    github = GitHub()
    with _configured(EDGE_DEPLOY_HEAD_CHECK="off"):
        said = _status()
        world = _sweep(github)
        again = _sweep(github)
    th.assert_eq((said["check"], said["head"], said["next_check"], said["desired"]),
                 ("off", None, None, {"sha": SHA_A, "from": "recorded"}), f"got {said!r}")
    th.assert_eq((len(_lag_reports(world)), _lag_reports(again), github.calls), (1, [], []),
                 "reported once, with no read")


@th.django_unit_test("a branch that stays unreadable is reported once per outage")
def test_unreadable_incident(opts):
    _reset()
    _row(SHA_A, "converged", age=5000)
    broken = GitHub(status=500)
    filed = []
    with _configured():
        for minutes in (0, 61, 58, 3, 61, 600):
            _pass_time(minutes=minutes)
            filed.append(len(_lag_reports(_sweep(broken))))
        th.assert_eq(filed, [0, 0, 0, 1, 0, 0], "once, after two hours")
        _pass_time(minutes=61)
        world = _sweep(broken)
        th.assert_eq(_lag_reports(world), [], "the same outage")
        _pass_time(minutes=61)
        _sweep(GitHub())
        for minutes in (61, 121):
            _pass_time(minutes=minutes)
            world = _sweep(broken)
        th.assert_eq(len(_lag_reports(world)), 1, "a new outage after a good read")
    text = _lag_reports(world)[0].args[0]
    th.assert_true("http_500" in text and SECRET_BODY not in text, f"got {text}")


@th.django_unit_test("a project that never deployed here gets no incident for an unconfigured check")
def test_unused_deploy_plane_is_quiet(opts):
    _reset()
    with _configured(EDGE_DEPLOY_REPOSITORY=None):
        _sweep()
        _pass_time(days=3)
        world = _sweep()
    th.assert_eq(_lag_reports(world), [], f"got {world.said}")


def _status():
    from mojo.apps.edge.services import deploy_head

    return deploy_head.lag_status()


@th.django_unit_test("the lag report says what should run, what each server runs, and when the branch is read next")
def test_lag_report(opts):
    from mojo.apps.edge.services import deploy
    from mojo.apps.jobs.manager import JobManager

    _reset()
    _row(SHA_B, "converged", age=5000)
    asked = []

    def answer(self, runner, func, data=None, timeout=None, **kwargs):
        asked.append((runner, func, timeout))
        return {"status": "success", "result": {
            "platform_sha": SHA_B, "platform_deployment": "d", "pools": {"x": 1}}}

    with _configured():
        _sweep()
        _pass_time(minutes=20)
        before = [(row.pk, row.modified, row.node_evidence) for row in _rows()], _state()
        with mock.patch.object(JobManager, "execute_on_runner", answer):
            said = _status()
            code, printed, _world_ = _command(GitHub(), "--status")
        after = [(row.pk, row.modified, row.node_evidence) for row in _rows()], _state()
    json.dumps(said)
    th.assert_eq(
        (said["check"], said["reader"], said["repository"], said["branch"], said["overdue"]),
        ("hourly", "github_app", "acme/api", "main", False), f"got {said!r}")
    th.assert_eq((said["head"]["sha"], said["head"]["error"], said["desired"]),
                 (SHA_A, None, {"sha": SHA_A, "from": "branch"}), f"got {said!r}")
    th.assert_eq((said["attempt"]["sha"], said["attempt"]["source"],
                  said["attempt"]["status"], said["serving"]["sha"]),
                 (SHA_A, "github_reconcile", "requested", SHA_B), f"got {said!r}")
    th.assert_true(said["attempt"]["changed"], "the last transition is dated")
    th.assert_eq(said["lag_seconds"] // 60, 20, "counted from the first attempt")
    th.assert_eq(said["nodes"], [{"runner": "edge-test-engine", "sha": SHA_B,
                                  "deployment": "d"}], "what each live server runs")
    th.assert_true(asked and all(item[2] <= 1.0 for item in asked), "servers get a second")
    th.assert_true(said["next_check"] > _state()["checked_at"], "the next read is dated")
    th.assert_eq(after, before, "reading the report changes nothing")
    th.assert_eq((code, printed["lag"]["head"]["sha"]), (0, SHA_A), "--status shows it")
    deploy.get_client().delete(deploy.TARGET_KEY, deploy.STATUS_KEY)


@th.django_unit_test("the lag report still answers when Redis cannot be read or no server is up")
def test_lag_report_degraded(opts):
    from mojo.apps.edge.services import deploy
    from mojo.apps.jobs.keys import JobKeys

    _reset()
    _failed(SHA_A, "node_reported_failed", age=30)
    client = deploy.get_client()
    client.rpush(STATE_KEY, "not a string")
    client.delete(JobKeys().runner_registry("edge"))
    try:
        with _configured():
            said = _status()
    finally:
        client.delete(STATE_KEY)
    th.assert_eq((said["head"]["error"], said["nodes"], said["desired"]["sha"]),
                 ("coordination_unavailable", [], SHA_A), f"got {said!r}")


@th.django_unit_test("the Admin overview and the Assistant both carry the lag report")
def test_lag_in_overview_and_assistant(opts):
    from mojo.apps.account.models import User
    from mojo.apps.assistant.services.tools.cloud import reads

    _reset()
    for index in range(20):
        _row(f"{index:02d}" * 20, "converged", age=100 + index)
    _failed(SHA_A, "node_reported_failed", age=30)
    root = User(username="lag-root", is_superuser=True, is_active=True)
    with _configured(EDGE_DEPLOY_HEAD_CHECK="off"):
        said = reads._tool_get_platform_overview({"sections": ["deployments"]}, root)
    data = said["sections"]["deployments"]["data"]
    lag = data["lag"]
    th.assert_eq((lag["desired"]["sha"], lag["attempt"]["reason"], lag["node_count"],
                  lag["nodes"][0]["runner"]),
                 (SHA_A, "node_reported_failed", 1, "edge-test-engine"), f"got {lag!r}")
    th.assert_eq(len(data["items"]), 20, "the report does not push attempts out")
