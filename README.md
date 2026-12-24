# mediaforge-cli

mediaforge-cli is a cross-platform command-line media downloader built on
[yt-dlp](https://github.com/yt-dlp/yt-dlp), FFmpeg, and
[Rich](https://github.com/Textualize/rich). It aims to provide dynamic quality
selection, real-time download progress, correct stream merging, and media
integrity validation — all from the terminal.

> **Project status: current release v1.0.8 — download-first validation hardening with diagnostic duration and metadata discrepancies, actual-container publication suffixes, multi-stream WebM compatibility, explicit-container no-op/remux safety, and progress stages aligned with the actual operation, on top of v1.0.7 fragmented-download integrity, v1.0.6 trustworthy progress and `info`/`download` quality agreement, v1.0.5 redirected-source diagnosis, v1.0.4 HLS timeout propagation, v1.0.3 container correction, and v1.0.2 `mediaforge-cli` namespace migration.**
> mediaforge-cli is a portfolio-quality cross-platform Python CLI media
> downloader. The repository contains an installable package and implemented
> core areas: domain error management, cross-platform filename handling,
> media format parsing/selection, yt-dlp metadata extraction, a real yt-dlp
> download engine, lossless FFmpeg merging/remuxing, FFprobe inspection and
> output validation, a complete CLI exposing media information, downloading,
> and lossless media processing, and structured progress reporting with a
> transient Rich live display for interactive terminals. Non-interactive,
> redirected, piped, and dumb-terminal executions remain static and print
> only the existing summaries.
>
> Security and reliability hardening covers SSRF/public-destination checks,
> DNS validation and IP pinning, redirect and proxy handling, credential
> redaction, bounded subprocess diagnostics, downloader concurrency, and
> temporary-output/publication safety. Packaging and release engineering
> provide dynamic single-source version metadata, a `mediaforge-cli` console
> entry point, runtime and optional dependency declarations, source and wheel
> distribution builds, clean-environment installation tests, cross-platform
> CI configuration, and release preparation documentation. The canonical
> identity for v1.0.2 and newer is consistent everywhere: PyPI distribution
> `mediaforge-cli`, GitHub repository `mediaforge-cli`, Python import package
> `mediaforge_cli`, and console command `mediaforge-cli`. The historical
> v1.0.1 and v1.0.0 releases remain unchanged and retain the legacy
> `mediaforge` import package and console command. mediaforge-cli is licensed
> under the MIT License.
>
> The deterministic test suite verifies complete CLI and library lifecycles
> with real local FFmpeg/FFprobe media and a deterministic fake yt-dlp
> transport. Optional live-network and packaging-installation tests are
> separated from the routine suite and require explicit opt-in. Automated
> verification is strong evidence for the tested workflows, not a claim of
> universal production readiness.

## Namespace migration (v1.0.2)

Version 1.0.2 completes the migration to the canonical `mediaforge-cli`
identity:

| Component | Current (v1.0.2+) | Historical (v1.0.0 and v1.0.1) |
| --- | --- | --- |
| PyPI distribution | `mediaforge-cli` | `mediaforge-cli` |
| GitHub repository | `mediaforge-cli` | `MediaForge` |
| Python import package | `mediaforge_cli` | `mediaforge` |
| Console command | `mediaforge-cli` | `mediaforge` |
| Project display name | `mediaforge-cli` | `MediaForge` |

The `v1.0.0` and `v1.0.1` tags and GitHub Releases are preserved as
historical records. Version 1.0.0 remains a GitHub Release with the legacy
`mediaforge` namespace; version 1.0.1 remains available on PyPI as
`mediaforge-cli` with the legacy `mediaforge` import package and console
command. The v1.0.2 migration replaces the Python package directory
`src/mediaforge/` with `src/mediaforge_cli/`, updates all imports, tests,
workflows, metadata, and documentation, and registers only the `mediaforge-cli`
console entry point. Users upgrading from v1.0.1 should update
`import mediaforge` to `import mediaforge_cli` and run the `mediaforge-cli`
command. The historical fix and security reports in this repository retain the
names and paths used when they were written.

## Implemented components

### Error management (`mediaforge_cli.errors`)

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
- `OutputValidationError` → `MediaNotFoundError`,
  `InvalidMediaFormatError`
- `FilenameError`, `ConfigurationError`, `DiskSpaceError`,
  `PermissionDeniedError`
- When a source redirects a media request to a different page instead of
  serving the requested media, extractors such as yt-dlp's `PornHub`
  implementation treat it as fatal and report "Redirection detected; the video
  may be deleted or require login". MediaForge classifies that condition as
  `MediaUnavailableError`, keeps the extractor's wording verbatim, and appends
  the mechanism (the media was likely removed, made private, or is only
  available to signed-in viewers) so a dead link is never mistaken for a
  credentials problem or a tool defect. Messages that name a login requirement
  without a redirect still classify as `AuthenticationRequiredError`.
- Sensitive URL credentials, proxy credentials, tokens, API keys, passwords,
  signatures, session/JWT values, and sensitive nested/encoded URL material
  are redacted with `***` in domain exception messages and attributes,
  FFmpeg command/stderr diagnostics, progress events, and CLI output.
  Scheme, host, port, path, non-sensitive query parameters, error category,
  and truncation context are preserved. Redaction is idempotent and applies
  to exception chains in place without changing exception types or cause
  identities.

### Filename management (`mediaforge_cli.filenames`)

Cross-platform helpers that keep generated names to a single safe path
component:

- `sanitize_filename` — Unicode NFC normalization, replacement of illegal
  characters (`< > : " / \ | ? *`) and control characters, whitespace
  collapsing, stripping of trailing dots/spaces, prefixing of Windows reserved
  device names (`CON`, `NUL`, `COM1`, `LPT1`, etc.), UTF-8 byte-length limiting
  without splitting characters, and optional fallback for empty results.
  Unpaired Unicode surrogates are replaced with U+FFFD and valid surrogate
  pairs are combined into their supplementary code point rather than causing
  UTF-8 encoding failures.
- `normalize_extension` — validates extensions and normalizes them to lowercase
  without a leading dot.
- `build_filename` — combines a sanitized stem and normalized extension while
  accounting for extension length in the overall byte limit.
- `unique_path` — returns a path that does not currently exist, appending
  ` (1)`, ` (2)`, etc. when needed; existing directories and broken symlinks
  are treated as taken. It is a non-atomic check-then-return helper and does
  not create or reserve the path; callers needing atomic collision protection
  must create the path exclusively themselves.

### Media format management and selection (`mediaforge_cli.formats`)

- `MediaFormat` / `MediaFormat.from_ytdlp` / `parse_formats` — immutable
  normalized view of format metadata (codecs, resolution, fps, bitrates, sizes,
  protocol, and normalized stream-layout fields). Optional numeric fields that
  are missing or invalid are treated as unknown. `video_ext`, `audio_ext`, and
  `resolution` preserve normalized yt-dlp stream-layout metadata, and
  `video_presence`/`audio_presence` plus `StreamLayout` distinguish confirmed
  video-only, confirmed audio-only, confirmed muxed, and unknown/unverifiable
  formats. A recognized video or audio codec string is positive presence
  evidence; explicit `"none"` establishes absence, while missing, empty,
  unrecognized, or contradictory codec metadata remains unknown. A normalized
  extension field never overrides a positive codec observation: yt-dlp sets
  `audio_ext="none"` for ordinary muxed formats too, so it is not treated as
  audio absence. HLS alternate-audio renditions with `vcodec="none"` and a
  missing `acodec` are confirmed audio-only when normalized metadata
  evidences their audio layout; format IDs or naming alone never establish
  audio presence, and generic direct URLs with unreported codecs remain
  unknown rather than being guessed from a synthesized extension. A format
  whose video and audio codecs are both explicitly `"none"` remains unusable,
  while an unknown format is still selectable as a single generic format when
  no classified video or audio-only format exists. For selection compatibility,
  an explicitly reported non-`"none"` codec string that is not recognized stays
  classified `UNKNOWN` while remaining usable as reported video/audio
  evidence; actual FFprobe validation and merge/remux structural checks remain
  authoritative.
- `Quality` / `parse_quality` — documented presets: `best`, `1080p`, `720p`,
  `480p`, `360p` (case-insensitive). `parse_quality` also accepts any
  `<height>p` value such as `240p` and returns a `QualityLimit`, so every
  resolution reported by an extractor and displayed by `info` can also be
  requested.
- `select_format` — selects the best format(s) for a quality constraint. A
  requested resolution is treated as a maximum height and is never silently
  exceeded. Reliably identified alternate-audio renditions are eligible as the
  audio component of a separate video+audio selection, while formats with
  insufficient evidence remain unknown instead of being assumed audio-only.
- `select_formats_by_id` — selects explicit format IDs, supporting a single
  format ID or `video_id+audio_id`, including a single generic format with
  unreported codec metadata and a reliably identified alternate-audio format
  as the audio component of a valid pair. Two audio-only formats, two video
  formats, muxed video plus separate audio, and an unknown format paired as
  audio remain invalid structural combinations.
- `FormatSelection` — exposes selected `video`/`audio` formats, `format_ids`,
  `format_spec` (for example `137+140`), `needs_merge`, `is_audio_only`, and
  `selected_height`. A single directly downloadable format may occupy the
  `video` slot when its stream metadata is unknown; it is not merged or
  reported as audio-only. A merged pair requires a video format with reported
  video evidence and no reported audio plus a reliable audio-only format, so
  merge input validation remains structurally enforced.

### Media metadata extraction (`mediaforge_cli.extraction`)

- `extract_media(url, *, socket_timeout=30.0, proxy=None)` — validates an HTTP(S)
  URL, runs yt-dlp metadata extraction with downloading disabled, and returns
  an `ExtractionResult`. Playlists and multi-item results are rejected with
  `UnsupportedURLError`. Only public network destinations are allowed:
  loopback, private, link-local, unique-local, unspecified, reserved,
  multicast, special-use IPv4/IPv6 ranges (including the RFC 6598 shared
  address space `100.64.0.0/10` used for Carrier-Grade NAT/CGNAT), and
  IPv4-mapped/6to4/Teredo/NAT64 restricted IPv6 addresses, and
  localhost/internal hostnames are rejected; hostnames are resolved and
  validated (with all DNS answers required to be public) at the request
  boundary and connections are pinned to a vetted IP.
  Redirect destinations are validated before being followed. By default
  connections are direct and ambient `HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY`
  environment variables are ignored so destination pinning cannot be bypassed;
  pass `proxy=` for explicitly trusted proxy infrastructure (target hostnames
  are still pre-validated, but proxy-side DNS/connection is outside socket
  pinning).
- `ExtractionResult` — exposes immutable `MediaMetadata` and normalized
  `MediaFormat` entries ready for the existing selection functions, plus
  `has_formats`.
- `MediaMetadata` — source and canonical webpage URLs, ID, title, description,
  uploader/channel, extractor, duration, dimensions, FPS, view count, and
  parsed upload date. Missing or invalid optional values are represented as
  `None` rather than fabricated. Displayed string fields are redacted; the
  original source URL is retained privately for download and validation so
  credentialed URLs continue to function while diagnostics stay clean.
  This source-metadata model is distinct from
  `mediaforge_cli.validation.MediaMetadata` (the FFprobe technical-inspection
  model described below); they share some field names but are not
  interchangeable.
- yt-dlp failures are classified into structured domain errors, including
  invalid or unsupported URLs, authentication/access restrictions (including
  DRM and private content), unavailable/removed/geo-restricted/not-live media,
  and network/HTTP failures. Exception chains are inspected and redacted in
  place while preserving the original cause identity and exception types.

### Media download engine (`mediaforge_cli.downloader`)

- `download_media(extraction, selection, ...)` downloads the exact selected
  formats through yt-dlp. Its keyword-only options are `output_dir`,
  `filename_stem`, `socket_timeout` (default `30.0`), `progress_hook`,
  `ffprobe_executable`, and `proxy` (default `None` for direct connections;
  ambient proxy environment variables are ignored). It requires a selection
  produced from the supplied extraction result, creates the destination
  directory when needed, checks write access, preflights known-size disk
  requirements, and locates FFprobe before starting any download. Downloads
  use the same public-destination-only request handler as extraction,
  including redirect and extractor-generated manifest/segment URL validation,
  and use yt-dlp's verified native downloaders so standard download traffic
  stays in-process under that policy. Protocols that would require an
  unverified external-process downloader (RTMP/RTMPE, live HLS, WebSocket
  fragments, and HLS fallback to FFmpeg) are rejected by policy before an
  external process is spawned; native HTTP, HLS, DASH, F4M, ISM, MHTML, and
  live-chat URL downloads remain supported.
- A single muxed or audio-only format produces one file. A separate
  video-plus-audio selection downloads two independent files named with a
  `.f<format_id>` stream token. Pass the resulting `DownloadResult` to
  `mediaforge_cli.ffmpeg.process_download` to merge them; `needs_merge` remains
  `True` for that result.
- Output names are sanitized and collision-safe. Existing files and stale
  `.part`/`.ytdl` sidecars cause a new unique path to be allocated rather than
  overwritten. The destination suffix is determined from the container
  FFprobe detects in the downloaded artifact whenever possible, not solely
  from extractor `format.ext`: an extractor/actual disagreement is reported
  diagnostically in `container_checks`, and a valid artifact is published
  with its appropriate actual-container suffix (for example Matroska media
  supplied with an extractor `mp4` extension is published as `.mkv`, and MP4
  media supplied as `webm` is published as `.mp4`). Specialized suffixes are
  retained only when both actual container and stream layout support them:
  audio-only MP4-family media may keep `.m4a`, while MP4-family media
  containing video is published as `.mp4`; Matroska media may retain `.webm`
  only when every relevant playable video and audio stream uses a
  WebM-compatible codec layout (attached artwork and non-playable subtitle or
  data tracks are ignored), otherwise it is published as `.mkv`. Unknown or
  incomplete stream codec evidence is treated conservatively as not confirmed
  WebM-compatible. If actual container detection or suffix mapping is
  unavailable, the extractor or downloaded-artifact extension is retained
  conservatively without inventing a container, recorded as
  `ContainerProvenance.FALLBACK` or `UNKNOWN`, and the check is recorded as
  `UNVERIFIABLE`.
- Every download is invoked with the exact selected format ID, with playlist
  handling, metadata sidecars, thumbnails, and yt-dlp post-download fixups
  disabled. Native HLS formats reported with an `mp4`/`m4a` extension can
  contain MPEG-TS segments; after download, MediaForge performs its own
  lossless local stream-copy correction through the FFmpeg processing path,
  using explicit local protocol whitelisting and the configured executables,
  before validation and publication. If correction is not needed because the
  downloaded container is already valid, the file proceeds to validation
  unchanged. Downloads can be resumed where yt-dlp supports it.
- Each output is verified to be a non-empty regular file inside the destination
  directory, with no remaining partial-download sidecars and with metadata
  identifying the selected format. It is inspected with FFprobe and must be
  valid media with at least one playable video/audio stream before the
  download is considered complete. Extractor `format.ext` is metadata rather
  than proof of the actual container, so ordinary downloads do not pass it as
  a fatal expected container to validation; explicit
  `validate_media(expected_container=…)` calls and merge/remux/source-measured
  container checks remain strict and fatal. Extractor-derived
  `vcodec`/`acodec` values and normalized stream-presence metadata are
  recorded as non-fatal diagnostics (`stream_presence_checks`), not fatal
  `expect_video`/`expect_audio` requirements: `"none"` records an expected
  absence, recognized codec or normalized HLS audio evidence records an
  expected stream, missing codec metadata records no presence observation,
  and `"unknown"` or conflicting evidence is uncertain (`UNVERIFIABLE`)
  rather than proof that a stream exists. Actual stream presence always comes
  from FFprobe inspection of the final output; extractor differences,
  uncertain evidence, and container-metadata drift are reported without
  rejecting a usable download.
- Disk-space preflight enforces totals from known exact `filesize` values.
  Extractor `filesize_approx` estimates are advisory rather than hard
  rejection thresholds, so an approximate-only selection is not rejected
  before download; filesystem out-of-space errors during transfer remain
  `DiskSpaceError`.
- On download or validation failure or interruption, artifacts created by the
  call are cleaned up; pre-existing files are preserved.
- Each download operation uses its own temporary workspace inside the output
  directory and publishes verified files with exclusive atomic creation.
  Concurrent downloads in the same directory therefore isolate intermediate
  files, cannot claim the same destination, preserve pre-existing files, and
  clean up only their own artifacts. Final output names appear only after all
  selected formats have been downloaded and validated; workspace cleanup
  failures are reported without discarding already-published outputs.
- Downloader, filesystem, disk-space, permission, format, network,
  authentication, FFprobe, and output-validation failures are mapped to the
  structured domain errors described above, preserving the original exception
  as the cause.
- `DownloadedFile` exposes `format`, `path`, `size_bytes`, `container`, and
  `container_provenance`, plus `is_video` and `is_audio`. The container
  provenance distinguishes a container confirmed by FFprobe, a fallback suffix
  retained when detection was unavailable, and an unknown container. Non-empty
  container identifiers are normalized (for example `.mp4` / `MP4` to `mp4`);
  empty, whitespace-only, dot-only, path-like, or otherwise invalid identifiers
  are rejected, and `CONFIRMED` provenance requires a valid container label.
  `DownloadResult` exposes `metadata`, `selection`,
  `output_dir`, `files`, `completed`, `paths`, `primary_path`, `video_path`,
  `audio_path`, `needs_merge`, `is_audio_only`, `total_bytes`, and the
  diagnostic fields `duration_checks`, `stream_checks`,
  `container_timeline_checks`, `duration_references`,
  `stream_presence_checks`, `resolution_checks`, `codec_checks`, and
  `container_checks`.
- `progress_hook` is passed through unchanged to yt-dlp progress callbacks;
  mediaforge-cli does not render a terminal progress display in this module.
- `progress_callback` accepts a callback receiving terminal-independent
  `DownloadProgress` snapshots parsed from yt-dlp progress updates. It may be
  used together with `progress_hook`, which still receives the raw yt-dlp
  mapping unchanged. Snapshots never invent missing sizes, speeds, ETAs, or
  percentages: unknown totals leave the fraction unknown, and estimated
  totals are marked separately. Exceptions raised by `progress_callback` are
  ignored so progress reporting cannot interrupt or fail a download.

### Progress model and parsers (`mediaforge_cli.progress`)

This module is terminal-independent: it defines progress events, pure
parsers, and formatting helpers without writing output or depending on Rich.

- `DownloadProgress` / `parse_ytdlp_progress(data)` — normalized download
  snapshots with `status` (`downloading`, `finished`, or `error`),
  `downloaded_bytes`, exact `total_bytes`, `total_bytes_estimate`, `speed`
  (bytes/s), `eta`, `elapsed`, `filename`, `format_id`, `title`,
  `fragment_index`, `fragment_count`, and `message`. `fraction` and
  `percentage` are computed only from reported values (clamped for display);
  `expected_total_bytes` prefers an exact total over an estimate, and
  `is_estimated_total` marks estimate-based progress. `progress_basis` reports
  which denominator is authoritative for completion (`exact-bytes`,
  `fragments`, `estimated-bytes`, or `unknown`), `fragment_fraction` exposes the
  exact completed/total fragment ratio for segmented downloads, and
  `fragment_eta` derives remaining time from those counters and the elapsed
  time. A byte estimate is never treated as authoritative: yt-dlp recomputes it
  after every fragment as a running mean of fragment sizes, so a ratio derived
  from it can move in either direction while the transfer runs. Non-mapping inputs,
  missing/unknown statuses, invalid numeric values, negative values,
  non-finite values, and booleans are ignored rather than fabricated, and
  the input mapping is never mutated. A finished download reports a
  complete fraction.
- `ProcessingProgress` / `FFmpegProgressParser` — normalized FFmpeg
  processing snapshots with `status` (`started`, `progress`, or `finished`),
  `operation`, `out_time_seconds`, `duration_seconds`, `speed` (FFmpeg's
  speed multiplier), and `total_size_bytes`, plus `fraction`, `percentage`,
  `remaining_seconds`, and `eta_seconds` properties. The parser consumes
  FFmpeg `-progress` key/value blocks terminated by `progress=continue` or
  `progress=end`, understands `out_time_us` and `out_time_ms` as
  microseconds, falls back to `out_time` clock values, ignores malformed
  lines, unknown keys, and `N/A` values, and emits nothing for incomplete
  blocks. Missing durations leave percentages unknown.
- `format_bytes`, `format_duration`, `format_eta`, `format_percentage`,
  `format_rate`, and `format_speed_multiplier` provide consistent human
  labels for sizes, media times, ETAs, percentages, transfer rates, and
  FFmpeg speed multipliers.
- `DownloadProgressCallback` and `ProcessingProgressCallback` are the
  callback types accepted by the downloader and FFmpeg APIs.

### FFprobe output validation (`mediaforge_cli.validation`)

- `find_ffprobe(executable=None)` locates `ffprobe` on `PATH` or validates an
  explicit name/path and returns its resolved absolute path. Missing or
  unusable executables raise `FFmpegNotFoundError`.
- `inspect_media(path, *, ffprobe_executable=None, timeout=None)` verifies that
  the path is an existing, readable, non-empty, non-symlink regular file, runs
  FFprobe with structured JSON output, and returns a `MediaMetadata` (also
  available under the existing `MediaInspection` name). Missing paths and
  non-regular files raise `MediaNotFoundError`; empty files, malformed or
  invalid FFprobe output, and media without playable streams raise
  `InvalidMediaFormatError`.
- `validate_media(path, *, expected_container=None, expect_video=None,
  expect_audio=None, expected_duration=None, duration_tolerance=1.0,
  expected_width=None, expected_height=None, expected_resolution=None,
  expected_video_codec=None, expected_audio_codec=None,
  metadata_expectations=None, min_bitrate=None,
  max_bitrate=None, expected_metadata=None, duration_reference=None,
  duration_drift_limit=30.0, strict_duration_drift=False,
  stream_duration_tolerance=1.0, strict_stream_durations=False,
  ffprobe_executable=None, timeout=None)`
  performs the inspection and enforces optional container, stream, duration,
  resolution, codec, and bitrate expectations. Explicit technical
  expectations are exact; extractor-derived `metadata_expectations` are
  compared diagnostically and never fail validation by themselves. On
  success it returns an immutable `ValidatedMedia` carrying the applied
  `DurationCheck` and diagnostic checks.
- `MetadataExpectations`, `StreamPresenceCheck`, `ResolutionCheck`,
  `CodecCheck`, `MetadataOutcome`, and `MetadataSource` represent
  extractor-derived metadata expectations, their diagnostic comparison
  outcomes, and their provenance. `StreamPresenceCheck` records `stream`,
  `expected_present` (`True`, `False`, or `None` when uncertain),
  `actual_present` from FFprobe, `source`, and `outcome`.
- `MediaMetadata` / `MediaInspection` expose the resolved `path`, raw
  `format_name`, `format_names`, `format_long_name`, canonical `container`,
  duration, actual `size_bytes`, all `streams`, `video_streams`,
  `audio_streams`, `has_video`, `has_audio`, primary video/audio streams,
  `width`, `height`, `resolution`, `video_codec`, `audio_codec`, `bitrate`
  (`bit_rate`), and optional summary values. This is the FFprobe technical
  inspection model and is distinct from `mediaforge_cli.extraction.MediaMetadata`
  (source metadata from yt-dlp); they share overlapping duration/dimension
  field names but are not interchangeable. `MediaStream` exposes `index`,
  `codec_type`, optional codec/format details, video dimensions/pixel format,
  audio sample rate/channels, duration, `bit_rate`, and `attached_pic`, plus
  `is_video` and `is_audio`. Embedded cover artwork is not treated as a
  playable video stream. `ValidatedMedia` exposes the same read-only
  properties through its `inspection` and `metadata`.
- Canonical containers map MP4-compatible demuxers to `"mp4"`, and
  Matroska/WebM demuxers to `"mkv"` (FFprobe reports both with the same
  `matroska,webm` demuxer name). Other formats use their primary FFprobe format
  token. Expected container labels accept common extension aliases such as
  `m4a`, `mov`, `webm`, `ts`, and `opus`.
- `expect_video` and `expect_audio` are explicit tri-state structural
  requirements: `True` requires at least one stream of that kind, `False`
  forbids it, and `None` does not constrain it. Every validated output still
  requires at least one playable video or audio stream. Container, explicit
  stream, and no-playable-stream requirements are checked against actual
  FFprobe results, never inferred only from filenames or successful process
  exit codes. Extractor-derived stream presence from `vcodec`/`acodec` is a
  separate diagnostic and never substitutes for these explicit requirements.
- Duration validation follows a **download-first** policy. Actual media
  duration (container duration or, when absent, the longest playable stream
  duration) is compared against a duration reference with a tolerance of one
  second by default, widened to at least two video frame intervals when the
  frame rate is known; a different non-negative `duration_tolerance` may be
  supplied. The reference carries its provenance through
  `DurationReference(seconds, source, exactness)`, where the source is
  `format`, `webpage`, `container`, or `caller`. An `exact` reference (a
  container duration or a bare `expected_duration` number) is validated
  symmetrically, so both a shortfall and a surplus beyond the tolerance fail.
  An `approximate` reference never fails a usable download by default in
  either direction: differences within tolerance are matches, larger
  differences are accepted and recorded as
  `DurationOutcome.ACCEPTED_METADATA_DRIFT` in `ValidatedMedia` and
  `DownloadResult.duration_checks`, and an absolute difference above the
  configurable `duration_drift_limit` (30 seconds by default) is recorded as
  `DurationOutcome.SUSPICIOUS_METADATA_DRIFT` and reported as a prominent
  warning. Both shorter and longer media are handled symmetrically by that
  absolute limit. `strict_duration_drift=True` (CLI
  `--strict-duration-drift`) opts into failing approximate differences
  beyond the effective duration tolerance symmetrically and also rejects a
  duration that cannot be verified; exact-reference semantics are
  unaffected by that flag. yt-dlp does not define a standard per-format
  duration and the extractors that populate it commonly copy webpage or API
  metadata, so `MediaFormat.duration` is treated as an approximate `format`
  reference; use `duration_reference` to supply a verified exact duration.
  Valid media whose duration FFprobe cannot report is accepted by default
  with an `UNVERIFIABLE` diagnostic; `strict_duration_drift=True` rejects
  it with `MediaCompletenessError`, which remains distinct from an invalid
  media format.
- A duration comparison is never the only evidence that an output is complete.
  Independently of any reference, `validate_media` records two diagnostics
  for the file's own streams. The container duration versus the playable span
  implied by stream timestamps is recorded in
  `ValidatedMedia.container_timeline_check` (`ContainerTimelineCheck`, with
  container duration, timeline span, signed difference, tolerance, and
  outcome) and does not fail a usable file by default. Audio/video duration
  agreement is separate: the primary video duration is compared with the
  longest audio track, all reported audio track durations are recorded on
  `StreamDurationCheck.audio_durations`, and the result is stored in
  `ValidatedMedia.stream_check` and `DownloadResult.stream_checks`. A
  difference beyond `stream_duration_tolerance` is accepted by default;
  `strict_stream_durations=True` rejects it for validation-only, merged, and
  remuxed outputs. When both video and audio streams exist but FFprobe does
  not report per-stream durations (for example Matroska/WebM outputs), the
  result is `StreamDurationOutcome.UNVERIFIABLE`: the default publishes the
  media with a diagnostic, while `strict_stream_durations=True` rejects it
  explicitly instead of silently treating it as a match.
  `ProcessedMedia` also exposes `duration_check`, `stream_check`,
  `container_timeline_check`, `stream_presence_checks`,
  `resolution_check`, and `codec_checks` for inspectable processing results,
  and the CLI renders those diagnostics for processed outputs in `download`
  and `process` without repeating checks that are identical to already
  reported download diagnostics. `MediaStream` exposes `start_time` and
  `frame_rate`
  so an initial DTS offset is reconciled rather than treated as error;
  containers that report no per-stream durations, such as Matroska and WebM,
  skip the container-timeline reconciliation instead of guessing a
  convention.
- Extractor-derived stream presence, container metadata, resolution, and codec
  metadata is compared diagnostically. `MediaFormat.width`, `height`, `vcodec`,
  `acodec`, and normalized stream-layout fields (and extracted source
  metadata dimensions) are source metadata observations, not measured
  properties of the output. Codec and normalized layout metadata is used only
  to infer an extractor expectation of stream presence: recognized codec names
  or corroborated HLS alternate-audio metadata indicate expected presence,
  `"none"` indicates expected absence, missing codec metadata records no
  presence requirement, and `"unknown"` or conflicting evidence is uncertain
  rather than proof that a stream exists. `audio_ext="none"` is not treated as
  audio absence because yt-dlp also uses it for muxed formats. Extractor
  `format.ext` is likewise metadata, not proof of the downloaded container:
  `ContainerCheck` records
  the extractor expectation, actual FFprobe container, provenance, and
  `MATCH`/`DIFFERENT`/`UNVERIFIABLE` outcome in
  `DownloadResult.container_checks`; actual-container disagreement or
  undetectable containers never fail an ordinary download by default.
  Differences or unavailable evidence for stream presence, dimensions, codecs,
  and containers are recorded in `ValidatedMedia.stream_presence_checks`,
  `ValidatedMedia.resolution_check`, `ValidatedMedia.codec_checks`, and
  `DownloadResult.container_checks` (with corresponding plural fields on
  `ProcessedMedia` for processed stream-presence, resolution, and codec
  diagnostics), and rendered as CLI notes. They never fail a usable
  output by default: for example, 427×240 extractor metadata with an actual
  426×240 output, an extractor-muxed format that actually produced video-only
  media, or a valid Matroska artifact whose extractor metadata said `mp4`
  publishes with diagnostics. Each check records its provenance
  (`MetadataSource.FORMAT` for selected format metadata, `WEBPAGE` for
  extracted source metadata, and `UNKNOWN` for other metadata objects). Actual
  stream presence and container always come from FFprobe inspection of the
  validated output; CLI formatting suppresses duplicate identical diagnostics
  but still renders materially different observations.
- Explicit container validation remains exact and fatal when
  `validate_media(expected_container=…)` is supplied, and merge/remux and
  source-measured remux container/layout checks remain strict. Ordinary
  downloads choose their published suffix from reliable actual-container
  detection whenever possible and fall back conservatively without inventing an
  extension when detection or mapping is unavailable.
- Explicit resolution validation is exact when `expected_width`,
  `expected_height`, or `expected_resolution` is supplied, and explicit
  codec validation is exact when `expected_video_codec` or
  `expected_audio_codec` is supplied. Explicit mismatches raise
  `OutputValidationError`; explicit expectations take precedence over
  diagnostic metadata expectations, while an independent extractor
  stream-presence observation remains diagnostic. Source-measured remux checks
  remain exact and fatal on mismatch, because they compare measured FFprobe
  properties of the source with the remuxed output.
- Codec validation uses one normalized comparison: aliases such as
  `avc1.640028`/`h264`, `mp4a.40.2`/`aac`, `vp09.00.31.08`/`vp9`,
  `vp08`/`vp8`, `vc-1`/`vc1`, and `ac-3`/`ac3` are equivalent; `"none"`
  requires the corresponding stream to be absent. Genuinely different codecs
  still differ (and remain fatal for explicit expectations). Extractor-derived
  codec and presence expectations that cannot be reliably compared are
  reported as `MetadataOutcome.UNVERIFIABLE` diagnostics rather than integrity
  failures. Dolby Vision codec tags `dvh1` and `dvhe` are intentionally not
  mapped to `hevc`: FFprobe's `codec_name` does not expose the Dolby Vision
  profile/tag distinction this validator compares, so silently treating them
  as `hevc` would lose meaningful information. Extractor-derived `dvh1`/`dvhe`
  comparisons remain unverifiable diagnostics; an explicit
  `expected_video_codec="dvh1"` or `"dvhe"` remains an exact comparison.
- Optional `min_bitrate` and `max_bitrate` bounds are in bits per second.
  Validation uses the reported container bitrate, falling back to a bitrate
  derived from actual file size and duration or to reported stream bitrates.
- `expected_metadata` accepts validation `MediaMetadata`, extraction source
  metadata, or a structurally compatible object (the `ExpectedMediaMetadata`
  type alias) as a source of expected duration, dimensions, and codec values
  when those attributes are available and explicit arguments are omitted.
  Explicit arguments take precedence. Validation metadata is measured
  technical metadata and keeps exact duration, dimension, and codec
  expectations. Extracted source metadata and other compatible objects have
  approximate provenance: duration follows the provenance rules above, while
  dimensions and codecs become diagnostic expectations with `WEBPAGE` or
  `UNKNOWN` provenance. Supply `duration_reference` to state duration
  provenance explicitly.
- Missing/empty/symlink/non-regular files, malformed or inconsistent FFprobe
  JSON, container mismatches, missing/unexpected streams, explicit
  resolution/codec/bitrate mismatches, source-measured remux mismatches, and
  media without playable streams raise `OutputValidationError` (or its more
  specific `MediaNotFoundError` / `InvalidMediaFormatError` subclasses).
  Corrupt-media FFprobe failures raise `InvalidMediaFormatError`, which also
  subclasses `FFmpegExecutionError` and preserves `command`, `returncode`,
  and `stderr` context; other process failures raise `FFmpegExecutionError`.
  Permission failures raise `PermissionDeniedError`, missing executables raise
  `FFmpegNotFoundError`, FFprobe timeouts raise `FFmpegExecutionError`, and
  disk-space diagnostics raise `DiskSpaceError`. Validation never modifies or
  deletes media files.
- FFprobe stdout and stderr are drained concurrently and retained in bounded
  memory. Diagnostics keep a head/tail slice with an explicit truncation
  marker when they exceed 64 KiB, and stdout JSON larger than 8 MiB raises
  `InvalidMediaFormatError` instead of being retained without limit. Retained
  stderr diagnostics are redacted, including URL credentials that span the
  head/tail retention boundary; FFprobe JSON stdout remains unmodified for
  parsing.

### FFmpeg media processing (`mediaforge_cli.ffmpeg`)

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
  output_dir=None, output_stem=None, ffmpeg_executable=None, timeout=None,
  ffprobe_executable=None, progress_callback=None)` combines separate streams
  with FFmpeg stream copy (`-map 0:v:0 -map 1:a:0 -c copy`). Output is never
  transcoded. Without an explicit `container`, the supplied selection
  determines MP4 versus MKV; without a selection, MP4-safe file extensions
  (`.mp4`, `.m4v`, `.mov`, `.m4a`, `.aac`, `.mp3`) are used as a conservative
  fallback and everything else uses MKV. The default output directory is the
  video's directory; when a selection is present, a trailing `.f<format_id>`
  stream token is removed from the default output stem.
- `remux_media(source_path, *, container, output_dir=None, output_stem=None,
  ffmpeg_executable=None, timeout=None, ffprobe_executable=None,
  progress_callback=None)` copies all streams (`-map 0 -c copy`) into an
  explicit `mp4` or `mkv` container. Existing files are never overwritten;
  collisions receive ` (1)`, ` (2)`, and so on.
- `process_download(result, *, container=None, output_dir=None,
  output_stem=None, remove_sources=False, ffmpeg_executable=None, timeout=None,
  ffprobe_executable=None, progress_callback=None)` connects processing to
  `DownloadResult`. Separate video/audio downloads are merged, single files are
  remuxed only when an explicit different `container` is requested, and
  otherwise a single file is validated with FFprobe and returned unchanged
  without requiring FFmpeg. No-op validation uses a confirmed actual container
  when available; a fallback filename suffix from an unverifiable container is
  never passed as a fatal expected container, while explicit validation and
  genuine structural checks remain strict. An explicit `container` request is
  checked against the confirmed actual container: fallback or unknown
  provenance is inspected first, a confirmed matching container remains a
  no-op, and a differing or unverifiable actual container is remuxed to the
  requested container rather than reported as an unchanged no-op. Original
  downloaded files are
  preserved by default; setting `remove_sources=True` removes them only after
  a new processed output has been validated and published, including on merge
  or remux success.
- `ProcessedMedia` is an immutable result with `path`, `container`, `size_bytes`,
  `operation` (`"merge"`, `"remux"`, or `"none"`), and `source_paths`.
- Processing is lossless and container labels reflect the actual target
  container requested from FFmpeg. MP4 is never faked for incompatible streams;
  only `mp4` and `mkv` outputs are supported, and unsupported containers raise
  `FFmpegError`.
- FFmpeg writes to a hidden `.mediaforge-cli-*.{mp4|mkv}` temporary file inside an
  operation-private workspace under a trusted private temporary directory
  outside the destination directory. On POSIX, the temporary base must be
  private to the user or sticky and owned by root/current user, and the
  operation root and workspace are verified as current-user owned with mode
  `0700`. On Windows, the workspace inherits the temporary directory's
  per-user ACLs. Success requires exit code zero and a non-empty, regular,
  non-symlink output inside that workspace. Before publication, FFprobe must
  confirm the actual target container and expected stream layout:
  merged outputs explicitly require both video and audio, and remuxed outputs
  must preserve the source's measured video and audio stream counts. Merged
  outputs are additionally compared diagnostically against the selected
  extractor's stream-presence, video resolution, and codec metadata; remuxed
  outputs are checked exactly against the source's measured duration,
  resolution, and codecs when reported. Publication uses an exclusive
  placeholder and atomic
  `os.replace`; when the private workspace and the
  destination are on different filesystems, a fully written exclusive staging
  file in the destination directory is identity-checked and atomically
  replace-published. On POSIX, the placeholder is created with mode `0666`
  filtered by the current umask and that mode is applied to the validated
  temporary file before replacement, so published outputs receive normal
  umask-derived permissions while temporary workspace/media remain `0700`/
  `0600` until publication; the process-wide umask is not modified. On
  Windows, POSIX mode bits are not applied and platform ACL behavior is
  retained. Existing files, sidecars, case variants, and
  Unicode-equivalent names are treated as occupied. Temporary or unvalidated
  files are removed after validation failures, failures, timeouts, and
  interruptions.
- FFmpeg, FFprobe, and validation failures are mapped to structured domain
  errors: `FFmpegNotFoundError`, `FFmpegExecutionError` (with `command`,
  `returncode`, and `stderr`), `OutputValidationError`, `DiskSpaceError`,
  `PermissionDeniedError`, `FFmpegError`, and `FilenameError`. Optional
  `timeout`, when supplied, must be positive and finite and applies to both
  FFmpeg and FFprobe validation.
- `progress_callback` receives `ProcessingProgress` snapshots (`started`,
  `progress`, and `finished`) while FFmpeg runs. FFmpeg is invoked with
  `-progress pipe:1` only when a callback is supplied; the lossless stream
  copy arguments, output verification, FFprobe validation, and publication
  behavior are unchanged. Total media duration is probed with FFprobe from the
  source inputs on a best-effort basis before processing starts and is
  reported as `None` when unavailable or when the probe fails. Progress
  values such as processed media time, FFmpeg speed multiplier, and temporary
  output size come directly from FFmpeg's progress blocks; missing values are
  never fabricated. Validation-only `"none"` results do not invoke FFmpeg and
  emit no processing progress. Callback exceptions are ignored so progress
  reporting cannot disrupt processing or validation.
- With a progress callback, FFmpeg stdout is parsed incrementally while
  stderr is drained concurrently. Launch failures, nonzero exits, permission
  and disk errors, and timeout failures preserve the existing domain error
  mapping; a timeout kills the process, reports `returncode=None` with a
  `TimeoutExpired` cause, and removes temporary output. Keyboard interrupts
  terminate the running subprocess and clean up temporary artifacts.
- FFmpeg stdout and stderr are drained concurrently through bounded buffers
  so verbose output cannot exhaust memory or block the child process. Retained
  stdout/stderr diagnostics are capped at 64 KiB (head and tail around an
  explicit truncation marker) and redacted, including URL credentials that
  span the retention boundary; per-line progress parsing caps individual
  stdout lines at 64 KiB.
- mediaforge-cli constrains local FFmpeg and FFprobe inputs with
  `-protocol_whitelist file,crypto,data` before each input, so local
  playlist/container inputs cannot independently open remote HTTP(S)
  resources during local inspection, validation, merge, or remux operations.

### Command-line interface (`mediaforge_cli.cli`)

- The CLI is an `argparse` package with three command groups: `info`
  (media information), `download` (media downloading and optional processing),
  and `process` with `merge` and `remux` subcommands (lossless FFmpeg media
  processing).
- The `mediaforge-cli` console script (installed from `pyproject.toml`) and
  `python -m mediaforge_cli` both invoke `mediaforge_cli.cli:main`. `build_parser()`
  exposes the complete parser for tests and integration.
- The CLI is a thin presentation and validation layer. Extraction, format
  selection, downloading, validation, merging, and remuxing are delegated to
  the existing public library functions; the CLI does not duplicate media
  engine logic.
- Argument parsing validates quality presets, positive finite timeouts,
  `mp4`/`mkv` processing containers, mutually exclusive `--quality` and
  `--format` options, and required positional arguments. Usage errors are
  reported by `argparse` with exit code `2`.
- Expected mediaforge-cli domain failures (`MediaForgeError` and its subclasses)
  are printed as concise `Error: ...` messages on standard error and return
  exit code `1` without a traceback. Keyboard interrupts print `Interrupted.`
  on standard error and return exit code `130`. Successful commands return
  `0`; running the CLI without a command prints top-level help and returns
  `0`.
- CLI output is encoding-safe for strict terminal encodings. Standard output
  and standard error are wrapped independently at the CLI boundary; if a
  stream cannot encode a character (for example Persian or other non-CP1252
  text on a CP1252 stream), that character is replaced for that stream instead
  of raising `UnicodeEncodeError`. Representable text, UTF-8 output, Rich
  markup, colors, terminal-width detection, and progress rendering are
  preserved, and library imports do not reconfigure or replace process-wide
  streams. Help, version, usage errors, expected error messages, and live
  progress use the same handling.
- `info` renders metadata fields and a table of available formats using Rich.
  `download` reports verified downloaded files and any merge/remux/validation
  result, and integrates the existing `process_download` workflow by default
  for separate video/audio downloads. `process merge` and `process remux`
  report the published output path, operation, container, size, and source
  paths.
- Interactive commands render a transient Rich live display on standard
  error while work is in progress. `info` shows a `Fetching media
  information` status; `download` progresses through fetching, downloading
  each selected format, and processing or validation; `process merge` and
  `process remux` show processing progress. The live display clears when the
  operation ends, leaving the existing static summaries on standard output
  and the existing `Error:`/`Interrupted.` messages on standard error.
- The live display is enabled only when the progress console (standard error
  in the CLI) is an interactive terminal and is not a dumb or unknown
  terminal. Redirected, piped, non-interactive, `TERM=dumb`, and
  `TERM=unknown` executions attach no progress callbacks, emit no live
  display and no terminal control codes, and print only the existing static
  output. A terminal without color support still renders the text and
  progress bars without color styling.
- Download rows show the format being downloaded (for example
  `Downloading video f137` or `Downloading audio f140`), downloaded and
  exact or estimated total sizes, percentage, transfer speed, ETA, fragment
  counts when reported, elapsed time when no other metric is available, and
  transfer-complete/failure states. Percentages and bars are derived only from
  an exact total or exact fragment counters; an estimated byte total is marked
  with `~` and is not used as a percentage denominator, and unknown totals omit
  percentages and bars instead of inventing values.
- Processing rows show `Merging video and audio` or `Remuxing media`,
  processed media time and total duration when available, percentage,
  FFmpeg speed multiplier, and `Completed` with duration and output size when
  reported. When duration or progress information is unavailable, the row
  shows only reported values (or `Starting...`/`Processing...`) and no
  fabricated percentage. Completing processing hides completed download rows
  and the stage status to keep the display focused.
- On failure or Ctrl-C, unfinished live-display rows are marked `Failed` or
  `Interrupted` before the transient display is cleared, then the existing
  error or interrupt handling prints its concise message. Rendering,
  callback, and Rich failures are isolated so they never abort or alter the
  underlying extraction, download, processing, or validation workflow.
- Fast operations clear the transient display immediately and leave only the
  final summary, so no stale progress bars remain in the terminal scrollback.

## Main features

The following capabilities summarize the project; status tags indicate what is
available through the library and the CLI.

- **Media extraction (library and CLI implemented):** via the yt-dlp Python
  API, including available formats, title, duration, website details, codecs,
  resolutions, and estimated sizes. `mediaforge-cli info` exposes this information
  with metadata fields and a format table.
- **Quality selection (library and CLI implemented):** best available, 1080p,
  720p, 480p, 360p, any other resolution the source reports (for example
  `240p`), or a specific available format through
  `mediaforge-cli download --quality` or `--format`. A requested maximum
  resolution is never silently exceeded.
- **Filename handling (library and CLI implemented):** safe cross-platform
  output names and collision-free path generation, configured through
  `--filename`, `--output`, and `--output-stem`.
- **Error management (library and CLI implemented):** structured domain errors
  for use by the extraction, download, FFmpeg, and validation layers. The CLI
  prints expected errors to standard error and returns meaningful exit codes.
- **Download engine (library and CLI implemented):** downloads exact selected
  formats through yt-dlp with safe collision-free output paths, known exact-size
  disk-space checks, completed-file verification, FFprobe container/stream
  validation, failure cleanup, and structured error mapping. Approximate
  extractor size estimates are advisory. Separate
  video/audio selections produce two verified files; `mediaforge-cli download`
  merges them by default through the existing FFmpeg processing workflow
  unless `--no-process` is specified. An optional structured
  `progress_callback` exposes normalized download progress without
  interfering with downloads or FFprobe validation.
- **FFmpeg integration (library and CLI implemented):** lossless merging and
  remuxing with stream copy, preferring MP4 when codecs are known to be
  compatible and falling back to MKV otherwise, exposed as
  `mediaforge-cli process merge` and `mediaforge-cli process remux`. No transcoding,
  no overwritten files, no mislabeled containers, and verified safe
  publication. An optional `progress_callback` reports FFmpeg processing
  media time, duration when available, speed, and output size from real
  `-progress` output.
- **Output validation (library and CLI implemented; integrated into download
  and processing workflows):** FFprobe inspection and verification of file
  existence, nonzero size, readable container, expected container, actual
  video/audio streams, duration tolerance, explicit/measured resolution and
  codecs, and optional bitrate range before success is reported. Extractor
  stream-presence, container, resolution, and codec differences are recorded
  diagnostically and do not fail default publication. Download and processing
  workflows pass extractor expectations as diagnostics and source-measured
  checks remain exact; validation also covers single-file no-op processing
  results.
- **Rich terminal progress UX (library and CLI implemented):** an
  interactive, transient live display on standard error shows extraction
  stages, per-format download progress (downloaded/total size, percentage,
  speed, ETA, fragments), and FFmpeg processing progress (processed media
  time, duration, percentage, speed) with completion, failure, interruption,
  and warning states. The display is driven by real yt-dlp and FFmpeg progress
  data, never fabricates missing values, clears on completion, and falls
  back to the existing static summaries in non-interactive, redirected,
  piped, and dumb terminals.

mediaforge-cli does not attempt to bypass DRM or website access controls.

## Technology stack

| Component | Purpose |
| --- | --- |
| Python 3.11+ | Application runtime (3.11 is the reference version) |
| yt-dlp | Media extraction and downloading |
| FFmpeg | Stream merging and remuxing |
| FFprobe | Media inspection and output validation |
| Rich | Terminal interface and progress display |
| setuptools, build, twine | Packaging, distribution building, metadata validation |
| Pytest | Automated testing |
| GitHub Actions | Cross-platform CI and distribution verification |

## Supported platforms and Python versions

- **Python:** 3.11 or newer (`requires-python = ">=3.11"`). Python 3.11 is the
  reference version. The CI matrix executes the full suite on Python 3.11,
  3.12, 3.13, and 3.14.
- **Operating systems:** macOS, Linux, and Windows are supported targets. The
  GitHub Actions matrix executes the full suite on Ubuntu, macOS, and Windows,
  and a separate job builds and clean-installs the distributions on Ubuntu.
  Local development and verification in this repository were performed on
  macOS; Linux and Windows runtime coverage comes from CI.
- **Package format:** mediaforge-cli is a pure-Python package that builds a
  platform-independent `py3-none-any` wheel and a source distribution.
- **External media tools:** FFmpeg and FFprobe are required as separate system
  executables. They are not bundled in the Python package. FFmpeg performs
  merging/remuxing; FFprobe is required for download validation and all
  processing paths, including single-file no-op validation.
- **Terminal:** live progress requires an interactive, non-dumb stderr
  terminal. Non-interactive, redirected, piped, `TERM=dumb`, and
  `TERM=unknown` environments remain supported with static output only.
- **Network:** `info` and `download` require network access to the media
  source. Local processing commands work offline once FFmpeg and FFprobe are
  available.

## Prerequisites

- **Python 3.11 or newer** (3.11 is the reference version).
- **yt-dlp 2026.1.31 or newer** (the declared minimum is required for the
  downloader classes MediaForge imports and verifies).
- **FFmpeg** and **FFprobe** available on `PATH`, or supplied with
  `ffmpeg_executable` and `ffprobe_executable` in the library (or `--ffmpeg`
  and `--ffprobe` in the CLI), for merging/remuxing, HLS container
  correction, and output validation.
  FFprobe is required by downloads and all processing paths, including
  single-file no-op results; FFmpeg is required for HLS container correction
  and processing operations, but is not needed for an already-valid single-file
  no-op result.
- A working network connection for media information (`info`) and downloads.

Verify your tools:

```bash
python3.11 --version
ffmpeg -version
ffprobe -version
```

## Installation

mediaforge-cli is distributed through
[GitHub Releases](https://github.com/taji-mohammadmahdi/mediaforge-cli/releases)
and [PyPI](https://pypi.org/project/mediaforge-cli/). This repository contains
the v1.0.8 release, following the v1.0.7 fragmented-download integrity release,
the v1.0.6 progress-and-quality release, the v1.0.5 redirected-source release,
the v1.0.4 HLS timeout release, the v1.0.3 HLS correction release, and the
v1.0.2 namespace-migration release; historical versions v1.0.0, v1.0.1,
v1.0.2, v1.0.3, v1.0.4, v1.0.5, v1.0.6, and v1.0.7 remain available and
unchanged.

The canonical identity is consistent everywhere:

| Component | Name |
| --- | --- |
| PyPI distribution | `mediaforge-cli` |
| GitHub repository | `mediaforge-cli` |
| Python import package | `mediaforge_cli` |
| Console command | `mediaforge-cli` |

Installing `mediaforge-cli` provides `import mediaforge_cli` and the
`mediaforge-cli` command. Do not use `pip install mediaforge`, which refers to
an unrelated PyPI project.

### Install from PyPI

Install the latest release from PyPI in a clean virtual environment:

```bash
python3.11 -m venv .venv
source .venv/bin/activate        # Windows PowerShell: .venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install mediaforge-cli
```

To install the v1.0.8 release explicitly:

```bash
python -m pip install "mediaforge-cli==1.0.8"
```

The v1.0.7 fragmented-download integrity release remains available as
`mediaforge-cli==1.0.7`; the v1.0.6 progress-and-quality release remains available as
`mediaforge-cli==1.0.6`; the v1.0.5 redirected-source release remains available as
`mediaforge-cli==1.0.5`; the v1.0.4 HLS timeout release remains available as
`mediaforge-cli==1.0.4`; the v1.0.3 HLS correction release remains available as
`mediaforge-cli==1.0.3`; the v1.0.2 namespace-migration release remains
available as `mediaforge-cli==1.0.2` and uses the same canonical Python/CLI identity.
Historical version 1.0.1 remains available on PyPI as `mediaforge-cli` and uses
the legacy `mediaforge` import package and console command; version 1.0.0 remains
available as a GitHub Release with the legacy namespace.

### Install from a built distribution

Build the distributions from a checkout (see
[Building distributions](https://github.com/taji-mohammadmahdi/mediaforge-cli/blob/main/README.md#building-distributions)),
then install the wheel or source distribution into a clean virtual environment:

```bash
python3.11 -m venv .venv
source .venv/bin/activate        # Windows PowerShell: .venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install ./dist/mediaforge_cli-1.0.8-py3-none-any.whl
# or install the source distribution:
# python -m pip install ./dist/mediaforge_cli-1.0.8.tar.gz
```

Install from a local checkout without building an artifact first:

```bash
python3.11 -m venv .venv
source .venv/bin/activate        # Windows PowerShell: .venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install .
```

Verify the installation and dependency consistency:

```bash
mediaforge-cli --version
mediaforge-cli --help
python -m mediaforge_cli --version
python -c "import mediaforge_cli; print(mediaforge_cli.__version__)"
ffmpeg -version
ffprobe -version
python -m pip check
```

`python -m pip check` should print `No broken requirements found.` The
installed `mediaforge-cli` command must resolve to the virtual environment's
console script; `python -m mediaforge_cli` provides the same interface. The
installed distribution metadata name is `mediaforge-cli`, the Python import
package is `mediaforge_cli`, and the console command is `mediaforge-cli`.

### Uninstall

Remove mediaforge-cli and its console script from the active virtual environment:

```bash
python -m pip uninstall mediaforge-cli
```

### Reporting installation problems

Open a concise issue on the
[mediaforge-cli issue tracker](https://github.com/taji-mohammadmahdi/mediaforge-cli/issues)
and include:

- the mediaforge-cli version from `mediaforge-cli --version` and how it was installed
  (PyPI `mediaforge-cli`, GitHub Release source archive, built wheel or source
  distribution, or a local checkout);
- operating system, Python version, pip version, and FFmpeg/FFprobe versions
  (or the missing-tool error);
- the exact install or run command and the relevant error output;
- the `python -m pip check` result and whether the problem reproduces in a
  fresh virtual environment.

Remove credentials, tokens, private URLs, or other sensitive values from logs.
For suspected security vulnerabilities, follow
[SECURITY.md](https://github.com/taji-mohammadmahdi/mediaforge-cli/blob/main/SECURITY.md)
instead of posting sensitive details in a public issue.

### Development installation

```bash
# Clone the repository
git clone git@github.com:taji-mohammadmahdi/mediaforge-cli.git
cd mediaforge-cli

# Create and activate a virtual environment
python3.11 -m venv .venv
source .venv/bin/activate

# Install mediaforge-cli in editable mode with development dependencies
python -m pip install --upgrade pip
pip install -e ".[dev]"
```

### macOS

```bash
brew install ffmpeg python@3.11
```

### Linux

Use your distribution's package manager to install FFmpeg and Python 3.11, then
follow the same virtual environment and installation steps as macOS. For
example, on Debian/Ubuntu:

```bash
sudo apt update
sudo apt install ffmpeg python3.11 python3.11-venv
```

### Windows

Install FFmpeg (for example with `winget install Gyan.FFmpeg` or Chocolatey) and
ensure `ffmpeg.exe` and `ffprobe.exe` are on `PATH`. Open a new terminal after
installation so the updated `PATH` is visible. Install Python 3.11+ from
python.org (the `py` launcher is installed with it), then create and activate a
virtual environment from PowerShell:

```powershell
py -3.11 -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install .
```

If the media tools are not on `PATH`, pass their full paths:

```powershell
mediaforge-cli process remux .\recording.mkv --container mp4 `
  --ffmpeg "C:\ffmpeg\bin\ffmpeg.exe" `
  --ffprobe "C:\ffmpeg\bin\ffprobe.exe"
```

> Local verification was performed on macOS. CI installs FFmpeg/FFprobe and
> runs the full test suite on Linux, macOS, and Windows plus distribution
> build/install checks on Ubuntu; see
> [Continuous integration](https://github.com/taji-mohammadmahdi/mediaforge-cli/blob/main/README.md#continuous-integration) and
> [Supported platforms and Python versions](https://github.com/taji-mohammadmahdi/mediaforge-cli/blob/main/README.md#supported-platforms-and-python-versions).

## Building distributions

Install the release tooling and build the source and wheel distributions:

```bash
source .venv/bin/activate
python -m pip install -e ".[release]"
python -m build
python -m twine check dist/*
```

`python -m build` produces:

- `dist/mediaforge_cli-1.0.8-py3-none-any.whl` — the pure-Python wheel
  containing the `mediaforge_cli` import package and `mediaforge-cli` console
  entry point, excluding tests, caches, virtual environments, and local media.
- `dist/mediaforge_cli-1.0.8.tar.gz` — the source distribution containing the
  package sources, tests, README, changelog, requirements, and manifest.

The distribution metadata name is `mediaforge-cli`; archive filenames use the
normalized `mediaforge_cli` form. The Python import package is `mediaforge_cli`
and the console command is `mediaforge-cli`.

With a fixed `SOURCE_DATE_EPOCH`, the wheel contents are reproducible in the
tested environment. Build and distribution artifacts live under `dist/` and
`build/` and are excluded from Git.

Builds run in an isolated environment, so `python -m build` downloads
`setuptools` and `wheel` unless they are cached. To build without network
access, install the build dependencies into the active environment and use
`python -m build --no-isolation`.

Run the packaging installation verification (requires network access to
install runtime dependencies into clean virtual environments):

```bash
MEDIAFORGE_CLI_PACKAGING_TESTS=1 pytest -q tests/test_packaging.py
```

This builds the distributions in an isolated copy, validates metadata with
`twine check`, inspects wheel/source-distribution contents, installs both into
separate clean virtual environments, checks `pip check`, verifies installed
metadata and the `mediaforge-cli` entry point, checks FFmpeg/FFprobe discovery,
and exercises installed `info`, `download`, `process merge`, and
`process remux` commands against local media served over a local HTTP server.

## Continuous integration

The GitHub Actions workflow is
[`.github/workflows/ci.yml`](https://github.com/taji-mohammadmahdi/mediaforge-cli/blob/main/.github/workflows/ci.yml):

- **Lint job:** Ubuntu with Python 3.11 installs the development dependencies
  and runs `python -m ruff check .` with the Ruff configuration from
  `pyproject.toml`.
- **Tests matrix:** Ubuntu, macOS, and Windows runners across Python 3.11,
  3.12, 3.13, and 3.14. Each job installs FFmpeg and FFprobe, installs the
  package in editable mode with `.[dev]`, checks dependency consistency with
  `python -m pip check`, and runs the complete deterministic test suite.
  Windows jobs enable long-path support for filename tests.
- **Build job:** Ubuntu with Python 3.11 installs the release tooling, checks
  dependency consistency with `python -m pip check`, builds the source and
  wheel distributions with `python -m build`, validates them with
  `python -m twine check dist/*`, runs the packaging installation tests with
  `MEDIAFORGE_CLI_PACKAGING_TESTS=1`, and uploads `dist/` as a workflow artifact.
- **Optional network job:** Available on manual `workflow_dispatch` runs with
  the `run_network_tests` input enabled. It runs
  `tests/test_network_optional.py` with `MEDIAFORGE_CLI_NETWORK_TESTS=1`; routine
  CI does not depend on third-party websites.

Routine CI does not publish packages, create tags, or create GitHub Releases.
PyPI publication is performed by a separate tag-triggered workflow described
under [Publishing to PyPI](https://github.com/taji-mohammadmahdi/mediaforge-cli/blob/main/README.md#publishing-to-pypi).
See [Release preparation](https://github.com/taji-mohammadmahdi/mediaforge-cli/blob/main/README.md#release-preparation)
for the manual release steps.

## Usage

After installation, run the CLI from the activated virtual environment as
`mediaforge-cli`; `python -m mediaforge_cli` exposes the same interface. Use
`mediaforge-cli --help`, `mediaforge-cli COMMAND --help`, and
`mediaforge-cli process OPERATION --help` for built-in help.

CLI requirements:

- `mediaforge-cli info` uses yt-dlp metadata extraction and network access only.
- `mediaforge-cli download` requires FFprobe. FFmpeg is also required for
  native HLS MPEG-TS container correction, separate video/audio stream
  merging, and requested remuxes. Use `--ffprobe` and `--ffmpeg` to supply
  explicit executable paths for validation, HLS correction, and processing.
- `mediaforge-cli process merge` and `mediaforge-cli process remux` require both
  FFmpeg and FFprobe.

### Available commands

| Command | Purpose |
| --- | --- |
| `mediaforge-cli info URL` | Inspect a media URL and display metadata and available formats. |
| `mediaforge-cli download URL` | Extract, select, download, validate, and optionally merge/process media. |
| `mediaforge-cli process merge VIDEO AUDIO` | Losslessly combine separate video and audio files with FFmpeg. |
| `mediaforge-cli process remux SOURCE --container CONTAINER` | Losslessly copy a media file into another container. |

### `mediaforge-cli info`

```bash
mediaforge-cli info URL [--socket-timeout SECONDS] [--proxy URL]
```

`info` delegates to `mediaforge_cli.extraction.extract_media` and displays the
title, ID, URL, uploader, extractor, duration, resolution, FPS, view count,
upload date, description preview, and a table of available formats. The
format table includes each format ID, stream type (video+audio, video only,
audio only, or unknown), resolution and FPS, video codec, audio codec,
bitrate, estimated size, and extension.

Options:

- `--socket-timeout SECONDS` — positive finite network timeout in seconds.
  Defaults to `30.0`.
- `--proxy URL` — explicit HTTP or SOCKS proxy URL. By default connections
  are direct and proxy environment variables are ignored. An explicit proxy
  is trusted infrastructure; target hostnames are pre-validated but
  proxy-side DNS/connection is outside direct socket pinning.

Examples:

```bash
# Inspect available metadata and formats
mediaforge-cli info "https://example.com/video"

# Use a longer network timeout
mediaforge-cli info "https://example.com/video" --socket-timeout 60
```

### `mediaforge-cli download`

```bash
mediaforge-cli download URL [options]
```

`download` extracts the URL, selects formats, downloads them through the
existing yt-dlp download engine, and validates every downloaded file with
FFprobe. By default it then runs the existing `process_download` workflow:
separate video and audio downloads are merged losslessly into one MP4 or MKV
file, while a single downloaded file is validated without invoking FFmpeg
unless `--container` requests a remux.

Options:

- `-q, --quality QUALITY` — quality preset: `best`, `1080p`, `720p`, `480p`,
  or `360p` (case-insensitive). Defaults to `best`. The resolution preset is
  a maximum height and is never silently exceeded. Mutually exclusive with
  `--format`.
- `-f, --format FORMAT` — explicit format ID or `video_id+audio_id`
  combination instead of `--quality`. Mutually exclusive with `--quality`.
  Unknown or malformed specifications are reported as mediaforge-cli errors.
- `-o, --output DIR` — destination directory. Defaults to the current
  directory. It is created when necessary and resolved to an absolute path.
- `--filename STEM` — base filename stem without extension. It is sanitized
  by the filename layer. Separate video/audio downloads receive
  `.f<format_id>` stream tokens.
- `--socket-timeout SECONDS` — positive finite network timeout in seconds for
  extraction and downloading. Defaults to `30.0`.
- `--proxy URL` — explicit HTTP or SOCKS proxy URL. By default connections
  are direct and proxy environment variables are ignored. An explicit proxy
  is trusted infrastructure; target hostnames are pre-validated but
  proxy-side DNS/connection is outside direct socket pinning.
- `--container CONTAINER` — processed output container, `mp4` or `mkv`.
  Supplying it runs processing even for a single downloaded file; the same
  container is validated without FFmpeg, and a different container is
  remuxed. For merged output, MP4 is used only when the selected codecs are
  MP4-compatible and MKV otherwise when `--container` is omitted. Ignored
  with `--no-process`.
- `--no-process` — skip optional post-download merging/processing and leave
  the verified downloaded files as they are. Required native HLS MPEG-TS
  container correction still runs during download; if that required
  correction cannot complete, the download fails rather than publishing an
  unvalidated artifact. For separate video/audio streams a note explains that
  they were not merged. `--container` and `--remove-sources` are ignored
  with this flag.
- `--remove-sources` — remove original downloaded files only after a new
  processed output has been validated and published. Validation-only no-op
  results and `--no-process` keep the original downloads.
- `--ffmpeg PATH` — FFmpeg executable name or path used for optional
  processing and native HLS container correction. Defaults to searching
  `PATH`.
- `--ffprobe PATH` — FFprobe executable name or path used for download
  validation, HLS container checks, and processing. Defaults to searching
  `PATH`.
- `--process-timeout SECONDS` — positive finite timeout in seconds for FFmpeg
  and FFprobe processing operations, including native HLS container correction
  and its inspection/validation subprocesses.
- `--duration-drift-limit SECONDS` — non-negative absolute difference in
  seconds from an approximate metadata duration before the drift is flagged
  as suspicious (default: 30). It affects warning severity only and does
  not affect default download success; both shorter and longer media are
  classified by absolute magnitude.
- `--strict-duration-drift` — fail when an approximate metadata duration
  differs beyond the effective duration tolerance in either direction, or
  when the media duration cannot be verified (default: accept and report).
  Exact references keep their documented symmetric semantics.
- `--stream-duration-tolerance SECONDS` — non-negative tolerance in seconds
  for the video/audio duration diagnostic (default: 1). A difference beyond it
  is reported as a note rather than failing the download.
- `--strict-stream-durations` — fail when video and audio durations differ
  beyond `--stream-duration-tolerance`, or cannot be verified because
  per-stream durations are unavailable (for example Matroska/WebM), instead
  of recording the difference as a diagnostic. By default, merged
  outputs still publish with a diagnostic; the strict flag applies to
  validation-only, merged, and remuxed outputs. The `process merge` and
  `process remux` commands accept `--stream-duration-tolerance` and
  `--strict-stream-durations` as well.

Examples:

```bash
# Download the best available quality; separate streams are merged by default
mediaforge-cli download "https://example.com/video"

# Download at most 720p
mediaforge-cli download "https://example.com/video" --quality 720p

# Choose a specific format and keep the raw downloads unmerged
mediaforge-cli download "https://example.com/video" --format 137+140 --no-process

# Merge into MKV, remove originals, and set the base filename and directory
mediaforge-cli download "https://example.com/video" --container mkv \
  --remove-sources --filename "My Video" --output ./downloads

# Supply explicit FFmpeg/FFprobe paths and timeouts
mediaforge-cli download "https://example.com/video" \
  --ffmpeg /opt/homebrew/bin/ffmpeg --ffprobe /opt/homebrew/bin/ffprobe \
  --socket-timeout 60 --process-timeout 300
```

On success, `download` lists every verified downloaded file with its size and
reports any merged, remuxed, or validated output. Expected failures are
printed to standard error as `Error: ...` and return exit code `1`; partial
downloads and temporary processing outputs are cleaned up by the underlying
download and FFmpeg workflows.

### `mediaforge-cli process merge`

```bash
mediaforge-cli process merge VIDEO AUDIO [options]
```

Losslessly combines one video input and one audio input using FFmpeg stream
copy (`-c copy`) and validates the result with FFprobe before publication.
Inputs are never modified or removed by this command, and existing output
files are never overwritten; a collision-free ` (1)`, ` (2)`, ... name is
allocated instead.

Options:

- `--container CONTAINER` — `mp4` or `mkv`. Optional. When omitted, MP4 is
  used when both input extensions are MP4-safe (`.mp4`, `.m4v`, `.mov`,
  `.m4a`, `.aac`, `.mp3`); otherwise MKV is used.
- `-o, --output DIR` — destination directory. Defaults to the video input's
  directory.
- `--output-stem STEM` — output filename stem without extension. Defaults to
  the video input's filename stem.
- `--ffmpeg PATH` — FFmpeg executable name or path. Defaults to searching
  `PATH`.
- `--ffprobe PATH` — FFprobe executable name or path. Defaults to searching
  `PATH`.
- `--timeout SECONDS` — positive finite timeout for FFmpeg and FFprobe.

Examples:

```bash
mediaforge-cli process merge ./downloads/Video.f137.mp4 ./downloads/Video.f140.m4a \
  --output ./processed

mediaforge-cli process merge video.mp4 audio.m4a --container mkv \
  --output-stem Combined --timeout 120
```

### `mediaforge-cli process remux`

```bash
mediaforge-cli process remux SOURCE --container CONTAINER [options]
```

Copies every stream from the source file into another container using FFmpeg
stream copy and validates the result with FFprobe before publication. The
source is never modified or removed, and existing output files are never
overwritten.

Options:

- `--container CONTAINER` — required target container: `mp4` or `mkv`.
- `-o, --output DIR` — destination directory. Defaults to the source file's
  directory.
- `--output-stem STEM` — output filename stem without extension. Defaults to
  the source filename stem.
- `--ffmpeg PATH` — FFmpeg executable name or path. Defaults to searching
  `PATH`.
- `--ffprobe PATH` — FFprobe executable name or path. Defaults to searching
  `PATH`.
- `--timeout SECONDS` — positive finite timeout for FFmpeg and FFprobe.

Examples:

```bash
mediaforge-cli process remux ./downloads/Recording.mp4 --container mkv \
  --output ./processed

mediaforge-cli process remux recording.mkv --container mp4 \
  --output-stem Recording --timeout 120
```

### Progress reporting and terminal behavior

When standard error is an interactive, non-dumb terminal, `mediaforge-cli info`,
`mediaforge-cli download`, `mediaforge-cli process merge`, and `mediaforge-cli process
remux` display a transient Rich live progress area on standard error:

- The current stage is shown first (`Fetching media information`,
  `Downloading media`, `Processing media`, or `Validating output`).
- Each selected download format gets its own row with the format role and ID
  (`Downloading video f137`, `Downloading audio f140`, or `Downloading f18`),
  downloaded and total size, percentage, transfer speed, ETA, and fragment
  counts when yt-dlp reports them. The percentage and bar always rest on an
  authoritative denominator: an exact total size, or the exact completed/total
  fragment count for segmented downloads (`fragment 4/24 (16.7%)`), whose ETA
  is derived from those counters and the elapsed time. When only an estimated
  byte total is known, the size is marked with `~` and no percentage or bar is
  drawn from it, because the downloader revises that estimate while the
  transfer runs. When no total is known, the row shows the downloaded size
  without a percentage or bar.
- FFmpeg processing gets a row showing `Merging video and audio` or
  `Remuxing media`, processed media time, total duration when FFprobe can
  report it, percentage, and FFmpeg's speed multiplier. If duration or
  progress information is unavailable, only reported values are shown.
- A finished download row reports the transferred amount (for example
  `16.1 MiB transferred`) rather than claiming the operation is complete,
  because merging, remuxing and validation may still follow; `Completed` is
  used for those post-processing rows. Failures include a concise failure
  reason. On errors or Ctrl-C, unfinished
  rows are marked `Failed` or `Interrupted` before the live area clears.
- The live area is transient: when the command finishes it clears, and the
  existing static result summary is printed to standard output (or the
  existing `Error:`/`Interrupted.` message to standard error).

Progress is attached to the library workflows only while the live display is
enabled. Non-interactive execution, redirected or piped standard error,
`TERM=dumb`, and `TERM=unknown` produce no live display, no progress
callbacks, and no terminal control codes; only the existing static output is
written. Redirecting standard output while standard error remains an
interactive terminal still shows progress on standard error and writes the
final summary to the redirected output. A terminal without color support
still renders the text and bars without color styling. Very fast operations
clear the transient display immediately, leaving only the final summary.

```bash
# In an interactive terminal: stage, per-format progress, processing, summary
mediaforge-cli download "https://example.com/video" --output ./downloads

# Standard output redirected to a file; progress stays on the interactive stderr
mediaforge-cli download "https://example.com/video" >./summary.txt

# Standard error redirected or piped: no live display, static output only
mediaforge-cli process merge video.mp4 audio.m4a 2>./process.log
```

### Exit codes and error reporting

| Exit code | Meaning |
| --- | --- |
| `0` | Command completed successfully, or help/version was printed. |
| `1` | Expected mediaforge-cli domain or operational failure; a concise `Error: ...` message is printed to standard error without a traceback. |
| `2` | CLI usage error from `argparse`: missing required argument, unknown command, invalid option value, or mutually exclusive options. Usage and the error are printed to standard error. |
| `130` | Keyboard interrupt (Ctrl-C); `Interrupted.` is printed to standard error. |

`mediaforge-cli --help`, per-command `--help`, and running `mediaforge-cli` without a
command exit with code `0`. Running `mediaforge-cli process` without an operation
is a usage error and exits with code `2`. Successful command output is
printed to standard output; error messages are printed to standard error.

### Current CLI limitations

- Live progress requires standard error to be an interactive, non-dumb
  terminal. Redirected, piped, non-interactive, `TERM=dumb`, and
  `TERM=unknown` runs print only static metadata, tables, and final
  summaries, and progress is not written to log files.
- Media processing is exposed as `process merge` and `process remux`.
  `process_download` is integrated into `download` and is not a separate CLI
  subcommand.
- Each invocation handles one media item; playlists and multi-item results
  are rejected by the extraction layer with `UnsupportedURLError`.
- There is no JSON output, dry-run mode, or interactive mode.
- The CLI uses the existing library error semantics and does not bypass
  authentication, DRM, or website access controls.

### Python library usage

The extraction, format-selection, download, FFmpeg processing, and validation
libraries can be used directly:

```python
from mediaforge_cli.downloader import download_media
from mediaforge_cli.extraction import extract_media
from mediaforge_cli.ffmpeg import process_download, remux_media
from mediaforge_cli.formats import select_format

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
only after a new processed file has been validated and published successfully.

For a single downloaded file, `process_download(download)` validates it with
FFprobe and returns a `"none"` result containing the existing file without
invoking FFmpeg. A container confirmed by FFprobe is used for appropriate
validation; a fallback suffix retained when container detection was
unavailable does not become a fatal expected-container requirement. An
explicit container request is checked against the confirmed actual container
and fallback/unknown provenance is inspected first; matching suffixes are not
treated as confirmation, and a differing or unverifiable actual container is
remuxed to the requested container. For example,
`process_download(download, container="mkv", output_dir="./processed")`
remuxes when the confirmed actual container does not satisfy the request.
Validated files can also be inspected directly:

```python
from mediaforge_cli.validation import inspect_media, validate_media

info = inspect_media("./downloads/Video.mp4")
print(info.container, info.has_video, info.has_audio, info.size_bytes)
validated = validate_media(
    "./downloads/Video.mp4",
    expected_container="mp4",
    expect_video=True,
    expect_audio=True,
)
print(validated.path, validated.video_streams, validated.audio_streams)
```

If validation fails, `OutputValidationError` reports the missing, unexpected,
or mismatched container/stream rather than treating a successful download or
FFmpeg exit status as sufficient. Direct processing is also available:

```python
from mediaforge_cli.ffmpeg import merge_video_audio, remux_media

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

All processing uses FFmpeg stream copy (`-c copy`) and never transcodes.
Merged and remuxed outputs are inspected by FFprobe before publication; on
processing, validation, timeout, or interruption failures, no partial or
unvalidated output is published and temporary files are removed.

Structured progress is available directly from the library without any
terminal rendering. Callback exceptions are ignored so progress reporting
cannot interrupt downloads or processing:

```python
from mediaforge_cli.downloader import download_media
from mediaforge_cli.ffmpeg import process_download
from mediaforge_cli.progress import DownloadProgress, ProcessingProgress


def on_download(event: DownloadProgress) -> None:
    if event.percentage is not None:
        print(
            event.format_id,
            f"{event.percentage:.1f}%",
            event.downloaded_bytes,
            event.total_bytes_estimate or event.total_bytes,
            event.speed,
            event.eta,
        )


def on_processing(event: ProcessingProgress) -> None:
    print(
        event.status,
        event.operation,
        event.out_time_seconds,
        event.duration_seconds,
        event.speed,
        event.total_size_bytes,
    )


download = download_media(
    extraction,
    selection,
    output_dir="./downloads",
    progress_callback=on_download,
)
processed = process_download(download, progress_callback=on_processing)
```

`download_media` keeps its existing raw `progress_hook` pass-through
behavior; `progress_callback` can be used alone or alongside it.
`process_download`, `merge_video_audio`, and `remux_media` emit processing
progress only when FFmpeg actually runs, so validation-only `"none"` results
emit no processing snapshots. `mediaforge_cli.progress` supplies
`parse_ytdlp_progress` and `FFmpegProgressParser` for consuming raw yt-dlp
mappings or FFmpeg `-progress` output directly.

## Quality selection

Quality selection is implemented in `mediaforge_cli.formats` as a **maximum
resolution constraint**:

- `best` — highest quality available for the source.
- `1080p`, `720p`, `480p`, `360p` — documented presets that select the best
  stream whose height does not exceed the requested value.
- Any other `<height>p` value, such as `240p` or `1440p` — the same constraint
  applied to an arbitrary height, so a resolution that `info` displays can
  always be requested rather than rejected as an unknown preset.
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
- If a source has neither video nor audio-only formats but contains formats
  whose video and audio codec metadata are both unreported (generic direct
  media URLs), the best such format is selected as a single directly
  downloadable format. A height cap still excludes formats whose height is
  unknown or above the cap. Formats whose codecs are explicitly `"none"` for
  both streams remain unusable.
- If video formats exist but none satisfy the requested maximum height,
  `FormatUnavailableError` is raised with the available heights instead of
  silently exceeding the request. The CLI exposes the presets and any reported
  resolution through `mediaforge-cli download --quality` and explicit format
  IDs through `mediaforge-cli download --format`. `info` and `download` use the
  same vocabulary: a height shown by `info` is accepted by `--quality`.

## Output format behavior

FFmpeg processing is implemented and always performs stream copy without
transcoding:

- MP4 is preferred when the selected video and audio codecs are known to be
  MP4-compatible.
- MKV is used automatically whenever MP4 compatibility cannot be established,
  so streams can be copied without re-encoding.
- An explicit `container="mp4"` or `container="mkv"` overrides automatic
  selection; unsupported containers are rejected with `FFmpegError`. The CLI
  exposes the same choice through `--container mp4|mkv` on `download` and
  `process` commands.
- mediaforge-cli never renames a file to `.mp4` when its actual container is not
  MP4. Processed output extensions are derived from the target container passed
  to FFmpeg, and FFmpeg failure prevents publication. Ordinary downloads
  derive their published suffix from the container FFprobe detects in the
  downloaded artifact whenever possible and keep the extractor/artifact fallback
  without inventing an extension when detection is unavailable.
- Existing files are never overwritten. Processed output names are sanitized
  and allocated a collision-free ` (1)`, ` (2)`, ... name when needed.
- Temporary output lives inside an operation-private workspace under a trusted
  private temporary root outside the destination directory as
  `.mediaforge-cli-*.{mp4|mkv}` and is published only after FFprobe verifies its
  actual container and expected stream layout. Because the private root and
  workspace are not entries in the public output directory, an attacker with
  write access to that directory cannot rename or replace the workspace to
  redirect FFmpeg's output; symlinks or replacement directories planted in the
  public output directory do not affect the FFmpeg output path. Same-filesystem
  publication remains an atomic `os.replace`; cross-filesystem publication
  stages a verified copy in the destination directory and publishes it
  atomically. On POSIX, published outputs receive normal permissions derived
  from the current umask; temporary workspace and media stay `0700`/`0600`
  until publication. Failed, invalid, timed-out, or interrupted operations
  clean up only their own temporary artifacts and preserve original sources.
  Protection from other users depends on the operating system's private
  temporary directory semantics (POSIX ownership/permission/sticky checks or
  Windows per-user temporary ACLs); processes running as the same user and
  elevated/root principals are outside the boundary.

## FFmpeg and FFprobe requirements

FFmpeg and FFprobe must be discoverable on `PATH`, or explicit executables can
be passed with `ffmpeg_executable` and `ffprobe_executable` in the library
(CLI: `--ffmpeg` and `--ffprobe`). `find_ffmpeg()` and `find_ffprobe()`
validate detection and raise `FFmpegNotFoundError` when a binary is missing or
unusable. FFmpeg is invoked with a command list (no shell) to merge separate
video and audio streams and to remux containers; FFprobe inspects downloaded
and processed outputs using structured JSON output. Optional positive finite
timeouts are enforced for both processes and are passed from processing APIs
to validation; the CLI exposes them as `--process-timeout` for `download`
and `--timeout` for `process` commands.

Downloads require FFprobe and verify each output before returning success.
FFmpeg processing requires both tools. Native HLS downloads whose MPEG-TS
segments need normalization into the selected `mp4`/`m4a` container also use
MediaForge's lossless local FFmpeg remux with explicit local protocol
whitelisting and the configured `ffmpeg`/`ffprobe` executables; the download
API's `process_timeout` and CLI `--process-timeout` apply to its FFprobe
inspection and FFmpeg correction subprocesses; if that required correction
cannot run, the operation fails closed rather than publishing an unvalidated
artifact. Ordinary extractor/actual container differences that leave a valid
artifact are published under the detected container suffix and reported in
`container_checks`. Single-file no-op processing does not invoke FFmpeg, but
it still validates the existing file with FFprobe. `--no-process` skips
optional MediaForge merging/processing but does not disable required HLS
container correction.
When a
processing progress callback is supplied, FFprobe is also used for a
best-effort duration probe before FFmpeg starts; if that probe fails or reports
no duration, processing continues and progress is shown without a percentage.

## Troubleshooting

- **`ffmpeg` or `ffprobe` not found** — install FFmpeg and confirm both binaries
  are on `PATH` (`which ffmpeg`, `which ffprobe`; PowerShell:
  `where.exe ffmpeg`, `where.exe ffprobe`), or pass
  `ffmpeg_executable`/`ffprobe_executable` to the download, processing, or
  validation API as appropriate. The CLI equivalents are `--ffmpeg` and
  `--ffprobe`. On Windows, open a new terminal after installing FFmpeg and
  quote full paths, for example `"C:\ffmpeg\bin\ffmpeg.exe"`.
- **Installation reports no compatible Python version** — mediaforge-cli requires
  Python 3.11 or newer. Check `python --version` (or `py -3.11 --version` on
  Windows) and recreate the virtual environment with a supported interpreter.
- **`pip install .` or `python -m build` cannot download build dependencies** —
  isolated builds fetch `setuptools` and `wheel` from the package index. Allow
  access to the index, or install those build dependencies first and use
  `python -m pip install --no-build-isolation .` or
  `python -m build --no-isolation`.
- **`mediaforge-cli` command not found** — activate the virtual environment
  (`source .venv/bin/activate`) or reinstall with `pip install -e ".[dev]"`.
  `python -m mediaforge_cli` provides the same CLI when the console script is not
  on `PATH`.
- **`pip install mediaforge` installs the wrong project** — mediaforge-cli's
  PyPI distribution name is `mediaforge-cli`; the Python import package is
  `mediaforge_cli` and the console command is `mediaforge-cli`. Use
  `python -m pip install mediaforge-cli`.
- **`mediaforge-cli` cannot be found on PyPI** — confirm the release has been
  published through the Trusted Publishing workflow and that you are using the
  distribution name `mediaforge-cli` (not the unrelated `mediaforge` project).
  If installation from PyPI is unavailable in your environment, install from a
  GitHub Release source archive, a built wheel or source distribution, or a
  local checkout.
- **CLI exits with code 2** — the command line was invalid or incomplete.
  `argparse` prints usage and the error to standard error; run
  `mediaforge-cli COMMAND --help` (or `mediaforge-cli process OPERATION --help`) to
  see the accepted arguments.
- **CLI exits with code 1** — an expected mediaforge-cli error occurred and was
  printed to standard error as `Error: ...`; follow the message to correct
  the URL, format selection, output path, FFmpeg/FFprobe installation, or
  media validation failure.
- **No live progress display** — live progress is shown only when standard
  error is an interactive, non-dumb terminal. Redirected or piped standard
  error, non-interactive execution, `TERM=dumb`, and `TERM=unknown` print only
  the static result summaries. Operations that finish very quickly also clear
  their transient display immediately, leaving only the summary. Run
  `mediaforge-cli download URL` in an interactive terminal to see the staged
  progress display; final results and errors are always available without it.
- **Processing progress has no percentage** — the total media duration is
  probed with FFprobe on a best-effort basis. If FFprobe cannot report a
  duration for the inputs, processing rows show the reported processed media
  time and speed without inventing a percentage. Download progress percentages
  are omitted when neither exact nor estimated totals are reported by yt-dlp.
- **Progress values are missing or unusual** — mediaforge-cli never fabricates
  sizes, speeds, ETAs, or percentages. Missing, malformed, negative,
  non-finite, or `N/A` values are ignored, and estimated download totals are
  marked with `~`. The underlying download or processing operation is not
  affected by progress rendering failures.
- **`OutputValidationError`** — the output file was missing, empty, unreadable
  as media, had an unexpected container, lacked a required audio/video stream,
  contained an unwanted stream, or failed duration, resolution, codec, or
  bitrate expectations. `MediaNotFoundError` reports missing/non-regular paths
  and `InvalidMediaFormatError` reports empty/corrupt/malformed media; both
  remain catchable as `OutputValidationError`. Inspect the exception message
  and the file with `inspect_media()`; the workflow did not publish a
  processed file or report the download as valid.
- **FFprobe execution failed** — inspect `FFmpegExecutionError.command`,
  `returncode`, and `stderr`. A nonzero probe result can indicate corrupt or
  incomplete media, and a timeout leaves no newly published output.
- **Unsupported output container** — FFmpeg processing and CLI `--container`
  options support only `mp4` and `mkv`; omit `container` in the library (or
  `--container` in the CLI) to let mediaforge-cli select a lossless target.
- **FFmpeg processing failed** — inspect `FFmpegExecutionError.command`,
  `returncode`, and `stderr`; verify the input files are valid media and supply
  a compatible explicit container if needed. No processed output is published
  on failure.
- **Unsupported URL** — not every site is supported by yt-dlp; check yt-dlp's
  supported-sites list.
- **Authentication required** — mediaforge-cli does not bypass logins or DRM.
- **Interrupted download** — re-run the command; resumable downloads are used
  where the source supports them.
- **Restricted network destination** — mediaforge-cli only accesses public HTTP(S)
  destinations. URLs using loopback, private, link-local, unique-local,
  unspecified, reserved, multicast, special-use, or IPv4-mapped/6to4/Teredo/
  NAT64 restricted addresses, `localhost`/internal hostnames, or encoded host
  representations are rejected, as are hostnames or redirects that resolve to
  non-public addresses. Use a public URL, or pass an explicit trusted proxy
  with `proxy=`/`--proxy` when direct access is not possible; explicit proxy
  mode still validates target hostnames but cannot pin proxy-side DNS.
- **Destination resolves to a CGNAT or other non-public address** — MediaForge
  validates every resolved IP address, not just the hostname. `100.64.0.0/10`
  is the RFC 6598 Shared Address Space reserved for Carrier-Grade NAT (CGNAT);
  it is not publicly routable, so connections to it are blocked even when the
  requested hostname is a well-known public site. This result does not prove
  DNS interception: possible causes include DNS resolver configuration, VPN or
  overlay-network settings, proxy configuration, ISP-level filtering or
  interception, or local hosts configuration. Check which resolver is active
  and how the hostname resolves (for example
  `dig +short www.youtube.com A`, `dig +short www.youtube.com AAAA`,
  `nslookup www.youtube.com`, or
  `socket.getaddrinfo("www.youtube.com", 443, 0, socket.SOCK_STREAM)`), review
  VPN and proxy configuration, and retry after correcting DNS or using a
  trusted resolver that returns publicly routable addresses. An explicit
  `proxy=`/`--proxy` still resolves and validates the target hostname locally,
  so proxy mode alone does not bypass a non-public DNS answer. SSRF protection
  is intentional and is not disabled or bypassed for well-known domains.
- **Blocked download protocol** — downloads that would require an unverified
  external-process downloader (RTMP/RTMPE, live HLS, WebSocket fragments, or
  HLS fallback to FFmpeg) are rejected before an external process is spawned.
  Use a native HTTP/HLS/DASH format instead.
- **Redacted credentials in errors or output** — sensitive URL userinfo,
  sensitive query/fragment parameters, explicit proxy credentials, and
  standalone credential assignments are replaced with `***` in exceptions,
  FFmpeg/FFprobe diagnostics, progress events, and CLI output while hosts,
  paths, error categories, and non-sensitive parameters remain visible.
  Redaction applies to URLs and assignments in diagnostic text, not to
  arbitrary secret-looking words without URL or credential context. Raw
  yt-dlp `progress_hook` payloads, FFprobe JSON stdout, functional
  filesystem paths, and the private `MediaMetadata._raw_source_url` field
  remain unredacted for compatibility; avoid logging them directly if they
  may contain secrets.
- **Permission or disk space errors** — ensure the output directory is writable
  and has enough free space for the selected formats' known exact sizes.
  Approximate extractor size estimates are advisory rather than preflight
  rejection thresholds.

## Project structure

```
mediaforge-cli/
├── .github/
│   └── workflows/
│       ├── ci.yml
│       └── publish.yml
├── .gitignore
├── B1_CLI_ENCODING_FIX_REPORT.md
├── B2_OUTPUT_PERMISSION_FIX_REPORT.md
├── B3_B6_EDGE_CASES_FIX_REPORT.md
├── CHANGELOG.md
├── CONTRIBUTING.md
├── D1_CONCURRENCY_FIX_REPORT.md
├── D2_SUBPROCESS_STDERR_HARDENING_REPORT.md
├── LICENSE
├── MANIFEST.in
├── README.md
├── S1_FFMPEG_TEMP_OUTPUT_SECURITY_REPORT.md
├── S2_SECURITY_AUDIT_HARDENING_REPORT.md
├── S2_SSRF_PROTECTION_REPORT.md
├── S3_CREDENTIAL_REDACTION_REPORT.md
├── SECURITY.md
├── pyproject.toml
├── requirements.txt
├── src/
│   └── mediaforge_cli/
│       ├── __init__.py
│       ├── __main__.py
│       ├── _diagnostics.py
│       ├── _fsutil.py
│       ├── _network.py
│       ├── _redact.py
│       ├── _subprocess.py
│       ├── cli/
│       │   ├── __init__.py
│       │   ├── _common.py
│       │   ├── _output.py
│       │   ├── _progress.py
│       │   ├── download.py
│       │   ├── info.py
│       │   └── process.py
│       ├── downloader.py
│       ├── errors.py
│       ├── extraction.py
│       ├── ffmpeg.py
│       ├── filenames.py
│       ├── formats.py
│       ├── progress.py
│       └── validation.py
└── tests/
    ├── __init__.py
    ├── _integration_helpers.py
    ├── test_cli.py
    ├── test_cli_encoding.py
    ├── test_cli_integration.py
    ├── test_cli_progress.py
    ├── test_credential_redaction.py
    ├── test_downloader.py
    ├── test_edge_case_hardening.py
    ├── test_end_to_end.py
    ├── test_errors.py
    ├── test_extraction.py
    ├── test_ffmpeg.py
    ├── test_ffmpeg_integration.py
    ├── test_filenames.py
    ├── test_formats.py
    ├── test_network_optional.py
    ├── test_packaging.py
    ├── test_platform_compat.py
    ├── test_progress.py
    ├── test_progress_integration.py
    ├── test_real_progress_integration.py
    ├── test_ssrf.py
    ├── test_ssrf_audit.py
    ├── test_subprocess_stderr.py
    ├── test_terminal_progress.py
    ├── test_validation.py
    └── test_validation_metadata.py
```

- `mediaforge_cli.progress` contains terminal-independent event models, parsers,
  and formatting helpers.
- `mediaforge_cli.cli._progress` contains the Rich terminal renderer used by the
  CLI command handlers.
- `pyproject.toml`, `MANIFEST.in`, `CHANGELOG.md`, and
  `.github/workflows/ci.yml` define packaging, source distribution contents,
  release notes, and cross-platform CI.
- `.gitignore` excludes virtual environments, caches, build/distribution
  artifacts, logs, temporary files, local media, and local credential files
  without hiding project source, tests, documentation, or workflow files.

## Verification and reliability

The deterministic suite includes complete-system verification in
`tests/test_end_to_end.py`. It combines real local FFmpeg/FFprobe fixtures and
the real CLI handlers and library APIs with a deterministic fake yt-dlp
transport (no network access). It verifies:

- Full `mediaforge-cli download` lifecycles for separate video/audio streams
  (including interactive progress and `--remove-sources`), muxed remuxing, and
  validation-only results that do not require FFmpeg.
- Real FFprobe verification of output existence, non-empty size, container,
  stream layout, resolution, duration tolerance, and codecs for video-only,
  audio-only, muxed, merged, and remuxed outputs.
- `--no-process` behavior, warnings, collision-safe output naming, preservation
  of pre-existing files, and removal of only newly downloaded sources.
- Multi-audio remux stream preservation and source-file integrity.
- Real FFmpeg timeout termination with and without progress callbacks,
  temporary artifact cleanup, and source preservation.
- CLI failure behavior for missing inputs, corrupt media, missing FFmpeg or
  FFprobe executables, invalid URLs, non-directory output paths, validation
  failures, and timeouts, including exit codes, concise errors, and cleanup.
- Generic direct-media formats with unreported codec metadata through
  extraction selection, download validation, progress reporting, and
  validation-only processing.

Optional live-network verification is in `tests/test_network_optional.py`. It
is skipped by default so the routine suite stays deterministic and offline.
Set `MEDIAFORGE_CLI_NETWORK_TESTS=1` to run real yt-dlp extraction, downloading,
progress callbacks, FFprobe validation, `mediaforge-cli info`, and
`mediaforge-cli download` against the public W3C Sintel trailer URL
(`https://media.w3.org/2010/05/sintel/trailer.mp4`). Override the URL with
`MEDIAFORGE_CLI_NETWORK_URL` if needed. These tests require network access,
yt-dlp network operation, FFprobe, and reachable external media; they are not
part of the routine offline suite:

```bash
MEDIAFORGE_CLI_NETWORK_TESTS=1 pytest tests/test_network_optional.py
```

Known verification limits:

- Real FFmpeg/FFprobe and CLI process verification has been exercised
  locally on macOS. The configured GitHub Actions matrix executes the full
  suite on Ubuntu, macOS, and Windows and builds/installs distributions on
  Ubuntu; Linux and Windows were not executed locally in this environment.
  Windows long-path setup and symbolic-link behavior in particular are
  handled by the CI setup and have not been reproduced locally.
- Disk-space, filesystem-permission, HTTP/network-classification, and
  progress-rendering failure cases are covered deterministically with
  simulated errors or fake subprocesses; they were not all induced on real
  hardware or real remote services.
- User interruption is verified through injected `KeyboardInterrupt` paths,
  timeout process termination, and cleanup tests rather than manual Ctrl-C
  signal delivery to an interactive terminal.
- Live optional tests depend on the availability and behavior of a third-party
  public sample URL and may need a URL override over time.
- Packaging installation tests build distributions and install runtime
  dependencies into clean virtual environments, so they require network access
  to the package index and the `.[dev,release]` tooling. They are skipped in
  the routine offline suite unless `MEDIAFORGE_CLI_PACKAGING_TESTS=1` is set.

## Publishing to PyPI

The existing PyPI project is
[mediaforge-cli](https://pypi.org/project/mediaforge-cli/) and remains the
same project for versions 1.0.1, 1.0.2, 1.0.3, 1.0.4, 1.0.5, 1.0.6, 1.0.7, and
1.0.8. Version 1.0.8 hardens validation around the download-first policy:
approximate duration drift in either direction, unknown duration, stream and
timeline differences, and extractor metadata discrepancies are diagnostic by
default; strict duration and stream-duration flags remain opt-in; actual
FFprobe container detection and provenance drive publication suffixes; WebM
compatibility checks every playable stream; explicit container requests are not
bypassed by fallback suffixes; and CLI progress stages reflect the actual
operation. Version 1.0.7 fails a fragmented download whose segment cannot be
retrieved, instead of publishing a truncated output; version 1.0.6 derives
download progress from an authoritative denominator and widens
`--quality` to every resolution `info` reports; version 1.0.5 reports a
redirected media source as unavailable media with the extractor's wording
preserved, instead of surfacing it as an authentication failure;
version 1.0.4 propagates the configured process timeout through native HLS
correction and raises the yt-dlp minimum to 2026.1.31; version 1.0.3 adds native
HLS MPEG-TS container correction; version 1.0.2 was the complete
namespace-migration release; versions 1.0.0 and 1.0.1 remain unchanged. The
GitHub repository was renamed from `MediaForge` to `mediaforge-cli`, preserving
history, issues, pull requests, Actions, Releases, tags, default branch, and
visibility.

### Trusted Publishing workflow

[`.github/workflows/publish.yml`](https://github.com/taji-mohammadmahdi/mediaforge-cli/blob/main/.github/workflows/publish.yml)
contains two jobs and runs only when a version tag matching `v*` is pushed:

- **Build job:** runs with read-only `contents: read` permissions, verifies
  that the tag is a `vMAJOR.MINOR.PATCH` tag whose version matches
  `src/mediaforge_cli/__init__.py`, that the distribution is `mediaforge-cli`,
  that the only console entry point is
  `mediaforge-cli = mediaforge_cli.cli:main`, that `src/mediaforge` no longer
  exists, and that historical tags `v1.0.0` and `v1.0.1` are rejected; builds
  the wheel and source distribution; validates metadata and the rendered README
  with `python -m twine check dist/*` using the PyPI Markdown renderer;
  inspects archive contents and metadata, rejecting the legacy `mediaforge/`
  namespace and legacy entry point; installs the wheel into a clean virtual
  environment and verifies `pip check`, `import mediaforge_cli`, the absence
  of the legacy `mediaforge` import namespace and executable, and
  `mediaforge-cli --version`/`--help`; then uploads the two distributions as
  a workflow artifact.
- **Publish job:** depends on the build job, runs in the GitHub Environment
  `pypi` with required approval, receives only `id-token: write`, downloads
  the verified artifact, re-verifies the exact `mediaforge_cli-*` filenames,
  and publishes with `pypa/gh-action-pypi-publish@release/v1`. It uses GitHub
  Actions OIDC Trusted Publishing and no long-lived PyPI API token or
  repository secret.

The workflow uses `pypa/gh-action-pypi-publish@release/v1` with PyPI's
default attestation generation and `print-hash: true`. It never publishes on
branch pushes or pull requests, and the historical-tag guard prevents the
existing v1.0.0 and v1.0.1 releases from being republished.

### PyPI Trusted Publisher configuration

The PyPI project already exists. Its Trusted Publisher must match the renamed
GitHub repository:

| Field | Value |
| --- | --- |
| PyPI Project Name | `mediaforge-cli` |
| Owner | `taji-mohammadmahdi` |
| Repository name | `mediaforge-cli` |
| Workflow name | `publish.yml` |
| Environment name | `pypi` |

Update the existing Trusted Publisher's repository field from `MediaForge` to
`mediaforge-cli` in the PyPI project's publishing settings before publishing
v1.0.2. The GitHub Environment `pypi` is configured with a required reviewer
for manual deployment approval and a tag deployment policy restricted to `v*`
tags. Verify or change that environment in the repository's
**Settings → Environments → pypi** page.

### Publication procedure

1. Confirm the `main` commit is green in the routine CI workflow.
2. Confirm the PyPI Trusted Publisher uses repository `mediaforge-cli`,
   workflow `publish.yml`, and environment `pypi`.
3. Create an annotated `v1.0.8` tag on the verified commit and push only that
   tag (do not modify `v1.0.0`, `v1.0.1`, `v1.0.2`, `v1.0.3`, `v1.0.4`, `v1.0.5`,
   `v1.0.6`, or `v1.0.7`).
4. The `publish.yml` workflow builds and verifies the distributions; approve
   the `pypi` environment deployment when prompted.
5. Verify the PyPI project page and run
   `python -m pip install mediaforge-cli==1.0.8` in a clean virtual
   environment, then verify `mediaforge-cli --version`, `mediaforge-cli --help`,
   and `import mediaforge_cli`.
6. Confirm the existing `v1.0.0`, `v1.0.1`, `v1.0.2`, `v1.0.3`, `v1.0.4`,
   `v1.0.5`, `v1.0.6`, and `v1.0.7` tags and GitHub Releases are unchanged.

## Release preparation

mediaforge-cli v1.0.8 follows the download-first hardening roadmap: metadata
duration and extractor discrepancies are diagnostic by default while genuine
integrity failures remain fatal; strict duration and stream-duration checks are
opt-in; actual FFprobe container detection and provenance govern publication
suffixes; WebM compatibility covers every relevant playable stream; explicit
container requests are not bypassed by fallback suffixes; and CLI progress
stages match the operation actually performed. mediaforge-cli v1.0.7 fails a
fragmented (HLS/DASH) download whose segment cannot be retrieved, instead of
letting yt-dlp skip the segment and publish a truncated output as a completed
one; complete downloads are unaffected.
mediaforge-cli v1.0.6 reports download progress from an authoritative
denominator (exact totals or exact fragment counters) so a revised byte estimate
cannot move completion backwards, and accepts any resolution `info` displays as
a `--quality` value. mediaforge-cli v1.0.5 keeps the extractor's own wording
while classifying a redirected source as unavailable media, so removals and
login walls are no longer reported as authentication failures. mediaforge-cli v1.0.4 propagates the
process timeout through native HLS container correction and raises the minimum
tested yt-dlp dependency to 2026.1.31, following the v1.0.3 HLS correction
release and the complete namespace-migration release v1.0.2. Version 1.0.0 was
the first stable release, and version 1.0.1 was the first PyPI release under the
distribution name `mediaforge-cli`; historical releases and their tags remain
unchanged.
Publishing is performed by the tag-triggered Trusted Publishing workflow.
See [Publishing to PyPI](https://github.com/taji-mohammadmahdi/mediaforge-cli/blob/main/README.md#publishing-to-pypi).

Release checklist:

1. Confirm the MIT License and its package metadata are included in the
   release distributions, and verify the repository's license visibility.
2. Update the single-source version in `src/mediaforge_cli/__init__.py` (the build
   backend reads it dynamically), finalize the corresponding `CHANGELOG.md`
   entry, and keep `requirements.txt` in sync with the runtime dependencies in
   `pyproject.toml`.
3. Run the full deterministic test suite, the packaging installation tests,
   Ruff, compile checks, and dependency checks:
   ```bash
   pytest -q
   MEDIAFORGE_CLI_PACKAGING_TESTS=1 pytest -q tests/test_packaging.py
   MEDIAFORGE_CLI_NETWORK_TESTS=1 pytest -q tests/test_network_optional.py
   python -m ruff check .
   python -m compileall -q src tests
   python -m pip check
   ```
4. Build distributions and validate metadata:
   ```bash
   pip install -e ".[dev,release]"
   python -m build
   python -m twine check dist/*
   ```
5. Verify the built wheel and source distribution in clean virtual environments
   (the packaging tests do this automatically), inspect `dist/` contents, and
   confirm no local environments, caches, media, secrets, or build artifacts
   are staged for release.
6. Confirm the GitHub Actions run for the release commit is green on every
   matrix job and the build job.
7. Only after local checks and that green run, create an annotated version tag
   on the exact verified commit. For a GitHub Release, publish it manually;
   for PyPI, push the tag to trigger `publish.yml`, approve the `pypi`
   environment deployment, and verify the PyPI project page. Do not reuse the
   historical `v1.0.0` or `v1.0.1` tags for a new publication.

The v1.0.0, v1.0.1, v1.0.2, v1.0.3, v1.0.4, v1.0.5, v1.0.6, v1.0.7, and v1.0.8 releases use the stable
`Development Status :: 5 - Production/Stable` classifier. Routine CI does not
publish packages, create tags, or create GitHub Releases.

## Development

See [CONTRIBUTING.md](https://github.com/taji-mohammadmahdi/mediaforge-cli/blob/main/CONTRIBUTING.md)
for development and pull-request guidance and
[SECURITY.md](https://github.com/taji-mohammadmahdi/mediaforge-cli/blob/main/SECURITY.md)
for security reporting expectations.

```bash
source .venv/bin/activate
python -m pip install -e ".[dev]"
python -m ruff check .
pytest
```

Release tooling for building and metadata validation:

```bash
python -m pip install -e ".[dev,release]"
python -m build
python -m twine check dist/*
```

The test suite includes deterministic mocked CLI, download, FFmpeg, and
FFprobe tests plus real local-media integration tests that generate fixtures
with FFmpeg and verify results with FFprobe. CLI unit tests cover `info`,
`download`, and `process` behavior with mocked library boundaries;
interactive CLI progress tests verify callbacks, stage transitions, per-format
download rows, processing rows, failures, interruptions, and terminal
capability gating; CLI integration tests exercise `download` through a fake
yt-dlp transport with real FFprobe validation and real FFmpeg merging, and
`process merge`/`remux` against generated media fixtures. Progress tests cover
yt-dlp progress parsing, FFmpeg `-progress` parsing, unknown/malformed values,
callback isolation, subprocess timeout and cleanup, and real FFmpeg progress
callbacks through the library and CLI handlers. The deterministic end-to-end
suite adds real local-media CLI/library lifecycles, failure/cleanup paths,
collision handling, stream preservation, and timeout verification with a
deterministic fake yt-dlp transport. Platform compatibility tests cover
simulated Windows error-code mapping (disk full/quota and access/sharing/lock
errors), real FFmpeg/FFprobe discovery from `PATH` and explicit paths
(including paths with spaces and Unicode), and real local processing with
paths containing spaces and Unicode. Packaging tests verify `pyproject.toml`,
distribution versus import/CLI naming, dependency declarations, entry-point
and version consistency, `.gitignore` hygiene, CI and Trusted Publishing
workflow structure, README rendering-safe links, distribution builds/contents,
clean-environment wheel/sdist installation, and installed CLI execution.
These routine tests do not require external websites or network access;
real-media integration tests skip cleanly when FFmpeg, FFprobe, or
required encoders are unavailable. Optional live-network tests are skipped
unless `MEDIAFORGE_CLI_NETWORK_TESTS=1` is set, and packaging installation tests
are skipped unless `MEDIAFORGE_CLI_PACKAGING_TESTS=1` is set and the build/twine
tooling is available.

## License

mediaforge-cli is licensed under the
[MIT License](https://github.com/taji-mohammadmahdi/mediaforge-cli/blob/main/LICENSE).
See [LICENSE](https://github.com/taji-mohammadmahdi/mediaforge-cli/blob/main/LICENSE)
for the full license text.
