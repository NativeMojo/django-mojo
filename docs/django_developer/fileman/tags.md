# File Tags — Django Developer Reference

A group has its own set of tags, and a file carries tags of its own group.
Each tag on a file records who added it and whether a person has kept it.

## Models

| Model | Table | Purpose |
|---|---|---|
| `FileTag` | `fileman_filetag` | One tag of one group: `name` (as typed, cleaned, up to 64 characters), `key` (`name.casefold()`, up to 192 characters because casefolding can triple a character, unique per group), `created_by` |
| `FileTagLink` | `fileman_filetaglink` | One tag on one file: `state`, `source`, `added_by`. Unique per `(file, tag)` |

`fileman_file` has no tag column. A rename is one row write on `FileTag`, and
every file follows. Deleting a tag removes its links (CASCADE).

### Link state and source

| State | Meaning |
|---|---|
| `suggested` | Added by host code or the reader. Counts for filters and search. |
| `kept` | Added or kept by a person. |
| `removed` | A person took it off. Only a person can bring it back. |

`source` is `user`, `ai`, or a short host word matching `^[a-z0-9_]{1,16}$`.

| Existing link | A person adds | Host code or `ai` adds |
|---|---|---|
| none | `kept` | `suggested` |
| `suggested` | `kept` | unchanged |
| `kept` | unchanged | unchanged |
| `removed` | `kept` | ignored |

## The one write path: `mojo.apps.fileman.services.tags`

Nothing else writes `FileTagLink` rows or `FileTag.key`.

```python
from mojo.apps.fileman.services import tags

# A host app suggesting tags after its own processing:
tags.edit(file, add=["Invoice", "2024"], source="ingest")

# Acting for a person:
changed_ids = tags.edit(file, add_ids=[12], keep=[7], remove=[9], user=request.user)
```

`edit(file, *, add=(), add_ids=(), keep=(), remove=(), source="user", user=None, can_create=True, expected_group_id=None)`
returns the set of tag ids it changed. It runs in one transaction and locks
the file row, so two edits of one file run in turn.

- The order is fixed: `remove`, `keep`, `add_ids`, `add`. An id in more than one list is a 400.
- `remove` and `keep` act only on a live link of this file; any other id is ignored.
- `add_ids` must be tags of the file's group. A missing id and another group's id raise the same 400 `Unknown tag`.
- `add` takes names. An unknown name makes a new group tag when `can_create` is true.
- A file with no group raises a 400: `This file has no group, so it cannot be tagged`.
- `expected_group_id` is the group the caller's permission was checked in. If the locked file row is in another group by then, the edit is refused with a 409. `edit_from_rest` always passes it.

Limits are module constants, not settings:

| Constant | Value | When it is reached |
|---|---|---|
| `MAX_NAME` | 64 | The name is refused. Commas, new lines and control characters are refused too. |
| `MAX_PER_FILE` | 32 | A person's edit is refused whole. Host adds are trimmed to fit. |
| `MAX_PER_GROUP` | 1000 | A person's new name is refused. |
| `SUGGEST_NEW_UNTIL` | 800 | Host code and `ai` stop making new names here, so people keep room. |

Other helpers: `clean_name(value) -> (name, key)`, `live_links(file)`,
`live_prefetch()` (a `Prefetch` with `to_attr="_live_tag_links"`),
`drop_for_group_change(file)`.

## On `File`

- **Payload**: the `default`, `detailed` and `list` graphs carry
  `tags: [{id, name, state}]` (suggested and kept only), through the property
  `tag_list`. The list prefetches tags in one query per page. There is no
  attribute named `tags` on `File`: it would turn `?tags=` into a model filter.
- **`edit_tags` action**: `POST_SAVE_ACTIONS` includes `edit_tags`, handled by
  `File.on_action_edit_tags`, which calls `tags.edit_from_rest`. The caller
  must be allowed to save the file. They also need `FileTag`'s `VIEW_PERMS` in
  the file's group to attach, keep or remove a tag, and `FileTag`'s
  `SAVE_PERMS` to make a new name. File ownership alone is not enough.
- **Filters**: `?tags=3,5` (every tag) and `?tags__in=3,5` (any tag), handled
  in `File.build_rest_filters`, so `_mode=count` and `_stats` agree with the
  list. Integers only, at most 10 ids, and not both keys at once.
- **Search**: `File.on_rest_search_term` adds one `Exists` per word over the
  file's live tag keys. See the search hook in
  [core/mojo_model.md](../core/mojo_model.md).
- **Group move**: when a REST save changes `File.group`, `on_rest_saved` drops
  all of the file's links. Every read also matches the tag's group to the
  file's group.

## `FileTag` REST

`/api/fileman/tag[/<pk>]`. `VIEW_PERMS = ["view_fileman", "manage_files", "files"]`,
`SAVE_PERMS = DELETE_PERMS = ["manage_files", "files"]`, `GROUP_FIELD = "group"`.
`group`, `key` and `created_by` are not saveable. The `default` and `list`
graphs carry `file_count`: the number of files with the tag suggested or
kept, annotated on the list query (`FileTag.with_file_counts`).

A create or rename onto a name the group already has, ignoring case and
spacing, is a 400 that names the existing tag and its id.

## `metadata.tags`

The free-form `File.metadata` JSON is unchanged. A `tags` key inside it is
plain data: it is not filtered, searched, or turned into real tags.
