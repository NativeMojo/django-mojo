"""A bucket policy number that a float cannot hold (maestro #7008).

Python reads `1e400` as infinity, `1e-400` as 0.0 and `9007199254740993.0` as
`...992.0`. The public-access audit stored that decoded policy, so infinity
made the save fail and every file URL with it, and the public/private switch
wrote the changed numbers back to the owner's bucket.

The S3 client is a fake set on the instance. No patch of production code.
"""
import json
import sys

from botocore.exceptions import ClientError

from testit import helpers as th
from testit.helpers import assert_eq, assert_true

BUCKET = "audit-test-bucket"
PREFIX = "fileman/numbers"
PUBLIC_SID = "AllowPublicReadForPrefix_fileman_numbers_"
USERNAME = "fm_policy_numbers_user"

LOSSY = ["1e400", "-1e400", "1e-400", "9007199254740993.0"]
BIG_INTEGER = "123456789012345678901234567890"
# int() refuses integers over a limit, 4,300 digits by default; the JSON is
# still legal. A limit of 0 means none, so no integer is too long.
DIGIT_LIMIT = sys.get_int_max_str_digits()
LONGEST_INTEGER = "9" * (DIGIT_LIMIT or 4300)
TOO_LONG = ["9" * (DIGIT_LIMIT + 1), "-" + "9" * (DIGIT_LIMIT + 1)] if DIGIT_LIMIT else []
NUMBERS = LOSSY + [BIG_INTEGER, LONGEST_INTEGER] + TOO_LONG
# Written another way by json.dumps at most, never another value.
EXACT = [BIG_INTEGER, LONGEST_INTEGER, '"10"', '"1e400"', "10", "0.5", "1.50", "1e2", "-0.0", "0e999"]

PUBLIC_ALLOW = {
    "Sid": PUBLIC_SID,
    "Effect": "Allow",
    "Principal": "*",
    "Action": "s3:GetObject",
    "Resource": f"arn:aws:s3:::{BUCKET}/{PREFIX}/*",
}
MARK = "__NUMBER__"
NUMBER_CONDITION = {"NumericLessThanEquals": {"s3:max-keys": MARK}}
# Names one account, so it never decides public or private for the prefix.
OTHER_ACCOUNT = {
    "Sid": "OtherAccount",
    "Effect": "Allow",
    "Principal": {"AWS": "arn:aws:iam::111122223333:root"},
    "Action": "s3:ListBucket",
    "Resource": f"arn:aws:s3:::{BUCKET}",
    "Condition": NUMBER_CONDITION,
}

# audit answer -> (statements, is_public before, is_public after)
PLACEMENTS = {
    "public": ([PUBLIC_ALLOW, OTHER_ACCOUNT], False, True),
    "private": ([OTHER_ACCOUNT], True, False),
    "unknown": ([dict(PUBLIC_ALLOW, Condition=NUMBER_CONDITION)], True, True),
}


def _policy_text(statements, number):
    text = json.dumps({"Version": "2012-10-17", "Statement": statements})
    return text.replace(f'"{MARK}"', number)


def _short(number):
    return number if len(number) < 40 else f"{number[:4]}... ({len(number)} characters)"


class _Client:
    def __init__(self, policy_text):
        self.policy_text = policy_text
        self.sent = []

    def get_bucket_policy(self, **kwargs):
        if self.policy_text is None:
            raise ClientError(
                {"Error": {"Code": "NoSuchBucketPolicy", "Message": "no policy"}}, "GetBucketPolicy")
        return {"Policy": self.policy_text}

    def get_public_access_block(self, **kwargs):
        return {"PublicAccessBlockConfiguration": {}}

    def put_bucket_policy(self, **kwargs):
        self.sent.append(kwargs["Policy"])


