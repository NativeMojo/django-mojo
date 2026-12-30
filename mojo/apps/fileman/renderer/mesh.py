import os
from importlib import util as importlib_util

from mojo.apps.fileman.renderer.image import ImageRenderer
from mojo.apps.fileman.renderer import mesh_raster
from mojo.helpers import logit

logger = logit.get_logger(__name__, "fileman.log")

# Declared types a browser or the upload sniffer commonly gives a mesh file.
# A .stl/.3mf/.obj name only routes here with one of these (or none), so a video or
# document that merely carries the suffix is never pulled down this path.
GENERIC_CONTENT_TYPES = (
    "",
    "application/octet-stream",
    "binary/octet-stream",
    "text/plain",
    "application/zip",
    "application/x-zip-compressed",
)


class MeshRenderer(ImageRenderer):
    """Renderer for 3D print files (STL, 3MF, OBJ) — maestro #12347.

    The mesh is rasterized once to a bounded PNG, and everything after that is
    the ordinary image path, exactly as VectorRenderer does for SVG: same
    roles, sizes, output format and temp-file cleanup.

    Rasterization runs in a subprocess with no GPU or OpenGL — see
    `renderer/mesh_raster.py` for the engine and the caps. It needs numpy
    (`django-mojo[mesh]`); without it, mesh files get no renditions.
    """

    supported_categories = []

    @classmethod
    def supports_file(cls, file):
        content_type = (file.content_type or "").split(";")[0].strip().lower()
        if content_type in mesh_raster.MESH_CONTENT_TYPES:
            return True
        if content_type not in GENERIC_CONTENT_TYPES:
            return False
        return (file.filename or "").lower().endswith(mesh_raster.MESH_EXTENSIONS)

    def __init__(self, file):
        super().__init__(file)
        # One rasterization per renderer instance, shared by every role; a
        # refusal is memoized too, so a bad file costs the timeout once.
        self._raster_png = None
        self._raster_state = None
        self._skip = None

    def _rasterize_once(self):
        if self._raster_state is not None:
            return
        mesh_path = None
        try:
            # Refuse on the recorded size before copying anything: a multi-GB
            # object labelled model/stl must not be downloaded only to be
            # refused by the on-disk check in rasterize().
            max_bytes = mesh_raster.max_input_bytes()
            if (self.file.file_size or 0) > max_bytes:
                raise mesh_raster.MeshRasterError(
                    "mesh is %d bytes, over the %d byte limit" % (self.file.file_size, max_bytes))
            backend = self.file.file_manager.backend
            _, ext = os.path.splitext(self.file.filename or "")
            mesh_path = self.get_temp_path(ext.lower() if ext.lower() in mesh_raster.MESH_EXTENSIONS else ".mesh")
            backend.download(self.file.storage_file_path, mesh_path)
            # A staged copy that can't be read is a failure, not bad content:
            # rasterize() would report it as a refusal.
            os.path.getsize(mesh_path)
            self._raster_png = mesh_raster.rasterize(mesh_path)
            self._raster_state = "ok"
        except mesh_raster.MeshRasterError as e:
            self._raster_state = "failed"
            self._skip = "refused" if importlib_util.find_spec("numpy") else "extra-missing"
            logger.warning("mesh rasterization refused for file %s: %s", self.file.id, str(e)[:200])
        except Exception as e:
            self._raster_state = "failed"
            logger.error("mesh rasterization failed for file %s: %s", self.file.id, str(e)[:200])
        finally:
            if mesh_path and os.path.exists(mesh_path):
                try:
                    os.unlink(mesh_path)
                except OSError:
                    pass

    def _download_original(self):
        """Return a path to the rendered PNG, or None. A refusal is marked as a
        skip; anything else that leaves no PNG fails the role."""
        self._rasterize_once()
        if self._skip:
            self.mark_skipped(self._skip)
        if self._raster_state != "ok" or not self._raster_png:
            return None
        png_path = self.get_temp_path(".png")
        try:
            with open(png_path, "wb") as fh:
                fh.write(self._raster_png)
        except OSError as e:
            logger.error("failed to stage mesh png for file %s: %s", self.file.id, str(e))
            return None
        return png_path
