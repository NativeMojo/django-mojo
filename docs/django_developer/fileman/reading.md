# The reading job

In a group that has reading switched on, each new file is read once, shortly
after it is uploaded, and gets a short summary and a few suggested tags. The
file appears in the list at once; its `description` fills in a moment later.
The same call writes the file's saved reading: the text extracted and a
detailed, document-only summary of that version
([saved_reading.md](saved_reading.md)).
Code: `mojo.apps.fileman.services.reading`, the job
`mojo.apps.fileman.asyncjobs.read_file`.

```
file_completed  ->  reading.on_file_completed  ->  reading.queue(file)
    ->  job read_file on the `reading` channel  ->  reading.read(file)
    ->  extract()  ->  one llm.call(feature="file_reading")
    ->  describe.set_summary(source="ai")  +  tags.edit(source="ai")
    ->  saved_reading.publish(text, sections, detailed summary)
```

## Turning it on

Nothing is read until all four are in place. Until then, files simply wait
(or are never queued).

1. **The channel.** `reading` is in `DEFAULT_CHANNELS` with a default limit
   of 2 jobs per engine. An install that sets `JOBS_CHANNELS`,
   `JOBS_ALLOWED_CHANNELS` or `JOBS_CHANNEL_LIMITS` itself must add it: an
   explicit setting replaces the default. See
   [jobs settings](../jobs/settings.md).
