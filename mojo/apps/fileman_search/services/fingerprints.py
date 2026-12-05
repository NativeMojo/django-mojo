"""
Search fingerprints: one vector per file, from its name, tags and summary
(maestro #12683).

`refresh(file_id)` is the only code that calls the embedding provider for a
file, and nothing calls it in bulk except `sweep()`'s fixed budget. Before any
text is sent, the file passes the reading job's own gates again, on the text
being sent (`may_send`): the stored reason word cannot stand in for them, since
a host's veto may store any word, a person's summary writes `done` over an
earlier refusal, and `off` is written before any gate runs.

Every file judged has a `FileFingerprint` row; a held-back file's row has no
vector. Keyword arguments (`embed`, `reading`, `veto`, `redis`, `groups`,
`now`) are test seams; production passes none.
"""

import hashlib
import time

from django.db import IntegrityError
from django.db.models import F, Max, Q

from mojo.helpers import logit, secret_scan


logger = logit.get_logger("fileman_search", "fileman_search.log")

FEATURE = "file_search"
CHANNEL = "reading"
# The framework's own content-neutral reasons; a host's own word, `secret`,
# `host_veto` and `off` are never allowed.
ALLOWED_REASONS = frozenset(
    {"type", "too_large", "no_text", "cap", "refused", "error", "bad_reply"})

SWEEP_MAX = 300          # refresh jobs one sweep may publish, in all
NEVER_GROUPS = 200       # groups step (a) looks at
NEVER_PER_GROUP = 20     # never-judged files per group
DUE_MAX = 100            # step (b)
OFF_GROUPS = 200         # groups step (c) checks per run
OFF_DELETE = 5000        # fingerprints deleted per group per run
RECHECK = 200            # step (d)

GROUPS_CURSOR = "fmsearch:groups"
ID_CURSOR = "fmsearch:cursor"

REFRESH_JOB = "mojo.apps.fileman_search.asyncjobs.refresh_file"
MARK_TAG_JOB = "mojo.apps.fileman_search.asyncjobs.mark_tag"
SWEEP_JOB = "mojo.apps.fileman_search.asyncjobs.sweep"


# ---------------------------------------------------------------------------
# Text and model
# ---------------------------------------------------------------------------

def model_id():
    """The embedding model id, or None when no provider is available."""
    from mojo.helpers import embeddings

    provider = embeddings.get_provider()
    if provider is None or not provider.is_available():
        return None
    return getattr(provider, "model_id", None) or provider.name


def dimension_ok(dim=None):
    """True when the configured vector length fits the fingerprint column."""
    from mojo.apps.fileman_search.models.fingerprint import EMBEDDING_DIM
    from mojo.helpers import embeddings

    return (dim if dim is not None else embeddings.get_dim()) == EMBEDDING_DIM


def text_for(file, links=None):
    """Filename, live tag names sorted by key, and the summary, one per line."""
    from mojo.apps.fileman.services import tags
    from mojo.helpers import embeddings

    if links is None:
        links = tags.live_links(file)
    names = ", ".join(link.tag.name for link in sorted(links, key=lambda link: link.tag.key))
    summary = _description(file)
    summary = summary.summary if summary is not None else ""
    text = "\n".join([file.filename or "", names, summary or ""])
    return text[:embeddings.MAX_INPUT_CHARS]


def hash_for(text, model):
    return hashlib.sha256(f"{model}\n{text}".encode("utf-8")).hexdigest()


def _description(file):
    from mojo.apps.fileman.models import FileDescription
    try:
        return file.file_description
    except FileDescription.DoesNotExist:
        return None


# ---------------------------------------------------------------------------
# The gates
# ---------------------------------------------------------------------------

def _reading(reading, group):
    if reading is None:
        from mojo.apps.fileman.services import describe
        return describe.reading_enabled(group)
    return bool(reading(group))


