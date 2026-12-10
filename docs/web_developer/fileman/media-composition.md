# Media Project recipe v1

A recipe describes a finished PNG or MP4. The recipe contains project-local source IDs from Fileman's authorized source list and ordinary editable settings. Object keys and enum values are case sensitive. Omit optional settings to use defaults.

## Canvas and layers

Every recipe has `version: 1`, `kind` of `"image"` or `"video"`, and integer `width` and `height` in pixels. Image canvases support up to 4,096 on either edge and 8,388,608 pixels in total. Video canvases require even dimensions up to 1,920 on either edge and at most 2,073,600 pixels in total. `background` defaults to transparent for images and black for videos. Colors accept `#RRGGBB` or `#RRGGBBAA`. Video flattens background transparency over black.

An optional array of `layers` draws entries in order, from back to front. A recipe allows up to 24 layers total. Positions start at the canvas's top-left corner and use integer pixels. Image and rectangle layer boxes must fit in the canvas.

| Layer | Required keys | Optional keys |
| --- | --- | --- |
| Image | `type: "image"`, `source_id`, `x`, `y`, `width`, `height` | `fit`, `crop` |
| Rectangle | `type: "rect"`, `x`, `y`, `width`, `height`, `color` | Integer `stroke_width` from 1 through 64, bounded by the box dimensions. Omission fills the rectangle. |
| Text | `type: "text"`, `text`, `x`, `y` | `font_size` from 8 through 256, default 32. `color` defaults to white. |

A source ID is a positive JSON integer at most 9,007,199,254,740,991. Up to 24 may appear in one recipe. The renderer uses the bundled Pillow font, which has limited script coverage. Captions support line breaks, up to eight lines, and up to 280 characters. The canvas clips overflow.

`fit` is `"contain"` by default and centers the original aspect ratio inside the box. Use `"cover"` to fill the box with a centered crop. Optional `crop` is an object with integer `x`, `y`, `width` and `height` in source pixels after display orientation, applied before fitting.

This product graphic keeps the imported alpha and can be exported again after changing its headline.

```json
{
  "version": 1,
  "kind": "image",
  "width": 1200,
  "height": 1000,
  "layers": [
    {"type": "image", "source_id": 1, "x": 100, "y": 140, "width": 1000, "height": 810},
    {"type": "text", "text": "Now shipping", "x": 100, "y": 40, "font_size": 58}
  ]
}
```

## Video timeline

A video recipe requires one to sixteen `segments` in playback order. Each has `type` of `"video"` or `"image"`, `source_id`, and integer `duration_ms` of at least 100. The whole timeline is limited to 120 seconds. The renderer rounds cumulative segment boundaries to the closest 30 fps frame. Segments can set a `fit`, a source-pixel `crop` and their own `layers`.

For video segments, `start_ms` sets the source in-point and defaults to zero. The requested interval must fit the source and fall within its first ten minutes. `mute` defaults to false. `volume` scales source audio from 0 through 1 and defaults to 1. Stills and clips without source audio have silence. Optional `narration` takes a recording's `source_id` and optional `volume` from 0 through 1. It begins at the start of the timeline and mixes with clip audio through a peak limiter. Audio volume controls are gain adjustments.

For video only, all layer types accept integer `start_ms` and `end_ms`, starting at zero and defaulting to the active timeline's beginning and end. Global layers use output time. Segment layers use that segment's output time and draw above global layers. A layer is visible from its start through the last frame before its end.

This screenshot walkthrough combines an outline and editable caption, a detail crop, a trimmed silent clip and a recording.

```json
{
  "version": 1,
  "kind": "video",
  "width": 1280,
  "height": 720,
  "segments": [
    {
      "type": "image",
      "source_id": 1,
      "duration_ms": 3600,
      "layers": [
        {"type": "rect", "x": 900, "y": 470, "width": 180, "height": 70, "stroke_width": 6,
         "color": "#FFCE3B", "start_ms": 750, "end_ms": 3200},
        {"type": "text", "text": "Select Save", "x": 80, "y": 48, "start_ms": 750}
      ]
    },
    {
      "type": "image", "source_id": 1, "duration_ms": 1600, "fit": "cover",
      "crop": {"x": 850, "y": 395, "width": 320, "height": 180}
    },
    {"type": "video", "source_id": 2, "start_ms": 1400, "duration_ms": 1800, "mute": true}
  ],
  "narration": {"source_id": 3, "volume": 0.9}
}
```
