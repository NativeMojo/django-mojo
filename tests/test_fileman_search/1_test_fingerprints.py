"""Search fingerprints: the gates, refresh, tag marking, the receivers and the
sweep (maestro #12683).

No test reaches a provider, changes a setting or patches anything: `refresh`,
`may_send` and `sweep` are driven through their keyword seams (`embed`,
`reading`, `veto`, `redis`, `groups`), test-owned groups carry their own
`FILEMAN_READING_ENABLED` row, and publishes are captured with
`th.capture_publishes` for this module's own file and tag ids only.
"""

from testit import helpers as th
from testit.helpers import assert_eq, assert_true


PREFIX = "fsfp_"
MEMBER = "fsfp_member"
REFRESH = "mojo.apps.fileman_search.asyncjobs.refresh_file"
MARK_TAG = "mojo.apps.fileman_search.asyncjobs.mark_tag"
DIM = 1024


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

def _vec(index):
    vector = [0.0] * DIM
    vector[index % DIM] = 1.0
    return vector


class FakeEmbed:
    """Records each call; returns one vector per text, or raises `error`."""

    def __init__(self, vector=None, error=None):
        self.calls = []
        self.vector = vector if vector is not None else _vec(1)
        self.error = error

    def __call__(self, texts, **kwargs):
        self.calls.append((list(texts), kwargs))
        if self.error is not None:
            raise self.error
        return [list(self.vector) for _ in texts]


class FakeRedis:
    def __init__(self):
        self.data = {}

    def get(self, key):
        return self.data.get(key)

    def set(self, key, value, ex=None, nx=False):
        if nx and key in self.data:
            return False
        self.data[key] = str(value)
        return True

    def eval(self, script, numkeys, *args):
        """The one script: delete KEYS[1] when it still holds ARGV[1]."""
        key, token = args[0], args[1]
        if self.data.get(key) != token:
            return 0
        del self.data[key]
        return 1


def _reading(group):
    from mojo.apps.fileman.services import describe
    return describe.reading_enabled(group, installed=True)


def _no_veto(file):
    return None


# ---------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------

def _clear():
    from mojo.apps.account.models import Group, Setting, User
    from mojo.apps.fileman.models import File, FileManager, FileTag

    File.objects.filter(file_manager__name__startswith=PREFIX).delete()
    FileTag.objects.filter(group__name__startswith=PREFIX).delete()
    FileManager.objects.filter(name__startswith=PREFIX).delete()
    for setting in Setting.objects.filter(
            key="FILEMAN_READING_ENABLED", group__name__startswith=PREFIX):
        setting.remove_from_cache()
        setting.delete()
    Group.objects.filter(name__startswith=PREFIX).delete()
    User.objects.filter(username=MEMBER).delete()


@th.django_unit_setup()
@th.requires_app("mojo.apps.fileman_search")
def setup_fingerprints(opts):
    from mojo.apps.account.models import Group, Setting, User
    from mojo.apps.fileman.models import FileManager

    _clear()
    user = User(username=MEMBER, email=f"{MEMBER}@example.com")
    user.save()
    groups = {}
    for key in ("on", "off", "bulk", "order", "dim", "model"):
        group = Group(name=f"{PREFIX}{key}")
        group.save()
        groups[key] = group
    for key in ("on", "bulk", "order", "dim", "model"):
        Setting.set("FILEMAN_READING_ENABLED", True, group=groups[key])
    manager = FileManager(
        name=f"{PREFIX}fm", backend_type="file", backend_url=f"file:///{PREFIX}fm",
        is_active=True, group=groups["on"], is_default=True)
    manager.save()
    opts.fm = manager.id
    opts.user = user.id
    opts.group = {key: group.id for key, group in groups.items()}
    opts.ids = set()
    opts.tags = set()


def _mine(opts):
    def match(call):
        payload = call.get("payload") or {}
        return (call["func"] == REFRESH and payload.get("file_id") in opts.ids) or (
            call["func"] == MARK_TAG and payload.get("tag_id") in opts.tags)
    return match


