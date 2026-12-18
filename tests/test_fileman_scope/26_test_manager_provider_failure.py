"""A storage provider failure refuses the manager save instead of a 500 with
the row kept (maestro #8460).

Before this change the REST save wrote the manager row in its own transaction
and only then applied the S3 bucket policy. A provider that could not be
reached raised after the commit: the caller got HTTP 500 while the manager
existed, and a public/private switch was stored though the bucket never
changed. Now the policy is applied before the row: an unreachable provider
answers 502, a refusal 400, and nothing is saved.

Test-owned data only: group `fm_provfail_g`, an own-key S3 parent at a closed
local endpoint (connection refused at once, no AWS reached) and its
children. No patch of production code.
"""

TESTIT_TIER = "bug"

import tempfile

from testit import helpers as th
from testit.helpers import assert_eq, assert_true


PREFIX = "fm_provfail_"
PASSWORD = "fm-provfail-pass-99!"
MEMBER = "fm_provfail_member"   # `files` in the group
SUPER = "fm_provfail_super"
USERS = [MEMBER, SUPER]

OWN_KEY = "AKIAFMPROVFAILOWN"
OWN_SECRET = "fm-provfail-own-secret-value"
CLOSED_ENDPOINT = "http://127.0.0.1:9"
BUCKET = "fm-provfail-bucket"


def _clear():
    from mojo.apps.account.models import Group, GroupMember, User
    from mojo.apps.fileman.models import File, FileManager

    File.objects.filter(file_manager__name__startswith=PREFIX).delete()
    FileManager.objects.filter(name__startswith=PREFIX, parent__isnull=False).delete()
    FileManager.objects.filter(group__name__startswith=PREFIX).delete()
    FileManager.objects.filter(name__startswith=PREFIX).delete()
    GroupMember.objects.filter(group__name__startswith=PREFIX).delete()
    Group.objects.filter(name__startswith=PREFIX).delete()
    User.objects.filter(username__in=USERS).delete()


@th.django_unit_setup()
@th.requires_app("mojo.apps.fileman")
def setup_manager_provider_failure(opts):
    from mojo.apps.account.models import Group, User
    from mojo.apps.fileman.models import FileManager
    from mojo.decorators.limits import clear_rate_limits

    clear_rate_limits(ip="127.0.0.1")
    _clear()

    def make_user(username):
        user = User(username=username, email=f"{username}@example.com")
        user.save()
        user.is_email_verified = True
        user.save_password(PASSWORD)
        user.save()
        return user

    member = make_user(MEMBER)
    superuser = make_user(SUPER)
    superuser.is_superuser = True
    superuser.save()

    group = Group(name=f"{PREFIX}g")
    group.save()
    gm = group.add_member(member)
    gm.add_permission("files")
    gm.save()
    opts.group_id = group.id

    parent = FileManager(
        name=f"{PREFIX}own_parent", backend_url=f"s3://{BUCKET}/p", backend_type="s3",
        is_active=True, is_public=False, group=group)
    parent.set_secrets({"aws_key": OWN_KEY, "aws_secret": OWN_SECRET,
                        "endpoint_url": CLOSED_ENDPOINT})
    parent.save()
    opts.parent_id = parent.id
    opts.tmpdir = tempfile.mkdtemp(prefix=PREFIX)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _login(opts, username):
    opts.client.logout()
    assert_true(opts.client.login(username, PASSWORD), f"{username} login must succeed")


def _row(name):
    from mojo.apps.fileman.models import FileManager

    return FileManager.objects.filter(name=f"{PREFIX}{name}").first()


def _s3_child(opts, name, **fields):
    """An ORM child of the own-key parent: it inherits the closed endpoint."""
    from mojo.apps.fileman.models import FileManager

    FileManager.objects.filter(name=f"{PREFIX}{name}").delete()
    fm = FileManager(name=f"{PREFIX}{name}", backend_url=f"s3://{BUCKET}/p/{name}",
                     backend_type="s3", is_active=True, parent_id=opts.parent_id,
                     group_id=opts.group_id, **{"is_public": False, **fields})
    fm.save()
    return fm


def _create_s3(opts, name, **body):
    from mojo.apps.fileman.models import FileManager

    FileManager.objects.filter(name=f"{PREFIX}{name}").delete()
    payload = {"name": f"{PREFIX}{name}", "group": opts.group_id, "backend_type": "s3",
               "backend_url": f"s3://{BUCKET}/p/{name}", "parent": opts.parent_id,
               "is_public": False}
    payload.update(body)
    _login(opts, MEMBER)
    return opts.client.post("/api/fileman/manager", payload)


def _assert_bounded(resp, label):
    text = str(resp.response)
    for leak in ("127.0.0.1", OWN_KEY, OWN_SECRET, "EndpointConnectionError", "Traceback"):
        assert_true(leak not in text, f"{label}: the error body must not carry {leak!r}: {text}")


