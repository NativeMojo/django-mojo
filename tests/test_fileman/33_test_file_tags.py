"""Tags on files (maestro #12676).

A group has its own tags and a file carries many of them. Each tag on a file
records its source (`user`, `ai`, or a host word) and its state (`suggested`,
`kept`, `removed`). One service writes the rows; REST reaches it through the
file's `edit_tags` action. One test per acceptance criterion of the item.

Test-owned data only: groups `ftag_a`, `ftag_b`, `ftag_c`, users `ftag_*`,
filesystem managers under one temporary folder. No patch of production code.
"""

TESTIT_TIER = "framework"

import json
import os
import tempfile

from testit import helpers as th
from testit.helpers import assert_eq, assert_true


PREFIX = "ftag_"
PASSWORD = "ftag-pass-99!"
MEMBER = "ftag_member"        # `files` in A and C: may make tags
VIEWER = "ftag_viewer"        # `view_fileman` in A: may attach, not make
OWNER_ONLY = "ftag_owner"     # plain member of A: owns files, no tag permission
B_MEMBER = "ftag_b_member"    # `files` in B
LINKED = "ftag_linked"        # `files` in A and B: may move a file between them
USERS = [MEMBER, VIEWER, OWNER_ONLY, B_MEMBER, LINKED]


def _clear():
    from mojo.apps.account.models import Group, GroupMember, User
    from mojo.apps.fileman.models import File, FileManager, FileTag

    File.objects.filter(file_manager__name__startswith=PREFIX).delete()
    FileTag.objects.filter(group__name__startswith=PREFIX).delete()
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
    groups = {}
    for key in ("a", "b", "c"):
        group = Group(name=f"{PREFIX}{key}")
        group.save()
        groups[key] = group
    grant(groups["a"], users[MEMBER], "files")
    grant(groups["c"], users[MEMBER], "files")
    grant(groups["a"], users[VIEWER], "view_fileman")
    grant(groups["a"], users[OWNER_ONLY])
    grant(groups["b"], users[B_MEMBER], "files")
    grant(groups["a"], users[LINKED], "files")
    grant(groups["b"], users[LINKED], "files")

    opts.tmpdir = tempfile.mkdtemp(prefix=PREFIX)

    def make_manager(name, **scope):
        manager = FileManager(
            name=f"{PREFIX}{name}", backend_type="file",
            backend_url=f"file:///{PREFIX}{name}", is_active=True, **scope)
        manager.save()
        manager.set_setting("base_path", opts.tmpdir)
        manager.set_setting("use_shortlinks", False)
        manager.save(update_fields=["mojo_secrets", "modified"])
        return manager.id

    opts.group = {key: group.id for key, group in groups.items()}
    opts.fm = {key: make_manager(key, group=group, is_default=True)
               for key, group in groups.items()}
    opts.fm["user"] = make_manager("user", user=users[MEMBER])
    opts.user_ids = {name: user.id for name, user in users.items()}


def _login(opts, username):
    assert_true(opts.client.login(username, PASSWORD), f"{username} login must succeed")


def _file(opts, name, group="a", owner=MEMBER):
    """A completed file row in `group` (None: the owner's own storage, no group)."""
    from mojo.apps.account.models import User
    from mojo.apps.fileman.models import File, FileManager

    manager = FileManager.objects.get(pk=opts.fm[group or "user"])
    row = File(filename=f"{PREFIX}{name}.txt", content_type="text/plain",
               file_manager=manager, group_id=opts.group[group] if group else None,
               user=User.objects.get(username=owner))
    row.on_rest_pre_save({}, True)
    row.upload_status = File.COMPLETED
    row.save()
    return row


def _tag(opts, name, group="a"):
    from mojo.apps.fileman.models import FileTag

    tag = FileTag(group_id=opts.group[group])
    tag.set_name(name)
    tag.save()
    return tag


def _edit(opts, file_id, body, **extra):
    payload = {"edit_tags": body}
    payload.update(extra)
    return opts.client.post(f"/api/fileman/file/{file_id}", payload)


def _links(file):
    from mojo.apps.fileman.models import FileTagLink

    return {link.tag.name: (link.state, link.source)
            for link in FileTagLink.objects.filter(file=file).select_related("tag")}


def _payload_names(response):
    data = response.response.data
    return sorted(tag["name"] for tag in (data.get("tags") or []))


def _list_ids(response):
    return sorted(row["id"] for row in response.response.data)


def _local_request(path, params, username, group_id):
    """A list request built in this process, so the queries can be counted."""
    from django.test import RequestFactory
    from mojo.apps.account.models import Group, User
    from mojo.helpers.request_parser import parse_request_data

    request = RequestFactory().get(path, params)
    request.DATA = parse_request_data(request)
    request.user = User.objects.get(username=username)
    request.group = Group.objects.get(pk=group_id)
    return request


def _count_queries(fn, needle):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    # A long run fills Django's bounded query log; start from a clean one.
    connection.queries_log.clear()
    with CaptureQueriesContext(connection) as captured:
        result = fn()
    return result, [q["sql"] for q in captured.captured_queries if needle in q["sql"]]


# ---------------------------------------------------------------------------
# 1. A tag belongs to one group; case and spacing do not make a new tag; never
#    visible, listable or attachable outside its group.
# ---------------------------------------------------------------------------

