# File Model — Django Developer Reference

## Overview

`File` tracks uploaded files with metadata and delegates storage to a `FileManager` backend (local, S3, etc.). Each file goes through an upload lifecycle: `pending` → `uploading` → `completed` (or `failed`/`expired`).

## Inheritance

```python
class File(models.Model, MojoModel):
```

## Key Fields

| Field | Type | Description |
|---|---|---|
| `filename` | CharField | User-provided filename |
| `storage_filename` | CharField | Generated unique filename in storage |
| `storage_file_path` | TextField | Full path in storage backend |
| `content_type` | CharField | MIME type |
| `category` | CharField | Auto-detected: `image`, `document`, `video`, etc. |
| `file_size` | BigIntegerField | Size in bytes |
| `checksum` | CharField | MD5/SHA256 checksum |
| `upload_status` | CharField | `pending`, `uploading`, `completed`, `failed`, `expired` |
| `upload_token` | CharField | Unique token for tracking direct uploads |
| `is_public` | BooleanField | Publicly accessible without auth |
| `is_active` | BooleanField | Active/accessible flag |
| `metadata` | JSONField | Arbitrary file metadata |
| `group` | FK → Group | Owning group |
| `user` | FK → User | Uploader |
| `file_manager` | FK → FileManager | Storage backend config |
| `download_url` | TextField | Cached persistent download URL |
| `shortlink_code` | CharField(10) | Cached tier-1 shortlink code (`/s/<code>`) for this file's download URL. Null until the first `generate_download_url()` call when shortlinks are enabled. |

## Upload Flow

