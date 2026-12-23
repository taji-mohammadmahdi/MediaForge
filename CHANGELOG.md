# Changelog

All notable changes to mediaforge-cli are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [1.0.8] - 2026-12-24

### Fixed

- **Download-first validation keeps usable media discoverable and publishable.**
  Approximate duration drift in either direction, unknown duration, audio/video
  stream-duration differences, container/stream timeline discrepancies,
  extractor-derived resolution/codec/stream-presence/container differences, and
  approximate filesize estimates are diagnostic by default instead of fatal
  metadata expectations. Strict duration and stream-duration validation remain
  opt-in through `--strict-duration-drift` and `--strict-stream-durations`, while
  corruption, incomplete fragments, missing structurally required streams,
  failed FFmpeg operations, and incomplete publication remain fatal.
- **CLI processing progress stages now reflect the actual operation.**
  `download` no longer guesses a validation-only path from the filename suffix:
  merge and remux operations report the processing stage, while confirmed
  matching containers and fallback/unknown artifacts whose inspected actual
  container satisfies an explicit target report validation. Stage updates
  render immediately so the correct stage is visible before processing progress
  replaces it, and `ProcessedMedia.container` documentation now matches
  confirmed/inspected/legacy no-op reporting.
- **WebM compatibility now checks every relevant playable stream.** The
  published suffix decision previously inspected only the primary video/audio
  codec, so a Matroska artifact with primary VP9/Opus streams plus a secondary
  H.264 video or AAC audio stream could be mislabeled `.webm`. Every relevant
  playable video and audio stream must now use a WebM-compatible codec;
  attached artwork, subtitle/data tracks, and other non-playable streams are
  ignored, and incomplete or unknown stream codec information is treated
  conservatively as not WebM-compatible. Actual FFprobe container detection
  remains authoritative.
- **Explicit container requests are no longer bypassed by fallback suffixes.**
  No-op processing previously compared an explicit target container against a
  filename suffix that could be fallback-derived. With `FALLBACK` or `UNKNOWN`
  provenance, the artifact is now inspected before deciding a request is
  already satisfied: a confirmed matching container remains a no-op without
  FFmpeg, while a differing or unverifiable actual container is remuxed to the
  requested target and reported truthfully. Confirmed actual containers are
  used for matching and reporting, legacy unspecified provenance retains
  suffix-based strict validation, and ordinary no-target downloads remain
  no-op.
- **Downloaded-file container identifiers are normalized safely.**
  `DownloadedFile` now rejects empty, whitespace-only, dot-only, path-like,
  and otherwise invalid container identifiers instead of normalizing values
  such as `"."` to an empty string while retaining `CONFIRMED` provenance.
  Valid identifiers and extension-like values such as `.mp4` / `MP4` preserve
  their existing normalization.
- `MediaFormat` selection compatibility for explicitly reported unrecognized
  codec strings is documented and pinned: the format remains classified
  `UNKNOWN` while staying permissively selectable, with actual FFprobe
  validation and merge/remux structural checks remaining authoritative.
- **Muxed yt-dlp formats with `audio_ext="none"` are classified correctly.**
  yt-dlp sets `audio_ext="none"` for every format whose video codec is not
  `"none"`, including ordinary muxed video+audio formats. MediaForge now
  treats normalized extension fields as corroboration rather than overriding
  positive codec observations: `acodec="mp4a.40.2"` with
  `audio_ext="none"` remains confirmed audio presence, so a real muxed
  H.264+AAC format is `MUXED`. Recognized codec aliases are shared between
  classification and validation; missing, empty, unrecognized, or
  contradictory codec metadata remains `UNKNOWN` rather than being guessed.
  A video codec with a missing audio codec and `audio_ext="none"` is no
  longer automatically treated as video-only, and HLS alternate-audio
  classification remains preserved.
- **Specialized output suffixes now require matching actual container and
  stream layout.** Actual FFprobe container detection is authoritative for
  ordinary downloads. Audio-only MP4-family media may retain `.m4a`, while
  MP4-family media containing video is published as `.mp4`; Matroska media
  retains `.webm` only with a WebM-compatible video/audio codec layout,
  otherwise it is published as `.mkv`. Unknown or unrecognized actual
  containers retain a conservative extractor/artifact fallback without
  inventing an extension and are recorded with explicit fallback provenance.
