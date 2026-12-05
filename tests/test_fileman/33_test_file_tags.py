"""Tags on files (#12676).

A group owns its tags; a file carries tags of its own group through link rows
that record the source and a state (suggested, kept, removed). One service
writes them; REST reaches it through the file's `edit_tags` action.

Test-owned data only: groups `file_tags_a` and `file_tags_b`, a filesystem
manager per group under one temporary folder, users made here. No patch.
"""

TESTIT_TIER = "framework"

import tempfile

from testit import helpers as th
from testit.helpers import assert_eq, assert_true


PREFIX = "file_tags_"
PASSWORD = "file-tags-pass-99!"
MEMBER = "file_tags_member"    # `files` in A
VIEWER = "file_tags_viewer"    # `view_fileman` in A: can attach, not create
OWNER = "file_tags_owner"      # plain member of A, owns a file
B_MEMBER = "file_tags_bmember" # `files` in B
ADMIN = "file_tags_admin"      # superuser
USERS = [MEMBER, VIEWER, OWNER, B_MEMBER, ADMIN]


def _clear():
    from mojo.apps.account.models import Group, GroupMember, User
    from mojo.apps.fileman.models import File, FileManager, FileTag

    FileTag.objects.filter(group__name__startswith=PREFIX).delete()
    File.objects.filter(file_manager__name__startswith=PREFIX).delete()
    FileManager.objects.filter(name__startswith=PREFIX).delete()
    GroupMember.objects.filter(group__name__startswith=PREFIX).delete()
    Group.objects.filter(name__startswith=PREFIX).delete()
    User.objects.filter(username__in=USERS).delete()


@th.django_unit_setup()
@th.requires_app("mojo.apps.fileman")
def setup_file_tags(opts):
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

    def grant(group, user, *perms):
        member = group.add_member(user)
        for perm in perms:
            member.add_permission(perm)
        member.save()

    users = {name: make_user(name) for name in USERS}
    users[ADMIN].is_superuser = True
    users[ADMIN].save()

    group_a = Group(name=f"{PREFIX}a")
    group_a.save()
    group_b = Group(name=f"{PREFIX}b")
    group_b.save()
    grant(group_a, users[MEMBER], "files")
    grant(group_a, users[VIEWER], "view_fileman")
    grant(group_a, users[OWNER])
    grant(group_b, users[B_MEMBER], "files")

    tmpdir = tempfile.mkdtemp(prefix=PREFIX)

    def make_manager(name, group):
        manager = FileManager(
            name=f"{PREFIX}{name}", backend_type="file",
            backend_url=f"file:///{PREFIX}{name}", is_active=True, group=group, is_default=True)
        manager.save()
        manager.set_setting("base_path", tmpdir)
        manager.set_setting("use_shortlinks", False)
        manager.save(update_fields=["mojo_secrets", "modified"])
        return manager.id

    opts.fm_a = make_manager("a", group_a)
    opts.fm_b = make_manager("b", group_b)
    opts.group_a = group_a.id
    opts.group_b = group_b.id
    opts.user_ids = {name: user.id for name, user in users.items()}


# --- helpers -----------------------------------------------------------------

def _login(opts, username):
    assert_true(opts.client.login(username, PASSWORD), f"{username} login must succeed")


def _file(opts, filename, username=MEMBER, group="a"):
    from mojo.apps.fileman.models import File, FileManager

    manager = FileManager.objects.get(pk=opts.fm_a if group == "a" else opts.fm_b)
    row = File(filename=f"{PREFIX}{filename}", content_type="text/plain", file_manager=manager,
               group_id=manager.group_id, user_id=opts.user_ids[username])
    row.on_rest_pre_save({}, True)
    row.upload_status = File.COMPLETED
    row.save()
    return row


def _tag(opts, name, group="a"):
    from mojo.apps.fileman.models import FileTag
    from mojo.apps.fileman.services import tags

    clean, key = tags.clean_name(name)
    return FileTag.objects.create(
        group_id=opts.group_a if group == "a" else opts.group_b, name=clean, key=key)


