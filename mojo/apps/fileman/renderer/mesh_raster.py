"""STL / 3MF / OBJ -> PNG rasterization, isolated in a subprocess (maestro #12347).

A 3D print file is a binary or XML document written by whoever uploaded it.
This module turns one into a still thumbnail without a GPU or OpenGL, behind
the same boundary the SVG rasterizer uses (`svg_raster.py`, #617).

Two halves live here:

  * The PARENT half (`sniff_format`, `rasterize`) runs inside the worker with
    Django available. It applies the input caps and spawns the child.
  * The CHILD half (`_child_main`) runs in a bare interpreter with no Django,
    no ORM and no credentials. It reads the file whose path it is given and
    writes a PNG to stdout, and nothing else.

The child is launched by ABSOLUTE PATH, never `python -m ...`, for the reason
`svg_raster.py` explains: `-m` imports `mojo/__init__.py`, which needs Django
settings. Every `mojo.*` import in this file therefore sits inside a function.

Rendering: numpy parses the mesh, normals are recomputed from the vertices,
the model is rotated to a fixed three-quarter view (Z up, as slicers use),
projected orthographically, flat-shaded against one light, sorted back to
front and drawn with Pillow on a transparent canvas (painter's algorithm).

Caps, each covering what the others miss:

  1. max input bytes           - checked on disk before anything is read
  2. max triangles             - checked from the binary STL header before
                                 spawning, and again while parsing every format;
                                 vertices are capped at 3x the triangle cap and
                                 3MF components/build items at 100,000
  3. 3MF uncompressed XML cap  - a zip entry's declared size is checked, and
                                 the read itself is bounded (zip bomb)
  4. XML refusals              - expat stops on any DOCTYPE or ENTITY
                                 declaration; no external entity is resolved
  5. fixed output box          - the canvas size never depends on the input
  6. wall-clock timeout        - the parent kills the child's session
  7. RLIMIT_AS / RLIMIT_CPU    - set in the child before numpy is imported
                                 (Linux enforces RLIMIT_AS; macOS cannot)

Requires numpy — the `django-mojo[mesh]` extra. Without it, mesh files simply
get no renditions.

See docs/django_developer/fileman/renditions.md.
"""

import os
import re
import struct
import sys


# Content types that route to this rasterizer.
STL_CONTENT_TYPES = (
    "model/stl",
    "model/x.stl-binary",
    "model/x.stl-ascii",
    "application/sla",
    "application/vnd.ms-pki.stl",
    "application/x-navistyle",
)
THREEMF_CONTENT_TYPES = (
    "model/3mf",
    "application/vnd.ms-package.3dmanufacturing-3dmodel+xml",
)
OBJ_CONTENT_TYPES = (
    "model/obj",
    "application/x-tgif",   # what Python's mimetypes guesses for .obj
)
MESH_CONTENT_TYPES = STL_CONTENT_TYPES + THREEMF_CONTENT_TYPES + OBJ_CONTENT_TYPES
MESH_EXTENSIONS = (".stl", ".3mf", ".obj")

# Defaults for the caps. Each is overridable by the matching setting, and by a
# keyword argument to `rasterize()`.
DEFAULT_MAX_BYTES = 134217728        # 128 MB on disk (2M binary triangles = ~100 MB)
DEFAULT_MAX_TRIANGLES = 2000000
DEFAULT_MAX_XML_BYTES = 268435456    # 256 MB uncompressed 3MF model XML
DEFAULT_RASTER_BOX = 512             # px, both width and height
DEFAULT_TIMEOUT = 60                 # seconds of wall clock for the child
DEFAULT_MEMORY_MB = 2048             # RLIMIT_AS ceiling inside the child

STL_BINARY = "stl-binary"
STL_ASCII = "stl-ascii"
THREEMF = "3mf"
OBJ = "obj"

# How much of a text file is read to recognise Wavefront OBJ.
OBJ_SNIFF_BYTES = 65536

# 3MF nesting limit for <component> references.
_MAX_COMPONENT_DEPTH = 8
# Total object instances a 3MF build may expand to (self-referencing fan-out).
_MAX_COMPONENT_EXPANSIONS = 100000