def _file(opts, name, group="on", status="completed", active=True):
    from mojo.apps.fileman.models import File, FileManager

    row = File(filename=f"{PREFIX}{name}", content_type="text/plain",
               file_manager=FileManager.objects.get(pk=opts.fm),
               group_id=opts.group[group] if group else None, user_id=opts.user)
    row.on_rest_pre_save({}, True)
    row.upload_status = status
    row.is_active = active
    row.save()
    opts.ids.add(row.pk)
    return _load(row.pk)


def _load(file_id):
    from mojo.apps.fileman.models import File
    return File.objects.select_related("group").get(pk=file_id)


def _summary(opts, f, text="Monthly sales for a small shop.", source="ai"):
    from mojo.apps.fileman.services import describe
    with th.capture_publishes(_mine(opts)):
        describe.set_summary(f, text, source=source)
    return _load(f.pk)


def _skip(opts, f, reason):
    from mojo.apps.fileman.services import describe
    with th.capture_publishes(_mine(opts)):
        describe.mark_skipped(f, reason)
    return _load(f.pk)


def _tag(opts, f, *names):
    from mojo.apps.fileman.services import tags
    with th.capture_publishes(_mine(opts)):
        tags.edit(f, add=list(names), source="ai")
    from mojo.apps.fileman.models import FileTag
    for tag in FileTag.objects.filter(group_id=f.group_id, name__in=names):
        opts.tags.add(tag.pk)
    return _load(f.pk)


def _refresh(f, embed=None, veto=_no_veto, reading=_reading, **kwargs):
    from mojo.apps.fileman_search.services import fingerprints
    return fingerprints.refresh(f.pk, embed=embed, reading=reading, veto=veto, **kwargs)


def _print(f):
    from mojo.apps.fileman_search.models import FileFingerprint
    return FileFingerprint.objects.filter(file_id=f.pk).first()


# ---------------------------------------------------------------------------
# The gates
# ---------------------------------------------------------------------------

@th.django_unit_test("refresh: each held-back route is never fingerprinted")
def test_held_routes(opts):
    held = {}
    held["no description"] = _file(opts, "plain.txt")
    held["pending"] = _file(opts, "waiting.txt")
    from mojo.apps.fileman.services import describe
    with th.capture_publishes(_mine(opts)):
        describe.mark_pending(held["pending"])
    for reason in ("secret", "host_veto", "legal_hold", "off"):
        held[f"skipped {reason}"] = _skip(opts, _file(opts, f"{reason}.txt"), reason)
    # A person's summary writes `done` over an earlier refusal; the name
    # check runs again on the file itself.
    held["person on secret name"] = _summary(
        opts, _file(opts, "password_list.txt"), "My list.", source="user")
    held["summary holds a secret"] = _summary(
        opts, _file(opts, "notes.txt"), "Deploy with ghp_" + "a" * 36)
    held["inactive"] = _summary(opts, _file(opts, "gone.txt", active=False))
    held["not completed"] = _summary(opts, _file(opts, "half.txt", status="uploading"))
    held["no group"] = _summary(opts, _file(opts, "mine.txt", group=None))
    held["reading off"] = _summary(opts, _file(opts, "quiet.txt", group="off"))

    for route, f in held.items():
        embed = FakeEmbed()
        ending = _refresh(f, embed=embed)
        assert_eq(ending, "held", f"{route}: the file is held back")
        assert_eq(len(embed.calls), 0, f"{route}: no text is sent")
        row = _print(f)
        assert_true(row is not None, f"{route}: a judged row is kept")
        assert_true(row.embedding is None, f"{route}: the row has no vector")

    f = _summary(opts, _file(opts, "vetoed.txt"))
    for label, veto in (("refuses", lambda file: "legal_hold"),
                        ("raises", lambda file: 1 / 0)):
        embed = FakeEmbed()
        assert_eq(_refresh(f, embed=embed, veto=veto), "held",
                  f"a veto that {label} holds the file")
        assert_eq(len(embed.calls), 0, f"a veto that {label}: no text is sent")


