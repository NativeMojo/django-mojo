"""
Search files by words and, where available, by meaning (maestro #12683).

`GET /api/fileman/file/search?q=` reaches `respond(request, queryset)` from
`File.on_rest_list_response`, with exactly the queryset the file list would
page for this caller and these filters, including the empty one of a denied
caller. Both legs are built from that queryset, narrowed to active, completed
files, before any ranking or limit; nothing ranks first and filters after.

- Word leg: the list's own `on_rest_list_search` on `q`, filename hits
  first, then newest. Each row is labelled in Python with why it matched
  (`name`, `type`, `tag`, `summary`); a row with no label is dropped.
- Meaning leg: only with `mojo.apps.fileman_search` installed, a group on the
  request, a provider, a fingerprinted file this caller may see, and reading
  on for the group. The query is embedded once (cached five minutes per group)
  and files are ranked by cosine distance over that same queryset.
- The legs are merged by reciprocal rank fusion. The response says whether
  meaning was used and, when not, why.

No `pgvector` import at module level: fileman works without it. The keyword
arguments of `respond` and `_meaning` are test seams.
"""

import hashlib
import json
import re

from django.db.models import Case, IntegerField, Q, Value, When

from mojo import errors as me
from mojo.helpers import logit
from mojo.helpers.settings import settings


logger = logit.get_logger("fileman", "fileman.log")

APP = "mojo.apps.fileman_search"
FEATURE = "file_search"
Q_MAX = 200
SIZE_DEFAULT = 10
SIZE_MAX = 50
RRF_K = 60
CACHE_SECONDS = 300
VECTOR_DIM = 1024
MAX_DISTANCE = 0.80

# The list search's own token grammar (`MojoModel.on_rest_list_search`).
_TOKENS = re.compile(r'"([^"]+)"|(-?)(\w+):(\S+)|(-?)(\S+)')
_SPACES = re.compile(r"\s+")

# Word rank: the best reason a file has, in this order.
_WORD_ORDER = ("name", "tag", "summary", "type")


def terms(q):
    """The positive terms of `q`: quoted phrases and bare words.

    `-word` and `field:value` tokens are left out, as the list search reads
    them as an exclusion and a field filter.
    """
    found = []
    for quoted, _fp, field, value, prefix, word in _TOKENS.findall(q or ""):
        if quoted:
            found.append(quoted)
        elif field and value:
            continue
        elif word and prefix != "-":
            found.append(word)
    return [term for term in (t.strip() for t in found) if term]


def respond(request, queryset, *, installed=None, reading=None, embed=None, redis=None,
            dim=None):
    """The search response for `queryset`, the file list's own for this caller."""
    from mojo.apps.fileman.models import File

    q = (request.DATA.get("q") or "").strip()
    if not q:
        raise me.ValueException("q is required")
    if len(q) > Q_MAX:
        raise me.ValueException(f"q is longer than {Q_MAX} characters")
    try:
        limit = int(request.DATA.get("size") or SIZE_DEFAULT)
    except (TypeError, ValueError):
        limit = SIZE_DEFAULT
    limit = max(1, min(limit, SIZE_MAX))
    pool = max(limit * 3, 15)
    graph = File.rest_resolve_request_graph(request, "list")
    base = queryset.filter(is_active=True, upload_status=File.COMPLETED).order_by()

    words = _words(request, base, q, pool)
    meaning, reason = _meaning(request, base, q, pool, installed=installed,
                               reading=reading, embed=embed, redis=redis, dim=dim)
    ranked = _fuse(words, meaning)[:limit]

    items = []
    if ranked:
        ids = [file.pk for file, _why, _tag in ranked]
        # From the caller's own base, evaluated again now: a file moved,
        # transferred or deactivated since a leg ranked it is dropped.
        rows = {row["id"]: row for row in File.queryset_to_dict(
            base.filter(pk__in=ids), graph=graph)}
        for file, why, tag in ranked:
            row = rows.get(file.pk)
            if row is None:
                continue
            row["match"] = {"why": why, "tag": tag}
            items.append(row)
    return File.return_rest_response({
        "items": items,
        "count": len(items),
        "size": limit,
        "meaning": {"used": reason is None, "reason": reason},
    })


# ---------------------------------------------------------------------------
# Words
# ---------------------------------------------------------------------------

def _words(request, base, q, pool):
    """`[(file, why, tag)]`, best first; skipped when `q` has no positive term."""
    from mojo.apps.fileman.models import File
    from mojo.apps.fileman.services import tags

    found = terms(q)
    if not found:
        return []
    # The list's own matching (the Assistant tools do the same).
    had = "search" in request.DATA
    previous = request.DATA.get("search")
    request.DATA["search"] = q
    try:
        matched = File.on_rest_list_search(request, base)
    finally:
        if had:
            request.DATA["search"] = previous
        else:
            del request.DATA["search"]
    name_hit = Q()
    for term in found:
        name_hit |= Q(filename__icontains=term)
    rows = (tags.with_live_prefetch(matched.select_related("file_description"))
            .annotate(name_hit=Case(When(name_hit, then=Value(1)), default=Value(0),
                                    output_field=IntegerField()))
            .order_by("-name_hit", "-created")[:pool])

    labelled = []
    for file in rows:
        why, tag = _why(file, found)
        if why:
            labelled.append((file, why, tag))
    labelled.sort(key=lambda entry: (
        min(_WORD_ORDER.index(word) for word in entry[1]),
        -entry[0].created.timestamp()))
    return labelled


