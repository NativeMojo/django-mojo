"""Render a Fileman Media Project from trusted, locally staged source files."""

import math
import os
import stat
import tempfile
import time
from pathlib import Path

from PIL import Image, ImageColor, ImageDraw, ImageFont, ImageOps

from .media_recipe import (
    MAX_SOURCE_EDGE, MAX_SOURCE_PIXELS, ManifestError, remap_source_ids, source_ids, validate_manifest,
)

__all__ = ["ManifestError", "RenderError", "remap_source_ids", "render", "source_ids", "validate_manifest"]

MIB = 1024 * 1024
MAX_INPUT_BYTES = 256 * MIB
MAX_SINGLE_INPUT_BYTES = 128 * MIB
MAX_OUTPUT_BYTES = 128 * MIB
MAX_RENDER_SECONDS = 480

_STILL_FORMATS = ("PNG", "JPEG", "WEBP", "GIF", "BMP", "TIFF", "AVIF")


class RenderError(ValueError):
    """A source or local export could not be processed."""


def _local_sources(manifest, sources, output_path):
    local = {}
    total_bytes = 0
    output_resolved = output_path.resolve()
    for source_id in sorted(source_ids(manifest)):
        try:
            path = Path(sources[source_id]).resolve(strict=True)
            file_stat = path.stat()
        except (KeyError, TypeError, ValueError, OSError, RuntimeError):
            raise RenderError(f"source {source_id} is unavailable") from None
        if not stat.S_ISREG(file_stat.st_mode) or not 0 < file_stat.st_size <= MAX_SINGLE_INPUT_BYTES:
            raise RenderError(f"source {source_id} exceeds the local source limits")
        if path == output_resolved:
            raise RenderError("the output path must be separate from the sources")
        total_bytes += file_stat.st_size
        if total_bytes > MAX_INPUT_BYTES:
            raise RenderError("the recipe exceeds the total source byte limit")
        local[source_id] = path
    return local


def _check_dimensions(width, height):
    if not 0 < width <= MAX_SOURCE_EDGE or not 0 < height <= MAX_SOURCE_EDGE or width * height > MAX_SOURCE_PIXELS:
        raise RenderError("a source exceeds the source dimension or pixel limit")


def _crop_box(crop, width, height):
    if not crop:
        return 0, 0, width, height
    right = crop["x"] + crop["width"]
    bottom = crop["y"] + crop["height"]
    if right > width or bottom > height:
        raise RenderError("the requested crop exceeds its source dimensions")
    return crop["x"], crop["y"], right, bottom


def _still(path, recipe, size):
    try:
        with Image.open(path, formats=_STILL_FORMATS) as original:
            _check_dimensions(*original.size)
            oriented = ImageOps.exif_transpose(original)
            crop = _crop_box(recipe.get("crop"), *oriented.size)
            image = oriented.convert("RGBA").crop(crop)
    except RenderError:
        raise
    except (OSError, SyntaxError, TypeError, ValueError, Image.DecompressionBombError):
        raise RenderError("a still image could not be decoded") from None
    if recipe.get("fit", "contain") == "cover":
        return ImageOps.fit(image, size, Image.Resampling.LANCZOS)
    scale = min(size[0] / image.width, size[1] / image.height)
    fitted_size = max(1, round(image.width * scale)), max(1, round(image.height * scale))
    return image.resize(fitted_size, Image.Resampling.LANCZOS)


def _layer_bitmap(layer, sources, width, height):
    """Return the layer bitmap and the top-left offset relative to the canvas."""
    x, y = layer["x"], layer["y"]
    layer_type = layer["type"]
    if layer_type == "image":
        size = layer["width"], layer["height"]
        fitted = _still(sources[layer["source_id"]], layer, size)
        return fitted, x + (size[0] - fitted.width) // 2, y + (size[1] - fitted.height) // 2
    if layer_type == "rect":
        size = layer["width"], layer["height"]
        image = Image.new("RGBA", size)
        bounds = (0, 0, size[0] - 1, size[1] - 1)
        stroke_width = layer.get("stroke_width")
        if stroke_width:
            ImageDraw.Draw(image).rectangle(bounds, outline=layer["color"], width=stroke_width)
        else:
            ImageDraw.Draw(image).rectangle(bounds, fill=layer["color"])
        return image, x, y

    # Use Pillow's bundled font. x/y is the top-left of the text bounds.
    font = ImageFont.load_default(size=layer.get("font_size", 32))
    measure = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
    text = layer["text"]
    left, top, right, bottom = measure.multiline_textbbox((0, 0), text, font=font)
    size = min(width - x, max(1, math.ceil(right - left))), min(height - y, max(1, math.ceil(bottom - top)))
    image = Image.new("RGBA", size)
    ImageDraw.Draw(image).multiline_text((-left, -top), text, fill=layer.get("color", "#FFFFFF"), font=font)
    return image, x, y


def _render_image(manifest, sources, output):
    width, height = manifest["width"], manifest["height"]
    canvas = Image.new("RGBA", (width, height), manifest.get("background", "#00000000"))
    for layer in manifest.get("layers", []):
        bitmap, x, y = _layer_bitmap(layer, sources, width, height)
        canvas.alpha_composite(bitmap, (x, y))
    canvas.save(output, format="PNG")


def _video_background(manifest):
    red, green, blue, alpha = ImageColor.getcolor(manifest.get("background", "#000000"), "RGBA")
    return tuple(round(channel * alpha / 255) for channel in (red, green, blue))


def render(manifest, sources, output_path):
    """Validate a recipe and write its PNG/MP4 atomically to a caller-owned path.

    Sources maps project IDs to the worker's staged local paths.
    """
    kind = manifest.get("kind") if isinstance(manifest, dict) else None
    validate_manifest(manifest, kind)
    output = Path(output_path).absolute()
    local = _local_sources(manifest, sources, output)
    try:
        with tempfile.TemporaryDirectory(prefix=".media-project-", dir=output.parent) as directory:
            work = Path(directory)
            rendered = work / "export"
            if kind == "image":
                _render_image(manifest, local, rendered)
            else:
                from .media_video import VideoComposition

                VideoComposition(manifest, local, work, time.monotonic() + MAX_RENDER_SECONDS).render(rendered)
            if not 0 < rendered.stat().st_size <= MAX_OUTPUT_BYTES:
                raise RenderError("the export exceeded the output byte limit")
            os.replace(rendered, output)
    except OSError:
        raise RenderError("the local export could not be written") from None