2. **The AI route.** Add a `file_reading` route and envelope to
   `LLM_SAFETY_POLICY`, then activate the policy. The route names the model;
   it needs `images` for scans and photos. See
   [LLM safety](../security/llm_safety.md#file-reading).
3. **The install switch.** `FILEMAN_READING = True` in Django settings
   (static, default off).
4. **The group switch.** `FILEMAN_READING_ENABLED` on the group, a parent or
   the global setting. See [describing.md](describing.md#the-reading-switch).

Files uploaded before the switch went on are not read. Queue one with
`reading.queue(file)`; it returns False when the file is not to be read.

## What is sent, and what is never read

Sent to the AI provider, only in a group with reading on: the file's words
(cut to `FILEMAN_READING_MAX_CHARS`) or up to `FILEMAN_READING_MAX_IMAGES`
page pictures, the file name and content type, whether the text is partial
or pictures, the PDF page sections, and up to 150 of the group's tag names.
The reply is `{"summary", "tags", "detail"}`; `detail` is a detailed summary
taken only from that data, citing pages as `(p. N)` when sections are
given. The data sits between two marker lines under a fixed instruction
that it is untrusted content, never an instruction.

Refused before any AI call: nothing of the file reaches the provider. The
file is skipped with a coded reason. `cap` and a picture-only file on a route
without `images` are refused by the AI safety layer itself, before the
provider is asked.

| Reason | When |
|---|---|
| `off` | Reading is off for the group, or for the install |
| `secret` | The name looks like a key, a password store or a credentials file, or the text holds what looks like a secret (`mojo.helpers.secret_scan`) |
| a host word, or `host_veto` | The host veto refused the file |
| `type` | An archive, audio, video, executable or other unreadable kind; a bad picture; a picture-only file on a route without `images` |
| `too_large` | Over the extract byte limit |
| `no_text` | No words and no pictures, an office file whose PDF copy failed, or one with no copy after a day |
| `cap` | The group is at its monthly cap (#12678) |

Discarded after the reply: the file's data **has** reached the provider, and
nothing of the answer is stored.

| Ending | When |
|---|---|
| `skipped: secret` | The returned summary holds what looks like a secret |
| `failed: bad_reply` | The reply was not exactly `{"summary": ..., "tags": [...]}`, optionally with `"detail"` |
| saved reading `failed: bad_reply` | The reply had a good summary but no usable `detail`: the description and tags are written, the saved reading fails for this version |
| saved reading `skipped: secret` | The detailed summary holds what looks like a secret |
| a named wait, then read again | The file's bytes were replaced, or newer bytes were marked waiting, before the answer was written (see [Never twice](#never-twice)) |

A scan or photo that shows a password cannot be recognised and would be
sent. The text check is broad on purpose, so some harmless documents are left
unread.

### The host veto

`FILEMAN_READING_VETO` is a dotted path to `veto(file)`. A falsy return
allows the read; a short lowercase word (`^[a-z0-9_]{1,32}$`) is the reason
the file is skipped with; any other truthy value, a raise, or a path that
cannot be imported is `host_veto`.

`reading.host_veto(file)` asks the same question and returns the word or
None. Search by meaning ([search.md](search.md)) calls it before it sends a
file's name, tags and summary anywhere.

## States and waits

The file's `description` state is `pending` while it waits, then `done`,
`skipped` or `failed` with a reason ([describing.md](describing.md)).

| Ending | Written |
|---|---|
| done | the summary, `source="ai"`, the fingerprint; suggested tags |
| `failed: bad_reply` | the reply was not exactly `{"summary": ..., "tags": [...]}`; nothing of it is stored or logged |
| `failed: refused` | the provider refused the content (too large, over budget, rejected) |
| `failed: error` | a tool failed, a provider error on the last attempt, or an unexpected error |

Named waits write nothing and leave the file `pending`; the sweep re-publishes
it later:

- `not_completed` — the upload has not finished.
- `held` — reading is held for the whole install, after a refusal that passes
  with time (a missing route, a tripped breaker): one refused call per hold,
  plus at most one per call already in flight (the channel limit is 2), and
  one log line per refused call, not per file. The hold is checked again just
  before each call. It lasts the refusal's `retry_after`, between 1 and 15
  minutes.
- `paced` — the group used its hourly share (`FILEMAN_READING_GROUP_HOURLY`).
  A slot is reserved atomically just before each call, so two jobs cannot
  both take the last one.
- `busy` — another job holds this file's lock, or the provider is busy; the
  job is published again up to twice, then the sweep takes over.
- `no_pdf`, `not_ready` — an office file's PDF copy is not made yet.

A group at its cap is held for up to an hour; its files end `skipped: cap`
and the sweep tries them again an hour later.

## Never twice

The job fingerprints the stored bytes from storage metadata, never a
download: a hash of the storage path, then an S3 ETag, or else the size and
the modification time to the microsecond. A new storage path is always a new
fingerprint. On a backend with no ETag, a rewrite in place to bytes of equal
length within the same microsecond is not seen. Descriptions written by an
earlier fingerprint format are read once more.

- The same bytes are not sent again once they have a final answer (`done`, or
  skipped/failed with `type`, `too_large`, `secret`, `no_text`, `refused` or
  `bad_reply`). A file whose answer came back malformed is not tried again.
- One job has two outputs. The short description is written unless a person
  wrote it or these bytes already have one; the saved reading is written
  unless these bytes already have one. A job with neither left to write ends
  `unchanged` and makes no call.
- A person's summary is never overwritten. A file a person described is
  still read once for its saved reading; its description and tags are left
  as they are.
- The extracted text is stored before the call, so a retry after a failed
  call does not extract again (page pictures are not stored, so a scan is
  rendered again).
- New bytes clear the old AI summary before they are read: `queue` marks them
  `pending` before it publishes, so a lost publish or a wait leaves a file
  the sweep recovers. With reading off, replacing a file's bytes clears its
  AI summary and reads nothing.
- An answer about bytes replaced during the call is thrown away and the file
  queued again. The summary is written only while the row still waits on the
  version this job read (`describe.set_summary(..., expected_checksum=)`), so
  newer bytes marked meanwhile always win. The stale ending then publishes
  one fresh job and writes nothing, so it can never set the row back to an
  older version or clear a newer answer; that job ends `unchanged` if the
  newer bytes are already described.
- A per-file lock stops two jobs reading one file at once. Once it holds the
  lock, the job checks the file again, so a job that waited while another read
  the same bytes makes no call. The lock is released only by its owner, in one
  atomic Redis step.
- When storage gives no metadata the fingerprint is empty: the job cannot
  tell a repeat, and a second `queue` reads the file again.
- Tags suggested for an earlier version of a file stay until someone removes
  them. A tag a person removed is never added back.

## Bounded and counted

One AI call per file, up to 2000 output tokens: a 4,000-character detailed
summary inside the JSON reply needs the room, and a reply cut at the limit
loses the short summary too. An on-demand saved reading
(`get_saved_reading(queue=True)`) is the same job and counts in
`FILEMAN_READING_GROUP_HOURLY`. Only a provider error
(`provider_failed`, `provider_timeout`, `provider_unavailable`) is retried by
the job engine, at most twice; a bad reply never is. Every call goes through
the safety layer under `file_reading` with the file and group recorded, so the
group's monthly cap and the feature's envelope apply.

## The sweep

`sweep_reading` runs every 15 minutes on `cleanup`. It picks up to 200 groups
with a file waiting over 10 minutes (or skipped for the cap over an hour) and
re-publishes each group's 20 oldest, 100 in all per run, passing over held
groups. A waiting file never completed within a day is ended
`skipped: error`. Then, within the same 100, it re-publishes files whose
saved reading has waited over 10 minutes; the 20 per group are shared by
both steps. A job that raises ends the waiting saved reading of the version
it was reading `failed: error`, so it is not swept forever; a newer
version's wait is left for the sweep. It does nothing on an install with `FILEMAN_READING` off.

## Settings

| Setting | Default | Meaning |
|---|---|---|
| `FILEMAN_READING` | `False` | Static install switch |
| `FILEMAN_READING_ENABLED` | `False` | Per group, its parents, or global |
| `FILEMAN_READING_VETO` | none | Dotted path to the host veto |
| `FILEMAN_READING_MAX_CHARS` | `12000` | Characters of text sent |
| `FILEMAN_READING_MAX_IMAGES` | `2` | Page pictures sent |
| `FILEMAN_READING_GROUP_HOURLY` | `200` | Reads per group per hour |

## What an existing project sees

Its job engines begin consuming an empty `reading` channel, and migration
`fileman 0021` adds the empty `FileReading` table. Nothing else: no AI call,
no settings read beyond one static lookup per upload, until `FILEMAN_READING`
is on, a group enables reading and the policy has the route. Files already
described are not read again on their own: their saved reading is made the
first time host code asks for it (no backfill).