The public initiated-upload contract is `POST /api/fileman/upload/initiate`.
It returns the file's lifecycle state. Client uploads also receive a transfer
target. [HTTPS imports](#import-from-https) run in a worker. Both responses
omit `upload_token`, storage paths, metadata, backend settings, download URLs,
and renditions. The shared `reference` graph remains exactly
`id`, `filename`, `content_type`, and `category`.

Incident `TicketNote.media` and `IncidentHistory.media` use this graph after
their record-specific lifecycle and exact-group validation. See
[Incident record media attachments](../logging/incidents.md#record-media-attachments).

For client uploads, transfer and completion are separate operations. Local
and cloud transfers leave the row `uploading`. The owner then invokes
`mark_as_completed`. The method locks the row, verifies that the
backend object exists with the declared size and content type, revokes the
local token, and publishes rendition work once. A repeated completion returns
the same completed lifecycle state without publishing again. `failed` and
`expired` are terminal and cannot be revived.

### Option 1: Direct Upload (Multipart)

POST a multipart form with the file. The framework handles storage automatically.

```python
# REST handler
@md.POST('upload')
def on_upload(request):
    file = request.FILES.get("file")
    instance = File.create_from_file(file, file.name, request=request)
    return instance.on_rest_get(request)
```

With `request=`, a storage id in the body (`file_manager` and its aliases) is
used only when the caller may use that storage, else 403; with none, the
caller's own storage is used (see `FileManager.get_from_request`).

### Option 2: Initiated Upload (recommended)

1. POST normalized filename, MIME type, size, and optional manager/group/use
   selectors to `/api/fileman/upload/initiate`.
2. Transfer using the returned method, fields, and headers.
3. Explicitly confirm completion on `/api/fileman/file/<id>`.

```python
# Server-side callers use the same target normalizer after authorization.
target = file.request_upload_target()
```

### Import from HTTPS

Send `source_url` in the JSON body of `POST /api/fileman/upload/initiate`.
`FileManager.resolve_for_upload(request)` requires an authorized user session
and the selected manager must be private. See the
[REST guide](../../web_developer/fileman/upload.md#import-from-https) for
optional file details and selectors. The response contains
`File.lifecycle_dict()` without an upload target.

`services.url_import.schedule(file, url)` runs inside the transaction creating
the pending File. It queues `mojo.apps.fileman.asyncjobs.import_source` on
`renditions` after commit. Run a worker on that channel. The job carries a
15-minute encrypted ticket tied to the file and destination. Keep signed URLs
out of logs and File metadata. Use a separate display filename if the URL's
last path segment contains a token.

The worker checks upload rights and private storage before transfer and again
before completion. It allows up to three redirects to public HTTPS hosts on
port 443 within a five-minute download window. It checks the detected MIME
type against manager policy. For images, audio and video it must also match
the declared type. The limit is 512 MiB or the manager's lower limit.
For eligible AWS S3 objects with a known length and version, the backend can
copy that exact version. Otherwise it streams the response, including when
the storage role lacks copy access.

Poll `GET /api/fileman/file/<id>?graph=lifecycle` while `upload_status` is
`pending` or `uploading`. The worker calls `mark_as_completed` and triggers
normal rendition processing. Repeating an identical request with the same
`idempotency_key` recovers the same File. After `failed`, use a fresh key
and a valid link or start a client upload without `source_url`.

### Option 3: Base64 Inline (in JSON payload)

When a related model has a `ForeignKey` to `File`, you can pass base64-encoded data inline:

```json
{
  "name": "My Product",
  "avatar": "data:image/png;base64,iVBORw0KGgo..."
}
```

The framework calls `File.on_rest_related_save()` automatically to decode and store the file.

## Creating Files Programmatically

```python
from mojo.apps.fileman.models import File

# From a Django UploadedFile
file_instance = File.create_from_file(
    file=uploaded_file,
    name=uploaded_file.name,
    request=request,
    user=request.user,
    group=request.group
)

# From BytesIO (e.g., generated file)
import io
buf = io.BytesIO(b"PDF content here...")
buf.name = "report.pdf"
buf.size = len(buf.getvalue())
buf.content_type = "application/pdf"
file_instance = File.create_from_file(buf, "report.pdf", user=user, group=group)
```

## Download URLs

```python
url = file_instance.generate_download_url()
```

When `mojo.apps.shortlink` is installed and shortlinks are enabled (global `FILEMAN_USE_SHORTLINKS=True`, or per-FileManager `use_shortlinks=True`), this returns a `/s/<code>` short URL backed by a tier-1 `ShortLink` row. The short URL resolver regenerates the underlying backend URL on every click, so presigned URLs stay fresh without rotating the surface URL.

When shortlinks are disabled or the app is not installed, behavior is identical to the pre-shortlink implementation:
- Public files return a permanent CDN/storage URL (cached in `download_url`)
- Private files return a time-limited presigned URL (TTL from `urls_expire_in` FileManager setting)
- Private files on a CDN manager return a signed CDN link; an explicitly set `urls_expire_in` also bounds its lifetime (the shorter of it and `cdn_url_expires_in`, default 7 days)

For user-scoped S3 storage, “public” means the FileManager has current,
conclusive storage evidence. `get_for_user()` can establish policy-level
evidence first; the first direct file or rendition URL supersedes policy-only
evidence once with an exact-object check. An existing manager with no metadata
can also reconcile directly on that first URL after upgrade. A confirmed
anonymous 403 repairs the manager to private and returns a fresh presigned URL,
so an existing avatar or document becomes readable without being uploaded
again. If AWS access cannot be determined, the URL is also presigned but the
operator's stored `is_public` value is not overwritten.

To bypass shortlink wrapping and get the raw backend URL directly (e.g., from within the shortlink resolver itself), call:

```python
url = file_instance.get_direct_download_url()
```

`get_direct_download_url()` never produces a short URL and never recurses into the shortlink system. Use it when you need the actual fetch URL, not the stable surface URL.

### Forcing a download (Content-Disposition)

A store that accepts every file type should make anything a browser could
execute (HTML, SVG, scripts) download instead of render. The content type is
client-declared, so the control is the `Content-Disposition` header stored on
the object itself — then every link serves it, whether presigned, CDN or
leaked.

```python
from mojo.apps.fileman.utils.disposition import content_disposition, is_inline_safe

# RFC 6266 value with an RFC 5987 filename* for non-ASCII names; always ASCII,
# CR/LF and paths stripped.
value = content_disposition("résumé.html")
# 'attachment; filename="r_sum_.html"; filename*=UTF-8\'\'r%C3%A9sum%C3%A9.html'

# Signed into a direct upload: the PUT signs the header, the POST pins it in
# the policy. The returned target's `headers` (PUT) or `fields` (POST) carry it.
target = file.request_upload_target(content_disposition=value)

# Or let the manager decide (see file_manager.md, force_download_unless_inline_safe):
target = file.request_upload_target()
file.upload_content_disposition()  # the value that will be stored, or None
```

Direct saves, local uploads and HTTPS imports apply the same disposition to
the stored object.

Per-link overrides for a private presigned S3 link:

```python
url = file.get_direct_download_url(
    response_content_disposition=content_disposition(file.filename),
    response_content_type="application/octet-stream",
)
```

These apply **only** to a private, non-CDN presigned link. S3 refuses
`response-*` overrides on anonymous requests and CDN links do not carry them,
so public and CDN links ignore them — use the stored header for those.
They are not validated and can loosen a stored `attachment` (for example
`response_content_type="text/html"`), so never pass request input to them;
build the disposition with `content_disposition()`.

Shortlink redirects call this direct method at resolution time, so a repaired
private manager produces a fresh presign behind its existing stable short URL.

See [shortlinks.md](shortlinks.md) for the full pipeline, per-manager toggles, and the tier-1/tier-2 distinction.

## Upload Status Management

```python
file.mark_as_uploading(commit=True)
file.mark_as_completed(file_size=1024, checksum="abc123", commit=True)
file.mark_as_failed(error_message="Storage error", commit=True)
```

`mark_as_completed` enqueues an async rendition job via `mojo.apps.jobs` (channel `"renditions"`). Renditions appear shortly after completion but are not available immediately. See [renditions.md](renditions.md).

## Renditions

Renditions (thumbnails, previews, transcoded video/audio) are produced asynchronously after `mark_as_completed()` succeeds. The `renditions` map may be empty `{}` immediately after completion — re-fetch after a short delay.

```python
thumbnail_url = file_instance.thumbnail  # URL of thumbnail rendition, or None
renditions = file_instance.renditions    # objict of all renditions by role
rendition = file_instance.get_rendition_by_role("thumbnail")
```

To manually enqueue or re-enqueue rendition work:

```python
file_instance.publish_renditions()                          # enqueue default renditions
file_instance.publish_regenerate_renditions(roles=["thumbnail"])  # regenerate specific roles
```

## File on Related Models

Use `ForeignKey` to `fileman.File` on any model to link files:

```python
class Product(models.Model, MojoModel):
    image = models.ForeignKey("fileman.File", null=True, on_delete=models.SET_NULL)
```

File relations accept exactly three input forms:

- `null` detaches a nullable relation without deleting the File;
- a positive JSON integer attaches an existing File after one lookup and a
  `VIEW_PERMS` check; and
- a valid base64 or `data:<mime>;base64,...` string creates an inline File.

Booleans, zero/negative ids, numeric strings, mappings/lists, and malformed
base64 return 400. A missing or non-viewable positive id returns the same
`403 File unavailable` response. Unlike generic FK denial, File denial is not
a successful silent no-op.

Parents can enforce field-specific policy with
`validate_<field_name>_file(candidate, request)`. They can customize inline
tenant scope with `resolve_<field_name>_file_upload_scope(request)`, returning
`{"group": group_or_none}`. Inline ownership always comes from the stable real
actor (`request.acting_user`, then an actual `account.User`); bare API keys and
pseudo-users are never written to the File owner FK. With no real actor and no
active group, inline creation fails closed. An inline File remains an
independent reusable asset if later parent validation fails.

See [FK Assignment During Save](../rest/permissions.md#fk-assignment-during-save).

## RestMeta

```python
class RestMeta:
    SENSITIVE_FIELDS = ["upload_token"]
    NO_SAVE_FIELDS = [
        "file_manager", "user", "storage_filename", "storage_file_path",
        "download_url", "upload_token", "upload_status", "shortlink_code",
        "file_size", "checksum", "category"]
    CAN_CREATE = True
    CAN_DELETE = True
    VIEW_PERMS = ["view_fileman", "manage_files", "files", "owner"]
    SAVE_PERMS = ["manage_files", "files", "owner"]
    DELETE_PERMS = ["manage_files", "files", "owner"]
    GRAPHS = {
        "basic": {"fields": ["id", "filename", "content_type", "category"], "extra": ["url", "thumbnail"]},
        "default": {"extra": ["url", "renditions"]},
        "upload": {"fields": ["id", "filename", "content_type", "file_size", "upload_url"]},
        "list": {"extra": ["url", "renditions"], "graphs": {"group": "basic", "user": "basic"}},
    }
```

The `"owner"` token (`OWNER_FIELD` defaults to `user`, which `upload/initiate`
stamps to the calling user) lets the member who **initiated** an upload view,
complete (`mark_as_completed`), FK-attach, and delete **their own** File without
holding `manage_files`/`files`. A permissionless owner's `GET /api/fileman/file`
list is auto-scoped to their own rows; they never see other users' files. Members
who own neither the file nor `manage_files`/`files` remain fully denied
(fail-closed).

`NO_SAVE_FIELDS` keeps the storage, the owner and everything that names a stored
object out of a REST create or save, so a body cannot point a record at another
group's object. On a REST create `on_rest_pre_save` picks the manager with
`FileManager.resolve_for_file_create(request)` and sets the file's `group` to the
manager's group. That runs only when the record has no manager yet: server code
that sets `file_manager` before calling `on_rest_pre_save({}, True)`, and
`create_from_file(file_manager=...)`, keep the manager and group they were
given — the caller's server code is trusted. `create_from_file(request=...)`
and the `on_rest_save_file` fallback pick the manager with
`FileManager.get_from_request(request)`, which checks a storage id named in the
body. To register an object that already exists in storage, do it from server
code, never over REST.

## Metadata

```python
file_instance.get_metadata("width")            # returns None if not set
file_instance.set_metadata("width", 1920)
file_instance.save()
```

`set_metadata(key, value)` is the Python helper and stores what you give it. A `metadata` value saved over the REST API is validated first (it must be an object, and a client `expires_at` must carry a timezone) and is then merged by the framework's JSON-field save.

### `expires_at` — automatic expiry

Set `metadata["expires_at"]` to an ISO 8601 timestamp to mark a file for automatic deletion by the cleanup job:

```python
from django.utils import timezone
from datetime import timedelta

file_instance.metadata = {
    "source": "my_export",
    "expires_at": (timezone.now() + timedelta(days=14)).isoformat(),
}
file_instance.save()
```

The cleanup job (`mojo.apps.fileman.asyncjobs.cleanup_expired_files`) runs daily at 04:00 UTC. It finds all active files with an `expires_at` key and deletes any whose timestamp has passed. Deletion calls `on_rest_pre_delete()` before removing the record — which cleans up the storage backend file.

A value with no timezone, or a date alone, is read as UTC, and a date alone means the start of that day. A value the job cannot read is skipped.

This pattern is used by the assistant `export_data` tool. You can use it for any time-limited generated file.

## Cleanup Job

`mojo/apps/fileman/cronjobs.py` registers a cron job that runs daily:

```python
@schedule(minutes="0", hours="4")
def cleanup_expired_files():
    jobs.publish(func="mojo.apps.fileman.asyncjobs.cleanup_expired_files", channel="cleanup", payload={})
```

The job is registered automatically when `mojo.apps.fileman` is in `INSTALLED_APPS`. No additional configuration is needed. It only deletes files with `metadata.expires_at` set — files without this key are never touched.

## Access Control

Authorize a request against a file with the framework predicate, which checks
the file's own group, the owner and API-key tenant bounds:

```python
original_group = request.group
try:
    allowed = File.rest_check_permission(request, "VIEW_PERMS", file_instance)  # "SAVE_PERMS" to share
finally:
    request.group = original_group  # the check rebinds request.group to the file's group
```

`file_instance.can_be_accessed_by(user, group)` is not an authorization check
for a request: it trusts the group it is given and passes any public file.
