"""Request a fleet deploy from a shell, for when HTTP ingress is down.

    manage.py deploy_request --status
    manage.py deploy_request --sha <7-40 hex> [--idempotency-key <key>]
    manage.py deploy_request --head [--idempotency-key <key>]

``--head`` reads the deploy branch's newest commit now, whatever
``EDGE_DEPLOY_HEAD_CHECK`` says, and requests that. Both forms enter through ``deploy.request_deploy``, the same path as the GitHub
webhook and ``POST /api/edge/deploy``, so coordination, the canary and the
migration lock all apply. It edits no file and takes no free-form argument, which
makes it safe to run through ``aws ssm send-command``. ``--status`` only reads.

Prints one JSON object. Exit codes: 0 the request was started, recorded behind a
running deploy, or replayed; 2 the call was wrong and nothing changed; 3 the
deploy could not be coordinated, or the branch could not be read. On 3
``deployment`` names the durable attempt, when one was recorded.
"""
import getpass
import json
import os
import sys
import uuid

import redis as redis_lib
from django.core.management.base import BaseCommand, CommandError

from mojo.apps.edge.models import PlatformDeployment
from mojo.apps.edge.services import deploy
from mojo.apps.edge.services import deploy_head
from mojo.apps.edge.services import platform_deploy

SOURCE = "operator_cli"
EXIT_USAGE = 2
EXIT_UNAVAILABLE = 3
MAX_ACTIVE = 10


def _account():
    try:
        return getpass.getuser()
    except (KeyError, OSError):
        # An account with no passwd entry, as in some containers.
        return str(os.getuid())


def _describe(row):
    if row is None:
        return None
    return {
        "deployment": str(row.pk), "sha": row.sha, "status": row.status,
        "source": row.source, "actor": row.actor,
        "created": row.created.isoformat(),
        "finished": row.finished.isoformat() if row.finished else None,
        "reason": platform_deploy.failure_reason(row),
    }


class Command(BaseCommand):
    help = (
        "Request a fleet deploy of one commit (--sha) or of the deploy branch's "
        "newest (--head), or show what is running (--status). Exit 3 means the "
        "deploy could not be coordinated or the branch could not be read."
    )

    def add_arguments(self, parser):
        action = parser.add_mutually_exclusive_group(required=True)
        action.add_argument("--sha", help="The commit to deploy, 7-40 hex characters.")
        action.add_argument(
            "--head", action="store_true",
            help="Deploy the newest commit of the deploy branch, read now.")
        action.add_argument(
            "--status", action="store_true",
            help="Show the running and latest deploys. Starts nothing.")
        parser.add_argument(
            "--idempotency-key", default=None,
            help="Repeat a request safely: the same key and commit replay one attempt.")

    def handle(self, *args, **options):
        key = options["idempotency_key"]
        if options["status"]:
            if key:
                raise CommandError(
                    "--idempotency-key needs --sha or --head", returncode=EXIT_USAGE)
            return self._status()
        if options["head"]:
            return self._request_head(key)
        return self._request(options["sha"].strip().lower(), key)

    def _print(self, **result):
        self.stdout.write(json.dumps(result))

    def _request_head(self, key):
        known = PlatformDeployment.objects.count()
        head = deploy_head.read_branch_head()
        reason = head.reason
        if head.ok and PlatformDeployment.objects.count() != known:
            # Perhaps a newer push. The last request wins, so do not follow it.
            reason = "newer_request"
        if reason:
            return self._unavailable(head.sha, None, reason=reason)
        return self._request(head.sha, key)

    def _request(self, sha, key):
        if not deploy.is_valid_sha(sha):
            raise CommandError(
                "--sha must be 7-40 hex characters", returncode=EXIT_USAGE)
        # A key of our own is what finds the attempt again when the request fails.
        key = key or str(uuid.uuid4())
        earlier = self._attempt(sha, key)
        if earlier and earlier.sha != sha:
            raise CommandError(
                f"--idempotency-key was already used for {earlier.sha}",
                returncode=EXIT_USAGE)
        try:
            started = deploy.request_deploy(
                sha, actor=f"cli:{_account()}", source=SOURCE, idempotency_key=key)
        except deploy.COORDINATION_ERRORS:
            # The provider's own text can carry a connection string; the row's
            # reason says as much as an operator needs.
            return self._unavailable(sha, self._attempt(sha, key))
        row = self._attempt(sha, key)
        if platform_deploy.failure_reason(row) in platform_deploy.COORDINATION_FAILURES:
            return self._unavailable(sha, row)
        self._print(
            result="replayed" if earlier else "started" if started else "recorded",
            **_describe(row))

    def _attempt(self, sha, key):
        return PlatformDeployment.objects.filter(
            request_key=platform_deploy.request_key(SOURCE, sha, key)).first()

    def _unavailable(self, sha, row, reason=None):
        self._print(**{
            "result": "unavailable", "sha": sha, "deployment": None,
            "status": None, "reason": reason, **(_describe(row) or {})})
        sys.exit(EXIT_UNAVAILABLE)

    def _status(self):
        coordination, target, lease = "ok", None, None
        try:
            target, lease = deploy.get_target(), deploy.get_status()
        except (redis_lib.RedisError, OSError):
            coordination = "unavailable"
        rows = PlatformDeployment.objects.order_by("-created")
        active = rows.filter(status__in=PlatformDeployment.ACTIVE_STATUSES)
        self._print(
            branch=deploy.deploy_branch(), coordination=coordination,
            target=target, lease=lease,
            active=[_describe(row) for row in active[:MAX_ACTIVE]],
            latest=_describe(rows.first()),
            converged=_describe(platform_deploy.last_converged_deployment()))
