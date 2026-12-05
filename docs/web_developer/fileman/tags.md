# File Tags — REST API Reference

A group has its own set of tags, and a file can carry up to 32 of them. Each tag
on a file says who added it and whether a person has kept it. Files can be
listed by tag and found by a tag's name.

Tags belong to the whole group. Renaming a tag renames it on every file in the
group at once; deleting one takes it off every file.

## Endpoints

| Method | Path | Description |
|---|---|---|
| GET | `/api/fileman/tag` | List a group's tags, with how many files use each |
| POST | `/api/fileman/tag` | Make a tag |
| GET | `/api/fileman/tag/<id>` | Get a tag |
| POST/PUT | `/api/fileman/tag/<id>` | Rename a tag |
| DELETE | `/api/fileman/tag/<id>` | Delete a tag (it comes off every file) |
| POST | `/api/fileman/file/<id>` with `edit_tags` | Change one file's tags — see [Tag a file](#tag-a-file) |

## Permissions

| To | Needs, in the tag's group |
|---|---|
| List and read tags | `view_fileman`, `manage_files` or `files` |
| Make, rename or delete a tag | `manage_files` or `files` |
| Attach, keep or remove an existing tag on a file | the right to save the file **and** `view_fileman`, `manage_files` or `files` |
| Put a new name on a file (which makes the tag) | the right to save the file **and** `manage_files` or `files` |

Someone who can only save a file because they uploaded it (the file's owner,
with none of the permissions above) sees the tags on their file but cannot
change them: `403`.

A tag is never visible, listable or attachable outside its group.

## The tag object

```json
{"id": 12, "name": "Invoice", "file_count": 3}
```

| Graph | Fields |
|---|---|
| `basic` | `id`, `name` |
| `default`, `list` | `id`, `name`, `created`, `modified`, `file_count` |

`file_count` counts the group's files carrying the tag as suggested or kept.
The list computes it for the whole page in its one query. With no `sort`, the
list comes back by name, case ignored.

## Tag names

A name is cleaned before it is stored: it is put in Unicode NFC form (so an
accented letter typed as one character or as a letter plus an accent is the
same), the ends are trimmed and inner spacing (a tab included) becomes one
space. A name is refused (`400`) when it is empty,
longer than 64 characters, or contains a comma, a line break or a control
character.

Two names that differ only by case or spacing are the same tag: `Invoice`,
`invoice` and `  INVOICE ` are one tag in a group. The tag keeps the name as
first typed. A group can have at most 1000 tags.

## Make, rename, delete

```
POST /api/fileman/tag
{"group": 7, "name": "Invoice"}
```

`group` is required. Making a name the group already has is a `400` that names
the existing tag and gives its id:

```json
{"status": false, "error": "This group already has the tag \"Invoice\" (id 12)", "code": 400}
```

Rename by saving `name`. Changing only the case (`invoice` → `INVOICE`) is
allowed; renaming onto another tag's name is the same `400`. A tag's `group`
cannot be changed.

```
POST /api/fileman/tag/12
{"name": "Invoices"}

DELETE /api/fileman/tag/12
```

## Tags on a file

The file payload (graphs `default`, `list`, `detailed`) carries the tags that
are suggested or kept, ordered by name:

```json
{
  "id": 123,
  "filename": "march.pdf",
  "tags": [
    {"id": 12, "name": "Invoice", "state": "kept"},
    {"id": 31, "name": "Q1", "state": "suggested"}
  ]
}
```

| `state` | Meaning |
|---|---|
| `kept` | A person added the tag, or kept a suggestion. |
| `suggested` | Host code or the reader added it; no person has kept it yet. |

A removed tag is not in the payload. Both states count for filters and search
from the moment the tag is added.

## Tag a file

Send `edit_tags` in a save of the file:

```
POST /api/fileman/file/123
{
  "edit_tags": {
    "add": ["Invoice", "2024"],
    "add_ids": [31],
    "keep": [44],
    "remove": [9]
  }
}
```

| Key | Takes | Does |
|---|---|---|
| `add` | tag names (strings) | Attaches the group's tag of that name, or makes it when the group has none. |
| `add_ids` | tag ids (integers) | Attaches an existing tag of the file's group. |
| `keep` | tag ids | Marks a suggested tag on this file as kept. |
| `remove` | tag ids | Takes the tag off this file. |

