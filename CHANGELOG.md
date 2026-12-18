# Changelog

All notable changes to MediaForge are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
MediaForge has not yet published a release or version tag, so the current
development state is recorded under `Unreleased`.

## [Unreleased]

### Added

- Domain error hierarchy for extraction, format selection, downloads, FFmpeg,
  FFprobe validation, filesystem, disk-space, permission, and filename failures.
- Cross-platform filename sanitization, extension normalization, collision-safe
  path allocation, and Windows reserved-name handling.
- Media format normalization, quality presets, explicit format-ID selection,
  and generic direct-media format selection when codec metadata is unreported.
- yt-dlp metadata extraction with normalized metadata and classified errors.
- yt-dlp download engine with safe output paths, disk-space checks, FFprobe
  validation, failure cleanup, raw progress hooks, and structured progress
  callbacks.
- Lossless FFmpeg merging, remuxing, and download processing with temporary
  outputs, FFprobe validation, atomic publication, stream preservation,
  timeout termination, cleanup, and structured processing progress.
- FFprobe inspection and validation of containers, streams, durations,
  resolutions, codecs, and optional bitrate bounds.
- `argparse` CLI with `info`, `download`, `process merge`, and
  `process remux` commands, concise errors, meaningful exit codes, and a
  transient Rich progress display for interactive terminals.
- Deterministic end-to-end verification with real local FFmpeg/FFprobe media,
  a deterministic fake yt-dlp transport, failure/cleanup coverage, and optional
  opt-in live-network verification tests.
- Packaging and release engineering: dynamic single-source version metadata,
  runtime and optional dependency declarations, console entry point, manifest
  for source distributions, cross-platform CI workflow, packaging installation
  tests, installation documentation, and release preparation guidance.
- MIT License with the approved copyright notice and SPDX license metadata.

### Fixed

- Classified Windows sharing/lock violations as permission errors and disk
  quota exhaustion as a disk-space error consistently across download, FFmpeg,
  and validation paths.
- Made collision-safe CLI output assertions independent of terminal line
  wrapping so the deterministic suite passes on narrow CI terminals.

### Changed

- Updated the GitHub Actions workflow to current Node 24-based action releases
  and added `python -m pip check` dependency verification to the test matrix
  and distribution build job.

### Packaging and release notes

- The package version is defined once in `src/mediaforge/__init__.py` and
  read dynamically by the build backend.
- No public package release, version tag, or GitHub Release has been published.
- MediaForge is licensed under the MIT License; see the License section of
  the README.
