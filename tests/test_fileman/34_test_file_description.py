"""A summary on each file, signals, and a switch per group (maestro #12677).

A file has a short summary with a state, a reason, a source and a checksum,
held in its own `FileDescription` row. One service writes it; REST reaches it
through the file's `description` action. Three signals announce an upload
finishing, a description or tags changing, and a tag being renamed or
deleted. `reading_enabled(group)` is the switch. `search=` covers the summary.

Test-owned data only: groups `fdesc_*`, users `fdesc_*`, filesystem managers
under one temporary folder. Group-scoped Setting rows use a literal key on a
test-owned group. Signal receivers are connected for one test and only count
this file's own ids. The global settings value is covered in
`test_fileman_extended_serial/9_test_reading_switch_global.py`.
"""

TESTIT_TIER = "framework"

import json
import os
import tempfile

from testit import helpers as th
from testit.helpers import assert_eq, assert_true


PREFIX = "fdesc_"
PASSWORD = "fdesc-pass-99!"
MEMBER = "fdesc_member"       # `files` in A
VIEWER = "fdesc_viewer"       # `view_fileman` in A: may read, not save
USERS = [MEMBER, VIEWER]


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
    Group.objects.filter(name__startswith=PREFIX, parent__isnull=False).delete()
    Group.objects.filter(name__startswith=PREFIX).delete()
    User.objects.filter(username__in=USERS).delete()


@th.django_unit_setup()
@th.requires_app("mojo.apps.fileman")
def setup_file_description(opts):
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

    users = {name: make_user(name) for name in USERS}
    groups = {}
    for key in ("a", "parent", "off"):
        group = Group(name=f"{PREFIX}{key}")
        group.save()
        groups[key] = group
    child = Group(name=f"{PREFIX}child", parent=groups["parent"])
    child.save()
    groups["child"] = child

    member = groups["a"].add_member(users[MEMBER])
    member.add_permission("files")
    member.save()
    viewer = groups["a"].add_member(users[VIEWER])
    viewer.add_permission("view_fileman")
    viewer.save()

    opts.tmpdir = tempfile.mkdtemp(prefix=PREFIX)
    manager = FileManager(
        name=f"{PREFIX}a", backend_type="file",
        backend_url=f"file:///{PREFIX}a", is_active=True,
        group=groups["a"], is_default=True)
    manager.save()
    manager.set_setting("base_path", opts.tmpdir)
    manager.set_setting("use_shortlinks", False)
    manager.save(update_fields=["mojo_secrets", "modified"])
    opts.fm = manager.id
    opts.group = {key: group.id for key, group in groups.items()}


def _login(opts, username):
    assert_true(opts.client.login(username, PASSWORD), f"{username} login must succeed")


def _file(opts, name, status="completed"):
    """A file row in group A, completed unless told otherwise."""
    from mojo.apps.account.models import User
    from mojo.apps.fileman.models import File, FileManager

    row = File(filename=f"{PREFIX}{name}.txt", content_type="text/plain",
               file_manager=FileManager.objects.get(pk=opts.fm),
               group_id=opts.group["a"], user=User.objects.get(username=MEMBER))
    row.on_rest_pre_save({}, True)
    row.upload_status = status
    row.save()
    return row


def _write_bytes(opts, row):
    path = os.path.join(opts.tmpdir, row.storage_file_path.lstrip("/"))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as handle:
        handle.write("test")


def _row(file):
    from mojo.apps.fileman.models import FileDescription
    return FileDescription.objects.filter(file_id=file.pk).first()


class _Heard:
    """Connect a receiver to `signal` for one test; record only `ids`."""

    def __init__(self, signal, key, ids, fail=False):
        self.signal, self.key, self.ids, self.fail = signal, key, set(ids), fail
        self.calls = []

    def __call__(self, sender, **kwargs):
        if kwargs.get(self.key) not in self.ids:
            return
        self.calls.append(dict(kwargs, sender=sender))
        if self.fail:
            raise RuntimeError("a receiver that fails")

    def __enter__(self):
        self.signal.connect(self, weak=False)
        return self

    def __exit__(self, *exc):
        self.signal.disconnect(self)
        return False


