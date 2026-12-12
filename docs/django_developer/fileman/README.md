# Fileman — Django Developer Reference

File management with multiple storage backends (file system, S3, Azure, GCS), direct/presigned uploads, and asynchronous rendition generation.

## Contents

- [file.md](file.md) — File model, upload flow, storage backends
- [file_manager.md](file_manager.md) — FileManager configuration and backends, incl. CDN delivery (CloudFront) for S3 managers
- [renditions.md](renditions.md) — Async rendition pipeline: handlers, channel, idempotency, admin-configurable options (`FILEMAN_RENDITIONS_*`, H.264/H.265), adding roles.
- [shortlinks.md](shortlinks.md) — Short URLs for File/Rendition, tier-1 auto + tier-2 share, opt-out toggles.
- [tags.md](tags.md) — `FileTag` / `FileTagLink`, the one write path `services.tags.edit`, suggested/kept/removed, tag filters and search.
- [describing.md](describing.md) — `FileDescription` (a file's summary and its state), `services.describe`, the three signals, and the reading switch (`FILEMAN_READING`, `FILEMAN_READING_ENABLED`).
- [reading.md](reading.md) — the reading job: a summary and suggested tags for each new file in a group with reading on (`services.reading`, the `reading` channel, the `file_reading` AI feature).
- [search.md](search.md) — search by meaning: the optional app `mojo.apps.fileman_search`, one fingerprint per file, `GET /api/fileman/file/search`, the gates and the sweep.
- [saved_reading.md](saved_reading.md) — the saved reading: the text the reader extracted and a detailed, document-only summary per file version, read by host code with `services.saved_reading.get_saved_reading` (access-checked, bounded, never stale).
- [extract.md](extract.md) — `services.extract.extract(file)`: a document's words, page pictures for scans and photos, or a coded reason; bounded tool runs (`FILEMAN_EXTRACT_*`), nothing stored.
- [Media Projects](media-projects.md) — editable private or group-scoped image and video files
- [Media composition](media-composition.md) — the versioned recipe and local export engine

## Models

| Model | Purpose |
|---|---|
| `FileManager` | Backend configuration — bucket, root path, size/MIME restrictions, per-group defaults |
| `File` | Uploaded file — lifecycle status, storage path, metadata, rendition accessors |
| `FileRendition` | Derived artifact (thumbnail, preview, transcoded video, etc.) linked to a `File` |
| `FileTag` | A group's tag: name as typed, casefolded key unique in the group. See [tags.md](tags.md) |
| `FileTagLink` | One tag on one file: state (suggested / kept / removed), source, who added it. No REST route |
| `FileDescription` | A file's summary and its state, source and checksum. No REST route; shown as the file payload's `description`. See [describing.md](describing.md) |
| `FileReading` | The text the reader extracted from a file's current version, its page sections and coverage, and a detailed summary. No REST route, in no graph. See [saved_reading.md](saved_reading.md) |
| `CdnDistribution` | CloudFront delivery for one S3 bucket: distribution, OAC, key group, active signing key, status (maestro #8250) |
| `CdnSigningKey` | A CloudFront signing key pair; the private half KMS-encrypted, never serialized |

Located in `mojo/apps/fileman/models/`. Each has `RestMeta` wiring the standard MojoModel REST surface.

## Upload lifecycle

```
 PENDING → UPLOADING → COMPLETED → (async) renditions populated
                     ↘ FAILED / EXPIRED
```

Transitions are model methods:

- `mark_as_uploading(commit=False)`
- `mark_as_completed(file_size=None, checksum=None, commit=False)` — enqueues async rendition job
- `mark_as_failed(error_message=None, commit=False)`
- `mark_as_expired()`

`mark_as_completed()` verifies the file exists on the backend. If present, status becomes `completed` and a rendition job is enqueued via `transaction.on_commit`. Otherwise the file is marked `failed`.

## REST endpoints

| Method | Path | Description |
|---|---|---|
| GET / POST | `/api/fileman/manager[/<pk>]` | File manager CRUD |
| GET / POST / DELETE | `/api/fileman/file[/<pk>]` | File CRUD |
| GET | `/api/fileman/rendition[/<pk>]` | Read-only rendition list / detail (supports the `share` action) |
| GET / POST / DELETE | `/api/fileman/tag[/<pk>]` | A group's tags, with `file_count` |
| POST | `/api/fileman/upload/initiate` | Get an upload target or [import from HTTPS](file.md#import-from-https) into private storage |
| POST / PUT | `/api/fileman/upload/<token>` | Direct upload body (non-S3 backends) |
| GET | `/api/fileman/download/<token>` | Token-gated download URL |

`FileRendition` supports read and the `share` action via REST. Create/delete are blocked — renditions are derived and managed through the parent `File`.

## POST_SAVE_ACTIONS on File

`File.RestMeta.POST_SAVE_ACTIONS = ["action", "regenerate_renditions", "share", "edit_tags", "description"]`.

| Body | Handler | Effect |
|---|---|---|
| `{"action": "mark_as_completed"}` | `on_action_action` (legacy) | Flips to completed, enqueues rendition job |
| `{"action": "mark_as_failed"}` | `on_action_action` (legacy) | Marks failed |
| `{"action": "mark_as_uploading"}` | `on_action_action` (legacy) | Marks uploading |
| `{"regenerate_renditions": true}` | `on_action_regenerate_renditions` | Enqueue regenerate of all default roles |
| `{"regenerate_renditions": ["thumbnail", …]}` | `on_action_regenerate_renditions` | Enqueue regenerate of specific roles only |
| `{"share": true \| {...}}` | `on_action_share` | Mint a tier-2 share shortlink; see `shortlinks.md` |
| `{"edit_tags": {"add": [...], "add_ids": [...], "keep": [...], "remove": [...]}}` | `on_action_edit_tags` | Change the file's tags through `services.tags`; see [tags.md](tags.md) |
| `{"description": {"summary": "..."}}` | `on_action_description` | Write a person's summary through `services.describe`; other keys ignored. See [describing.md](describing.md) |

**Note**: the `action` key only supports the three legacy `mark_as_*` verbs. Do not extend it with new verbs — add a discrete POST_SAVE_ACTIONS key with its own `on_action_<name>` handler instead (see `docs/django_developer/core/mojo_model.md`).

## POST_SAVE_ACTIONS on FileRendition

`FileRendition.RestMeta.POST_SAVE_ACTIONS = ["share"]`. Only the share action is exposed; renditions have no lifecycle transitions.

## Short URLs

By default, `File.generate_download_url()` and `FileRendition.generate_download_url()` return a short URL (`/s/<code>`) backed by `mojo.apps.shortlink`. See [shortlinks.md](shortlinks.md) for the full pipeline, opt-out toggles, and the tier-1/tier-2 distinction.

## Storage deletion

`File.on_rest_pre_delete()` iterates `file_renditions`, deletes each rendition's storage object (except an older-layout copy another file wrote after this one — see [renditions.md](renditions.md#storage-layout)), deletes the original storage object, then removes auto-generated shortlink rows (`source__in=["fileman", "fileman-share"]`). Human-created shortlinks pointing at the file (other `source` values) are preserved — their `file` FK goes NULL via `SET_NULL`.

## Renditions

See [renditions.md](renditions.md).

The short version:

- The renderer system lives in `mojo/apps/fileman/renderer/` (image, vector, video, audio, document).
- SVG is rasterized to PNG in an isolated subprocess and then follows the image path — requires the `django-mojo[svg]` extra. See [renditions.md](renditions.md#svg-rasterization).
- `File.mark_as_completed()` enqueues `mojo.apps.fileman.asyncjobs.process_file_renditions` on the `"renditions"` channel with `idempotency_key="renditions:<file_id>"`.
- The asyncjob calls `renderer.create_all_renditions(file)`, which creates every role defined in the matching renderer's `default_renditions`.
- Regeneration goes through `mojo.apps.fileman.asyncjobs.regenerate_renditions`.

## Scheduled cleanup

`fileman/cronjobs.py` schedules `cleanup_expired_files` daily, which deletes files whose `metadata.expires_at` has passed.

## Adding a new storage backend

See `mojo/apps/fileman/backends/` — each backend inherits `BaseStorageBackend` and is registered in `backends/__init__.py`.

## Permissions

- `view_fileman`, `manage_files`, `files` — domain category permission model
- `manage_files` appears in `VIEW_PERMS`, `SAVE_PERMS`, and `DELETE_PERMS` on `File`
- `File` also grants the `owner` token (`OWNER_FIELD=user`, stamped by `upload/initiate`) — the initiating uploader may view, complete, FK-attach, and delete their own file without `manage_files`/`files`; a permissionless owner's list is auto-scoped to their own rows. See [file.md](file.md#restmeta).
- `FileRendition` follows the `manage_files`/`files` permission set (read-only) — it has no owner token
- `FileTag`: view with `view_fileman`/`manage_files`/`files`, save and delete with `manage_files`/`files`. `edit_tags` on a file needs the right to save the file **and** the group's tag permission, so the owner token alone cannot change tags. See [tags.md](tags.md#permission-on-edit_tags)
