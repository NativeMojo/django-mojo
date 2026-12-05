"""
Tags on files (maestro #12676).

A group has its own tags (`FileTag`); a file carries some of them through
`FileTagLink` rows, each recording where the tag came from (`source`: `user`,
`ai`, or a short host word) and its state:

- `suggested`: host code or the reader added it; it counts for filtering and
  search at once.
- `kept`: a person added it, or kept a suggestion.
- `removed`: a person or host code took it off. The row stays, and is what
  stops the reader or host code putting the tag back. A person adding it
  again makes it `kept`.

This module is the only code that writes `FileTag.key` (through
`FileTag.set_name`, which calls `clean_name`) or any `FileTagLink` row. REST
(`File.on_action_edit_tags`) and host code call the same `edit`.

The limits are constants, not settings: a name longer than `MAX_NAME` would
overflow its column.
"""

import re
import unicodedata

from django.db import transaction
from django.db.models import Count, F, Prefetch

from mojo import errors as me


MAX_NAME = 64
# FileTag.key's column. Unicode casefolding turns one character into at most
# three ("\ufb03" -> "ffi"), so a 64-character name has a key of at most 192.
MAX_KEY = 3 * MAX_NAME
MAX_PER_FILE = 32
MAX_PER_GROUP = 1000
SUGGEST_NEW_UNTIL = 800  # a non-person source stops making new tags here
MAX_EDIT_ITEMS = 64      # entries in one list of one edit
MAX_FILTER_IDS = 10      # ids in one ?tags= / ?tags__in= filter

SUGGESTED = "suggested"
KEPT = "kept"
REMOVED = "removed"
LIVE = (SUGGESTED, KEPT)

USER = "user"
SOURCE_RE = re.compile(r"^[a-z0-9_]{1,16}$")

EDIT_KEYS = ("add", "add_ids", "keep", "remove")

_SPACES = re.compile(r"\s+")
_DIGITS = re.compile(r"^[0-9]+$")


# ---------------------------------------------------------------------------
# Names
# ---------------------------------------------------------------------------

def clean_name(value):
    """Return `(name, key)` for a tag name as typed, or raise a 400.

    Normalizes to NFC, strips the ends, refuses a comma, a line break or a
    control character inside, and collapses inner whitespace (a tab
    included) to one space. `key` is the casefolded name: two names with the
    same key are the same tag.
    """
    if not isinstance(value, str):
        raise me.ValueException("A tag name must be text")
    # NFC first, so "é" typed as one character or as e plus an accent is one
    # tag, not two that look the same.
    name = unicodedata.normalize("NFC", value).strip()
    if not name:
        raise me.ValueException("A tag name cannot be empty")
    if "," in name:
        raise me.ValueException("A tag name cannot contain a comma")
    for char in name:
        # A tab is spacing, collapsed below; every other control character
        # and every line break (Zl, Zp, and the Cc ones such as \n) is refused.
        if char != "\t" and unicodedata.category(char) in ("Cc", "Zl", "Zp"):
            raise me.ValueException(
                "A tag name cannot contain a line break or a control character")
    name = _SPACES.sub(" ", name)
    key = name.casefold()
    if len(name) > MAX_NAME or len(key) > MAX_KEY:
        raise me.ValueException(f"A tag name can be at most {MAX_NAME} characters")
    return name, key


def refuse_duplicate(tag):
    """Raise a 400 naming the other tag when `tag`'s key is taken in its group."""
    from mojo.apps.fileman.models import FileTag

    if tag.group_id is None or not tag.key:
        return
    other = (FileTag.objects.filter(group_id=tag.group_id, key=tag.key)
             .exclude(pk=tag.pk).only("id", "name").first())
    if other is not None:
        raise me.ValueException(
            f'This group already has the tag "{other.name}" (id {other.id})')


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------

def live_links(file):
    """The file's suggested and kept links, tag loaded, in one query."""
    from mojo.apps.fileman.models import FileTagLink

    if file.pk is None or file.group_id is None:
        return []
    return list(
        FileTagLink.objects.filter(
            file_id=file.pk, state__in=LIVE, tag__group_id=file.group_id)
        .select_related("tag").order_by("tag__key"))


def search_key(term):
    """A search word in the form tag keys are stored in."""
    return unicodedata.normalize("NFC", term).casefold()


def with_live_prefetch(queryset):
    """`queryset` with `live_prefetch()` added once; a second would raise."""
    for lookup in getattr(queryset, "_prefetch_related_lookups", ()):
        if getattr(lookup, "to_attr", None) == "_live_tag_links":
            return queryset
    return queryset.prefetch_related(live_prefetch())


