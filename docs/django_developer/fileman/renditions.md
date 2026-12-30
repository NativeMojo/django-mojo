# Fileman Renditions — Async Pipeline

Renditions are derived artifacts (thumbnails, previews, transcoded video/audio, document pages) produced by the renderer system and stored alongside the original file.

## Pipeline

```
  mark_as_completed()
        │
        │  transaction.on_commit(...)
        ▼
  jobs.publish(
      "mojo.apps.fileman.asyncjobs.process_file_renditions",
      {"file_id": N},
      channel="renditions",
      idempotency_key=f"renditions:{N}",
      max_exec_seconds=1800,
  )
        │
        ▼  (worker on `renditions` channel)
  renderer.create_all_renditions(file)
        │
        ▼
  FileRendition rows + storage objects written
```

### Why on_commit

`transaction.on_commit` ensures the rendition worker never reads pre-commit state — the file row is guaranteed visible before the job fires. It runs immediately in autocommit mode (standalone scripts, tests), so the wrapper works everywhere.

### Why idempotency

Rapid re-posts of `{"action": "mark_as_completed"}` (double-click, client retry) collapse to a single job via `idempotency_key="renditions:<file_id>"`. The renderer itself also short-circuits roles that already exist, so repeat execution is safe.

### Why a dedicated channel