def _count_queries(fn, needle):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    connection.queries_log.clear()
    with CaptureQueriesContext(connection) as captured:
        result = fn()
    return result, [q["sql"] for q in captured.captured_queries if needle in q["sql"]]


def _local_request(path, params, username, group_id):
    from django.test import RequestFactory
    from mojo.apps.account.models import Group, User
    from mojo.helpers.request_parser import parse_request_data

    request = RequestFactory().get(path, params)
    request.DATA = parse_request_data(request)
    request.user = User.objects.get(username=username)
    request.group = Group.objects.get(pk=group_id)
    return request


# ---------------------------------------------------------------------------
# 1. A summary of at most 1,000 characters, saveable through REST by whoever
#    may save the file. The state, reason, source and time are server-only.
# ---------------------------------------------------------------------------

@th.django_unit_test("a person saves a summary through REST; it is cleaned and cut at 1,000")
def test_save_summary_over_rest(opts):
    row = _file(opts, "rest_save")
    _login(opts, MEMBER)
    read = opts.client.get(f"/api/fileman/file/{row.id}")
    assert_eq(read.response.data.description, None, "an undescribed file says description: null")

    saved = opts.client.post(f"/api/fileman/file/{row.id}", {"description": {
        "summary": "  An invoice\x00 from Acme.\r\nPaid.  ",
        "state": "failed", "source": "ai", "reason": "error", "at": 1}})
    assert_eq(saved.status_code, 200, f"the save succeeds: {saved.response}")
    payload = saved.response.data.description
    assert_eq(payload.summary, "An invoice from Acme.\nPaid.",
              "the summary is stripped and loses control characters, keeping the line break")
    assert_eq((payload.state, payload.reason, payload.source), ("done", "", "user"),
              f"state, reason and source are the server's, not the body's: {payload}")
    assert_true(payload.at is not None, "the time it was written is shown")
    assert_eq(sorted(payload.keys()), ["at", "reason", "source", "state", "summary"],
              "the payload is exactly summary, state, reason, source, at")
    assert_eq(_row(row).checksum, "", "a person's summary records no checksum")

    long = opts.client.post(f"/api/fileman/file/{row.id}", {"description": {"summary": "x" * 1500}})
    assert_eq(long.status_code, 200, f"a long summary is accepted: {long.response}")
    assert_eq(len(long.response.data.description.summary), 1000, "and cut to 1,000 characters")

    refused = opts.client.post(f"/api/fileman/file/{row.id}", {"description": "plain text"})
    assert_eq(refused.status_code, 400, f"description must be an object: {refused.response}")

    _login(opts, VIEWER)
    denied = opts.client.post(f"/api/fileman/file/{row.id}", {"description": {"summary": "mine"}})
    assert_true(denied.status_code in (401, 403), f"a viewer cannot save a summary: {denied.response}")
    assert_eq(len(_row(row).summary), 1000, "the viewer's attempt wrote nothing")


@th.django_unit_test("a summary in the body of a create is written after the file exists")
def test_summary_on_create(opts):
    from mojo.apps.fileman.models import File

    _login(opts, MEMBER)
    made = opts.client.post("/api/fileman/file", {
        "filename": f"{PREFIX}created.txt", "content_type": "text/plain",
        "group": opts.group["a"], "description": {"summary": "Made with a summary"}})
    assert_eq(made.status_code, 200, f"the create succeeds: {made.response}")
    file = File.objects.get(pk=made.response.data.id)
    assert_eq(_row(file).summary, "Made with a summary", "the summary row belongs to the new file")


# ---------------------------------------------------------------------------
# 2. A person's summary is never overwritten by the reader or host code; a
#    person clearing it frees the file; sending the payload back unchanged
#    never turns an AI summary into a person's.
# ---------------------------------------------------------------------------

