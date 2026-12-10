"""Versioned validation and source references for local Media Project recipes."""

import re
from copy import deepcopy


MAX_IMAGE_EDGE = 4096
MAX_IMAGE_PIXELS = 8_388_608
MAX_VIDEO_EDGE = 1920
MAX_VIDEO_PIXELS = 2_073_600
MAX_SOURCE_EDGE = 8192
MAX_SOURCE_PIXELS = 16_777_216
MAX_SOURCE_ID = 2**53 - 1
MAX_SOURCE_COUNT = 24
MAX_LAYERS = 24
MAX_SEGMENTS = 16
MAX_TIMELINE_MS = 120_000
MAX_SOURCE_END_MS = 600_000
MIB = 1024 * 1024
MAX_INPUT_BYTES = 256 * MIB
MAX_SINGLE_INPUT_BYTES = 128 * MIB
MAX_OUTPUT_BYTES = 128 * MIB
MAX_RENDER_SECONDS = 480

HEX_COLOR = re.compile(r"#[\da-fA-F]{6}(?:[\da-fA-F]{2})?", re.ASCII)


class ManifestError(ValueError):
    """A recipe failed validation."""


class RenderError(ValueError):
    """A source or local export could not be processed."""


def _fields(node, path, required, optional=()):
    if not isinstance(node, dict) or len(node) > len(required) + len(optional):
        raise ManifestError(f"{path} must be an object with the allowed fields")
    if not node.keys() <= set(required).union(optional):
        raise ManifestError(f"{path} contains an unsupported field")
    if not set(required) <= node.keys():
        raise ManifestError(f"{path} is missing a required field")


def _integer(value, path, low, high):
    if type(value) is not int or not low <= value <= high:
        raise ManifestError(f"{path} must be an integer between {low} and {high}")


def _choice(value, path, choices):
    if not isinstance(value, str) or value not in choices:
        raise ManifestError(f"{path} must be one of {', '.join(choices)}")


def _color(value, path):
    if not isinstance(value, str) or HEX_COLOR.fullmatch(value) is None:
        raise ManifestError(f"{path} must be a #RRGGBB or #RRGGBBAA color")


def _source(node, path):
    _integer(node["source_id"], f"{path}.source_id", 1, MAX_SOURCE_ID)


def _volume(node, path):
    if "volume" in node:
        value = node["volume"]
        if type(value) not in (int, float) or not 0 <= value <= 1:
            raise ManifestError(f"{path}.volume must be between 0 and 1")


def _fit_and_crop(node, path):
    if "fit" in node:
        _choice(node["fit"], f"{path}.fit", ("contain", "cover"))
    if "crop" in node:
        crop = node["crop"]
        crop_path = f"{path}.crop"
        _fields(crop, crop_path, ("x", "y", "width", "height"))
        for key in ("x", "y"):
            _integer(crop[key], f"{crop_path}.{key}", 0, MAX_SOURCE_EDGE - 1)
        for key in ("width", "height"):
            _integer(crop[key], f"{crop_path}.{key}", 1, MAX_SOURCE_EDGE)
        if crop["x"] + crop["width"] > MAX_SOURCE_EDGE or crop["y"] + crop["height"] > MAX_SOURCE_EDGE:
            raise ManifestError(f"{crop_path} exceeds the source coordinate limit")


def _text(value, path):
    if not isinstance(value, str) or not 1 <= len(value) <= 280:
        raise ManifestError(f"{path} must have between 1 and 280 characters")
    if value.count("\n") > 7 or any(ord(c) < 32 and c != "\n" for c in value):
        raise ManifestError(f"{path} must have at most 8 lines and no control characters")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ManifestError(f"{path} must contain valid Unicode") from None


def _layer_fields(layer, path, duration_ms):
    if not isinstance(layer, dict):
        raise ManifestError(f"{path} must be an object")
    layer_type = layer.get("type")
    _choice(layer_type, f"{path}.type", ("image", "rect", "text"))
    timed = ("start_ms", "end_ms") if duration_ms is not None else ()
    if layer_type == "image":
        _fields(layer, path, ("type", "source_id", "x", "y", "width", "height"), ("fit", "crop") + timed)
        _source(layer, path)
        _fit_and_crop(layer, path)
    elif layer_type == "rect":
        _fields(layer, path, ("type", "x", "y", "width", "height", "color"), ("stroke_width",) + timed)
        _color(layer["color"], f"{path}.color")
    else:
        _fields(layer, path, ("type", "text", "x", "y"), ("font_size", "color") + timed)
        _text(layer["text"], f"{path}.text")
        if "font_size" in layer:
            _integer(layer["font_size"], f"{path}.font_size", 8, 256)
        if "color" in layer:
            _color(layer["color"], f"{path}.color")
    return layer_type