- **No-op processing no longer turns fallback suffixes into fatal container
  requirements.** `DownloadedFile` now records `container` and
  `container_provenance` (`CONFIRMED`, `FALLBACK`, or `UNKNOWN`). No-op
  validation uses the confirmed FFprobe container when available and omits a
  fatal expected container for fallback/unknown provenance, while explicit
  `expected_container`, structural validation, corruption detection, and
  legacy unspecified results keep their strict behavior.
- **HLS alternate-audio renditions are classified and selected correctly.**
  Shaka HLS `#EXT-X-MEDIA:TYPE=AUDIO` renditions such as
  `default-audio-group-stream_5` have `vcodec="none"` and a missing `acodec`,
  but yt-dlp normalizes them with `audio_ext="mp4"`, `video_ext="none"`, and
  `resolution="audio only"`. MediaForge previously derived presence only from
  codec values, so it rejected the rendition as having no recognized stream
  and failed `video+audio` selection. `MediaFormat` now preserves normalized
  stream-layout metadata and exposes provenance-aware `video_presence`/
  `audio_presence` plus `StreamLayout` (`VIDEO_ONLY`, `AUDIO_ONLY`, `MUXED`,
  and `UNKNOWN`). Reliable HLS alternate-audio evidence makes the rendition
  audio-only and usable as the audio component of a merge selection; format
  IDs or naming alone never establish audio presence, missing codecs or
  `vcodec="none"` alone do not prove audio, and generic direct formats remain
  `UNKNOWN`. Explicit stream, muxed, video-only, and audio-only cases keep
  their prior behavior, and merge selection still rejects muxed video plus
  separate audio, two audio formats, two video formats, and unknown formats
  without confirmed video/audio evidence. Extractor stream-presence
  diagnostics now also use normalized HLS audio evidence.
- **Extractor container metadata no longer rejects valid downloads or
  mislabels their published suffix.** Ordinary `download_media` previously
  passed extractor `format.ext` to `validate_media` as a fatal expected
  container and derived the destination suffix from the same metadata, so a
  valid artifact could fail or be named `.mp4` even when FFprobe detected
  Matroska. Extractor `format.ext` is now metadata rather than proof:
  downloaded artifacts are inspected with FFprobe, mandatory structural
  validation still runs before publication, and a recognized actual container
  determines the safe published suffix whenever possible (preserving
  compatible family-specific extensions such as `.m4a` and `.webm`).
  Extractor/actual disagreements are recorded as diagnostic
  `ContainerCheck` values in `DownloadResult.container_checks`; undetectable
  containers or unavailable mappings produce `UNVERIFIABLE` diagnostics and
  conservative fallback without inventing an extension. Corrected suffixes
  remain collision-safe and atomically published inside the operation
  workspace, and no-op `process_download` stays consistent with the corrected
  suffix. Explicit `validate_media(expected_container=…)`, merge/remux, and
  source-measured remux container/layout checks remain strict and fatal.
- **Duration validation no longer rejects complete media because a website's
  item-level duration understates the rendition it serves.** A reported
  download failed with `Output media duration mismatch … expected 569 seconds
  … FFprobe reported 572.326 seconds`. The file was complete and decodable:
  all eight renditions of the asset agree at ~572.2 s, the HLS playlist's 32
  `EXTINF` values sum to 572.214 s, and the downloaded file has a gap-free
  17,149-frame timeline. MediaForge compared that container duration against
  the site's integer `video_duration` field using a symmetric one-second rule,
  so a 0.58% metadata difference failed the download at every quality.
  MediaForge now follows a download-first policy: an approximate duration
  reference never fails a usable download by default in either direction.
  Differences within tolerance are matches, larger differences are accepted
  and recorded as `DurationOutcome.ACCEPTED_METADATA_DRIFT`, and an absolute
  difference above the configurable `duration_drift_limit` (30 seconds by
  default) is accepted with a prominent
  `DurationOutcome.SUSPICIOUS_METADATA_DRIFT` warning. Both shorter and
  longer media are classified by absolute magnitude. `strict_duration_drift`
  (CLI `--strict-duration-drift`) opts into symmetric failure for approximate
  differences beyond the effective duration tolerance and also rejects a
  duration that cannot be verified. Exact references keep their documented
  symmetric semantics independently of that flag.