def _edit(opts, file_id, body):
    return opts.client.post(f"/api/fileman/file/{file_id}", {"edit_tags": body})


def _state(file_id, tag_id):
    from mojo.apps.fileman.models import FileTagLink

    link = FileTagLink.objects.filter(file_id=file_id, tag_id=tag_id).first()
    return link.state if link else None


def _error(resp):
    return str((resp.json or {}).get("error", ""))


def _list(opts, query):
    resp = opts.client.get(f"/api/fileman/file?group={opts.group_a}&size=50&{query}")
    assert_eq(resp.status_code, 200, f"file list {query} must succeed: {resp.response}")
    return resp


def _ids(resp):
    return sorted(row["id"] for row in resp.response.data)


# --- names and the tag list ----------------------------------------------------

@th.django_unit_test("tag names: cleaned, case and spacing make one key, bad names refused")
def test_clean_name(opts):
    from mojo import errors as me
    from mojo.apps.fileman.services import tags

    assert_eq(tags.clean_name("  Big   Invoice "), ("Big Invoice", "big invoice"),
              "outer spaces strip and inner runs collapse")
    assert_eq(tags.clean_name("BIG invoice")[1], tags.clean_name("big  Invoice")[1],
              "case and spacing must not make a different key")
    for bad in ["", "   ", "a,b", "line\nbreak", "tab\there", "x" * 65, 12, None]:
        try:
            tags.clean_name(bad)
        except me.ValueException:
            continue
        assert_true(False, f"clean_name must refuse {bad!r}")


@th.django_unit_test("tag REST: create, duplicate, rename, rename onto another, delete")
def test_tag_crud(opts):
    from mojo.apps.fileman.models import FileTag, FileTagLink

    _login(opts, MEMBER)
    resp = opts.client.post("/api/fileman/tag", {"group": opts.group_a, "name": "  Contract "})
    assert_eq(resp.status_code, 200, f"a member with files must create a tag: {resp.response}")
    tag_id = resp.response.data["id"]
    tag = FileTag.objects.get(pk=tag_id)
    assert_eq((tag.group_id, tag.name, tag.key), (opts.group_a, "Contract", "contract"),
              "the tag must be stamped with the group and cleaned")

    resp = opts.client.post("/api/fileman/tag", {"group": opts.group_a, "name": "CONTRACT"})
    assert_eq(resp.status_code, 400, "a case-only duplicate must be refused")
    assert_true("Contract" in _error(resp) and str(tag_id) in _error(resp),
                f"the refusal must name the existing tag and its id: {_error(resp)}")

    other = opts.client.post("/api/fileman/tag", {"group": opts.group_a, "name": "Receipt"})
    other_id = other.response.data["id"]
    resp = opts.client.post(f"/api/fileman/tag/{other_id}", {"name": "contract"})
    assert_eq(resp.status_code, 400, "renaming onto an existing tag must be refused")
    assert_true("Contract" in _error(resp), f"the refusal must name the tag: {_error(resp)}")

    row = _file(opts, "crud.txt")
    assert_eq(_edit(opts, row.id, {"add_ids": [tag_id]}).status_code, 200, "attach must succeed")
    resp = opts.client.post(f"/api/fileman/tag/{tag_id}", {"name": "Agreement"})
    assert_eq(resp.status_code, 200, f"rename must succeed: {resp.response}")
    names = [t["name"] for t in opts.client.get(f"/api/fileman/file/{row.id}").response.data["tags"]]
    assert_eq(names, ["Agreement"], "the file must follow the rename")

    resp = opts.client.delete(f"/api/fileman/tag/{tag_id}")
    assert_eq(resp.status_code, 200, f"delete must succeed: {resp.response}")
    assert_true(not FileTagLink.objects.filter(tag_id=tag_id).exists(), "delete must take the tag off its files")


