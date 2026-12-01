"""STL / 3MF / OBJ thumbnails through the isolated mesh rasterizer (maestro #12347).

Covers:
  - Binary STL, ASCII STL, 3MF and OBJ each produce a PNG thumbnail; the stored
    original is untouched.
  - A malformed file produces no rendition and raises nothing.
  - Oversized input is refused by the byte and triangle caps.
  - 3MF XML with a DTD/entity is refused.
  - Renderer selection: a .stl suffix never claims a non-mesh type.

Caps are lowered through `rasterize()` keyword arguments, never settings.
"""

TESTIT_TIER = "extended"
import io
import os
import struct
import tempfile
import zipfile
from testit import helpers as th
from testit.helpers import assert_true, assert_eq

TEST_USER = "fileman_mesh_user"
TEST_PWORD = "fileman##mojo99"

# A unit tetrahedron, outward winding.
TET_VERTS = [(0, 0, 0), (10, 0, 0), (0, 10, 0), (0, 0, 10)]
TET_FACES = [(0, 2, 1), (0, 1, 3), (1, 2, 3), (0, 3, 2)]


def _tet_triangles():
    return [tuple(TET_VERTS[i] for i in face) for face in TET_FACES]


def binary_stl(triangles=None, header=b"solid exported-by-a-binary-writer"):
    triangles = triangles if triangles is not None else _tet_triangles()
    out = io.BytesIO()
    out.write(header.ljust(80, b" ")[:80])
    out.write(struct.pack("<I", len(triangles)))
    for tri in triangles:
        out.write(struct.pack("<3f", 0, 0, 0))
        for vertex in tri:
            out.write(struct.pack("<3f", *vertex))
        out.write(struct.pack("<H", 0))
    return out.getvalue()


def ascii_stl():
    lines = ["solid tet"]
    for tri in _tet_triangles():
        lines.append(" facet normal 0 0 0")
        lines.append("  outer loop")
        lines.extend("   vertex %g %g %g" % vertex for vertex in tri)
        lines.append("  endloop")
        lines.append(" endfacet")
    lines.append("endsolid tet")
    return ("\n".join(lines) + "\n").encode()


# A cube: quad faces (fan-triangulated), every face-reference syntax, negative
# indices, and material/normal/UV lines the parser must ignore.
OBJ_CUBE = b"""mtllib cube.mtl
# cube
o cube
v -1 -1 -1
v 1 -1 -1
v 1 1 -1
v -1 1 -1
v -1 -1 1
v 1 -1 1
v 1 1 1
v -1 1 1
vt 0 0
vn 0 0 1
usemtl grey
f 1/1/1 4/1/1 3/1/1 2/1/1
f 5//1 6//1 7//1 8//1
f 1/1 2/1 6/1 5/1
f -7 -6 -2 -3
f 3 4 8 7
f 4 1 5 8
"""


def threemf(model_xml=None):
    if model_xml is None:
        verts = "".join('<vertex x="%g" y="%g" z="%g"/>' % v for v in TET_VERTS)
        faces = "".join('<triangle v1="%d" v2="%d" v3="%d"/>' % f for f in TET_FACES)
        model_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">'
            '<resources><object id="1" type="model"><mesh>'
            '<vertices>%s</vertices><triangles>%s</triangles>'
            '</mesh></object>'
            '<object id="2" type="model"><components>'
            '<component objectid="1" transform="1 0 0 0 1 0 0 0 1 20 0 0"/>'
            '</components></object></resources>'
            '<build><item objectid="1"/><item objectid="2"/></build></model>'
        ) % (verts, faces)
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("3D/3dmodel.model", model_xml)
    return out.getvalue()


def _write_temp(data, suffix):
    fd, path = tempfile.mkstemp(suffix=suffix, prefix="mojo_mesh_test_")
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    return path


def _refusal(path, **caps):
    from mojo.apps.fileman.renderer import mesh_raster
    try:
        mesh_raster.rasterize(path, **caps)
    except mesh_raster.MeshRasterError as e:
        return e
    return None


def _make_file(opts, filename, data, content_type):
    from mojo.apps.fileman.models import FileManager, File

    fm = FileManager.objects.get(pk=opts.fm_id)
    f = File(filename=filename, content_type=content_type, file_size=len(data),
             file_manager=fm, user=opts.user)
    f.generate_storage_filename()
    f.save()
    full_path = os.path.join(opts.tmpdir, f.storage_file_path.lstrip("/"))
    os.makedirs(os.path.dirname(full_path) or opts.tmpdir, exist_ok=True)
    with open(full_path, "wb") as fh:
        fh.write(data)
    f.mark_as_completed(commit=True)
    return f


