# MediaForge

MediaForge is a cross-platform command-line media downloader built on
[yt-dlp](https://github.com/yt-dlp/yt-dlp), FFmpeg, and
[Rich](https://github.com/Textualize/rich). It aims to provide dynamic quality
selection, real-time download progress, correct stream merging, and media
integrity validation — all from the terminal.

> **Project status: Phase 4 FFmpeg processing implemented.**
> The repository contains an installable package scaffold and six core
> library modules: domain error management, cross-platform filename handling,
> media format parsing/selection, yt-dlp metadata extraction, a real yt-dlp
> download engine, and lossless FFmpeg merging/remuxing. Downloading and
> FFmpeg processing are available at the Python library level. Rich progress
> reporting, FFprobe output validation, and the full CLI are **not yet
> implemented** and remain planned for later phases.

## Implemented components

### Error management (`mediaforge.errors`)

A domain exception hierarchy rooted at `MediaForgeError` covers configuration,
extraction, format selection, downloading, FFmpeg, output validation, disk
space, permissions, and filename failures. Callers can catch the base class
for user-facing handling or catch specific subclasses:

- `ExtractionError` → `InvalidURLError`, `UnsupportedURLError`,
  `AuthenticationRequiredError`, `MediaUnavailableError`
- `FormatSelectionError` → `InvalidQualityError`, `FormatUnavailableError`,
  `InvalidFormatError`
- `DownloadError` → `NetworkError`, `InterruptedDownloadError`
- `FFmpegError` → `FFmpegNotFoundError`, `FFmpegExecutionError`
  (with optional `command`, `returncode`, and `stderr` context)
- `FilenameError`, `ConfigurationError`, `OutputValidationError`,
  `DiskSpaceError`, `PermissionDeniedError`

### Filename management (`mediaforge.filenames`)

Cross-platform helpers that keep generated names to a single safe path
component:

- `sanitize_filename` — Unicode NFC normalization, replacement of illegal
  characters (`< > : " / \ | ? *`) and control characters, whitespace
  collapsing, stripping of trailing dots/spaces, prefixing of Windows reserved
  device names (`CON`, `NUL`, `COM1`, `LPT1`, etc.), UTF-8 byte-length limiting
  without splitting characters, and optional fallback for empty results.
- `normalize_extension` — validates extensions and normalizes them to lowercase
  without a leading dot.
- `build_filename` — combines a sanitized stem and normalized extension while
  accounting for extension length in the overall byte limit.
- `unique_path` — returns a non-existing path, appending ` (1)`, ` (2)`, etc.
  when needed; existing directories and broken symlinks are treated as taken.

### Media format management and selection (`mediaforge.formats`)

- `MediaFormat` / `MediaFormat.from_ytdlp` / `parse_formats` — immutable
  normalized view of format metadata (codecs, resolution, fps, bitrates, sizes,
  protocol). Optional numeric fields that are missing or invalid are treated as
  unknown; stream presence is derived from codecs.
- `Quality` / `parse_quality` — supported presets: `best`, `1080p`, `720p`,
  `480p`, `360p` (case-insensitive).
- `select_format` — selects the best format(s) for a quality constraint. A
  requested resolution is treated as a maximum height and is never silently
  exceeded.
- `select_formats_by_id` — selects explicit format IDs, supporting a single
  format ID or `video_id+audio_id`.
- `FormatSelection` — exposes selected `video`/`audio` formats, `format_ids`,
  `format_spec` (for example `137+140`), `needs_merge`, `is_audio_only`, and
  `selected_height`.

### Media metadata extraction (`mediaforge.extraction`)

- `extract_media(url, *, socket_timeout=30.0)` — validates an HTTP(S) URL, runs
  yt-dlp metadata extraction with downloading disabled, and returns an
  `ExtractionResult`. Playlists and multi-item results are rejected with
  `UnsupportedURLError`.
- `ExtractionResult` — exposes immutable `MediaMetadata` and normalized
  `MediaFormat` entries ready for the existing selection functions, plus
  `has_formats`.
- `MediaMetadata` — source and canonical webpage URLs, ID, title, description,
  uploader/channel, extractor, duration, dimensions, FPS, view count, and
  parsed upload date. Missing or invalid optional values are represented as
  `None` rather than fabricated.
- yt-dlp failures are classified into structured domain errors, including
  invalid or unsupported URLs, authentication/access restrictions (including
  DRM and private content), unavailable/removed/geo-restricted/not-live media,
  and network/HTTP failures. Exception chains are inspected while preserving
  the original cause.

### Media download engine (`mediaforge.downloader`)

- `download_media(extraction, selection, ...)` downloads the exact selected
  formats through yt-dlp. Its keyword-only options are `output_dir`,
  `filename_stem`, `socket_timeout` (default `30.0`), and `progress_hook`. It
  requires a selection produced from the supplied extraction result, creates
  the destination directory when needed, checks write access, and preflights
  known-size disk requirements before starting.
- A single muxed or audio-only format produces one file. A separate
  video-plus-audio selection downloads two independent files named with a
  `.f<format_id>` stream token. Pass the resulting `DownloadResult` to
  `mediaforge.ffmpeg.process_download` to merge them; `needs_merge` remains
  `True` for that result.
- Output names are sanitized and collision-safe. Existing files and stale
  `.part`/`.ytdl` sidecars cause a new unique path to be allocated rather than
  overwritten. Formats whose extension is unknown use yt-dlp's actual extension
  instead of being given a fabricated one.
- Every download is invoked with the exact selected format ID, with playlist
  handling, metadata sidecars, thumbnails, and post-download fixups disabled.
  Downloads can be resumed where yt-dlp supports it.
- Each output is verified to be a non-empty regular file inside the destination
  directory, with no remaining partial-download sidecars and with metadata
  identifying the selected format. On failure or interruption, artifacts
  created by the call are cleaned up; pre-existing files are preserved.
- Downloader, filesystem, disk-space, permission, format, network, and
  authentication failures are mapped to the structured domain errors described
  above, preserving the original exception as the cause.
- `DownloadedFile` exposes `format`, `path`, and `size_bytes`, plus `is_video`
  and `is_audio`. `DownloadResult` exposes `metadata`, `selection`,
  `output_dir`, `files`, `completed`, `paths`, `primary_path`, `video_path`,
  `audio_path`, `needs_merge`, `is_audio_only`, and `total_bytes`.
- `progress_hook` is passed through unchanged to yt-dlp progress callbacks;
  MediaForge does not render a terminal progress display in this phase.

### FFmpeg media processing (`mediaforge.ffmpeg`)

- `find_ffmpeg(executable=None)` locates `ffmpeg` on `PATH` or validates an
  explicit name/path and returns its resolved absolute path. Missing or
  unusable executables raise `FFmpegNotFoundError`.
- `select_container(selection)` chooses a lossless target container for a
  separate video/audio selection. MP4 is chosen only when both stream codecs
  are known to be MP4-compatible (`avc1`, `avc3`, `h264`, `hev1`, `hvc1`,
  `hevc`, `av01`, `av1`, `mp4v` for video; `aac`, `mp4a`, `mp3` for audio,
  including versioned codec strings such as `avc1.640028` and `mp4a.40.2`).
  Every other or unknown combination falls back conservatively to MKV.
- `merge_video_audio(video_path, audio_path, *, selection=None, container=None,
  output_dir=None, output_stem=None, ffmpeg_executable=None, timeout=None)`
  combines separate streams with FFmpeg stream copy (`-map 0:v:0 -map 1:a:0
  -c copy`). Output is never transcoded. Without an explicit `container`, the
  supplied selection determines MP4 versus MKV; without a selection, MP4-safe
  file extensions (`.mp4`, `.m4v`, `.mov`, `.m4a`, `.aac`, `.mp3`) are used as
  a conservative fallback and everything else uses MKV. The default output
  directory is the video's directory; when a selection is present, a trailing
  `.f<format_id>` stream token is removed from the default output stem.
- `remux_media(source_path, *, container, output_dir=None, output_stem=None,
  ffmpeg_executable=None, timeout=None)` copies all streams (`-map 0 -c copy`)
  into an explicit `mp4` or `mkv` container. Existing files are never
  overwritten; collisions receive ` (1)`, ` (2)`, and so on.
- `process_download(result, *, container=None, output_dir=None,
  output_stem=None, remove_sources=False, ffmpeg_executable=None, timeout=None)`
  connects processing to `DownloadResult`. Separate video/audio downloads are
  merged, single files are remuxed only when an explicit different `container`
  is requested, and otherwise a single file is returned unchanged without
  requiring FFmpeg. Original downloaded files are preserved by default; setting
  `remove_sources=True` removes them only after a new processed output has been
  successfully published, including on merge or remux success.
- `ProcessedMedia` is an immutable result with `path`, `container`, `size_bytes`,
  `operation` (`"merge"`, `"remux"`, or `"none"`), and `source_paths`.
- Processing is lossless and container labels reflect the actual target
  container requested from FFmpeg. MP4 is never faked for incompatible streams;
  only `mp4` and `mkv` outputs are supported, and unsupported containers raise
  `FFmpegError`.
- FFmpeg writes to a hidden `.mediaforge-*.{mp4|mkv}` temporary file inside the
  destination directory. Success requires exit code zero and a non-empty,
  regular, non-symlink output inside that directory. Publication uses an
  exclusive placeholder and atomic `os.replace`; existing files, sidecars, case
  variants, and Unicode-equivalent names are treated as occupied. Temporary
  files are removed after failures, timeouts, and interruptions.
- FFmpeg failures are mapped to structured domain errors:
  `FFmpegNotFoundError`, `FFmpegExecutionError` (with `command`, `returncode`,
  and `stderr`), `DiskSpaceError`, `PermissionDeniedError`, `FFmpegError`, and
  `FilenameError`. Optional `timeout` must be positive and finite.
- FFprobe output validation is not performed in this phase; the module verifies
  exit status and the resulting file's filesystem properties.

## Main features

The following capabilities summarize the project; status tags indicate what
already exists at the library level versus what still requires implementation.

- **Media extraction (library implemented; CLI wiring planned):** via the
  yt-dlp Python API, including available formats, title, duration, website
  details, codecs, resolutions, and estimated sizes.
- **Quality selection (library implemented; CLI/download wiring planned):**
  best available, 1080p, 720p, 480p, 360p, or a specific available format. A
  requested maximum resolution is never silently exceeded.
- **Filename handling (library implemented; CLI wiring planned):** safe
  cross-platform output names and collision-free path generation.
- **Error management (library implemented):** structured domain errors for use
  by the extraction, download, FFmpeg, and validation layers.
- **Download engine (library implemented; CLI wiring planned):** downloads
  exact selected formats through yt-dlp with safe collision-free output paths,
  known-size disk-space checks, completed-file verification, failure cleanup,
  and structured error mapping. Separate video/audio selections produce two
  verified files that can be handed to the FFmpeg processing module.
- **FFmpeg integration (library implemented; CLI wiring planned):** lossless
  merging and remuxing with stream copy, preferring MP4 when codecs are known
  to be compatible and falling back to MKV otherwise. No transcoding, no
  overwritten files, no mislabeled containers, and verified safe publication.
- **Output validation (planned):** FFprobe verification of file existence,
  nonzero size, readable container, and expected video/audio streams before
  success is reported. Current FFmpeg processing verifies exit status and
  output filesystem properties but does not probe streams with FFprobe.
- **Rich terminal UI (planned):** title, selected quality, percentage,
  downloaded and total size, speed, ETA, and completion/error states, driven by
  real download callbacks.

MediaForge does not attempt to bypass DRM or website access controls.

## Technology stack

| Component | Purpose |
| --- | --- |
| Python 3.11 | Application runtime |
| yt-dlp | Media extraction and downloading |
| FFmpeg | Stream merging and remuxing |
| FFprobe | Output validation (planned) |
| Rich | Terminal interface and progress display |
| Pytest | Automated testing |

## Prerequisites

- **Python 3.11 or newer** (3.11 is the reference version).
- **FFmpeg** available on `PATH`, or supplied with `ffmpeg_executable`, for
  merging separate video/audio streams and remuxing containers.
- **FFprobe** is not yet invoked; it will be required when the planned output
  validation phase is implemented.
- A working network connection for downloads.

Verify your tools:

```bash
python3.11 --version
ffmpeg -version
ffprobe -version
```

## Installation

### macOS

```bash
# Install FFmpeg/FFprobe and Python 3.11 with Homebrew
brew install ffmpeg python@3.11

# Clone the repository
git clone git@github.com:taji-mohammadmahdi/MediaForge.git
cd MediaForge

# Create and activate a virtual environment
python3.11 -m venv .venv
source .venv/bin/activate

# Install MediaForge in editable mode with development dependencies
python -m pip install --upgrade pip
pip install -e ".[dev]"
```

### Linux

Use your distribution's package manager to install FFmpeg and Python 3.11, then
follow the same virtual environment and editable-install steps as macOS. For
example, on Debian/Ubuntu:

```bash
sudo apt update
sudo apt install ffmpeg python3.11 python3.11-venv
```

### Windows

Install FFmpeg (for example with `winget install Gyan.FFmpeg` or Chocolatey) and
ensure `ffmpeg.exe`/`ffprobe.exe` are on `PATH`. Install Python 3.11 from
python.org, then create a virtual environment and run the same
`pip install -e ".[dev]"` command from PowerShell.

> Only the macOS path has been verified during initial development. Other
> platform instructions follow standard tooling and should be validated before
> being treated as supported.

## Usage

The CLI currently supports only `--version` and a status message. Full `info`
and `download` commands are planned and are not yet available:

```bash
# Inspect available formats for a URL
mediaforge info "https://example.com/video"

# Download the best available quality
mediaforge download "https://example.com/video"

# Download at most 720p
mediaforge download "https://example.com/video" --quality 720p

# Choose a specific format by ID
mediaforge download "https://example.com/video" --format 137+140

# Set an output directory
mediaforge download "https://example.com/video" --output ./downloads
```

The extraction, format-selection, download, and FFmpeg processing libraries
can be used directly:

```python
from mediaforge.downloader import download_media
from mediaforge.extraction import extract_media
from mediaforge.ffmpeg import process_download, remux_media
from mediaforge.formats import select_format

extraction = extract_media("https://example.com/video")
selection = select_format(extraction.formats, "720p")
download = download_media(extraction, selection, output_dir="./downloads")
processed = process_download(download)
print(processed.path)
print(processed.operation)
print(processed.size_bytes)
```

An actual download requires a working network connection. For a separate
video/audio selection, `download.paths` contains both verified files and
`download.needs_merge` is `True`; `process_download(download)` merges them
losslessly into one MP4 or MKV file using the selection metadata. Original
downloads are preserved by default. Pass `remove_sources=True` to remove them
only after a new processed file has been published successfully.

For a single downloaded file, `process_download(download)` returns a `"none"`
result containing the existing verified file without invoking FFmpeg. An
explicit different container requests a remux, for example
`process_download(download, container="mkv", output_dir="./processed")`.
Direct processing is also available:

```python
from mediaforge.ffmpeg import merge_video_audio, remux_media

merged = merge_video_audio(
    "./downloads/Video.f137.mp4",
    "./downloads/Audio.f140.m4a",
    selection=selection,
    output_dir="./processed",
)
remuxed = remux_media(
    "./downloads/Recording.mp4",
    container="mkv",
    output_dir="./processed",
)
```

All processing uses FFmpeg stream copy (`-c copy`) and never transcodes. On
failures, no partial output is published and temporary files are removed.

## Quality selection

Quality selection is implemented in `mediaforge.formats` as a **maximum
resolution constraint**:

- `best` — highest quality available for the source.
- `1080p`, `720p`, `480p`, `360p` — select the best stream whose height does not
  exceed the requested value.
- A specific format ID may be selected with `select_formats_by_id`; two IDs can
  be combined as `video_id+audio_id`.

Behavior details:

- Formats with an unknown video height are excluded while a height cap is
  active, so the cap cannot be exceeded by an unverified resolution.
- If the best eligible video format already includes audio, it is selected
  directly. If it is video-only and audio-only formats exist, the best audio
  stream is selected for merging.
- If no audio-only format exists but a muxed format satisfies the cap, the best
  muxed format is preferred so the output retains audio.
- If a source has no video formats at all, the best audio-only format is
  selected.
- If video formats exist but none satisfy the requested maximum height,
  `FormatUnavailableError` is raised with the available heights instead of
  silently exceeding the request. CLI integration is still planned.

## Output format behavior

FFmpeg processing is implemented and always performs stream copy without
transcoding:

- MP4 is preferred when the selected video and audio codecs are known to be
  MP4-compatible.
- MKV is used automatically whenever MP4 compatibility cannot be established,
  so streams can be copied without re-encoding.
- An explicit `container="mp4"` or `container="mkv"` overrides automatic
  selection; unsupported containers are rejected with `FFmpegError`.
- MediaForge never renames a file to `.mp4` when its actual container is not
  MP4. Output extensions are derived from the target container passed to
  FFmpeg, and FFmpeg failure prevents publication.
- Existing files are never overwritten. Processed output names are sanitized
  and allocated a collision-free ` (1)`, ` (2)`, ... name when needed.
- Temporary output lives inside the destination directory as
  `.mediaforge-*.{mp4|mkv}` and is published only after verification. Failed,
  timed-out, or interrupted operations clean up their temporary artifacts and
  preserve original sources.

## FFmpeg requirements

FFmpeg must be discoverable on `PATH`, or an explicit executable can be passed
with `ffmpeg_executable`. `find_ffmpeg()` validates detection and raises
`FFmpegNotFoundError` when the binary is missing or unusable. FFmpeg is invoked
with a command list (no shell) to merge separate video and audio streams and
to remux containers.

FFprobe is still planned for the output validation phase and is not invoked by
the current FFmpeg processing module. Single-file no-op processing does not
require FFmpeg at all.

## Troubleshooting

- **`ffmpeg` or `ffprobe` not found** — install FFmpeg and confirm both binaries
  are on `PATH` (`which ffmpeg`, `which ffprobe`), or pass
  `ffmpeg_executable` to the processing API. FFprobe is only needed when the
  planned output validation phase is implemented.
- **Unsupported output container** — FFmpeg processing supports only `mp4` and
  `mkv`; omit `container` to let MediaForge select a lossless target.
- **FFmpeg processing failed** — inspect `FFmpegExecutionError.command`,
  `returncode`, and `stderr`; verify the input files are valid media and supply
  a compatible explicit container if needed. No processed output is published
  on failure.
- **Unsupported URL** — not every site is supported by yt-dlp; check yt-dlp's
  supported-sites list.
- **Authentication required** — MediaForge does not bypass logins or DRM.
- **Interrupted download** — re-run the command; resumable downloads are used
  where the source supports them.
- **Permission or disk space errors** — ensure the output directory is writable
  and has enough free space for the estimated media size.

## Project structure

```
MediaForge/
├── .gitignore
├── README.md
├── pyproject.toml
├── requirements.txt
├── src/
│   └── mediaforge/
│       ├── __init__.py
│       ├── __main__.py
│       ├── cli.py
│       ├── downloader.py
│       ├── errors.py
│       ├── extraction.py
│       ├── ffmpeg.py
│       ├── filenames.py
│       └── formats.py
└── tests/
    ├── __init__.py
    ├── test_cli.py
    ├── test_downloader.py
    ├── test_errors.py
    ├── test_extraction.py
    ├── test_ffmpeg.py
    ├── test_ffmpeg_integration.py
    ├── test_filenames.py
    └── test_formats.py
```

Planned modules for later phases (not yet created):

- `progress.py` — Rich progress reporting
- `validation.py` — FFprobe-based output validation

## Development

```bash
source .venv/bin/activate
pip install -e ".[dev]"
pytest
```

The test suite includes deterministic mocked FFmpeg tests and real local-media
integration tests that generate fixtures with FFmpeg and verify results with
FFprobe. They do not require external websites or network access; real
integration tests skip cleanly when FFmpeg, FFprobe, or required encoders are
unavailable.

## License

No license has been selected yet. Until a license is added to this repository,
all rights are reserved by the author.