@th.django_unit_test("host and AI writes never replace a person's summary; clearing frees the file")
def test_person_summary_wins(opts):
    from mojo.apps.fileman.services import describe

    row = _file(opts, "person_wins")
    assert_true(describe.set_summary(row, "A person wrote this", source="user"), "a person writes")
    assert_true(not describe.set_summary(row, "The reader's view", source="ai", checksum="md5:ab"),
                "an AI write over a person's summary changes nothing")
    assert_true(not describe.set_summary(row, "Host view", source="crm"),
                "a host write over a person's summary changes nothing")
    assert_true(not describe.mark_failed(row, "error"), "a state change never touches it either")
    stored = _row(row)
    assert_eq((stored.summary, stored.source, stored.state), ("A person wrote this", "user", "done"),
              "the person's summary stands")

    assert_true(describe.set_summary(row, "", source="user"), "a person clears their summary")
    stored = _row(row)
    assert_eq((stored.summary, stored.source, stored.state, stored.described_at),
              ("", "", "", None), "clearing empties summary, source, state and time")
    assert_true(describe.set_summary(row, "The reader's view", source="ai", checksum="md5:ab"),
                "after a clear, the next AI write lands")
    stored = _row(row)
    assert_eq((stored.summary, stored.source, stored.checksum), ("The reader's view", "ai", "md5:ab"),
              "the AI summary is stored with its checksum")

    try:
        describe.set_summary(row, "Bad", source="Not A Word")
        assert_true(False, "a source that is not a short word is refused")
    except Exception as error:
        assert_true("source" in str(error), f"the refusal names the source: {error}")


@th.django_unit_test("sending the payload back unchanged keeps an AI summary the AI's")
def test_payload_round_trip_keeps_source(opts):
    from mojo.apps.fileman.services import describe

    row = _file(opts, "round_trip")
    describe.set_summary(row, "Written by the reader", source="ai", checksum="md5:cd")
    _login(opts, MEMBER)
    read = opts.client.get(f"/api/fileman/file/{row.id}")
    payload = read.response.data
    sent = opts.client.post(f"/api/fileman/file/{row.id}", {
        "filename": payload.filename, "description": dict(payload.description)})
    assert_eq(sent.status_code, 200, f"the round trip succeeds: {sent.response}")
    stored = _row(row)
    assert_eq((stored.summary, stored.source, stored.checksum),
              ("Written by the reader", "ai", "md5:cd"), "the summary is still the AI's")

    other = opts.client.post(f"/api/fileman/file/{row.id}", {"description": {"state": "done"}})
    assert_eq(other.status_code, 200, f"a body without summary is accepted: {other.response}")
    assert_eq(_row(row).source, "ai", "and changes nothing")


@th.django_unit_test("a file save cannot write the summary row directly, only through description")
def test_file_save_cannot_write_relation(opts):
    from mojo.apps.fileman.services import describe

    row = _file(opts, "direct_relation")
    describe.set_summary(row, "Written by the reader", source="ai", checksum="md5:ef")
    elsewhere = _file(opts, "direct_relation_other")
    elsewhere.group_id = opts.group["off"]
    elsewhere.save(update_fields=["group"])
    _login(opts, MEMBER)

    opts.client.post(f"/api/fileman/file/{row.id}", {"file_description": {
        "summary": "Forged", "source": "user", "state": "skipped"}})
    stored = _row(row)
    assert_eq((stored.summary, stored.source, stored.state, stored.checksum),
              ("Written by the reader", "ai", "done", "md5:ef"),
              f"a nested file_description write changes nothing: {stored.summary!r}/{stored.source}")

    opts.client.post(f"/api/fileman/file/{row.id}", {"file_description": {"file": elsewhere.id}})
    assert_eq(_row(row).file_id, row.id, "the summary row cannot be moved to another file")
    assert_eq(_row(elsewhere), None, "and the other group's file gains no summary")

    saved = opts.client.post(f"/api/fileman/file/{row.id}", {"description": {"summary": "A person's"}})
    assert_eq(saved.status_code, 200, f"the description key still works: {saved.response}")
    assert_eq((_row(row).summary, _row(row).source), ("A person's", "user"),
              "and writes through the service")


