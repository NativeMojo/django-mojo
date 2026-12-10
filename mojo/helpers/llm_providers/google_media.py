"""One-shot Google Interactions media transport for guarded host services."""

import asyncio
import base64
import binascii
import io
import json
import math
from pathlib import Path
import subprocess
import tempfile

from PIL import Image, ImageOps

from mojo.helpers.llm_images import _png_header_bounded

PROVIDER = "google"
ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/interactions"
REVISION = "2026-05-20"
IMAGE_MODEL = "gemini-nano-banana-3"
VIDEO_MODEL = "gemini-omni-1.2-flash"
INPUT_TOKENS = 131_072
OUTPUT_TOKENS = 65_536
MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_IMAGE_PIXELS = 8_000_000
MAX_VIDEO_BYTES = 4 * 1024 * 1024
MAX_VIDEO_SECONDS = 15
MIN_VIDEO_SECONDS = 3
MAX_INLINE_DURATION = 10
MAX_PROMPT_BYTES = 16 * 1024
WIRE_LIMIT = 16 * 1024 * 1024
IMAGE_MIMES = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp"}
IMAGE_EXTENSIONS = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}
VIDEO_MIME = "video/mp4"
_STATUS_ERRORS = {
    400: "provider_rejected", 401: "provider_authentication", 402: "provider_billing_exhausted",
    403: "provider_authentication", 429: "provider_rate_limited",
    500: "provider_unavailable", 502: "provider_unavailable",
    503: "provider_unavailable", 504: "provider_timeout",
}