- **Extractor-derived resolution and codec metadata no longer causes
  default-fatal false positives.** A live HLS rendition advertised as
  427x240 actually decoded at 426x240 (and 480p advertised 853x480 decoded
  at 852x480); the complete, decodable file was previously rejected by the
  exact extractor-derived width check. Extractor metadata (selected format
  width/height/codec names and extracted source metadata dimensions) is now
  compared diagnostically and recorded in `ValidatedMedia.resolution_check`/
  `codec_checks`, `DownloadResult.resolution_checks`/`codec_checks`, and
  `ProcessedMedia.resolution_check`/`codec_checks`; differences or
  unavailable evidence never fail a usable output by default. Each check
  records its provenance (`MetadataSource.FORMAT`, `WEBPAGE`, or `UNKNOWN`),
  and the CLI renders processed/download diagnostics without repeating
  identical checks. Explicit `validate_media` resolution/codec expectations
  and source-measured remux checks remain exact and fatal on mismatch.
  Codec comparison now centralizes aliases including `vp09`/`vp9`,
  `vp08`/`vp8`, `vc-1`/`vc1`, and `ac-3`/`ac3` (including profile-bearing
  strings such as `vp09.00.31.08`); genuinely different codecs still differ.
  Unknown or unverifiable extractor codec evidence is reported as
  `MetadataOutcome.UNVERIFIABLE` rather than an integrity failure.
- **Extractor-derived stream-presence metadata no longer rejects usable
  downloads.** `download_media` and validation-only `process_download`
  converted selected-format `vcodec`/`acodec` into fatal
  `expect_video`/`expect_audio` requirements, so a muxed format description
  with an actual video-only or audio-only output failed despite complete,
  decodable media. Extractor codec metadata is now a diagnostic observation:
  recognized codec names indicate expected presence, `"none"` records expected
  absence, missing codec metadata records no presence requirement, and
  `"unknown"` or unrecognized values are uncertain rather than proof a stream
  exists. `StreamPresenceCheck` records `expected_present`, actual presence
  from FFprobe, provenance, and `MATCH`/`DIFFERENT`/`UNVERIFIABLE` in
  `ValidatedMedia.stream_presence_checks`,
  `DownloadResult.stream_presence_checks`, and
  `ProcessedMedia.stream_presence_checks`; the CLI renders meaningful download
  and processed/no-op diagnostics while suppressing identical duplicates.
  Explicit `validate_media(expect_video=…, expect_audio=…)`, merged outputs
  requiring both video and audio, source-measured remux stream layout/presence,
  no-playable-stream rejection, and exact duration/resolution/codec checks
  remain fatal and unchanged.
- **Error wording and disk-space preflight corrected.** Unexpected-stream
  errors now say `Output media contains an unexpected video/audio stream`
  instead of the malformed `Output media is contains …`. Disk-space preflight
  now enforces only known exact `filesize` totals; extractor
  `filesize_approx` estimates are advisory instead of hard rejection
  thresholds, while filesystem out-of-space errors during transfer remain
  `DiskSpaceError`. `dvh1` and `dvhe` are intentionally not mapped to `hevc`
  because FFprobe `codec_name` does not expose the Dolby Vision distinction;
  extractor-derived comparisons remain `UNVERIFIABLE` diagnostics, and an
  explicit `dvh1`/`dvhe` codec expectation remains exact.
- **Strict-mode and diagnostic consistency corrected across validation,
  processing, and the CLI.** A validation-only `process_download` now reuses
  the duration reference selected during `download_media` (or reconstructs
  the same reference from the download result for legacy callers) instead of
  hardcoding webpage metadata, so a format-duration reference is no longer
  replaced by a divergent item-level duration and a format-duration-only
  check is no longer lost. `DownloadResult` preserves the selected
  references in `duration_references`. The `download` and `process` commands
  now render the diagnostics stored on `ProcessedMedia` (`duration_check`,
  `stream_check`, and `container_timeline_check`) without repeating checks
  identical to diagnostics already reported for downloaded files.
  Unknown-duration notes call a reference “approximate” only when its
  exactness is actually approximate, and `--strict-duration-drift` help and
  documentation state that strict mode also rejects a duration that cannot
  be verified. For Matroska/WebM outputs that contain both video and audio
  but report no per-stream durations, validation now records an explicit
  `StreamDurationOutcome.UNVERIFIABLE` diagnostic and publishes by default;
  `strict_stream_durations=True` rejects that case with an explicit
  unverifiable-check error instead of silently treating it as a match.
