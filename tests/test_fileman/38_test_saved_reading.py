"""The saved reading: extracted text and a detailed summary per file version (maestro #13187).

The reading job stores what it extracted and a detailed, document-only
summary of the file's current version in `FileReading`;
`saved_reading.get_saved_reading` serves it to a caller with access,
bounded, and never for another version.

No test reaches a provider, changes a setting or patches anything: the job
is driven through `reading.read`'s seams (`llm_call`, `extract_fn`, `veto`,
`redis`, `installed`), `get_saved_reading` through `installed`, test-owned
groups carry their own `FILEMAN_READING_ENABLED` rows, and publishes are
captured for this module's own file ids only.
"""

TESTIT_TIER = "framework"

import json
import os
import tempfile

from testit import helpers as th
from testit.helpers import assert_eq, assert_true


PREFIX = "fsaved_"
PASSWORD = "fsaved-pass-99!"
OWNER = "fsaved_owner"        # owns every file; no permissions
VIEWER = "fsaved_viewer"      # `view_fileman` in "on"
OUTSIDER = "fsaved_outsider"  # `view_fileman` in "other"
USERS = [OWNER, VIEWER, OUTSIDER]
JOB = "mojo.apps.fileman.asyncjobs.read_file"
TEXT = "Page one of the lease.\n\nPage two sets the rent at four hundred a month."
SECTIONS = [{"page": 1, "start": 0, "end": 22}, {"page": 2, "start": 24, "end": len(TEXT)}]
DETAIL = "A lease. The rent is four hundred a month (p. 2)."


# ---------------------------------------------------------------------------
# Fakes (as in 37_test_reading)
# ---------------------------------------------------------------------------

class FakeRedis:
    def __init__(self):
        self.data = {}

    def exists(self, key):
        return 1 if key in self.data else 0

    def get(self, key):
        return self.data.get(key)

    def set(self, key, value, nx=False, ex=None):
        if nx and key in self.data:
            return None
        self.data[key] = str(value)
        return True

    def incr(self, key):
        self.data[key] = str(int(self.data.get(key) or 0) + 1)
        return int(self.data[key])

    def decr(self, key):
        self.data[key] = str(int(self.data.get(key) or 0) - 1)
        return int(self.data[key])

    def eval(self, script, numkeys, *args):
        key, token = args[0], args[1]
        if self.data.get(key) != token:
            return 0
        self.data.pop(key, None)
        return 1

    def expire(self, key, seconds):
        pass


class FakeLlm:
    def __init__(self, reply=None, error=None, during=None):
        self.calls = []
        self.reply = reply
        self.error = error
        self.during = during

    def __call__(self, messages, **kwargs):
        self.calls.append((messages, kwargs))
        if self.during:
            self.during()
        if self.error is not None:
            raise self.error
        return self.reply


class CountingExtract:
    def __init__(self, result):
        self.result = result
        self.calls = 0

    def __call__(self, file, **kwargs):
        self.calls += 1
        return self.result


def _reply(summary="A lease for a flat.", tags=(), detail=DETAIL, stop_reason="end_turn"):
    value = {"summary": summary, "tags": list(tags)}
    if detail is not None:
        value["detail"] = detail
    return {"content": [{"type": "text", "text": json.dumps(value)}], "stop_reason": stop_reason}


def _text_result(text=TEXT, sections=SECTIONS, truncated=False, pages=2, pages_total=2):
    from mojo.apps.fileman.services.extract import Extracted
    return Extracted(kind="text", text=text, pages=pages, truncated=truncated,
                     sections=list(sections), pages_total=pages_total)


# ---------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------

def _clear():
    from mojo.apps.account.models import Group, GroupMember, Setting, User
    from mojo.apps.fileman.models import File, FileManager, FileTag

    File.objects.filter(file_manager__name__startswith=PREFIX).delete()
    FileTag.objects.filter(group__name__startswith=PREFIX).delete()
    FileManager.objects.filter(name__startswith=PREFIX).delete()
    for setting in Setting.objects.filter(
            key="FILEMAN_READING_ENABLED", group__name__startswith=PREFIX):
        setting.remove_from_cache()
        setting.delete()
    GroupMember.objects.filter(group__name__startswith=PREFIX).delete()
    Group.objects.filter(name__startswith=PREFIX).delete()
    User.objects.filter(username__in=USERS).delete()