def _backend(policy_text):
    from mojo.apps.fileman.backends.s3 import S3StorageBackend

    backend = object.__new__(S3StorageBackend)
    backend.bucket_name = BUCKET
    backend.folder_path = f"{PREFIX}/"
    backend.endpoint_url = "https://s3.us-east-1.amazonaws.com"
    backend.addressing_style = "auto"
    backend._client = _Client(policy_text)
    backend._get_account_public_access_block = lambda: {}
    # The object probe would reach the network; the policy branch follows it.
    backend._audit_existing_object = lambda file_path: (
        True, [], {"status": "public", "method": "object", "file_path": file_path})
    return backend


def _make_manager(is_public=True):
    from mojo.apps.account.models import User
    from mojo.apps.fileman.models import FileManager

    User.objects.filter(username=USERNAME).delete()
    user = User.objects.create(username=USERNAME, email=f"{USERNAME}@example.com")
    manager = FileManager.objects.create(
        name="fm_policy_numbers", backend_type="s3", backend_url=f"s3://{BUCKET}/{PREFIX}",
        user=user, is_active=True, is_public=is_public)
    return user, manager


def _switch(method, number):
    """Run one public/private switch that has to rewrite the policy."""
    statements = [OTHER_ACCOUNT]
    if method == "make_path_private":
        statements = [PUBLIC_ALLOW, OTHER_ACCOUNT]
    backend = _backend(_policy_text(statements, number))
    error = None
    try:
        getattr(backend, method)()
    except Exception as exc:
        error = exc
    return backend._client.sent, error


@th.django_unit_test("S3 policy numbers: the audit saves the policy exactly as written")
def test_policy_number_evidence_saves_as_written(opts):
    from django.db import transaction
    from mojo.apps.fileman.models import FileManager

    user, manager = _make_manager()
    try:
        for answer, (statements, before, after) in PLACEMENTS.items():
            for number in NUMBERS:
                label = f"{_short(number)} in a policy that answers {answer}"
                text = _policy_text(statements, number)
                FileManager.objects.filter(pk=manager.pk).update(
                    public_access_audit=None, is_public=before)
                manager.refresh_from_db()
                manager._backend = _backend(text)
                error = None
                try:
                    with transaction.atomic():
                        manager.audit_is_public(force=True, persist=True)
                except Exception as exc:
                    error = f"{type(exc).__name__}: {exc}"
                assert_true(error is None, f"{label}: the audit must save, got {error}")
                manager.refresh_from_db()
                audit = manager.public_access_audit
                assert_eq(audit["status"], answer, f"{label}: wrong audit answer")
                assert_eq(audit["details"]["policy"], text,
                          f"{label}: the evidence must be the policy text as read")
                assert_eq(manager.is_public, after, f"{label}: wrong stored is_public")
    finally:
        manager.delete()
        user.delete()


@th.django_unit_test("S3 policy numbers: a file URL survives a number out of range")
def test_direct_url_survives_policy_number(opts):
    from django.db import transaction
    from mojo.apps.fileman.models import File, FileManager

    user, manager = _make_manager()
    file_obj = None
    try:
        file_obj = File.objects.create(
            filename="a.png", storage_file_path=f"{PREFIX}/a.png", content_type="image/png",
            file_size=10, file_manager=manager, user=user)
        for number in NUMBERS:
            FileManager.objects.filter(pk=manager.pk).update(public_access_audit=None)
            manager.refresh_from_db()
            text = _policy_text([PUBLIC_ALLOW, OTHER_ACCOUNT], number)
            manager._backend = _backend(text)
            url = error = None
            try:
                with transaction.atomic():
                    url = file_obj.get_direct_download_url()
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"
            assert_true(error is None, f"{_short(number)}: the file URL must not fail, got {error}")
            assert_true(url and url.endswith(f"{PREFIX}/a.png"),
                        f"{_short(number)}: a public manager's file needs its plain URL, got {url}")
            manager.refresh_from_db()
            evidence = manager.public_access_audit["details"]["policy_evidence"]
            assert_eq(evidence["policy"], text,
                      f"{_short(number)}: the nested policy evidence must be the text as read")
    finally:
        if file_obj is not None:
            file_obj.delete()
        manager.delete()
        user.delete()


