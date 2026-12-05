"""Tags on files: the one write path.

Every write of a FileTagLink row, and of FileTag.key, goes through this
module. REST (`File.on_action_edit_tags`) and host code call `edit()`.

A link is `suggested`, `kept` or `removed`. A person adding a tag makes it
kept; host code or the reader makes it suggested. `removed` stays as a row so
a tag a person took off is not suggested again by anyone but a person.
"""
import re
import unicodedata

from django.db import IntegrityError, transaction
from django.db.models import Prefetch

from mojo import errors as me

# Constants, not settings: a name limit above 64 would overflow the column.
MAX_NAME = 64
# casefold() turns one character into at most three ("ﬃ" -> "ffi"), so the
# key column holds three times the name.
MAX_KEY = MAX_NAME * 3
MAX_PER_FILE = 32
MAX_PER_GROUP = 1000
# Non-person sources stop making new tags here, so people keep room.
SUGGEST_NEW_UNTIL = 800
LIVE = ("suggested", "kept")

USER = "user"
SOURCE_RE = re.compile(r"^[a-z0-9_]{1,16}$")

NO_GROUP_MESSAGE = "This file has no group, so it cannot be tagged"
UNKNOWN_TAG_MESSAGE = "Unknown tag"
EDIT_KEYS = ("add", "add_ids", "keep", "remove")


def clean_name(value):
    """Return (name, key) for a typed tag name, or raise a 400."""
    if not isinstance(value, str):
        raise me.ValueException("A tag name must be text")
    name = value.strip()
    if "," in name or any(unicodedata.category(c) == "Cc" for c in name):
        raise me.ValueException("A tag name cannot contain a comma, a new line or a control character")
    name = re.sub(r"\s+", " ", name)
    if not name:
        raise me.ValueException("A tag name cannot be empty")
    if len(name) > MAX_NAME:
        raise me.ValueException(f"A tag name can be at most {MAX_NAME} characters")
    key = name.casefold()
    if len(key) > MAX_KEY:
        raise me.ValueException(f"A tag name can be at most {MAX_NAME} characters")
    return name, key


def check_group_room(group_id, limit=MAX_PER_GROUP):
    from mojo.apps.fileman.models import FileTag
    if FileTag.objects.filter(group_id=group_id).count() >= limit:
        raise me.ValueException(f"This group already has {limit} tags, the most it can have")


def refuse_duplicate(tag):
    """Raise a 400 naming the existing tag when another tag of the group has this key."""
    from mojo.apps.fileman.models import FileTag
    existing = (FileTag.objects.filter(group_id=tag.group_id, key=tag.key)
                .exclude(pk=tag.pk).first())
    if existing is not None:
        raise me.ValueException(
            f'A tag named "{existing.name}" already exists in this group (id {existing.pk})')


def _check_source(source):
    if source in (USER, "ai") or (isinstance(source, str) and SOURCE_RE.match(source)):
        return source
    raise me.ValueException("A tag source must be 'user', 'ai' or a short lowercase word")


def _get_or_create_tag(group_id, name, key, user):
    from mojo.apps.fileman.models import FileTag
    try:
        with transaction.atomic():
            tag, _ = FileTag.objects.get_or_create(
                group_id=group_id, key=key, defaults={"name": name, "created_by": user})
    except IntegrityError:
        # Another writer made the same tag between our read and insert.
        tag = FileTag.objects.get(group_id=group_id, key=key)
    return tag