def _run_renditions(f):
    from mojo.apps.fileman import asyncjobs
    from mojo.apps.jobs.models import Job

    job = Job.objects.filter(idempotency_key=f"renditions:{f.id}").first()
    assert_true(job is not None, f"a rendition job should exist for file {f.id}")
    return asyncjobs.process_file_renditions(job)


def _assert_thumbnail(opts, f, data):
    from PIL import Image
    from mojo.apps.fileman.models import FileRendition

    thumb = FileRendition.objects.filter(original_file=f, role="thumbnail").first()
    assert_true(thumb is not None, f"{f.filename} should produce a thumbnail rendition")
    assert_eq(thumb.content_type, "image/png", f"mesh thumbnail should be PNG, got {thumb.content_type}")
    full_path = os.path.join(opts.tmpdir, thumb.storage_path.lstrip("/"))
    with open(full_path, "rb") as fh:
        img = Image.open(io.BytesIO(fh.read()))
        img.load()
    assert_eq(img.format, "PNG", f"stored thumbnail should decode as PNG, got {img.format}")
    assert_true(img.width <= 150 and img.height <= 150, f"thumbnail should fit 150x150, got {img.size}")
    alpha = img.convert("RGBA").getchannel("A").getextrema()
    assert_eq(alpha, (0, 255), f"thumbnail should have a transparent background and a drawn model, got {alpha}")

    original = os.path.join(opts.tmpdir, f.storage_file_path.lstrip("/"))
    with open(original, "rb") as fh:
        assert_eq(fh.read(), data, "the stored original must be byte-identical")


@th.django_unit_setup()
def setup_mesh_renditions(opts):
    from mojo.apps.account.models import User
    from mojo.apps.fileman.models import FileManager, File

    user = User.objects.filter(username=TEST_USER).last()
    if user is None:
        user = User(username=TEST_USER, email=f"{TEST_USER}@example.com")
        user.save()
    user.is_email_verified = True
    user.save_password(TEST_PWORD)
    user.add_permission(["view_fileman", "manage_files"])
    user.save()
    opts.user = user

    opts.tmpdir = tempfile.mkdtemp(prefix="mojo_fileman_mesh_")
    fm = FileManager.objects.filter(name="test_fileman_mesh_fm", user=user).first()
    if fm is None:
        fm = FileManager(name="test_fileman_mesh_fm", backend_type="file", backend_url="file://",
                         user=user, is_active=True, is_default=False)
        fm.save()
    fm.backend_url = "file://"
    fm.is_active = True
    fm.save()
    fm.set_setting("base_path", opts.tmpdir)
    fm.save(update_fields=["mojo_secrets", "modified"])
    opts.fm_id = fm.pk

    # Long-lived database: clear our own rows before creating them.
    File.objects.filter(user=user).delete()


@th.django_unit_test("mesh: binary STL produces a PNG thumbnail")
def test_binary_stl_thumbnail(opts):
    data = binary_stl()
    f = _make_file(opts, "part.stl", data, "model/stl")
    result = _run_renditions(f)
    assert_true(result.startswith("completed:"), f"handler should complete, got {result}")
    _assert_thumbnail(opts, f, data)


@th.django_unit_test("mesh: ASCII STL sniffed as text/plain produces a PNG thumbnail")
def test_ascii_stl_thumbnail(opts):
    data = ascii_stl()
    f = _make_file(opts, "part_ascii.stl", data, "text/plain")
    _run_renditions(f)
    _assert_thumbnail(opts, f, data)


@th.django_unit_test("mesh: 3MF with build items and components produces a PNG thumbnail")
def test_3mf_thumbnail(opts):
    data = threemf()
    f = _make_file(opts, "plate.3mf", data, "model/3mf")
    _run_renditions(f)
    _assert_thumbnail(opts, f, data)


@th.django_unit_test("mesh: OBJ with quads, v/vt/vn and negative indices produces a PNG thumbnail")
def test_obj_thumbnail(opts):
    f = _make_file(opts, "cube.obj", OBJ_CUBE, "application/octet-stream")
    _run_renditions(f)
    _assert_thumbnail(opts, f, OBJ_CUBE)