class Refused(Exception):
    """Transport and validation errors carry only a predefined safe code."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


def raster(data, mime, require_alpha=False):
    """Read one bounded image and re-encode pixels without ancillary metadata."""
    if not isinstance(data, bytes) or not 0 < len(data) <= MAX_IMAGE_BYTES \
            or not isinstance(mime, str) or mime not in IMAGE_EXTENSIONS:
        raise Refused("invalid_image")
    if mime == "image/png" and not _png_header_bounded(data):
        raise Refused("invalid_image")
    try:
        with Image.open(io.BytesIO(data), formats=tuple(IMAGE_MIMES)) as image:
            fmt = image.format
            if IMAGE_MIMES[fmt] != mime or image.width * image.height > MAX_IMAGE_PIXELS \
                    or getattr(image, "n_frames", 1) != 1:
                raise Refused("invalid_image")
            image.verify()
        with Image.open(io.BytesIO(data), formats=(fmt,)) as image:
            if require_alpha and (fmt != "PNG" or image.mode != "RGBA"):
                raise Refused("invalid_image")
            pixels = ImageOps.exif_transpose(image).convert("RGB" if fmt == "JPEG" else "RGBA")
            low, high = pixels.getchannel("A").getextrema() if pixels.mode == "RGBA" else (255, 255)
            if require_alpha and (low == 255 or high == 0):
                raise Refused("invalid_image")
            pixels.info.clear()
            output = io.BytesIO()
            pixels.save(output, format=fmt)
            if output.tell() > MAX_IMAGE_BYTES:
                raise Refused("invalid_image")
            return output.getvalue(), low < 255
    except Refused:
        raise
    except Exception:
        raise Refused("invalid_image") from None


def _validate_prompt(prompt):
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > MAX_PROMPT_BYTES:
        raise Refused("input_too_large")
    try:
        if len(prompt.encode("utf-8")) > MAX_PROMPT_BYTES:
            raise Refused("input_too_large")
    except UnicodeError:
        raise Refused("input_too_large") from None


def image_payload(prompt, reference=None, background=None):
    """Build the canonical image request from already normalized reference bytes."""
    _validate_prompt(prompt)
    if background not in (None, "opaque", "transparent"):
        raise Refused("capability_unsupported")
    output = {"type": "image", "image_size": "1K", "mime_type": "image/png"}
    if background:
        output["background"] = background
    blocks = [{"type": "text", "text": prompt}]
    if reference is not None:
        mime, data = reference
        blocks.append({"type": "image", "mime_type": mime,
                       "data": base64.b64encode(data).decode("ascii")})
    return {"model": IMAGE_MODEL, "input": blocks, "store": False,
            "generation_config": {"thinking_level": "minimal"}, "response_format": output}


def video_payload(prompt, reference, duration, *, animate=False):
    _validate_prompt(prompt)
    if type(duration) is not int or not MIN_VIDEO_SECONDS <= duration <= MAX_INLINE_DURATION:
        raise Refused("capability_unsupported")
    evidence = [{"type": "text", "text": prompt}]
    if reference is not None:
        mime, data = reference
        evidence.insert(0, {"type": "image" if animate else "video", "mime_type": mime,
                            "data": base64.b64encode(data).decode("ascii")})
    # Google's REST example for inline MP4 uses a user_input step. Its
    # image-to-video example uses a direct list of media/text blocks.
    inputs = [{"type": "user_input", "content": evidence}] if reference is not None and not animate else evidence
    body = {"model": VIDEO_MODEL, "input": inputs,
            "store": False, "stream": False, "background": False,
            "response_format": {"type": "video", "delivery": "inline",
                                "resolution": "360p", "duration": f"{duration}s"}}
    if animate:
        body["generation_config"] = {"video_config": {"task": "image_to_video"}}
    return body

def _usage_counts(value):
    """Only complete, consistent no-tool accounting can reduce a reservation."""
    if not isinstance(value, dict):
        return None
    keys = ("total_input_tokens", "total_output_tokens", "total_thought_tokens", "total_tokens")
    if any(type(value.get(key)) is not int or value[key] < 0 for key in keys) \
            or type(value.get("total_tool_use_tokens", 0)) is not int \
            or value.get("total_tool_use_tokens", 0) != 0:
        return None
    inputs, outputs, thoughts, total = (value[key] for key in keys)
    if not 0 < inputs <= INPUT_TOKENS or outputs <= 0 \
            or outputs + thoughts > OUTPUT_TOKENS or total != inputs + outputs + thoughts:
        return None
    return inputs, outputs, thoughts


def _output(body, kind, mime, byte_limit):
    if not isinstance(body, dict) or body.get("status") != "completed" \
            or not isinstance(body.get("steps"), list):
        raise Refused(f"no_{kind}")
    # Ignore thought summaries. A final output followed by another output step
    # (even empty) or a completed turn with several media outputs is ambiguous.
    block = None
    for step in body["steps"]:
        if not isinstance(step, dict) or step.get("type") != "model_output":
            continue
        if block is not None or not isinstance(step.get("content"), list):
            raise Refused(f"no_{kind}")
        for part in step["content"]:
            if not isinstance(part, dict) or part.get("type") not in ("image", "video") or part.get("thought"):
                continue
            if part.get("type") != kind or block is not None:
                raise Refused(f"no_{kind}")
            block = part
    if block is None:
        raise Refused(f"no_{kind}")
    encoded = block.get("data")
    if block.get("mime_type") != mime or "uri" in block or not isinstance(encoded, str) \
            or not 0 < len(encoded) <= 4 * ((byte_limit + 2) // 3):
        raise Refused("invalid_result")
    try:
        data = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        raise Refused("invalid_result") from None
    if not 0 < len(data) <= byte_limit:
        raise Refused("invalid_result")
    return data


def image_result(body, require_alpha=False):
    mime = "image/png"
    data = _output(body, "image", mime, MAX_IMAGE_BYTES)
    try:
        clean, _ = raster(data, mime, require_alpha)
    except Refused:
        raise Refused("invalid_result") from None
    return mime, clean, _usage_counts(body.get("usage"))


def _probe_mp4(path):
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-protocol_whitelist", "file", "-enable_drefs", "0",
         "-use_absolute_path", "0", "-max_streams", "2", "-f", "mov", "-count_packets", "-show_entries",
         "format=duration:stream=codec_type,width,height,nb_read_packets", "-of", "json", path],
        timeout=5, check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
    )
    return json.loads(result.stdout)


def validate_video(data, mime, max_seconds, *, min_seconds=0, output=False, probe=None):
    """Check bounded MP4 bytes, streams, dimensions and actual duration."""
    if not isinstance(data, bytes) or not 16 <= len(data) <= MAX_VIDEO_BYTES \
            or mime != VIDEO_MIME or data[4:8] != b"ftyp":
        raise Refused("invalid_video")
    try:
        with tempfile.TemporaryDirectory(prefix="mojo-google-media-") as directory:
            source = Path(directory) / "content.mp4"
            source.write_bytes(data)
            meta = (probe or _probe_mp4)(source)
        streams = meta["streams"]
        tracks = [stream for stream in streams if stream.get("codec_type") == "video"]
        if len(tracks) != 1 or len(streams) > 2 \
                or any(stream.get("codec_type") not in ("video", "audio") for stream in streams):
            raise Refused("invalid_video")
        dimensions = tracks[0]["width"], tracks[0]["height"]
        duration = float(meta["format"]["duration"])
        if any(type(size) is not int or not 1 <= size <= 1920 for size in dimensions) \
                or int(tracks[0]["nb_read_packets"]) <= 0 \
                or (output and (min(dimensions) > 360 or max(dimensions) > 720)) \
                or not math.isfinite(duration) or not min_seconds < duration <= max_seconds:
            raise Refused("invalid_video")
    except (subprocess.SubprocessError, OSError, ValueError, TypeError, KeyError, AttributeError):
        raise Refused("invalid_video") from None


def video_result(body, duration, *, probe=None):
    data = _output(body, "video", VIDEO_MIME, MAX_VIDEO_BYTES)
    try:
        # Allow one frame and ordinary MP4 timing roundoff at the upper edge.
        validate_video(data, VIDEO_MIME, duration + 0.1, min_seconds=duration - 0.1, output=True, probe=probe)
    except Refused:
        raise Refused("invalid_result") from None
    return VIDEO_MIME, data, _usage_counts(body.get("usage"))


async def _post_async(key, body, deadline, *, session_factory=None):
    import aiohttp
    import certifi
    import ssl

    timeout = aiohttp.ClientTimeout(total=deadline, connect=min(deadline, 5))
    ssl_context = ssl.create_default_context(cafile=certifi.where())
    headers = {"x-goog-api-key": key, "Accept-Encoding": "identity"}
    if body["model"] == IMAGE_MODEL:
        headers["Api-Revision"] = REVISION
    session_factory = session_factory or aiohttp.ClientSession
    async with session_factory(timeout=timeout, auto_decompress=False, trust_env=False) as session:
        async with session.post(ENDPOINT, ssl=ssl_context, allow_redirects=False,
                                headers=headers, json=body) as response:
            if response.status != 200:
                raise Refused(_STATUS_ERRORS.get(response.status, "provider_failed"))
            if response.headers.get("Content-Encoding", "identity").lower() != "identity" \
                    or (response.content_length is not None and response.content_length > WIRE_LIMIT):
                raise Refused("invalid_result")
            data = bytearray()
            async for chunk in response.content.iter_chunked(65536):
                if len(data) + len(chunk) > WIRE_LIMIT:
                    raise Refused("invalid_result")
                data.extend(chunk)
    try:
        return json.loads(data)
    except (ValueError, RecursionError):
        raise Refused("invalid_result") from None


def _post(key, body, deadline):
    import aiohttp

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        raise Refused("operation_invalid")

    async def exchange():
        return await asyncio.wait_for(_post_async(key, body, deadline), deadline)

    try:
        return asyncio.run(exchange())
    except (TimeoutError, asyncio.TimeoutError):
        raise Refused("provider_timeout") from None
    except (aiohttp.ClientError, OSError, ValueError):
        raise Refused("provider_failed") from None


def request_image(key, prompt, reference=None, *, background=None, deadline):
    """Send one normalized image request for a host that already holds a permit."""
    if reference is not None:
        mime, data = reference
        data, _ = raster(data, mime)
        reference = (mime, data)
    body = image_payload(prompt, reference, background)
    return image_result(_post(key, body, deadline), background == "transparent")
