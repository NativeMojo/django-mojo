"""Exercise exported bytes using actual Pillow and FFmpeg media fixtures."""

import json
import shutil
import subprocess
from array import array
from copy import deepcopy
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import SkipTest

from testit import helpers as th


def _video_tools():
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        raise SkipTest("local video composition requires FFmpeg and ffprobe")


def _ffmpeg(*arguments):
    return subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-y", *map(str, arguments)],
        check=True, capture_output=True, timeout=30,
    ).stdout


def _source_clip(path, first, second=None):
    # Each clip includes a real audio signal. A changing first clip distinguishes
    # source trimming from shortening the export around the original first frame.
    if second:
        inputs = ["-f", "lavfi", "-i", f"color=c={first}:s=160x80:r=30:d=0.5",
                  "-f", "lavfi", "-i", f"color=c={second}:s=160x80:r=30:d=0.5",
                  "-f", "lavfi", "-i", "sine=frequency=500:sample_rate=48000:duration=1",
                  "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]", "-map", "[v]", "-map", "2:a"]
    else:
        inputs = ["-f", "lavfi", "-i", f"color=c={first}:s=160x80:r=30:d=1",
                  "-f", "lavfi", "-i", "sine=frequency=500:sample_rate=48000:duration=1"]
    _ffmpeg(*inputs, "-c:v", "libx264", "-threads", "2", "-pix_fmt", "yuv420p", "-c:a", "aac",
            "-metadata", "title=private source label", path)


def _frame(path, timestamp):
    from PIL import Image

    data = _ffmpeg("-ss", timestamp, "-i", path, "-frames:v", "1", "-threads", "1", "-f", "image2pipe",
                   "-vcodec", "png", "pipe:1")
    return Image.open(BytesIO(data))


def _probe(path, frame_count):
    data = subprocess.run(
        ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
        check=True, capture_output=True, timeout=10,
    ).stdout
    probe = json.loads(data)
    video, audio = probe["streams"]
    assert (video["codec_name"], audio["codec_name"]) == ("h264", "aac"), "browser MP4 must contain H.264 and AAC"
    assert (video["width"], video["height"]) == (128, 96), "output canvas must match the recipe"
    assert video["avg_frame_rate"] == "30/1", "the exported timeline must have exact 30 fps timestamps"
    assert video["nb_frames"] == str(frame_count), "the ordered timeline must have the expected frame count"
    assert abs(float(probe["format"]["duration"]) - frame_count / 30) <= 1 / 30, "mux duration drifted from the timeline"
    assert "title" not in probe["format"].get("tags", {}), "source metadata must stay out of the export"


def _audio_peak(path, start="0", duration="0.15"):
    data = _ffmpeg("-ss", start, "-i", path, "-t", duration, "-map", "0:a:0", "-f", "s16le", "pipe:1")
    samples = array("h", data)
    assert samples, "the selected export range must contain audio samples"
    return max(abs(sample) for sample in samples)


def _video(*segments, **options):
    return {"version": 1, "kind": "video", "width": 128, "height": 96, "segments": list(segments), **options}


def _image(*layers):
    return {"version": 1, "kind": "image", "width": 128, "height": 96, "layers": list(layers)}


def _color(frame, point, expected, message):
    actual = frame.getpixel(point)
    assert all(abs(left - right) <= 24 for left, right in zip(actual, expected)), f"{message}: got {actual}"


@th.django_unit_test()
def test_recipe_bounds_and_source_remapping(opts):
    from mojo.apps.fileman.renderer.media_composition import ManifestError, remap_source_ids, source_ids, validate_manifest

    placement = {"type": "image", "source_id": 2, "x": 0, "y": 0, "width": 32, "height": 32}
    segment = {"type": "video", "source_id": 1, "duration_ms": 600, "layers": [placement]}
    good = _video(segment, narration={"source_id": 3}, layers=[placement])
    assert validate_manifest(good, "video") == good, "validation must keep the authored recipe intact"
    assert source_ids(good) == {1, 2, 3}, "all source slots must be accounted for before rendering or copying"
    copied = remap_source_ids(good, {1: 11, 2: 22, 3: 33})
    # JSON callers have separate objects for each placement, including reused sources.
    assert source_ids(copied) == {11, 22, 33}, "copy must replace references in their actual recipe slots"
    assert source_ids(good) == {1, 2, 3}, "copy must leave the original revision intact"
    invalid_cases = [
        _video({**segment, "source_id": True}),
        _video({**segment, "source_id": "1"}),
        _video({**segment, "url": "https://example.invalid/media"}),
        _video({**segment, "duration_ms": 120001}),
        _video({**segment, "volume": float("nan")}),
        _video({**segment, "start_ms": -1}),
        _video({**segment, "layers": [{**placement, "end_ms": 601}]}),
        {**good, "version": True}, {**good, "width": 127},
        _video(segment, layers=[placement] * 24), _image({**placement, "start_ms": 0}),
    ]
    for bad in invalid_cases:
        try:
            validate_manifest(bad, bad["kind"])
        except ManifestError:
            continue
        assert False, f"invalid recipe was accepted: {bad}"