@th.django_unit_test("tag names are cleaned; case and spacing never make a second tag")
def test_names_and_group_uniqueness(opts):
    from mojo import errors as me
    from mojo.apps.fileman.services import tags

    assert_eq(tags.clean_name("  Big \t  Invoice "), ("Big Invoice", "big invoice"),
              "ends stripped, inner whitespace collapsed, key casefolded")
    assert_eq(tags.clean_name("Caf\u00e9"), tags.clean_name("Cafe\u0301"),
              "an accented letter typed either way is one tag")
    for bad in ("", "   ", "a,b", "a\nb", "a\x00b", "x" * 65, 12, None, "ﬃ" * 65):
        with th.assert_raises(me.ValueException):
            tags.clean_name(bad)

    _login(opts, MEMBER)
    made = opts.client.post("/api/fileman/tag", {"group": opts.group["a"], "name": " Invoice "})
    assert_eq(made.status_code, 200, f"a member with `files` makes a tag: {made.response}")
    assert_eq(made.response.data.name, "Invoice", "the name is stored cleaned")
    tag_id = made.response.data.id
    for twin in ("invoice", "INVOICE", "  Invoice  "):
        again = opts.client.post("/api/fileman/tag", {"group": opts.group["a"], "name": twin})
        assert_eq(again.status_code, 400, f"{twin!r} is the same tag: {again.response}")
        assert_true("Invoice" in again.response.error and str(tag_id) in again.response.error,
                    f"the refusal names the tag and its id: {again.response.error}")
    no_group = opts.client.post("/api/fileman/tag", {"name": "Orphan"})
    assert_true(no_group.status_code in (400, 403), f"a tag needs a group: {no_group.response}")

    _login(opts, B_MEMBER)
    other = opts.client.post("/api/fileman/tag", {"group": opts.group["b"], "name": "invoice"})
    assert_eq(other.status_code, 200, f"another group has its own tag of that name: {other.response}")
    seen = opts.client.get("/api/fileman/tag", params={"group": opts.group["a"], "size": 100})
    ids = [row["id"] for row in (seen.response.data or [])] if seen.status_code == 200 else []
    assert_true(tag_id not in ids, f"group A's tags are not listable by B: {seen.response}")
    read = opts.client.get(f"/api/fileman/tag/{tag_id}")
    assert_eq(read.status_code, 403, f"group A's tag is not readable by B: {read.response}")
    b_file = _file(opts, "b_attach", group="b", owner=B_MEMBER)
    attach = _edit(opts, b_file.id, {"add_ids": [tag_id]})
    assert_eq(attach.status_code, 400, f"group A's tag is not attachable in B: {attach.response}")
    assert_eq(_links(b_file), {}, "nothing was attached")


# ---------------------------------------------------------------------------
# 2. Own group's tags only, at most 32; a file with no group says why.
# ---------------------------------------------------------------------------

@th.django_unit_test("a file carries at most 32 tags; a file with no group cannot be tagged")
def test_per_file_cap_and_no_group(opts):
    from mojo import errors as me
    from mojo.apps.fileman.models import FileTagLink
    from mojo.apps.fileman.services import tags

    row = _file(opts, "cap")
    tags.edit(row, add=[f"cap{n}" for n in range(32)], source="user")
    assert_eq(FileTagLink.objects.filter(file=row, state__in=tags.LIVE).count(), 32,
              "32 tags fit")
    _login(opts, MEMBER)
    over = _edit(opts, row.id, {"add": ["cap32"]})
    assert_eq(over.status_code, 400, f"a 33rd tag is refused for a person: {over.response}")
    assert_true("32" in over.response.error, f"the refusal says the limit: {over.response.error}")
    tags.edit(row, add=["capai"], source="ai")
    assert_eq(FileTagLink.objects.filter(file=row).count(), 32,
              "a suggestion over the cap is dropped, not refused")

    ungrouped = _file(opts, "ungrouped", group=None)
    refused = _edit(opts, ungrouped.id, {"add": ["Loose"]})
    assert_eq(refused.status_code, 400, f"a file with no group is refused: {refused.response}")
    assert_true("no group" in refused.response.error,
                f"the refusal says why: {refused.response.error}")
    with th.assert_raises(me.ValueException):
        tags.edit(ungrouped, add=["Loose"], source="invoicer")


# ---------------------------------------------------------------------------
# 3. Each link records its source and one of three states.
# 4. A person's add is kept; host code's and the reader's are suggested; a
#    person can keep a suggestion.
# ---------------------------------------------------------------------------

@th.django_unit_test("each link records its source and state; only a source word is accepted")
def test_source_and_state_recorded(opts):
    from mojo import errors as me
    from mojo.apps.fileman.services import tags

    row = _file(opts, "sources")
    tags.edit(row, add=["FromHost"], source="invoicer")
    tags.edit(row, add=["FromReader"], source="ai")
    tags.edit(row, add=["FromPerson"], source="user")
    assert_eq(_links(row), {
        "FromHost": ("suggested", "invoicer"),
        "FromReader": ("suggested", "ai"),
        "FromPerson": ("kept", "user"),
    }, "source and state per link")
    for bad in ("Host Code", "x" * 17, "", None):
        with th.assert_raises(me.ValueException):
            tags.edit(row, add=["Other"], source=bad)


@th.django_unit_test("a person's add is kept, a suggestion stays suggested until a person keeps it")
def test_person_keeps_suggestion(opts):
    from mojo.apps.fileman.models import FileTag
    from mojo.apps.fileman.services import tags

    row = _file(opts, "keep")
    tags.edit(row, add=["Suggested1", "Suggested2"], source="ai")
    first = FileTag.objects.get(group_id=opts.group["a"], key="suggested1")
    second = FileTag.objects.get(group_id=opts.group["a"], key="suggested2")
    _login(opts, MEMBER)
    kept = _edit(opts, row.id, {"keep": [first.id]})
    assert_eq(kept.status_code, 200, f"keep succeeds: {kept.response}")
    states = {tag["name"]: tag["state"] for tag in kept.response.data.tags}
    assert_eq(states, {"Suggested1": "kept", "Suggested2": "suggested"},
              "the response carries the new states")
    readd = _edit(opts, row.id, {"add_ids": [second.id]})
    assert_eq(readd.status_code, 200, f"a person adding a suggestion keeps it: {readd.response}")
    assert_eq(_links(row)["Suggested2"], ("kept", "ai"),
              "the reader's suggestion, kept by a person, still says who suggested it")


# ---------------------------------------------------------------------------
# 5. Suggested tags count for filtering and search at once.
# ---------------------------------------------------------------------------

@th.django_unit_test("a suggested tag counts for filtering and search as soon as it is added")
def test_suggested_counts(opts):
    from mojo.apps.fileman.models import FileTag
    from mojo.apps.fileman.services import tags

    row = _file(opts, "suggested_counts")
    tags.edit(row, add=["Quokkareport"], source="ai")
    tag = FileTag.objects.get(group_id=opts.group["a"], key="quokkareport")
    _login(opts, MEMBER)
    listed = opts.client.get("/api/fileman/file", params={
        "group": opts.group["a"], "tags": str(tag.id), "size": 50})
    assert_eq(_list_ids(listed), [row.id], f"?tags= finds the suggestion: {listed.response}")
    found = opts.client.get("/api/fileman/file", params={
        "group": opts.group["a"], "search": "quokka", "size": 50})
    assert_eq(_list_ids(found), [row.id], f"search= finds the suggestion: {found.response}")