@th.django_unit_test("tag list: file_count per tag, one query for the page")
def test_tag_file_count(opts):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from mojo.apps.fileman.models import FileTag
    from mojo.apps.fileman.services import tags

    t1, t2 = _tag(opts, "count one"), _tag(opts, "count two")
    f1, f2 = _file(opts, "count1.txt"), _file(opts, "count2.txt")
    tags.edit(f1, add_ids=[t1.id, t2.id])
    tags.edit(f2, add_ids=[t1.id], source="ingest")
    tags.edit(f1, remove=[t2.id])

    _login(opts, MEMBER)
    resp = opts.client.get(f"/api/fileman/tag?group={opts.group_a}&search=count&size=50")
    counts = {row["name"]: row["file_count"] for row in resp.response.data}
    assert_eq(counts, {"count one": 2, "count two": 0},
              "file_count must count suggested and kept links only")

    connection.queries_log.clear()
    with CaptureQueriesContext(connection) as captured:
        rows = list(FileTag.with_file_counts(FileTag.objects.filter(pk__in=[t1.id, t2.id])))
        [row.get_file_count() for row in rows]
    assert_eq(len(captured.captured_queries), 1, "the counts must come from the one list query")


# --- the link rules ------------------------------------------------------------

@th.django_unit_test("edit_tags: a person keeps, host code suggests, a person can keep a suggestion")
def test_states(opts):
    from mojo.apps.fileman.models import FileTag, FileTagLink
    from mojo.apps.fileman.services import tags

    row = _file(opts, "states.txt")
    _login(opts, MEMBER)
    resp = _edit(opts, row.id, {"add": ["Invoice", "2024"]})
    assert_eq(resp.status_code, 200, f"a member must tag a file: {resp.response}")
    payload = {t["name"]: t["state"] for t in resp.response.data["tags"]}
    assert_eq(payload, {"Invoice": "kept", "2024": "kept"}, "the response must carry the new tags, kept")
    link = FileTagLink.objects.get(file=row, tag__key="invoice")
    assert_eq((link.source, link.added_by_id), ("user", opts.user_ids[MEMBER]),
              "a person's link must record the source and who added it")

    changed = tags.edit(row, add=["Paid"], source="ingest")
    paid = FileTag.objects.get(group_id=opts.group_a, key="paid")
    assert_eq(changed, {paid.id}, "edit must return the changed tag ids")
    assert_eq(_state(row.id, paid.id), "suggested", "host code must suggest")
    assert_eq(_list(opts, f"tags={paid.id}").response.count, 1, "a suggestion must count for filters at once")

    resp = _edit(opts, row.id, {"keep": [paid.id]})
    assert_eq(resp.status_code, 200, f"keep must succeed: {resp.response}")
    assert_eq(_state(row.id, paid.id), "kept", "a person can keep a suggested tag")


@th.django_unit_test("edit_tags: a removed tag stays removed until a person adds it")
def test_removed_sticks(opts):
    from mojo.apps.fileman.services import tags

    row = _file(opts, "removed.txt")
    tag = _tag(opts, "draft")
    tags.edit(row, add_ids=[tag.id], source="ai")
    _login(opts, MEMBER)
    assert_eq(_edit(opts, row.id, {"remove": [tag.id]}).status_code, 200, "remove must succeed")
    assert_eq(_state(row.id, tag.id), "removed", "remove must leave a mark")
    assert_eq(_list(opts, f"tags={tag.id}").response.count, 0, "a removed tag must not match a filter")

    tags.edit(row, add=["Draft"], source="ai")
    tags.edit(row, add_ids=[tag.id], source="ingest")
    assert_eq(_state(row.id, tag.id), "removed", "the reader and host code must not bring it back")

    resp = _edit(opts, row.id, {"add": ["DRAFT"]})
    assert_eq(resp.status_code, 200, f"a person's re-add must succeed: {resp.response}")
    assert_eq(_state(row.id, tag.id), "kept", "a person adding it again makes it kept")


