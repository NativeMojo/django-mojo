"""The search service: word labels and order, meaning, fusion, the query cache
and every reason meaning was not used (maestro #12683).

`search.respond` and `search._meaning` are called in-process with the
queryset the file list would page for the caller, and their seams
(`installed`, `reading`, `embed`, `redis`). Fingerprints are written directly
with chosen vectors, so a test decides which file is nearest.
"""

import json

from testit import helpers as th
from testit.helpers import assert_eq, assert_true


PREFIX = "fssr_"
MEMBER = "fssr_member"
OTHER = "fssr_other"
DIM = 1024


def _vec(*indexes):
    vector = [0.0] * DIM
    for index in indexes:
        vector[index % DIM] = 1.0
    norm = sum(v * v for v in vector) ** 0.5
    return [v / norm for v in vector]


class FakeQueryEmbed:
    def __init__(self, vector=None, error=None, during=None):
        self.calls = []
        self.vector = vector if vector is not None else _vec(1)
        self.error = error
        self.during = during

    def __call__(self, text, **kwargs):
        self.calls.append((text, kwargs))
        if self.during is not None:
            self.during()
        if self.error is not None:
            raise self.error
        return list(self.vector)


class FakeRedis:
    def __init__(self):
        self.data = {}

    def get(self, key):
        return self.data.get(key)

    def set(self, key, value, ex=None, nx=False):
        self.data[key] = value
        return True


def _on(group):
    return True


def _off(group):
    return False


# ---------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------

def _clear():
    from mojo.apps.account.models import Group, User
    from mojo.apps.fileman.models import File, FileManager, FileTag

    File.objects.filter(file_manager__name__startswith=PREFIX).delete()
    FileTag.objects.filter(group__name__startswith=PREFIX).delete()
    FileManager.objects.filter(name__startswith=PREFIX).delete()
    Group.objects.filter(name__startswith=PREFIX).delete()
    User.objects.filter(username__in=[MEMBER, OTHER]).delete()


@th.django_unit_setup()
@th.requires_app("mojo.apps.fileman_search")
def setup_search(opts):
    from mojo.apps.account.models import Group, User
    from mojo.apps.fileman.models import FileManager

    _clear()
    user = User(username=MEMBER, email=f"{MEMBER}@example.com")
    user.save()
    other = User(username=OTHER, email=f"{OTHER}@example.com")
    other.save()
    groups = {}
    for key in ("words", "meaning", "other", "empty", "moved", "owned", "deactivated"):
        group = Group(name=f"{PREFIX}{key}")
        group.save()
        groups[key] = group
    manager = FileManager(
        name=f"{PREFIX}fm", backend_type="file", backend_url=f"file:///{PREFIX}fm",
        is_active=True, group=groups["words"], is_default=True)
    manager.save()
    opts.fm = manager.id
    opts.user = user.id
    opts.other_user = other.id
    opts.group = {key: group.id for key, group in groups.items()}
    opts.ids = set()


def _mine(opts):
    return lambda call: (call["func"].startswith("mojo.apps.fileman_search.")
                         and (call.get("payload") or {}).get("file_id") in opts.ids)


def _file(opts, name, group="words", content_type="text/plain", summary=None,
          tags=(), vector=None, status="completed", active=True):
    from mojo.apps.fileman.models import File, FileManager
    from mojo.apps.fileman.services import describe
    from mojo.apps.fileman.services import tags as tag_service
    from mojo.apps.fileman_search.models import FileFingerprint
    from mojo.helpers import dates

    row = File(filename=f"{PREFIX}{name}", content_type=content_type,
               file_manager=FileManager.objects.get(pk=opts.fm),
               group_id=opts.group[group], user_id=opts.user)
    row.on_rest_pre_save({}, True)
    row.upload_status = status
    row.is_active = active
    row.save()
    opts.ids.add(row.pk)
    with th.capture_publishes(_mine(opts)):
        if summary:
            describe.set_summary(row, summary, source="ai")
        if tags:
            tag_service.edit(row, add=list(tags), source="ai")
    if vector is not None:
        FileFingerprint.objects.create(file_id=row.pk, embedding=vector, text_hash="h",
                                       embed_model="mock", checked=dates.utcnow())
    return row