ffmpeg/Pillow work can be long and memory-heavy. Putting it on its own channel is what lets the engine bound it: every engine runs **one rendition job at a time by default** (`JOBS_CHANNEL_LIMITS = {"renditions": 1}`), so a burst of uploads queues on the `renditions` channel instead of taking every worker from email, webhooks and scheduled work. Raise the cap on a bigger pool (`JOBS_CHANNEL_LIMITS = {"renditions": 3}`) or lift it (`{}`); an explicit dict replaces the default, so keep `renditions` in it when capping other channels. See [Jobs settings — Per-channel caps](../jobs/settings.md#per-channel-caps-jobs_channel_limits).

The heavier option is a dedicated engine for the channel (e.g., `python -m mojo.apps.jobs.cli engine start --channels renditions --runner-id renditions-engine --channel-limits '{"renditions": 0}'`): a second managed process per box, uncapped by the `--channel-limits` flag — without it the default pins that engine to one job and idles the rest of its workers.

`renditions` is in `JOBS_CHANNELS`' default list, so it is consumed out of the box. If you set `JOBS_CHANNELS` explicitly, include `renditions` in some engine's list — the job stays on the `renditions` queue rather than falling back to `default`, and an unconsumed queue raises a `jobs:unconsumed_channel` incident. See [Jobs — Channels](../jobs/publishing.md#channels).

## Handlers

Both live in `mojo/apps/fileman/asyncjobs.py`.

### `process_file_renditions(job)`

Payload: `{"file_id": <int>}`

- No-op if file does not exist (already deleted).
- No-op if file is not in `completed` status.
- Calls `renderer.create_all_renditions(file)` which iterates the matching
  renderer's automatic roles and skips completed roles that already exist.
  Video uploads automatically create their two thumbnails, the 10-second
  preview and the full `video_mp4` transcode (H.265). `video_webm` is a
  declared role that must be requested explicitly. The jobs engine runs at
  most one rendition job at a time per engine (`JOBS_CHANNEL_LIMITS`), which
  is what keeps the full transcode from crowding out ordinary jobs.
- Fails when a required role was not made. See [Job results](#job-results).

### `regenerate_renditions(job)`

Payload: `{"file_id": <int>, "roles": ["thumbnail", ...]?}`

- If `roles` is present, deletes only the matching `FileRendition` rows then recreates those specific roles. Every named role is required. One the renderer does not declare is a skip.
- If `roles` is omitted, calls `cleanup_renditions()` (wipes all) then `create_all_renditions()` (recreates defaults).
- Then deletes the old stored copies no row of this file points at any more,
  unless one is an old-layout copy another file wrote after this one (see
  [Storage layout](#storage-layout)). This holds even when the role made
  nothing (its regenerate failed, or the role was dropped): the job has
  already removed the row, nothing in fileman serves a rendition without its
  row, and a later delete of the file walks rows, so the copy would otherwise
  stay in storage for good. A public URL a client saved for that copy stops
  working until a retry writes the path again. A copy rewritten at the same
  path is kept. This is how files affected by the old storage layout are
  repaired.

Triggered via the `regenerate_renditions` POST_SAVE_ACTION on `File`:

```json
POST /api/fileman/file/123
{"regenerate_renditions": ["thumbnail"]}
```

Request the WebM transcode explicitly when an application needs one:

```json
POST /api/fileman/file/123
{"regenerate_renditions": ["video_webm"]}
```

Regenerate all automatic roles (for video: thumbnails, preview and the mp4;
WebM is still only built on explicit request):

```json
POST /api/fileman/file/123
{"regenerate_renditions": true}
```

### Job results

The **job status** says whether the previews were made. The returned string is
detail for the log; the jobs engine does not read it.

**Required roles** are the renderer's automatic roles (after an admin's
`_automatic` override), or the roles named in `regenerate_renditions`. Opt-in
roles, such as `video_webm`, are required only when named.

| Situation | Job | Return value or error |
|---|---|---|
| Every required role was made or already existed, or another job made it meanwhile | `completed` | `completed:created=N,existing=M` |
| Some or all required roles failed | `failed` | `RenditionBatchError` naming each failed role |
| No renderer supports the file | `completed`, no rows | `completed:skipped=no-renderer` |
| SVG or 3D model content was refused | `completed`, no rows | `completed:skipped=refused` |
| The `svg` or `mesh` extra is not installed | `completed`, no rows | `completed:skipped=extra-missing` |
| LibreOffice conversion does not cover the document's extension | `completed`, no rows | `completed:skipped=unsupported-format` |
| A named role is not declared by the renderer | `completed`, no row | `completed:skipped=undeclared-role` |
| Ghostscript could not shrink a PDF or wrote an empty file, so the unshrunk PDF was stored | `completed` | `completed:created=N,existing=M,fallback=<role>` |

When some roles were made and others skipped, the string has both:
`completed:created=1,existing=0,skipped=undeclared-role`. Several reasons or
fallback roles are joined with `+`.

When a job fails, the roles that were made stay `completed`, and each role that
was not made gets a `failed` row whose `error_message` says why, without paths.
A failure never replaces a `completed` row. If another job made the role while
this one was failing, the row is left alone, the role counts as `existing` and a
warning is logged. Both writes lock the `File` row for a moment, so two
overlapping jobs can't leave a `failed` row over a finished preview.
To recover, retry the job or name the missing roles in `regenerate_renditions`.
A retry of `process_file_renditions` makes only the roles that are missing or
`failed`.

A renderer reports through `BaseRenderer.render_role`, which wraps
`create_rendition`: an exception, or `None` with no reason given, is a failure.
Call `self.mark_skipped("<reason>")` before returning `None` for a role that is
deliberately not made.

## Renderers

`mojo/apps/fileman/renderer/`:

- `image.py` — Pillow-based thumbnails and resizes. Pillow 13 is the lowest
  version allowed: older ones could write past a buffer while shrinking a
  crafted lossless JPEG (CVE-2026-112403). Pillow 13 refuses to shrink a large
  colour one that way, so its thumbnails fail; the square crop is still made.
  The upload's rendition job then fails and names the missing thumbnails.
- `vector.py` — SVG rasterized to PNG, then handed to the image path. See [SVG rasterization](#svg-rasterization) below.
- `mesh.py` — STL, 3MF and OBJ 3D models drawn to PNG, then handed to the image path. See [3D model thumbnails](#3d-model-thumbnails-stl-3mf) below.
- `video.py` — ffmpeg-based thumbnails and transcodes. The mp4 (H.265) runs
  on upload; WebM is an opt-in role.
- `audio.py` — ffmpeg-based waveform/transcode.
- `document.py` — PDF page previews via poppler/ImageMagick.

Dispatch: `renderer.get_renderer_for_file(file)` returns the first renderer that claims the file. Most renderers claim on `supported_categories` containing `file.category`; `VectorRenderer` overrides `supports_file` to match on **content type** instead and is registered first, so SVG is routed before `ImageRenderer` can pick it up on `category == "image"`. `MeshRenderer` is registered second and also matches on content type (or a `.stl`/`.3mf`/`.obj` name with a generic type).

### Process deadline and failures

Every external video, audio, and document converter runs with
`FILEMAN_RENDER_TIMEOUT`, which defaults to 1500 seconds. Each converter starts
in a dedicated process group. A timeout kills and reaps the whole group; on
POSIX systems the same group is also killed if the job-engine process exits.
This prevents converter children from outliving a retired worker.

A timeout, unavailable converter, or non-zero converter exit that prevents a
requested rendition creates or updates that role's `FileRendition` row with
`upload_status="failed"`, a bounded `error_message`, and `url: null`. The job
then fails so the jobs system reports the rendition failure instead of
completion. Optional probes, such as ffprobe metadata and missing embedded
audio artwork, may fall back without failing the requested rendition.
Diagnostics name the converter and outcome but do not include media paths or
converter output.

Renderers get their working files from `BaseRenderer.get_temp_path(suffix)`.
Each call returns a new path that doesn't exist yet, in `MOJO_TEMP_DIR` when
that is set, so two jobs on one file never share one. A converter that fails
can leave a partial file there.

## Storage layout

Every renderer stores a rendition beside the original, in a folder named
after the file's unique storage name (never its display name):

```
<folder of the original>/<storage name stem>_renditions/<base name of the rendition filename>

uploads/Report_3f9a1c2e.pdf                              the original
uploads/Report_3f9a1c2e_renditions/Report_document_pdf.pdf   document, audio, video
uploads/Photo_8b7d02aa_renditions/thumbnail.jpg              image, vector, mesh
```

`BaseRenderer.rendition_storage_path(filename, role)` builds the path for the
document, audio and video renderers. `filename` is the rendition row's
`filename` the renderer already builds (`<display name>_<role>.<ext>`), and
the row keeps it as it is. The stored key uses only its base name, so a
display name holding `/` or `..` cannot place a copy outside the folder. The
key's last segment is the same as before the fix for every name, so the name
a browser saves the download under does not change; only the folder did.
With no base name left, or a base name longer than 255 bytes in UTF-8, the
copy is named `<role><ext>`, and a role that cannot be a file name raises
`ValueError`. 255 bytes is the longest file name common filesystems accept.
For those files only, the download name of the copy is `<role><ext>` (for
example `document_pdf.pdf`); the row's `filename` is unchanged. With the
fallback the display name appears once in the key, so the key is at most
about 30 bytes longer than the original's own key. On a filesystem backend
the folder segment `<storage name stem>_renditions` is itself one file name,
so a display name longer than about 235 bytes gets no stored copy there;
images have always had this limit. `ImageRenderer` has always written this
layout itself, with `<role><ext>` as the last segment, and `VectorRenderer`
and `MeshRenderer` inherit it.

### Before maestro #12694

Document, audio and video renditions used to be stored as
`<folder of the original>/<display name without extension>_<role>.<ext>`.
Two files with the same name before the extension (`Report.pdf` and
`Report.docx` too) in one storage location — one file manager, or managers
sharing storage such as a clone — wrote one shared object. Two roles could
also run together: `a_document.pdf`'s `thumbnail` and `a.pdf`'s
`document_thumbnail` were both `a_document_thumbnail.jpg`. The later upload
overwrote the earlier file's copies, so the earlier file showed the later
one's pages or played its sound, and deleting either file removed the copies
of both. Originals and image renditions were never affected.

What an existing project sees after upgrading:

- No migration. Every row keeps its own `storage_path`, so renditions made
  before the fix are still served from where they are.
- New document, audio and video renditions land under
  `<storage name>_renditions/`, keeping the same last segment (and so the
  same download name) as before, except a name over 255 bytes, which falls
  back to `<role><ext>`.
- A file with no `storage_filename` (made before migration 0004) keys its
  renditions by its original's stored name instead.
- A shared old-layout copy holds what its last writer stored. Every write of
  a rendition copy creates a new row, so the last writer is the file with the
  newest row (highest id) pointing at that path. Deleting a file removes the
  copy only when this file wrote it last; when another file wrote it later,
  the copy is kept. A regenerate removes the old copy by the same rule,
  whether or not the role made a new copy. The
  match is on the `storage_path` alone, in any file manager: a clone shares
  its original's objects. Two unrelated storages with the same path string
  count as one, so a copy may be kept that could have gone. A new-layout path
  is unique to its file and is deleted without that check.
- What a person sees, for two files sharing an old copy:
  - Delete (or regenerate) the file that wrote it last: the copy holds that
    file's content, so it is removed. The other file's preview, PDF or player
    for that role is then missing (a broken image or a failed download) until
    that file is regenerated. Nothing regenerates it automatically.
  - Delete (or regenerate) the file that wrote it first: the copy is kept,
    and the other file keeps showing it. That is its own content, since it
    wrote the copy last.
- Files that already collided keep the wrong copy until their renditions are
  made again. Nothing repairs them automatically on upgrade.

### Finding and repairing affected files

Every row still on the old layout is a candidate: its copy may be shared now,
may hold a partner's content, or may be missing. A row is on the new layout
only when its path lies inside its own file's rendition folder
(`rendition_folder(file)`, where `rendition_storage_path` writes), so decide
each row with `in_rendition_folder`. Do not search the path for
`_renditions/`: a manager whose root path contains that text (for example
`archive_renditions/`) writes old-layout copies that match it, and those files
would be missed. Find the candidates, with their roles, from a Django shell
(this reads every rendition row once):

```python
from mojo.apps.fileman.models import File, FileRendition
from mojo.apps.fileman.models.file import in_rendition_folder, rendition_folder

old_rows = []  # (file id, role, storage_path) still on the old layout
for row in (FileRendition.objects
            .exclude(storage_path="")
            .select_related("original_file")
            .iterator(chunk_size=2000)):
    f = row.original_file
    if rendition_folder(f) is None:
        continue  # no stored name: a regenerate cannot write a new copy
    if not in_rendition_folder(f, row.storage_path):
        old_rows.append((f.pk, row.role, row.storage_path))

roles_by_file = {}
for file_id, role, path in old_rows:
    roles_by_file.setdefault(file_id, set()).add(role)
```

The paths two or more of those files share right now (those files show one
file's content between them) are a subset of the same rows:

```python
files_by_path = {}
for file_id, role, path in old_rows:
    files_by_path.setdefault(path, set()).add(file_id)
shared = {path: ids for path, ids in files_by_path.items() if len(ids) > 1}
```

Repair each file by regenerating exactly those roles, leaving out any role
its renderer does not declare (a custom role cannot be rebuilt by a
regenerate, and regenerating it drops its row):

```python
from mojo.apps.fileman import renderer

for file_id, roles in roles_by_file.items():
    f = File.objects.get(pk=file_id)
    cls = next((c for c in renderer.RENDERERS if c.supports_file(f)), None)
    declared = roles & set(cls.default_renditions) if cls else set()
    if declared:
        f.publish_regenerate_renditions(roles=sorted(declared))
```

or `POST /api/fileman/file/<id>` with `{"regenerate_renditions": [<roles>]}`.
Name the roles rather than passing `true`: a full regenerate drops opt-in
roles such as `video_webm`. A custom role made from application code (see
[Custom roles from application code](#custom-roles-from-application-code))
is not rebuilt by a regenerate; run the code that made it again.

The regenerate writes each role under the file's own storage name, points its
row there, and deletes the old copy unless another file wrote it later (the
rule above), even when the role made nothing: the file's old row is gone
by then, so the copy would otherwise outlive it and keep showing its content
in the other files. Once every file of a group has been regenerated, no old
copy is left.

## SVG rasterization

SVG uploads produce PNG renditions with the same roles and sizes as any raster image. The original SVG is never modified — only the renditions are PNG.

### Install

Rasterization is an **optional extra**:

```bash
pip install django-mojo[svg]
```

Without it, SVG files upload normally and simply get no renditions (a warning naming the extra is logged). **A plain `pip install django-mojo` upgrade does not enable this** — downstream deployments that want SVG thumbnails must change their install line.

The extra pulls `resvg-py`, which ships self-contained wheels (manylinux/musllinux x86_64 + aarch64, macOS, Windows; cp310–cp315) with zero runtime dependencies. **No system libraries are required.**

### Why resvg

Both `resvg-py` and `cairosvg` were probed against hostile inputs before choosing. Two findings drove the design:

- **Neither engine is safe in-process.** resvg renders SVG filters correctly, and that is exactly what makes it bombable: `feMorphology radius=800` is a 326-byte document that runs for over 40 seconds. cairosvg is immune to that only because it does not implement filters at all — it silently drops them, so any SVG with a drop shadow or blur renders *wrong* — and it has its own bomb (a 300k-segment path ran over 45 seconds) plus a `RecursionError` on deep nesting. A hard wall-clock timeout is mandatory either way, and a Python-level timeout cannot interrupt a native call, so the work has to run in a subprocess.
- Given a subprocess is required regardless, resvg wins on correctness and deployment: it renders filters properly and needs no system libraries, where cairosvg requires `libcairo2` on every downstream install.

`librsvg` and ImageMagick delegate chains are deliberately **not** used — that combination is behind the long ImageTragick CVE tail.

Trade-off worth knowing: `resvg-py` is a single-maintainer wrapper around the upstream `resvg` Rust crate. That is the reason it is an optional extra rather than a core dependency, and the reason it runs behind a process boundary.

### Security posture

| Property | How |
|---|---|
| No script execution | resvg has no JavaScript engine at all — not a flag |
| No network access | resvg has no network stack; external `<image href>`, remote CSS and web fonts are simply not fetched |
| No XXE | External XML entities are not resolved; the refusal message does not echo the referenced path |
| No local file reads | `resources_dir` is never passed, so `file://` references load nothing |
| No credentials in reach | The child gets a minimal environment — no DB or cloud credentials — and imports no Django, no ORM |

The child is launched **by absolute path**, never `python -m mojo.apps.fileman.renderer.svg_raster`: `-m` imports the parent packages first and hits a module-scope settings read in `mojo/helpers/request.py`. Every `mojo.*` import in `svg_raster.py` therefore sits inside a function body.

### Caps

Five independent caps, each covering a bomb the others miss:

| Setting | Default | Stops |
|---|---|---|
| `FILEMAN_SVG_MAX_BYTES` | `2097152` (2 MB) | oversized documents and large `data:` payloads |
| `FILEMAN_SVG_MAX_EMBEDDED_PIXELS` | `40000000` (40 Mpx) | a `data:`-URI raster bomb — a 1.6 MB SVG embedding a 20000×20000 PNG passes the byte cap *and* the timeout, then decodes to multiple GB |
| `FILEMAN_SVG_RASTER_BOX` | `1024` | an absurd `viewBox`/`width` — 100000×100000 renders for ~2 minutes unbounded |
| `FILEMAN_SVG_TIMEOUT` | `15` | filter bombs (`feMorphology`, `feTurbulence`) — tiny inputs on a tiny canvas |
| `FILEMAN_SVG_MEMORY_MB` | `512` | backstop only — `RLIMIT_AS` in the child |

Three of these deserve care if you are changing this code:

- **The raster box is passed as BOTH width and height.** Passing `width` alone preserves aspect ratio without bounding the other axis: a 40×4000 SVG at `width=150` renders 150×**15000**.
- **`FILEMAN_SVG_MEMORY_MB` is a Linux-only backstop, not the memory control.** macOS cannot set `RLIMIT_AS` at all (`setrlimit` raises `ValueError: current limit exceeds maximum limit`), so on a Mac dev box that cap does not exist and cannot be tested. `FILEMAN_SVG_MAX_EMBEDDED_PIXELS` is the portable control against memory bombs — do not remove it on the assumption that `RLIMIT_AS` has it covered.
- **The embedded-pixel scan is fail-closed by necessity, and that is why two otherwise-valid constructs are rejected** (see below). resvg parses `data:` URIs with a full WHATWG-grammar parser and expands internal DTD entities inside attribute values, so a scan that only recognises a literal `data:image/…;base64,` run of text is evaded by a media-type parameter, a percent-encoded body, or an entity that splits the URI in two. Loosening either rejection re-opens the bomb.

### Rejected constructs

Two things a browser would render are deliberately refused, because they defeat the embedded-raster cap:

| Construct | Example |
|---|---|
| A `data:image/` URI in any non-canonical form | `data:image/png;charset=utf-8;base64,…` or `data:image/png,%89PNG…` |
| Any internal DTD entity declaration | `<!DOCTYPE svg [<!ENTITY p "…">]>` |

Both are refused in the worker before a child is spawned, and both are **terminal** — they never fall back to the raster path. Entity declarations are also the billion-laughs vector, so refusing them moves that check ahead of the render too. An SVG that embeds a raster in the ordinary `data:image/png;base64,…` form is unaffected.

The rasterized PNG and any refusal are memoized per renderer instance, so a bomb costs one timeout per file rather than one per requested role.

### Behavior

- Rendition roles, sizes and crop modes are inherited from `ImageRenderer` — SVG gets exactly what a raster image gets.
- Output is PNG with alpha preserved (correct for logos), regardless of the role's usual format.
- Roles larger than `FILEMAN_SVG_RASTER_BOX` are upscaled from the raster. No default role is.
- `.svgz` (gzip-compressed SVG) is **not supported** — it is refused on its magic bytes as a decompression-bomb vector.
- Content is sniffed, not trusted. A payload that is not an SVG document falls back to the raster path, so a real PNG uploaded as `logo.svg` (browsers set the content type from the extension) still gets a thumbnail. Every other refusal is terminal, and the bomb checks run *before* the sniff so a hostile document cannot be demoted to "probably a raster image" to earn that second pass.
- A bare `.svg` filename only routes here when the file is categorized as an image. Without that guard this renderer — which is registered first — would claim a large file merely named `clip.svg` away from the renderer that should handle it.
- The size cap is checked against the file on disk *before* its bytes are read into the worker, since an OOM kill is the one failure no `except` can turn into a clean skip.
- Any refusal degrades exactly like a file with no renderer: no rendition row, no exception out of the job, a logged warning.
- SVG text needs fonts on the worker. A slim container with no system fonts renders text with glyphs missing — cosmetic, not a failure.

### Backfilling existing SVGs

SVGs uploaded before this shipped have no renditions. Rebuild per file with the existing action:

```json
POST /api/fileman/file/123
{"regenerate_renditions": true}
```

## 3D model thumbnails (STL, 3MF, OBJ)

STL (binary and ASCII), 3MF and Wavefront OBJ files get the same thumbnail roles as an image:
a flat-shaded view of the model from a fixed three-quarter angle (Z up), fitted
to the frame, PNG on a transparent background. Rendering uses no GPU or OpenGL:
numpy parses the mesh, the model is projected orthographically, each triangle is
shaded by its normal against one light and drawn back to front with Pillow.

### Install

```bash
pip install django-mojo[mesh]
```

The extra adds numpy. Without it, mesh files get no renditions (the job still
completes, with a warning naming `django-mojo[mesh]`).

### Routing

`MeshRenderer` claims a file when its content type is one of `model/stl`,
`model/x.stl-binary`, `model/x.stl-ascii`, `application/sla`,
`application/vnd.ms-pki.stl`, `model/3mf` or
`application/vnd.ms-package.3dmanufacturing-3dmodel+xml`, `model/obj` or
`application/x-tgif` (Python's guess for `.obj`) — or when the name ends in
`.stl`/`.3mf`/`.obj` and the type is generic (`application/octet-stream`,
`text/plain`, `application/zip`, none). Browsers rarely send a mesh type and the
upload sniffer reports binary STL as octet-stream, ASCII STL as text and 3MF as
zip. A video or document that merely carries the suffix is never claimed.

### Isolation and caps

`renderer/mesh_raster.py` runs in the same kind of child as the SVG rasterizer:
launched by absolute path with a minimal environment (no Django, no
credentials, one BLAS thread), its own session, a wall-clock timeout, and
`RLIMIT_AS`/`RLIMIT_CPU` set before numpy is imported. The stored original is
only ever read, and a file whose recorded size is over the byte cap is never
downloaded. The child reports only its own refusal messages or an exception
type name — never text from the upload.

| Setting | Default | Bounds |
|---|---|---|
| `FILEMAN_MESH_MAX_BYTES` | `134217728` (128 MB) | file size on disk, checked before anything is read |
| `FILEMAN_MESH_MAX_TRIANGLES` | `2000000` | triangles — from the binary STL header before spawning, and while parsing every format (3MF components counted as instanced, OBJ after triangulation, each face budgeted before it is built). Vertices are capped at 3x this, 3MF components + build items at 100,000 |
| `FILEMAN_MESH_MAX_XML_BYTES` | `268435456` (256 MB) | the uncompressed 3MF model part — declared size and the actual read (zip bomb) |
| `FILEMAN_MESH_RASTER_BOX` | `512` | output canvas, both axes |
| `FILEMAN_MESH_TIMEOUT` | `60` | seconds of wall clock for the child (4M triangles render in about 5 s) |
| `FILEMAN_MESH_MEMORY_MB` | `2048` | `RLIMIT_AS` in the child — a Linux backstop; macOS cannot set it |

3MF XML that declares a DOCTYPE or any entity is refused the moment expat sees
it; no external entity is ever resolved. `<build>` item and `<component>`
transforms are applied (nesting depth 8, 100,000 object instances at most).

OBJ is recognised by a `v x y z` line in its first 64 KB of NUL-free text (a
compiled `.obj` object file is refused). Only `v` and `f` lines are read:
polygon faces are fan-triangulated, `v`, `v/vt`, `v//vn` and `v/vt/vn`
references and negative (relative) indices are accepted, and `.mtl` materials,
normals and UVs are ignored. The triangle cap counts triangles after
triangulation.

Any refusal — unrecognised format, truncated file, a cap — degrades like a file
with no renderer: no rendition row, no exception out of the job, a logged
warning. `mesh_raster.rasterize(path, max_bytes=..., max_triangles=...,
max_xml_bytes=..., box=..., timeout=..., memory_mb=...)` takes the caps as
keyword overrides, which is how the tests exercise them.

Files uploaded before this shipped have no renditions; rebuild one with
`{"regenerate_renditions": true}` as for SVG.

## Configuring renditions

Every renderer declares its roles and their options in a class-level
`default_renditions` dict. An admin can override those options — and decide
which roles run automatically on upload — through three JSON `Setting` keys,
one per media category:

| Key | Renderer | Roles |
|---|---|---|
| `FILEMAN_RENDITIONS_IMAGE` | `ImageRenderer` (and SVG via `VectorRenderer`) | `thumbnail`, `thumbnail_sm`, `thumbnail_md`, `thumbnail_lg`, `square_sm` |
| `FILEMAN_RENDITIONS_VIDEO` | `VideoRenderer` | `thumbnail`, `video_thumbnail`, `video_preview`, `video_mp4`, `video_webm` |
| `FILEMAN_RENDITIONS_DOCUMENT` | `DocumentRenderer` | `thumbnail`, `document_thumbnail`, `document_preview`, `document_pdf` |

The value is an object keyed by role, plus an optional `_automatic` list:

```json
{
  "thumbnail": {"width": 200, "height": 200},
  "video_mp4": {"crf": 24, "preset": "fast"},
  "_automatic": ["thumbnail", "video_thumbnail", "video_preview", "video_mp4", "video_webm"]
}
```

Each renderer names the key it reads in `config_category` (`"image"`,
`"video"`, `"document"`); a renderer without one keeps its class defaults
(audio today). Clearing an override means saving `{}` — `Setting` rows are
not deletable through the REST API.

- Per-role options **shallow-merge** over the class defaults: name only the
  keys you change. An absent role, key or setting means the class default,
  so an empty object `{}` is valid and changes nothing.
- `_automatic`, when present, **replaces** the renderer's automatic-role list
  (what `create_all_renditions` runs after an upload). `[]` means nothing
  runs on upload. Any declared role can still be requested explicitly through
  the `regenerate_renditions` action.
- **Scope.** A global row applies everywhere. A row scoped to a group applies
  to files whose `File.group` (or, failing that, their FileManager's group)
  is that group or one of its descendants, through the normal
  `settings.get(key, group=...)` chain. Rows may be written by anyone who can
  write `Setting` rows for that scope — the bare `groups` permission for a
  group row — which is why every numeric option is capped (below).
- The merge happens in exactly one place, `BaseRenderer.get_rendition_options`
  / `get_automatic_rendition_roles`, resolved once per renderer instance.
  Renderers never read `default_renditions` or a setting directly.

### Options per role kind

Writes are validated (`Setting.register_validator`, registered from
`FilemanConfig.ready`) on every path — REST and `Setting.set` alike. An
unknown role, an unknown option, an out-of-range number or a wrong enum is
refused with a message naming `role.option`, so a typo can never silently
fall back to the default. Group rows are validated the same way.

| Category · kind | Roles | Options |
|---|---|---|
| image | all | `width`, `height` 1–4096 · `mode` contain / crop / stretch · `format` jpeg / jpg / png / webp / gif · `quality` 1–100 (JPEG and WEBP only; PNG and GIF are lossless and ignore it) |
| video · thumbnail | `thumbnail`, `video_thumbnail` | `width`, `height` · `time_offset` `HH:MM:SS` · `format` jpg / png |
| video · transcode | `video_preview`, `video_mp4`, `video_webm` | `width`, `height` · `format` mp4 / webm · `codec` h264 / h265 · `bitrate` (`2000k`, `2M`) · `crf` 18–51 · `preset` ultrafast … slow · `duration` 1–60 s · `audio` bool |
| document · thumbnail | `thumbnail`, `document_thumbnail` | `width`, `height` · `page` 1–500 · `format` jpg / png |
| document · pdf | `document_preview`, `document_pdf` | `quality` low / medium / high · `max_pages` 1–200 |

The caps bound what one rendition job may cost: a 4096-pixel bounding box,
no encoder preset slower than `slow`, no CRF below 18, previews no longer
than 60 s, previews of at most 200 pages. The schema, the caps and the
validators live in `mojo/apps/fileman/renderer/config.py`; the role list is
always the renderer's own `default_renditions` keys, so a role added in code
is valid and visible without touching the validator.

`max_pages` is applied by Ghostscript (`-dFirstPage=1 -dLastPage=N`) during
the optimize step. It is best-effort: if Ghostscript fails or times out, the
untruncated PDF is stored and the job result names the role in `fallback=`.

### Video codecs

`format` wins. A `webm` role is always VP8 at the given `bitrate`; `codec`,
`crf` and `preset` are refused on it. An `mp4` role honors `codec`:

| codec | Encoder | Driven by | Notes |
|---|---|---|---|
| `h265` (default for `video_mp4`) | libx265 | `crf` + `preset` (`bitrate` ignored) | Tagged `hvc1` for Apple players, `yuv420p`. About half the bytes of H.264 at the same quality and **3–10× the encode time**. Plays in Safari and in Chrome/Edge with hardware decode. Firefox is not a supported player. |
| `h264` (default for `video_preview`) | libx264 | `bitrate` | The pre-1.34 `video_mp4` behavior. Plays everywhere. |

`video_mp4` defaults to H.265 (1280×720, CRF 28, preset medium) and runs on
upload. A deployment that must serve Firefox, or that cannot afford the
encode time, sets `{"video_mp4": {"codec": "h264", "bitrate": "2000k"}}` or
adds `video_webm` to `_automatic`. A host whose ffmpeg lacks `libx265` fails
the role with a bounded `failed` rendition row; there is no encoder probe.

Scaling fits the frame into the `width`×`height` box, keeps the aspect
ratio, **never upscales** (the same semantics as the image renderer's
`contain`) and rounds to even dimensions, which x264/x265 require. Thumbnails
use the same filter. The argv is built by `video.build_transcode_args` and
`video.build_thumbnail_args`, pure functions the tests assert against.

### Video engine

`FILEMAN_VIDEO_ENGINE` is a validated global-only key reserved for the
transcode backend. The only accepted value today is `"ffmpeg"`, and the
renderer does not read it yet. It exists so that a managed service (AWS
MediaConvert) can be added later as a second engine behind the same switch
without changing the settings an admin already has.

### Describing the options to a UI

`GET /api/fileman/renditions/options` (any of `manage_settings`,
`manage_files`, `files`, `groups`) returns, per category: the setting `key`,
the class `defaults`, the `automatic_default` list, the global **database**
`override` (or `null` — a deployment-file value is deliberately not reported,
because an admin cannot clear it), the merged `effective` options and
automatic list, each role's `role_kinds`, the `fields` and enum `choices`
per kind, and the numeric `limits`. It is read-only: writes are ordinary
`Setting` rows through `/api/settings`. See the
[REST reference](../../web_developer/fileman/renditions.md).

### Custom roles from application code

A role the renderer does not declare is honoured when the calling code passes
its own options:

```python
from mojo.apps.fileman import renderer

renderer.create_rendition(file, "banner", {
    "width": 1200, "height": 400, "mode": "contain", "format": "webp"})
```

The options are the caller's only. No class default and no
`FILEMAN_RENDITIONS_*` row applies, and they are not validated or checked
against the caps above, so never pass request values through unchecked. With
no options, or an empty dict, an undeclared role is refused: a warning is
logged and `None` is returned. Image and SVG files render to the given size; a
custom role on a video is always a transcode and on an audio file always a
conversion; document files accept declared roles only.

The role name is used verbatim in the storage key. Use a plain slug of
letters, digits, `_` and `-`; never build it from request input.

A custom role is never created on upload. `regenerate_renditions` deletes a
custom role's rendition (when the role is named, and on a full regenerate) and
cannot rebuild it, because it passes no options. The application gets no
signal when that happens (a named role only shows as `skipped=undeclared-role`
in the job's log line): the rendition is simply missing the next time it is
looked up. Code that
depends on a custom rendition must check that it exists and create it again
from application code when it does not. Before re-creating a role that already
has a completed rendition, delete the old row, or the file ends up with two
rows for one role.

**Compatibility.** Through 1.33.1 an undeclared role rendered, with or without
options (never on document files). 1.34.0 refused every undeclared role. From
the release after 1.34.0 an undeclared role works again when options are
passed. Code that relied on an undeclared role with no options must pass them,
or declare the role (below).

## Adding a new rendition role

1. Add the role constant to `RenditionRole` in `renderer/base.py`.
2. Add an entry to the matching renderer's `default_renditions` mapping with its options (dimensions, bitrate, format, etc.). Every option you declare must be one the role kind's schema in `renderer/config.py` accepts, or an admin cannot override it; extend the schema there if the role needs a new option.
3. Extend the renderer's `create_rendition` dispatch if the role needs custom handling. Returning `None` fails the job unless the renderer called `mark_skipped` (see [Job results](#job-results)). `create_rendition` gets its options from `self.resolve_rendition_options(role, options)`, which puts the caller's options on top of the role's merged ones; `self.get_rendition_options(role)` stays the accessor for the merged options alone. Never read `default_renditions` directly, or the admin override does not apply. Store the output at `self.rendition_storage_path(filename, role)`, passing the row's `filename`; never build a storage path from the display name alone, or same-named files share one copy (see [Storage layout](#storage-layout)).
4. No model migration is needed — `FileRendition.role` is a free-form string field.

Existing files can be backfilled via the `regenerate_renditions` action (per-file) or a one-off management script that iterates `File.objects.filter(upload_status="completed")` and calls `file.publish_regenerate_renditions(roles=[NEW_ROLE])`.

## Edge cases

| Scenario | Behavior |
|---|---|
| ffmpeg missing on worker | The dependency check logs a warning. Each attempted ffmpeg role is recorded as failed and the rendition job fails. |
| `resvg-py` missing on worker | SVG renditions are skipped with a warning naming `django-mojo[svg]`. The job completes with `skipped=extra-missing`; other files are unaffected. |
| numpy missing on worker | STL/3MF/OBJ renditions are skipped with a warning naming `django-mojo[mesh]`. The job completes with `skipped=extra-missing`. |
| Malformed, truncated or oversized STL/3MF/OBJ | Refused in the parent or the child. No rendition row, no exception out of the job (`skipped=refused`). |
| Malicious or malformed SVG | Refused by one of the five caps. No rendition row, no exception out of the job (`skipped=refused`). |
| File deleted before job runs | Handler catches `DoesNotExist`, returns `"completed:skipped=file-missing"`. |
| Client reads file before renditions ready | `renditions` map is empty `{}`. Client should poll or re-fetch. |
| Two files with the same name in one location | Each has its own renditions under its storage name. Rows made before maestro #12694 may still share one copy; see [Finding and repairing affected files](#finding-and-repairing-affected-files). |
| Same file completed twice quickly | Idempotency key collapses to one job; even if executed, renderer skips existing roles. |
| Converter times out or exits unsuccessfully | The failed role is recorded with a bounded diagnostic, remaining roles continue, and the job fails after the batch. Rerun via `regenerate_renditions`. |
| Corrupt or unreadable image | Each role is recorded as failed and the job fails. |
| The downloaded copy of an SVG or 3D file disappears before it is read | Each role is recorded as failed and the job fails. It is not a refusal. |
| Storage backend unavailable during rendition | Each affected role is recorded as failed and the job fails. Rerun via `regenerate_renditions`. |

## Developer utilities

- `File.publish_renditions()` — enqueue the default-renditions job for this file.
- `File.publish_regenerate_renditions(roles=None)` — enqueue regenerate with optional role filter.
- `renderer.create_all_renditions(file)` — synchronous creation (use only in tests / scripts).