@th.django_unit_setup()
@th.requires_app("mojo.apps.fileman")
def setup_saved_reading(opts):
    from mojo.apps.account.models import Group, Setting, User
    from mojo.apps.fileman.models import FileManager
    from mojo.decorators.limits import clear_rate_limits

    clear_rate_limits(ip="127.0.0.1")
    _clear()
    users = {}
    for name in USERS:
        user = User(username=name, email=f"{name}@example.com")
        user.save()
        user.is_email_verified = True
        user.save_password(PASSWORD)
        user.save()
        users[name] = user
    groups = {}
    for key in ("on", "other"):
        group = Group(name=f"{PREFIX}{key}")
        group.save()
        groups[key] = group
        Setting.set("FILEMAN_READING_ENABLED", True, group=group)
    viewer = groups["on"].add_member(users[VIEWER])
    viewer.add_permission("view_fileman")
    viewer.save()
    outsider = groups["other"].add_member(users[OUTSIDER])
    outsider.add_permission("view_fileman")
    outsider.save()

    opts.tmpdir = tempfile.mkdtemp(prefix=PREFIX)
    manager = FileManager(
        name=f"{PREFIX}fm", backend_type="file", backend_url=f"file:///{PREFIX}fm",
        is_active=True, group=groups["on"], is_default=True)
    manager.save()
    manager.set_setting("base_path", opts.tmpdir)
    manager.set_setting("use_shortlinks", False)
    manager.save(update_fields=["mojo_secrets", "modified"])
    opts.fm = manager.id
    opts.users = {name: user.id for name, user in users.items()}
    opts.group = {key: group.id for key, group in groups.items()}
    opts.ids = set()


def _file(opts, name, data=b"lease words"):
    from mojo.apps.fileman.models import File, FileManager

    row = File(filename=f"{PREFIX}{name}.txt", content_type="text/plain",
               file_manager=FileManager.objects.get(pk=opts.fm),
               group_id=opts.group["on"], user_id=opts.users[OWNER])
    row.on_rest_pre_save({}, True)
    row.upload_status = File.COMPLETED
    row.save()
    opts.ids.add(row.pk)
    _write(opts, row, data)
    return _fresh(row)


def _fresh(row):
    from mojo.apps.fileman.models import File
    return File.objects.select_related("group", "file_manager").get(pk=row.pk)


def _write(opts, row, data):
    path = os.path.join(opts.tmpdir, row.storage_file_path.lstrip("/"))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(data)


def _mine(opts):
    return lambda call: call["func"] == JOB and (call.get("payload") or {}).get("file_id") in opts.ids


def _read(opts, f, *, result=None, llm=None, redis=None, extract_fn=None, **kwargs):
    from mojo.apps.fileman.services import reading

    llm = llm if llm is not None else FakeLlm(_reply())
    if extract_fn is None:
        result = result if result is not None else _text_result()
        extract_fn = lambda file, **kw: result  # noqa: E731
    with th.capture_publishes(_mine(opts)):
        ending = reading.read(f, llm_call=llm, extract_fn=extract_fn,
                              veto=kwargs.pop("veto", lambda file: None),
                              redis=redis or FakeRedis(), installed=True, **kwargs)
    return ending, llm


def _request(opts, username):
    from mojo.apps.account.models import User
    from objict import objict
    from testit.helpers import get_mock_request

    user = User.objects.get(username=username)
    request = get_mock_request(user=user)
    request.user = user
    request.group = None
    request.DATA = objict()
    return request


def _get(opts, f, username=VIEWER, **kwargs):
    """get_saved_reading as `username`; returns (result, publishes)."""
    from mojo.apps.fileman.services.saved_reading import get_saved_reading

    kwargs.setdefault("installed", True)
    with th.capture_publishes(_mine(opts)) as calls:
        result = get_saved_reading(f, request=_request(opts, username), **kwargs)
    return result, calls


def _denied(opts, f, username):
    from mojo import errors as me

    try:
        _get(opts, f, username)
    except me.PermissionDeniedException:
        return True
    return False


def _saved(f):
    from mojo.apps.fileman.models import FileReading
    return FileReading.objects.filter(file_id=f.pk).first()


def _login(opts, username):
    assert_true(opts.client.login(username, PASSWORD), f"{username} login must succeed")


# ---------------------------------------------------------------------------
# C1: what is stored
# ---------------------------------------------------------------------------