@th.django_unit_test("refresh: done, and skipped or failed for a content-neutral reason, are sent")
def test_allowed_routes(opts):
    from mojo.apps.fileman.services import describe

    done = _summary(opts, _file(opts, "done.txt"))
    typed = _skip(opts, _file(opts, "typed.bin"), "type")
    failed = _file(opts, "failed.txt")
    with th.capture_publishes(_mine(opts)):
        describe.mark_failed(failed, "error")
    for label, f in (("done", done), ("skipped: type", typed), ("failed: error", _load(failed.pk))):
        embed = FakeEmbed()
        assert_eq(_refresh(f, embed=embed), "made", f"{label}: a fingerprint is made")
        assert_eq(len(embed.calls), 1, f"{label}: one call")
        assert_eq(embed.calls[0][1].get("feature"), "file_search",
                  f"{label}: the call is counted as file_search")
        assert_eq(embed.calls[0][1].get("group_id"), f.group_id,
                  f"{label}: the call records the group")
        assert_true(_print(f).embedding is not None, f"{label}: the vector is stored")


# ---------------------------------------------------------------------------
# refresh
# ---------------------------------------------------------------------------

@th.django_unit_test("refresh: writes once, an unchanged text makes no call, an edit re-makes it")
def test_refresh_once(opts):
    f = _tag(opts, _summary(opts, _file(opts, "once.txt")), "invoice")
    embed = FakeEmbed()
    assert_eq(_refresh(f, embed=embed), "made", "the first refresh makes the fingerprint")
    sent = embed.calls[0][0][0]
    assert_true(f.filename in sent and "invoice" in sent and "Monthly sales" in sent,
                f"the text is the name, tags and summary, got {sent!r}")
    assert_eq(_refresh(f, embed=embed), "same", "an unchanged text is not sent again")
    assert_eq(len(embed.calls), 1, "still one call")

    f = _summary(opts, f, "A different summary.")
    assert_eq(_refresh(f, embed=embed), "made", "a summary edit re-makes it")
    assert_eq(len(embed.calls), 2, "one more call")


@th.django_unit_test("refresh: a file turned ineligible keeps a row with no vector")
def test_refresh_ineligible(opts):
    from mojo.apps.fileman.models import File

    f = _summary(opts, _file(opts, "turned.txt"))
    assert_eq(_refresh(f, embed=FakeEmbed()), "made", "first made")
    File.objects.filter(pk=f.pk).update(is_active=False)
    assert_eq(_refresh(f, embed=FakeEmbed()), "held", "an inactive file is held")
    row = _print(f)
    assert_true(row.embedding is None and row.text_hash == "",
                "the vector and hash are gone")


@th.django_unit_test("refresh: a refusal keeps the old vector, marks it stale and moves checked")
def test_refresh_refused(opts):
    from datetime import timedelta
    from mojo.apps.account.services.llm_safety import LLMSafetyError
    from mojo.helpers import dates

    f = _summary(opts, _file(opts, "refused.txt"))
    first = dates.utcnow() - timedelta(hours=1)
    assert_eq(_refresh(f, embed=FakeEmbed(_vec(7)), now=first), "made", "first made")
    f = _summary(opts, f, "Something new to say.")
    ending = _refresh(f, embed=FakeEmbed(error=LLMSafetyError("group_cap_reached")))
    assert_eq(ending, "refused", "a refused call ends refused")
    row = _print(f)
    assert_true(row.stale, "the row is marked stale")
    assert_true(row.checked > first, "checked moves, so the row goes to the back")
    assert_eq(list(row.embedding).index(1.0), 7, "the old vector stays")


@th.django_unit_test("refresh: a configured vector length other than 1024 makes no call")
def test_refresh_dimension_no_call(opts):
    f = _summary(opts, _file(opts, "dimension_config.txt"))
    embed = FakeEmbed()
    assert_eq(_refresh(f, embed=embed, dim=512), "dimension", "the refresh ends dimension")
    assert_eq(embed.calls, [], "no embedding is paid for")
    row = _print(f)
    assert_true(row is not None and row.embedding is None, "the row is judged, with no vector")
    assert_true(not row.stale, "the row is not stale, so the due step does not retry it")