# ---------------------------------------------------------------------------
# 6. Removing leaves a mark: host code or the reader adding it again is
#    ignored; a person adding it again makes it kept.
# ---------------------------------------------------------------------------

@th.django_unit_test("a removed tag stays removed until a person adds it again")
def test_removed_stays_removed(opts):
    from mojo.apps.fileman.models import FileTag
    from mojo.apps.fileman.services import tags

    row = _file(opts, "removed")
    tags.edit(row, add=["Draftish"], source="ai")
    tag = FileTag.objects.get(group_id=opts.group["a"], key="draftish")
    _login(opts, MEMBER)
    gone = _edit(opts, row.id, {"remove": [tag.id]})
    assert_eq(gone.status_code, 200, f"remove succeeds: {gone.response}")
    assert_eq(_payload_names(gone), [], "a removed tag is not in the payload")
    assert_eq(_links(row)["Draftish"][0], "removed", "the link stays, marked removed")

    tags.edit(row, add=["draftish"], source="ai")
    tags.edit(row, add_ids=[tag.id], source="invoicer")
    assert_eq(_links(row)["Draftish"][0], "removed",
              "the reader and host code cannot put a removed tag back")
    listed = opts.client.get("/api/fileman/file", params={
        "group": opts.group["a"], "tags": str(tag.id), "size": 50})
    assert_eq(_list_ids(listed), [], "a removed tag does not match ?tags=")

    back = _edit(opts, row.id, {"add": ["Draftish"]})
    assert_eq(back.status_code, 200, f"a person may add it again: {back.response}")
    assert_eq(_links(row)["Draftish"], ("kept", "user"), "a person's re-add makes it kept")


# ---------------------------------------------------------------------------
# 7. ?tags= (all) and ?tags__in= (any): no duplicates, right count, same in
#    _mode=count.
# ---------------------------------------------------------------------------

@th.django_unit_test("?tags= needs every tag, ?tags__in= any; the count and _mode=count agree")
def test_tag_filters(opts):
    from mojo.apps.fileman.services import tags

    first, second = _tag(opts, "FilterOne"), _tag(opts, "FilterTwo")
    both, only_first, only_second = _file(opts, "f_both"), _file(opts, "f_one"), _file(opts, "f_two")
    _file(opts, "f_none")
    tags.edit(both, add_ids=[first.id, second.id], source="user")
    tags.edit(only_first, add_ids=[first.id], source="user")
    tags.edit(only_second, add_ids=[second.id], source="ai")
    ids = f"{first.id},{second.id}"
    base = {"group": opts.group["a"], "size": 50}
    _login(opts, MEMBER)

    every = opts.client.get("/api/fileman/file", params=dict(base, tags=ids))
    assert_eq(_list_ids(every), [both.id], f"?tags= needs both: {every.response}")
    assert_eq(every.response.count, 1, "the list count matches")
    anyone = opts.client.get("/api/fileman/file", params=dict(base, tags__in=ids))
    expected = sorted([both.id, only_first.id, only_second.id])
    assert_eq(_list_ids(anyone), expected, f"?tags__in= takes any, each file once: {anyone.response}")
    assert_eq(anyone.response.count, 3, "no duplicate rows in the count")

    for key, want in (("tags", 1), ("tags__in", 3)):
        counted = opts.client.get("/api/fileman/file", params=dict(base, _mode="count", **{key: ids}))
        assert_eq(counted.status_code, 200, f"_mode=count works with {key}: {counted.response}")
        assert_eq(counted.response["count"], want, f"_mode=count agrees with the list for {key}")
    stats = opts.client.get("/api/fileman/file", params=dict(
        base, _mode="count", _stats=json.dumps({"every": {"tags": ids}, "any": {"tags__in": ids}})))
    assert_eq(dict(stats.response.stats), {"every": 1, "any": 3},
              f"_stats bundles agree with the list: {stats.response}")

    both_keys = opts.client.get("/api/fileman/file", params=dict(base, tags=ids, tags__in=ids))
    assert_eq(both_keys.status_code, 400, f"tags and tags__in together is refused: {both_keys.response}")
    for bad in ("abc", "1.5", "-3", ",".join(str(n) for n in range(1, 12))):
        refused = opts.client.get("/api/fileman/file", params=dict(base, tags=bad))
        assert_eq(refused.status_code, 400, f"?tags={bad} is refused: {refused.response}")


# ---------------------------------------------------------------------------
# 8. search= finds a file by a tag's name: AND across words, -word works.
# ---------------------------------------------------------------------------

@th.django_unit_test("search= finds a file by tag name, with AND across words and -word")
def test_search_by_tag_name(opts):
    from mojo.apps.fileman.services import tags

    tagged = _file(opts, "wombatledger")
    plain = _file(opts, "wombatnotes")
    tags.edit(tagged, add=["Platypusbudget"], source="user")
    base = {"group": opts.group["a"], "size": 50}
    _login(opts, MEMBER)

    def search(query):
        return _list_ids(opts.client.get("/api/fileman/file", params=dict(base, search=query)))

    assert_eq(search("PLATYPUS"), [tagged.id], "a tag name matches, case-insensitively")
    assert_eq(search("wombat platypus"), [tagged.id], "two words: one in the name, one in a tag")
    assert_eq(search("wombat"), sorted([tagged.id, plain.id]), "the filename still matches")
    assert_eq(search("wombat -platypus"), [plain.id], "-word excludes a file by its tag")
    assert_eq(search("wombat -nosuchword"), sorted([tagged.id, plain.id]),
              "an unmatched -word excludes nothing")


# ---------------------------------------------------------------------------
# 9. The payload's tags cost one query per page, never one per file.
# 10. A group's tag list carries file counts from one query.
# ---------------------------------------------------------------------------

