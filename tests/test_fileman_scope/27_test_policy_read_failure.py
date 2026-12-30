"""A bucket policy that can't be read is not "no policy" (maestro #15726).

The public/private switch took every S3 error on the policy read as "this
bucket has no policy". Going public then replaced the owner's whole policy, and
going private saved "private" with the public rule still in the bucket. Only
`NoSuchBucketPolicy` means there is no policy; any other failed read writes
nothing and saves nothing.

The unit tests use a fake S3 client. The REST tests use the real boto3 client
against a local fake S3 server. No patch of production code, no AWS reached.
Only `AccessDenied` goes over REST: boto3 retries the other codes for seconds.
"""

TESTIT_TIER = "bug"

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from botocore.exceptions import ClientError

from testit import helpers as th
from testit.helpers import assert_eq, assert_true


PREFIX = "fm_polread_"
PASSWORD = "fm-polread-pass-99!"
MEMBER = "fm_polread_member"   # `files` in the group
BUCKET = "fm-polread-bucket"
RAW_TEXT = "raw-provider-text"
HINT = "The storage credentials need permission to read the bucket policy (s3:GetBucketPolicy)."

STATUS = {
    "AccessDenied": 403, "InvalidAccessKeyId": 403, "SlowDown": 503, "InternalError": 500,
    "NoSuchBucket": 404, "NoSuchPolicy": 404, "404": 404, "NotImplemented": 501,
    "NoSuchBucketPolicy": 404,
}
FAILED_READS = ["AccessDenied", "SlowDown", "InternalError", "NoSuchBucket", "NoSuchPolicy",
                "404", "NotImplemented"]
RETRYABLE = ("SlowDown", "InternalError")
SWITCHES = ("make_path_public", "make_path_private")

OWNER_RULE = {
    "Sid": "OwnerDeny", "Effect": "Deny", "Principal": "*", "Action": "s3:DeleteObject",
    "Resource": f"arn:aws:s3:::{BUCKET}/*",
}


def _public_rule(folder_path):
    return {
        "Sid": "AllowPublicReadForPrefix_" + folder_path.replace("/", "_"),
        "Effect": "Allow", "Principal": "*", "Action": "s3:GetObject",
        "Resource": f"arn:aws:s3:::{BUCKET}/{folder_path}*",
    }


def _policy(*statements):
    return json.dumps({"Version": "2012-10-17", "Statement": list(statements)})


def _sids(policy_text):
    return [row["Sid"] for row in json.loads(policy_text)["Statement"]]


# ---------------------------------------------------------------------------
# Fake S3: a client for the unit tests, a server for the REST tests.
# ---------------------------------------------------------------------------

def _client_error(code, operation):
    return ClientError(
        {"Error": {"Code": code, "Message": RAW_TEXT},
         "ResponseMetadata": {"HTTPStatusCode": STATUS[code]}}, operation)


class _Client:
    def __init__(self, policy_text=None, read_error=None, write_error=None):
        self.policy_text = policy_text
        self.read_error = read_error and _client_error(read_error, "GetBucketPolicy")
        self.write_error = write_error and _client_error(write_error, "PutBucketPolicy")
        self.sent = []

    def get_bucket_policy(self, **kwargs):
        if self.read_error:
            raise self.read_error
        if self.policy_text is None:
            raise _client_error("NoSuchBucketPolicy", "GetBucketPolicy")
        return {"Policy": self.policy_text}

    def put_bucket_policy(self, **kwargs):
        self.sent.append(kwargs["Policy"])
        if self.write_error:
            raise self.write_error