@th.django_unit_test("S3 policy numbers: public/private refuses to write a changed number")
def test_make_path_refuses_lossy_policy_number(opts):
    from mojo import errors as me

    for method in ("make_path_public", "make_path_private"):
        for number in LOSSY + TOO_LONG:
            sent, error = _switch(method, number)
            assert_eq(sent, [], f"{method} with {_short(number)} must not write the bucket policy")
            assert_true(isinstance(error, me.ValueException)
                        and "can't be rewritten exactly" in error.reason,
                        f"{method} with {_short(number)} must say why it refused, got {error!r}")
        for number in EXACT:
            sent, error = _switch(method, number)
            assert_true(error is None, f"{method} with {_short(number)} must be allowed, got {error!r}")
            assert_eq(len(sent), 1, f"{method} with {_short(number)} must write the policy once")
            written = {row["Sid"]: row for row in json.loads(sent[0])["Statement"]}
            assert_eq(written["OtherAccount"]["Condition"]["NumericLessThanEquals"]["s3:max-keys"],
                      json.loads(number), f"{method} must keep the value of {_short(number)}")
            assert_eq(PUBLIC_SID in written, method == "make_path_public",
                      f"{method} must add or remove its own statement")


@th.django_unit_test("S3 policy numbers: a switch with nothing to write is not refused")
def test_make_path_without_a_write_is_allowed(opts):
    for method, statements in (("make_path_public", [PUBLIC_ALLOW, OTHER_ACCOUNT]),
                               ("make_path_private", [OTHER_ACCOUNT])):
        for number in ["1e400"] + TOO_LONG:
            backend = _backend(_policy_text(statements, number))
            getattr(backend, method)()
            assert_eq(backend._client.sent, [], f"{method} had nothing to change")

    backend = _backend(None)
    backend.make_path_public()
    assert_eq(json.loads(backend._client.sent[0]),
              {"Version": "2012-10-17", "Statement": [PUBLIC_ALLOW]},
              "a bucket with no policy gets one holding only the public statement")


@th.django_unit_test("S3 policy numbers: the manager save passes the clear refusal on")
def test_manager_save_keeps_the_refusal_message(opts):
    from mojo import errors as me

    user, manager = _make_manager(is_public=False)
    try:
        manager._backend = _backend(_policy_text([OTHER_ACCOUNT], "1e400"))
        manager.is_public = True
        error = None
        try:
            manager._apply_bucket_policy_before_save(["is_public"], created=False)
        except me.MojoException as exc:
            error = exc
        assert_true(error is not None and error.status == 400,
                    f"the save must be refused with a 400, got {error!r}")
        assert_eq(error.reason,
                  "The bucket policy has a number that can't be rewritten exactly, "
                  "so it was not changed. Edit the policy text and retry.",
                  "the save must pass the backend's message on unchanged")
        assert_eq(manager._backend._client.sent, [], "the bucket policy must not be written")
    finally:
        manager.delete()
        user.delete()


@th.django_unit_test("S3 policy numbers: text that is not a plain JSON policy is still refused")
def test_policy_number_rejects_still_apply(opts):
    from mojo import errors as me

    plain = _policy_text([OTHER_ACCOUNT], "10")
    rejected = {
        "NaN": _policy_text([OTHER_ACCOUNT], "NaN"),
        "Infinity": _policy_text([OTHER_ACCOUNT], "Infinity"),
        "a repeated member": plain.replace('"Statement"', '"Statement": [], "Statement"', 1),
    }
    for label, text in rejected.items():
        ok, issues, details = _backend(text).check_public_access_for_prefix()
        assert_eq((ok, details["status"], issues),
                  (False, "unknown", ["Unable to parse bucket policy safely."]),
                  f"{label} must keep the audit unknown")
        assert_eq(details["policy"], None, f"{label} must store no policy evidence")
        for method in ("make_path_public", "make_path_private"):
            backend = _backend(text)
            error = None
            try:
                getattr(backend, method)()
            except Exception as exc:
                error = exc
            assert_true(isinstance(error, me.ValueException),
                        f"{method} must refuse {label}, got {error!r}")
            assert_eq(backend._client.sent, [], f"{method} must not write over {label}")