- **Duration provenance is no longer inferred from the field name.**
  yt-dlp does not define a standard per-format duration and the extractors
  that populate it commonly copy webpage or API metadata, so
  `MediaFormat.duration` is treated as an approximate `format` reference
  instead of an exact one. `expected_metadata` likewise preserves
  provenance: validation metadata stays exact, extracted source metadata is an
  approximate webpage reference, and other compatible objects with unknown
  provenance are approximate. Explicit `duration_reference` remains the
  authoritative way to state exact provenance, and bare `expected_duration`
  keeps its existing exact `caller` contract.
- **Unknown duration is accepted as an unverifiable diagnostic by default.**
  A valid, readable file whose duration FFprobe cannot report no longer fails
  by default; `strict_duration_drift=True` rejects it with
  `MediaCompletenessError`, which remains distinct from
  `InvalidMediaFormatError`.
- **Audio/video duration disagreement no longer rejects legitimate media.**
  The primary video duration is compared with the longest audio track (so a
  short leading commentary track does not stand in for the main audio), all
  reported audio track durations are recorded, and the result is a structured
  `StreamDurationCheck` diagnostic. A legitimate audio tail, a
  commentary-first multi-track file, and an intentionally merged output no
  longer fail by default; `strict_stream_durations=True` restores failure for
  validation-only, merged, and remuxed outputs. When both streams exist but
  FFprobe reports no per-stream durations (for example Matroska/WebM
  outputs), the check is `StreamDurationOutcome.UNVERIFIABLE`: it publishes
  with a diagnostic by default and fails only in strict stream mode.
  `ProcessedMedia` exposes stream and timeline diagnostics for inspectable
  processing results, and the CLI renders them for processed outputs.
- **Container/stream timeline discrepancies are diagnostic by default.**
  `ContainerTimelineCheck` records container duration, playable stream
  timeline span, signed difference, tolerance, and outcome in
  `ValidatedMedia.container_timeline_check` and
  `DownloadResult.container_timeline_checks`. A duration-representation
  discrepancy no longer fails usable media without independent evidence.
  `MediaStream` captures `start_time` and `frame_rate`, so legitimate
  container offsets are reconciled rather than treated as errors.

### Added

- `mediaforge_cli.duration` with `DurationReference`, `DurationCheck`,
  `DurationSource`, `DurationExactness`, `DurationOutcome`,
  `ContainerTimelineCheck`, `ContainerTimelineOutcome`,
  `StreamDurationCheck`, `StreamDurationOutcome`,
  `DEFAULT_METADATA_DRIFT_LIMIT`, and `compare_durations`.
- `MediaCompletenessError`, `validate_media(duration_reference=…,
  duration_drift_limit=…, strict_duration_drift=…,
  stream_duration_tolerance=…, strict_stream_durations=…)`,
  `ValidatedMedia.duration_check`, `ValidatedMedia.stream_check`,
  `ValidatedMedia.container_timeline_check`, `DownloadResult.duration_checks`,
  `DownloadResult.stream_checks`,
  `DownloadResult.container_timeline_checks`,
  `DownloadResult.duration_references`,
  `DownloadResult.resolution_checks`, `DownloadResult.codec_checks`,
  `ProcessedMedia.duration_check`, `ProcessedMedia.stream_check`,
  `ProcessedMedia.container_timeline_check`,
  `ProcessedMedia.resolution_check`, `ProcessedMedia.codec_checks`,
  `StreamPresenceCheck`, `ValidatedMedia.stream_presence_checks`,
  `DownloadResult.stream_presence_checks`,
  `ProcessedMedia.stream_presence_checks`,
  `ContainerCheck`, `DownloadResult.container_checks`,
  `ContainerProvenance`, `DownloadedFile.container`,
  `DownloadedFile.container_provenance`,
  `StreamLayout`, `StreamPresence`
  (`MediaFormat.video_presence`, `MediaFormat.audio_presence`,
  `MediaFormat.stream_layout`, and `MediaFormat.has_playable_stream`),
  `StreamDurationCheck.audio_durations`, `MetadataExpectations`,
  `MetadataSource`, `MetadataOutcome`, `ResolutionCheck`, `CodecCheck`,
  `MediaFormat.duration`, and normalized `MediaFormat.video_ext`,
  `audio_ext`, and `resolution` metadata.
