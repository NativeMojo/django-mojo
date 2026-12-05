"""GET /api/fileman/file/search over REST: who sees what (maestro #12683).

The search ranks exactly the queryset the file list would page for the
caller, so every permission branch of the list holds: system or group
permission, owner-only, a key's member groups, and the refusal. Reading is
turned on for the test server only inside `th.server_settings`, which is why
this package is opt-in and serial.

The server embeds queries with the mock provider, which gives identical text
an identical vector. A fingerprint stored as the mock vector of the query is
therefore the nearest possible match, and a test decides who may see it.
"""

from testit import helpers as th
from testit.helpers import assert_eq, assert_true


PREFIX = "fsrest_"
PASSWORD = "fsrest-pass-99!"
MEMBER = "fsrest_member"      # `files` in A
OWNER = "fsrest_owner"        # plain member of A: owns files, no file permission
OUTSIDER = "fsrest_outsider"  # signed in, in no group
USERS = [MEMBER, OWNER, OUTSIDER]
QUERY = "roof repair estimate"


def _clear():
    from mojo.apps.account.models import ApiKey, Group, GroupMember, Setting, User
    from mojo.apps.fileman.models import File, FileManager, FileTag

    File.objects.filter(file_manager__name__startswith=PREFIX).delete()
    FileTag.objects.filter(group__name__startswith=PREFIX).delete()
    FileManager.objects.filter(name__startswith=PREFIX).delete()
    ApiKey.objects.filter(name__startswith=PREFIX).delete()
    for setting in Setting.objects.filter(
            key="FILEMAN_READING_ENABLED", group__name__startswith=PREFIX):
        setting.remove_from_cache()
        setting.delete()
    GroupMember.objects.filter(group__name__startswith=PREFIX).delete()
    Group.objects.filter(name__startswith=PREFIX).delete()
    User.objects.filter(username__in=USERS).delete()


@th.django_unit_setup()
@th.requires_app("mojo.apps.fileman_search")
def setup_search_rest(opts):
    from mojo.apps.account.models import ApiKey, Group, Setting, User
    from mojo.apps.fileman.models import FileManager
    from mojo.decorators.limits import clear_rate_limits
    from mojo.helpers import embeddings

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
    for key in ("a", "b"):
        group = Group(name=f"{PREFIX}{key}")
        group.save()
        groups[key] = group
        Setting.set("FILEMAN_READING_ENABLED", True, group=group)
    member = groups["a"].add_member(users[MEMBER])
    member.add_permission("files")
    member.save()
    groups["a"].add_member(users[OWNER]).save()

    manager = FileManager(
        name=f"{PREFIX}fm", backend_type="file", backend_url=f"file:///{PREFIX}fm",
        is_active=True, group=groups["a"], is_default=True)
    manager.save()
    opts.fm = manager.id
    opts.group = {key: group.id for key, group in groups.items()}
    opts.users = {name: user.id for name, user in users.items()}
    opts.near = embeddings.MockProvider().embed([QUERY])[0]
    opts.far = embeddings.MockProvider().embed(["unrelated words entirely"])[0]

    opts.files = {
        # A's nearest file, owned by the member.
        "a_member": _file(opts, "a_member_notes.pdf", "a", MEMBER, opts.near),
        # A's file owned by the plain member.
        "a_owner": _file(opts, "a_owner_notes.pdf", "a", OWNER, opts.near),
        # B's file: the nearest possible match, and nobody here may see it.
        "b": _file(opts, "b_roof_repair_estimate.pdf", "b", MEMBER, opts.near),
        # A's inactive and unfinished files.
        "a_inactive": _file(opts, "a_roof_gone.pdf", "a", MEMBER, opts.near, active=False),
        "a_uploading": _file(opts, "a_roof_half.pdf", "a", MEMBER, opts.near,
                             status="uploading"),
    }
    _key, opts.key_token = ApiKey.create_for_group(
        groups["a"], f"{PREFIX}key_a", permissions={"view_fileman": True})


def _file(opts, name, group, owner, vector, active=True, status="completed"):
    from mojo.apps.fileman.models import File, FileManager
    from mojo.apps.fileman_search.models import FileFingerprint
    from mojo.helpers import dates

    row = File(filename=f"{PREFIX}{name}", content_type="application/pdf",
               file_manager=FileManager.objects.get(pk=opts.fm),
               group_id=opts.group[group], user_id=opts.users[owner])
    row.on_rest_pre_save({}, True)
    row.upload_status = status
    row.is_active = active
    row.save()
    FileFingerprint.objects.create(file_id=row.pk, embedding=vector, text_hash="h",
                                   embed_model="mock", checked=dates.utcnow())
    return row.pk