def may_send(file, row, text, *, reading=None, veto=None):
    """True only when `text` about `file` may go to the embedding provider.

    `row` is the file's `FileDescription` (or None). The reading job's gates
    run again on the text being sent: the secret name check, the secret text
    check and the host veto (a veto that raises refuses).
    """
    from mojo.apps.fileman.models import File, FileDescription
    from mojo.apps.fileman.services import reading as reader

    if not file.is_active or file.upload_status != File.COMPLETED or file.group_id is None:
        return False
    if not _reading(reading, file.group):
        return False
    if row is None:
        return False
    if row.state != FileDescription.DONE:
        if row.state not in (FileDescription.SKIPPED, FileDescription.FAILED):
            return False
        if row.reason not in ALLOWED_REASONS:
            return False
    if secret_scan.name_looks_secret(file.filename or ""):
        return False
    if secret_scan.text_has_secret(text):
        return False
    return reader.host_veto(file, veto=veto, log=logger) is None


# ---------------------------------------------------------------------------
# One file
# ---------------------------------------------------------------------------

def refresh(file_id, *, embed=None, reading=None, veto=None, now=None, dim=None):
    """Judge one file and make its fingerprint when needed. Never raises.

    Returns `held` (may not be sent: the row keeps no vector), `same`
    (unchanged text and model, no call), `made`, `refused` (the call failed:
    the old vector stays and the row is marked stale), `dimension` (the
    configured or returned vector length is not EMBEDDING_DIM: no vector is
    kept and nothing retries the row until its text or the model changes),
    `no_provider` or `missing`.
    """
    try:
        return _refresh(file_id, embed, reading, veto, now, dim)
    except Exception as exc:
        logger.exception("fileman search: refresh of file %s failed: %s",
                         file_id, type(exc).__name__)
        return "error"


def _refresh(file_id, embed, reading, veto, now, dim):
    from mojo.apps.fileman.models import File
    from mojo.apps.fileman_search.models import FileFingerprint
    from mojo.helpers import dates

    now = now or dates.utcnow()
    file = (File.objects.select_related("group", "file_description")
            .filter(pk=file_id).first())
    if file is None:
        return "missing"
    row = FileFingerprint.objects.filter(file_id=file.pk).first()
    text = text_for(file)
    if not may_send(file, _description(file), text, reading=reading, veto=veto):
        _save(file.pk, embedding=None, text_hash="", embed_model="",
              stale=False, checked=now)
        return "held"
    model = model_id()
    if model is None:
        return "no_provider"
    if not dimension_ok(dim):
        # A vector of another length could never be stored: make no call.
        _save(file.pk, embedding=None, text_hash="", embed_model="",
              stale=False, checked=now)
        return "dimension"
    digest = hash_for(text, model)
    # Held rows keep an empty hash, so they never compare equal here.
    if row is not None and row.text_hash == digest and row.embed_model == model:
        FileFingerprint.objects.filter(pk=row.pk).update(stale=False, checked=now)
        return "same"

    if embed is None:
        from mojo.helpers import embeddings
        embed = embeddings.embed_texts
    try:
        vectors = embed([text], feature=FEATURE, group_id=file.group_id)
        vector = list(vectors[0])
    except Exception as exc:
        logger.error("fileman search: fingerprint of file %s refused: %s",
                     file.pk, getattr(exc, "code", None) or type(exc).__name__)
        return _refused(file.pk, row, now)
    from mojo.apps.fileman_search.models.fingerprint import EMBEDDING_DIM
    if len(vector) != EMBEDDING_DIM:
        logger.error("fileman search: fingerprint of file %s has %s values, not %s",
                     file.pk, len(vector), EMBEDDING_DIM)
        # Paid for once: keep the hash so nothing retries it, store no vector.
        _save(file.pk, embedding=None, text_hash=digest, embed_model=model,
              stale=False, checked=now)
        return "dimension"
    _save(file.pk, embedding=vector, text_hash=digest, embed_model=model,
          stale=False, checked=now)
    return "made"