@th.django_unit_test("the file payload carries tags with one query for a 20-file page")
def test_payload_tags_one_query_per_page(opts):
    from mojo.apps.fileman.models import File
    from mojo.apps.fileman.services import tags

    rows = [_file(opts, f"page_{n:02d}", group="c") for n in range(20)]
    for row in rows:
        tags.edit(row, add=["Pagezeta", "Pagealpha"], source="user")
    request = _local_request("/api/fileman/file", {
        "group": opts.group["c"], "size": 20, "filename__startswith": f"{PREFIX}page_"},
        MEMBER, opts.group["c"])
    response, tag_queries = _count_queries(
        lambda: File.on_rest_handle_list(request), "fileman_filetag")
    body = json.loads(response.content)
    assert_eq(len(body["data"]), 20, f"one page of 20 files: {body.get('error')}")
    assert_eq(len(tag_queries), 1, f"one tag query for the page, not one per file: {tag_queries}")
    for item in body["data"]:
        assert_eq([(t["name"], t["state"]) for t in item["tags"]],
                  [("Pagealpha", "kept"), ("Pagezeta", "kept")],
                  f"each row carries its tags as {{id, name, state}}, sorted: {item['tags']}")
        assert_eq(sorted(item["tags"][0]), ["id", "name", "state"], "exactly id, name, state")

    _login(opts, MEMBER)
    detail = opts.client.get(f"/api/fileman/file/{rows[0].id}")
    assert_eq(_payload_names(detail), ["Pagealpha", "Pagezeta"], "the detail payload carries tags")
    untagged = _file(opts, "untagged", group="c")
    empty = opts.client.get(f"/api/fileman/file/{untagged.id}")
    assert_eq(empty.response.data.tags, [], "an untagged file says tags: []")


@th.django_unit_test("a group's tag list carries each tag's file count from one query")
def test_tag_list_file_count(opts):
    from mojo.apps.fileman.models import File, FileTag
    from mojo.apps.fileman.services import tags

    names = ["Countone", "Counttwo", "Countthree", "Countnone", "Countgone"]
    made = {name: _tag(opts, name, group="c") for name in names}
    files = [_file(opts, f"count_{n}", group="c") for n in range(4)]
    for index, row in enumerate(files):
        tags.edit(row, add_ids=[made["Countthree"].id], source="user")
        if index < 2:
            tags.edit(row, add_ids=[made["Counttwo"].id], source="ai")
        if index < 1:
            tags.edit(row, add_ids=[made["Countone"].id, made["Countgone"].id], source="user")
    tags.edit(files[0], remove=[made["Countgone"].id], source="user")
    # Host code moving a file without REST leaves its links; they stop counting.
    File.objects.filter(pk=files[3].pk).update(group_id=opts.group["a"])

    request = _local_request("/api/fileman/tag", {
        "group": opts.group["c"], "size": 100, "search": "count"}, MEMBER, opts.group["c"])
    response, link_queries = _count_queries(
        lambda: FileTag.on_rest_handle_list(request), "fileman_filetaglink")
    body = json.loads(response.content)
    counts = {row["name"]: row["file_count"] for row in body["data"]}
    assert_eq(counts, {"Countone": 1, "Counttwo": 2, "Countthree": 3, "Countnone": 0, "Countgone": 0},
              "suggested and kept links count; removed ones and files in another group do not")
    assert_eq([row["name"] for row in body["data"]], sorted(names, key=str.casefold),
              "with no sort, a group's tags come back by name")
    # The page query carries every count; the list's total may run a second.
    assert_true(len(link_queries) <= 2,
                f"file counts come from the page query, not one per tag: {link_queries}")

    _login(opts, MEMBER)
    counted = opts.client.get("/api/fileman/tag", params={
        "group": opts.group["c"], "search": "count", "_mode": "count"})
    assert_eq(counted.response["count"], 5, f"_mode=count works on the tag list: {counted.response}")


# ---------------------------------------------------------------------------
# 11. Rename is one row write; delete takes the tag off; rename onto an
#     existing name is refused and names it.
# ---------------------------------------------------------------------------

@th.django_unit_test("renaming and deleting a tag follow through to every file")
def test_rename_and_delete(opts):
    from mojo.apps.fileman.models import FileTagLink
    from mojo.apps.fileman.services import tags

    tag, other = _tag(opts, "Oldname"), _tag(opts, "Takenname")
    rows = [_file(opts, f"rename_{n}") for n in range(2)]
    for row in rows:
        tags.edit(row, add_ids=[tag.id], source="user")
    before = list(FileTagLink.objects.filter(tag=tag).order_by("pk").values_list("pk", "modified"))

    _login(opts, MEMBER)
    renamed = opts.client.post(f"/api/fileman/tag/{tag.id}", {"name": "Newname"})
    assert_eq(renamed.status_code, 200, f"rename succeeds: {renamed.response}")
    after = list(FileTagLink.objects.filter(tag=tag).order_by("pk").values_list("pk", "modified"))
    assert_eq(after, before, "a rename writes the tag row only, never its links")
    for row in rows:
        read = opts.client.get(f"/api/fileman/file/{row.id}")
        assert_eq(_payload_names(read), ["Newname"], "every file follows the rename")
    recased = opts.client.post(f"/api/fileman/tag/{tag.id}", {"name": "NEWNAME"})
    assert_eq(recased.status_code, 200, f"changing only the case is a rename: {recased.response}")

    clash = opts.client.post(f"/api/fileman/tag/{tag.id}", {"name": "takenname"})
    assert_eq(clash.status_code, 400, f"renaming onto another tag is refused: {clash.response}")
    assert_true("Takenname" in clash.response.error and str(other.id) in clash.response.error,
                f"the refusal names the other tag: {clash.response.error}")

    deleted = opts.client.delete(f"/api/fileman/tag/{tag.id}")
    assert_eq(deleted.status_code, 200, f"delete succeeds: {deleted.response}")
    assert_true(not FileTagLink.objects.filter(tag_id=tag.id).exists(), "its links are gone")
    read = opts.client.get(f"/api/fileman/file/{rows[0].id}")
    assert_eq(_payload_names(read), [], "the file no longer carries it")