All four are optional; send only what you need. Names and ids are separate
lists because a tag may be called `2024`. The id lists take JSON integers only:
`"31"`, `true` and `31.0` are refused. A list takes at most 64 entries.

The response is the file, with its new `tags`.

What happens:

- **Adding** a tag makes it `kept`. Adding a tag that is suggested makes it
  `kept`. Adding a tag you removed earlier brings it back as `kept`.
- **Keeping** a suggested tag makes it `kept`. Keeping or removing an id this
  file does not carry is ignored.
- **Removing** a tag takes it off the file and leaves a mark: host code and the
  reader cannot put it back. Only a person adding it again does.

Refusals (`400` unless noted; nothing about the tags is changed):

| Case | Error |
|---|---|
| The file has no group | `This file has no group, so it cannot be tagged` |
| The save creates the file | `Tag a file in a later save: edit_tags needs a file that already exists` (nothing is created) |
| The file moved to another group while you edited | `409` `This file moved to another group while you were editing its tags. Reload it and try again.` |
| An id in `add_ids` is unknown, or is another group's tag | `Unknown tag` (the same for both) |
| An id, or the tag a name in `add` resolves to, appears in more than one list | `Tag 9 is named in more than one list` |
| The file would carry more than 32 tags | `A file can have at most 32 tags` |
| New names would take the group past 1000 tags | `This group already has <n> tags; it can have at most 1000` |
| A new name, and you lack `manage_files` / `files` | `403` `You can add this group's existing tags, but not make new ones` |
| You lack the group's tag permission | `403` `You do not have permission to change this file's tags` |
| `edit_tags` is not an object, has another key, or a list holds the wrong type | for example `edit_tags does not take: tags`, `edit_tags.remove must be a list of tag ids` |

The body's shape, your tag permission and "no group" are checked before
anything is saved, unless the same save moves the file to another group (see
[Moving a file to another group](#moving-a-file-to-another-group)): then they
are checked after the move, against the new group. An unknown id, a new name you may not make (`403`) and the
32-tag limit are found only after the file's other fields are saved: when the
same save also changes other fields, those are saved and the tags are not.
Send `edit_tags` on its own when that matters.

Send `edit_tags` and `share` in separate saves. In one body, whichever comes
last decides the response, so the share link can be missing from it (the link
is still made).

## List files by tag

```
GET /api/fileman/file?tags=12,31        # files with every one of these tags
GET /api/fileman/file?tags__in=12,31    # files with any of them
```

- Up to 10 tag ids: `?tags=12,31`, a repeated key (`?tags=12&tags=31`), or a
  JSON list of integers.
- A file is listed once, however many of the tags it carries.
- `_mode=count` and `_stats` give the same answer as the list.
- Sending both `tags` and `tags__in` is a `400`. An empty `?tags=` is no filter.
- A tag of another group never matches.

## Find files by tag name

`search=` on the file list also matches a tag's name, as it matches the
filename:

```
GET /api/fileman/file?search=invoice            # filename or a tag contains "invoice"
GET /api/fileman/file?search=invoice march      # both words, each in the filename or a tag
GET /api/fileman/file?search=invoice -draft     # "draft" in neither the filename nor a tag
```

## Moving a file to another group

Saving a new group on a file, as `group` or `group_id`, drops all its tags,
because tags belong to a group. A save may move the file and send `edit_tags`
together: the tag edit then applies in the new group and needs your tag
permission there. It is checked only after the file is saved, so if it is
refused, the file has still moved and its other fields are saved. Send the
move and `edit_tags` in separate saves when that matters.

Only a value that really changes the group counts as a move: another group's
id (a number, or a string of digits) that exists and that you can see, or
`null`, `""` or `0` to clear it. The current group's id written another way
(`"05"`, `5.0`), an object, or a group you cannot see does not move the file,
so the tag checks run before anything is saved.

## `metadata.tags` is not this

A file's `metadata` can hold any JSON, including a key called `tags`. That
stays plain data: nothing filters or searches by it, and it is not related to
the tags on this page.