@th.django_unit_test("mesh: a malformed file gets no rendition and raises nothing")
def test_malformed_file_no_rendition(opts):
    from mojo.apps.fileman.models import FileRendition

    for name, data, content_type in (
        ("broken.stl", b"\x00\x01garbage that is neither binary nor ascii stl", "application/octet-stream"),
        ("truncated.stl", binary_stl()[:-30], "model/stl"),
        ("broken.3mf", b"PK\x03\x04 not really a zip", "model/3mf"),
        ("empty_model.3mf", threemf("<model><resources></resources></model>"), "model/3mf"),
        ("compiled.obj", b"\x7fELF\x02\x01\x01\x00 not a wavefront file", "application/octet-stream"),
        ("bad_index.obj", b"v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 9\n", "text/plain"),
        ("no_faces.obj", b"v 0 0 0\nv 1 0 0\nv 0 1 0\n", "model/obj"),
    ):
        f = _make_file(opts, name, data, content_type)
        result = _run_renditions(f)
        assert_true(result.startswith("completed:"), f"{name}: handler must complete, got {result}")
        assert_eq(FileRendition.objects.filter(original_file=f).count(), 0,
                  f"{name}: a malformed mesh must produce no rendition")


@th.django_unit_test("mesh: oversized input is refused by the byte and triangle caps")
def test_oversized_is_refused(opts):
    path = _write_temp(binary_stl(_tet_triangles() * 50), ".stl")
    try:
        assert_true(_refusal(path) is None, "the 200-triangle fixture renders under default caps")
        error = _refusal(path, max_triangles=100)
        assert_true(error is not None and "triangle" in str(error),
                    f"a binary STL over the triangle cap is refused before spawning, got {error}")
        error = _refusal(path, max_bytes=1000)
        assert_true(error is not None and "byte" in str(error),
                    f"a file over the byte cap is refused, got {error}")
    finally:
        os.unlink(path)

    # 6 quads = 12 triangles once fan-triangulated.
    path = _write_temp(OBJ_CUBE, ".obj")
    try:
        assert_true(_refusal(path) is None, "the OBJ cube renders under default caps")
        error = _refusal(path, max_triangles=11)
        assert_true(error is not None and "triangle" in str(error),
                    f"an OBJ over the triangle cap (counted after triangulation) is refused, got {error}")
        error = _refusal(path, max_bytes=100)
        assert_true(error is not None and "byte" in str(error),
                    f"an OBJ over the byte cap is refused, got {error}")
    finally:
        os.unlink(path)

    path = _write_temp(threemf(), ".3mf")
    try:
        error = _refusal(path, max_triangles=4)
        assert_true(error is not None, "a 3MF expanding past the triangle cap is refused")
        error = _refusal(path, max_xml_bytes=100)
        assert_true(error is not None, "a 3MF model part over the uncompressed cap is refused")
    finally:
        os.unlink(path)


@th.django_unit_test("mesh: 3MF XML declaring a DTD or entity is refused")
def test_3mf_entities_refused(opts):
    bomb = ('<?xml version="1.0"?><!DOCTYPE model [<!ENTITY a "aaaaaaaaaa">'
            '<!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;">]>'
            '<model><resources><object id="1"><mesh><vertices>'
            '<vertex x="0" y="0" z="0"/><vertex x="1" y="0" z="0"/><vertex x="0" y="1" z="0"/>'
            '</vertices><triangles><triangle v1="0" v2="1" v3="2"/></triangles>'
            '</mesh></object></resources><build><item objectid="1"/></build></model>')
    path = _write_temp(threemf(bomb), ".3mf")
    try:
        error = _refusal(path)
        assert_true(error is not None and "DTD" in str(error),
                    f"a DOCTYPE/ENTITY in 3MF must be refused, got {error}")
    finally:
        os.unlink(path)


