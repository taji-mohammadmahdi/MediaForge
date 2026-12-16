# MediaForge

MediaForge is a cross-platform command-line media downloader built on
[yt-dlp](https://github.com/yt-dlp/yt-dlp), FFmpeg, and
[Rich](https://github.com/Textualize/rich). It aims to provide dynamic quality
selection, real-time download progress, correct stream merging, and media
integrity validation — all from the terminal.

> **Project status: early scaffolding (pre-alpha).**
> The repository currently contains project configuration, documentation, and a
> minimal installable package. The extraction and download engine is **not yet
> implemented**. Sections below describe the intended behavior and are updated
> as each phase is completed.

## Main features

The following capabilities are planned. None of them should be considered
available until the corresponding implementation phase is complete.

- **Media extraction** via the yt-dlp Python API, including available formats,
  title, duration, website, codecs, resolutions, and estimated sizes.
- **Quality selection** — best available, 1080p, 720p, 480p, 360p, or a specific
  available format. A requested maximum resolution is never silently exceeded.
- **Download engine** with separate video/audio streams, correct merging,
  retries, and resumable downloads where the source supports them.
- **FFmpeg integration** for merging and remuxing, preferring MP4 and falling
  back to MKV when required to preserve streams. No unnecessary transcoding and
  no mislabeled containers.
- **Output validation** with FFprobe (file existence, nonzero size, readable
  container, expected video/audio streams) before success is reported.
- **Rich terminal UI** showing title, selected quality, percentage, downloaded
  and total size, speed, ETA, and completion/error states, driven by real
  download callbacks.
- **Robust error handling** for invalid URLs, unsupported sites, missing
  formats, network failures, authentication requirements, missing FFmpeg,
  FFmpeg failures, disk space, permissions, and interrupted downloads.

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

## Usage (planned interface)

The command-line interface is not implemented yet. The intended usage is:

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

## Quality selection

Quality selection is defined as a **maximum resolution constraint**:

- `best` — highest quality available for the source.
- `1080p`, `720p`, `480p`, `360p` — select the best stream whose height does not
  exceed the requested value.
- A specific format ID may be supplied for advanced use.

If no format satisfies the requested maximum, MediaForge reports the closest
available options instead of silently exceeding the requested resolution.

## Output format behavior

- MP4 is preferred when the selected streams are compatible with it.
- MKV is used when MP4 cannot carry the selected streams without re-encoding.
- MediaForge never renames a file to `.mp4` when its container is not actually
  MP4.
- Transcoding is avoided unless it is strictly required.

## FFmpeg requirements

FFmpeg and FFprobe must be discoverable on `PATH`. MediaForge will detect them
at startup and report a clear error if they are missing or unusable. FFmpeg is
used to merge separate video and audio streams and to remux containers; FFprobe
is used to validate the final output.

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
│       └── cli.py
└── tests/
    ├── __init__.py
    └── test_cli.py
```

Planned modules for later phases (not yet created):

- `extraction.py` — yt-dlp metadata and format extraction
- `formats.py` — quality and format selection
- `downloader.py` — download orchestration
- `ffmpeg.py` — FFmpeg/FFprobe detection and invocation
- `progress.py` — Rich progress reporting
- `filenames.py` — safe filename handling
- `validation.py` — FFprobe-based output validation
- `errors.py` — domain-specific error types

## Development

```bash
source .venv/bin/activate
pip install -e ".[dev]"
pytest
```

## License

No license has been selected yet. Until a license is added to this repository,
all rights are reserved by the author.