def _request(opts, group="words", data=None):
    from objict import objict
    from mojo.apps.account.models import Group, User
    from testit.helpers import get_mock_request

    user = User.objects.get(pk=opts.user)
    request = get_mock_request(user=user)
    request.user = user
    request.group = Group.objects.get(pk=opts.group[group]) if group else None
    request.DATA = objict(data or {})
    return request


def _search(opts, q, group="words", queryset_group=None, queryset=None, **seams):
    """`respond` on the list's queryset for `group`; returns the payload `data`."""
    from mojo.apps.fileman.models import File
    from mojo.apps.fileman.services import search

    request = _request(opts, group, {"q": q, "size": 10})
    target = queryset_group or group
    if queryset is None:
        queryset = (File.objects.filter(group_id=opts.group[target]) if target
                    else File.objects.none())
    seams.setdefault("redis", FakeRedis())
    response = search.respond(request, queryset, **seams)
    return json.loads(response.content)["data"]


def _ids(data):
    return [item["id"] for item in data["items"]]


# ---------------------------------------------------------------------------
# Words
# ---------------------------------------------------------------------------

@th.django_unit_test("search words: each result says why it matched, with the tag")
def test_word_reasons(opts):
    named = _file(opts, "quote_signed.pdf")
    tagged = _file(opts, "scan_001.pdf", tags=["Quote"])
    described = _file(opts, "scan_002.pdf", summary="The accepted quote for the roof.")
    _file(opts, "unrelated.pdf", summary="Nothing to see.")

    data = _search(opts, "quote", installed=False)
    by_id = {item["id"]: item["match"] for item in data["items"]}
    assert_eq(by_id.get(named.pk, {}).get("why"), ["name"], "a filename hit says name")
    assert_eq(by_id.get(tagged.pk, {}).get("why"), ["tag"], "a tag hit says tag")
    assert_eq(by_id.get(tagged.pk, {}).get("tag"), "Quote", "the matching tag is named")
    assert_eq(by_id.get(described.pk, {}).get("why"), ["summary"], "a summary hit says summary")
    assert_eq(len(by_id), 3, f"only the three matching files come back, got {data['items']}")
    assert_eq(data["meaning"], {"used": False, "reason": "not_installed"},
              "meaning says why it was not used")
    assert_true(all(item["match"]["why"] for item in data["items"]),
                "no file is in the list with no reason")
    first = data["items"][0]
    assert_true("tags" in first and "description" in first,
                "rows are serialised in the list graph, tags and description included")


@th.django_unit_test("search words: an older filename match outranks a newer summary match")
def test_word_order(opts):
    older = _file(opts, "ledger_march.csv")
    newer = _file(opts, "scan_ledger.pdf", summary="A ledger page.")
    newer_summary = _file(opts, "scan_009.pdf", summary="The ledger for April.")
    data = _search(opts, "ledger", installed=False)
    ids = _ids(data)
    assert_true(ids.index(older.pk) < ids.index(newer_summary.pk),
                f"the older filename match comes first, got {ids}")
    assert_true(ids.index(newer.pk) < ids.index(newer_summary.pk),
                "every filename match comes before a summary-only match")


@th.django_unit_test("search words: a q with no positive term returns no word results")
def test_word_no_terms(opts):
    _file(opts, "draft_one.txt")
    data = _search(opts, "-draft", installed=False)
    assert_eq(data["items"], [], "an exclusion alone matches nothing by words")
    data = _search(opts, "10:30", installed=False)
    assert_eq(data["items"], [], "a field:value token alone matches nothing by words")


@th.django_unit_test("search: an empty or long q is refused")
def test_q_refused(opts):
    from mojo import errors as me
    for q in ("", "   ", "x" * 201):
        try:
            _search(opts, q, installed=False)
        except me.ValueException:
            continue
        assert_true(False, f"q={q[:10]!r}... must be refused")


# ---------------------------------------------------------------------------
# Meaning
# ---------------------------------------------------------------------------

