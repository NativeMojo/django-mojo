"""Pillow graphics primitives imported only by the local composition worker."""

import math

from PIL import Image, ImageColor, ImageDraw, ImageFont, ImageOps

from media_recipe import MAX_SOURCE_EDGE, MAX_SOURCE_PIXELS, RenderError

_STILL_FORMATS = ("PNG", "JPEG", "WEBP", "GIF", "BMP", "TIFF", "AVIF")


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
            image.info.clear()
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