def live_prefetch():
    """The list prefetch for `File.tag_list`: one query per page of files.

    `to_attr` is required. An unnamed filtered prefetch would replace
    `file.tag_links.all()` for the rest of the request, hiding removed links
    from anything that writes.
    """
    from mojo.apps.fileman.models import FileTagLink

    return Prefetch(
        "tag_links",
        queryset=FileTagLink.objects.filter(state__in=LIVE)
        .select_related("tag").order_by("tag__key"),
        to_attr="_live_tag_links")


def payload(file, links):
    """`[{id, name, state}]` for the file payload; another group's tag never shows."""
    return [
        {"id": link.tag_id, "name": link.tag.name, "state": link.state}
        for link in links
        if link.state in LIVE and link.tag.group_id == file.group_id
    ]


def files_with_tags(ids, match_all):
    """A `file_id` subquery: files with every one (`match_all`) or any of `ids`.

    Suggested and kept links count; a link to another group's tag never does.
    """
    from mojo.apps.fileman.models import FileTagLink

    links = FileTagLink.objects.filter(
        state__in=LIVE, tag__group_id=F("file__group_id"), tag_id__in=ids)
    if match_all and len(ids) > 1:
        links = (links.values("file_id")
                 .annotate(n=Count("tag_id", distinct=True))
                 .filter(n=len(ids)))
    return links.values("file_id")


def parse_filter_ids(value, key):
    """Tag ids from a `?tags=` / `?tags__in=` value, or a 400.

    A query string gives "3,5", or ["3", "5"] when the key is repeated; a
    `_stats` bundle may give 3 or [3, 5]. Whole numbers only, at most
    MAX_FILTER_IDS.
    """
    values = value if isinstance(value, (list, tuple)) else [value]
    parts = []
    for item in values:
        if isinstance(item, str):
            parts.extend(part.strip() for part in item.split(","))
        else:
            parts.append(item)
    ids = []
    for part in parts:
        if type(part) is int:
            number = part
        elif isinstance(part, str) and _DIGITS.match(part):
            number = int(part)
        else:
            raise me.ValueException(f"{key} takes tag ids, for example {key}=3,5")
        if number <= 0:
            raise me.ValueException(f"{key} takes tag ids, for example {key}=3,5")
        if number not in ids:
            ids.append(number)
    if not ids:
        raise me.ValueException(f"{key} needs at least one tag id")
    if len(ids) > MAX_FILTER_IDS:
        raise me.ValueException(f"{key} takes at most {MAX_FILTER_IDS} tag ids")
    return ids


# ---------------------------------------------------------------------------
# Writes
# ---------------------------------------------------------------------------

def drop_for_group_change(file):
    """Take every tag off a file that moved to another group."""
    from mojo.apps.fileman.models import FileTagLink

    if file.pk is not None:
        deleted, _ = FileTagLink.objects.filter(file_id=file.pk).delete()
        if deleted:
            _announce(file.pk, file.group_id)


def _announce(file_id, group_id):
    """`signals.file_described` with `{"tags"}`, after commit."""
    from mojo.apps.fileman import signals
    from mojo.apps.fileman.models import File

    signals.announce(
        signals.file_described, File,
        file_id=file_id, group_id=group_id, changed=frozenset({"tags"}))


def _id_list(values, key):
    if values is None:
        return []
    if not isinstance(values, (list, tuple, set)):
        raise me.ValueException(f"edit_tags.{key} must be a list of tag ids")
    ids = []
    for value in values:
        if type(value) is not int or value <= 0:
            raise me.ValueException(f"edit_tags.{key} must be a list of tag ids")
        if value not in ids:
            ids.append(value)
    if len(ids) > MAX_EDIT_ITEMS:
        raise me.ValueException(f"edit_tags.{key} takes at most {MAX_EDIT_ITEMS} entries")
    return ids


def _name_list(values):
    if values is None:
        return []
    if not isinstance(values, (list, tuple)):
        raise me.ValueException("edit_tags.add must be a list of tag names")
    if len(values) > MAX_EDIT_ITEMS:
        raise me.ValueException(f"edit_tags.add takes at most {MAX_EDIT_ITEMS} entries")
    names = []
    keys = set()
    for value in values:
        name, key = clean_name(value)
        if key not in keys:
            keys.add(key)
            names.append((name, key))
    return names


