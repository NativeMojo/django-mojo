# Media Projects

Media Projects are editable image and video files. Their ID is the FileMan
`File.id` with category `media_project` and MIME
`application/vnd.mojo.media-project+json`. The File row holds identity, title
and scope. The editing recipe lives in immutable `MediaRevision` rows, source
bytes in project-owned `MediaSource` snapshots, and exports in `MediaRender`.
Use the audience-aware Media Project list for discovery. Generic FileMan lists
exclude the identity markers, and ordinary FileMan mutations and share URLs
are unavailable for them. A host can place a marker into an already authorized
Files surface and use the same numeric File ID to open its editor.

## Storage and workers

Media Projects store sources and exports in the shared Fileman database by
default. Apply the Fileman migrations before starting the updated API and
workers. They use the same database connection settings as the other Fileman
models. The default requires no media bucket or shared filesystem. Authorized
endpoints stream full content and byte ranges from bounded chunks. The
existing cleanup job removes the stored bytes after project deletion or an
expired upload. Include this content in database capacity and backup planning.

To use S3 instead, set `FILEMAN_MEDIA_STORAGE_MANAGER_ID` to an existing active, ownerless,
group-less, parent-less, non-CDN S3 FileManager configured as private. Use a
dedicated bucket with all four S3 Block Public Access flags enabled.
Versioning must never have been enabled, including buckets where versioning
was later suspended. Object Lock must be absent. The API and workers need
the same setting, object read/write/delete, and permission to read the
bucket public access block, versioning and Object Lock configuration
(`s3:GetBucketPublicAccessBlock`, `s3:GetBucketVersioning`, and
`s3:GetBucketObjectLockConfiguration`). Keep bucket and prefix stable across
deployments. See AWS's [versioning API](https://docs.aws.amazon.com/AmazonS3/latest/API/API_GetBucketVersioning.html)
and [Object Lock API](https://docs.aws.amazon.com/AmazonS3/latest/API/API_GetObjectLockConfiguration.html)
for the bucket checks. FileMan uses generated object keys below `media-projects-v1/`
at the configured prefix. It streams authorized downloads, including byte
ranges, through application endpoints. The XML/SVG/text and arbitrary
remote URL cases are outside the v1 import surface.

For local or shared POSIX storage, set the absolute
`FILEMAN_MEDIA_STORAGE_ROOT` to a server-only directory outside all web
media roots. Mount it at the same path wherever the API and workers run and
give both service processes access. Keep an existing S3 or filesystem
override configured to retain access and cleanup for keys written there.
For bytes from the old implicit DEBUG directory, explicitly set
`FILEMAN_MEDIA_STORAGE_ROOT` to `VAR_ROOT/private-media-projects` in that
checkout. Keys already stored in the database stay there if you later add
an override. The ordinary File identity still uses an existing default
personal, group, or system FileManager.

The existing jobs engine runs `mojo.apps.fileman.asyncjobs.render_media_project`
on `renditions` by default. Use `FILEMAN_MEDIA_RENDER_CHANNEL` to select a
dedicated jobs channel and configure publishers and consumers accordingly.
All workers consuming the channel need Pillow and FFmpeg/ffprobe with the
supported software encoder and filter capabilities. Pin equivalent toolchains
across workers to make repeated recipes reproducible. Local composition uses
saved inputs and consumes no provider credits. An unconfirmed Redis publish
can be retried with the same render request. Jobs exposes the usual operator
reconciliation and retry tools for its queue.

Each project has at most 24 retained sources, 512 MiB of source bytes, 32
revisions, 32 export records, and 512 MiB of retained exports. Individual
sources and exports are capped at 128 MiB. A render can stage at most 256 MiB
of referenced input bytes. Each personal or group scope holds up to 50
projects. Set the ingress multipart body limit to allow the expected file
size and multipart framing, and also enforce application-level quotas.
See [media-composition.md](media-composition.md) for recipe and renderer limits.

## Host integration

By default, personal access belongs to the active owner. An active direct
group member can read a group project, and a full member can write. Every
source, revision, render status and binary read rechecks project access.
Set these optional Django settings to dotted callable paths when a host's
workspace or File policy requires additional context:

- `FILEMAN_MEDIA_GROUP_AUTHORIZER` calls `(request, group, write) -> bool`.
  It replaces the default group membership test, after FileMan checks for
  an active user session and an effectively active account group. Return
  exactly `True` only for the matching workspace and access level.
- `FILEMAN_MEDIA_FILE_AUTHORIZER` calls `(request, file, project) -> bool`.
  It adds a restriction to ordinary File imports while preserving the base
  FileMan view, matching scope, and active completed-file gates. Allow only
  files selected under the source host's policy.
- `FILEMAN_MEDIA_GROUP_DELETE_AUTHORIZER` calls `(request, group) -> bool`.
  It selects which group managers may delete a group project created by
  someone else. FileMan always also requires current group write authority.
  Without this callback, direct members with `manage_files` or `manage_groups`
  can delete group projects independently of the creator.

Use the application-scoped request in these Python entry points:

- `services.media_projects.create_project(request, *, name, kind, group_id=None)`
  returns the public project summary.
- `services.media_projects.import_source(request, project_id, stream, *, name, content_type)`
  pins an already-authorized stream without recording its upstream ID or URL.
  The host authorizes the exact source before opening the stream. This is how
  private chat results and host-owned workspace Files become explicit project
  assets. The caller closes the incoming stream. Call this outside a surrounding
  database transaction so FileMan can commit its storage lease before upload.
- `services.media_projects.save_revision(request, project_id, *, base_revision_id, manifest)`
  returns the new revision. `RevisionConflict.head_revision_id` identifies a
  newer head. `get_project(request, project_id)` returns its public detail.
- `services.media_projects.read_source_bytes(request, project_id, source_id, *, max_bytes)`
  returns `(mime_type, bytes)` after scope, size, and digest checks, for
  explicit host operations requiring a bounded copy of an existing asset.
- `services.media_renders.open_render_export(request, project_id, render_id)`
  returns `(name, content_type, size, stream)` for a ready export in the
  exact authorized project. Close the returned stream after an explicit
  downstream placement or download.

Personal-to-group copy creates a separate project from the selected revision.
It physically copies only sources used by that recipe and remaps the references.
It omits previous revisions, past exports, original File references and
unselected assets. Original source replacement or deletion cannot change a
pin. The authorized delete action removes database access immediately and
records blob deletions in the same transaction. The cleanup worker retries
storage failures and the hourly sweep recovers interrupted cleanup. Upload
leases also cover abandoned source, copy, and render attempts, so cleanup
waits for the leased write to finish or expire. Deleting an account removes
its personal projects and records private blob cleanup. Projects shared to
a group stay with that group. Use the [REST contract](../../web_developer/fileman/media-projects.md)
for client workflows.

## Optional screenshot walkthrough drafts

A host can set `FILEMAN_MEDIA_WALKTHROUGH_FEATURE` to a dedicated name
registered in the static `LLM_HOST_FEATURES` list, such as
`media_walkthrough`. Install an explicit image-capable route and feature
limits for that name in the [LLM safety policy](../security/llm_safety.md).
The route must have usable provider credentials and an input allowance large
enough for the base64 image and message. Set the feature output budget to at
least 900 tokens. The ordinary safety guard meters the exact route, logs
server-derived attribution, and applies installation and feature limits plus
any configured workspace cap. The feature is unavailable by default.

Set `FILEMAN_MEDIA_WALKTHROUGH_AUTHORIZER` to an optional dotted callable
`(request, project) -> bool`. Returning exactly `True` admits an eligible
signed-in writer. Use it to enforce host entitlement or organization policy.
FileMan also requires active current project and source access. Other
credential types cannot request this paid operation. An invalid callback
denies access. Project detail exposes the editorial capability through
`can_draft_walkthrough`.

Python hosts can call
`services.media_walkthrough.draft_walkthrough(request, project_id, *, source_id, consent, request_id)`.
The service sends only the selected project-local screenshot bytes to
the configured vision provider. The source must be an upright, still PNG,
JPEG or WebP up to 5 MiB and within the image dimension and pixel limits.
Access and source identity are checked again after the provider returns.
The provider's reply is treated as data and validated. The service returns a
video recipe for review. Saving a revision and exporting it each require the
ordinary project operation.

The existing Redis connection must be available. A per-user Redis receipt
rejects an already admitted UUID for 24 hours, and four submissions per
person per UTC hour bound access to paid work before the separate LLM guard.
An admitted request holds its receipt even when the provider fails or the
client disconnects. Redis retains the receipt and counters, with no pixels,
caption text, or proposed recipe. Neither this service nor the renderer
publishes or shares the selected screenshot.