# ---------------------------------------------------------------------------
# 3. States and reasons: pending, skipped and failed, with a checked reason.
# ---------------------------------------------------------------------------

@th.django_unit_test("mark_pending/skipped/failed set the state; a bad reason is refused")
def test_states_and_reasons(opts):
    from mojo.apps.fileman.services import describe

    row = _file(opts, "states")
    assert_true(describe.mark_pending(row), "pending is recorded")
    assert_eq((_row(row).state, _row(row).reason), ("pending", ""), "pending has no reason")
    assert_true(describe.mark_skipped(row, "too_large"), "skipped is recorded")
    assert_eq((_row(row).state, _row(row).reason), ("skipped", "too_large"), "with its reason")
    assert_true(describe.mark_failed(row, "crm_veto"), "a host word is a reason")
    assert_eq((_row(row).state, _row(row).reason), ("failed", "crm_veto"), "failed with its reason")
    for bad in ("Too Large", "", "x" * 33, None, "no-dashes"):
        try:
            describe.mark_skipped(row, bad)
            assert_true(False, f"reason {bad!r} must be refused")
        except Exception as error:
            assert_true("reason" in str(error), f"the refusal names the reason: {error}")
    assert_eq(_row(row).state, "failed", "a refused reason wrote nothing")


# ---------------------------------------------------------------------------
# 4. The switch: install setting first (no query when off), then the group,
#    a parent, or (extended_serial) the global value. A file with no group is off.
# ---------------------------------------------------------------------------

@th.django_unit_test("reading_enabled: off when the install is off, with no query")
def test_switch_off_without_install(opts):
    from mojo.apps.account.models import Group, Setting
    from mojo.apps.fileman.services import describe

    group = Group.objects.get(pk=opts.group["a"])
    Setting.set("FILEMAN_READING_ENABLED", True, group=group)
    try:
        answer, queries = _count_queries(lambda: describe.reading_enabled(group), "")
        assert_eq(answer, False, "with FILEMAN_READING unset, reading is off even where the group says yes")
        assert_eq(queries, [], f"an install that never turned reading on pays no query: {queries}")
        assert_eq(describe.reading_enabled(None, installed=True), False, "a file with no group is off")
        assert_eq(describe.reading_enabled(group, installed=True), True, "installed and the group says yes")
    finally:
        Setting.remove("FILEMAN_READING_ENABLED", group=group)


@th.django_unit_test("reading_enabled: on through the group or a parent, off by default")
def test_switch_group_and_parent(opts):
    from mojo.apps.account.models import Group, Setting
    from mojo.apps.fileman.services import describe

    parent = Group.objects.get(pk=opts.group["parent"])
    child = Group.objects.get(pk=opts.group["child"])
    off = Group.objects.get(pk=opts.group["off"])
    assert_eq(describe.reading_enabled(off, installed=True), False, "no setting anywhere: off")
    Setting.set("FILEMAN_READING_ENABLED", True, group=parent)
    try:
        assert_eq(describe.reading_enabled(child, installed=True), True, "a parent's yes reaches the child")
        Setting.set("FILEMAN_READING_ENABLED", False, group=child)
        assert_eq(describe.reading_enabled(child, installed=True), False, "the child's own no wins")
    finally:
        Setting.remove("FILEMAN_READING_ENABLED", group=child)
        Setting.remove("FILEMAN_READING_ENABLED", group=parent)


# ---------------------------------------------------------------------------
# 5. Nothing reads the switch at upload: no row, no state, no setting read.
# 6. Each signal fires once, after commit; a failing receiver fails nothing.
# ---------------------------------------------------------------------------