@th.django_unit_test("refresh: a wrong-length reply is paid for once and never retried")
def test_refresh_dimension_reply(opts):
    from datetime import timedelta
    from mojo.helpers import dates

    f = _summary(opts, _file(opts, "dimension_reply.txt", group="dim"))
    embed = FakeEmbed(_vec(3)[:512])
    then = dates.utcnow() + timedelta(minutes=1)
    assert_eq(_refresh(f, embed=embed, now=then), "dimension", "a short vector ends dimension")
    row = _print(f)
    assert_true(row.embedding is None, "a wrong-length vector is not stored")
    assert_true(not row.stale and row.text_hash != "", "the row keeps its hash and is not stale")
    assert_eq(_refresh(_load(f.pk), embed=embed), "same", "a second refresh sees the same text")
    assert_eq(len(embed.calls), 1, "the second refresh makes no call")
    counts, published = _sweep(opts, ["dim"])
    assert_true(f.pk not in published[:counts["never"] + counts["due"]],
                f"the sweep's never and due steps leave it alone, counts {counts}")


# ---------------------------------------------------------------------------
# Overlapping refreshes
# ---------------------------------------------------------------------------

class DuringEmbed(FakeEmbed):
    """A FakeEmbed that runs `during()` inside its first call, as another job
    or a person would while the provider is answering."""

    def __init__(self, during, vector=None):
        super().__init__(vector)
        self.during = during

    def __call__(self, texts, **kwargs):
        if self.during is not None:
            during, self.during = self.during, None
            during()
        return super().__call__(texts, **kwargs)


@th.django_unit_test("refresh overlap: a second job on the same file makes no call and ends busy")
def test_overlap_busy(opts):
    f = _summary(opts, _file(opts, "overlap_busy.txt"))
    redis = FakeRedis()
    second = FakeEmbed()
    endings = []
    first = DuringEmbed(lambda: endings.append(
        _refresh(_load(f.pk), embed=second, redis=redis)))
    assert_eq(_refresh(f, embed=first, redis=redis), "made", "the first job makes the fingerprint")
    assert_eq(endings, ["busy"], "the overlapping job ends busy")
    assert_eq(len(first.calls) + len(second.calls), 1, "exactly one embedding for one text")
    assert_eq(redis.data, {}, "the lock is released")


@th.django_unit_test("refresh overlap: a summary changed during the call stores no vector")
def test_overlap_changed(opts):
    f = _summary(opts, _file(opts, "overlap_changed.txt"), "The first summary.")
    redis = FakeRedis()
    first = DuringEmbed(lambda: _summary(opts, _load(f.pk), "A newer summary."), _vec(8))
    ending = _refresh(f, embed=first, redis=redis)
    row = _print(f)
    assert_eq(ending, "changed", "a job whose text changed under it ends changed")
    assert_true(row is not None and row.embedding is None, "the old text's vector is not stored")
    assert_true(row.stale, "the row is stale, so the sweep re-makes it")
    later = FakeEmbed(_vec(9))
    assert_eq(_refresh(_load(f.pk), embed=later, redis=redis), "made", "a later refresh makes it")
    assert_true("A newer summary." in later.calls[0][0][0], "from the newer summary")


@th.django_unit_test("refresh overlap: a file held back during the call gets no vector back")
def test_overlap_held(opts):
    from mojo.apps.fileman.services import describe

    f = _summary(opts, _file(opts, "overlap_held.txt"), "Plain notes.")
    redis = FakeRedis()
    assert_eq(_refresh(f, embed=FakeEmbed(_vec(10)), redis=redis), "made", "first made")
    f = _summary(opts, _load(f.pk), "Plain notes, revised.")

    def hold():
        with th.capture_publishes(_mine(opts)):
            describe.mark_skipped(_load(f.pk), "secret")

    ending = _refresh(f, embed=DuringEmbed(hold, _vec(11)), redis=redis)
    row = _print(f)
    assert_eq(ending, "held", "a job whose file was held back during the call ends held")
    assert_true(row.embedding is None, "no vector is stored or kept")
    assert_true(not row.stale and row.text_hash == "", "the row is the held row")