def edit(file, *, add=(), add_ids=(), keep=(), remove=(), source=USER,
         user=None, can_create=True, expected_group_id=None):
    """Change a file's tags; return the set of tag ids whose link changed.

    - `add`: tag names. An unknown name makes a new group tag, when
      `can_create` and the group has room.
    - `add_ids`, `keep`, `remove`: tag ids. `add_ids` must be tags of the
      file's group: an unknown id and another group's id get the same 400.
      `keep` and `remove` act only on a suggested or kept link of this file;
      any other id is ignored.
    - `source`: "user" for a person; anything else (`ai`, a short host word)
      is host code or the reader. A person's add makes a link kept, and
      brings back one that was removed; any other source's add makes it
      suggested and never brings back a removed one.
    - `expected_group_id`: the group a caller's permission was checked
      against. If the file is in another group by the time its row is
      locked, the whole edit is refused (409) and nothing is written. Host
      code passes nothing.

    Runs in one transaction with the file row locked, so two edits of one
    file run in turn and the per-file cap is exact. A person's request that
    would break a cap is refused whole; a non-person's adds are trimmed to
    fit.
    """
    from mojo.apps.account.models import User
    from mojo.apps.fileman.models import File, FileTag, FileTagLink

    if not isinstance(source, str) or not SOURCE_RE.match(source):
        raise me.ValueException("A tag source is a short lowercase word, such as user or ai")
    if user is not None and not isinstance(user, User):
        user = None
    person = source == USER

    remove = _id_list(remove, "remove")
    keep = _id_list(keep, "keep")
    add_ids = _id_list(add_ids, "add_ids")
    names = _name_list(add)
    _refuse_overlap(remove, keep, add_ids)

    if file.pk is None:
        raise me.ValueException("Save the file before tagging it")

    with transaction.atomic():
        locked = File.objects.select_for_update().only("id", "group_id").get(pk=file.pk)
        group_id = locked.group_id
        if group_id is None:
            raise me.ValueException("This file has no group, so it cannot be tagged")
        if expected_group_id is not None and group_id != expected_group_id:
            raise me.ValueException(
                "This file moved to another group while you were editing its tags. "
                "Reload it and try again.", code=409, status=409)

        # Links left behind by a move to another group never count again.
        FileTagLink.objects.filter(file_id=locked.pk).exclude(
            tag__group_id=group_id).delete()
        links = {link.tag_id: link for link in FileTagLink.objects.filter(file_id=locked.pk)}
        changed = set()

        for tag_id in remove:
            link = links.get(tag_id)
            if link is not None and link.state in LIVE:
                _set_state(link, REMOVED)
                changed.add(tag_id)

        for tag_id in keep:
            link = links.get(tag_id)
            if link is not None and link.state == SUGGESTED:
                _set_state(link, KEPT)
                changed.add(tag_id)

        # Tags to add, in request order: ids first, then names.
        wanted = []
        if add_ids:
            found = set(FileTag.objects.filter(
                group_id=group_id, pk__in=add_ids).values_list("pk", flat=True))
            if len(found) != len(add_ids):
                raise me.ValueException("Unknown tag")
            wanted.extend(add_ids)

        new_names = []
        if names:
            existing = dict(FileTag.objects.filter(
                group_id=group_id, key__in=[key for _, key in names])
                .values_list("key", "pk"))
            taken = set(remove) | set(keep)
            for name, key in names:
                tag_id = existing.get(key)
                if tag_id is None:
                    new_names.append((name, key))
                elif tag_id in taken:
                    raise me.ValueException(
                        f'Tag "{name}" (id {tag_id}) is named in more than one list')
                elif tag_id not in wanted:
                    wanted.append(tag_id)

        # What each add would do to the live count.
        live = sum(1 for link in links.values() if link.state in LIVE)
        room = MAX_PER_FILE - live
        plan = []  # (tag_id or None, name, key)
        for tag_id in wanted:
            link = links.get(tag_id)
            if link is None or (link.state == REMOVED and person):
                plan.append((tag_id, None, None))
            elif link.state == SUGGESTED and person:
                _set_state(link, KEPT)
                changed.add(tag_id)
        for name, key in new_names:
            plan.append((None, name, key))

        if len(plan) > room:
            if person:
                raise me.ValueException(f"A file can have at most {MAX_PER_FILE} tags")
            plan = plan[:max(room, 0)]

        creating = [item for item in plan if item[0] is None]
        if creating:
            creating = _room_for_new_tags(group_id, creating, person, can_create)
            # Insert new tags in key order: two edits making the same new
            # names in a different order would otherwise deadlock on the
            # (group, key) index.
            creating.sort(key=lambda item: item[2])
            plan = [item for item in plan if item[0] is not None] + creating

        for tag_id, name, key in plan:
            if tag_id is None:
                tag, _ = FileTag.objects.get_or_create(
                    group_id=group_id, key=key,
                    defaults={"name": name, "created_by": user})
                tag_id = tag.pk
            state = KEPT if person else SUGGESTED
            link = links.get(tag_id)
            if link is None:
                link, created = FileTagLink.objects.get_or_create(
                    file_id=locked.pk, tag_id=tag_id,
                    defaults={"state": state, "source": source, "added_by": user})
                links[tag_id] = link
                if not created and link.state in LIVE:
                    continue
                if not created:
                    _set_state(link, state, source, user)
            else:
                _set_state(link, state, source, user)
            changed.add(tag_id)

        if changed:
            _announce(locked.pk, group_id)

    return changed


