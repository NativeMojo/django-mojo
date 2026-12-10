# Describing files — summary, state, signals and the reading switch

A file can carry a short plain-text summary of what it is, with a plain
state saying whether it is waiting, written, skipped (and why) or failed.
A person, host code, or the reader that comes later can write it. Three
Django signals tell the host app when an upload finishes and when a file's
summary, state or tags change. One function, `reading_enabled(group)`,
says whether a group's files should be read.

In a group with reading on, the reading job ([reading.md](reading.md)) writes
a summary and suggested tags for each new file, once, shortly after upload.

The short description is not the detailed reading. The detailed summary and
the text the reader extracted are kept apart, in the saved reading
([saved_reading.md](saved_reading.md)), so long text never rides a file
listing; a file that has only a short description has no detailed reading
yet.
With reading off nothing is read: a summary is there only where a person or
host code wrote one.

Search by meaning ([search.md](search.md)) follows the same switch: a group
with reading off searches by words only, and its stored search fingerprints
are deleted.

## The model: `FileDescription`

One row per file, in its own table (`fileman_filedescription`).
`fileman_file` has no summary column: the REST save and the upload state
changes write the whole file row, so a column there could be overwritten by
a stale `File` in memory.

| Field | Meaning |
|---|---|
| `file` | One-to-one `fileman.File`, `related_name="file_description"`, deleted with the file |
| `summary` | Plain text, at most 1,000 characters (`describe.SUMMARY_MAX`) |
| `state` | `""` (never described) \| `pending` \| `done` \| `skipped` \| `failed` |
| `reason` | Why skipped or failed: `off`, `type`, `too_large`, `secret`, `host_veto`, `cap`, `no_text`, `refused`, `error`, `bad_reply`, or a host word matching `^[a-z0-9_]{1,32}$` |
| `source` | `user` (a person), `ai`, or a short host word (`^[a-z0-9_]{1,16}$`) |
| `checksum` | `"<algo>:<hex>"` of the bytes the summary was made from |
| `described_at` | When the summary was written |

No REST route; `RestMeta.DENY_AI = True` and no `VIEW_PERMS`, so a filter or
search that walks into the table fails closed. The file payload shows it as
`description`. A file save cannot write the row as a nested
`file_description` object: the relation is in `File`'s `NO_SAVE_FIELDS`, and
`FileDescription.RestMeta.SAVE_PERMS` names a permission no caller is granted.
Write it with the `description` key, which goes through the service.

## The service: `mojo.apps.fileman.services.describe`

The only writer of `FileDescription`. REST, host code and the reader call it.

```python
from mojo.apps.fileman.services import describe

describe.set_summary(file, "Invoice from Acme, March", source="ai", checksum=file.checksum)
describe.set_summary(file, "My own words", source="user", user=request.user)
describe.mark_pending(file)
describe.mark_skipped(file, "too_large")
describe.mark_failed(file, "error")
describe.reading_enabled(file.group)
```

- `set_summary(file, text, *, source, checksum="", user=None, expected_checksum=None)` returns True
  when something changed. In one transaction it locks the file's row
  (creating it if needed). The text is stripped, loses control characters
  except line breaks, and is cut to 1,000 characters.
  - A row whose `source` is `user` is never changed by another source.
  - A person sending the text already stored changes nothing, so sending
    a file's payload back unchanged never turns an AI summary into a person's.
  - A person's empty text clears summary, state, reason, source, checksum
    and time, freeing the file to be described again.
  - Otherwise: the text, `state = "done"`, the source, the checksum, now.
  - With `expected_checksum`, it writes only while the locked row is
    `pending` with exactly that checksum; otherwise it changes nothing and
    returns False. The reading job passes its fingerprint, so an answer about
    old bytes never lands over newer bytes marked waiting meanwhile. Existing
    callers pass nothing and behave as before.
- `mark_pending(file, checksum=None, expected_checksum=None)`, `mark_skipped(file, reason, checksum=None)`,
  `mark_failed(file, reason, checksum=None)` set the state and reason, and
  never touch a person's summary. A reason that is not a short lowercase word
  is a 400. A `checksum` that differs from the stored one is stored, and the
  summary and its time are cleared, because they described other bytes; the
  same checksum, or none, leaves both as they were. The reading job passes
  its fingerprint here ([reading.md](reading.md)). `mark_pending` with
  `expected_checksum` changes nothing unless the stored checksum is exactly
  that one, so a row that moved on to newer bytes is never set back.
- `as_payload(row)` is the payload's `{summary, state, reason, source, at}`;
  `at` uses the serializer's date format.

## The reading switch

```python
describe.reading_enabled(group)   # True / False
```

True only when both say yes:

| Setting | Where | Default |
|---|---|---|
| `FILEMAN_READING` | Django settings (static). The install turns reading on. | `False` |
| `FILEMAN_READING_ENABLED` | `Setting` rows: the group, one of its parents, or the global value, read with `settings.get(..., group=group)` | `False` |

`FILEMAN_READING` is checked first, so an install that never turned reading
on pays no query. A file with no group is never read. The settings walk
stops after 10 ancestors: a group nested deeper never reaches the global
database value (existing behaviour of `Setting.resolve`).

Upload completion does **not** read the switch: no job, no state, no
setting read. The reading job will read it after the upload commits, mark
the file `pending` and publish.

## Signals: `mojo.apps.fileman.signals`

Each is sent after the transaction that made the change commits, with
`send_robust`: a receiver that raises is logged to `fileman.log` and never
fails the upload or the save. Arguments are ids, never instances: load what
you need.

| Signal | Sender | Kwargs | Sent when |
|---|---|---|---|
| `file_completed` | `File` | `file_id`, `group_id` | `File.mark_as_completed` wins the transition to completed |
| `file_described` | `File` | `file_id`, `group_id`, `changed` (frozenset of `"summary"`, `"state"`, `"tags"`) | `describe.*` changed the row; `tags.edit` changed a link; a group move dropped the file's tags |
| `file_tag_changed` | `FileTag` | `tag_id`, `group_id`, `action` (`"renamed"` \| `"deleted"`) | A tag was renamed through REST, or deleted (`FileTag.delete()`) |

Connect in your app's `ready()`:

```python
from mojo.apps.fileman import signals
from mojo.apps.fileman.models import File

def on_upload(sender, file_id, group_id, **kwargs):
    ...

signals.file_completed.connect(on_upload, sender=File)
```

A tag removed by deleting its group (a database cascade) sends no
`file_tag_changed`.

## REST

- `File.RestMeta.POST_SAVE_ACTIONS` has `description`:
  `{"description": {"summary": "..."}}` writes a person's summary through
  `describe.set_summary(..., source="user")`. Only `summary` is read; every
  other key is the server's and is ignored. It runs after the file is saved,
  so it works on create, and a body holding only it never rewrites the file
  row. Whoever may save the file may write it.
- The `default`, `list` and `detailed` graphs carry `description` (the
  payload above, or `null`). A list adds one LEFT JOIN
  (`select_related("file_description")`), no extra query.
- `search=` matches the filename, the content type, tag names, and the
  summary (`on_rest_search_term`, an `EXISTS` per word).

## What an upgrading project sees

- One new empty table (`fileman.0020_filedescription`); `fileman_file` is
  untouched.
- The file payload gains `description: null`.
- `search=` results are the same until a summary exists.
- Uploads send `file_completed` to no receivers.
