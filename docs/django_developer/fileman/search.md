# Search by meaning — `mojo.apps.fileman_search`

Searching by words finds a file only when the searcher guesses a word in its
name, its tags or its summary. Search by meaning also finds "the accepted
offer" when someone types "the signed quote". One call returns one ranked
list, and every result says why it matched.

It is an optional part. A project that does not install it, or whose database
cannot hold vectors, keeps searching by words through the same call and loses
nothing.

## Install

1. `pip install django-mojo[kb]` (the `pgvector` package; the same extra
   `docit_kb` uses).
2. Add `"mojo.apps.fileman_search"` to `INSTALLED_APPS`, after
   `"mojo.apps.fileman"`.
3. Run `migrate`. Migration `0001` starts with `CREATE EXTENSION IF NOT EXISTS
   vector`, which needs a role allowed to create extensions; otherwise create
   the extension by hand first.
4. Configure an embeddings provider (`EMBEDDINGS_PROVIDER`, see the
   [settings reference](../helpers/settings_reference.md#embeddings)).

Fileman itself gains no vector dependency and its migrations never need the
extension.

## The switch

Search by meaning follows the reading switch ([describing.md](describing.md)):
it works only in a group whose files are read (`FILEMAN_READING` on for the
install and `FILEMAN_READING_ENABLED` for the group). A group that has turned
reading off has said its files do not go to AI, so its files get no
fingerprint, its search answers by words only, and the sweep deletes the
fingerprints it already had. Files uploaded while reading was off
(`skipped: off`) join only after the host has them read.

## What is sent, and the gates

Each file gets one fingerprint (`FileFingerprint`, one row per file), made
from three lines: the file name, its live tag names sorted by key, and its
summary. Those lines are what is sent to the embedding provider. Nothing else
of the file is.

Before anything is sent, the file passes the reading job's own gates again, on
the text being sent (`services.fingerprints.may_send`):

- the file is active, finished uploading and has a group, and reading is on
  for the group;
- its description is `done`, or `skipped` / `failed` with one of the
  framework's own content-neutral reasons (`type`, `too_large`, `no_text`,
  `cap`, `refused`, `error`, `bad_reply`). A host's own reason word, `secret`,
  `host_veto` and `off` never are;
- the name does not look secret (`secret_scan.name_looks_secret`);
- the text holds no secret (`secret_scan.text_has_secret`);
- the host veto allows it (`FILEMAN_READING_VETO`, through
  `services.reading.host_veto(file)`; a veto that raises refuses).

The stored reason word is not trusted on its own: a person's summary writes
`done` over an earlier refusal, and a host's veto may store any word. A file
held back keeps a fingerprint row with no vector, so the sweep knows it was
judged.

## How fingerprints are kept

- **Signals.** `file_described` (summary, state or tags changed) publishes one
  `refresh_file` job. `file_tag_changed` publishes `mark_tag`, which marks the
  affected fingerprints stale in one UPDATE and makes no call. Receivers only
  publish; a failed publish is left to the sweep.
- **`refresh(file_id)`** is the only code that embeds a file. Unchanged text
  and model (the same sha256 of model id and text) makes no call. A refused
  call (the group's cap, the provider down) keeps the old vector and marks the
  row stale.
- **One refresh per file at a time.** `refresh` holds a Redis lock,
  `fmsearch:lock:<file_id>` (180 s, released only by its own token). A job
  that finds it taken makes no call, marks an existing row stale and ends
  `busy`. After the call, the file, its summary and tags are read again and
  the gates run again: the vector is stored only when the same text may still
  be sent. A file held back meanwhile gets the held row; a text that changed
  leaves the row stale for the sweep. Two stale marks are written outside
  the lock: a tag rename's, and a `busy` job's (a tag linked, unlinked or
  renamed sends one). Either landing between that re-read and the save can
  be overwritten. A tag change does not move the file's or its summary's
  `modified`, so the sweep's due step misses it; its rotating re-check heals
  it.
- **Vector length.** The column holds 1024 values. When `EMBEDDINGS_DIM` is
  anything else, no file or query is ever embedded: `refresh` stores a row
  with no vector and search answers `provider`. A reply that still comes back
  at another length is paid for once: the row keeps its text hash and no
  vector and is not marked stale, so nothing retries it until its text or the
  model changes.
- **The sweep**, every 15 minutes, publishes at most `SWEEP_MAX` (300) refresh
  jobs: never-judged files (200 groups per run in rotating group-id order,
  20 files per group, groups with reading on only), then
  stale or changed rows, or vectors an older embedding model made, oldest
  first (100), then a rotating re-check (200)
  that heals a missed signal or a changed veto. It also deletes up to 5,000
  fingerprints per run of each group that turned reading off. Nothing but
  the sweep makes calls in bulk, so no tag rename or backlog can start more
  than its budget.

All jobs run on the `reading` channel. Every call is counted as the AI feature
`file_search` with the group recorded, and is held by the group's monthly cap
where an `LLM_GROUP_CAPS` row names `file_search` (a cap exists only where a
row names the feature). A call refused at the cap writes no ledger row.

## The call

`GET /api/fileman/file/search?q=<text>&size=<n>` — see the
[web developer reference](../../web_developer/fileman/files.md#search-files).
It runs through the file list's own entry point (`File.on_rest_handle_list`),
so the caller searches exactly the files the list would show them for the same
`group` and filters, narrowed to active, finished files. Both rankings are
built from that queryset before any ranking or limit, and the ranked rows are
loaded from it again for the response, so a file moved, transferred or
deactivated during the search is left out.

- **Words**: the list's own `search` matching on `q`, filename matches first,
  then newest. Each result is labelled `name`, `type`, `tag` (with the tag's
  name) or `summary`; a row nobody can label is dropped. A `q` with no positive
  term (`-draft`, `10:30`) finds nothing by words.
- **Meaning**: the query is embedded once (reused for five minutes for the
  same text in the same group) and files are ranked by cosine distance, an
  exact scan over the caller's files. Rows farther than
  `FILEMAN_SEARCH_MAX_DISTANCE` (default `0.80`) are dropped.
- The two lists are merged by reciprocal rank fusion (k = 60). A file found
  by meaning has `meaning` in its reasons.

The list's `search=` type-ahead is unchanged and makes no AI call.

### When meaning is not used

The same call returns word results and `meaning: {used: false, reason}`:

| reason | meaning |
|---|---|
| `not_installed` | `mojo.apps.fileman_search` is not in `INSTALLED_APPS` |
| `no_group` | the request names no group |
| `provider` | no embeddings provider, or the query embedding failed |
| `nothing` | the caller can see no fingerprinted file in this group — checked before any call, so it costs nothing and says nothing about the group's switch or cap |
| `off` | reading is off for the group |
| `cap` | the group's monthly cap on `file_search` is reached |

## Settings

- `FILEMAN_SEARCH_MAX_DISTANCE` — static, default `0.80`: the largest cosine
  distance a meaning match may have.

## Limits

Meaning search compares the question with every fingerprinted file the caller
may see, one by one. It is always correct, and it gets slower as a group's file
count grows; it has not been measured on a group with tens of thousands of
files. A vector index is left for later. Passages inside long files, one list
across files and knowledge pages, and ranking by use are out of scope.