_OBJ_VERTEX_RE = re.compile(rb"(?m)^[ \t]*v[ \t]+[-+.\d]")


class MeshRasterError(Exception):
    """A mesh rasterization was refused or failed. Always terminal."""


def _setting(name, default):
    """Read a cap from settings, falling back to the module default."""
    try:
        from mojo.helpers.settings import settings
        value = settings.get(name, default)
    except Exception:
        return default
    try:
        value = int(value)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def max_input_bytes():
    """The input cap, for callers that must check a size before reading bytes."""
    return _setting("FILEMAN_MESH_MAX_BYTES", DEFAULT_MAX_BYTES)


def sniff_format(path):
    """Return (format, binary_triangle_count) for a mesh file, or raise.

    A binary STL is recognised by its size identity (84-byte header + count +
    50 bytes per triangle) before the `solid` keyword, because many binary
    exporters also write `solid` at the start of the 80-byte header.
    """
    size = os.path.getsize(path)
    with open(path, "rb") as fh:
        head = fh.read(84)
    if len(head) >= 4 and head[:4] == b"PK\x03\x04":
        return THREEMF, None
    if len(head) == 84:
        count = struct.unpack("<I", head[80:84])[0]
        if size == 84 + 50 * count:
            return STL_BINARY, count
    if head.lstrip()[:5].lower() == b"solid":
        return STL_ASCII, None
    # Wavefront OBJ has no magic: accept text whose head holds a geometric
    # vertex line and nothing binary. A compiled `.obj` object file fails here.
    with open(path, "rb") as fh:
        text_head = fh.read(OBJ_SNIFF_BYTES)
    if b"\x00" not in text_head and _OBJ_VERTEX_RE.search(text_head):
        return OBJ, None
    raise MeshRasterError("not a recognised STL, 3MF or OBJ file")