def _layers(layers, path, width, height, duration_ms=None):
    if not isinstance(layers, list) or len(layers) > MAX_LAYERS:
        raise ManifestError(f"{path} must be an array of at most {MAX_LAYERS} layers")
    for index, layer in enumerate(layers):
        layer_path = f"{path}[{index}]"
        layer_type = _layer_fields(layer, layer_path, duration_ms)
        _integer(layer["x"], f"{layer_path}.x", 0, width - 1)
        _integer(layer["y"], f"{layer_path}.y", 0, height - 1)
        if layer_type != "text":
            _integer(layer["width"], f"{layer_path}.width", 1, width - layer["x"])
            _integer(layer["height"], f"{layer_path}.height", 1, height - layer["y"])
        if "stroke_width" in layer:
            _integer(layer["stroke_width"], f"{layer_path}.stroke_width", 1, min(layer["width"], layer["height"], 64))
        if duration_ms is not None:
            start_ms = layer.get("start_ms", 0)
            _integer(start_ms, f"{layer_path}.start_ms", 0, duration_ms - 1)
            _integer(layer.get("end_ms", duration_ms), f"{layer_path}.end_ms", start_ms + 1, duration_ms)
    return len(layers)


def _segments(segments, width, height):
    if not isinstance(segments, list) or not 1 <= len(segments) <= MAX_SEGMENTS:
        raise ManifestError(f"segments must be an array of 1 to {MAX_SEGMENTS} items")
    total_ms = 0
    layer_count = 0
    for index, segment in enumerate(segments):
        path = f"segments[{index}]"
        if not isinstance(segment, dict):
            raise ManifestError(f"{path} must be an object")
        segment_type = segment.get("type")
        _choice(segment_type, f"{path}.type", ("image", "video"))
        optional = ("fit", "crop", "layers")
        if segment_type == "video":
            optional += ("start_ms", "mute", "volume")
        _fields(segment, path, ("type", "source_id", "duration_ms"), optional)
        _source(segment, path)
        _fit_and_crop(segment, path)
        duration_ms = segment["duration_ms"]
        _integer(duration_ms, f"{path}.duration_ms", 100, MAX_TIMELINE_MS)
        if segment_type == "video":
            _integer(segment.get("start_ms", 0), f"{path}.start_ms", 0, MAX_SOURCE_END_MS - duration_ms)
            if "mute" in segment and type(segment["mute"]) is not bool:
                raise ManifestError(f"{path}.mute must be a boolean")
            _volume(segment, path)
        layer_count += _layers(segment.get("layers", []), f"{path}.layers", width, height, duration_ms)
        total_ms += duration_ms
        if total_ms > MAX_TIMELINE_MS:
            raise ManifestError(f"the output timeline must not exceed {MAX_TIMELINE_MS} ms")
        if layer_count > MAX_LAYERS:
            raise ManifestError(f"the recipe must have at most {MAX_LAYERS} layers")
    return total_ms, layer_count


def _source_nodes(manifest):
    for layer in manifest.get("layers", []):
        if layer["type"] == "image":
            yield layer
    for segment in manifest.get("segments", []):
        yield segment
        for layer in segment.get("layers", []):
            if layer["type"] == "image":
                yield layer
    if "narration" in manifest:
        yield manifest["narration"]


def source_ids(manifest):
    """Return the referenced project-local IDs in a validated recipe."""
    return {node["source_id"] for node in _source_nodes(manifest)}


def remap_source_ids(manifest, mapping):
    """Copy a validated recipe and replace the source IDs using a complete mapping."""
    copied = deepcopy(manifest)
    replacements = [(node, mapping[node["source_id"]]) for node in _source_nodes(copied)]
    for node, new_id in replacements:
        node["source_id"] = new_id
    return copied


def validate_manifest(manifest, kind):
    """Validate the allowlisted v1 JSON recipe and return it unchanged."""
    _choice(kind, "kind", ("image", "video"))
    required = ("version", "kind", "width", "height")
    optional = ("background", "layers")
    if kind == "video":
        required += ("segments",)
        optional += ("narration",)
    _fields(manifest, "manifest", required, optional)
    _integer(manifest["version"], "version", 1, 1)
    _choice(manifest["kind"], "manifest.kind", (kind,))
    edge = MAX_IMAGE_EDGE if kind == "image" else MAX_VIDEO_EDGE
    pixels = MAX_IMAGE_PIXELS if kind == "image" else MAX_VIDEO_PIXELS
    minimum = 1 if kind == "image" else 2
    width = manifest["width"]
    height = manifest["height"]
    _integer(width, "width", minimum, edge)
    _integer(height, "height", minimum, edge)
    if width * height > pixels:
        raise ManifestError("the canvas exceeds the pixel limit")
    if kind == "video" and (width % 2 or height % 2):
        raise ManifestError("video width and height must be even")
    if "background" in manifest:
        _color(manifest["background"], "background")

    duration_ms, layer_count = None, 0
    if kind == "video":
        duration_ms, layer_count = _segments(manifest["segments"], width, height)
        if "narration" in manifest:
            narration = manifest["narration"]
            _fields(narration, "narration", ("source_id",), ("volume",))
            _source(narration, "narration")
            _volume(narration, "narration")
    layer_count += _layers(manifest.get("layers", []), "layers", width, height, duration_ms)
    if layer_count > MAX_LAYERS:
        raise ManifestError(f"the recipe must have at most {MAX_LAYERS} layers")
    if len(source_ids(manifest)) > MAX_SOURCE_COUNT:
        raise ManifestError(f"the recipe must reference at most {MAX_SOURCE_COUNT} sources")
    return manifest