def _refuse_overlap(*lists):
    seen = set()
    for ids in lists:
        for tag_id in ids:
            if tag_id in seen:
                raise me.ValueException(f"Tag {tag_id} is named in more than one list")
        seen.update(ids)


def _room_for_new_tags(group_id, creating, person, can_create):
    """The new names that may become group tags, or a refusal for a person."""
    from mojo.apps.fileman.models import FileTag

    if not can_create:
        if person:
            raise me.PermissionDeniedException(
                "You can add this group's existing tags, but not make new ones",
                event_type="edit_permission_denied")
        return []
    count = FileTag.objects.filter(group_id=group_id).count()
    if person:
        if count + len(creating) > MAX_PER_GROUP:
            raise me.ValueException(
                f"This group already has {count} tags; it can have at most {MAX_PER_GROUP}")
        return creating
    return creating[:max(SUGGEST_NEW_UNTIL - count, 0)]


def _set_state(link, state, source=None, user=None):
    """Move a link to `state`. A fresh add (`source` given) also records who
    added it; keeping or removing a tag leaves that record alone."""
    link.state = state
    fields = ["state", "modified"]
    if source is not None:
        link.source = source
        link.added_by = user
        fields += ["source", "added_by"]
    link.save(update_fields=fields)


# ---------------------------------------------------------------------------
# REST
# ---------------------------------------------------------------------------

def check_rest_edit(file, value, request):
    """Validate an `edit_tags` body and the caller's tag permission.

    Returns `(lists, can_create)`. The framework has already checked that
    the caller may save the file; this adds the group's tag permission: view
    to attach, keep or remove an existing tag, save to make a new name. Run
    before the file is written, and again by the action itself.
    """
    from mojo.apps.fileman.models import FileTag

    if not isinstance(value, dict):
        raise me.ValueException(
            'edit_tags must be an object, for example {"add": ["Invoice"], "remove": [9]}')
    unknown = sorted(str(key) for key in value if key not in EDIT_KEYS)
    if unknown:
        raise me.ValueException(f"edit_tags does not take: {', '.join(unknown)}")
    lists = {
        "add": _name_list(value.get("add")),
        "add_ids": _id_list(value.get("add_ids"), "add_ids"),
        "keep": _id_list(value.get("keep"), "keep"),
        "remove": _id_list(value.get("remove"), "remove"),
    }
    _refuse_overlap(lists["remove"], lists["keep"], lists["add_ids"])
    if file.group_id is None:
        raise me.ValueException("This file has no group, so it cannot be tagged")

    # _evaluate_permission re-binds request.group to the probe's group as a
    # side effect; give the caller's back, as on_rest_save does.
    caller_group = getattr(request, "group", None)
    try:
        probe = FileTag(group=file.group)
        if not FileTag.rest_check_permission(request, "VIEW_PERMS", instance=probe):
            raise me.PermissionDeniedException(
                "You do not have permission to change this file's tags",
                branch="fileman.tags.view", model_name="FileTag",
                event_type="edit_permission_denied")
        can_create = FileTag.rest_check_permission(request, "SAVE_PERMS", instance=probe)
    finally:
        request.group = caller_group
    return lists, can_create


def edit_from_rest(file, value, request):
    """`File.on_action_edit_tags`: a person's edit through the API."""
    from mojo.models.rest import _resolve_stamp_actor

    lists, can_create = check_rest_edit(file, value, request)
    return edit(
        file,
        add=[name for name, _ in lists["add"]],
        add_ids=lists["add_ids"],
        keep=lists["keep"],
        remove=lists["remove"],
        source=USER,
        user=_resolve_stamp_actor(request),
        expected_group_id=file.group_id,
        can_create=can_create)