@th.django_unit_test("edit_tags: body shape is strict")
def test_body_shape(opts):
    row = _file(opts, "shape.txt")
    tag = _tag(opts, "shape")
    _login(opts, MEMBER)
    for body, label in [
            ({"add_ids": [tag.id], "remove": [tag.id]}, "an id in two lists"),
            ({"add_ids": [str(tag.id)]}, "a numeric string id"),
            ({"keep": [True]}, "a boolean id"),
            ({"add": [5]}, "a number as a name"),
            ({"rename": ["x"]}, "an unknown key"),
            (["x"], "a list body")]:
        resp = _edit(opts, row.id, body)
        assert_eq(resp.status_code, 400, f"{label} must be refused: {resp.response}")
    assert_eq(_state(row.id, tag.id), None, "a refused edit must change nothing")


@th.django_unit_test("edit_tags: at most 32 tags; a person is refused, host code is trimmed")
def test_file_cap(opts):
    from mojo.apps.fileman.models import FileTagLink
    from mojo.apps.fileman.services import tags

    row = _file(opts, "cap.txt")
    tags.edit(row, add=[f"cap {i}" for i in range(32)])
    _login(opts, MEMBER)
    resp = _edit(opts, row.id, {"add": ["cap extra"]})
    assert_eq(resp.status_code, 400, f"a 33rd tag must be refused: {resp.response}")
    assert_true("32" in _error(resp), f"the refusal must say the limit: {_error(resp)}")

    other = _file(opts, "cap_host.txt")
    tags.edit(other, add=[f"cap {i}" for i in range(30)])
    tags.edit(other, add=["cap 30", "cap 31", "cap extra 2", "cap extra 3"], source="ingest")
    live = FileTagLink.objects.filter(file=other, state__in=tags.LIVE).count()
    assert_eq(live, 32, "host code's adds must be trimmed to the cap")


@th.django_unit_test("edit_tags: a file with no group cannot be tagged and says why")
def test_no_group(opts):
    from mojo import errors as me
    from mojo.apps.fileman.services import tags

    row = _file(opts, "nogroup.txt")
    row.group = None
    row.save(update_fields=["group"])
    try:
        tags.edit(row, add=["anything"])
    except me.ValueException as err:
        assert_true("no group" in err.reason, f"the refusal must say why: {err.reason}")
    else:
        assert_true(False, "tagging a file with no group must be refused")


# --- permissions and groups ----------------------------------------------------

@th.django_unit_test("edit_tags: unknown and other-group tag ids get the same refusal")
def test_foreign_id(opts):
    from mojo.apps.fileman.models import FileTag

    row = _file(opts, "foreign.txt")
    foreign = _tag(opts, "b secret", group="b")
    missing = (FileTag.objects.order_by("-pk").values_list("pk", flat=True).first() or 0) + 1000
    _login(opts, MEMBER)
    first = _edit(opts, row.id, {"add_ids": [foreign.id]})
    second = _edit(opts, row.id, {"add_ids": [missing]})
    assert_eq(first.status_code, 400, "another group's tag id must be refused")
    assert_eq((first.status_code, _error(first)), (second.status_code, _error(second)),
              "a foreign id and an unknown id must look the same")


@th.django_unit_test("edit_tags: needs the group's tag permission, not file ownership alone")
def test_tag_permission(opts):
    owned = _file(opts, "owned.txt", username=OWNER)
    tag = _tag(opts, "owned tag")
    _login(opts, OWNER)
    resp = _edit(opts, owned.id, {"add_ids": [tag.id]})
    assert_eq(resp.status_code, 403, f"an owner-only caller must not edit tags: {resp.response}")
    assert_eq(_state(owned.id, tag.id), None, "the refused edit must change nothing")

    viewed = _file(opts, "viewed.txt", username=VIEWER)
    _login(opts, VIEWER)
    resp = _edit(opts, viewed.id, {"add_ids": [tag.id]})
    assert_eq(resp.status_code, 200, f"view permission must attach an existing tag: {resp.response}")
    resp = _edit(opts, viewed.id, {"add": ["brand new viewer tag"]})
    assert_eq(resp.status_code, 403, f"making a new name needs save permission: {resp.response}")


