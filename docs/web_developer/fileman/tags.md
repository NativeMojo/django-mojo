# File Tags — REST API Reference

A group has its own set of tags, and a file can carry up to 32 of them. Each
tag on a file has a `state`:

- `suggested`: added by the app or the reader. It counts for filters and search.
- `kept`: added or kept by a person.
- `removed`: a person took it off. It is not shown, and it is not suggested again.

## Tags on a file

Every file response (`default`, `detailed` and `list` graphs) carries the
suggested and kept tags:

```json
{
  "id": 123,
  "filename": "scan.pdf",
  "tags": [
    {"id": 12, "name": "Invoice", "state": "kept"},
    {"id": 15, "name": "2024", "state": "suggested"}
  ]
}
```

## Change a file's tags

**POST** `/api/fileman/file/123`

```json
{"edit_tags": {"add": ["Invoice", "2024"], "add_ids": [12], "keep": [15], "remove": [9]}}
```

| Key | Takes | Effect |
|---|---|---|
| `add` | names (strings) | Add by name. An unknown name makes a new tag in the file's group. |
| `add_ids` | tag ids (integers) | Add existing tags of the file's group. |
| `keep` | tag ids | Turn a `suggested` tag into `kept`. |
| `remove` | tag ids | Take a tag off. It stays off until a person adds it again. |

The response is the normal file response, with the new `tags`.

Names and ids are separate lists because a tag can be called `2024`. The id
lists take integers only: no numeric strings, no booleans. An id may appear
in only one list.

**Who may change tags**: someone who can save the file **and** holds a tag
permission in the file's group. `view_fileman`, `manage_files` or `files`
lets them add existing tags, keep and remove. `manage_files` or `files` is
needed to make a new name. Owning the file is not enough.

**Errors** (400 unless noted):

- `Unknown tag`: an id that does not exist, or belongs to another group. Both get the same answer.
- `This file has no group, so it cannot be tagged`.
- `A file can carry at most 32 tags`.
- A name that is empty, longer than 64 characters, or has a comma, a new line or a control character.
- 403: no tag permission in the file's group, or a new name without `manage_files` / `files`.
- 409: the file moved to another group while the request ran. Reload the file and try again.

## List files by tag

```
GET /api/fileman/file?group=7&tags=12,15       # files with every one of these tags
GET /api/fileman/file?group=7&tags__in=12,15   # files with any of them
GET /api/fileman/file?group=7&tags__in=12,15&_mode=count
```

Up to 10 ids. Sending both `tags` and `tags__in` is a 400. Each file appears
once, and `_mode=count` gives the same count as the list.

## Search by tag name

`search=` on the file list also matches tag names:

```
GET /api/fileman/file?group=7&search=invoice          # filename, type or a tag
GET /api/fileman/file?group=7&search=invoice 2024     # every word must match somewhere
GET /api/fileman/file?group=7&search=invoice -draft   # leave out files tagged "draft"
```

## A group's tags

`/api/fileman/tag`. Read with `view_fileman`, `manage_files` or `files`.
Create, rename and delete with `manage_files` or `files`.

```
GET  /api/fileman/tag?group=7                   # list, sorted by name
POST /api/fileman/tag {"group": 7, "name": "Invoice"}
POST /api/fileman/tag/12 {"name": "Invoices"}   # rename: every file follows
DELETE /api/fileman/tag/12                      # deletes it from every file
```

```json
{"id": 12, "name": "Invoice", "created": "...", "modified": "...", "file_count": 31}
```

`file_count` counts files with the tag suggested or kept. Names are unique in
a group, ignoring case and extra spaces. Creating or renaming onto an
existing name is a 400 that names that tag and its id. A group can have at
most 1000 tags. Renaming a tag renames it for everyone in the group.