- `download_media` and `process_download` accept `duration_drift_limit` and
  `strict_duration_drift`; `download_media`, `process_download`,
  `merge_video_audio`, and `remux_media` accept `stream_duration_tolerance`
  and `strict_stream_durations`. The CLI exposes
  `download --duration-drift-limit`, `--strict-duration-drift`,
  `--stream-duration-tolerance`, `--strict-stream-durations`, and the stream
  options on `process merge` and `process remux`.

### Testing

- Added real-media CLI progress-stage coverage for fallback remux, confirmed
  matching no-op, and fallback/unknown inspected matching no-op; legacy
  `container_provenance=None` misleading-suffix validation failure;
  unverifiable actual-container failure cleanup; and an FFmpeg-generated
  multi-stream WebM fixture confirming `.mkv` publication for incompatible
  VP9/Opus plus H.264/AAC layouts.
- Added realistic `MediaFormat.from_ytdlp` coverage for muxed H.264+AAC
  formats with `audio_ext="none"`, missing audio codecs, explicit
  video-only/audio-only and HLS alternate-audio metadata, missing/empty/
  unrecognized codec values, contradictory codec/extension metadata,
  selection behavior, and CLI `video+audio` display. Added real and
  deterministic suffix-resolution coverage for MP4 video with extractor
  `m4a`, audio-only MP4 retaining `.m4a`, non-WebM Matroska with extractor
  `webm`, WebM-compatible layout retaining `.webm`, extractor/actual
  mismatch directions, unknown/missing container fallback, corrected-suffix
  collision handling, atomic publication failure cleanup, and HLS audio-only
  output. Added no-op provenance coverage for confirmed actual containers,
  fallback/unknown suffix cases, a real valid Matroska file with a mismatching
  `.mp4` fallback suffix, explicit validation mismatch preservation, and
  legacy results. Corrected the optional live progress test to expect the
  documented `Downloaded` completion row instead of post-processing
  `Completed` for a no-op single-file download.
- Added provenance-aware stream classification coverage for
  HLS alternate-audio renditions with missing codecs and normalized audio
  metadata, explicit audio codecs, video-only HLS renditions, ordinary
  audio-only and muxed formats, generic formats whose extensions are
  yt-dlp heuristics, audio-group-looking IDs without reliable evidence,
  invalid two-part selections, valid video plus alternate-audio selection,
  unrelated unknown formats, and merge-input structural validation. Added
  container-metadata drift coverage for extractor `webm` with actual MP4,
  extractor `mp4` with actual Matroska, matching containers, undetectable
  containers with safe extension fallback and no invented suffix,
  `UNVERIFIABLE` versus `DIFFERENT` diagnostics, malformed-output
  non-publication, corrected-suffix collision handling, no-op processing
  consistency, workspace isolation/cleanup, and CLI container-note rendering.
  Existing explicit `validate_media(expected_container=…)`, merge/remux, and
  source-measured structural tests remain enforced.