# ---------------------------------------------------------------------------
# 12. Changing tags needs the group's tag permission as well as the right to
#     save the file: view to attach, keep or remove; save to make a new name.
#     An unknown id and another group's id get the same refusal.
# ---------------------------------------------------------------------------

@th.django_unit_test("an owner without the group's tag permission cannot change tags")
def test_owner_only_cannot_edit_tags(opts):
    from mojo.apps.fileman.models import File

    tag = _tag(opts, "Ownercheck")
    row = _file(opts, "owner_only", owner=OWNER_ONLY)
    _login(opts, OWNER_ONLY)
    saved = opts.client.post(f"/api/fileman/file/{row.id}", {"filename": f"{PREFIX}owner_renamed.txt"})
    assert_eq(saved.status_code, 200, f"the owner may still save the file: {saved.response}")
    for body in ({"add_ids": [tag.id]}, {"add": ["Ownernew"]}):
        refused = _edit(opts, row.id, body)
        assert_eq(refused.status_code, 403, f"{body}: refused without tag permission: {refused.response}")
    mixed = _edit(opts, row.id, {"add_ids": [tag.id]}, filename=f"{PREFIX}owner_mixed.txt")
    assert_eq(mixed.status_code, 403, f"a body mixing a save and a tag edit is refused: {mixed.response}")
    assert_eq(File.objects.get(pk=row.id).filename, f"{PREFIX}owner_renamed.txt",
              "a refused tag edit writes nothing to the file either")
    assert_eq(_links(row), {}, "no tag was attached")


@th.django_unit_test("view permission attaches existing tags; making a new one needs save")
def test_view_attaches_save_creates(opts):
    from mojo.apps.fileman.models import FileTag
    from mojo.apps.fileman.services import tags

    tag = _tag(opts, "Viewable")
    row = _file(opts, "viewer_file", owner=VIEWER)
    _login(opts, VIEWER)
    attached = _edit(opts, row.id, {"add_ids": [tag.id]})
    assert_eq(attached.status_code, 200, f"view_fileman attaches an existing tag: {attached.response}")
    suggestion = _tag(opts, "Viewkeep")
    tags.edit(row, add_ids=[suggestion.id], source="ai")
    kept = _edit(opts, row.id, {"keep": [suggestion.id]})
    assert_eq(kept.status_code, 200, f"view_fileman keeps a suggestion: {kept.response}")
    assert_eq(_links(row)["Viewkeep"], ("kept", "ai"), "the suggestion is kept")
    removed = _edit(opts, row.id, {"remove": [tag.id]})
    assert_eq(removed.status_code, 200, f"view_fileman removes a tag: {removed.response}")
    readd = _edit(opts, row.id, {"add": ["viewable"]})
    assert_eq(readd.status_code, 200, f"an existing name needs only view: {readd.response}")
    new = _edit(opts, row.id, {"add": ["Viewermade"]})
    assert_eq(new.status_code, 403, f"making a new tag needs save: {new.response}")
    assert_true(not FileTag.objects.filter(group_id=opts.group["a"], key="viewermade").exists(),
                "no tag was made")

    _login(opts, MEMBER)
    member_file = _file(opts, "member_file")
    made = _edit(opts, member_file.id, {"add": ["Membermade"]})
    assert_eq(made.status_code, 200, f"`files` makes a new tag: {made.response}")
    assert_eq(_payload_names(made), ["Membermade"], "the response carries it")


@th.django_unit_test("an unknown tag id and another group's tag id get the same refusal")
def test_unknown_and_foreign_ids_refused_alike(opts):
    tag_b = _tag(opts, "Foreignb", group="b")
    row = _file(opts, "foreign_ids")
    _login(opts, MEMBER)
    unknown = _edit(opts, row.id, {"add_ids": [2147483000]})
    foreign = _edit(opts, row.id, {"add_ids": [tag_b.id]})
    assert_eq(unknown.status_code, 400, f"an unknown id is refused: {unknown.response}")
    assert_eq((foreign.status_code, foreign.response.error), (unknown.status_code, unknown.response.error),
              "another group's id gets exactly the refusal an unknown id gets")
    assert_eq(_links(row), {}, "nothing was attached")


@th.django_unit_test("edit_tags takes names and ids in separate, strictly typed lists")
def test_edit_body_shape(opts):
    tag = _tag(opts, "Shapecheck")
    row = _file(opts, "shape")
    _login(opts, MEMBER)
    for body in ({"add_ids": [str(tag.id)]}, {"add_ids": [True]}, {"remove": "3"},
                 {"add": [7]}, {"rename": ["x"]}, ["add"],
                 {"add_ids": [tag.id], "remove": [tag.id]},
                 {"keep": [tag.id], "add": ["shapecheck"]}):
        refused = _edit(opts, row.id, body)
        assert_eq(refused.status_code, 400, f"{body!r} is refused: {refused.response}")
    numeric = _edit(opts, row.id, {"add": ["2024"]})
    assert_eq(numeric.status_code, 200, f"a tag may be called 2024: {numeric.response}")
    assert_eq(_payload_names(numeric), ["2024"], "names and ids never mix")


# ---------------------------------------------------------------------------
# 13. One write path: REST and host code call the same service.
# ---------------------------------------------------------------------------

@th.django_unit_test("REST and host code write tag rows through the one service")
def test_one_write_path(opts):
    import mojo
    from mojo.apps.fileman.services import tags

    via_rest, via_host = _file(opts, "path_rest"), _file(opts, "path_host")
    _login(opts, MEMBER)
    response = _edit(opts, via_rest.id, {"add": ["Pathcheck"]})
    assert_eq(response.status_code, 200, f"REST edit succeeds: {response.response}")
    tags.edit(via_host, add=["Pathcheck"], source="user")
    assert_eq(_links(via_rest), _links(via_host), "both paths write the same row")

    root = os.path.dirname(mojo.__file__)
    allowed = {os.path.join("apps", "fileman", part) for part in (
        os.path.join("models", "__init__.py"), os.path.join("models", "tag.py"),
        os.path.join("models", "tag_link.py"), os.path.join("models", "file.py"),
        os.path.join("services", "tags.py"))}
    for folder, _, names in os.walk(root):
        if "migrations" in folder:
            continue
        for name in names:
            if not name.endswith(".py"):
                continue
            path = os.path.join(folder, name)
            with open(path, encoding="utf-8") as handle:
                text = handle.read()
            if "FileTagLink" in text:
                assert_true(os.path.relpath(path, root) in allowed,
                            f"only the tag service touches link rows: {path}")
    with open(os.path.join(root, "apps", "fileman", "models", "file.py"), encoding="utf-8") as handle:
        file_lines = [line for line in handle if "FileTagLink" in line and "import" not in line]
    assert_true(all("objects.filter(" in line for line in file_lines),
                f"File only reads link rows: {file_lines}")