@th.django_unit_test("refresh overlap: a wrong-length reply for changed text is stale, not kept")
def test_overlap_changed_wrong_length(opts):
    f = _summary(opts, _file(opts, "overlap_short.txt"), "Short at first.")
    redis = FakeRedis()
    first = DuringEmbed(lambda: _summary(opts, _load(f.pk), "Changed meanwhile."),
                        _vec(12)[:512])
    ending = _refresh(f, embed=first, redis=redis)
    row = _print(f)
    assert_eq(ending, "changed", "the changed text wins over the wrong length")
    assert_true(row.stale and row.text_hash == "", "the row is stale, with no hash to match")
    later = FakeEmbed(_vec(13))
    assert_eq(_refresh(_load(f.pk), embed=later, redis=redis), "made",
              "the next refresh makes a call rather than seeing it as unchanged")


@th.django_unit_test("refresh: never raises")
def test_refresh_never_raises(opts):
    from mojo.apps.fileman_search.services import fingerprints

    f = _summary(opts, _file(opts, "calm.txt"))
    assert_eq(_refresh(f, embed=FakeEmbed(error=RuntimeError("down"))), "refused",
              "a provider error ends refused")

    def broken(group):
        raise RuntimeError("settings down")
    assert_eq(_refresh(f, embed=FakeEmbed(), reading=broken), "error",
              "an unexpected error ends error, not an exception")
    assert_eq(fingerprints.refresh(10 ** 12, embed=FakeEmbed()), "missing",
              "a missing file returns missing")


# ---------------------------------------------------------------------------
# Tags and receivers
# ---------------------------------------------------------------------------

@th.django_unit_test("mark_tag: a rename marks files carrying the tag, a delete marks the group, no call")
def test_mark_tag(opts):
    from mojo.apps.fileman.models import FileTag
    from mojo.apps.fileman_search.models import FileFingerprint
    from mojo.apps.fileman_search.services import fingerprints

    carrying = _tag(opts, _summary(opts, _file(opts, "carry.txt")), "contract")
    other = _summary(opts, _file(opts, "other.txt"))
    for f in (carrying, other):
        assert_eq(_refresh(f, embed=FakeEmbed()), "made", "made")
    tag = FileTag.objects.get(group_id=opts.group["on"], name="contract")

    fingerprints.mark_tag(tag.pk, opts.group["on"], "renamed")
    assert_true(_print(carrying).stale, "a rename marks the file carrying the tag")
    assert_true(not _print(other).stale, "a rename leaves other files alone")

    FileFingerprint.objects.filter(file_id__in=[carrying.pk, other.pk]).update(stale=False)
    fingerprints.mark_tag(tag.pk, opts.group["on"], "deleted")
    assert_true(_print(carrying).stale and _print(other).stale,
                "a delete marks every fingerprint of the group")


@th.django_unit_test("receivers: file_described and file_tag_changed only publish")
def test_receivers(opts):
    from mojo.apps.fileman_search.services import fingerprints

    f = _file(opts, "signal.txt")
    with th.capture_publishes(_mine(opts)) as calls:
        fingerprints.on_file_described(None, file_id=f.pk, group_id=f.group_id,
                                       changed=frozenset({"summary"}))
        fingerprints.on_file_described(None, file_id=f.pk, group_id=f.group_id,
                                       changed=frozenset({"other"}))
    assert_eq([c["func"] for c in calls], [REFRESH], "one refresh, for the summary change only")
    assert_eq(calls[0]["channel"], "reading", "on the reading channel")

    opts.tags.add(987654321)
    with th.capture_publishes(_mine(opts)) as calls:
        fingerprints.on_tag_changed(None, tag_id=987654321, group_id=f.group_id,
                                    action="renamed")
    assert_eq([c["func"] for c in calls], [MARK_TAG], "a tag change publishes mark_tag")
    assert_eq(calls[0]["payload"]["action"], "renamed", "the action is passed on")

    # The connected receivers fire on a real description change.
    with th.capture_publishes(_mine(opts)) as calls:
        from mojo.apps.fileman.services import describe
        describe.set_summary(f, "Signal test.", source="ai")
    assert_true(any(c["func"] == REFRESH for c in calls),
                "a summary write publishes a refresh through the connected receiver")


# ---------------------------------------------------------------------------
# The sweep
# ---------------------------------------------------------------------------

