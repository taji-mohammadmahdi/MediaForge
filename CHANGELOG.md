# Changelog

All notable changes to mediaforge-cli are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [1.0.5] - 2026-12-21

### Fixed

- Reported a source that redirects a media request to a different page as
  unavailable media instead of an authentication requirement. Extractors such as
  yt-dlp's `PornHub` implementation raise
  `Redirection detected; the video may be deleted or require login` when the
  served page is not the requested media; MediaForge matched the word "login",
  surfaced `AuthenticationRequiredError`, and left the condition ambiguous, so a
  removed video looked like a credentials problem or a tool defect. The
  condition now maps to `MediaUnavailableError` in both the extraction and
  download paths, keeps the extractor's wording verbatim, and appends the
  mechanism: the source redirected the request instead of serving the media,
  which usually means it was removed, made private, or is only available to
  signed-in viewers.
- Messages that name a login requirement without a redirect continue to classify
  as `AuthenticationRequiredError`; the change narrows one condition and does
  not suppress or rewrite any extractor error.

### Investigation notes

- The reported v1.0.4 regression was not a MediaForge regression: the extraction
  path is byte-for-byte equivalent between v1.0.3 and v1.0.4, so those two
  releases behave identically for the same yt-dlp version, and the plain
  `yt-dlp` extractor raises the same message without MediaForge involved.
- The failure is a source-side condition. While investigating, the reported
  video was answered with a redirect to the site root, exactly like a
  deliberately invalid ID, and could not be retrieved by MediaForge or by plain
  yt-dlp; a later request to the same URL was answered with the video page and
  the media downloaded normally. The availability of a given item therefore
  varies at the source, independently of any mediaforge-cli release.
- yt-dlp added both the browser-impersonation request and the redirect check to
  this extractor in 2026.06.09, so the message can only be produced by
  yt-dlp 2026.6.9 or newer, independently of the MediaForge version. No browser
  impersonation support was added to mediaforge-cli, and its SSRF-restricted
  request transport is unchanged.

### Testing

- Added deterministic coverage for the redirected-source condition in
  `tests/test_extraction.py` and `tests/test_downloader.py`: classification,
  preserved extractor wording, appended mechanism, and that genuine
  login-required messages still classify as authentication failures.
- Verified the extraction and download paths, the full suite, Ruff lint and
  formatting, and a clean-environment install of the built wheel.

## [1.0.4] - 2026-12-21

### Fixed

- Applied the configured download `process_timeout` / CLI `--process-timeout`
  to native HLS MPEG-TS container correction, including source inspection,
  temporary-output validation, and the FFmpeg correction subprocess. Timeout
  expiry terminates the correction process, reports an FFmpeg execution error,
  and cleans temporary/partial outputs.
- Raised the minimum supported dependency to `yt-dlp>=2026.1.31` after
  verifying that lower published releases cannot import the downloader classes
  MediaForge requires; added packaging assertions to keep the constraint and
  metadata synchronized.

### Testing

- Added timeout propagation, real process-timeout termination/cleanup,
  invalid timeout validation, and CLI forwarding coverage.
- Verified HLS MP4/M4A correction against the exact minimum supported
  `yt-dlp==2026.1.31` in an isolated Python 3.11 environment.
- Applied Ruff formatting to `src/` and `tests/` while preserving Ruff lint
  and regression behavior.

## [1.0.3] - 2026-12-21

### Fixed

- Corrected native HLS downloads whose MPEG-TS segments were validated
  against the selected format's `mp4`/`m4a` container before publication.
  MediaForge now performs a lossless, stream-copy container correction in its
  own FFmpeg processing path after download and before validation/publication.
- Added container correction for both HLS MP4 and technically valid HLS M4A
  outputs, including AAC bitstream handling when needed.

### Security

- Kept yt-dlp post-download fixups disabled and moved HLS MPEG-TS container
  correction to MediaForge's local FFmpeg path with explicit
  `-protocol_whitelist file,crypto,data` restrictions and structured
  FFprobe validation.
- Added local protocol-whitelist and embedded-resource regression coverage.
- Honored configured `--ffmpeg`, `--ffprobe`, `ffmpeg_executable`, and
  `ffprobe_executable` paths for HLS container correction and related
  validation.

### Changed

- Clarified that `--no-process` skips optional MediaForge post-download
  merging/processing while required HLS container correction still runs
  during download.
- Added deterministic local fixtures for HLS MP4/M4A, missing/failing
  FFmpeg, unexpected output containers, non-HLS downloads, and executable
  forwarding.
- Updated the package version to `1.0.3`.

## [1.0.2] - 2026-12-20

### Changed

- Completed the namespace migration to the canonical `mediaforge-cli` identity:
  renamed the Python package directory from `src/mediaforge/` to
  `src/mediaforge_cli/`, updated every internal import and test fixture, and
  replaced the console-script entry point with
  `mediaforge-cli = mediaforge_cli.cli:main`.
- Renamed the GitHub repository from `MediaForge` to `mediaforge-cli` while
  preserving Git history, issues, pull requests, Actions, Releases, tags,
  default branch, and visibility, and updated all active repository URLs.
- Updated package metadata, project URLs, workflows, documentation, examples,
  installation instructions, temporary prefixes, environment variable names,
  and packaging tests for the new canonical identity.
- Updated the PyPI Trusted Publishing configuration for the renamed GitHub
  repository (`mediaforge-cli`) while keeping the existing PyPI project
  `mediaforge-cli`, workflow `publish.yml`, and GitHub Environment `pypi`
  with its required reviewer policy.
- Added regression coverage for the canonical distribution, version, import
  package, CLI executable, absence of the legacy `mediaforge` namespace and
  console entry point, clean wheel/sdist contents and installations, README
  consistency, repository URLs, and the OIDC publishing workflow.
- Updated the package version to `1.0.2`.

### Packaging and release notes

- The PyPI project remains `mediaforge-cli`; no second PyPI project was
  registered.
- Historical versions `1.0.0` and `1.0.1` and their GitHub Releases and tags
  remain unchanged. They continue to use the legacy `mediaforge` Python import
  package and console command.
- Historical repository fix and security reports retain the names and paths
  used when they were written.
- mediaforge-cli remains licensed under the MIT License.

## [1.0.1] - 2026-12-20

### Changed

- Renamed the PyPI distribution metadata to `mediaforge-cli` while keeping
  the `mediaforge` Python import package and console command unchanged, so
  installation can use `python -m pip install mediaforge-cli` without
  conflicting with the existing unrelated `mediaforge` PyPI project.
- Added PyPI documentation metadata and updated the README with the intended
  PyPI installation command, Python and FFmpeg/FFprobe requirements,
  installation verification, uninstall guidance, installation-problem
  reporting, and the distinction between distribution, import package, and
  command names.
- Added a tag-triggered Trusted Publishing workflow that builds and verifies
  distributions in a separate job, uses the `pypi` GitHub Environment with
  required manual approval, publishes through GitHub Actions OIDC with
  `pypa/gh-action-pypi-publish@release/v1`, uses no long-lived API token,
  and rejects the historical `v1.0.0` tag.
- Updated packaging tests for the distribution name, normalized artifact
  names, metadata, README rendering-safe links, and Trusted Publishing
  workflow structure.
- Updated the package version to `1.0.1`.

### Packaging and release notes

- MediaForge v1.0.0 remains the first published GitHub Release; its tag and
  release metadata are unchanged.
- Version 1.0.1 is prepared for distribution on PyPI as `mediaforge-cli`.
  No package has been published to PyPI or TestPyPI yet.
- MediaForge remains licensed under the MIT License; see the License section
  of the README.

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