def _login(opts, username):
    assert_true(opts.client.login(username, PASSWORD), f"{username} login must succeed")


def _search(opts, **params):
    params.setdefault("q", QUERY)
    return opts.client.get("/api/fileman/file/search", params=params)


def _data(resp, label):
    assert_eq(resp.status_code, 200, f"{label}: search answers, got {resp.status_code} {resp.response}")
    return resp.response.data


def _ids(data):
    return [item.id for item in data["items"]]


def _ledger(group_id):
    from mojo.apps.account.models import LLMRequest
    return LLMRequest.objects.filter(feature="file_search", group_id=group_id).count()


def _as_key(opts):
    opts.client.logout()
    opts.client.bearer = "apikey"
    opts.client.access_token = opts.key_token
    opts.client.is_authenticated = True


@th.django_unit_test("search REST with reading on: member, owner-only and key-backed callers")
def test_reading_on_callers(opts):
    # One server_settings block for every caller: each block reloads the
    # test server twice.
    try:
        with th.server_settings(FILEMAN_READING=True):
            _login(opts, MEMBER)
            member = _data(_search(opts, group=opts.group["a"]), "member")
            _login(opts, OWNER)
            owner = _data(_search(opts, group=opts.group["a"]), "owner")
            _as_key(opts)
            key = _data(_search(opts), "key")
    finally:
        opts.client.logout()

    ids = _ids(member)
    assert_eq(member["meaning"]["used"], True, f"meaning was used, got {member['meaning']}")
    assert_true(opts.files["b"] not in ids, "another group's nearest file never appears")
    assert_true(opts.files["a_member"] in ids and opts.files["a_owner"] in ids,
                f"the member sees A's files, got {ids}")
    assert_true(opts.files["a_inactive"] not in ids and opts.files["a_uploading"] not in ids,
                "inactive and uploading files never appear")
    assert_true(all("meaning" in item.match.why for item in member["items"]),
                "each file found by meaning says so")

    assert_eq(_ids(owner), [opts.files["a_owner"]],
              "an owner-only caller sees only their own file")

    ids = _ids(key)
    assert_true(opts.files["b"] not in ids, "B's file never appears for A's key")
    assert_true(opts.files["a_member"] in ids, f"A's key sees A's files, got {ids}")


@th.django_unit_test("search REST: naming a foreign group gives own files only, with no call")
def test_foreign_group(opts):
    # `nothing` is decided before the group's switch is read, so this holds
    # with reading on or off.
    before = _ledger(opts.group["b"])
    _login(opts, OUTSIDER)
    data = _data(_search(opts, group=opts.group["b"]), "outsider")
    assert_eq(_ids(data), [], "the outsider owns no file in B and sees none")
    assert_eq(data["meaning"], {"used": False, "reason": "nothing"},
              "the reason says nothing about B's switch or cap")
    assert_eq(_ledger(opts.group["b"]), before, "no file_search call is counted for B")


@th.django_unit_test("search REST: a caller with no rights is refused")
def test_anonymous(opts):
    opts.client.logout()
    resp = _search(opts, group=opts.group["a"])
    assert_eq(resp.status_code, 401, f"an anonymous search is refused, got {resp.status_code}")


@th.django_unit_test("search REST: search=, _mode and a long q are refused")
def test_refusals(opts):
    _login(opts, MEMBER)
    for label, params in (("search", {"search": "roof"}), ("_mode", {"_mode": "count"}),
                          ("long q", {"q": "x" * 201}), ("empty q", {"q": ""})):
        resp = _search(opts, group=opts.group["a"], **params)
        assert_eq(resp.status_code, 400, f"{label} is refused, got {resp.status_code}")


@th.django_unit_test("search REST: the list's search= is unchanged")
def test_list_search_unchanged(opts):
    _login(opts, MEMBER)
    resp = opts.client.get("/api/fileman/file", params={
        "group": opts.group["a"], "search": "a_member_notes"})
    assert_eq(resp.status_code, 200, "the list answers")
    ids = [row.id for row in resp.response.data]
    assert_eq(ids, [opts.files["a_member"]], "the list's type-ahead finds by words as before")
    assert_true("match" not in resp.response.data[0], "the list rows carry no match")