def rasterize(path, max_bytes=None, max_triangles=None, max_xml_bytes=None,
              box=None, timeout=None, memory_mb=None):
    """Rasterize the mesh file at `path` to PNG bytes in an isolated child.

    Caps default to the FILEMAN_MESH_* settings; keyword arguments override
    them (the test seam — no settings mutation needed). Raises MeshRasterError
    on any refusal, timeout or child failure.
    """
    import subprocess

    max_bytes = max_bytes or max_input_bytes()
    max_triangles = max_triangles or _setting("FILEMAN_MESH_MAX_TRIANGLES", DEFAULT_MAX_TRIANGLES)
    max_xml_bytes = max_xml_bytes or _setting("FILEMAN_MESH_MAX_XML_BYTES", DEFAULT_MAX_XML_BYTES)
    box = box or _setting("FILEMAN_MESH_RASTER_BOX", DEFAULT_RASTER_BOX)
    timeout = timeout or _setting("FILEMAN_MESH_TIMEOUT", DEFAULT_TIMEOUT)
    memory_mb = memory_mb or _setting("FILEMAN_MESH_MEMORY_MB", DEFAULT_MEMORY_MB)

    try:
        size = os.path.getsize(path)
    except OSError:
        raise MeshRasterError("mesh file is unreadable")
    if size == 0:
        raise MeshRasterError("empty file")
    if size > max_bytes:
        raise MeshRasterError("mesh is %d bytes, over the %d byte limit" % (size, max_bytes))

    fmt, count = sniff_format(path)
    if count is not None:
        if count == 0:
            raise MeshRasterError("stl has no triangles")
        if count > max_triangles:
            raise MeshRasterError(
                "stl has %d triangles, over the %d triangle limit" % (count, max_triangles))

    from importlib import util as importlib_util
    if importlib_util.find_spec("numpy") is None:
        raise MeshRasterError("mesh rasterization requires numpy — install django-mojo[mesh]")

    # A minimal environment on purpose: the child needs none of the worker's
    # database or cloud credentials. One BLAS/OpenMP thread keeps numpy from
    # reserving per-thread arenas that would trip RLIMIT_AS on import.
    child_env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/tmp"),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "OMP_NUM_THREADS": "1",
        "OPENBLAS_NUM_THREADS": "1",
        "MKL_NUM_THREADS": "1",
    }

    try:
        proc = subprocess.run(
            [sys.executable, os.path.abspath(__file__), os.path.abspath(path), fmt,
             str(box), str(memory_mb), str(timeout), str(max_triangles), str(max_xml_bytes)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout,
            start_new_session=True,
            env=child_env,
        )
    except subprocess.TimeoutExpired:
        raise MeshRasterError("mesh rasterization exceeded %ds and was killed" % timeout)
    except Exception as e:
        raise MeshRasterError("failed to spawn mesh rasterizer: %s" % str(e)[:200])

    if proc.returncode != 0 or not proc.stdout:
        detail = (proc.stderr or b"").decode("utf-8", errors="replace").strip()[-200:]
        raise MeshRasterError("mesh rasterizer failed (rc=%s): %s" % (proc.returncode, detail))
    return proc.stdout


# ---------------------------------------------------------------------------
# Child half — numpy and Pillow only, no Django.
# ---------------------------------------------------------------------------

class _ChildError(Exception):
    pass


def _parse_stl_binary(path, max_triangles):
    import numpy as np

    with open(path, "rb") as fh:
        fh.seek(80)
        count = struct.unpack("<I", fh.read(4))[0]
        if count == 0:
            raise _ChildError("stl has no triangles")
        if count > max_triangles:
            raise _ChildError("stl has %d triangles, over the limit" % count)
        record = np.dtype([("normal", "<f4", (3,)), ("v", "<f4", (3, 3)), ("attr", "<u2")])
        data = np.fromfile(fh, dtype=record, count=count)
    if len(data) != count:
        raise _ChildError("stl is truncated")
    return data["v"].astype(np.float64)


def _parse_stl_ascii(path, max_triangles):
    import re
    import numpy as np

    # Bounded, unnested token pattern: a nested `\d+\.?\d*` backtracks
    # catastrophically on long digit runs (an 8 KB file held a worker for the
    # whole timeout). float conversion below validates the token.
    number = r"([-+]?[0-9.]{1,40}(?:[eE][-+]?[0-9]{1,4})?)"
    vertex_re = re.compile((r"vertex\s+%s\s+%s\s+%s" % (number, number, number)).encode(), re.IGNORECASE)
    with open(path, "rb") as fh:
        data = fh.read()
    coords = []
    limit = max_triangles * 3
    for match in vertex_re.finditer(data):
        coords.append(match.groups())
        if len(coords) > limit:
            raise _ChildError("stl has more than %d triangles" % max_triangles)
    if not coords or len(coords) % 3:
        raise _ChildError("ascii stl has no complete facets")
    try:
        return np.array(coords, dtype=np.float64).reshape(-1, 3, 3)
    except ValueError:
        raise _ChildError("ascii stl has a non-numeric vertex")


def _parse_obj(path, max_triangles):
    """Wavefront OBJ: `v` and `f` lines only; materials, normals, UVs ignored.

    Faces may be polygons (fan-triangulated), use `v`, `v/vt`, `v//vn` or
    `v/vt/vn` references, and negative (relative) indices.
    """
    import numpy as np

    vertices = []
    faces = []
    with open(path, "rb") as fh:
        for raw in fh:
            line = raw.strip()
            if line.startswith(b"v ") or line.startswith(b"v\t"):
                parts = line.split()
                if len(parts) < 4:
                    raise _ChildError("obj vertex has fewer than 3 coordinates")
                vertices.append(parts[1:4])
                if len(vertices) > 3 * max_triangles:
                    raise _ChildError("obj has too many vertices")
            elif line.startswith(b"f ") or line.startswith(b"f\t"):
                refs = line.split()[1:]
                if len(refs) < 3:
                    raise _ChildError("obj face has fewer than 3 vertices")
                # Budget the face before building it: one huge `f` line must
                # not allocate its whole index list first.
                if len(faces) + len(refs) - 2 > max_triangles:
                    raise _ChildError("obj has more than %d triangles" % max_triangles)
                count = len(vertices)
                indices = []
                for ref in refs:
                    try:
                        index = int(ref.split(b"/", 1)[0])
                    except ValueError:
                        raise _ChildError("obj face has a non-numeric vertex reference")
                    if index < 0:
                        index += count       # -1 is the latest vertex
                    else:
                        index -= 1           # OBJ is 1-based
                    if index < 0 or index >= count:
                        raise _ChildError("obj face references a missing vertex")
                    indices.append(index)
                if len(faces) + len(indices) - 2 > max_triangles:
                    raise _ChildError("obj has more than %d triangles" % max_triangles)
                first = indices[0]
                for i in range(1, len(indices) - 1):
                    faces.append((first, indices[i], indices[i + 1]))
    if not faces:
        raise _ChildError("obj has no faces")
    try:
        v = np.array(vertices, dtype=np.float64)
    except ValueError:
        raise _ChildError("obj vertex has non-numeric coordinates")
    return v[np.array(faces, dtype=np.int64)]


def _matrix(text):
    """A 3MF transform: 12 numbers, row-major 4x3 -> a 4x4 affine matrix."""
    import numpy as np

    try:
        values = [float(v) for v in (text or "").split()]
    except ValueError:
        raise _ChildError("3mf transform is not numeric")
    if len(values) != 12:
        return np.eye(4)
    m = np.eye(4)
    m[:3, :3] = np.array(values[:9]).reshape(3, 3)
    m[3, :3] = values[9:12]
    return m


class _BoundedReader:
    """A read() that refuses to return more than `limit` bytes in total."""

    def __init__(self, fh, limit):
        self.fh = fh
        self.limit = limit
        self.total = 0

    def read(self, size=-1):
        chunk = self.fh.read(65536 if size is None or size < 0 else size)
        self.total += len(chunk)
        if self.total > self.limit:
            raise _ChildError("3mf model part is over the uncompressed size limit")
        return chunk


def _parse_3mf(path, max_triangles, max_xml_bytes):
    import zipfile
    from xml.parsers import expat
    import numpy as np

    try:
        archive = zipfile.ZipFile(path)
    except zipfile.BadZipFile:
        raise _ChildError("3mf is not a valid zip archive")

    objects = {}
    build = []
    state = {"id": None, "vertices": [], "triangles": [], "components": [], "total": 0,
             "vertex_total": 0, "references": 0}

    def reference():
        # Components and build items are the fan-out inputs; cap them as
        # they are parsed so neither the lists nor their matrices can grow.
        state["references"] += 1
        if state["references"] > _MAX_COMPONENT_EXPANSIONS:
            raise _ChildError("3mf has too many components or build items")

    def refuse(*_args):
        raise _ChildError("3mf model declares a DTD or entity")

    def start(tag, attrs):
        name = tag.rsplit("}", 1)[-1]
        if name == "vertex":
            if state["id"] is not None:
                state["vertices"].append((attrs.get("x"), attrs.get("y"), attrs.get("z")))
                state["vertex_total"] += 1
                if state["vertex_total"] > 3 * max_triangles:
                    raise _ChildError("3mf has too many vertices")
        elif name == "triangle":
            if state["id"] is not None:
                state["triangles"].append((attrs.get("v1"), attrs.get("v2"), attrs.get("v3")))
                state["total"] += 1
                if state["total"] > max_triangles:
                    raise _ChildError("3mf has more than %d triangles" % max_triangles)
        elif name == "object":
            state.update(id=attrs.get("id"), vertices=[], triangles=[], components=[])
        elif name == "component":
            if state["id"] is not None:
                reference()
                state["components"].append((attrs.get("objectid"), _matrix(attrs.get("transform"))))
        elif name == "item":
            reference()
            build.append((attrs.get("objectid"), _matrix(attrs.get("transform"))))

    def end(tag):
        if tag.rsplit("}", 1)[-1] != "object" or state["id"] is None:
            return
        mesh = None
        if state["triangles"]:
            try:
                v = np.array(state["vertices"], dtype=np.float64).reshape(-1, 3)
                t = np.array(state["triangles"], dtype=np.int64).reshape(-1, 3)
            except (TypeError, ValueError):
                raise _ChildError("3mf mesh has missing or non-numeric values")
            if t.min() < 0 or t.max() >= len(v):
                raise _ChildError("3mf triangle references a missing vertex")
            mesh = v[t]
        objects[state["id"]] = (mesh, state["components"])
        state.update(id=None, vertices=[], triangles=[], components=[])

    # expat directly, so a DOCTYPE or ENTITY anywhere stops the parse the
    # moment it is declared; expat never resolves external entities.
    parser = expat.ParserCreate(namespace_separator="}")
    parser.StartDoctypeDeclHandler = refuse
    parser.EntityDeclHandler = refuse
    parser.StartElementHandler = start
    parser.EndElementHandler = end

    with archive:
        names = archive.namelist()
        entry = "3D/3dmodel.model" if "3D/3dmodel.model" in names else None
        if entry is None:
            entry = next((n for n in names if n.lower().startswith("3d/") and n.lower().endswith(".model")), None)
        if entry is None:
            raise _ChildError("3mf has no 3D model part")
        if archive.getinfo(entry).file_size > max_xml_bytes:
            raise _ChildError("3mf model part is over the uncompressed size limit")
        with archive.open(entry) as fh:
            try:
                parser.ParseFile(_BoundedReader(fh, max_xml_bytes))
            except expat.ExpatError:
                raise _ChildError("3mf model is not well-formed XML")

    produced = [0]
    calls = [0]

    def expand(object_id, transform, depth):
        # Components can reference one object many times at every level, so
        # the triangle cap is enforced as instances are produced, not after.
        # Every visit counts, including ones that resolve to nothing: the
        # caller already paid a matrix multiply to make it.
        calls[0] += 1
        if calls[0] > _MAX_COMPONENT_EXPANSIONS:
            raise _ChildError("3mf component graph is too large")
        if depth > _MAX_COMPONENT_DEPTH or object_id not in objects:
            return []
        mesh, comps = objects[object_id]
        parts = []
        if mesh is not None:
            produced[0] += len(mesh)
            if produced[0] > max_triangles:
                raise _ChildError("3mf has more than %d triangles" % max_triangles)
            flat = np.c_[mesh.reshape(-1, 3), np.ones(len(mesh) * 3)] @ transform
            parts.append(flat[:, :3].reshape(-1, 3, 3))
        for child_id, child_transform in comps:
            parts.extend(expand(child_id, child_transform @ transform, depth + 1))
        return parts

    roots = build or [(object_id, np.eye(4)) for object_id in objects]
    parts = []
    for object_id, transform in roots:
        parts.extend(expand(object_id, transform, 0))
    parts = [p for p in parts if len(p)]
    if not parts:
        raise _ChildError("3mf has no triangles")
    return np.concatenate(parts)


def _render(tris, box):
    """Flat-shaded orthographic three-quarter view of (N, 3, 3) triangles."""
    import numpy as np
    from PIL import Image, ImageDraw

    tris = tris[np.isfinite(tris).all(axis=(1, 2))]
    if not len(tris):
        raise _ChildError("mesh has no finite triangles")

    # Fixed three-quarter view: spin 45 degrees about Z (up), then tip the
    # model so Z maps to screen-up seen from 30 degrees above the horizon.
    # Rows of `view` give screen x, screen y (up) and depth (toward camera);
    # a pure rotation, so the image is never mirrored.
    yaw, pitch = np.radians(-45.0), np.radians(-60.0)
    rz = np.array([[np.cos(yaw), -np.sin(yaw), 0], [np.sin(yaw), np.cos(yaw), 0], [0, 0, 1]])
    rx = np.array([[1, 0, 0], [0, np.cos(pitch), -np.sin(pitch)], [0, np.sin(pitch), np.cos(pitch)]])
    view = rx @ rz
    pts = tris.reshape(-1, 3) @ view.T
    pts = pts.reshape(-1, 3, 3)

    normals = np.cross(pts[:, 1] - pts[:, 0], pts[:, 2] - pts[:, 0])
    lengths = np.linalg.norm(normals, axis=1)
    keep = lengths > 0
    pts, normals, lengths = pts[keep], normals[keep], lengths[keep]
    if not len(pts):
        raise _ChildError("mesh has only degenerate triangles")
    normals = normals / lengths[:, None]

    light = np.array([-0.4, 0.5, 0.75])
    light = light / np.linalg.norm(light)
    # abs(): winding in uploaded files is unreliable, so light both sides.
    shade = 0.35 + 0.65 * np.abs(normals @ light)

    xy = pts[:, :, :2]
    lo = xy.reshape(-1, 2).min(axis=0)
    hi = xy.reshape(-1, 2).max(axis=0)
    span = float(max(hi[0] - lo[0], hi[1] - lo[1]))
    if not np.isfinite(span) or span <= 0:
        raise _ChildError("mesh has no extent")
    margin = box * 0.05
    scale = (box - 2 * margin) / span
    offset = (box - (hi - lo) * scale) / 2.0
    screen = (xy - lo) * scale + offset
    screen[:, :, 1] = box - screen[:, :, 1]   # image y grows downward

    # Painter's algorithm: larger depth = nearer the camera, drawn last.
    order = np.argsort(pts[:, :, 2].mean(axis=1), kind="stable")
    base = np.array([150, 170, 195], dtype=np.float64)
    colors = np.clip(base[None, :] * shade[:, None], 0, 255).astype(np.uint8)

    image = Image.new("RGBA", (box, box), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    coords = screen[order].tolist()
    fills = [tuple(c) + (255,) for c in colors[order].tolist()]
    polygon = draw.polygon
    for tri, fill in zip(coords, fills):
        polygon([tuple(p) for p in tri], fill=fill, outline=fill)
    return image


def _child_main():
    """Bare-interpreter entry point: mesh path in argv, PNG on stdout."""
    if sys.path and sys.path[0] == os.path.dirname(os.path.abspath(__file__)):
        sys.path.pop(0)

    path = sys.argv[1]
    fmt = sys.argv[2]
    box = int(sys.argv[3])
    memory_mb = int(sys.argv[4])
    cpu_seconds = int(sys.argv[5])
    max_triangles = int(sys.argv[6])
    max_xml_bytes = int(sys.argv[7])

    try:
        import resource

        def _limit(what, target, label):
            try:
                soft, hard = resource.getrlimit(what)
                if hard != resource.RLIM_INFINITY:
                    target = min(target, hard)
                resource.setrlimit(what, (target, hard))
            except Exception as e:
                sys.stderr.write("warning: could not set %s: %s\n" % (label, e))

        _limit(resource.RLIMIT_AS, memory_mb * 1024 * 1024, "RLIMIT_AS")
        _limit(resource.RLIMIT_CPU, cpu_seconds, "RLIMIT_CPU")
    except ImportError:
        pass

    try:
        if fmt == STL_BINARY:
            tris = _parse_stl_binary(path, max_triangles)
        elif fmt == STL_ASCII:
            tris = _parse_stl_ascii(path, max_triangles)
        elif fmt == OBJ:
            tris = _parse_obj(path, max_triangles)
        elif fmt == THREEMF:
            tris = _parse_3mf(path, max_triangles, max_xml_bytes)
        else:
            raise _ChildError("unknown mesh format")
        image = _render(tris, box)
    except _ChildError as e:
        sys.stderr.write("%s\n" % str(e)[:200])
        return 1

    import io
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    sys.stdout.buffer.write(buffer.getvalue())
    sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(_child_main())
    except Exception as e:
        # Exception type only: an unexpected exception's message can quote
        # uploaded text, and stderr reaches the worker's log. Expected
        # refusals are _ChildError, whose messages are ours.
        sys.stderr.write("%s\n" % type(e).__name__)
        sys.exit(1)