# ---------------------------------------------------------------------------
# 14. A move to another group drops the file's tags; another group's tag is
#     never shown or matched on a file.
# ---------------------------------------------------------------------------

@th.django_unit_test("moving a file drops its tags; a link to another group's tag never shows")
def test_group_move_and_isolation(opts):
    from mojo.apps.fileman.models import File, FileTag, FileTagLink
    from mojo.apps.fileman.services import tags

    row = _file(opts, "mover", owner=LINKED)
    tags.edit(row, add=["Moverkept"], source="user")
    _login(opts, LINKED)
    moved = opts.client.post(f"/api/fileman/file/{row.id}", {"group": opts.group["b"]})
    assert_eq(moved.status_code, 200, f"the file moves to B: {moved.response}")
    assert_eq(File.objects.get(pk=row.id).group_id, opts.group["b"], "the file is in B")
    assert_true(not FileTagLink.objects.filter(file_id=row.id).exists(), "its A tags were dropped")
    assert_eq(moved.response.data.tags, [], "the response carries no tags")

    # A move that skips REST (host code saving the row) leaves stale links:
    # every read ignores them, and the next edit deletes them.
    stale = _file(opts, "stale")
    tags.edit(stale, add=["Stalekept"], source="user")
    stale_tag = FileTag.objects.get(group_id=opts.group["a"], key="stalekept")
    File.objects.filter(pk=stale.pk).update(group_id=opts.group["b"])
    stale.refresh_from_db()
    assert_eq(stale.tag_list, [], "another group's tag is never shown")
    _login(opts, B_MEMBER)
    listed = opts.client.get("/api/fileman/file", params={
        "group": opts.group["b"], "tags__in": str(stale_tag.id), "size": 50})
    assert_eq(_list_ids(listed), [], f"another group's tag never matches a filter: {listed.response}")
    found = opts.client.get("/api/fileman/file", params={
        "group": opts.group["b"], "search": "stalekept", "size": 50})
    assert_eq(_list_ids(found), [], f"another group's tag never matches a search: {found.response}")
    read = opts.client.get(f"/api/fileman/file/{stale.id}")
    assert_eq(read.response.data.tags, [], "the payload hides it")
    tags.edit(stale, add=["Stalenew"], source="user")
    assert_eq(sorted(_links(stale)), ["Stalenew"], "the next edit deletes the stale link")


# ---------------------------------------------------------------------------
# 15. fileman_file is not altered; metadata.tags stays plain data.
# ---------------------------------------------------------------------------

@th.django_unit_test("the migration only adds the two tag tables; metadata.tags stays plain data")
def test_file_table_untouched_and_metadata_tags(opts):
    import importlib
    from mojo.apps.fileman.models import FileTag

    migration = importlib.import_module("mojo.apps.fileman.migrations.0019_filetag_filetaglink")
    touched = set()
    for operation in migration.Migration.operations:
        name = getattr(operation, "model_name", None) or getattr(operation, "name", None)
        touched.add(str(name).lower())
        assert_true(type(operation).__name__ in ("CreateModel", "AddConstraint", "AddIndex"),
                    f"only new tables, constraints and indexes: {operation!r}")
    assert_eq(touched, {"filetag", "filetaglink"}, "only the two new tables are touched")

    row = _file(opts, "metadata_tags")
    _login(opts, MEMBER)
    saved = opts.client.post(f"/api/fileman/file/{row.id}",
                             {"metadata": {"tags": ["Alphaplain", "Betaplain"]}})
    assert_eq(saved.status_code, 200, f"metadata saves as before: {saved.response}")
    row.refresh_from_db()
    assert_eq(row.metadata.get("tags"), ["Alphaplain", "Betaplain"], "metadata.tags is kept as data")
    assert_eq(saved.response.data.tags, [], "metadata.tags makes no real tags")
    assert_true(not FileTag.objects.filter(key__in=["alphaplain", "betaplain"]).exists(),
                "no tag rows were made from metadata")


# ---------------------------------------------------------------------------
# Regressions found in review: the casefold bound, and a group change between
# the permission check and the row lock.
# ---------------------------------------------------------------------------

@th.django_unit_test("a 64-character name whose key casefolds to 192 characters saves")
def test_casefold_expansion_fits(opts):
    from mojo.apps.fileman.models import FileTag, FileTagLink
    from mojo.apps.fileman.services import tags

    ligature = "ﬃ"  # "ffi" as one character; casefolds to three letters
    name, key = tags.clean_name(ligature * 64)
    assert_eq((len(name), len(key)), (64, 192), f"the bound is 3 x 64: {len(name)}, {len(key)}")
    FileTag.objects.filter(group_id=opts.group["a"], key__startswith="ffi" * 60).delete()

    row = _file(opts, "ligature")
    tags.edit(row, add=[ligature * 64], source="user")
    saved = FileTag.objects.get(group_id=opts.group["a"], key="ffi" * 64)
    assert_eq(len(saved.key), 192, "the whole key is stored")
    assert_eq(FileTagLink.objects.filter(file=row, tag=saved).count(), 1, "and the tag is on the file")

    _login(opts, MEMBER)
    upper = opts.client.post("/api/fileman/tag", {"group": opts.group["a"], "name": ligature * 63 + "X"})
    assert_eq(upper.status_code, 200, f"a 64-character name saves over REST: {upper.response}")
    lower = opts.client.post("/api/fileman/tag", {"group": opts.group["a"], "name": ligature * 63 + "x"})
    assert_eq(lower.status_code, 400, f"a name differing only by case is the same tag: {lower.response}")