def _refused(file_id, row, now):
    from mojo.apps.fileman_search.models import FileFingerprint

    if row is None:
        _save(file_id, embedding=None, text_hash="", embed_model="",
              stale=True, checked=now)
    else:
        FileFingerprint.objects.filter(pk=row.pk).update(stale=True, checked=now)
    return "refused"


def _save(file_id, **fields):
    from mojo.apps.fileman_search.models import FileFingerprint

    try:
        FileFingerprint.objects.update_or_create(file_id=file_id, defaults=fields)
    except IntegrityError:
        # Another job created the row first; ours is as new.
        FileFingerprint.objects.filter(file_id=file_id).update(**fields)


# ---------------------------------------------------------------------------
# Tags
# ---------------------------------------------------------------------------

def mark_tag(tag_id, group_id, action):
    """Mark the fingerprints a tag change touched stale, in one statement.

    No call is made here; the sweep's budget re-makes them.
    """
    from mojo.apps.fileman_search.models import FileFingerprint

    if action == "renamed":
        rows = FileFingerprint.objects.filter(
            pk__in=FileFingerprint.objects.filter(
                file__tag_links__tag_id=tag_id).values("pk"))
    elif action == "deleted":
        # The links are already gone; every fingerprint of the group may
        # have named the tag.
        rows = FileFingerprint.objects.filter(file__group_id=group_id)
    else:
        return 0
    return rows.update(stale=True)


# ---------------------------------------------------------------------------
# Receivers and jobs
# ---------------------------------------------------------------------------

def _publish(func, payload, key):
    from mojo.apps import jobs

    try:
        jobs.publish(func, payload, channel=CHANNEL, idempotency_key=key)
        return True
    except Exception as exc:
        # The sweep picks it up again.
        logger.error("fileman search: publish of %s failed: %s",
                     func.rsplit(".", 1)[-1], type(exc).__name__)
        return False


def on_file_described(sender, file_id=None, group_id=None, changed=(), **kwargs):
    """`file_described` receiver: publish a refresh. Never raises."""
    if not file_id or not ({"summary", "state", "tags"} & set(changed or ())):
        return False
    return _publish(REFRESH_JOB, {"file_id": file_id},
                    f"fmsearch:{file_id}:{int(time.time())}")


def on_tag_changed(sender, tag_id=None, group_id=None, action=None, **kwargs):
    """`file_tag_changed` receiver: publish `mark_tag`. Never raises."""
    if not tag_id:
        return False
    return _publish(MARK_TAG_JOB,
                    {"tag_id": tag_id, "group_id": group_id, "action": action},
                    f"fmsearch:t{tag_id}:{int(time.time())}")


# ---------------------------------------------------------------------------
# The sweep
# ---------------------------------------------------------------------------

def _redis(redis):
    if redis is not None:
        return redis
    from mojo.helpers.redis import get_connection
    return get_connection()


def _cursor(redis, key):
    try:
        return int(redis.get(key) or 0)
    except Exception:
        return 0


def _set_cursor(redis, key, value):
    try:
        redis.set(key, int(value))
    except Exception as exc:
        logger.error("fileman search: cursor %s not saved: %s", key, type(exc).__name__)


def _rotate(query, field, redis, key, size):
    """Up to `size` values of `field` after the cursor, wrapping to the start."""
    start = _cursor(redis, key)
    values = list(query.filter(**{f"{field}__gt": start})
                  .order_by(field).values_list(field, flat=True).distinct()[:size])
    if not values and start:
        values = list(query.order_by(field).values_list(field, flat=True).distinct()[:size])
    # A short page reached the end: start over next run.
    _set_cursor(redis, key, values[-1] if len(values) == size else 0)
    return values


def _groups(ids):
    from mojo.apps.account.models import Group
    return Group.objects.in_bulk(list(ids))