class _FakeS3(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _send(self, status, body=b""):
        self.send_response(status)
        self.send_header("Content-Type", "application/xml")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _error(self, code):
        self._send(STATUS[code], (f"<Error><Code>{code}</Code>"
                                  f"<Message>{RAW_TEXT}</Message></Error>").encode())

    def _is_policy(self):
        query = self.path.partition("?")[2]
        return "policy" in [part.partition("=")[0] for part in query.split("&")]

    def do_GET(self):
        if not self._is_policy():
            # Public Access Block: denied, so the audit after a public save
            # stops here instead of asking the real AWS account.
            return self._error("AccessDenied")
        self.server.reads += 1
        if self.server.read_error:
            return self._error(self.server.read_error)
        if self.server.policy_text is None:
            return self._error("NoSuchBucketPolicy")
        self._send(200, self.server.policy_text.encode())

    def do_PUT(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        self.server.sent.append(body)
        self.server.policy_text = body
        self._send(204)

    def do_HEAD(self):
        self._send(200)


def _hold(opts, policy_text, read_error=None):
    opts.s3.policy_text = policy_text
    opts.s3.read_error = read_error
    opts.s3.sent = []
    opts.s3.reads = 0


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _clear():
    from mojo.apps.account.models import Group, GroupMember, User
    from mojo.apps.fileman.models import FileManager

    FileManager.objects.filter(name__startswith=PREFIX).delete()
    GroupMember.objects.filter(group__name__startswith=PREFIX).delete()
    Group.objects.filter(name__startswith=PREFIX).delete()
    User.objects.filter(username=MEMBER).delete()


@th.django_unit_setup()
@th.requires_app("mojo.apps.fileman")
def setup_policy_read_failure(opts):
    from mojo.apps.account.models import Group, User
    from mojo.decorators.limits import clear_rate_limits

    clear_rate_limits(ip="127.0.0.1")
    _clear()
    member = User(username=MEMBER, email=f"{MEMBER}@example.com")
    member.save()
    member.is_email_verified = True
    member.save_password(PASSWORD)
    member.save()
    group = Group(name=f"{PREFIX}g")
    group.save()
    gm = group.add_member(member)
    gm.add_permission("files")
    gm.save()
    opts.group_id = group.id

    opts.s3 = ThreadingHTTPServer(("127.0.0.1", 0), _FakeS3)
    opts.s3.daemon_threads = True
    _hold(opts, None)
    threading.Thread(target=opts.s3.serve_forever, daemon=True).start()
    opts.endpoint = f"http://127.0.0.1:{opts.s3.server_port}"


def _settings(opts):
    return {"aws_key": "AKIAFMPOLREADFAKE", "aws_secret": "fm-polread-fake-secret",
            "aws_region": "us-east-1", "endpoint_url": opts.endpoint}


def _manager(opts, name, is_public):
    """An unsaved S3 manager with its own (fake) key and the local endpoint."""
    from mojo.apps.fileman.models import FileManager

    manager = FileManager(
        name=f"{PREFIX}{name}", backend_type="s3", backend_url=f"s3://{BUCKET}/{name}",
        group_id=opts.group_id, is_active=True, is_public=is_public)
    manager.set_secrets(_settings(opts))
    return manager


def _login(opts):
    opts.client.logout()
    assert_true(opts.client.login(MEMBER, PASSWORD), "the member login must succeed")


def _create(opts, name, is_public):
    # `endpoint_url` is only read inside `settings`; as a flat field it is
    # ignored and the save would go to the real AWS.
    return opts.client.post("/api/fileman/manager", {
        "name": f"{PREFIX}{name}", "group": opts.group_id, "backend_type": "s3",
        "backend_url": f"s3://{BUCKET}/{name}", "is_public": is_public, "settings": _settings(opts)})


def _row(name):
    from mojo.apps.fileman.models import FileManager

    return FileManager.objects.filter(name=f"{PREFIX}{name}").first()


def _assert_denied(resp, label):
    assert_eq(resp.status_code, 400,
              f"{label}: a denied policy read must answer 400, got {resp.status_code}: {resp.response}")
    error = str(resp.response.get("error", ""))
    assert_true("(AccessDenied)" in error and HINT in error,
                f"{label}: the error must name the refusal and the missing permission: {error}")
    assert_true(RAW_TEXT not in str(resp.response),
                f"{label}: the raw provider text must not reach the caller: {resp.response}")


def _save_hook(opts, created, is_public, client):
    """Run the pre-save policy hook with `client` as the manager's S3 client.

    A create builds a new backend, so the client is put in the shared client
    cache under this manager's own key and taken out again.
    """
    from mojo import errors as me
    from mojo.apps.fileman.backends import s3

    manager = _manager(opts, "hook", is_public)
    key = manager.backend._client_cache_key()
    held = s3._S3_CLIENT_CACHE.get(key)
    s3._S3_CLIENT_CACHE[key] = (None, client)
    try:
        manager._apply_bucket_policy_before_save(["is_public"], created=created)
    except me.MojoException as exc:
        return exc
    finally:
        s3._S3_CLIENT_CACHE.pop(key, None)
        if held is not None:
            s3._S3_CLIENT_CACHE[key] = held
    return None


# ---------------------------------------------------------------------------
# Red first
# ---------------------------------------------------------------------------

@th.django_unit_test("a. a failed policy read raises and writes nothing")
def test_failed_read_never_writes(opts):
    from mojo.apps.fileman.backends.s3 import S3StorageBackend

    for method in SWITCHES:
        for code in FAILED_READS:
            backend = object.__new__(S3StorageBackend)
            backend.bucket_name = BUCKET
            backend.folder_path = "unit/"
            backend._client = _Client(read_error=code)
            error = None
            try:
                getattr(backend, method)()
            except Exception as exc:
                error = exc
            assert_eq(backend._client.sent, [], f"{method} after {code} must not write a policy")
            assert_true(error is backend._client.read_error,
                        f"{method} must raise the {code} error it got, got {error!r}")


@th.django_unit_test("b. the save hook answers 502 or 400 and names a missing read permission")
def test_save_hook_answers(opts):
    for created in (True, False):
        for is_public in (True, False):
            label = f"{'create' if created else 'update'} is_public={is_public}"
            for code in FAILED_READS + ["InvalidAccessKeyId"]:
                client = _Client(read_error=code)
                error = _save_hook(opts, created, is_public, client)
                assert_true(error is not None, f"{label}: {code} on the read must refuse the save")
                assert_eq(error.status, 502 if code in RETRYABLE else 400,
                          f"{label}: wrong status for {code}")
                assert_true(f"({code})" in error.reason, f"{label}: {code} is not named: {error.reason}")
                assert_eq(HINT in error.reason, code == "AccessDenied",
                          f"{label}: the permission hint is for a denied read only, {code}: {error.reason}")
                assert_eq(client.sent, [], f"{label}: {code} must not write a policy")

            rows = [OWNER_RULE] if is_public else [OWNER_RULE, _public_rule(_manager(opts, "hook", is_public).backend.folder_path)]
            client = _Client(policy_text=_policy(*rows), write_error="AccessDenied")
            error = _save_hook(opts, created, is_public, client)
            assert_eq(len(client.sent), 1, f"{label}: the control must reach the write")
            assert_true(error is not None and error.status == 400,
                        f"{label}: a denied write must answer 400, got {error!r}")
            assert_true(HINT not in error.reason,
                        f"{label}: a denied write must not ask for the read permission: {error.reason}")


@th.django_unit_test("c. REST create, denied policy read: 400, no row, no write")
def test_rest_create_denied_read(opts):
    _login(opts)
    for is_public in (True, False):
        name = f"create_{is_public}".lower()
        held = _policy(OWNER_RULE)
        _hold(opts, held, read_error="AccessDenied")
        resp = _create(opts, name, is_public)
        row = _row(name)
        if row is not None:
            row.delete()
        assert_true(opts.s3.reads, f"{name}: the save must read the policy from the fake S3")
        assert_eq(opts.s3.sent, [], f"{name}: no policy may be written")
        assert_eq(opts.s3.policy_text, held, f"{name}: the owner's policy must be unchanged")
        _assert_denied(resp, name)
        assert_true(row is None, f"{name}: a refused create must leave no manager row")


@th.django_unit_test("d. REST switch, denied policy read: 400, nothing changed")
def test_rest_switch_denied_read(opts):
    from mojo.apps.fileman.models import FileManager

    _login(opts)
    for is_public in (True, False):
        name = f"switch_{is_public}".lower()
        manager = _manager(opts, name, not is_public)
        manager.save()
        try:
            rows = [OWNER_RULE] if is_public else [
                OWNER_RULE, _public_rule(manager.backend.folder_path)]
            held = _policy(*rows)
            _hold(opts, held, read_error="AccessDenied")
            resp = opts.client.post(f"/api/fileman/manager/{manager.pk}", {"is_public": is_public})
            assert_true(opts.s3.reads, f"{name}: the switch must read the policy from the fake S3")
            assert_eq(opts.s3.sent, [], f"{name}: no policy may be written")
            assert_eq(opts.s3.policy_text, held, f"{name}: the owner's policy must be unchanged")
            _assert_denied(resp, name)
            assert_eq(FileManager.objects.get(pk=manager.pk).is_public, not is_public,
                      f"{name}: a refused switch must not be stored")
        finally:
            FileManager.objects.filter(pk=manager.pk).delete()


# ---------------------------------------------------------------------------
# Control: passes before and after.
# ---------------------------------------------------------------------------

@th.django_unit_test("e. no policy and a readable policy still work")
def test_no_policy_still_works(opts):
    from mojo.apps.fileman.models import FileManager

    _login(opts)
    for has_policy in (False, True):
        for is_public in (True, False):
            name = f"works_{has_policy}_{is_public}".lower()
            manager = _manager(opts, name, not is_public)
            manager.save()
            try:
                public_rule = _public_rule(manager.backend.folder_path)
                rows = [OWNER_RULE] if is_public else [OWNER_RULE, public_rule]
                _hold(opts, _policy(*rows) if has_policy else None)
                resp = opts.client.post(
                    f"/api/fileman/manager/{manager.pk}", {"is_public": is_public})
                assert_eq(resp.status_code, 200, f"{name}: must be saved: {resp.response}")
                assert_eq(FileManager.objects.get(pk=manager.pk).is_public, is_public,
                          f"{name}: the switch must be stored")
                expected = (["OwnerDeny"] if has_policy else []) + (
                    [public_rule["Sid"]] if is_public else [])
                found = _sids(opts.s3.policy_text) if opts.s3.policy_text else []
                assert_eq(found, expected, f"{name}: wrong rules left in the bucket")
            finally:
                FileManager.objects.filter(pk=manager.pk).delete()


@th.django_unit_test("f. cleanup")
def test_cleanup(opts):
    opts.client.logout()
    opts.s3.shutdown()
    opts.s3.server_close()
    _clear()
    assert_true(_row("hook") is None, "cleanup must remove the test managers")