@th.django_unit_test("a tag edit is refused when the file moved group after the permission check")
def test_group_change_before_lock_refused(opts):
    from mojo import errors as me
    from mojo.apps.fileman.models import File, FileTag, FileTagLink
    from mojo.apps.fileman.services import tags

    FileTag.objects.filter(group_id=opts.group["b"], key="drift probe").delete()
    row = _file(opts, "drift", owner=MEMBER)            # group A, where MEMBER has `files`
    stale = File.objects.get(pk=row.pk)                 # loaded while still in A
    File.objects.filter(pk=row.pk).update(group_id=opts.group["b"])   # moved; MEMBER has nothing in B

    request = _local_request("/api/fileman/file", {}, MEMBER, opts.group["a"])
    refusal = None
    try:
        tags.edit_from_rest(stale, {"add": ["Drift probe"]}, request)
    except me.MojoException as err:
        refusal = err
    assert_true(refusal is not None and refusal.status == 409,
                f"the edit is refused with a 409: {refusal!r}")
    assert_true(not FileTag.objects.filter(group_id=opts.group["b"], key="drift probe").exists(),
                "no tag was made in the group the file moved to")
    assert_eq(FileTagLink.objects.filter(file_id=row.pk).count(), 0, "and nothing was attached")


@th.django_unit_test("edit_tags on a new file is refused before anything is written")
def test_edit_tags_on_create_refused(opts):
    from mojo import errors as me
    from mojo.apps.account.models import User
    from mojo.apps.fileman.models import File, FileManager, FileTag

    FileTag.objects.filter(group_id=opts.group["a"], key="oncreate").delete()
    row = File(filename=f"{PREFIX}oncreate.txt", content_type="text/plain",
               file_manager=FileManager.objects.get(pk=opts.fm["a"]),
               group_id=opts.group["a"], user=User.objects.get(username=MEMBER))
    request = _local_request("/api/fileman/file", {}, MEMBER, opts.group["a"])
    with th.assert_raises(me.ValueException):
        row.on_rest_save(request, {"filename": f"{PREFIX}oncreate.txt",
                                   "edit_tags": {"add": ["Oncreate"]}})
    assert_true(row.pk is None, "no file was saved")
    assert_true(not FileTag.objects.filter(group_id=opts.group["a"], key="oncreate").exists(),
                "and no tag was made")


@th.django_unit_test("?tag_list= is not a filter and never fails")
def test_tag_list_param_ignored(opts):
    row = _file(opts, "taglistparam")
    _login(opts, MEMBER)
    listed = opts.client.get("/api/fileman/file", params={
        "group": opts.group["a"], "tag_list": "x", "size": 100})
    assert_eq(listed.status_code, 200, f"the payload property is not a filter: {listed.response}")
    assert_true(row.id in _list_ids(listed), "and the list is not narrowed by it")


@th.django_unit_test("a group holds at most 1000 tags; host code stops making new ones at 800")
def test_group_tag_caps(opts):
    from mojo import errors as me
    from mojo.apps.fileman.models import FileTag, FileTagLink
    from mojo.apps.fileman.services import tags

    group_id = opts.group["c"]
    FileTag.objects.filter(group_id=group_id, key__startswith="cap ").delete()
    try:
        def fill_to(total):
            have = FileTag.objects.filter(group_id=group_id).count()
            start = FileTag.objects.filter(group_id=group_id, key__startswith="cap fill").count()
            FileTag.objects.bulk_create([
                FileTag(group_id=group_id, name=f"cap fill {n:04d}", key=f"cap fill {n:04d}")
                for n in range(start, start + total - have)])

        row = _file(opts, "caps", group="c")
        fill_to(tags.SUGGEST_NEW_UNTIL - 1)
        tags.edit(row, add=["Cap host one", "Cap host two"], source="billing")
        made = set(FileTag.objects.filter(group_id=group_id, key__startswith="cap host")
                   .values_list("key", flat=True))
        assert_eq(made, {"cap host one"}, "host code makes new tags only up to 800")
        assert_eq(FileTagLink.objects.filter(file=row).count(), 1, "and attaches only what it made")

        fill_to(tags.MAX_PER_GROUP)
        with th.assert_raises(me.ValueException):
            tags.edit(row, add=["Cap person"], source="user")
        tags.edit(row, add=["Cap host three"], source="billing")
        assert_true(not FileTag.objects.filter(group_id=group_id, key__in=["cap person", "cap host three"]).exists(),
                    "at 1000 a person is refused and host code is skipped")
        tags.edit(row, add=["cap host one"], source="user")
        assert_eq(FileTagLink.objects.get(file=row).state, "kept",
                  "an existing tag is still added at the cap")
    finally:
        FileTag.objects.filter(group_id=group_id, key__startswith="cap ").delete()


@th.django_unit_test("a save that moves a file and edits its tags is checked in the new group")
def test_move_and_tag_in_one_save(opts):
    from mojo.apps.fileman.models import File, FileTag

    FileTag.objects.filter(group_id=opts.group["b"], key="movedtag").delete()
    # In A, owned by a member of B who has no permission in A: owning the
    # file lets them save it, and their tag rights are in B only.
    row = _file(opts, "move_and_tag", owner=B_MEMBER)
    _login(opts, B_MEMBER)
    saved = opts.client.post(f"/api/fileman/file/{row.id}", {
        "group": opts.group["b"], "edit_tags": {"add": ["Movedtag"]}})
    assert_eq(saved.status_code, 200, f"the move and the tag edit both succeed: {saved.response}")
    assert_eq(File.objects.get(pk=row.id).group_id, opts.group["b"], "the file is in B")
    assert_eq(_payload_names(saved), ["Movedtag"], "the response carries the new tag")
    assert_true(FileTag.objects.filter(group_id=opts.group["b"], key="movedtag").exists(),
                "the tag was made in B, the group the file moved to")


