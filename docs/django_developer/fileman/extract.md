# Text out of documents — `services.extract`

`extract(file)` returns the words in one completed file, cut to a size
limit, or a few page pictures where there are no words to take, or one
coded reason why neither. It runs inside a job, never in a request. It reads
the file and stores nothing: no model, no column, no migration. A project
sees no change until something calls it.

```python
from mojo.apps.fileman.services.extract import extract

result = extract(file)                    # a completed fileman.File
result = extract(file, max_chars=4000)    # may only lower the setting
```

## The result: `Extracted`

| Field | Meaning |
|---|---|
| `kind` | `"text"`, `"images"` or `"none"` |
| `text` | The words, cleaned and cut at a whitespace boundary. A scan may carry a little thin text alongside its pictures |
| `images` | `[(jpeg_bytes, "image/jpeg"), ...]`. Each one passes `llm_images.image_block` and fits Bedrock's per-image cap for Claude (3,750,000 bytes) |
| `truncated` | True when the result covers only part of the document: text past the character or byte limit, pages past the page limit, more pages than pictures, `pdftotext` stopped at its output limit, or an office file read from a `document_preview` (always) |
| `pages` | Pages covered; 0 for files without pages |
| `reason` | Why `kind` is `"none"`; see below |
| `source` | `"original"`, or `"document_pdf"` / `"document_preview"` when an office file was read through its PDF copy |
| `sections` | PDF text only: `[{"page": n, "start": i, "end": j}]`, each page's offsets in `text`. Pages past the character cut are dropped; a page the cut falls inside is shortened. `[]` for other files |
| `pages_total` | The document's page count when it ended within the pages read; 0 when unknown |

### Reasons

| Reason | Meaning |
|---|---|
| `type` | Not a type that is read: archives, audio, video, executables, vector drawings (SVG), PowerPoint, OpenDocument, unknown types, binary bytes behind a text name, an image Pillow will not open |
| `too_large` | The source is over `FILEMAN_EXTRACT_MAX_BYTES`, or an image is over 50 megapixels |
| `no_text` | Nothing readable: empty text, or a scan whose pages gave no usable picture |
| `not_ready` | Ask again later. The upload is still pending or uploading, or an office file is young enough that its PDF copy may still appear |
| `no_pdf` | An office file has no PDF copy: both PDF roles are switched off for its group, or the file is older than two hours and no copy was made. Regenerating its renditions makes it readable |
| `convert_failed` | An office file older than two hours whose PDF copy failed |
| `tool_missing` | `pdftotext` or `pdftoppm` is not installed. Logged once per process; it never fails an upload |
| `timeout` | A tool ran past `FILEMAN_EXTRACT_TIMEOUT` |
| `error` | Anything else: a damaged or password-protected PDF, a large lossless JPEG (Pillow refuses to shrink one), a storage error, a failed or expired upload |

`not_ready` is the only reason that means "ask again later". Whether to retry
a transient `error` is the caller's call.

## What is read, and how

| File | How |
|---|---|
| Text: `text/*`, JSON, XML, YAML, CSV, source code, or a text extension sent as a generic or office type (a Windows CSV arrives as `application/vnd.ms-excel`) | Only the first `4 × max_chars + 4096` bytes are read, and never more than `FILEMAN_EXTRACT_MAX_BYTES`; a longer file is read as that prefix and marked `truncated`. UTF-8 and UTF-16 BOMs are honoured; otherwise strict UTF-8, then cp1252. A NUL byte or over 30% control characters is `type` |
| PDF | `pdftotext`, up to `FILEMAN_EXTRACT_MAX_PAGES` pages. It asks for one page more, to learn whether the document goes on. Each page is cleaned on its own and pages are joined with one blank line (`join_pages`), so every page keeps its offsets in `sections` |
| Word, Excel | The finished PDF copy fileman already made (`document_pdf`, else `document_preview`), then the PDF path. LibreOffice is never run here. Text read from a `document_preview` is always reported `truncated`: a stored preview does not record the page cap it was cut with, so it can never be shown to hold the whole document |
| A PDF with fewer than 40 non-space characters per page (a scan) | `pdftoppm` page pictures, at most `FILEMAN_EXTRACT_MAX_IMAGES` and never past `FILEMAN_EXTRACT_MAX_PAGES` |
| An image (not SVG) | Pillow, in process: first frame, EXIF rotation, transparency on white, long side within `FILEMAN_EXTRACT_IMAGE_SIDE`, JPEG |

`text/html` is read as its source. There is no character recognition, no
reading inside archives, and no splitting into passages. A PDF marked "no
copying" is read like any other: poppler does not enforce that mark.

Word and Excel words arrive after the renditions job has made the PDF copy.
A group that switches both PDF roles off gets `no_pdf` for those files.
PowerPoint and OpenDocument are `type` until fileman makes PDF copies of them.

## System package

`poppler-utils` (`pdftotext`, `pdftoppm`) — the package fileman's PDF
thumbnails already need. Without it, PDFs and office files give
`tool_missing`; text files and images still work.

## Limits

| Setting | Default | Bounds |
|---|---|---|
| `FILEMAN_EXTRACT_MAX_BYTES` | `52428800` (50 MB) | The download, counted as it arrives, not from the size on the row. A PDF, office copy or image over it is `too_large`; a text file is read up to it |
| `FILEMAN_EXTRACT_MAX_PAGES` | `30` | Pages `pdftotext` reads |
| `FILEMAN_EXTRACT_MAX_CHARS` | `20000` | Characters returned |
| `FILEMAN_EXTRACT_MAX_IMAGES` | `3` | Pictures returned; never more than 5, the AI helper's cap |
| `FILEMAN_EXTRACT_IMAGE_SIDE` | `1568` | Long side of each picture, in pixels |
| `FILEMAN_EXTRACT_TIMEOUT` | `60` | Seconds per tool run, wall clock and CPU |
| `FILEMAN_EXTRACT_MEMORY_MB` | `1024` | Memory per tool run (`RLIMIT_AS`). **Linux only**: macOS cannot set it |

Each tool runs through `services/extract_child.py`, which sets the output,
memory, CPU and core-dump limits and then becomes the tool, under the bounded
runner in `renderer/process.py` (deadline and process-group kill). The disk
cap is per file: each file a tool writes may be at most 16 MiB
(`RLIMIT_FSIZE`), and the system stops the tool when one reaches it.
`pdftotext` writes one file, so its cap bounds the text run: what it wrote
before stopping is read and the result is marked `truncated`. `pdftoppm`
writes one JPEG per page, at most the picture count, so a scan run writes no
more than that many capped files; a `pdftoppm` run that stops for any reason,
the cap included, is `error` and no pictures are returned. Output goes to a file in a private work folder and is
never piped, so a small PDF that expands to gigabytes of text cannot fill
memory. The work folder (under `MOJO_TEMP_DIR` when set) is removed on every
path. Local names are fixed (`source.pdf`, `out.txt`, `page-N.jpg`), so the
uploaded name never reaches a command line. The tool gets only `PATH`,
`HOME` and `LANG`.

Over a limit is a coded reason, never a crash.

## Logs

No log line carries a file name, a storage path, extracted text or tool
output. An unexpected failure logs the file's pk and the exception's class
name only: storage error messages carry the path, which holds the uploaded
name.
