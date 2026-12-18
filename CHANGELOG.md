# Changelog

All notable changes to MediaForge are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [1.0.0] - 2026-12-19

### Added

- Domain error hierarchy for extraction, format selection, downloads, FFmpeg,
  FFprobe validation, filesystem, disk-space, permission, and filename
  failures.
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
- Complete `argparse` CLI with `info`, `download`, `process merge`, and
  `process remux` commands, concise errors, meaningful exit codes, and a
  transient Rich progress display for interactive terminals.
- Deterministic end-to-end verification with real local FFmpeg/FFprobe media,
  a deterministic fake yt-dlp transport, failure and cleanup coverage, and
  optional opt-in live-network verification tests.
- Packaging and release engineering: dynamic single-source version metadata,
  runtime and optional dependency declarations, console entry point, manifest
  for source distributions, cross-platform CI workflow, packaging installation
  tests, installation documentation, and release preparation guidance.
- MIT License with the approved copyright notice and SPDX license metadata.
- Contributor and security reporting guidance in `CONTRIBUTING.md` and
  `SECURITY.md`.

### Security

- Added public-destination SSRF protection with hostname and IP validation,
  DNS answer verification, direct socket IP pinning, redirect validation, and
  explicit proxy handling that keeps ambient proxy variables disabled by
  default.
- Restricted native downloader protocols and rejected download paths that
  require unverified external-process downloaders or HLS FFmpeg fallback.
- Added credential redaction for URL and proxy userinfo, sensitive query and
  fragment values, nested and encoded URLs, opaque URI forms, authorization
  headers, exception chains, FFmpeg/FFprobe diagnostics, progress events, and
  CLI output.
- Added bounded subprocess stdout/stderr draining, timeout termination, and
  cleanup without retaining unbounded diagnostic memory.
- Hardened FFmpeg temporary-output handling with private workspaces, local
  media protocol restrictions, symlink and path replacement checks, verified
  publication staging, and safe output permissions.
- Hardened concurrent downloads with isolated workspaces, exclusive output
  reservation, atomic publication, rollback of operation-owned artifacts, and
  cleanup notes that preserve the original failure cause.

### Fixed

- Classified Windows sharing/lock violations as permission errors and disk
  quota exhaustion as a disk-space error consistently across download,
  FFmpeg, and validation paths.
- Made collision-safe CLI output assertions independent of terminal line
  wrapping so the deterministic suite passes on narrow CI terminals.
- Corrected the public `expected_metadata` type contract with the
  `ExpectedMediaMetadata` structural alias so documented extraction-source and
  duck-typed metadata inputs are type-safe.
- Unified permission/network diagnostic classification across download,
  FFmpeg, validation, and extraction paths and consolidated duplicated internal
  diagnostic/filesystem helpers.
- Preserved secret redaction when diagnostic text is split across bounded
  head/tail truncation boundaries.

### Changed

- Updated the GitHub Actions workflow to current Node 24-based action releases
  and added `python -m pip check` dependency verification to the test matrix
  and distribution build job.
- Added Ruff to development dependencies and added a dedicated CI lint job
  using the configured baseline rules.
- Clarified the distinction between extraction `MediaMetadata` and
  validation/FFprobe `MediaMetadata`, documented the non-atomic behavior of
  `unique_path`, and decoupled the local-media protocol whitelist from the
  network module.
- Updated the package classifier to stable
  `Development Status :: 5 - Production/Stable` for the v1.0.0 release.

### Packaging and release notes

- The package version is defined once in `src/mediaforge/__init__.py` as
  `1.0.0` and read dynamically by the build backend.
- MediaForge v1.0.0 is distributed through GitHub Releases with GitHub's
  automatically generated source archives; no PyPI or other package-registry
  publication is provided.
- MediaForge is licensed under the MIT License; see the License section of the
  README.