@th.django_unit_test("an upload with reading on behaves as with it off: no row, no setting read")
def test_upload_ignores_switch(opts):
    from mojo.apps.account.models import Group, Setting
    from mojo.apps.fileman.models import File

    group = Group.objects.get(pk=opts.group["a"])
    Setting.set("FILEMAN_READING_ENABLED", True, group=group)
    try:
        row = _file(opts, "upload_on", status=File.PENDING)
        _write_bytes(opts, row)
        done, queries = _count_queries(lambda: row.mark_as_completed(commit=True), "FILEMAN_READING")
        assert_true(done, "the upload completes")
        assert_eq(queries, [], f"completing an upload never reads the reading switch: {queries}")
        assert_eq(_row(row), None, "and makes no description row")
    finally:
        Setting.remove("FILEMAN_READING_ENABLED", group=group)


@th.django_unit_test("file_completed fires once after the upload commits; a failing receiver fails nothing")
def test_file_completed_signal(opts):
    from django.db import transaction
    from mojo.apps.fileman import signals
    from mojo.apps.fileman.models import File

    row = _file(opts, "signal_upload", status=File.PENDING)
    _write_bytes(opts, row)
    with _Heard(signals.file_completed, "file_id", [row.id]) as heard, \
            _Heard(signals.file_completed, "file_id", [row.id], fail=True) as failing:
        with transaction.atomic():
            assert_true(row.mark_as_completed(commit=True), "the upload completes")
            assert_eq(heard.calls, [], "nothing is sent before the commit")
        assert_eq(len(heard.calls), 1, f"sent once after the commit: {heard.calls}")
        assert_eq(heard.calls[0]["group_id"], opts.group["a"], "with the file's group id")
        assert_true(heard.calls[0]["sender"] is File, "sender is File")
        assert_eq(len(failing.calls), 1, "the failing receiver was called too")
        assert_true(not row.mark_as_completed(commit=True), "a second completion is no transition")
        assert_eq(len(heard.calls), 1, "and sends nothing")
    row.refresh_from_db()
    assert_eq(row.upload_status, File.COMPLETED, "a receiver that raised did not fail the upload")


@th.django_unit_test("file_described fires after a summary, state or tags change, never on no change")
def test_file_described_signal(opts):
    from django.db import transaction
    from mojo.apps.fileman import signals
    from mojo.apps.fileman.services import describe, tags

    row = _file(opts, "signal_described")
    with _Heard(signals.file_described, "file_id", [row.id]) as heard, \
            _Heard(signals.file_described, "file_id", [row.id], fail=True):
        with transaction.atomic():
            describe.set_summary(row, "First", source="ai")
            assert_eq(heard.calls, [], "nothing before the commit")
        assert_eq([c["changed"] for c in heard.calls], [frozenset({"summary", "state"})],
                  "a first summary changes summary and state")
        describe.mark_failed(row, "error")
        describe.mark_failed(row, "error")
        tags.edit(row, add=["Signaltag"], source="user")
        tags.edit(row, add=["Signaltag"], source="user")
        describe.set_summary(row, "Mine", source="user")
        describe.set_summary(row, "Mine", source="user")
    assert_eq([c["changed"] for c in heard.calls], [
        frozenset({"summary", "state"}), frozenset({"state"}), frozenset({"tags"}),
        frozenset({"summary", "state"})], f"one signal per real change: {heard.calls}")
    assert_eq(_row(row).summary, "Mine", "a receiver that raised failed no save")


