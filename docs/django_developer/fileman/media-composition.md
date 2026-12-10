# Local Media Project rendering

Fileman workers turn a saved Media Project revision into an RGBA PNG or a browser-playable H.264/AAC MP4. The recipe refers to project-local source IDs. The worker receives already authorized and staged source files and uses no external media or provider service.

`mojo.apps.fileman.renderer.media_composition` exposes these functions.

| Function | Contract |
| --- | --- |
| `validate_manifest(manifest, kind)` | Return the supplied document after strict v1 validation. Raise `ManifestError` for unsupported or invalid input. |
| `source_ids(manifest)` | Return the set of integer source IDs referenced by a previously validated recipe. |
| `remap_source_ids(manifest, mapping)` | Copy a validated recipe with IDs replaced from a complete old-to-new mapping. |
| `render(manifest, sources, output_path)` | Validate the recipe and write the encoded file. Pass a map of referenced integer IDs to private, immutable local file paths and an output path in a pre-existing, worker-owned directory. Failures raise `ManifestError` or `RenderError`, both subclasses of `ValueError`. |

The renderer publishes the completed file with an atomic rename. A decode or encode failure leaves any preceding output in place. The caller owns source authorization, staging, storage and job state. The recipe format and examples are in the [client reference](../../web_developer/fileman/media-composition.md).

## Runtime requirements and limits

- PNG export uses Pillow. Still sources support the first frame of PNG, JPEG, WebP, GIF, BMP, TIFF and AVIF where the corresponding Pillow decoder is installed. Applied orientation is reflected in the crop coordinate system.
- MP4 export requires FFmpeg and ffprobe on the worker path with H.264 encoding through `libx264`, AAC encoding, and the standard crop, scale, overlay, audio mix and concat capabilities. Video sources use MP4/QuickTime, Matroska/WebM, AVI, MPEG-TS or Ogg with a supported video decoder and readable duration. Narration also accepts WAV, MP3, AAC, FLAC and AIFF. Attached album art is excluded from video segment selection.
- Each input file is limited to 128 MiB, and files referenced by one render total at most 256 MiB. Source images and video frames are limited to 8,192 pixels on an edge and 16,777,216 pixels in area. The output byte limit is 128 MiB.
- The raster and video work runs in a supervised local subprocess with a 480-second wall-clock limit and a reduced environment. Input probing, stream counts, decoder allocations, clip bitrates and intermediate files have separate limits. Plan for up to 560 MiB of renderer scratch per concurrent export in addition to the staged source files. Scratch resides beside the requested output and is removed with the attempt.
- Source demuxers and protocols are allowlisted. The FFmpeg filter graph and its intermediate playlist are generated from validated values. Output settings are fixed and source tags and chapters are excluded.
