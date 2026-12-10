"""Run the Media Project encoders in a worker without Django or provider credentials."""

import json
import math
import subprocess
import sys
import time
from fractions import Fraction
from pathlib import Path

from PIL import Image

from media_raster import _check_dimensions, _crop_box, _layer_bitmap, _render_image, _still, _video_background
from media_recipe import MAX_OUTPUT_BYTES, MAX_RENDER_SECONDS, MAX_SOURCE_PIXELS, MIB, RenderError
from process import RendererProcessError, run


FPS = 30
SAMPLE_RATE = 48_000
_VIDEO_FORMATS = "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,mpegts,ogg"
_AUDIO_FORMATS = _VIDEO_FORMATS + ",wav,mp3,aac,flac,aiff"
_INPUT_LIMITS = [
    "-protocol_whitelist", "file",
    "-probesize", str(4 * MIB), "-analyzeduration", "4000000", "-max_streams", "16",
]
_FFMPEG = [
    "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-xerror",
    "-max_alloc", str(128 * MIB), "-filter_threads", "2", "-filter_complex_threads", "2",
]


def _seconds(seconds):
    return f"{seconds:.6f}"


def _fps_boundary(milliseconds):
    return (milliseconds * FPS + 500) // 1000


def _codec_size(stream):
    try:
        width, height = int(stream["width"]), int(stream["height"])
        rotation = next((int(data["rotation"]) for data in stream.get("side_data_list", [])
                         if "rotation" in data), 0)
    except (KeyError, TypeError, ValueError):
        raise RenderError("a video stream has invalid dimensions") from None
    _check_dimensions(width, height)
    if rotation % 90:
        raise RenderError("a video stream has an unsupported rotation")
    return (height, width, True) if rotation % 180 else (width, height, False)


def _sample_ratio(stream, rotated):
    ratio = stream.get("sample_aspect_ratio", "1:1")
    try:
        fraction = Fraction(ratio.replace(":", "/"))
    except (AttributeError, ValueError, ZeroDivisionError):
        return Fraction(1)
    if not Fraction(1, 8) <= fraction <= 8:
        raise RenderError("a video stream has an unsupported pixel aspect ratio")
    return 1 / fraction if rotated else fraction


def _media_duration(value):
    try:
        duration = float(value)
    except (TypeError, ValueError):
        return None
    if math.isfinite(duration) and duration > 0:
        return duration
    return None


def _video_fit(stream, recipe, width, height, background):
    source_width, source_height, rotated = _codec_size(stream)
    pixel_ratio = _sample_ratio(stream, rotated)
    left, top, right, bottom = _crop_box(recipe.get("crop"), source_width, source_height)
    crop_width, crop_height = right - left, bottom - top
    display_ratio = crop_width * pixel_ratio / crop_height
    target_ratio = Fraction(width, height)
    if recipe.get("fit", "contain") == "cover":
        if display_ratio > target_ratio:
            new_width = max(1, round(crop_height * target_ratio / pixel_ratio))
            left += (crop_width - new_width) // 2
            crop_width = new_width
        else:
            new_height = max(1, round(crop_width * pixel_ratio / target_ratio))
            top += (crop_height - new_height) // 2
            crop_height = new_height
        scaled_width, scaled_height = width, height
    elif display_ratio > target_ratio:
        scaled_width, scaled_height = width, max(1, min(height, round(width / display_ratio)))
    else:
        scaled_width, scaled_height = max(1, min(width, round(height * display_ratio))), height

    color = "0x%02X%02X%02X" % background
    return [
        "format=yuv444p",
        f"crop={crop_width}:{crop_height}:{left}:{top}:exact=1",
        f"scale={scaled_width}:{scaled_height}:flags=lanczos",
        "setsar=1",
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color={color}",
    ]


