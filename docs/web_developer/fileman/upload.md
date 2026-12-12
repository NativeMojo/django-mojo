# File Upload — REST API Reference

## Recommended Approach: Initiated Upload

If you already have a download link, [import from HTTPS](#import-from-https).
If the file is on the user's device, follow the client upload steps below.

When a client uploads a file directly via multipart POST, the file must travel through the API server — which holds open a long-lived HTTP connection for the entire transfer duration. For large files or high concurrency, this exhausts server resources quickly and adds unnecessary latency.

The Initiated Upload flow avoids proxying through the API where the backend
supports provider-direct upload:

- On **S3/cloud backends**, the client uploads directly to cloud storage via a presigned URL. The file never passes through the API server.
- On **local backends**, a short-lived bearer URL is issued and the API streams
  it to storage with a strict byte bound.

---

## Method 1 (Primary): Initiated Upload

Use these steps when the client has the file bytes.

### Step 1: Initiate Upload

**POST** `/api/fileman/upload/initiate`

```json
{
  "filename": "large-video.mp4",
  "content_type": "video/mp4",
  "file_size": 524288000
}
```

Optional selectors are `file_manager` (id), `group` (id), and `use` (string).
`use` must be 1-64 letters, digits, `_` or `-`, starting with a letter or digit
(anything else is a 400), and `filevault` is reserved (403). A `use` always
resolves to the same manager: the default for it, else the oldest.
Do not send `user` or `metadata`. The filename is reduced to a basename, size
must be a nonnegative integer (booleans are invalid), and the manager's size,
extension, and MIME policies are checked before a capability is created.

`idempotency_key` is optional. It must be 1–128 ASCII letters, digits, `.`,
`_`, `:`, or `-`. Use the same key only for the same filename, normalized MIME
type, size, manager, group, and use. A changed fingerprint returns 409.

**Response:**

```json
{
  "status": true,
  "data": {
    "id": 124,
    "filename": "large-video.mp4",
    "content_type": "video/mp4",
    "file_size": 524288000,
    "category": "video",
    "upload_status": "uploading",
    "is_active": true,
    "user_id": 19,
    "group_id": 7,
    "file_manager_id": 3,
    "upload_url": "https://storage.example/upload-capability",
    "method": "PUT",
    "fields": {},
    "headers": {"Content-Type": "video/mp4"}
  }
}
```

Treat the target as an opaque bearer capability and do not log it. Follow the
returned `method`, `fields`, and `headers`; do not infer these from URL shape.
The target depends on the storage backend:
- **S3/cloud backends** — a presigned PUT URL. Upload directly to cloud storage; the file never passes through the API server.
- **Local backends** — `/api/fileman/upload/<token>`. Multipart POST and raw
  PUT are supported. Raw PUT requires an explicit `Content-Length`, including
  `0` for an empty file.

The standard django-mojo S3 system bucket accepts these presigned requests from
any browser origin. That wildcard CORS rule is not public upload access: the
opaque presigned URL is still the short-lived upload credential, and an
unsigned request still has no S3 permission.

### Step 2a: Upload to Presigned URL (S3/cloud backends)

```bash
curl -X PUT \
  -H "Content-Type: video/mp4" \
  --data-binary @large-video.mp4 \
  "https://bucket.s3.us-west-2.amazonaws.com/file_xyz?X-Amz-Signature=..."
```

The AWS hostname reflects the S3 region configured for the selected
FileManager. Treat the entire URL as opaque; custom S3-compatible storage may
return a different host and path.

**Send every returned header.** When the store forces downloads (or the
server asked for it), the target's `headers` include a signed
`Content-Disposition` (for example `attachment; filename="page.html"`).
The presigned URL is only valid with that exact header, so send `headers`
verbatim:

```bash
curl -X PUT \
  -H "Content-Type: text/html" \
  -H 'Content-Disposition: attachment; filename="page.html"' \
  --data-binary @page.html \
  "https://bucket.s3.us-west-2.amazonaws.com/file_xyz?X-Amz-Signature=..."
```

A POST target carries it in `fields` instead; include every field in the form.
The stored file then downloads from every link rather than opening in the
browser.

### Step 2b: Upload to Direct Token URL (local/other backends)

When `upload_url` starts with `/api/fileman/upload/`, POST the file directly:

```bash
curl -X POST \
  -F "file=@large-video.mp4" \
  "https://api.example.com/api/fileman/upload/<token>"
```

The URL itself is the upload credential; no login bearer is required by that
endpoint. The body MIME type must match initiation. The server validates the
actual byte count and detected MIME type while storing, removes partial output
on failure, and leaves a successful transfer in `uploading` until Step 3.

### Step 3: Confirm Upload

**POST** `/api/fileman/file/124`

```json
{
  "action": "mark_as_completed"
}
```

The file's `upload_status` becomes `completed` immediately. Repeating this
request is safe and does not publish rendition work twice. Renditions
(thumbnails, previews, etc.) are generated **asynchronously** in the background
— re-fetch after a short delay if you need them.

The response is a capability-free lifecycle object. It omits upload tokens and
targets, storage paths, metadata, download URLs, and renditions.

**Who may call this:** the user who **initiated** the upload (files are stamped to the calling user on `upload/initiate`), or any user holding `manage_files` / `files` (or a superuser). A member who did not initiate the upload and lacks those permissions gets `403 group_member_permission_denied`. This means the same member who initiated an upload can always finalize it — no elevated permission required.

### Step 4: Associate with a Model (optional)

If you want to associate the uploaded file with a model instance, set the relevant field to the returned file id after upload completes.

**POST** `/api/user/1`

```json
{
  "avatar": 124
}
```

You may only attach a file you can **see**: one you uploaded (own), or any file if you hold `manage_files` / `files`. Attaching a file id you don't have view access to is silently ignored — the record saves (HTTP 200) but the field stays unchanged. So the normal flow — initiate → upload → complete → attach — works end-to-end for the uploading user with no elevated permissions.

---

## Import from HTTPS

**POST** `/api/fileman/upload/initiate` with a signed-in user session and a
[private FileManager](#selecting-a-filemanager) you can upload to. Send all
fields in the JSON body. Leave the API request's query string empty.

```json
{
  "source_url": "https://downloads.example.com/exports/clip.mp4",
  "group": 7,
  "file_manager": 3,
  "idempotency_key": "clip-2026-12-11-01"
}
```

- Use a link the worker can fetch over public HTTPS on port 443 without
  cookies or extra headers. Omit credentials and fragments. A signed link
  may include its own query string. Send it unchanged and keep it out of logs
  and analytics.
- `filename` defaults to the decoded last path segment. Supply a safe name
  if that segment is empty or sensitive. `content_type` defaults to the type
  inferred from the filename, falling back to `application/octet-stream`.
- Omit `file_size` if unknown. A supplied value must match the exact byte
  count. Imports accept 1 byte through 512 MiB, subject to the manager's
  size, extension and MIME limits. The usual `file_manager`, `group`, `use`
  and `idempotency_key` options apply.

The response contains the file's lifecycle fields, including `data.id` and
`data.upload_status`, without a source or upload URL. Poll
`GET /api/fileman/file/<id>?graph=lifecycle` while the status is `pending`
or `uploading`. The worker handles transfer and confirmation. Skip steps 2
and 3. Attach the returned file id once the status is `completed`.

An invalid URL format, public destination or query on the API request returns
400. Insufficient upload rights return 403. An accepted request can still
reach `failed`, for example if the signed link expires before the worker
fetches it.

- **Lost response** — repeat the identical request with the same key to
  recover the same file and its current status. This does not queue another
  transfer. Changing the URL, including its signature, with the same key
  returns 409.
- **Failed import** — start a new request with a fresh key and a valid
  link. If the worker cannot fetch the file, obtain the bytes locally and
  [initiate a client upload](#step-1-initiate-upload) with a new key,
  `filename`, `content_type` and `file_size`. Omit `source_url` entirely.

---

## Method 2 (Fallback): Multipart Form Upload

**Use this only for small, one-off files where the initiated flow would be disproportionate overhead** — for example, a simple avatar upload in a low-traffic context.

The file travels through the API server on every request. At scale or with large files this will block server workers and degrade performance for all other clients.

**POST** `/api/fileman/file` (multipart/form-data)

```bash
curl -X POST \
  -H "Authorization: Bearer <token>" \
  -F "file=@/path/to/document.pdf" \
  https://api.example.com/api/fileman/file
```

**Response:**

```json
{
  "status": true,
  "data": {
    "id": 123,
    "filename": "document.pdf",
    "content_type": "application/pdf",
    "file_size": 102400,
    "upload_status": "completed",
    "url": "https://storage.example.com/files/document_a1b2c3d4.pdf",
    "category": "document"
  }
}
```

The storage is chosen and checked as in [`upload/initiate`](#selecting-a-filemanager)
for user sessions. Unlike initiate, an API key or group token may use this route,
inside group storage of its own group (or, for a key, a group beneath it) where it
holds `files` or `manage_files`; see [Fields the server owns](files.md#fields-the-server-owns).
Storage paths, upload state and size in the body are ignored.

---

## Method 3 (Fallback): Base64 Inline

**Use this only when embedding a small file inline with a resource creation request is genuinely simpler** — for example, uploading a tiny thumbnail alongside a form POST where a separate upload round-trip would be awkward.

Do not use this for anything large or frequently uploaded. Base64 encoding inflates file size by ~33% and the full payload passes through the API server.

```json
{
  "name": "Alice Smith",
  "avatar": "data:image/jpeg;base64,/9j/4AAQSkZJRgAB..."
}
```

The `avatar` field must be a `ForeignKey` to `fileman.File` on the model.

When the inline file lands in a group's storage (the request's `group`, or
the scope the model names), the caller needs active membership of that group
or a global `manage_files`/`files` grant. A global `manage_groups`/`groups`
grant also passes on this path. Otherwise the request gets 403 and nothing is
written. A user avatar goes to the caller's own storage and is unaffected.

---

## Upload Status Values

| Status | Meaning |
|---|---|
| `pending` | File record created, upload not started |
| `uploading` | Upload in progress |
| `completed` | File stored successfully |
| `failed` | Upload failed |
| `expired` | Upload token expired |

---

## Selecting a FileManager

If multiple storage backends exist (e.g., a separate bucket for avatars vs. documents), pass the FileManager id in the initiate body:

```json
{
  "filename": "avatar.jpg",
  "content_type": "image/jpeg",
  "file_size": 20480,
  "file_manager": 3
}
```

If omitted, the default FileManager for the user/group is resolved automatically.

Explicit managers are not an authorization bypass. Ordinary user sessions may
use only an exact user-scoped manager, an exact active group-scoped manager for
which they have active direct/inherited membership, or a dual-scope manager
where both constraints match. System-scoped managers require global
`manage_files`/`files`. API keys and group-scoped tokens cannot initiate
uploads. Inactive managers and effectively inactive groups fail closed.

For client uploads, group members may use public or private group storage.
HTTPS imports require private storage. When a group has no storage yet for
the default or for a `use`, only an active member (parents included) or a
global file admin causes it to be created. A non-member gets 403 before
anything is written.

For S3 client uploads, the target is a presigned `PUT` URL without server-side
encryption or a presigned `POST` form (`upload_url` plus `fields`) with it.
The `supports_direct_upload` flag has no effect on this choice.

## Retry behavior

For client uploads, repeating the same keyed request while `uploading`
returns the same file id and a refreshed target. Once the file is `completed`,
`failed`, or `expired`, retry returns its lifecycle state without any writable
target. [HTTPS imports](#import-from-https) always return lifecycle state only.
Without a key, every initiation creates a new file.

---

## Group-Scoped Uploads

To associate a file with a group, pass `group` in the initiate body:

```json
{
  "filename": "report.pdf",
  "content_type": "application/pdf",
  "file_size": 51200,
  "group": 7
}
```