- Added disclosure coverage for default non-fatal shortfalls and surpluses,
  strict duration-drift behavior in both directions, extreme shortfall
  warnings, configurable drift limits, format-duration provenance,
  `expected_metadata` provenance, unknown-duration acceptance and strict
  rejection, container timeline diagnostics, longest and all audio-track
  durations, audio-tail acceptance, unequal-length merge inputs and opt-in
  strict merge rejection, stream-duration diagnostics, CLI drift warnings,
  CLI shortfall/unknown/timeline notes, and CLI option help. Regression
  coverage also verifies no-op reference preservation for format-duration
  metadata (including missing webpage duration), processed-output
  diagnostics in `download` and `process` with duplicate suppression,
  exact-versus-approximate unknown-duration wording, unverifiable Matroska/
  WebM stream checks in default and strict modes, strict HLS download
  non-publication, and strict help text. Added deterministic coverage for
  extractor resolution expectations (427x240 vs 426x240, 853x480 vs
  852x480, matching dimensions, explicit mismatches, and source-measured
  remux mismatches), codec aliases (vp09/vp9, vp08/vp8, vc-1/vc1,
  profile-bearing strings, and ac-3/ac3), unverifiable extractor codec
  evidence, diagnostic provenance and CLI rendering/deduplication, and
  structural integrity failures remaining fatal. Added matrix coverage for
  muxed/video-only/audio-only extractor stream-presence differences,
  literal `none` expected absence, unknown/unrecognized codec uncertainty,
  missing codec metadata, explicit stream failure, merge/remux/no-playable
  structural failures, corrected error wording, Dolby Vision `dvh1`/`dvhe`
  non-mapping, and exact-only disk-space preflight with advisory
  approximate sizes.
- Hardened `test_hls_fixup_timeout_terminates_ffmpeg_and_cleans_up`: it
  captures the real spawned process id through `Popen` instead of relying on
  the child to write a pid file within the timeout window, verifies the process
  is gone after the timeout, and no longer asserts a fragile wall-clock
  ceiling.
- Hardened the ffmpeg/ffprobe timeout-with-large-stderr tests: the test's
  `Popen` wrapper waits for the fake child's ready marker before the
  production timeout begins, captures the real spawned pid, and verifies a
  lower elapsed bound plus process termination without changing production
  timeouts or cleanup behavior.

## [1.0.7] - 2026-12-22

### Fixed

- **A failed fragmented (HLS/DASH) segment now fails the download instead of
  producing an output that looks complete.** `_build_download_options` did not
  set `skip_unavailable_fragments`, so yt-dlp's own default applied: a segment
  that could not be fetched after its retries was skipped, and the download was
  still reported as finished. Because MediaForge also left `fragment_retries`
  unset, the library default of zero retries meant a single transient segment
  failure was enough. Two user-visible outcomes followed, and both are covered
  by regression tests:
  - when the failed segment had already written data, yt-dlp left
    `<output>.part-Frag<N>.part` beside the truncated file and the operation
    failed at the end with `Download left partial-download files for: …`,
    which named a temporary path and said nothing about the lost segment;
  - when the failed segment produced no data at all (for example an HTTP 404
    for one segment), nothing was left behind, so the incomplete file passed
    verification and was published as a successful download.
  MediaForge now passes `skip_unavailable_fragments=False`, so yt-dlp raises
  for the unreachable segment and the operation fails before anything is
  published: no truncated output, no leftover fragment temporary file, and the
  reported error is the actual transfer failure. Complete downloads are
  unaffected, including the existing container correction for native HLS
  MPEG-TS output.
- The failure was investigated rather than guessed: the reported command ran a
  virtual environment that has `mediaforge-cli` 1.0.6 installed, and that
  installed package is byte-identical to this repository, so a checkout
  mismatch is ruled out. A local fixture serving a four-segment playlist with
  one failing segment reproduced both outcomes above with real yt-dlp, and
  confirmed that the option change makes yt-dlp raise instead.

### Changed

- Estimated progress for a fragmented download could reach the end of the bar
  even though a segment had been skipped, because yt-dlp accounted for the
  skipped segment as progressed. Progress reporting itself is unchanged, but
  the skipped segment no longer exists to be counted: the transfer now stops
  at the segment that failed.

### Testing

- Added `tests/test_fragment_integrity.py`, which serves a synthetic
  four-segment HLS playlist over loopback and downloads it with real yt-dlp,
  FFmpeg, and FFprobe. It covers a segment whose body is cut short
  (`truncated`) and a segment that returns 404 (`missing`): both must fail
  with a domain error, name no temporary workspace path, and leave the output
  directory empty. A third case checks that a complete fragmented download
  still publishes one validated MP4 with no leftovers. Both failure cases were
  run against the previous behaviour: the 404 case returned a successful
  result holding a truncated file, and the truncated-body case failed with
  `Download left partial-download files for: …` — the reported message.
