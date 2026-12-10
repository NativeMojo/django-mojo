# The saved reading — extracted text and a detailed summary per file version

When the reading job ([reading.md](reading.md)) reads a file, it keeps what it
read: the text it extracted, where each page starts and ends in that text,
how much of the file it covers, and a detailed summary grounded only in the
document. It keeps them for the file's **current version** only. Host code
reads them through one Python function, so the next agent can answer a
detailed question or cite a passage without opening the file again.

**The summary is generated, the text is extracted.** `text` is exactly the
words extraction returned and the model was sent. Generated prose is only
ever in `summary`.

Code: `mojo.apps.fileman.services.saved_reading`, model `FileReading`
(`mojo/apps/fileman/models/reading.py`, migration `fileman 0021`).

## Reading it

```python
from mojo.apps.fileman.services.saved_reading import get_saved_reading, SavedReading

result = get_saved_reading(file, request=request)
if result.status == "ready":
    answer_from(result.summary, result.text, result.sections)
elif result.status == "pending":
    ...  # queued; ask again later
```

`get_saved_reading(file, *, request, version=None, offset=0, limit=8000, page=None,
include_text=True, include_summary=True, queue=True) -> SavedReading`

| Argument | Meaning |
|---|---|
| `file` | A `File` or its pk |
| `request` | The caller's request, or a stand-in with `.user` (and optional `.group`) built per call like `mojo.models.rest.system_request()` |
| `version` | An opaque version from an earlier result. If the file no longer has that version, nothing is served (`unavailable`, `version_changed`) |
| `offset`, `limit` | A character window over `text`. `limit` is capped at 20,000 |
| `page` | Serve only that page's section of the text, still capped by `limit`. `next_offset` is `None` at the end of that page's section. A page with no section serves no text |
| `include_text`, `include_summary` | Leave the long parts out |
| `queue` | When this version has no finished reading and the file is eligible, publish the reading job and report `pending`. The model is never called inline |

### Access

The file must be active and completely uploaded, and the caller must pass
`File.rest_check_permission(request, "VIEW_PERMS", file)`, the same check
as reading the file over REST (group membership with `view_fileman`,
`manage_files` or `files`, or the owner). `request.group` is restored
afterwards. A missing, inactive, unfinished or denied file all raise the same
`PermissionDeniedException`. `File.can_be_accessed_by` is never used: it
trusts the group it is given and admits public files.

### The result: `SavedReading`

| Field | Meaning |
|---|---|
| `file_id` | The file |
| `version` | Opaque version of the file's current bytes (a short hash); `None` when storage cannot tell |
| `current` | True when what is served is about the current version |
| `status` | `ready`, `pending` or `unavailable` (below) |
| `reason` | Why not `ready`, when known (below) |
| `coverage` | `full`, `partial`, `images_only` or `unavailable` |
| `kind` | `text` or `images`: what extraction returned |
| `source` | `original`, or `document_pdf` / `document_preview` when an office file was read through its PDF copy |
| `pages_read`, `pages_total` | Pages covered; `pages_total` is 0 when unknown (the document went on past the page cap) |
| `text` | The requested window of the extracted text |
| `text_length`, `offset`, `next_offset` | The whole text's length, where the window starts, where the next one starts (`None` at the end) |
| `sections` | `[{"page": n, "start": i, "end": j}]` overlapping the window: offsets into the whole text. Empty for plain text files (cite by offset) |
| `text_state`, `summary_state` | Each step's own state: `""`, `pending`, `done`, `skipped` or `failed` |
| `summary` | The detailed summary (up to 4,000 characters) when ready |
| `extracted_at`, `summarized_at` | When each step finished |
| `queued` | True when this call published the reading job |

`ready` means the detailed summary of the current version is done. A file
with only a short description is never `ready`. Extracted text is served
whenever the text step is done for the current version, even if the summary
failed or is still waiting.

| Status | Reason | Meaning |
|---|---|---|
| `ready` | | The detailed summary and the text of the current version |
| `pending` | `""` or `version_changed` | No finished reading of this version yet; queued when `queue=True` and the file is eligible |
| `unavailable` | `version_unverified` | Storage gives no metadata to tell versions apart, so nothing stored is served or kept |
| `unavailable` | `version_changed` | The `version` you passed is not the file's current one |
| `unavailable` | `off` | Reading is off for the group or the install, and there is no current reading |
| `unavailable` | `type`, `too_large`, `no_text`, `secret`, `host_veto` or a host word, `refused`, `bad_reply` | The reading of this version ended there and is not tried again |

A reading that ended `cap` or `error` is reported `pending` and queued again.

### Coverage

| Coverage | Meaning |
|---|---|
| `full` | The text is the whole document |
| `partial` | Cut at a character, byte or page limit, or read from a `document_preview` copy |
| `images_only` | A scan or photo: the model was sent page pictures. `text` holds only the thin text layer, if any |
| `unavailable` | Extraction ended with a reason; there is no text |

Office files are read through their PDF copy, so their page numbers are
pages of that copy, labelled by `source`. Whether they match slides or
sheets one-to-one has not been checked.

## The current version only

The row is bound to the reader's fingerprint of the file's bytes
([reading.md](reading.md#never-twice)). Every call takes the file's current
fingerprint (one storage metadata request) and compares it with the row's.

- A new version clears the row before it is read: replacing a file's bytes
  always gives a new storage path, so the old text and summary are never
  served as the new file's, even under the same name.
- Every write is a compare-and-set on the version, under a row lock, and
  checks the file's fingerprint again. A job that was reading older bytes
  writes nothing, and its failure ends only that version's wait. Clearing
  the row for a new version happens only while the file still has that
  version, so a delayed queue or reset never rebinds a newer reading.
- When storage gives no metadata, nothing is stored and nothing is served.

Deleting a file deletes its reading. An inactive file's reading is never
served. With reading switched off, an existing current reading is still
served; nothing is queued.

## Who writes it

Only the reading job, through `saved_reading` (`begin`, `publish_text`,
`publish`, `mark`, `queue_wait`, `reset`, `fail_pending`). The model's only
input is the file's own data (name, type, partial flag, pages, page sections,
known tags, the text or pictures). `get_saved_reading` takes no free text, so
meeting prompts, transcripts and chat replies have no path into the row.

`FileReading` has no REST route and is in no File graph. Its `RestMeta` has no
`VIEW_PERMS`, so a list filter or search that walks into it
(`?file_reading__text__icontains=`) fails closed, and `file_reading` is in
`File.RestMeta.NO_SAVE_FIELDS`.

## Existing files

Nothing is backfilled. A file read before this change, with only a short
description, gets its reading the first time someone asks with
`queue=True`: one job extracts once, makes one call and writes only the
reading. The short description and tags, a person's included, stay as they
are.