@th.django_unit_test("search meaning: a file found only by meaning says meaning")
def test_meaning_only(opts):
    near = _file(opts, "offer.pdf", group="meaning", summary="Accepted offer.", vector=_vec(5))
    _file(opts, "far.pdf", group="meaning", summary="Holiday photos.", vector=_vec(900))
    embed = FakeQueryEmbed(_vec(5))
    data = _search(opts, "signed quote", group="meaning", installed=True,
                   reading=_on, embed=embed)
    assert_eq(data["meaning"], {"used": True, "reason": None}, "meaning was used")
    assert_eq(_ids(data), [near.pk], "only the near file passes the distance floor")
    assert_eq(data["items"][0]["match"]["why"], ["meaning"], "its only reason is meaning")
    assert_eq(len(embed.calls), 1, "one query embedding")
    assert_eq(embed.calls[0][1].get("feature"), "file_search", "counted as file_search")
    assert_eq(embed.calls[0][1].get("group_id"), opts.group["meaning"], "with the group")


@th.django_unit_test("search: fusion puts a file found both ways first")
def test_fusion(opts):
    both = _file(opts, "roof_quote.pdf", group="meaning", vector=_vec(11))
    words_only = _file(opts, "quote_old.pdf", group="meaning", vector=_vec(600))
    meaning_only = _file(opts, "scan_77.pdf", group="meaning", vector=_vec(11, 12))
    data = _search(opts, "quote", group="meaning", installed=True, reading=_on,
                   embed=FakeQueryEmbed(_vec(11)))
    ids = _ids(data)
    assert_eq(ids[0], both.pk, f"the file in both legs is first, got {ids}")
    by_id = {item["id"]: item["match"]["why"] for item in data["items"]}
    assert_eq(by_id[both.pk], ["name", "meaning"], "both reasons are given")
    assert_true(words_only.pk in by_id and meaning_only.pk in by_id,
                "files from either leg are kept")


@th.django_unit_test("search: an identical query in the same group reuses the query fingerprint")
def test_query_cache(opts):
    _file(opts, "cached.pdf", group="meaning", vector=_vec(20))
    redis = FakeRedis()
    embed = FakeQueryEmbed(_vec(20))
    for q in ("Cached  Thing", "cached thing"):
        _search(opts, q, group="meaning", installed=True, reading=_on, embed=embed, redis=redis)
    assert_eq(len(embed.calls), 1, "two identical searches make one call")


@th.django_unit_test("search: a configured vector length other than 1024 makes no query call")
def test_dimension_no_call(opts):
    _file(opts, "dimension_doc.pdf", group="meaning", vector=_vec(31))
    embed = FakeQueryEmbed(_vec(31))
    data = _search(opts, "dimension", group="meaning", installed=True, reading=_on,
                   embed=embed, dim=512)
    assert_eq(data["meaning"], {"used": False, "reason": "provider"},
              "meaning is not used when the configured length cannot be stored")
    assert_eq(embed.calls, [], "no query embedding is paid for")
    assert_eq(_ids(data) != [], True, "the word result is still returned")


@th.django_unit_test("search: every reason meaning was not used, with word results kept")
def test_reasons(opts):
    from mojo.apps.account.services.llm_safety import LLMSafetyError

    _file(opts, "reason_doc.pdf", group="meaning", vector=_vec(30))
    cases = [
        ("not_installed", dict(group="meaning", installed=False)),
        ("no_group", dict(group=None, queryset_group="meaning", installed=True, reading=_on)),
        ("nothing", dict(group="empty", installed=True, reading=_on)),
        ("off", dict(group="meaning", installed=True, reading=_off)),
        ("cap", dict(group="meaning", installed=True, reading=_on,
                     embed=FakeQueryEmbed(error=LLMSafetyError("group_cap_reached")))),
        ("provider", dict(group="meaning", installed=True, reading=_on,
                          embed=FakeQueryEmbed(error=RuntimeError("down")))),
        ("provider", dict(group="meaning", installed=True, reading=_on,
                          embed=FakeQueryEmbed(_vec(1)[:10]))),
    ]
    for reason, seams in cases:
        data = _search(opts, "reason", **seams)
        assert_eq(data["meaning"], {"used": False, "reason": reason},
                  f"meaning not used because {reason}")
        if seams.get("queryset_group", seams.get("group")) == "meaning":
            assert_true(len(data["items"]) == 1 and data["items"][0]["match"]["why"] == ["name"],
                        f"{reason}: the word result is still returned")


