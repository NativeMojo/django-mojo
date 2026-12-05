# File API — REST API Reference

## Endpoints

| Method | Path | Description |
|---|---|---|
| GET | `/api/fileman/file` | List files |
| POST | `/api/fileman/file` | Upload / create file |
| GET | `/api/fileman/file/search?q=` | Search files by words and meaning — see [Search Files](#search-files) |
| GET | `/api/fileman/file/<id>` | Get file |
| POST/PUT | `/api/fileman/file/<id>` | Update file metadata / dispatch action |
| DELETE | `/api/fileman/file/<id>` | Delete file |
| GET/POST/DELETE | `/api/fileman/tag[/<id>]` | A group's tags — see [File Tags](tags.md) |
| GET | `/api/fileman/rendition` | List renditions |
| GET | `/api/fileman/rendition/<id>` | Get rendition |
| POST | `/api/fileman/rendition/<id>` | Dispatch action (share) |

## Permissions

- `view_fileman` or `manage_files` — full access to list, view, update, and delete any file
- **Owner** — the user who initiated the upload (`upload/initiate` stamps the file to the calling user) may view, update, and delete their **own** file without either permission above. A permissionless caller's `GET /api/fileman/file` list is auto-scoped to their own files. See [Upload — Step 3](upload.md#step-3-confirm-upload) and [Step 4](upload.md#step-4-associate-with-a-model-optional).

## URLs are short URLs by default

The `url` and `thumbnail` fields on File, and the `url` field on each rendition, return a short URL (e.g. `https://app.example.com/s/Xk9mR2p`) that redirects to the underlying backend URL. This is intentional:

- **S3 presigns stay fresh.** Clicking the short URL regenerates the presigned URL server-side — no expired-link pain on long-lived UIs.
- **One stable URL per resource.** You can embed, log, or share the short URL and it does not rotate across renders.

For the normal case — `<img src={file.thumbnail}>`, `<a href={file.url}>Download</a>` — no client-side change is needed. Browsers follow the redirect transparently.

If a deployment has shortlinks disabled (global `FILEMAN_USE_SHORTLINKS=False` or per-FileManager override), `url` will be the direct backend URL with no wrapping. Treat both forms as opaque.

**CDN-delivered managers.** When a manager's bucket delivers through CloudFront (see [manager.md](manager.md#cdn-delivery-cloudfront)), the direct URL is a CDN link: unsigned and non-expiring for a public manager, signed with a configurable lifetime (default 7 days) for a private one. A client holding a signed link must re-fetch it before it expires; a shortlink is the stable handle that re-signs on each click.

The server verifies personal S3 managers before exposing an unsigned URL. It
may first inspect manager-level policy when resolving the personal manager, then
supersedes policy-only evidence once with the first exact file or rendition
check. An older manager can also repair itself directly when an existing URL is
first resolved after upgrade. Private or indeterminate access returns a fresh
presigned target; the file does not need to be uploaded again. Clients should
therefore continue treating every returned URL as opaque and should not infer
public/private status from its shape.

## Get File

**GET** `/api/fileman/file/123`

```json
{
  "status": true,
  "data": {
    "id": 123,
    "filename": "document.pdf",
    "content_type": "application/pdf",
    "category": "document",
    "file_size": 102400,
    "upload_status": "completed",
    "is_public": false,
    "is_active": true,
    "created": "2024-01-15T10:00:00Z",
    "url": "https://storage.example.com/...",
    "renditions": {},
    "tags": [{"id": 12, "name": "Invoice", "state": "kept"}],
    "description": {
      "summary": "Invoice from Acme for March.",
      "state": "done",
      "reason": "",
      "source": "user",
      "at": "2024-01-15T10:05:00Z"
    }
  }
}
```

## Available Graphs

| Graph | Description |
|---|---|
| `basic` | id, filename, content_type, category, url, thumbnail |
| `default` | All fields + url, renditions, tags, description |
| `list` | default + group, file_manager, user (tags and description included) |
| `upload` | id, filename, content_type, file_size, upload_url |
| `reference` | exactly id, filename, content_type, category |
| `lifecycle` | upload state and ownership ids; no tokens, URLs, paths, metadata, or renditions |
| `detailed` | All + nested group/user/manager, tags, description |

```
GET /api/fileman/file/123?graph=detailed
GET /api/fileman/file?graph=basic&size=20
```

## File relation inputs

For model fields backed by `ForeignKey(fileman.File)`, send a positive JSON
integer to attach an existing File, `null` to clear a nullable relation, or a
valid base64/data URL for compatibility inline creation. Numeric strings,
booleans, zero/negative ids, objects/lists, and malformed inline data return
400. Existing references require view access; missing and non-viewable ids both
return `403 File unavailable`. Clear and replacement only change the relation —
they never delete the old File. Inline creation into a group's storage needs
active membership of that group or a global file grant (see
[Base64 inline](upload.md#method-3-fallback-base64-inline)); a refusal writes
nothing.

Incident ticket notes and history entries apply additional completed/active and
exact parent-group checks, then serialize the attached File with `reference`.
See [Record media attachments](../logging/incidents.md#record-media-attachments).

## List Files

```
GET /api/fileman/file?upload_status=completed&sort=-created
GET /api/fileman/file?group=7&content_type=image/jpeg
GET /api/fileman/file?search=report
GET /api/fileman/file?tags=12,31        # files with every one of these tags
GET /api/fileman/file?tags__in=12,31    # files with any of them
```

`search=` matches the filename, a tag's name and the file's summary; with
several words, each must match one of them. The `default`, `list` and
`detailed` graphs carry `tags: [{id, name, state}]` and `description`. See
[File Tags](tags.md) and [File summary](#file-summary).

## Search Files

```
GET /api/fileman/file/search?q=signed%20quote&group=7&size=10
```

One search box, run on Enter: returns up to `size` files (default 10, at most
50) ranked by words and, where the project has it, by meaning. The caller
searches exactly the files `GET /api/fileman/file` would list for them with the
same `group` and filters, so the permissions are the list's. Only active,
finished files are returned. `q` is required and at most 200 characters.

```json
{
  "status": true,
  "data": {
    "items": [
      {"id": 41, "filename": "roof_quote.pdf", "tags": [...], "description": {...},
       "match": {"why": ["name", "meaning"], "tag": null}},
      {"id": 17, "filename": "scan_002.pdf",
       "match": {"why": ["tag"], "tag": "Quote"}}
    ],
    "count": 2,
    "size": 10,
    "meaning": {"used": true, "reason": null}
  }
}
```

Each item is the file in the `list` graph (or the `graph` you ask for) plus
`match`: `why` lists `name`, `type`, `tag`, `summary` and `meaning`, in that
order, and `tag` names the matching tag when there is one. Every item has at
least one reason.

When meaning was not used, results are by words only and
`meaning.reason` says why: `not_installed`, `no_group`, `provider`,
`nothing` (no searchable file of yours in this group), `off` (the group has
reading off) or `cap` (the group's monthly AI cap is reached).

`search`, `_mode`, `_stats` and a non-JSON `download_format` are refused with a
400; the list's own `search=` type-ahead is unchanged and never uses meaning.

## File summary

A file can carry a short plain-text summary. The payload key `description`
is `null` until the file has been described, then:

| Key | Meaning |
|---|---|
| `summary` | The text, at most 1,000 characters |
| `state` | `""`, `pending` (waiting to be read), `done`, `skipped` or `failed` |
| `reason` | Why skipped or failed, a short word such as `too_large`, `type`, `error` |
| `source` | `user` (a person wrote it), `ai`, or a word naming the host app |
| `at` | When the summary was written |

Write a summary with **POST** `/api/fileman/file/123` (or on create):

```json
{"description": {"summary": "Invoice from Acme for March."}}
```

Only `summary` is read; `state`, `reason`, `source` and `at` are the
server's, so you can send the payload back as you read it. Whoever may save
the file may write it. A person's summary is never replaced by the reader
or the host app. Sending the summary already stored changes nothing; an
empty `summary` clears a person's summary so the file can be described
again. Longer text is cut to 1,000 characters.

## Update File Metadata

**POST** `/api/fileman/file/123`

```json
{
  "is_public": true,
  "metadata": {"tags": ["report", "2024"]}
}
```

`metadata` is free-form JSON, and `metadata.tags` above is plain data: it is
stored and returned as sent, and nothing filters or searches by it. For tags that can be listed,
filtered and searched, use `edit_tags` — see [File Tags](tags.md#tag-a-file).

Who may save: the file's owner, a member of the file's group holding `files`, or a user with `manage_files`.

`metadata` must be a JSON object. It is **merged** into the stored metadata: keys you do not send are kept, and a key sent as `null` is removed. Send `"__replace": true` inside the object to replace the stored metadata instead. The `protected` key can only be written by callers allowed to edit protected metadata; others get a `403`.

```json
{"metadata": {"reviewed": true, "old_tag": null}}
```

`metadata.expires_at` marks the file for automatic deletion. Over the API it must be an ISO 8601 time **with a timezone**, for example `2026-10-01T00:00:00+00:00` or `2026-10-01T00:00:00Z`. A time with no timezone, or a date alone such as `2026-10-01`, is refused: the server will not guess the zone, because a deleted file cannot be recovered. Send `"expires_at": null` to remove the expiry.

| Status | When |
|--------|------|
| `400` | `metadata` is not an object, or `expires_at` is not a time with a timezone. Nothing from the request is saved, including other fields sent with it. |
| `403` | The caller may not save this file, or tried to write `protected` without that right. |

### Fields the server owns

A create or a save through `/api/fileman/file` ignores these keys: `file_manager`
(and `file_manager_id`), `user` (and `user_id`), `storage_filename`,
`storage_file_path`, `download_url`, `upload_token`, `upload_status`,
`shortlink_code`, `file_size`, `checksum` and `category`. The stored path and
name are always generated under the file's own storage, the upload state moves
only through `{"action": ...}`, and a `user` object sent in a save does not edit
that user. A client that sends a fetched row back keeps working; those values are
simply not written.

On create, the storage is chosen from `file_manager` (aliases `fileman`,
`filemanager`, `manager`), else `use`, else the default for the request's group
or user, and then checked. When several managers match, the default wins, then
the oldest:

- **User sessions** follow the same rule as [`upload/initiate`](upload.md#selecting-a-filemanager):
  your own user storage, group storage of a group you are an active member of
  (send `group` for that group), or any storage with the global `files` /
  `manage_files` permission. `user` in a create body is refused, and so is a
  `file_manager` sent with a `group` that is not that storage's group, also for
  administrators.
- **API keys and group tokens** may use group storage of their own group, or for
  an API key a group beneath it, where they hold `files` or `manage_files`.
  Another group's storage, personal storage and platform storage are refused with
  `403 File manager is unavailable`.

The file's `group` is set to its storage's group. A refused create stores
nothing. When the group has no storage yet, a key or token without `files` or
`manage_files` there is refused before any storage is created.

Replacing an existing File's bytes (`POST /api/fileman/file/<id>` with a file
part) needs the same rule for that File's storage: an owner who is no longer an
active member of its group gets 403 and the stored bytes are unchanged. Saves
without a file part are unaffected.

## Delete a File

**DELETE** `/api/fileman/file/123`

Deletes the database record and the underlying file from storage, including its renditions. One exception, for document, audio and video renditions made by an older release, when two files of the same name shared one stored copy: the copy is kept if the other file made it after this one, so the other file keeps its preview. If this file made it last, the copy is removed, and the other file's preview, PDF or player for that rendition is missing until that file's renditions are regenerated (`{"regenerate_renditions": [<roles>]}`).

## Renditions

Renditions (thumbnails, previews, resized images, transcoded video/audio) are created **asynchronously** after a file is marked completed. The server enqueues a background job on the `renditions` channel; the file's `upload_status` flips to `completed` immediately while rendition work runs in the background.

3D model files (`.stl` binary or ASCII, `.3mf`, `.obj`) get the same image thumbnail roles as a picture — a shaded PNG of the model on a transparent background — when the server installs the `django-mojo[mesh]` extra. A file that can't be read (malformed or over the size limits) simply has no renditions.

This means: **immediately after completion the `renditions` map may be empty `{}`**. Poll the file or re-fetch after a short delay until the map is populated.

**SVG files get thumbnails too.** An uploaded `image/svg+xml` file produces the same rendition roles as any raster image, as PNG; the original SVG is what `url` still serves. Two caveats for clients:

- This requires the server to have the optional SVG support installed. If it does not, or if the SVG is rejected as malformed or abusive, `renditions` stays `{}` and `thumbnail` stays `null` — render your normal no-thumbnail placeholder.
- Very large SVGs (over 2 MB) and gzip-compressed `.svgz` files are refused and get no renditions.

Access via the `renditions` field or the `thumbnail` shortcut:

```json
{
  "thumbnail": "https://storage.example.com/thumbnails/img_abc.jpg",
  "renditions": {
    "thumbnail": {"url": "...", "width": 150, "height": 150},
    "preview": {"url": "...", "width": 800}
  }
}
```

### Regenerating renditions

To rebuild renditions (e.g., after changing FileManager settings), POST to the file with the `regenerate_renditions` action. **The field name is the action name** — do not wrap it in `{"action": "..."}`.

**POST** `/api/fileman/file/123`

Regenerate all default renditions:

```json
{ "regenerate_renditions": true }
```

Regenerate only specific roles:

```json
{ "regenerate_renditions": ["thumbnail", "preview"] }
```

The call returns immediately; the actual work runs on the background worker. Only the named roles (or all, if the value is `true`) are replaced. A role that produces nothing on the regenerate (it fails, for example) has no rendition until a retry succeeds: its row and stored copy are both gone, so a URL saved for the old copy stops working. With `true`, renditions outside the automatic roles (a custom role, or `video_webm` unless an admin made it automatic) are removed the same way.

An older shared copy (see the DELETE exception above) is removed by a regenerate under the same rule as a delete: when this file made it last, even if the role produced nothing new, and never when another file made it later.

Which roles exist, their sizes and formats, the video codec (H.264 or H.265) and which roles run automatically on upload are admin-configurable — see [Rendition Options](renditions.md).

### Sharing a file (per-share audit trail)

Every call to the `share` action mints a **new** shortlink attributed to the current user, enabling "whose link got used" audit.

**POST** `/api/fileman/file/123`

Simplest form — never-expire, no click tracking:

```json
{ "share": true }
```

With options:

```json
{
  "share": {
    "expire_days": 30,
    "track_clicks": true,
    "note": "for the Q3 review call"
  }
}
```

Response:

```json
{
  "url": "https://app.example.com/s/Xk9mR2p",
  "shortlink_code": "Xk9mR2p",
  "expires_at": "2026-05-23T18:00:00+00:00",
  "track_clicks": true,
  "code": 200,
  "server": "host1"
}
```

Fields:
- `url` — the short URL to distribute.
- `shortlink_code` — the 7-character code (useful for revocation).
- `expires_at` — ISO 8601 timestamp, or `null` if the link never expires.
- `track_clicks` — echoes whether per-click audit is enabled for this share.

`expire_days` is clamped to 3650. `note` is truncated to 512 characters.

Renditions support the same action at `POST /api/fileman/rendition/<id>` with `{"share": ...}`.

#### Listing existing shares for a file

```
GET /api/shortlink/link?source=fileman-share&file=123
```

Each row carries `user` (the sharer), `hit_count`, `expires_at`, `track_clicks`, and `metadata.note`. Per-click detail lives in the `ShortLinkClick` table (when `track_clicks=True`).

#### Revoking a share

Set `is_active=false` on the shortlink row:

```
POST /api/shortlink/link/<id>
{ "is_active": false }
```

Revoked short URLs return a 404/gone at the redirect endpoint. The share is audit-preserved — the row is not deleted.

## Upload Token Direct Endpoint

For non-S3 backends, the framework provides a token-based upload endpoint:

**POST or PUT** `/api/fileman/upload/<upload_token>`

Used when initiation returns `/api/fileman/upload/<token>` as the
`upload_url`. Multipart POST accepts a `file` part. Raw PUT accepts the body
directly and requires `Content-Length`, including an explicit zero. A valid
transfer remains `uploading`; call `mark_as_completed` separately. The token
remains retryable until completion and is revoked when completion succeeds.
