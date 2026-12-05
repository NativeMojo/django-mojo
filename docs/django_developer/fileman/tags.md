# File Tags — Django Developer Reference

A group owns a set of tags; a file carries up to 32 of its group's tags. Each
tag on a file records its source (a person, the host app, or the reader) and a
state (`suggested`, `kept`, `removed`). Files can be filtered by tag ids and
found by a tag's name through `?search=`.

REST surface: [web_developer/fileman/tags.md](../../web_developer/fileman/tags.md).

## Models

`FileTag` lives in `mojo/apps/fileman/models/tag.py` and `FileTagLink` in
`models/tag_link.py`, both exported from `mojo.apps.fileman.models` (migration
`fileman/0019_filetag_filetaglink`). The `fileman_file` table is not altered,
and nothing derived is stored on the file row.

### `FileTag`

| Field | Notes |
|---|---|
| `group` | FK `account.Group`, `CASCADE`, `related_name="file_tags"`. Required. |
| `name` | `CharField(64)`: the name as first typed, cleaned. |
| `key` | `CharField(192)`: `name.casefold()`. 192 = 3 × 64: casefolding turns one character into at most three (`ﬃ` → `ffi`). `services.tags.MAX_KEY` is the same bound. |
| `created_by` | FK `account.User`, `SET_NULL`. Stamped on REST create. |

`UniqueConstraint(group, key)`, named `fileman_filetag_group_key`: two names
that differ only by case or spacing are one tag.

`RestMeta`: `VIEW_PERMS = ["view_fileman", "manage_files", "files"]`,
`SAVE_PERMS` and `DELETE_PERMS = ["manage_files", "files"]`,
`GROUP_FIELD = "group"`, `NO_SAVE_FIELDS = ["group", "key", "created_by"]`.
Graphs `basic` (id, name) and `default` / `list` (adds created, modified and
the extra `file_count`). With no `?sort=`, `on_rest_list_sort` orders by `key`
(the framework does not read `DEFAULT_SORT`).

- `set_name(value)` is the REST setter: it runs `tags.clean_name` and sets
  `name` and `key` together.
- `on_rest_pre_save` requires a group on create, keeps the group under 1000
  tags, and refuses a second `(group, key)` with a 400 that names the existing
  tag and its id. The unique constraint is the backstop for two writers racing
  past that check: `atomic_save` saves inside a savepoint and turns its
  `IntegrityError` into the same 400, also when the caller already holds an
  open transaction.
