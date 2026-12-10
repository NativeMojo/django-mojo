# Media Projects API

A project keeps its FileMan ID across all edits. Open a File with category
`media_project` using that ID. A project stores an editable recipe and private
inputs. Render outputs are ordinary PNG or MP4 downloads. Use the host's
normal authenticated requests on every route, including binary requests.

Paths below start at `/api/fileman/media`. JSON success responses use the
standard envelope with the value under `data`.

| Method and path | Body or query | Data |
|---|---|---|
| `GET /project` | `scope=personal` by default, or `scope=group&group_id=<id>`; optional `q`, `limit`, `offset` | `{projects, next_offset}` |
| `POST /project` | `{"name":"Summer promo","kind":"image"}`, optional integer `group_id` | Project summary |
| `GET /project/<id>` | | Summary plus `head_revision`, `sources`, `renders`, `can_draft_walkthrough` |
| `POST /project/<id>` | One action from the table below | Action result |
| `POST /walkthrough/<id>` | `{source_id, consent, request_id}` | Review-only `{project_id, source_id, manifest}` |
| `GET /revision` | `project_id=<id>`; optional `limit`, `offset` | `{revisions, next_offset}` |
| `GET /revision/<id>` | | Revision |
| `GET /render/<id>` | | Render |
| `GET`, `HEAD /source-content/<id>` | Optional single HTTP `Range` | Authorized original snapshot bytes |
| `GET`, `HEAD /render-content/<id>` | Optional `download=1` and single HTTP `Range` | Authorized PNG or MP4 bytes |

| Action | Body | Data |
|---|---|---|
| Attach a FileMan file | `{"add_source":{"file_id":31}}` | Source |
| Upload a local file | Multipart field `upload_source=1` and multipart `file` | Source |
| Save a recipe | `{"save_revision":{"base_revision_id":null,"manifest":{...}}}` | Revision |
| Rename | `{"rename":{"name":"Holiday promo"}}` | Project summary |
| Delete project | `{"delete":true}` | `{id, deleted: true}` |
| Copy a revision | `{"copy_revision":{"revision_id":21,"name":"Team promo","group_id":7}}` | New project summary |
| Request local export | `{"request_render":{"revision_id":21,"preset":"image_png_v1"}}` | Render |

A summary contains `id`, `file_id`, `name`, `kind`, `group_id`,
`head_revision_id`, `can_write` and `can_delete`. The IDs `id` and `file_id` are equal.
A revision contains `id`, `project_id`, `number`, `manifest` and `created`.
A source contains `id`, nullable original `file_id`, `name`, `content_type`,
`size` and `content_url`. Source IDs in the recipe describe this project's
snapshots. They are not ordinary File IDs. An export contains `id`,
`project_id`, `revision_id`, `preset`, `status`, `error`, `content_type`,
`size` and `content_url`. Pending sizes and URLs are null.
Use `video_mp4_v1` for a video project. Render status is `queued`,
`rendering`, `ready` or `failed`; an identical export request returns the
same render. Download through the returned path after it is ready.
Media links expire with current access and carry no credential.
A single satisfiable range returns 206; an invalid range returns 416.

Pass the most recently opened `head_revision_id` when saving; only the
first revision uses a null base. If another edit commits first, the response
is HTTP 409 with `error: "revision_conflict"` and the current
`head_revision_id`. Keep the user's unsaved draft and let them reload or
create a copy. A group guest can read eligible content with `can_write: false`.

Confirm deletion before submitting it. The personal owner, a group project
creator with current write access, or an authorized group manager can delete
the project. Deletion immediately revokes its revisions and downloads. The
worker removes its private objects. Previously shared project copies and
the original imported files stay available to their own audiences.
Deleting a user account removes the account's personal projects. Shared
group projects continue to follow group permissions.

Copying a selected personal revision to a workspace shares its recipe and
the source bytes it references with that group's audience. Explain that
change before calling the copy action. The new project has only the copied
revision and the explicitly selected assets. The original remains in the
personal list. See [Media composition](media-composition.md) for the version
1 manifest and worked recipes.

## Draft a screenshot walkthrough

Show the option when a video project's detail has
`can_draft_walkthrough: true`. Ask the person to choose one screenshot
already attached to the project and explicitly agree to send that
screenshot to the installation's paid vision provider. Explain that a
screenshot may contain private information. This operation accepts the
current user's interactive session.

Submit one synchronous POST to `/walkthrough/<project_id>` with
`source_id` set to the project's source ID, `consent` set to
`"screenshot-walkthrough-v1"`, and a new UUIDv4 `request_id`.
A success contains a v1 video manifest with one to five still scenes,
short captions, and optional highlights drawn over the original screenshot.
Load the manifest into the editor as an unsaved draft. Keep normal stale-head
checks when the user chooses Save. Composing or returning the draft does
not queue an export.

A 404 covers unavailable or unauthorized projects and sources. HTTP 400
covers invalid selection, consent, or request ID, and 413 covers an
oversized source. HTTP 409 means that request ID was already submitted.
HTTP 429 means a usage limit is active. An unusable provider response
returns 502 and an unavailable dependency returns 503. There is no
automatic replay after an ambiguous or failed submission. Preserve the
user's prior draft until a replacement is ready for review.