@th.django_unit_test("saved reading: one read stores the extracted text, page sections, coverage and the detail")
def test_persist(opts):
    from mojo.apps.fileman.models import FileDescription
    from mojo.apps.fileman.services import reading

    f = _file(opts, "persist")
    ending, llm = _read(opts, f, llm=FakeLlm(_reply("A lease.", ["Leases"])))
    assert_eq((ending, len(llm.calls)), ("done", 1), "one read, one call")
    row = _saved(f)
    assert_eq((row.version, row.text_state, row.kind, row.coverage, row.extract_source),
              (reading.fingerprint(f), "done", "text", "full", "original"),
              "the text step is stored for this version")
    assert_eq((row.text, row.sections, row.pages_read, row.pages_total), (TEXT, SECTIONS, 2, 2),
              "exactly the extracted text and its page offsets are stored")
    assert_eq((row.summary_state, row.summary), ("done", DETAIL), "the detailed summary is stored")
    assert_true(row.extracted_at is not None and row.summarized_at is not None, "both steps are timed")
    description = FileDescription.objects.get(file=f)
    assert_eq((description.state, description.summary), ("done", "A lease."),
              "the short description is still written")
    data = json.loads(llm.calls[0][0][0]["content"][0]["text"].split("\n", 1)[1])
    assert_eq(data["sections"], SECTIONS, "the page sections go to the model for citations")


@th.django_unit_test("saved reading: a file with only a short description is pending, never ready")
def test_short_description_only(opts):
    from mojo.apps.fileman.services import describe, reading

    f = _file(opts, "short_only")
    describe.set_summary(f, "Only short.", source="ai", checksum=reading.fingerprint(f))
    result, calls = _get(opts, f, queue=False)
    assert_eq((result.status, result.current, result.summary, calls), ("pending", False, "", []),
              "a short description alone is not a detailed reading, and nothing is queued unasked")


# ---------------------------------------------------------------------------
# C2: retrieval
# ---------------------------------------------------------------------------

@th.django_unit_test("saved reading: a fresh caller with view access gets it ready, in bounded windows")
def test_retrieve_windows(opts):
    f = _file(opts, "windows")
    _read(opts, f)
    result, calls = _get(opts, f)
    assert_eq((result.status, result.current, result.coverage, result.summary),
              ("ready", True, "full", DETAIL), "a viewer in the file's group gets the ready reading")
    assert_eq((result.text, result.text_length, result.next_offset, calls), (TEXT, len(TEXT), None, []),
              "the whole short text in one window; nothing queued")
    assert_true(result.version and len(result.version) == 24 and ":" not in result.version,
                f"the version is opaque, got {result.version!r}")

    first, _ = _get(opts, f, limit=10)
    assert_eq((first.text, first.offset, first.next_offset), (TEXT[:10], 0, 10), "a window of ten")
    second, _ = _get(opts, f, offset=first.next_offset, limit=10)
    assert_eq(second.text, TEXT[10:20], "the next window starts where the last ended")
    capped, _ = _get(opts, f, limit=10 ** 9)
    assert_eq(capped.text, TEXT, "an over-large limit is capped, not refused")

    page, _ = _get(opts, f, page=2)
    assert_eq((page.text, page.sections), (TEXT[24:], [SECTIONS[1]]), "page 2 is served by its section")
    missing, _ = _get(opts, f, page=9)
    assert_eq(missing.text, "", "a page with no section serves no text")
    no_text, _ = _get(opts, f, include_text=False, include_summary=False)
    assert_eq((no_text.status, no_text.text, no_text.summary), ("ready", "", ""),
              "include_text and include_summary leave the long parts out")


@th.django_unit_test("saved reading: a cut extract is partial with its page count; pictures are images_only")
def test_retrieve_partial_and_pictures(opts):
    from mojo.apps.fileman.services.extract import Extracted

    cut = _file(opts, "partial")
    _read(opts, cut, result=_text_result(truncated=True, pages=2, pages_total=0))
    result, _ = _get(opts, cut)
    assert_eq((result.coverage, result.pages_read, result.pages_total), ("partial", 2, 0),
              "a cut extract is partial and its total is unknown")

    # A scan's pictures are never stored, so the job's text step is driven
    # directly as the job does it before the call.
    from mojo.apps.fileman.services import reading, saved_reading

    scan = _file(opts, "scan")
    picture = Extracted(kind="images", text="p1", images=[(b"x", "image/jpeg")], pages=1)
    fp = reading.fingerprint(scan)
    assert_true(saved_reading.begin(scan, fp), "the job binds the row to the version")
    assert_true(saved_reading.publish_text(scan, fp, picture), "the picture step is stored")
    result, _ = _get(opts, scan, queue=False)
    assert_eq((result.coverage, result.kind, result.text, result.text_state),
              ("images_only", "images", "p1", "done"),
              "a scan says images_only and serves only its thin text layer")
    assert_eq(result.status, "pending", "no summary yet: not ready")