@th.django_unit_test("file_tag_changed fires after a tag is renamed and after it is deleted")
def test_file_tag_changed_signal(opts):
    from mojo.apps.fileman import signals
    from mojo.apps.fileman.models import FileTag

    tag = FileTag(group_id=opts.group["a"])
    tag.set_name("Signalrename")
    tag.save()
    # Saved in this process (the test server is another one), through the
    # same REST save path a POST takes.
    request = _local_request(f"/api/fileman/tag/{tag.id}", {}, MEMBER, opts.group["a"])
    with _Heard(signals.file_tag_changed, "tag_id", [tag.id]) as heard:
        tag.on_rest_save(request, {"name": "Signalrename"})
        assert_eq(heard.calls, [], "an unchanged name sends nothing")
        tag.on_rest_save(request, {"name": "Signalnew"})
        assert_eq(FileTag.objects.get(pk=tag.pk).name, "Signalnew", "the rename is saved")
        tag.delete()
    assert_eq([(c["action"], c["group_id"]) for c in heard.calls],
              [("renamed", opts.group["a"]), ("deleted", opts.group["a"])],
              f"one renamed and one deleted, with the group id: {heard.calls}")


# ---------------------------------------------------------------------------
# 7. search= matches name, tags and summary; the payload costs no query.
# ---------------------------------------------------------------------------

@th.django_unit_test("search= finds a file by its summary, and by words split across tag and summary")
def test_search_by_summary(opts):
    from mojo.apps.fileman.services import describe, tags

    summary = _file(opts, "search_one")
    both = _file(opts, "search_two")
    plain = _file(opts, "search_three")
    describe.set_summary(summary, "Quarterly kangaroo report", source="ai")
    describe.set_summary(both, "Notes on the echidna", source="user")
    tags.edit(both, add=["Marsupialfile"], source="user")
    base = {"group": opts.group["a"], "size": 50}
    _login(opts, MEMBER)

    def search(query):
        found = opts.client.get("/api/fileman/file", params=dict(base, search=query))
        return sorted(row["id"] for row in found.response.data)

    assert_eq(search("KANGAROO"), [summary.id], "a summary word matches, case-insensitively")
    assert_eq(search("echidna marsupial"), [both.id], "one word in the summary, one in a tag")
    assert_eq(search("search_ -kangaroo"), sorted([both.id, plain.id]),
              "-word excludes a file by its summary; the filename still matches")


@th.django_unit_test("the payload's description costs no query per file on a 20-file page")
def test_payload_description_no_extra_query(opts):
    from mojo.apps.fileman.models import File
    from mojo.apps.fileman.services import describe

    rows = [_file(opts, f"page_{n:02d}") for n in range(20)]
    for row in rows[::2]:
        describe.set_summary(row, f"Summary {row.id}", source="ai")
    request = _local_request("/api/fileman/file", {
        "group": opts.group["a"], "size": 20, "filename__startswith": f"{PREFIX}page_"},
        MEMBER, opts.group["a"])
    response, queries = _count_queries(
        lambda: File.on_rest_handle_list(request), "fileman_filedescription")
    body = json.loads(response.content)
    assert_eq(len(body["data"]), 20, f"one page of 20 files: {body.get('error')}")
    assert_eq(len(queries), 1, f"the description comes from the page query's join: {queries}")
    for item in body["data"]:
        expected = f"Summary {item['id']}" if item["id"] in {r.id for r in rows[::2]} else None
        got = item["description"]["summary"] if item["description"] else None
        assert_eq(got, expected, f"each row carries its own description: {item['description']}")


# ---------------------------------------------------------------------------
# 8. The fileman_file table is not altered; deleting a file deletes its row.
# ---------------------------------------------------------------------------

@th.django_unit_test("the file table has no summary columns; a file's delete removes its description")
def test_file_table_untouched(opts):
    from mojo.apps.fileman.models import File, FileDescription
    from mojo.apps.fileman.services import describe

    columns = {field.column for field in File._meta.concrete_fields}
    for name in ("summary", "state", "reason", "source", "described_at"):
        assert_true(name not in columns, f"fileman_file has no {name} column")
    row = _file(opts, "cascade")
    describe.set_summary(row, "Goes with the file", source="ai")
    file_id = row.id
    row.delete()
    assert_true(not FileDescription.objects.filter(file_id=file_id).exists(),
                "the description row goes with its file")