@th.django_unit_test()
def test_rgba_cutout_headline_and_atomic_failure(opts):
    from PIL import Image
    from mojo.apps.fileman.renderer.media_composition import RenderError, render

    with TemporaryDirectory() as directory:
        work = Path(directory)
        source = work / "source.png"
        sprite = Image.new("RGBA", (40, 40))
        sprite.paste((211, 34, 82, 155), (8, 8, 32, 32))
        sprite.save(source)
        original = source.read_bytes()
        layers = [
            {"type": "image", "source_id": 1, "x": 12, "y": 40, "width": 40, "height": 40},
            {"type": "text", "x": 8, "y": 8, "font_size": 18, "text": "Spring launch"},
        ]
        first, second = work / "v1.png", work / "v2.png"
        render(_image(*layers), {1: source}, first)
        revised = deepcopy(layers)
        revised[1]["text"] = "Now shipping"
        render(_image(*revised), {1: source}, second)
        with Image.open(first) as before, Image.open(second) as after:
            assert before.mode == "RGBA", "the downloadable PNG must retain alpha"
            assert before.getpixel((13, 42))[3] == 0, "outside the cutout must stay transparent"
            assert before.getpixel((32, 60)) == (211, 34, 82, 155), "native-size product pixels must survive the export"
            assert before.crop((0, 40, 128, 96)).tobytes() == after.crop((0, 40, 128, 96)).tobytes(), "changing a headline must leave the product unchanged"
            assert before.crop((0, 0, 128, 32)).tobytes() != after.crop((0, 0, 128, 32)).tobytes(), "both written PNGs must display their own headline"
        saved = second.read_bytes()
        revised[0]["crop"] = {"x": 20, "y": 20, "width": 40, "height": 40}
        try:
            render(_image(*revised), {1: source}, second)
        except RenderError:
            pass
        else:
            assert False, "a crop extending beyond the imported image must fail"
        assert second.read_bytes() == saved, "a failed render must preserve an existing output"
        assert source.read_bytes() == original, "exports must preserve the original source bytes"
        assert not list(work.glob(".media-project-*")), "temporary overflow and decode scratch must be removed"


@th.django_unit_test()
def test_polish_video_trim_crop_fit_headline_and_mute(opts):
    _video_tools()
    from mojo.apps.fileman.renderer.media_composition import render

    with TemporaryDirectory() as directory:
        work = Path(directory)
        source, output = work / "source.mov", work / "output.mp4"
        _source_clip(source, "magenta", "green")
        headline = {"type": "text", "x": 8, "y": 8, "font_size": 18, "text": "Fresh"}
        recipe = _video({
            "type": "video", "source_id": 1, "start_ms": 500, "duration_ms": 400, "mute": True,
            "fit": "contain", "crop": {"x": 10, "y": 10, "width": 140, "height": 60},
        }, layers=[headline])
        render(recipe, {1: source}, output)
        _probe(output, 12)
        frame = _frame(output, "0.10")
        _color(frame, (96, 56), (0, 128, 0), "trim must start in the second portion of the original clip")
        _color(frame, (120, 6), (0, 0, 0), "contain must preserve aspect ratio and letterbox")
        assert max(frame.crop((8, 8, 51, 21)).getdata())[0] > 180, "rendered movie must contain the caption"
        assert _audio_peak(output) < 30, "muting a source with audio must render silence"


@th.django_unit_test()
def test_ordered_trimmed_clips_preserve_sound_and_new_revision(opts):
    _video_tools()
    from mojo.apps.fileman.renderer.media_composition import render

    with TemporaryDirectory() as directory:
        work = Path(directory)
        red, blue, green = [work / f"{name}.mp4" for name in ("red", "blue", "green")]
        for path in (red, blue, green):
            _source_clip(path, path.stem)
        sources = {1: red, 2: blue, 3: green}
        first, second = work / "v1.mp4", work / "v2.mp4"
        clips = [
            {"type": "video", "source_id": 2, "start_ms": 100, "duration_ms": 317, "fit": "cover"},
            {"type": "video", "source_id": 1, "start_ms": 50, "duration_ms": 583, "fit": "cover", "volume": 0.5},
        ]
        render(_video(*clips), sources, first)
        render(_video(clips[0], {**clips[1], "source_id": 3}), sources, second)
        for output in (first, second):
            _probe(output, 27)
            _color(_frame(output, "0.10"), (64, 48), (0, 0, 255), "first listed source must play first")
        _color(_frame(first, "0.70"), (64, 48), (255, 0, 0), "previous export must keep its original second clip")
        _color(_frame(second, "0.70"), (64, 48), (0, 128, 0), "new export must use its replacement second clip")
        first_peak, second_peak = _audio_peak(first, "0.13"), _audio_peak(first, "0.60")
        assert first_peak > 800, "unmuted source audio must survive the export"
        assert 0.3 < second_peak / first_peak < 0.7, "per-clip volume must attenuate the audio during the second clip"