@th.django_unit_test("groups: tags never cross groups; moving a file drops its tags")
def test_groups(opts):
    from mojo.apps.fileman.models import FileTagLink
    from mojo.apps.fileman.services import tags

    row = _file(opts, "move.txt")
    tag = _tag(opts, "a only")
    tags.edit(row, add_ids=[tag.id])

    _login(opts, B_MEMBER)
    resp = opts.client.get(f"/api/fileman/tag?group={opts.group_b}&size=100")
    assert_true(tag.id not in [t["id"] for t in resp.response.data], "B must not list A's tags")
    resp = opts.client.get(f"/api/fileman/tag/{tag.id}")
    assert_true(resp.status_code in (403, 404), f"B must not read A's tag: {resp.status_code}")

    _login(opts, ADMIN)
    resp = opts.client.post(f"/api/fileman/file/{row.id}", {"group": opts.group_b})
    assert_eq(resp.status_code, 200, f"the admin must move the file: {resp.response}")
    assert_true(not FileTagLink.objects.filter(file_id=row.id).exists(), "a group move must drop the links")
    assert_eq(resp.response.data["tags"], [], "the moved file must show no tags")


@th.django_unit_test("groups: a permission checked in one group never writes tags in another")
def test_group_drift_refused(opts):
    from django.test import RequestFactory
    from mojo import errors as me
    from mojo.apps.account.models import User
    from mojo.apps.fileman.models import File, FileTag, FileTagLink
    from mojo.apps.fileman.services import tags

    row = _file(opts, "drift.txt")
    stale = File.objects.get(pk=row.pk)  # loaded while the file is in A
    File.objects.filter(pk=row.pk).update(group_id=opts.group_b)  # moved meanwhile

    request = RequestFactory().post(f"/api/fileman/file/{row.pk}")
    request.user = User.objects.get(pk=opts.user_ids[MEMBER])  # `files` in A only
    request.group = None
    try:
        tags.edit_from_rest(stale, {"add": ["drift new"]}, request)
    except me.MojoException as err:
        assert_eq(err.status, 409, f"a moved file must be refused with a 409: {err.reason}")
    else:
        assert_true(False, "an edit checked in A must not run on a file now in B")
    assert_true(not FileTag.objects.filter(group_id=opts.group_b, key="drift new").exists(),
                "no tag may be made in B")
    assert_true(not FileTagLink.objects.filter(file_id=row.pk).exists(), "no link may be written")


@th.django_unit_test("names: a 64-character name that casefolds to three times its length is stored")
def test_casefold_expansion(opts):
    from mojo.apps.fileman.models import FileTag
    from mojo.apps.fileman.services import tags

    long_name = "ﬃ" * 64  # the "ffi" ligature casefolds to three letters
    name, key = tags.clean_name(long_name)
    assert_eq((len(name), len(key)), (64, 192), "the ligature name must clean to a 192-character key")
    row = _file(opts, "ligature.txt")
    tags.edit(row, add=[long_name])
    tag = FileTag.objects.get(group_id=opts.group_a, key=key)
    assert_eq(tag.name, long_name, "the database must store the full name and key")

    _login(opts, MEMBER)
    resp = opts.client.post("/api/fileman/tag", {"group": opts.group_a, "name": "ﬃ" * 63 + "X"})
    assert_eq(resp.status_code, 200, f"REST create must store an expanding name: {resp.response}")


# --- filters, search, payload --------------------------------------------------