def edit(file, *, add=(), add_ids=(), keep=(), remove=(), source=USER, user=None, can_create=True,
         expected_group_id=None):
    """Change the tags on one file. Returns the set of tag ids that changed.

    Order is fixed: remove, keep, add_ids, add (names). `remove` and `keep`
    act only on a live link of this file. A person's request is all or
    nothing; a non-person's adds are trimmed to fit the per-file cap and skip
    new names past SUGGEST_NEW_UNTIL.

    `expected_group_id` is the group a caller's permission was checked in. When
    the locked file row is in another group by then, the edit is refused, so
    a permission in one group never writes tags in another.
    """
    from mojo.apps.fileman.models import File, FileTag, FileTagLink
    source = _check_source(source)
    is_person = source == USER
    if file.group_id is None:
        raise me.ValueException(NO_GROUP_MESSAGE)

    id_lists = [set(remove), set(keep), set(add_ids)]
    seen = set()
    for ids in id_lists:
        if seen & ids:
            raise me.ValueException("A tag id can appear in only one of add_ids, keep and remove")
        seen |= ids

    changed = set()
    with transaction.atomic():
        # Lock the file row so two edits of one file run in turn and the cap is exact.
        locked = File.objects.select_for_update().only("id", "group_id").get(pk=file.pk)
        group_id = locked.group_id
        if group_id is None:
            raise me.ValueException(NO_GROUP_MESSAGE)
        if expected_group_id is not None and group_id != expected_group_id:
            raise me.ValueException("This file moved to another group while you were editing its tags. Reload it and try again.", 409, 409)
        # Links left by a group move point at another group's tags.
        FileTagLink.objects.filter(file_id=locked.pk).exclude(tag__group_id=group_id).delete()
        links = {link.tag_id: link for link in FileTagLink.objects.filter(file_id=locked.pk)}
        live_count = sum(1 for link in links.values() if link.state in LIVE)

        for tag_id in id_lists[0]:
            link = links.get(tag_id)
            if link is not None and link.state in LIVE:
                link.state = FileTagLink.REMOVED
                link.save(update_fields=["state", "modified"])
                live_count -= 1
                changed.add(tag_id)

        for tag_id in id_lists[1]:
            link = links.get(tag_id)
            if link is not None and link.state == FileTagLink.SUGGESTED:
                link.state = FileTagLink.KEPT
                link.save(update_fields=["state", "modified"])
                changed.add(tag_id)

        targets = []
        if add_ids:
            wanted = list(dict.fromkeys(add_ids))
            found = {t.pk: t for t in FileTag.objects.filter(pk__in=wanted, group_id=group_id)}
            if len(found) != len(wanted):
                # A missing id and another group's id get the same answer.
                raise me.ValueException(UNKNOWN_TAG_MESSAGE)
            targets.extend(found[pk] for pk in wanted)

        if add:
            cleaned = {}
            for value in add:
                name, key = clean_name(value)
                cleaned.setdefault(key, name)
            existing = {t.key: t for t in FileTag.objects.filter(group_id=group_id, key__in=list(cleaned))}
            group_count = None
            for key, name in cleaned.items():
                tag = existing.get(key)
                if tag is None:
                    if not can_create:
                        if is_person:
                            raise me.PermissionDeniedException(
                                "Making a new tag needs permission to save tags", 403, 403)
                        continue
                    if group_count is None:
                        group_count = FileTag.objects.filter(group_id=group_id).count()
                    limit = MAX_PER_GROUP if is_person else SUGGEST_NEW_UNTIL
                    if group_count >= limit:
                        if is_person:
                            raise me.ValueException(
                                f"This group already has {MAX_PER_GROUP} tags, the most it can have")
                        continue
                    tag = _get_or_create_tag(group_id, name, key, user)
                    group_count += 1
                if tag.pk in id_lists[0] or tag.pk in id_lists[1]:
                    raise me.ValueException("A tag can appear in only one of add, keep and remove")
                targets.append(tag)

        for tag in targets:
            link = links.get(tag.pk)
            if link is None:
                if not is_person and live_count >= MAX_PER_FILE:
                    continue
                state = FileTagLink.KEPT if is_person else FileTagLink.SUGGESTED
                link, made = FileTagLink.objects.get_or_create(
                    file_id=locked.pk, tag=tag,
                    defaults={"state": state, "source": source, "added_by": user})
                links[tag.pk] = link
                if made:
                    live_count += 1
                    changed.add(tag.pk)
            elif link.state == FileTagLink.REMOVED:
                if is_person:
                    link.state = FileTagLink.KEPT
                    link.source = source
                    link.added_by = user
                    link.save(update_fields=["state", "source", "added_by", "modified"])
                    live_count += 1
                    changed.add(tag.pk)
            elif link.state == FileTagLink.SUGGESTED and is_person:
                link.state = FileTagLink.KEPT
                link.save(update_fields=["state", "modified"])
                changed.add(tag.pk)

        if live_count > MAX_PER_FILE:
            raise me.ValueException(f"A file can carry at most {MAX_PER_FILE} tags")
    return changed


def live_links(file):
    """The file's suggested and kept links, tag loaded, in one query."""
    from mojo.apps.fileman.models import FileTagLink
    if file.pk is None or file.group_id is None:
        return []
    return list(FileTagLink.objects.filter(
        file_id=file.pk, state__in=LIVE, tag__group_id=file.group_id)
        .select_related("tag").order_by("tag__key"))


def live_prefetch():
    """Prefetch for a page of files. `to_attr` keeps `file.tag_links.all()`
    unfiltered for the write path in the same request."""
    from mojo.apps.fileman.models import FileTagLink
    return Prefetch(
        "tag_links",
        queryset=FileTagLink.objects.filter(state__in=LIVE).select_related("tag").order_by("tag__key"),
        to_attr="_live_tag_links")


def drop_for_group_change(file):
    from mojo.apps.fileman.models import FileTagLink
    FileTagLink.objects.filter(file_id=file.pk).delete()


def _parse_rest_value(value):
    if not isinstance(value, dict) or not value:
        raise me.ValueException("edit_tags must be an object with add, add_ids, keep or remove")
    unknown = set(value) - set(EDIT_KEYS)
    if unknown:
        raise me.ValueException(f"edit_tags does not take: {', '.join(sorted(unknown))}")
    parsed = {}
    for key in EDIT_KEYS:
        items = value.get(key, [])
        if not isinstance(items, list):
            raise me.ValueException(f"edit_tags.{key} must be a list")
        for item in items:
            if key == "add":
                if not isinstance(item, str):
                    raise me.ValueException("edit_tags.add takes tag names only")
            elif isinstance(item, bool) or not isinstance(item, int):
                raise me.ValueException(f"edit_tags.{key} takes tag ids only")
        parsed[key] = items
    return parsed


def edit_from_rest(file, value, request):
    """The `edit_tags` action. The framework has already checked the caller
    may save the file; editing tags also needs the group's tag permission:
    view to attach, keep or remove, save to make a new name."""
    from mojo.apps.fileman.models import FileTag
    from mojo.models.rest import _resolve_stamp_actor
    parsed = _parse_rest_value(value)
    group_id = file.group_id
    if group_id is None:
        raise me.ValueException(NO_GROUP_MESSAGE)
    probe = FileTag(group_id=group_id)
    # _evaluate_permission re-binds request.group as a side effect; restore it.
    caller_group = getattr(request, "group", None)
    try:
        if not FileTag.rest_check_permission(request, "VIEW_PERMS", instance=probe):
            raise me.PermissionDeniedException("Changing tags needs the group's tag permission", 403, 403)
        can_create = FileTag.rest_check_permission(request, "SAVE_PERMS", instance=probe)
    finally:
        request.group = caller_group
    return edit(file, add=parsed["add"], add_ids=parsed["add_ids"], keep=parsed["keep"],
                remove=parsed["remove"], source=USER, user=_resolve_stamp_actor(request),
                can_create=can_create, expected_group_id=group_id)