@th.django_unit_test()
def test_marketing_video_from_stills_and_logo(opts):
    _video_tools()
    from PIL import Image
    from mojo.apps.fileman.renderer.media_composition import render

    with TemporaryDirectory() as directory:
        work = Path(directory)
        still, logo, output = work / "product.png", work / "logo.png", work / "output.mp4"
        Image.new("RGB", (128, 96), "#B52919").save(still)
        Image.new("RGBA", (16, 16), "#19D010").save(logo)
        segments = [
            {"type": "image", "source_id": 1, "duration_ms": 400},
            {"type": "image", "source_id": 1, "duration_ms": 400, "layers": [
                {"type": "text", "text": "Shop now", "x": 12, "y": 52, "font_size": 20},
            ]},
        ]
        layers = [
            {"type": "image", "source_id": 2, "x": 90, "y": 8, "width": 16, "height": 16},
            {"type": "text", "text": "Launching", "x": 12, "y": 8, "font_size": 20, "end_ms": 400},
        ]
        render(_video(*segments, layers=layers), {1: still, 2: logo}, output)
        _probe(output, 24)
        initial, final = _frame(output, "0.10"), _frame(output, "0.60")
        _color(initial, (98, 16), (25, 208, 16), "logo pixels must be present in the export")
        _color(final, (98, 16), (25, 208, 16), "global logo must remain visible through the timeline")
        _color(final, (70, 40), (181, 41, 25), "product pixels must be retained from the selected still")
        assert any(pixel[1] > 175 for pixel in initial.crop((12, 8, 78, 29)).getdata()), "the first shot must show its headline"
        assert any(pixel[1] > 175 for pixel in final.crop((12, 52, 86, 75)).getdata()), "the last shot must show its call to action"
        _color(final, (17, 10), (181, 41, 25), "the global headline must end by its scheduled time")


@th.django_unit_test()
def test_real_screenshot_timed_highlight_crop_and_narration(opts):
    _video_tools()
    from PIL import Image
    from mojo.apps.fileman.renderer.media_composition import render

    with TemporaryDirectory() as directory:
        work = Path(directory)
        screenshot, voice, output = work / "screenshot.png", work / "voice.wav", work / "output.mp4"
        image = Image.new("RGB", (128, 96), "#244488")
        image.paste((110, 155, 208), (48, 48, 98, 90))
        image.save(screenshot)
        _ffmpeg("-f", "lavfi", "-i", "sine=frequency=660:sample_rate=48000:duration=0.37", voice)
        original = screenshot.read_bytes()
        full = {"type": "image", "source_id": 1, "duration_ms": 500, "layers": [
            {"type": "rect", "color": "#F6DD20", "stroke_width": 3, "x": 41, "y": 41, "width": 64,
             "height": 51, "start_ms": 150, "end_ms": 400},
            {"type": "text", "text": "Select Save", "x": 9, "y": 7, "font_size": 18, "start_ms": 150},
        ]}
        detail = {"type": "image", "source_id": 1, "duration_ms": 500, "fit": "cover",
                  "crop": {"x": 48, "y": 48, "width": 50, "height": 42}}
        render(_video(full, detail, narration={"source_id": 2}), {1: screenshot, 2: voice}, output)
        _probe(output, 30)
        before, during, after = [_frame(output, time) for time in ("0.05", "0.25", "0.45")]
        _color(before, (65, 42), (36, 68, 136), "callout must begin after the clean screenshot")
        _color(during, (65, 42), (246, 221, 32), "callout stroke must appear during its cue")
        _color(after, (65, 42), (36, 68, 136), "callout must disappear at the end of its cue")
        _color(during, (75, 62), (110, 155, 208), "outline must retain the original button inside it")
        _color(_frame(output, "0.75"), (8, 8), (110, 155, 208), "detail shot must crop the actual screenshot pixels")
        assert _audio_peak(output, "0.15") > 700, "narration must be audible over the screenshot at its start"
        assert _audio_peak(output, "0.75") < 40, "short narration must leave the remainder of the video silent"
        assert screenshot.read_bytes() == original, "callouts and crops must preserve the source screenshot"


@th.django_unit_test()
def test_source_playlist_cannot_reference_a_second_local_file(opts):
    _video_tools()
    from mojo.apps.fileman.renderer.media_composition import RenderError, render

    with TemporaryDirectory() as directory:
        work = Path(directory)
        second_source, playlist, output = [work / name for name in ("original.mp4", "input.txt", "output.mp4")]
        _source_clip(second_source, "blue")
        playlist.write_text("ffconcat version 1.0\nfile 'original.mp4'\n", encoding="ascii")
        recipe = _video({"type": "video", "source_id": 1, "duration_ms": 300})
        try:
            render(recipe, {1: playlist}, output)
        except RenderError:
            pass
        else:
            assert False, "user-provided playlist bytes must not be able to read a second local file"
        assert not output.exists(), "a disallowed media container must not publish an output"