def _sweep(opts, groups, redis=None):
    from mojo.apps.fileman_search.services import fingerprints
    with th.capture_publishes(_mine(opts)) as calls:
        counts = fingerprints.sweep(groups=[opts.group[g] for g in groups],
                                    reading=_reading, redis=redis or FakeRedis())
    return counts, [c["payload"]["file_id"] for c in calls]


@th.django_unit_test("sweep: a never-judged file is found once; a held file is not found again")
def test_sweep_never(opts):
    good = _summary(opts, _file(opts, "never_good.txt"))
    held = _summary(opts, _file(opts, "never_password.txt"))
    counts, published = _sweep(opts, ["on"])
    assert_true(good.pk in published and held.pk in published,
                "both never-judged files are published")
    assert_eq(_refresh(_load(good.pk), embed=FakeEmbed()), "made", "good made")
    assert_eq(_refresh(_load(held.pk), embed=FakeEmbed()), "held", "held judged")
    counts, published = _sweep(opts, ["on"])
    never = published[:counts["never"]]
    assert_true(good.pk not in never and held.pk not in never,
                f"neither judged file is never-judged again, got {never}")


@th.django_unit_test("sweep: a group with reading off is skipped in step (a) and loses its vectors")
def test_sweep_off(opts):
    from mojo.apps.fileman_search.models import FileFingerprint
    from mojo.helpers import dates

    quiet = _summary(opts, _file(opts, "off_never.txt", group="off"))
    counts, published = _sweep(opts, ["off"])
    assert_true(quiet.pk not in published, "a never-judged file of a group with reading off waits")

    stored = _summary(opts, _file(opts, "off_stored.txt", group="off"))
    FileFingerprint.objects.create(file_id=stored.pk, embedding=_vec(2), text_hash="x",
                                   embed_model="mock", checked=dates.utcnow())
    counts, published = _sweep(opts, ["off"])
    assert_true(counts["deleted"] >= 1, f"vectors are deleted, counts {counts}")
    assert_true(_print(stored) is None, "the fingerprint of the group with reading off is gone")
    assert_true(stored.pk not in published, "no call is made for it")


@th.django_unit_test("sweep: stale and changed rows are due, oldest checked first")
def test_sweep_due(opts):
    from datetime import timedelta
    from mojo.apps.fileman.models import File
    from mojo.apps.fileman_search.models import FileFingerprint
    from mojo.helpers import dates

    now = dates.utcnow()
    newer = _summary(opts, _file(opts, "due_newer.txt", group="order"))
    older = _summary(opts, _file(opts, "due_older.txt", group="order"))
    changed = _summary(opts, _file(opts, "due_changed.txt", group="order"))
    fresh = _summary(opts, _file(opts, "due_fresh.txt", group="order"))
    for f, checked, stale in ((newer, now - timedelta(minutes=5), True),
                              (older, now - timedelta(minutes=50), True),
                              (fresh, now + timedelta(minutes=5), False),
                              (changed, now + timedelta(minutes=5), False)):
        FileFingerprint.objects.create(file_id=f.pk, embedding=_vec(4), text_hash="h",
                                       embed_model="mock", stale=stale, checked=checked)
    File.objects.filter(pk=changed.pk).update(modified=now + timedelta(minutes=10))

    counts, published = _sweep(opts, ["order"])
    due = published[:counts["due"]]
    assert_eq(counts["never"], 0, "nothing is never-judged here")
    assert_eq(due, [older.pk, newer.pk, changed.pk],
              "stale rows oldest checked first, then the changed file; the fresh row waits")


@th.django_unit_test("sweep: a vector an older model made is due")
def test_sweep_due_model(opts):
    from datetime import timedelta
    from mojo.apps.fileman_search.models import FileFingerprint
    from mojo.apps.fileman_search.services import fingerprints
    from mojo.helpers import dates

    model = fingerprints.model_id()
    later = dates.utcnow() + timedelta(minutes=5)
    old = _summary(opts, _file(opts, "model_old.txt", group="model"))
    current = _summary(opts, _file(opts, "model_current.txt", group="model"))
    FileFingerprint.objects.create(file_id=old.pk, embedding=_vec(6), text_hash="h",
                                   embed_model=f"{model}-older", checked=later)
    FileFingerprint.objects.create(file_id=current.pk, embedding=_vec(6), text_hash="h",
                                   embed_model=model, checked=later)
    counts, published = _sweep(opts, ["model"])
    due = published[:counts["due"]]
    assert_true(old.pk in due, f"the older model's vector is due, got {due}")
    assert_true(current.pk not in due, "the current model's vector is not")