@th.django_unit_test("filters: ?tags= all, ?tags__in= any, both refused, count agrees")
def test_filters(opts):
    from mojo.apps.fileman.services import tags

    red, blue = _tag(opts, "filter red"), _tag(opts, "filter blue")
    both, only_red, neither = _file(opts, "f_both.txt"), _file(opts, "f_red.txt"), _file(opts, "f_none.txt")
    tags.edit(both, add_ids=[red.id, blue.id])
    tags.edit(only_red, add_ids=[red.id], source="ingest")

    _login(opts, MEMBER)
    resp = _list(opts, f"tags={red.id},{blue.id}")
    assert_eq((_ids(resp), resp.response.count), ([both.id], 1), "tags= must need every tag")
    resp = _list(opts, f"tags__in={red.id},{blue.id}")
    assert_eq((_ids(resp), resp.response.count), (sorted([both.id, only_red.id]), 2),
              "tags__in= must match any tag, once per file")
    count = opts.client.get(f"/api/fileman/file?group={opts.group_a}&tags__in={red.id},{blue.id}&_mode=count")
    assert_eq(count.response["count"], 2, f"_mode=count must agree: {count.response}")
    assert_true(neither.id not in _ids(resp), "an untagged file must not match")

    for query in [f"tags={red.id}&tags__in={blue.id}", "tags=abc", "tags=" + ",".join(str(i) for i in range(1, 12))]:
        resp = opts.client.get(f"/api/fileman/file?group={opts.group_a}&{query}")
        assert_eq(resp.status_code, 400, f"{query} must be refused: {resp.response}")


@th.django_unit_test("search: finds a file by tag name, AND across words, -word excludes")
def test_search(opts):
    from mojo.apps.fileman.services import tags

    invoice = _file(opts, "s_scan1.pdf")
    other = _file(opts, "s_scan2.pdf")
    tags.edit(invoice, add=["Zebra Invoice", "Quokka"])
    tags.edit(other, add=["Quokka"])

    _login(opts, MEMBER)
    assert_eq(_ids(_list(opts, "search=zebra")), [invoice.id], "a tag name must find the file")
    assert_eq(_ids(_list(opts, "search=quokka s_scan1")), [invoice.id],
              "two words must AND across the filename and a tag")
    assert_eq(_ids(_list(opts, "search=quokka -zebra")), [other.id], "-word must exclude by tag")
    assert_eq(_list(opts, "search=quokka").response.count, 2, "two tags matching must not duplicate a row")


@th.django_unit_test("payload: tags on each file, one query per page")
def test_payload_queries(opts):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from mojo.apps.fileman.models import File
    from mojo.apps.fileman.services import tags

    tag = _tag(opts, "page")
    rows = [_file(opts, f"page_{i}.txt") for i in range(20)]
    for row in rows:
        tags.edit(row, add_ids=[tag.id])

    connection.queries_log.clear()
    with CaptureQueriesContext(connection) as captured:
        page = list(File.objects.filter(pk__in=[r.id for r in rows]).prefetch_related(tags.live_prefetch()))
        lists = [row.tag_list for row in page]
    assert_eq(len(captured.captured_queries), 2, "a page of files must cost one extra query for its tags")
    assert_true(all(item == [{"id": tag.id, "name": "page", "state": "kept"}] for item in lists),
                f"every file must carry its tag: {lists[:2]}")

    _login(opts, MEMBER)
    resp = _list(opts, "search=page_")
    assert_true(all(row["tags"] == [{"id": tag.id, "name": "page", "state": "kept"}] for row in resp.response.data),
                "the list payload must carry tags")


@th.django_unit_test("metadata.tags stays plain data")
def test_metadata_tags_untouched(opts):
    row = _file(opts, "meta.txt")
    _login(opts, MEMBER)
    resp = opts.client.post(f"/api/fileman/file/{row.id}", {"metadata": {"tags": ["loose"]}})
    assert_eq(resp.status_code, 200, f"metadata save must work: {resp.response}")
    assert_eq(resp.response.data["metadata"].get("tags"), ["loose"], "metadata.tags must round-trip")
    assert_eq(resp.response.data["tags"], [], "metadata.tags must not become real tags")