@th.django_unit_test("search permission: another group's nearest file never appears and costs no call")
def test_cross_group(opts):
    from mojo.apps.fileman.models import File
    from mojo.apps.fileman.services import search

    foreign = _file(opts, "foreign_secret_plan.pdf", group="other", vector=_vec(40))
    mine = _file(opts, "my_plan.pdf", group="meaning", vector=_vec(40, 41))
    data = _search(opts, "plan", group="meaning", installed=True, reading=_on,
                   embed=FakeQueryEmbed(_vec(40)))
    ids = _ids(data)
    assert_true(foreign.pk not in ids, "another group's file never appears, even when nearest")
    assert_true(mine.pk in ids, "the caller's own file is found")

    # A caller who can see no fingerprinted file of a group: no call at all.
    embed = FakeQueryEmbed(_vec(40))
    request = _request(opts, "other", {"q": "plan"})
    rows, reason = search._meaning(
        request, File.objects.none(), "plan", 15, installed=True, reading=_on,
        embed=embed, redis=FakeRedis())
    assert_eq((rows, reason), ([], "nothing"), "nothing visible: no meaning")
    assert_eq(len(embed.calls), 0, "and no AI call")


@th.django_unit_test("search: inactive and unfinished files never appear")
def test_inactive(opts):
    gone = _file(opts, "plan_gone.pdf", group="meaning", vector=_vec(50), active=False)
    half = _file(opts, "plan_half.pdf", group="meaning", vector=_vec(50), status="uploading")
    data = _search(opts, "plan", group="meaning", installed=True, reading=_on,
                   embed=FakeQueryEmbed(_vec(50)))
    ids = _ids(data)
    assert_true(gone.pk not in ids and half.pk not in ids,
                f"inactive and uploading files are left out, got {ids}")


# ---------------------------------------------------------------------------
# A file that changes while the query is embedded
# ---------------------------------------------------------------------------

def _changed_during_call(opts, group, change, owner_only=False):
    """Search `group` for a word hit that `change(file)` alters during the
    query embedding; returns (file, ids, response text)."""
    from mojo.apps.fileman.models import File

    hit = _file(opts, f"{group}_ledger.pdf", group=group, summary="Ledger for the shop.",
                vector=_vec(70))
    queryset = File.objects.filter(group_id=opts.group[group])
    if owner_only:
        queryset = queryset.filter(user_id=opts.user)
    embed = FakeQueryEmbed(_vec(70), during=lambda: change(hit))
    data = _search(opts, "ledger", group=group, queryset=queryset, installed=True,
                   reading=_on, embed=embed)
    assert_eq(len(embed.calls), 1, "the query was embedded, so the change ran mid-search")
    return hit, _ids(data), json.dumps(data)


def _rewrite(file_id, **fields):
    from mojo.apps.fileman.models import File, FileDescription
    File.objects.filter(pk=file_id).update(filename=f"{PREFIX}foreign_private.pdf", **fields)
    FileDescription.objects.filter(file_id=file_id).update(summary="Tenant B private update.")


@th.django_unit_test("search permission: a word hit moved to another group mid-search is not returned")
def test_moved_during_call(opts):
    hit, ids, text = _changed_during_call(
        opts, "moved", lambda f: _rewrite(f.pk, group_id=opts.group["other"]))
    assert_true(hit.pk not in ids, "the moved file is not in the response")
    assert_true("foreign_private" not in text and "Tenant B" not in text,
                "none of its new name or summary leaks")


@th.django_unit_test("search permission: a word hit given to another owner mid-search is not returned")
def test_owner_changed_during_call(opts):
    hit, ids, text = _changed_during_call(
        opts, "owned", lambda f: _rewrite(f.pk, user_id=opts.other_user), owner_only=True)
    assert_true(hit.pk not in ids, "the transferred file is not in the response")
    assert_true("foreign_private" not in text and "Tenant B" not in text,
                "none of its new name or summary leaks")


@th.django_unit_test("search permission: a word hit deactivated mid-search is not returned")
def test_deactivated_during_call(opts):
    hit, ids, text = _changed_during_call(
        opts, "deactivated", lambda f: _rewrite(f.pk, is_active=False))
    assert_true(hit.pk not in ids, "the deactivated file is not in the response")
    assert_true("foreign_private" not in text, "its new name does not leak")