@th.django_unit_test("sweep: discovery moves past groups with reading off to older backlog")
def test_sweep_never_rotates(opts):
    from datetime import timedelta
    from mojo.apps.account.models import Group
    from mojo.apps.fileman.models import File, FileDescription, FileManager
    from mojo.apps.fileman_search.services import fingerprints
    from mojo.helpers import dates

    manager = FileManager.objects.get(pk=opts.fm)
    enabled = Group(name=f"{PREFIX}rot_on")
    enabled.save()
    disabled = []
    for n in range(fingerprints.NEVER_GROUPS):
        group = Group(name=f"{PREFIX}rot_off{n}")
        group.save()
        disabled.append(group.pk)
    group_ids = [enabled.pk] + disabled
    File.objects.bulk_create([
        File(filename=f"{PREFIX}rot_{gid}.txt", content_type="text/plain",
             file_manager=manager, group_id=gid, user_id=opts.user,
             upload_status=File.COMPLETED, is_active=True)
        for gid in group_ids])
    files = dict(File.objects.filter(group_id__in=group_ids).values_list("group_id", "pk"))
    opts.ids.update(files.values())
    FileDescription.objects.bulk_create([
        FileDescription(file_id=file_id, summary="Backlog.", state=FileDescription.DONE,
                        source="ai")
        for file_id in files.values()])
    FileDescription.objects.filter(file_id=files[enabled.pk]).update(
        created=dates.utcnow() - timedelta(hours=1))

    redis = FakeRedis()
    published = []
    for _ in range(2):
        with th.capture_publishes(_mine(opts)) as calls:
            fingerprints.sweep(groups=group_ids, reading=lambda group: group.pk == enabled.pk,
                               redis=redis)
        ids = [c["payload"]["file_id"] for c in calls]
        assert_true(len(ids) <= fingerprints.SWEEP_MAX, "each sweep stays within its budget")
        published += ids
    assert_true(files[enabled.pk] in published,
                "the older enabled group's file is found within two sweeps")
    assert_true(all(files[gid] not in published for gid in disabled),
                "no file of a group with reading off is published")


@th.django_unit_test("sweep: publishes at most SWEEP_MAX refresh jobs")
def test_sweep_budget(opts):
    from mojo.apps.account.models import Group
    from mojo.apps.fileman.models import File, FileDescription, FileManager
    from mojo.apps.fileman_search.services import fingerprints

    manager = FileManager.objects.get(pk=opts.fm)
    per_group = fingerprints.NEVER_PER_GROUP
    group_count = fingerprints.SWEEP_MAX // per_group + 2
    group_ids = []
    for n in range(group_count):
        group = Group(name=f"{PREFIX}bulk{n}")
        group.save()
        group_ids.append(group.pk)
        File.objects.bulk_create([
            File(filename=f"{PREFIX}bulk{n}_{m}.txt", content_type="text/plain",
                 file_manager=manager, group_id=group.pk, user_id=opts.user,
                 upload_status=File.COMPLETED, is_active=True)
            for m in range(per_group)])
    ids = list(File.objects.filter(group_id__in=group_ids).values_list("pk", flat=True))
    opts.ids.update(ids)
    FileDescription.objects.bulk_create([
        FileDescription(file_id=file_id, summary="Bulk.", state=FileDescription.DONE,
                        source="ai")
        for file_id in ids])
    with th.capture_publishes(_mine(opts)) as calls:
        counts = fingerprints.sweep(groups=group_ids, reading=lambda group: True,
                                    redis=FakeRedis())
    published = [c["payload"]["file_id"] for c in calls]
    assert_true(len(ids) > fingerprints.SWEEP_MAX, "more never-judged files than the budget")
    assert_eq(len(published), fingerprints.SWEEP_MAX,
              f"one sweep publishes exactly SWEEP_MAX jobs, counts {counts}")
    assert_eq(len(set(published)), len(published), "no file is published twice in one sweep")