@th.django_unit_test("a save that moves a file by group_id and edits its tags is checked in the new group")
def test_move_by_group_id_and_tag_in_one_save(opts):
    from mojo.apps.fileman.models import File, FileTag, FileTagLink
    from mojo.apps.fileman.services import tags

    # The framework writes the group FK under either name, `group` or its
    # column `group_id`, so both must count as a move.
    FileTag.objects.filter(group_id=opts.group["b"], key="movedalias").delete()
    row = _file(opts, "move_alias_and_tag", owner=B_MEMBER)
    tags.edit(row, add=["Leftbehind"], source="user")   # a tag of A, dropped by the move
    _login(opts, B_MEMBER)
    saved = opts.client.post(f"/api/fileman/file/{row.id}", {
        "group_id": opts.group["b"], "edit_tags": {"add": ["Movedalias"]}})
    assert_eq(saved.status_code, 200, f"the move and the tag edit both succeed: {saved.response}")
    assert_eq(File.objects.get(pk=row.id).group_id, opts.group["b"], "the file is in B")
    assert_eq(_payload_names(saved), ["Movedalias"], "the response carries the new tag")
    assert_true(FileTag.objects.filter(group_id=opts.group["b"], key="movedalias").exists(),
                "the tag was made in B, the group the file moved to")
    assert_eq(list(FileTagLink.objects.filter(file_id=row.id).values_list("tag__key", flat=True)),
              ["movedalias"], "the move dropped A's tag; only the new one is on the file")


@th.django_unit_test("a group value that does not move the file is checked before anything is saved")
def test_non_move_group_values_checked_first(opts):
    from mojo.apps.fileman.models import File, FileTagLink

    # B_MEMBER owns each file in A and has tag rights in B only. None of
    # these values moves the file, so the tag check runs before the save and
    # nothing is written: the current id as a float, an empty dict, the
    # current id zero-padded (under both names), and a group the caller may
    # not view (the framework skips that attach).
    group_a = opts.group["a"]
    _login(opts, B_MEMBER)
    for label, body in (
            ("float", {"group_id": float(group_a)}),
            ("empty_dict", {"group_id": {}}),
            ("zero_padded", {"group_id": f"0{group_a}"}),
            ("zero_padded_group", {"group": f"0{group_a}"}),
            ("unseen_group", {"group_id": opts.group["c"]})):
        row = _file(opts, f"nonmove_{label}", owner=B_MEMBER)
        saved = opts.client.post(f"/api/fileman/file/{row.id}", {
            **body, "filename": "ftag_after.txt", "edit_tags": {"add": ["Nonmoveprobe"]}})
        assert_eq(saved.status_code, 403, f"{label}: the tag check refuses: {saved.response}")
        after = File.objects.get(pk=row.id)
        assert_eq(after.filename, row.filename, f"{label}: the filename must not be saved")
        assert_eq(after.group_id, group_a, f"{label}: the file stays in A")
        assert_eq(FileTagLink.objects.filter(file_id=row.id).count(), 0,
                  f"{label}: no tag link is written")


@th.django_unit_test("_rest_body_moves_group resolves a group value the way the framework does")
def test_moves_group_matches_framework(opts):
    from mojo.apps.account.models import Group

    a, b, c = opts.group["a"], opts.group["b"], opts.group["c"]
    missing = Group.objects.order_by("-id").values_list("id", flat=True).first() + 1000
    row = _file(opts, "move_rule", owner=LINKED)          # in A; LINKED may view A and B, not C
    no_group = _file(opts, "move_rule_nogroup", group=None)
    request = _local_request("/api/fileman/file", {"graph": "default"}, LINKED, a)
    caller_group = request.group
    cases = (
        ({"group_id": float(a)}, False),
        ({"group_id": {}}, False),                 # saves the group's own row, never re-parents
        ({"group_id": f"0{a}"}, False),
        ({"group": f" {a} "}, False),
        ({"group_id": a}, False),
        ({"group_id": [b]}, False),
        ({"group_id": float(b)}, False),
        ({"group_id": "not a number"}, False),     # the framework raises before saving
        ({"group_id": c}, False),                  # not viewable: the framework skips it
        ({"group_id": missing}, False),            # unknown: the framework raises before saving
        ({"group_id": b}, True),
        ({"group": str(b)}, True),
        ({"group_id": f" 0{b} "}, True),
        ({"group_id": None}, True),
        ({"group": ""}, True),
        ({"group_id": 0}, True),
        ({"group_id": "0"}, True),
        ({"group_id": False}, True),               # a bool is an int to the framework: 0
        ({"group": b, "group_id": a}, False),      # body order: the last name wins
        ({"group_id": a, "group": b}, True),
    )
    for body, moves in cases:
        assert_eq(row._rest_body_moves_group(body, request), moves, f"{body!r} moves the file")
        assert_true(request.group == caller_group, f"{body!r}: request.group is put back")
        assert_eq(request.DATA.get("graph"), "default", f"{body!r}: the response graph is put back")
    assert_eq(no_group._rest_body_moves_group({"group_id": None}, request), False,
              "clearing the group of a file that has none is not a move")


@th.django_unit_test("?tags=1&tags=2 reads every value, like ?tags=1,2")
def test_repeated_tag_filter(opts):
    from mojo.apps.fileman.services import tags

    first, second = _tag(opts, "Repeatone"), _tag(opts, "Repeattwo")
    both, only_second = _file(opts, "rep_both"), _file(opts, "rep_two")
    tags.edit(both, add_ids=[first.id, second.id], source="user")
    tags.edit(only_second, add_ids=[second.id], source="user")
    _login(opts, MEMBER)
    repeated = opts.client.get(
        f"/api/fileman/file?group={opts.group['a']}&size=50&tags={first.id}&tags={second.id}")
    assert_eq(repeated.status_code, 200, f"a repeated key is accepted: {repeated.response}")
    assert_eq(_list_ids(repeated), [both.id], "every repeated id must match, not only the last")


@th.django_unit_test("a duplicate tag inside an open transaction is the plain 400")
def test_duplicate_in_open_transaction(opts):
    from django.db import transaction
    from mojo import errors as me
    from mojo.apps.fileman.models import FileTag

    existing = _tag(opts, "Savepointdupe")
    twin = FileTag(group_id=opts.group["a"])
    twin.set_name("savepointdupe")
    with transaction.atomic():
        # Straight to the save, past the check in on_rest_pre_save: the
        # unique constraint's backstop must give the same refusal.
        with th.assert_raises(me.ValueException):
            twin.atomic_save()
        assert_true(FileTag.objects.filter(pk=existing.pk).exists(),
                    "the caller's transaction is still usable afterwards")