class VideoComposition:
    def __init__(self, manifest, sources, work, deadline):
        self.manifest = manifest
        self.sources = sources
        self.work = work
        self.deadline = deadline
        self.width = manifest["width"]
        self.height = manifest["height"]
        self.background = _video_background(manifest)
        self.probes = {}

    def _run(self, arguments, message, capture=False, maximum_seconds=None):
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise RenderError("local video rendering exceeded the time limit")
        if maximum_seconds is not None:
            left = min(left, maximum_seconds)
        try:
            result = run(
                arguments, timeout=left, check=True, cwd=self.work,
                stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except RendererProcessError:
            raise RenderError(message) from None
        return result.stdout

    def _probe(self, path, formats):
        key = path, formats
        if key not in self.probes:
            data = self._run([
                "ffprobe", "-v", "error", "-max_alloc", str(128 * MIB),
                *_INPUT_LIMITS, "-format_whitelist", formats,
                "-show_entries",
                "format=duration:stream=index,codec_type,width,height,sample_aspect_ratio,duration,nb_frames"
                ":stream_side_data=rotation:stream_disposition=attached_pic",
                "-of", "json", "-i", path,
            ], "an audio or video source could not be read", capture=True, maximum_seconds=20)
            try:
                self.probes[key] = json.loads(data)
            except (ValueError, UnicodeError):
                raise RenderError("an audio or video source has invalid metadata") from None
        return self.probes[key]

    def _video_input(self, segment):
        path = self.sources[segment["source_id"]]
        probe = self._probe(path, _VIDEO_FORMATS)
        streams = probe.get("streams", [])
        video = next((stream for stream in streams if stream.get("codec_type") == "video"
                      and not stream.get("disposition", {}).get("attached_pic")), None)
        if video is None:
            raise RenderError("a video segment requires a video source")
        audio = next((stream for stream in streams if stream.get("codec_type") == "audio"), None)
        start = segment.get("start_ms", 0) / 1000
        length = _media_duration(video.get("duration")) or _media_duration(probe.get("format", {}).get("duration"))
        if length is None or start >= length or start + segment["duration_ms"] / 1000 > length + 0.001:
            raise RenderError("a video segment exceeds its source duration")
        arguments = [
            "-ss", _seconds(start), *_INPUT_LIMITS, "-format_whitelist", _VIDEO_FORMATS,
            "-max_pixels", str(MAX_SOURCE_PIXELS), "-threads", "2", "-i", path,
        ]
        video_filters = _video_fit(video, segment, self.width, self.height, self.background)
        return arguments, video_filters, video["index"], audio["index"] if audio else None

    def _still_input(self, segment):
        still_path = self.work / "still.png"
        size = self.width, self.height
        canvas = Image.new("RGBA", size, (*self.background, 255))
        image = _still(self.sources[segment["source_id"]], segment, size)
        canvas.alpha_composite(image, ((self.width - image.width) // 2, (self.height - image.height) // 2))
        canvas.convert("RGB").save(still_path)
        return ["-f", "image2", "-loop", "1", "-framerate", str(FPS), "-i", still_path], ["format=yuv444p"], 0, None

    def _overlay_layers(self, segment, start_frame, frames, arguments, filters):
        duration = frames / FPS
        offset = start_frame / FPS
        ranges = (
            (self.manifest.get("layers", []), offset),
            (segment.get("layers", []), 0),
        )
        overlay_paths = []
        label = "base"
        for layers, shift in ranges:
            for layer in layers:
                start = max(0, layer.get("start_ms", 0) / 1000 - shift)
                end = min(duration, layer.get("end_ms", math.inf) / 1000 - shift)
                if start >= end:
                    continue
                path = self.work / f"overlay-{len(overlay_paths)}.png"
                bitmap, x, y = _layer_bitmap(layer, self.sources, self.width, self.height)
                bitmap.save(path)
                overlay_paths.append(path)
                input_index = len(overlay_paths)
                # Framesync repeats the local PNG for the cue's span.
                arguments.extend(["-f", "image2", "-framerate", str(FPS), "-i", path])
                next_label = f"layer{input_index}"
                enable = f"gte(t,{_seconds(start)})*lt(t,{_seconds(end)})"
                filters.append(
                    f"[{label}][{input_index}:v]overlay=x={x}:y={y}:format=yuv444:"
                    f"eof_action=repeat:enable='{enable}'[{next_label}]"
                )
                label = next_label
        return label, overlay_paths

    def _segment(self, segment, start_frame, frames, output):
        if segment["type"] == "image":
            arguments, video_filters, video_index, audio_index = self._still_input(segment)
        else:
            arguments, video_filters, video_index, audio_index = self._video_input(segment)
        duration = frames / FPS
        video_filters += [f"fps={FPS}:start_time=0", "tpad=stop_mode=clone:stop_duration=0.067", f"trim=end_frame={frames}"]
        filters = [f"[0:{video_index}]{','.join(video_filters)}[base]"]
        label, overlay_paths = self._overlay_layers(segment, start_frame, frames, arguments, filters)
        filters.append(f"[{label}]format=yuv420p[outv]")
        if audio_index is None or segment.get("mute") or segment.get("volume", 1) == 0:
            audio = "anullsrc=r=48000:cl=stereo"
        else:
            audio = (f"[0:{audio_index}]aresample={SAMPLE_RATE}:async=1:first_pts=0,"
                     f"aformat=channel_layouts=stereo,volume={segment.get('volume', 1)},apad")
        filters.append(f"{audio},atrim=end_sample={frames * SAMPLE_RATE // FPS}[outa]")

        byte_limit = int((duration + 1) * 1.25 * MIB) + 2 * MIB
        self._run([
            *_FFMPEG, *arguments, "-filter_complex", ";".join(filters),
            "-map", "[outv]", "-map", "[outa]", "-map_metadata", "-1", "-map_chapters", "-1",
            "-c:v", "libx264", "-threads:v", "2", "-preset", "veryfast", "-crf", "20",
            "-maxrate", "6000k", "-bufsize", "6000k", "-bf", "0", "-g", str(FPS * 2),
            "-c:a", "pcm_s16le", "-ar", str(SAMPLE_RATE), "-ac", "2",
            "-t", _seconds(duration), "-fs", str(byte_limit), "-video_track_timescale", "30000", "-f", "mov", output,
        ], "a video segment could not be rendered")
        encoded = self._probe(output, _VIDEO_FORMATS)
        length = _media_duration(encoded.get("format", {}).get("duration"))
        if output.stat().st_size >= byte_limit or length is None or abs(length - duration) > 1 / FPS:
            raise RenderError("a rendered video segment has an invalid duration or byte size")
        for path in overlay_paths:
            path.unlink()

    def _finish(self, playlist, frames, output):
        arguments = ["-protocol_whitelist", "file", "-f", "concat", "-safe", "1", "-i", playlist]
        maps = ["-map", "0:v:0", "-map", "0:a:0"]
        narration = self.manifest.get("narration")
        samples = frames * SAMPLE_RATE // FPS
        if narration:
            path = self.sources[narration["source_id"]]
            probe = self._probe(path, _AUDIO_FORMATS)
            audio = next((stream for stream in probe.get("streams", []) if stream.get("codec_type") == "audio"), None)
            if audio is None:
                raise RenderError("narration requires an audio source")
            arguments += [*_INPUT_LIMITS, "-format_whitelist", _AUDIO_FORMATS, "-threads", "2", "-i", path]
            filters = (
                f"[0:a:0]aresample={SAMPLE_RATE}:async=1:first_pts=0[clips];"
                f"[1:{audio['index']}]aresample={SAMPLE_RATE}:async=1:first_pts=0,"
                f"aformat=channel_layouts=stereo,volume={narration.get('volume', 1)},"
                f"atrim=end_sample={samples}[voice];"
                "[clips][voice]amix=inputs=2:duration=first:normalize=0,"
                "alimiter=limit=0.95:level=0:latency=1[audio]"
            )
            maps = ["-filter_complex", filters, "-map", "0:v:0", "-map", "[audio]"]

        self._run([
            *_FFMPEG, *arguments, *maps, "-map_metadata", "-1", "-map_chapters", "-1",
            "-c:v", "copy", "-c:a", "aac", "-b:a", "160k", "-ar", str(SAMPLE_RATE), "-ac", "2",
            "-t", _seconds(frames / FPS), "-fs", str(MAX_OUTPUT_BYTES), "-movflags", "+faststart",
            "-f", "mp4", output,
        ], "the final MP4 could not be encoded")
        probe = self._probe(output, _VIDEO_FORMATS)
        video = next((stream for stream in probe.get("streams", []) if stream.get("codec_type") == "video"), {})
        if output.stat().st_size >= MAX_OUTPUT_BYTES or video.get("nb_frames") != str(frames):
            raise RenderError("the final MP4 exceeds the byte limit or has missing frames")

    def render(self, output):
        start_frame = 0
        total_ms = 0
        entries = []
        for index, segment in enumerate(self.manifest["segments"]):
            total_ms += segment["duration_ms"]
            end_frame = _fps_boundary(total_ms)
            frames = end_frame - start_frame
            path = self.work / f"segment-{index}.mov"
            self._segment(segment, start_frame, frames, path)
            entries.append(f"file {path.name}\nduration {_seconds(frames / FPS)}\n")
            start_frame = end_frame
        playlist = self.work / "timeline.txt"
        playlist.write_text("".join(entries), encoding="ascii")
        self._finish(playlist, start_frame, output)


def _set_worker_limits():
    if sys.platform == "win32":
        return
    import resource

    limits = [(resource.RLIMIT_FSIZE, MAX_OUTPUT_BYTES)]
    if sys.platform.startswith("linux"):
        limits.append((resource.RLIMIT_AS, 2 * 1024 * MIB))
    for resource_kind, ceiling in limits:
        current, hard = resource.getrlimit(resource_kind)
        if current != resource.RLIM_INFINITY:
            ceiling = min(current, ceiling)
        resource.setrlimit(resource_kind, (ceiling, hard))


def _main():
    _set_worker_limits()
    payload = json.load(sys.stdin)
    manifest = payload["manifest"]
    sources = {int(source_id): Path(path) for source_id, path in payload["sources"].items()}
    work = Path.cwd()
    output = work / "export"
    try:
        if manifest["kind"] == "image":
            _render_image(manifest, sources, output)
        else:
            VideoComposition(manifest, sources, work, time.monotonic() + MAX_RENDER_SECONDS).render(output)
    except RenderError as exc:
        # Only application-generated errors cross the process boundary.
        print(str(exc))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