- Added a downloader unit test for the exact artifact from the report,
  `<name>.part-Frag3.part`, asserting that it is still recognized as a partial
  download and cleaned up.
- The existing safe-options test now asserts `skip_unavailable_fragments` is
  disabled.

## [1.0.6] - 2026-12-21

### Fixed

- **Progress percentages no longer move backwards while a segmented download
  runs.** yt-dlp recomputes `total_bytes_estimate` after every fragment as a
  running mean of fragment sizes, so the reported total for an HLS or DASH
  transfer legitimately swings in both directions until it converges on the
  real size; on a 10.4 MiB fixture with uneven segments it moved between
  1.6 MiB and 19.7 MiB. MediaForge used that estimate as the denominator of a
  precise-looking percentage, so the displayed progress fell repeatedly (down
  to 4.2% after reaching 16.7% on the fixture, and 95.4% → 91.2% later in the
  run) even though the transfer never stopped advancing. `DownloadProgress` now
  reports `progress_basis` and derives progress from an authoritative
  denominator — an exact total size, or the exact completed/total fragment
  count — and a fragment-based `fragment_eta`. An estimate on its own no longer
  produces a percentage or a filled bar; it is still shown as a `~`-marked size.
- **Download completion is no longer presented as operation completion.** A
  finished download row reports the transferred amount (`16.1 MiB transferred`)
  instead of `Completed`, because merging, remuxing and validation may still
  follow; `Completed` remains the post-processing rows' state.
- **`info` and `download --quality` now agree about available resolutions.**
  `parse_quality` accepted only the five documented presets, so a source that
  reported 240p rows was displayed by `info` while
  `download --quality 240p` rejected the value as unsupported. `parse_quality`
  now also accepts any `<height>p` value and returns a `QualityLimit`, applying
  the same maximum-height constraint as a preset. Every resolution `info`
  displays can be requested; unknown values such as `hd` are still rejected,
  and the presets keep their existing identity and behaviour.

### Changed

- `parse_quality` returns `Quality` for the documented presets (unchanged) and
  `QualityLimit` for an explicit height. Both expose `value` and `max_height`,
  so existing callers that read those attributes keep working; code that
  compares the result with `is Quality.<PRESET>` continues to hold for preset
  input.
- `Quality` remains the enum of documented presets; `QualityLimit`,
  `QualityRequest`, and `supported_qualities_text` are added to the module's
  public API. `ProgressBasis` is added to `mediaforge_cli.progress`.
- `DownloadProgress.fraction` keeps its byte-based meaning and documented
  estimate fallback; consumers that must not present an estimate as precise
  progress should consult `progress_basis` and `fragment_fraction`.
- The `--quality` help text now documents the general `<height>p` form.
- The terminal renderer reports a finished download as
  `<size> transferred` / `Transfer complete` instead of `Completed (size)`, and
  omits a percentage and bar when only an estimated byte total exists.

### Testing

- Added regression coverage for the progress semantics: basis selection
  (`exact-bytes`, `fragments`, `estimated-bytes`, `unknown`), fragment
  fractions and fragment ETAs, and a replay of the real fragment sequence that
  asserts the authoritative fraction never decreases while the byte ratio does.
- Added renderer coverage that the drawn bar never moves backwards across a
  revised estimate, that an estimate-only download renders no percentage or bar,
  that fragment ETAs are consistent with the fragment percentage, and that a
  finished download row does not claim operation completion.
- Added format tests that every resolution advertised by `info` is accepted by
  `--quality` and selects the expected stream, for generic quality-labelled
  rows, HLS variants, unknown metadata, explicit format IDs, and unavailable
  heights.
- Verified both fixes against a live download (`--quality 240p` selects the
  240p HLS stream, 16.1 MiB validated output) and against recorded yt-dlp
  fragment events replayed through the renderer.

### Compatibility notes

- CLI arguments, exit codes, and output fields are unchanged otherwise; the
  quality vocabulary is widened, not restricted.
- The visible progress text changed for estimated-only totals and for finished
  download rows. Scripts that parse human-readable terminal progress output
  should not rely on the previous `Completed (size)` wording; the library
  `DownloadProgress` fields are unchanged apart from the added properties.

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