@th.django_unit_test("saved reading: file listings carry none of it, and filters into it fail closed")
def test_not_in_listings(opts):
    f = _file(opts, "listing")
    _read(opts, f)
    _login(opts, VIEWER)
    for path in (f"/api/fileman/file/{f.pk}", f"/api/fileman/file/{f.pk}?graph=detailed",
                 f"/api/fileman/file?id={f.pk}", f"/api/fileman/file?id={f.pk}&graph=list"):
        resp = opts.client.get(path)
        assert_eq(resp.status_code, 200, f"{path} is readable by the viewer: {resp.response}")
        body = json.dumps(resp.json)
        assert_true("rent at four hundred" not in body and DETAIL not in body
                    and "file_reading" not in body, f"{path} carries no saved reading")
    resp = opts.client.get("/api/fileman/file?file_reading__text__icontains=rent")
    rows = (resp.json or {}).get("data") if resp.status_code == 200 else []
    assert_true(not any(row.get("id") == f.pk for row in rows or []),
                f"a filter into the saved reading finds nothing: {resp.status_code}")


# ---------------------------------------------------------------------------
# C3: one version, read once
# ---------------------------------------------------------------------------

@th.django_unit_test("saved reading: a repeat read and a concurrent read make no second call")
def test_repeat_and_concurrent(opts):
    f = _file(opts, "concurrent")
    redis = FakeRedis()
    endings = []
    llm = FakeLlm(_reply(), during=lambda: endings.append(_read(opts, f, redis=redis)[0]))
    ending, _ = _read(opts, f, llm=llm, redis=redis)
    assert_eq((ending, endings), ("done", ["busy"]), "a second job while the first holds the lock is busy")
    again, second = _read(opts, f, redis=redis)
    assert_eq((again, second.calls, len(llm.calls)), ("unchanged", [], 1),
              "the busy job's re-run finds the work done: one call in all")


@th.django_unit_test("saved reading: replacing the file through on_rest_save_file never serves the old reading")
def test_replace(opts):
    from django.core.files.uploadedfile import SimpleUploadedFile

    f = _file(opts, "replace")
    _read(opts, f)
    old, _ = _get(opts, f)
    f.on_rest_save_file("file", SimpleUploadedFile(
        f"{PREFIX}replace.txt", b"entirely new words", content_type="text/plain"))
    f = _fresh(f)
    result, calls = _get(opts, f)
    assert_eq((result.status, result.current, result.text, result.summary),
              ("pending", False, "", ""), "the old reading is not served for the new bytes")
    assert_eq((_saved(f).text, _saved(f).summary), ("", ""), "the old text and summary are cleared")
    assert_eq([c["payload"]["file_id"] for c in calls], [f.pk], "the new version is queued once")
    stale, _ = _get(opts, f, version=old.version)
    assert_eq((stale.status, stale.reason), ("unavailable", "version_changed"),
              "asking for the old version by name serves nothing")


@th.django_unit_test("saved reading: a late worker whose file was replaced mid-call publishes nothing")
def test_late_worker(opts):
    from mojo.apps.fileman.services import reading

    f = _file(opts, "late", data=b"before")

    def replace():
        _write(opts, f, b"replaced meanwhile")
        reading.queue(_fresh(f), installed=True)

    with th.capture_publishes(_mine(opts)):
        ending, _ = _read(opts, f, llm=FakeLlm(_reply(), during=replace))
    row = _saved(f)
    assert_eq(ending, "stale", "the answer about the old bytes is thrown away")
    assert_eq((row.version, row.summary, row.summary_state), (reading.fingerprint(_fresh(f)), "", "pending"),
              "the row stays on the new version, waiting")


@th.django_unit_test("saved reading: an unverifiable version is never stored or served")
def test_unverified(opts):
    f = _file(opts, "unverified")
    os.remove(os.path.join(opts.tmpdir, f.storage_file_path.lstrip("/")))
    result, calls = _get(opts, f)
    assert_eq((result.status, result.reason, result.version, calls),
              ("unavailable", "version_unverified", None, []), "no version, nothing served or queued")
    _read(opts, f)
    assert_true(_saved(f) is None or not _saved(f).text, "nothing is stored without a version")


