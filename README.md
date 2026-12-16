# MediaForge

MediaForge is a cross-platform command-line media downloader built on
[yt-dlp](https://github.com/yt-dlp/yt-dlp), FFmpeg, and
[Rich](https://github.com/Textualize/rich). It aims to provide dynamic quality
selection, real-time download progress, correct stream merging, and media
integrity validation — all from the terminal.

> **Project status: Phase 3 download engine implemented.**
> The repository contains an installable package scaffold and five core
> library modules: domain error management, cross-platform filename handling,
> media format parsing/selection, yt-dlp metadata extraction, and a real
> yt-dlp download engine. Downloading is available at the Python library
> level. FFmpeg merging/remuxing, Rich progress reporting, FFprobe output
> validation, and the full CLI are **not yet implemented** and remain planned
> for later phases.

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
  `.f<format_id>` stream token; FFmpeg merging is intentionally left to a later
  phase. `needs_merge` remains `True` for that result.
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
  verified files; merging and remuxing remain planned.
- **FFmpeg integration (planned):** merging and remuxing, preferring MP4 and
  falling back to MKV when required to preserve streams. No unnecessary
  transcoding and no mislabeled containers.
- **Output validation (planned):** FFprobe verification of file existence,
  nonzero size, readable container, and expected video/audio streams before
  success is reported.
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
| FFprobe | Output validation |
| Rich | Terminal interface and progress display |
| Pytest | Automated testing |

## Prerequisites

- **Python 3.11 or newer** (3.11 is the reference version).
- **FFmpeg and FFprobe** available on `PATH`. They are required for merging
  separate video/audio streams and for output validation.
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

The extraction, format-selection, and download libraries can be used directly:

```python
from mediaforge.downloader import download_media
from mediaforge.extraction import extract_media
from mediaforge.formats import select_format

result = extract_media("https://example.com/video")
selection = select_format(result.formats, "720p")
download = download_media(result, selection, output_dir="./downloads")
print(download.primary_path)
print(download.total_bytes)
```

An actual download requires a working network connection. For a separate
video/audio selection, `download.paths` contains both verified files and
`download.needs_merge` is `True`; merging them is planned for the FFmpeg phase.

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

The download engine currently writes each selected format with the extension
reported by yt-dlp and does not merge or remux containers. The following
behavior is planned for the FFmpeg processing phase and is not yet
implemented:

- MP4 is preferred when the selected streams are compatible with it.
- MKV is used when MP4 cannot carry the selected streams without re-encoding.
- MediaForge never renames a file to `.mp4` when its container is not actually
  MP4.
- Transcoding is avoided unless it is strictly required.

## FFmpeg requirements

FFmpeg and FFprobe must be discoverable on `PATH`. Detection and invocation are
planned for a later phase; when implemented, MediaForge will report a clear
error if they are missing or unusable. FFmpeg will be used to merge separate
video and audio streams and to remux containers; FFprobe will be used to
validate the final output. The current download engine does not invoke FFmpeg
or FFprobe, so separate video and audio downloads remain two files.

## Troubleshooting

- **`ffmpeg` or `ffprobe` not found** — install FFmpeg and confirm both binaries
  are on `PATH` (`which ffmpeg`, `which ffprobe`).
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
│       ├── filenames.py
│       └── formats.py
└── tests/
    ├── __init__.py
    ├── test_cli.py
    ├── test_downloader.py
    ├── test_errors.py
    ├── test_extraction.py
    ├── test_filenames.py
    └── test_formats.py
```

Planned modules for later phases (not yet created):

- `ffmpeg.py` — FFmpeg/FFprobe detection and invocation
- `progress.py` — Rich progress reporting
- `validation.py` — FFprobe-based output validation

## Development

```bash
source .venv/bin/activate
pip install -e ".[dev]"
pytest
```

## License

No license has been selected yet. Until a license is added to this repository,
all rights are reserved by the author.
