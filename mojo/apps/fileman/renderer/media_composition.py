"""Render a Fileman Media Project from trusted, locally staged source files."""

import json
import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

from .media_recipe import (
    MAX_INPUT_BYTES, MAX_OUTPUT_BYTES, MAX_RENDER_SECONDS, MAX_SINGLE_INPUT_BYTES,
    ManifestError, RenderError, remap_source_ids, source_ids, validate_manifest,
)
from .process import RendererProcessError, RendererProcessTimeout, run

__all__ = ["ManifestError", "RenderError", "remap_source_ids", "render", "source_ids", "validate_manifest"]
_WORKER = Path(__file__).with_name("media_composition_worker.py").resolve()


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


def render(manifest, sources, output_path):
    """Write the recipe's PNG or MP4 atomically from worker-staged files."""
    kind = manifest.get("kind") if isinstance(manifest, dict) else None
    validate_manifest(manifest, kind)
    output = Path(output_path).absolute()
    local = _local_sources(manifest, sources, output)
    payload = json.dumps({
        "manifest": manifest,
        "sources": {source_id: str(path) for source_id, path in local.items()},
    }).encode("utf-8")
    try:
        with tempfile.TemporaryDirectory(prefix=".media-project-", dir=output.parent) as directory:
            rendered = Path(directory) / "export"
            try:
                result = run(
                    [sys.executable, _WORKER], input=payload, timeout=MAX_RENDER_SECONDS,
                    cwd=directory, env={"PATH": os.environ.get("PATH", os.defpath)},
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                )
            except RendererProcessTimeout:
                raise RenderError("local rendering exceeded the time limit") from None
            except RendererProcessError:
                raise RenderError("the local renderer could not start") from None
            if result.returncode:
                message = result.stdout.decode("utf-8", errors="replace")[:160].strip()
                raise RenderError(message or "the local renderer failed")
            if not 0 < rendered.stat().st_size <= MAX_OUTPUT_BYTES:
                raise RenderError("the export exceeded the output byte limit")
            os.replace(rendered, output)
    except OSError:
        raise RenderError("the local export could not be written") from None