def _why(file, found):
    """Which of `name`, `type`, `tag`, `summary` a term hit, and the first tag."""
    from mojo.apps.fileman.models import FileDescription
    from mojo.apps.fileman.services import tags

    filename = (file.filename or "").casefold()
    content_type = (file.content_type or "").casefold()
    try:
        summary = (file.file_description.summary or "").casefold()
    except FileDescription.DoesNotExist:
        summary = ""
    links = [link for link in getattr(file, "_live_tag_links", [])
             if link.tag.group_id == file.group_id]
    why = []
    tag = None
    for term in found:
        word = term.casefold()
        if word in filename and "name" not in why:
            why.append("name")
        if word in content_type and "type" not in why:
            why.append("type")
        key = tags.search_key(term)
        for link in links:
            if key in link.tag.key:
                if "tag" not in why:
                    why.append("tag")
                if tag is None:
                    tag = link.tag.name
                break
        if word in summary and "summary" not in why:
            why.append("summary")
    return [word for word in ("name", "type", "tag", "summary") if word in why], tag


# ---------------------------------------------------------------------------
# Meaning
# ---------------------------------------------------------------------------

def _meaning(request, base, q, pool, *, installed=None, reading=None, embed=None, redis=None,
             dim=None):
    """`(rows, reason)`: files by cosine distance, or `[]` and why not."""
    from django.apps import apps
    from mojo.apps.fileman.services import describe
    from mojo.helpers import embeddings

    if installed is None:
        installed = apps.is_installed(APP)
    if not installed:
        return [], "not_installed"
    group = getattr(request, "group", None)
    if group is None:
        return [], "no_group"
    provider = embeddings.get_provider()
    if provider is None or not provider.is_available():
        return [], "provider"
    # A query vector of another length could never be compared: make no call.
    if (dim if dim is not None else embeddings.get_dim()) != VECTOR_DIM:
        return [], "provider"
    model = getattr(provider, "model_id", None) or provider.name
    candidates = base.filter(search_fingerprint__embedding__isnull=False,
                             search_fingerprint__embed_model=model)
    # Before any call: a caller who can see no fingerprinted file costs
    # nothing and learns nothing about the group's switch or cap.
    if not candidates.exists():
        return [], "nothing"
    enabled = reading(group) if reading is not None else describe.reading_enabled(group)
    if not enabled:
        return [], "off"

    vector, reason = _query_vector(request, group, model, q, embed, redis)
    if vector is None:
        return [], reason
    from pgvector.django import CosineDistance
    rows = list(candidates
                .annotate(distance=CosineDistance("search_fingerprint__embedding", vector))
                .order_by("distance")[:pool])
    # The floor is applied here, after the slice, never as a SQL filter (see
    # docit_kb's _vector_leg); rows arrive in distance order, so this drops a
    # suffix and the survivors keep their ranks.
    ceiling = settings.get_static("FILEMAN_SEARCH_MAX_DISTANCE", MAX_DISTANCE, kind="float")
    return [row for row in rows if row.distance is not None and row.distance <= ceiling], None


def _query_vector(request, group, model, q, embed, redis):
    """`(vector, None)` or `(None, reason)`; one call per query per group per 5 min."""
    from mojo.apps.account.services.llm_safety import LLMSafetyError

    normal = _SPACES.sub(" ", q.casefold()).strip()
    key = "fmsearch:q:" + hashlib.sha256(
        f"{model}\n{group.pk}\n{normal}".encode("utf-8")).hexdigest()
    try:
        connection = redis if redis is not None else _redis()
        cached = connection.get(key)
        if cached:
            vector = json.loads(cached)
            if isinstance(vector, list) and len(vector) == VECTOR_DIM:
                return vector, None
    except Exception as exc:
        connection = None
        logger.error("fileman search: query cache read failed: %s", type(exc).__name__)

    if embed is None:
        from mojo.helpers import embeddings
        embed = embeddings.embed_query
    user = getattr(request, "user", None)
    user_id = user.pk if user is not None and getattr(user, "is_authenticated", False) else None
    try:
        vector = list(embed(q, feature=FEATURE, group_id=group.pk, user_id=user_id))
    except LLMSafetyError as exc:
        return None, "cap" if exc.code == "group_cap_reached" else "provider"
    except Exception as exc:
        logger.error("fileman search: query embedding failed: %s", type(exc).__name__)
        return None, "provider"
    if len(vector) != VECTOR_DIM:
        logger.error("fileman search: query embedding has %s values, not %s",
                     len(vector), VECTOR_DIM)
        return None, "provider"
    if connection is not None:
        try:
            connection.set(key, json.dumps(vector), ex=CACHE_SECONDS)
        except Exception as exc:
            logger.error("fileman search: query cache write failed: %s", type(exc).__name__)
    return vector, None


def _redis():
    from mojo.helpers.redis import get_connection
    return get_connection()


# ---------------------------------------------------------------------------
# Fusion
# ---------------------------------------------------------------------------

def _fuse(words, meaning):
    """`[(file, why, tag)]` by reciprocal rank fusion, ties newest first."""
    merged = {}
    for rank, (file, why, tag) in enumerate(words, start=1):
        merged[file.pk] = [file, list(why), tag, 1.0 / (RRF_K + rank)]
    for rank, file in enumerate(meaning, start=1):
        entry = merged.get(file.pk)
        if entry is None:
            entry = merged[file.pk] = [file, [], None, 0.0]
        entry[1].append("meaning")
        entry[3] += 1.0 / (RRF_K + rank)
    ordered = sorted(merged.values(),
                     key=lambda entry: (-entry[3], -entry[0].created.timestamp()))
    return [(file, why, tag) for file, why, tag, _score in ordered]