@th.django_unit_test("mesh: crafted CPU/memory bombs are refused fast and echo no upload text")
def test_crafted_bombs_refused(opts):
    import time

    ns = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
    tet = threemf()  # a valid object id="1" to hang references off
    cases = {
        # A long digit run with a missing third number backtracked the old
        # vertex regex for the whole timeout.
        "regex.stl": b"solid x\nvertex " + b"1" * 4000 + b" " + b"2" * 4000 + b" x\n",
        # Components pointing at a missing object, used by many build items:
        # matrix multiplies used to happen without counting toward the cap.
        "fanout.3mf": threemf(
            '<model xmlns="%s"><resources><object id="1">%s</object></resources><build>%s</build></model>'
            % (ns, "<components>" + '<component objectid="999"/>' * 2000 + "</components>",
               '<item objectid="1"/>' * 200)),
        # A non-numeric transform used to raise a ValueError quoting it.
        "echo.3mf": threemf(
            '<model xmlns="%s"><resources><object id="1"><mesh><vertices>'
            '<vertex x="0" y="0" z="0"/><vertex x="1" y="0" z="0"/><vertex x="0" y="1" z="0"/>'
            '</vertices><triangles><triangle v1="0" v2="1" v3="2"/></triangles></mesh></object>'
            '</resources><build><item objectid="1" transform="LEAKED-UPLOAD-TEXT 1 2 3 4 5 6 7 8 9 10 11"/>'
            '</build></model>' % ns),
    }
    for name, data in cases.items():
        path = _write_temp(data, os.path.splitext(name)[1])
        try:
            started = time.monotonic()
            error = _refusal(path, timeout=20)
            elapsed = time.monotonic() - started
        finally:
            os.unlink(path)
        assert_true(error is not None, f"{name} must be refused")
        assert_true(elapsed < 10, f"{name} must be refused quickly, took {elapsed:.1f}s ({error})")
        assert_true("LEAKED-UPLOAD-TEXT" not in str(error),
                    f"{name}: a refusal must never quote uploaded content, got {error}")
    assert_true(tet, "fixture builder ran")

    # OBJ: one huge face line is budgeted before it is built, and a vertex
    # flood is capped at 3x the triangle cap.
    for name, data, word in (
        ("face.obj", b"v 0 0 0\nv 1 0 0\nv 0 1 0\nf " + b"1 2 3 " * 50 + b"\n", "triangles"),
        ("vflood.obj", b"v 1 1 1\n" * 40 + b"f 1 2 3\n", "vertices"),
    ):
        path = _write_temp(data, ".obj")
        try:
            error = _refusal(path, max_triangles=10)
            assert_true(error is not None and word in str(error),
                        f"{name} must be refused on {word}, got {error}")
        finally:
            os.unlink(path)

    # Vertex flood: many vertices and one triangle is capped on vertices.
    verts = '<vertex x="0" y="0" z="0"/>' * 40
    flood = threemf('<model xmlns="%s"><resources><object id="1"><mesh><vertices>%s</vertices>'
                    '<triangles><triangle v1="0" v2="1" v3="2"/></triangles></mesh></object>'
                    '</resources><build><item objectid="1"/></build></model>' % (ns, verts))
    path = _write_temp(flood, ".3mf")
    try:
        error = _refusal(path, max_triangles=10)
        assert_true(error is not None and "vertices" in str(error),
                    f"vertices beyond 3x the triangle cap are refused, got {error}")
    finally:
        os.unlink(path)


@th.django_unit_test("mesh: a file recorded over the byte cap is never downloaded")
def test_recorded_size_checked_before_download(opts):
    from mojo.apps.fileman.models import File, FileManager
    from mojo.apps.fileman.renderer import mesh_raster
    from mojo.apps.fileman.renderer.mesh import MeshRenderer

    fm = FileManager.objects.get(pk=opts.fm_id)
    f = File(filename="huge.stl", content_type="model/stl", file_manager=fm, user=opts.user,
             file_size=mesh_raster.max_input_bytes() + 1,
             storage_file_path="does/not/exist/huge.stl")
    f.save()
    renderer = MeshRenderer(f)
    assert_eq(renderer._download_original(), None, "an over-cap file yields no rendition")
    assert_eq(renderer._raster_state, "failed", "the refusal is memoized as terminal")


@th.django_unit_test("mesh: renderer selection never lets a .stl suffix claim a non-mesh type")
def test_renderer_selection(opts):
    from mojo.apps.fileman.models import File
    from mojo.apps.fileman.renderer.mesh import MeshRenderer

    def claims(filename, content_type):
        return MeshRenderer.supports_file(File(filename=filename, content_type=content_type))

    assert_true(claims("part.stl", "model/stl"), "model/stl routes to the mesh renderer")
    assert_true(claims("x.bin", "application/sla"), "application/sla routes by type alone")
    assert_true(claims("plate.3mf", "model/3mf"), "model/3mf routes to the mesh renderer")
    assert_true(claims("part.STL", "application/octet-stream"), "a generic type with a .stl name routes")
    assert_true(claims("plate.3mf", "application/zip"), "a zip-sniffed .3mf routes")
    assert_true(claims("cube.obj", "model/obj"), "model/obj routes to the mesh renderer")
    assert_true(claims("cube.obj", "text/plain"), "a text-sniffed .obj routes")
    assert_true(not claims("cube.obj", "image/png"), "an image named .obj is never claimed")
    assert_true(not claims("clip.stl", "video/mp4"), "a video named .stl is never claimed")
    assert_true(not claims("doc.3mf", "application/pdf"), "a pdf named .3mf is never claimed")
    assert_true(not claims("notes.txt", "text/plain"), "plain text without a mesh name is not claimed")