- `on_rest_list_response` annotates `n_files` (live links whose file is in
  the tag's group) on the page query, so `get_file_count()` costs nothing per
  row. It is annotated
  there, not in `on_rest_list_filter`, so `_mode=count` and the other
  aggregation modes never see the `GROUP BY`. Outside a list,
  `get_file_count()` runs one count query.
- Renaming is one row write; every file follows. Deleting cascades to the
  links.

### `FileTagLink`

| Field | Notes |
|---|---|
| `file` | FK `fileman.File`, `CASCADE`, `related_name="tag_links"`. |
| `tag` | FK `FileTag`, `CASCADE`, `related_name="links"`. |
| `state` | `suggested`, `kept` or `removed`. Checked by the service; no `choices`. |
| `source` | `user`, `ai`, or a short host word matching `^[a-z0-9_]{1,16}$`. No `choices`, so a host word needs no migration. |
| `added_by` | FK `account.User`, `SET_NULL`. Who added it, when a person did. |

`UniqueConstraint(file, tag)` (`fileman_filetaglink_file_tag`) and an index on
`(tag, state)`.

No REST route. `RestMeta` has `DENY_AI = True` and **no `VIEW_PERMS` on
purpose**: a list filter or search that walks into the table
(`?tag_links__...`) fails closed for every caller, a superuser included:
`rest_viewer_can_list_all` finds no permission to grant (see the related-walk
rule in [mojo_model.md](../core/mojo_model.md)). Use `?tags=` / `?tags__in=`
instead.

A `removed` link stays as a row. It is what stops the reader or host code
putting back a tag a person took off.

## The service: `mojo.apps.fileman.services.tags`

**The one write path.** Only this module writes `FileTag.key` (through
`set_name`) or any `FileTagLink` row. REST goes through it, and host code
must too: never create, update or delete `FileTagLink` rows yourself.

```python
from mojo.apps.fileman.services import tags

# Host code: suggest tags. Unknown names become group tags while the group
# has room; a tag a person removed is not put back.
tags.edit(file, add=["Invoice", "2024"], source="billing")

# A person, from your own view or job.
tags.edit(file, add_ids=[12], keep=[31], remove=[9], source="user", user=request.user)
```

`edit(file, *, add=(), add_ids=(), keep=(), remove=(), source="user", user=None, can_create=True, expected_group_id=None)`
returns the set of tag ids whose link changed.

| Argument | Takes |
|---|---|
| `add` | tag names. Each is cleaned and matched by key in the file's group; an unmatched name makes a new tag when `can_create` and the group has room. |
| `add_ids` | ids of tags in the file's group. An unknown id and another group's id raise the same `400 "Unknown tag"`. |
| `keep`, `remove` | ids. They act only on a suggested or kept link of this file; any other id is ignored. |
| `source` | `"user"` for a person; anything else matching `^[a-z0-9_]{1,16}$` (`"ai"`, a host word) is not a person. |
| `user` | stamped as `added_by` on a fresh add. |
| `can_create` | `False` stops new names: a person gets a `403`, any other source skips them. |
| `expected_group_id` | the group a caller's permission was checked against. If the locked file is in another group, the whole edit is refused with a `409` and nothing is written. `edit_from_rest` passes the file's group; host code passes nothing. |

It runs in one `transaction.atomic()` with the file row locked
(`select_for_update`), so two edits of one file run in turn and the per-file
cap is exact. It first deletes any link of the file to another group's tag
(left by a group move made outside REST). A file with no group is a `400`. An
id in more than one list, or a name in `add` whose tag is also in `keep` or
`remove`, is a `400`. Each list takes at most 64 entries. New tags are
inserted in key order, so two edits making the same new names in a different
order cannot deadlock on the `(group, key)` index.

### State rules

Applied in order: `remove`, `keep`, `add_ids`, `add`.

| Link now | A person adds | Another source adds | `keep` | `remove` |
|---|---|---|---|---|
| none | `kept` | `suggested` | ignored | ignored |
| `suggested` | `kept` | unchanged | `kept` | `removed` |
| `kept` | unchanged | unchanged | unchanged | `removed` |
| `removed` | `kept` | **ignored** | ignored | ignored |

A new link, or a person bringing back a removed one, records `source` and
`added_by`. Keeping a suggestion (by `keep` or by a person adding it) and
removing a tag leave them, so a kept suggestion still says who suggested it.

### Limits

Constants, not settings: a larger value would overflow a column or the room
the reader leaves for people.

| Constant | Value | Rule |
|---|---|---|
| `MAX_NAME` | 64 | Longest name. |
| `MAX_PER_FILE` | 32 | Live (suggested or kept) tags on one file. A person's edit over it is refused whole; another source's adds are trimmed to fit. |
| `MAX_PER_GROUP` | 1000 | Tags in one group. A person is refused at the cap. |
| `SUGGEST_NEW_UNTIL` | 800 | A non-person source stops making new tags here, so people keep room. |
| `MAX_FILTER_IDS` | 10 | Ids in one `?tags=` / `?tags__in=`. |

### Names

`clean_name(value) -> (name, key)`: a `str` only; Unicode NFC; ends stripped; a
comma, a line break or any control character other than a tab refused; inner whitespace (a
tab included) collapsed to one space; at most 64 characters. `key =
name.casefold()`.

### Reading

- `live_links(file)`: the file's suggested and kept links, one query,
  `select_related("tag")`, ordered by `tag__key`, the file's group only.
- `live_prefetch()`: the same as a `Prefetch(..., to_attr="_live_tag_links")`.
  `to_attr` keeps `file.tag_links.all()` unfiltered, so the write path never
  sees a list with the removed links hidden.
- `with_live_prefetch(queryset)`: adds `live_prefetch()` unless the queryset
  already has it (a second `Prefetch` to the same `to_attr` raises).
- `search_key(term)`: a search word in key form (NFC, casefolded).
- `drop_for_group_change(file)`: deletes every link of the file.

## On `File`

| Piece | Behaviour |
|---|---|
| `tag_list` property | `[{"id", "name", "state"}]`, from the prefetch when the list made one, else one query. A link to another group's tag is skipped. |
| Graphs `default`, `list`, `detailed` | extra `("tag_list", "tags")`. The alias matters: a class attribute named `tags` would make the generic filter build `filter(tags=...)` and fail. |
| `POST_SAVE_ACTIONS` | gains `"edit_tags"` → `on_action_edit_tags`, which calls `tags.edit_from_rest` and returns `None` so the normal file response is sent. |
| `on_rest_save` | refuses `edit_tags` on a new file (the file would be written before the edit could fail). On an existing file, validates the body and the caller's tag permission before the file is written, unless the same body moves the file to another group: then only the action checks, against the new group. `_rest_body_moves_group` decides what is a move by resolving `group` and `group_id` the way the framework's `on_rest_save_related_field` does, in body order: None, a blank string, `0` or `"0"` clear the group; an int or a string `int()` accepts names a group, taken only if it exists and the caller may view it; a dict, a float, a list or a string `int()` refuses never re-parents. So the current id written another way (`"05"`, `5.0`), `{}` or a group the caller cannot see is not a move, and is checked before anything is written. An unknown id, a new name without save permission and the 32-tag limit are only found by the action, after the file's other fields are saved. |
| `on_rest_saved` | a REST save that changes the group (sent as `group` or `group_id`) calls `drop_for_group_change`. |
| `build_rest_filters` | `?tags=` (every tag) and `?tags__in=` (any) become a `pk__in` subquery (`id__in` when `pk__in` is taken). A repeated key (`?tags=1&tags=2`) is read in full through `getlist`, as `?tags=1,2` is. The list, `_mode=count` and `_stats` share this method, so they agree. `?tag_list=` is dropped: it is the payload property, not a column. |
| `on_rest_list_response` | for the JSON format and a graph that shows `tags`, adds `live_prefetch()`: one query per page. |
| `queryset_to_dict` | the same prefetch for the assistant's query and export tools, which serialize here. |
| `on_rest_search_term` | `Exists` over live links in the file's group whose `key` contains the word, OR'd with an `Exists` over the file's summary (see [describing.md](describing.md)). |

`edit` and `drop_for_group_change` send `signals.file_described` with `changed={"tags"}` after commit when a link changed; a tag rename or delete sends `signals.file_tag_changed`. See [describing.md](describing.md#signals-mojoappsfilemansignals).

### Permission on `edit_tags`

The framework has already checked that the caller may save the file. That
includes the file's owner (the uploader). `edit_from_rest` adds the group's
tag permission, checked on a `FileTag(group=file.group)` probe:

- `FileTag.rest_check_permission(request, "VIEW_PERMS", instance=probe)` for
  any edit (attach, keep, remove). Without it: `403`, branch
  `fileman.tags.view`.
- `"SAVE_PERMS"` decides `can_create`: without it a new name in `add` is a
  `403`.

So an owner-only caller sees the tags on their file but cannot change them,
create group tags, use up the group cap, or probe tag ids.
`_evaluate_permission` re-binds `request.group` as a side effect, so the
check restores the caller's group afterwards.

## Query cost

| Request | Extra queries |
|---|---|
| A file list page (graph showing `tags`) | +1, by `file_id IN (page ids)` |
| A file detail or save response | +1 |
| The tag list | 0 per row: `file_count` comes from the page query |
| The assistant's file query or export | +1 per batch |
| `?search=` with no tags in the project | an `EXISTS` per word that finds nothing |

## Known limits

- **The assistant edits tags as the person.** Its save tool calls
  `File.on_rest_save` with a request for the signed-in person, so an
  `edit_tags` it sends is recorded with source `user` and can bring back a
  removed tag. Whether the assistant should write as `ai` belongs with the
  reader (#12677), which owns that source.
- **The tag route answers 404 for an unknown id and 403 for another group's
  tag,** like every MojoModel route. The identical refusal holds on
  `edit_tags`, where a tag id is attached.
- **The 1000-tag group cap is counted without a lock,** so simultaneous
  creates near the cap can pass it by a few.
- **`share` and `edit_tags` in one body:** the framework keeps the last
  action's return value, so the share link can be missing from the response.

## What an existing project sees after upgrading

- Two new empty tables. `fileman_file` is untouched: no lock, no rewrite.
- The file payload gains `tags: []`.
- `?tags=` and `?tags__in=` on the file list now filter (before they were
  ignored). The POST key `edit_tags` now acts.
- `search=` results are the same until a tag exists.
- Uploads, renditions and shares: no change, no new job, no setting read.
- `metadata.tags` stays plain data: nothing reads it, nothing imports it.