@th.django_unit_test("saved reading: repeated on-demand requests publish one job")
def test_on_demand_once(opts):
    f = _file(opts, "on_demand")
    first, calls_one = _get(opts, f)
    second, calls_two = _get(opts, f)
    assert_eq((first.status, first.queued, second.status, second.queued), ("pending", True, "pending", False),
              "the first request queues; the second finds it waiting")
    assert_eq(len(calls_one) + len(calls_two), 1, "one job in all")
    assert_true(":want:" in calls_one[0]["idempotency_key"], "on-demand jobs carry a per-version key")


# ---------------------------------------------------------------------------
# C4: access and controls
# ---------------------------------------------------------------------------

@th.django_unit_test("saved reading: other tenants, revoked members and lost permissions are refused alike")
def test_access(opts):
    from mojo.apps.account.models import GroupMember

    f = _file(opts, "access")
    _read(opts, f)
    assert_true(_denied(opts, f, OUTSIDER), "a member of another group is refused")
    member = GroupMember.objects.get(group_id=opts.group["on"], user__username=VIEWER)
    member.remove_permission("view_fileman")
    member.save()
    try:
        assert_true(_denied(opts, f, VIEWER), "a member without view_fileman is refused")
    finally:
        member.add_permission("view_fileman")
        member.save()
    member.is_active = False
    member.save()
    try:
        assert_true(_denied(opts, f, VIEWER), "an inactive membership is refused")
    finally:
        member.is_active = True
        member.save()
    assert_true(not _denied(opts, f, VIEWER), "the restored viewer reads it again")
    assert_true(not _denied(opts, f, OWNER), "the owner reads their own file")


@th.django_unit_test("saved reading: a deleted or inactive file is refused, and deleting removes the reading")
def test_deleted_and_inactive(opts):
    from mojo.apps.fileman.models import File, FileReading

    inactive = _file(opts, "inactive")
    _read(opts, inactive)
    File.objects.filter(pk=inactive.pk).update(is_active=False)
    assert_true(_denied(opts, inactive, VIEWER), "an inactive file is refused")

    deleted = _file(opts, "deleted")
    _read(opts, deleted)
    pk = deleted.pk
    deleted.delete()
    assert_eq(FileReading.objects.filter(file_id=pk).count(), 0, "the reading goes with the file")
    assert_true(_denied(opts, pk, VIEWER), "a deleted file is refused")


@th.django_unit_test("saved reading: with reading off an existing reading is served and nothing is queued")
def test_reading_off(opts):
    f = _file(opts, "off_served")
    _read(opts, f)
    result, calls = _get(opts, f, installed=False)
    assert_eq((result.status, calls), ("ready", []), "an existing current reading is still served")
    missing = _file(opts, "off_missing")
    result, calls = _get(opts, missing, installed=False)
    assert_eq((result.status, result.reason, calls), ("unavailable", "off", []),
              "a missing one is unavailable, and nothing is queued")