def _assert_provider_refused(resp, label):
    assert_eq(resp.status_code, 502,
              f"{label}: an unreachable provider must answer 502, got HTTP "
              f"{resp.status_code}: {resp.response}")
    assert_true(resp.response.get("status") is False,
                f"{label}: the body must say status false: {resp.response}")
    assert_true("network_unavailable" in str(resp.response.get("error", "")),
                f"{label}: the message must name the bounded provider code: {resp.response}")
    _assert_bounded(resp, label)


# ---------------------------------------------------------------------------
# Red first: today a 500 with the row kept.
# ---------------------------------------------------------------------------

@th.django_unit_test("a. S3 create, private, unreachable provider: 502 and no row")
def test_s3_create_private_not_saved(opts):
    resp = _create_s3(opts, "create_private", is_public=False)
    row = _row("create_private")
    if row is not None:
        row.delete()
    _assert_provider_refused(resp, "private create")
    assert_true(row is None, "a create the provider refused must leave no manager row")


@th.django_unit_test("b. S3 create, public, unreachable provider: 502 and no row")
def test_s3_create_public_not_saved(opts):
    resp = _create_s3(opts, "create_public", is_public=True)
    row = _row("create_public")
    if row is not None:
        row.delete()
    _assert_provider_refused(resp, "public create")
    assert_true(row is None, "a create the provider refused must leave no manager row")


@th.django_unit_test("c. a refused default create leaves the existing default alone")
def test_failed_default_create_keeps_sibling_default(opts):
    from mojo.apps.fileman.models import FileManager

    sibling = _s3_child(opts, "default_sibling", is_default=True)
    try:
        resp = _create_s3(opts, "create_default", is_default=True)
        row = _row("create_default")
        if row is not None:
            row.delete()
        _assert_provider_refused(resp, "default create")
        assert_true(row is None, "the refused default create must leave no row")
        assert_true(FileManager.objects.get(pk=sibling.pk).is_default,
                    "the group's existing default must stay the default")
    finally:
        FileManager.objects.filter(pk=sibling.pk).delete()


@th.django_unit_test("d. public/private switch, unreachable provider: 502 and the switch not stored")
def test_public_switch_not_saved(opts):
    from mojo.apps.fileman.models import FileManager

    fm = _s3_child(opts, "switch")
    try:
        _login(opts, MEMBER)
        resp = opts.client.post(f"/api/fileman/manager/{fm.pk}", {"is_public": True})
        _assert_provider_refused(resp, "public switch")
        assert_true(FileManager.objects.get(pk=fm.pk).is_public is False,
                    "a switch the provider refused must not be stored")
    finally:
        FileManager.objects.filter(pk=fm.pk).delete()


# ---------------------------------------------------------------------------
# Controls: unchanged behaviour.
# ---------------------------------------------------------------------------

@th.django_unit_test("e. updates that leave is_public alone still answer 200")
def test_unrelated_updates_unchanged(opts):
    from mojo.apps.fileman.models import FileManager

    fm = _s3_child(opts, "unrelated")
    try:
        _login(opts, MEMBER)
        resp = opts.client.post(f"/api/fileman/manager/{fm.pk}",
                                {"description": "renamed by the member"})
        assert_eq(resp.status_code, 200, f"a description edit must succeed: {resp.response}")
        resp = opts.client.post(f"/api/fileman/manager/{fm.pk}",
                                {"backend_url": f"s3://{BUCKET}/p/unrelated2"})
        assert_eq(resp.status_code, 200,
                  f"a backend_url edit must succeed (the audit records unknown): {resp.response}")
        assert_eq(FileManager.objects.get(pk=fm.pk).backend_url, f"s3://{BUCKET}/p/unrelated2",
                  "the backend_url edit must be stored")
    finally:
        FileManager.objects.filter(pk=fm.pk).delete()


@th.django_unit_test("f. a filesystem create is unaffected")
def test_filesystem_create(opts):
    from mojo.apps.fileman.models import FileManager

    name = f"{PREFIX}fs_create"
    FileManager.objects.filter(name=name).delete()
    _login(opts, SUPER)
    resp = opts.client.post("/api/fileman/manager", {
        "name": name, "group": opts.group_id, "backend_type": "file",
        "backend_url": "file:///fm_provfail/fs", "is_public": False,
        "settings": {"base_path": opts.tmpdir}})
    row = FileManager.objects.filter(name=name).first()
    try:
        assert_eq(resp.status_code, 200, f"a filesystem create must succeed: {resp.response}")
        assert_true(row is not None, "the filesystem manager must be stored")
    finally:
        FileManager.objects.filter(name=name).delete()


@th.django_unit_test("g. cleanup")
def test_cleanup(opts):
    import shutil

    opts.client.logout()
    _clear()
    shutil.rmtree(opts.tmpdir, ignore_errors=True)
    assert_true(_row("own_parent") is None, "cleanup must remove the test managers")