def sweep(now=None, *, groups=None, reading=None, redis=None):
    """Publish at most SWEEP_MAX refresh jobs; delete vectors where reading is off.

    (a) Never-judged files with an allowed description, newest groups first,
    NEVER_PER_GROUP per group, only where reading is on. (b) Due rows: stale,
    or the file or its description changed since `checked`, or a vector an
    older model made, oldest `checked` first. (c) Groups with reading off lose
    up to OFF_DELETE fingerprints per run, no AI call. (d) A rotating re-check by id, which heals a missed
    signal or a changed veto. `groups` limits every step to those group ids.
    """
    from mojo.apps.fileman.models import File, FileDescription
    from mojo.apps.fileman_search.models import FileFingerprint
    from mojo.helpers import dates

    now = now or dates.utcnow()
    redis = _redis(redis)
    slot = int(now.timestamp()) // 900
    counts = {"never": 0, "due": 0, "deleted": 0, "recheck": 0}
    budget = [SWEEP_MAX]
    seen = set()

    def publish(file_id, step):
        if budget[0] <= 0 or file_id in seen:
            return
        seen.add(file_id)
        if _publish(REFRESH_JOB, {"file_id": file_id}, f"fmsearch:{file_id}:s{slot}"):
            budget[0] -= 1
            counts[step] += 1

    fingerprints = FileFingerprint.objects.all()
    if groups is not None:
        fingerprints = fingerprints.filter(file__group_id__in=list(groups))
    model = model_id()
    provider = model is not None

    # (a) Never judged.
    if provider:
        rows = (FileDescription.objects
                .filter(file__is_active=True, file__upload_status=File.COMPLETED,
                        file__group__isnull=False, file__search_fingerprint__isnull=True)
                .filter(Q(state=FileDescription.DONE)
                        | Q(state__in=(FileDescription.SKIPPED, FileDescription.FAILED),
                            reason__in=ALLOWED_REASONS)))
        if groups is not None:
            rows = rows.filter(file__group_id__in=list(groups))
        found = list(rows.values("file__group_id").annotate(latest=Max("created"))
                     .order_by("-latest")[:NEVER_GROUPS])
        by_id = _groups(entry["file__group_id"] for entry in found)
        for entry in found:
            if budget[0] <= 0:
                break
            group = by_id.get(entry["file__group_id"])
            if group is None or not _reading(reading, group):
                continue
            for file_id in (rows.filter(file__group_id=group.pk).order_by("-created")
                            .values_list("file_id", flat=True)[:NEVER_PER_GROUP]):
                publish(file_id, "never")

    # (b) Due: stale, changed since checked, or a vector of an older model.
    if provider and budget[0] > 0:
        due = (fingerprints
               .filter(Q(stale=True) | Q(file__modified__gt=F("checked"))
                       | Q(file__file_description__modified__gt=F("checked"))
                       | (Q(embedding__isnull=False) & ~Q(embed_model=model)))
               .order_by("checked").values_list("file_id", flat=True)[:DUE_MAX])
        for file_id in due:
            publish(file_id, "due")

    # (c) Reading turned off: no AI call.
    group_ids = _rotate(fingerprints, "file__group_id", redis, GROUPS_CURSOR, OFF_GROUPS)
    by_id = _groups(group_ids)
    for group_id in group_ids:
        group = by_id.get(group_id)
        if group is not None and _reading(reading, group):
            continue
        ids = list(FileFingerprint.objects.filter(file__group_id=group_id)
                   .values_list("pk", flat=True)[:OFF_DELETE])
        if ids:
            deleted, _ = FileFingerprint.objects.filter(pk__in=ids).delete()
            counts["deleted"] += deleted

    # (d) Rotating re-check.
    if provider and budget[0] > 0:
        ids = _rotate(fingerprints, "pk", redis, ID_CURSOR, RECHECK)
        for file_id in FileFingerprint.objects.filter(pk__in=ids).order_by("pk") \
                .values_list("file_id", flat=True):
            publish(file_id, "recheck")
    return counts


def dispatch_sweep(now=None):
    """The cron dispatcher's one publish."""
    from mojo.helpers import dates

    now = now or dates.utcnow()
    return _publish(SWEEP_JOB, {}, f"fmsearch:sweep:{int(now.timestamp()) // 900}")