@th.django_unit_test("saved reading: a veto, a secret in the text and the hourly cap store nothing")
def test_controls(opts):
    from mojo.apps.fileman.services import reading

    vetoed = _file(opts, "vetoed")
    ending, llm = _read(opts, vetoed, veto=lambda file: "host_veto")
    assert_eq((ending, llm.calls, _saved(vetoed).text, _saved(vetoed).summary_state),
              ("host_veto", [], "", "skipped"), "a vetoed file stores no text")
    secret = _file(opts, "secret_text")
    ending, llm = _read(opts, secret, result=_text_result("db password: hunter2", sections=[]))
    assert_eq((ending, llm.calls, _saved(secret).text, _saved(secret).text_state),
              ("secret", [], "", "skipped"), "a secret in the text stores nothing")
    detail_secret = _file(opts, "secret_detail")
    ending, _ = _read(opts, detail_secret, llm=FakeLlm(_reply(detail="The password: hunter2 is here.")))
    assert_eq((_saved(detail_secret).summary, _saved(detail_secret).summary_reason), ("", "secret"),
              "a detail holding a secret is not stored")

    import time
    paced = _file(opts, "paced")
    redis = FakeRedis()
    redis.data[reading.HOUR_KEY.format(paced.group_id, int(time.time()) // 3600)] = str(10 ** 6)
    ending, llm = _read(opts, paced, redis=redis)
    assert_eq((ending, llm.calls), ("paced", []), "a group at its hourly share makes no call")


@th.django_unit_test("saved reading: only saved_reading writes FileReading, called only by the reading job")
def test_source_guard(opts):
    import re
    from mojo.apps import fileman

    root = os.path.dirname(fileman.__file__)
    writers, callers = [], []
    for folder, _, names in os.walk(root):
        for name in names:
            if not name.endswith(".py") or "migrations" in folder:
                continue
            path = os.path.join(folder, name)
            with open(path) as handle:
                source = handle.read()
            rel = os.path.relpath(path, root)
            if re.search(r"FileReading\.objects\.(create|update|get_or_create|bulk)", source) \
                    or re.search(r"FileReading\.objects\.[^\n]*\.update\(", source):
                writers.append(rel)
            if re.search(r"saved_reading\.(publish|publish_text|mark|begin|reset|queue_wait)\(", source):
                callers.append(rel)
    assert_eq(sorted(writers), ["services/saved_reading.py"], f"FileReading writers: {writers}")
    assert_eq(sorted(callers), ["services/reading.py"],
              f"saved_reading's writes are called only by the job: {callers}")


@th.django_unit_test("saved reading: the call's messages carry only the file's data")
def test_messages_only_file_data(opts):
    f = _file(opts, "messages")
    _, llm = _read(opts, f)
    messages, kwargs = llm.calls[0]
    assert_eq([m["role"] for m in messages], ["user"], "one user message")
    data = json.loads(messages[0]["content"][0]["text"].split("\n", 1)[1])
    assert_eq(sorted(data), ["content_type", "known_tags", "name", "pages", "partial", "pictures",
                             "sections", "text"], "only the file's data is sent")


# ---------------------------------------------------------------------------
# C5: upgrades and retries
# ---------------------------------------------------------------------------

@th.django_unit_test("saved reading: an upgrade of a described file makes one call and leaves the description and tags")
def test_upgrade(opts):
    from mojo.apps.fileman.models import FileDescription, FileTagLink
    from mojo.apps.fileman.services import describe, reading, tags

    f = _file(opts, "upgrade")
    describe.set_summary(f, "Short and old.", source="ai", checksum=reading.fingerprint(f))
    tags.edit(f, add=["Kept"], source="user")
    result, calls = _get(opts, f)
    assert_eq((result.status, len(calls)), ("pending", 1), "an on-demand request queues the upgrade")
    ending, llm = _read(opts, f, llm=FakeLlm(_reply("Short and new.", ["Other"])))
    assert_eq((ending, len(llm.calls)), ("done", 1), "one call")
    assert_eq(FileDescription.objects.get(file=f).summary, "Short and old.",
              "the description is untouched")
    assert_eq(sorted(link.tag.name for link in FileTagLink.objects.filter(file=f).select_related("tag")),
              ["Kept"], "no tag is suggested on an upgrade")
    result, _ = _get(opts, f)
    assert_eq((result.status, result.summary), ("ready", DETAIL), "the reading is ready")


@th.django_unit_test("saved reading: a retry after extraction reuses the stored text")
def test_retry_reuses_text(opts):
    from mojo.helpers.llm import LLMExecutionError
    from mojo.apps.fileman.services import reading

    f = _file(opts, "retry")
    extract = CountingExtract(_text_result())
    error = LLMExecutionError("provider_timeout")
    try:
        _read(opts, f, llm=FakeLlm(error=error), extract_fn=extract, last_attempt=False)
    except reading.Retry:
        pass
    else:
        raise AssertionError("a provider timeout before the last attempt must raise Retry")
    assert_eq((_saved(f).text_state, _saved(f).text), ("done", TEXT), "the extraction step was kept")
    ending, _ = _read(opts, f, extract_fn=extract)
    assert_eq((ending, extract.calls), ("done", 1), "the retry extracts nothing again")


@th.django_unit_test("saved reading: a reply without a usable detail is final for the version and never ready")
def test_bad_detail(opts):
    from mojo.apps.fileman.models import FileDescription

    f = _file(opts, "bad_detail")
    ending, _ = _read(opts, f, llm=FakeLlm(_reply("A lease.", detail=None)))
    assert_eq(FileDescription.objects.get(file=f).summary, "A lease.", "the description is still written")
    result, calls = _get(opts, f)
    assert_eq((result.status, result.reason, result.summary, calls), ("unavailable", "bad_reply", "", []),
              "the reading failed for this version and is not queued again")
    ending, llm = _read(opts, f)
    assert_eq((ending, llm.calls), ("unchanged", []), "the same bytes are not sent again")


@th.django_unit_test("saved reading: a reply with a detail at the cap parses and is stored whole")
def test_detail_at_cap(opts):
    from mojo.apps.fileman.services import saved_reading

    f = _file(opts, "at_cap")
    detail = ("word " * 2000)[:saved_reading.DETAIL_LIMIT].strip()
    ending, _ = _read(opts, f, llm=FakeLlm(_reply(detail=detail)))
    assert_eq((ending, len(_saved(f).summary)), ("done", len(detail)), "a detail at the cap is stored")


# ---------------------------------------------------------------------------
# Review fixes (verdict 266176): version state, page cursor, sweep cap
# ---------------------------------------------------------------------------

def _own_group(opts, key, f_list=()):
    """A test-owned group with reading on; moves `f_list` into it."""
    from mojo.apps.account.models import Group, Setting
    from mojo.apps.fileman.models import File

    Group.objects.filter(name=f"{PREFIX}{key}").delete()
    group = Group(name=f"{PREFIX}{key}")
    group.save()
    Setting.set("FILEMAN_READING_ENABLED", True, group=group)
    File.objects.filter(pk__in=[f.pk for f in f_list]).update(group_id=group.id)
    return group


@th.django_unit_test("saved reading: a delayed queue or reset for older bytes leaves a newer finished reading")
def test_delayed_queue_keeps_newer(opts):
    from django.core.files.uploadedfile import SimpleUploadedFile
    from mojo.apps.fileman.services import reading, saved_reading

    f = _file(opts, "delayed", data=b"first words")
    old = _fresh(f)
    old_fp = reading.fingerprint(old)
    f.on_rest_save_file("file", SimpleUploadedFile(
        f"{PREFIX}delayed.txt", b"the replacement words", content_type="text/plain"))
    f = _fresh(f)
    ending, _ = _read(opts, f)
    new_fp = reading.fingerprint(f)
    assert_eq(ending, "done", "the replacement is read")
    before = _saved(f)

    # The queueing that computed the old version resumes now.
    assert_eq(saved_reading.queue_wait(old, old_fp), False, "a delayed queue for older bytes writes nothing")
    assert_eq(saved_reading.reset(old, old_fp), False, "a delayed reset for older bytes writes nothing")
    row = _saved(f)
    assert_eq((row.version, row.summary_state, row.text, row.summary),
              (new_fp, "done", before.text, before.summary),
              "the newer version's finished reading is kept whole")
    result, calls = _get(opts, f)
    assert_eq((result.status, calls), ("ready", []), "it is still served, and nothing is queued again")


class _Job:
    def __init__(self, payload, attempt=1, max_retries=2):
        self.payload = payload
        self.attempt = attempt
        self.max_retries = max_retries


@th.django_unit_test("saved reading: an old worker that raises after newer bytes were queued leaves their wait to the sweep")
def test_late_worker_error_keeps_newer(opts):
    from datetime import timedelta
    from mojo.apps.fileman import asyncjobs
    from mojo.apps.fileman.services import describe, reading, saved_reading
    from mojo.helpers import dates

    f = _file(opts, "late_error", data=b"before")
    group = _own_group(opts, "late_error", [f])
    f = _fresh(f)
    # A person's description keeps the description path out of the way.
    describe.set_summary(f, "From a person.", source=describe.USER)

    def replace():
        _write(opts, f, b"replaced while the old worker waits")
        reading.queue(_fresh(f), installed=True)

    def read_fn(file, **kwargs):
        return reading.read(file, llm_call=FakeLlm(error=KeyError("unexpected"), during=replace),
                            extract_fn=lambda file, **kw: _text_result(), veto=lambda file: None,
                            redis=FakeRedis(), installed=True, **kwargs)

    with th.capture_publishes(_mine(opts)):
        result = asyncjobs.read_file(_Job({"file_id": f.pk}), read_fn=read_fn)
    new_fp = reading.fingerprint(_fresh(f))
    row = _saved(f)
    assert_eq(result, "completed:error", "the old worker's error completes the job")
    assert_eq((row.version, row.summary_state, row.summary_reason), (new_fp, "pending", ""),
              "the newer version stays waiting, not failed")

    later = dates.utcnow() + timedelta(hours=2)
    with th.capture_publishes(_mine(opts)) as calls:
        reading.sweep(now=later, redis=FakeRedis(), groups=[group.id], installed=True)
    assert_eq([c["payload"]["file_id"] for c in calls], [f.pk], "the sweep still recovers the newer version")

    # A job that raises on the version it read ends that version's wait.
    def read_current(file, **kwargs):
        return reading.read(file, llm_call=FakeLlm(error=KeyError("unexpected")),
                            extract_fn=lambda file, **kw: _text_result(), veto=lambda file: None,
                            redis=FakeRedis(), installed=True, **kwargs)

    with th.capture_publishes(_mine(opts)):
        result = asyncjobs.read_file(_Job({"file_id": f.pk}), read_fn=read_current)
    row = _saved(f)
    assert_eq((result, row.version, row.summary_state, row.summary_reason),
              ("completed:error", new_fp, "failed", "error"),
              "a job failing on the version it read ends that version's wait")

    def retry(file, **kwargs):
        return reading.read(file, llm_call=FakeLlm(error=reading.Retry("provider_unavailable")),
                            extract_fn=lambda file, **kw: _text_result(), veto=lambda file: None,
                            redis=FakeRedis(), installed=True, **kwargs)

    saved_reading.queue_wait(_fresh(f), new_fp)
    try:
        with th.capture_publishes(_mine(opts)):
            asyncjobs.read_file(_Job({"file_id": f.pk}), read_fn=retry)
    except reading.Retry:
        pass
    else:
        raise AssertionError("Retry must reach the job engine")
    assert_eq(_saved(f).summary_state, "pending", "a Retry leaves the wait for the next attempt")


@th.django_unit_test("saved reading: paging through one page ends at that page's end, and every cursor advances")
def test_page_cursor_ends(opts):
    f = _file(opts, "page_cursor")
    _read(opts, f)
    page_end = SECTIONS[0]["end"]

    seen, offset, steps = "", 0, 0
    while offset is not None and steps < 10:
        result, _ = _get(opts, f, page=1, offset=offset, limit=10)
        assert_true(result.next_offset is None or result.next_offset > offset,
                    f"a cursor must advance: {offset} -> {result.next_offset}")
        seen += result.text
        offset = result.next_offset
        steps += 1
    assert_eq((seen, steps), (TEXT[:page_end], 3),
              "page 1 is served whole in three windows, the last one short, then the cursor ends")

    whole, _ = _get(opts, f, page=1, limit=1000)
    assert_eq((whole.text, whole.next_offset), (TEXT[:page_end], None), "one window covering the page ends it")
    past, _ = _get(opts, f, page=1, offset=page_end, limit=10)
    assert_eq((past.text, past.next_offset), ("", None), "a cursor at the page's end serves nothing and ends")
    last, _ = _get(opts, f, page=2, offset=SECTIONS[1]["start"], limit=1000)
    assert_eq((last.text, last.next_offset), (TEXT[SECTIONS[1]["start"]:], None), "the final page ends too")


@th.django_unit_test("saved reading: the sweep's 20 per group are shared by the description and reading steps")
def test_sweep_shared_group_cap(opts):
    from datetime import timedelta
    from mojo.apps.fileman.services import describe, reading, saved_reading
    from mojo.helpers import dates

    described = [_file(opts, f"cap_d{index}") for index in range(15)]
    readings = [_file(opts, f"cap_r{index}") for index in range(15)]
    group = _own_group(opts, "sweep_cap", described + readings)
    for f in described:
        f = _fresh(f)
        describe.mark_pending(f)
        saved_reading.queue_wait(f, reading.fingerprint(f))
    for f in readings:
        f = _fresh(f)
        describe.set_summary(f, "From a person.", source=describe.USER)
        saved_reading.queue_wait(f, reading.fingerprint(f))

    later = dates.utcnow() + timedelta(hours=2)
    with th.capture_publishes(_mine(opts)) as calls:
        count = reading.sweep(now=later, redis=FakeRedis(), groups=[group.id], installed=True)
    ids = {c["payload"]["file_id"] for c in calls}
    assert_eq((count, len(ids)), (reading.SWEEP_PER_GROUP, reading.SWEEP_PER_GROUP),
              f"one group gets at most {reading.SWEEP_PER_GROUP} across both steps, got {count}")
    assert_true({f.pk for f in described} <= ids, "the description step's rows come first")
