# B3–B6 Edge-Case Hardening Report

## 1. Initial repository and Git state

Verified before any changes:

- Working directory: `/Users/mehdi/Desktop/python/MediaForge`
- Branch: `release/0.1.0`
- Starting commit: `3e9ac8258f921250faa32288d92caa04ab9d1234`
- Starting working tree: clean
- Remote: `origin` (`git@github.com:taji-mohammadmahdi/MediaForge.git`)
- `main` local/remote: `8b67e094e5a86b3231ea527c73dcdf1705da4c8a`
- Recent history: B1 CLI encoding fix, B2 output permissions fix, S1 workspace
  hardening, D1 concurrency fix.

No branch, reset, rebase, stash, or unrelated file changes were made.

## 2. Root cause of each issue

### B3 — Huge integer overflow and unsafe integer handling

Several public input/conversion paths converted arbitrary Python integers to
`float` before validating them, without catching `OverflowError` for values
larger than `sys.float_info.max` (for example `10**400`):

- `progress._finite_number`, `_parse_*`, `format_bytes`, `format_duration`,
  `format_rate`, `format_percentage`, `format_speed_multiplier`, progress
  fraction/remaining/ETA calculations.
- `formats._coerce_positive_float`/`_coerce_positive_int` and direct
  `MediaFormat` construction (`math.isfinite` on a huge int).
- `extraction` integer metadata helpers converted integer fields through
  `float`, losing precision or returning `None` for huge valid integers.
- `validation` string integer parsing could hit Python's integer-digit limit
  and raise `ValueError`.
- `ffmpeg` timeout validation and progress duration probing converted without
  catching `OverflowError`.
- CLI `positive_timeout` and terminal progress float conversions lacked
  `OverflowError` handling; Rich progress totals could overflow on huge byte
  counts.

### B4 — Downloader symlink-loop handling and unexpected RuntimeError

`Path.resolve()` raises `RuntimeError` for symlink loops on older Python
versions (and `OSError(ELOOP)` on newer versions). The downloader caught only
`OSError` around destination/result path resolution, so a symlink-loop
`output_dir` could leak an uncaught `RuntimeError` before download cleanup,
and a symlink-loop downloaded output could produce a confusing result or leak
a `RuntimeError`. CLI handling catches `MediaForgeError`, not raw `RuntimeError`.

### B5 — Incomplete validation of dataclass instances

Several public immutable dataclasses could be constructed with invalid field
types/values, silently bypassing invariants used by their properties:

- `formats.MediaFormat` validated some numeric fields but not optional string
  fields or integer field types; `FormatSelection` did not validate slot types.
- `extraction.MediaMetadata` and `ExtractionResult` had no constructor checks.
- `downloader.DownloadedFile` and `DownloadResult` accepted invalid formats,
  paths, sizes, containers, or file relationships.
- `ffmpeg.ProcessedMedia` accepted invalid paths, containers, sizes,
  operations, and source paths.
- `validation.MediaStream`, `MediaMetadata`, and `ValidatedMedia` had partial
  or missing field/stream/consistency checks.
- `progress.DownloadProgress` and `ProcessingProgress` did not validate status
  or field types at construction.

### B6 — Lone Unicode surrogate filename failure

`filenames._truncate_utf8` called `text.encode("utf-8")` strictly.
`unicodedata.normalize` preserves lone surrogate code points
(`U+D800`–`U+DFFF`), which UTF-8 cannot encode without `surrogatepass`;
`sanitize_filename("a\ud800b")` therefore raised `UnicodeEncodeError`. Valid
supplementary characters and normal Persian/Unicode text were already fine.

## 3. Affected modules and public behavior

- `mediaforge.progress`: progress parsing, formatting helpers, progress
  properties, and progress dataclass construction.
- `mediaforge.formats`: `MediaFormat`, `MediaFormat.from_ytdlp`,
  `parse_formats`, `FormatSelection`.
- `mediaforge.extraction`: `extract_media` normalization, `MediaMetadata`,
  `ExtractionResult`.
- `mediaforge.downloader`: `download_media` path validation/resolution and
  result dataclasses.
- `mediaforge.validation`: probe metadata parsing, validation metadata
  models, and `validate_media` expectations.
- `mediaforge.ffmpeg`: timeout validation, duration probing, `ProcessedMedia`.
- `mediaforge.cli._common` / `_progress`: CLI timeout validation and Rich
  progress rendering with numeric values.
- `mediaforge.filenames`: `sanitize_filename`, `build_filename`, fallback and
  replacement handling.

Public APIs and signatures were preserved; no shell commands, new
dependencies, global interpreter state changes, or new exception classes were
introduced.

## 4. Implementation summary

### B3

- `progress.py`:
  - `_finite_number` catches `OverflowError` and returns `None`.
  - Integer helpers handle Python `int` directly and preserve arbitrary-size
    values; float/string values still require finite positive/non-negative
    representability.
  - Fraction calculations clamp before division (`0`/`1` boundaries) and catch
    overflow; remaining-time arithmetic catches overflow; ETA returns `None`
    for non-finite/overflowing results.
  - `format_bytes` handles huge ints with integer PiB arithmetic fallback;
    `format_duration`, `format_percentage`, `format_rate`, and
    `format_speed_multiplier` handle integer inputs without float overflow.
  - FFmpeg progress parsing catches `OverflowError` and Python's integer digit
    limit; oversized values become unknown/`None`.
- `formats.py`:
  - `_coerce_positive_float` catches `OverflowError` -> `None`;
    `_coerce_positive_int` preserves arbitrary positive ints and converts
    finite numeric/string inputs as before.
  - Direct `MediaFormat` validates integer fields (integral positive ints;
    integral floats normalized to int), finite positive float fields, and
    optional string fields; huge ints are accepted for integer fields and
    huge unrepresentable float fields are rejected with `InvalidFormatError`
    rather than leaking `OverflowError`.
- `extraction.py`:
  - Integer metadata helpers preserve huge `int` values; float metadata
    helpers treat overflow as unknown/`None`; `extract_media` therefore keeps
    huge width/height/view_count/filesize values and treats huge duration/fps
    as unknown.
  - Direct metadata validation rejects invalid field types/values with
    `ExtractionError` (URL type errors use `InvalidURLError`).
- `validation.py`:
  - `_parse_optional_positive_int` catches integer-digit-limit errors and
    returns `None`; huge parsed ints remain valid.
  - `MediaStream`/metadata validation accepts huge integer dimensions/bitrate
    and duration expectations; `validate_media` catches overflow in expected
    duration/tolerance/bitrate through existing validation helpers.
- `ffmpeg.py`:
  - `_validate_timeout` catches overflow and raises `ValueError` consistently
    with other timeout validators; progress duration probe skips overflow.
- `cli/_common.py` / `cli/_progress.py`:
  - CLI timeout validation catches overflow and raises `ArgumentTypeError`;
    progress views safely scale huge byte/time values and fall back to
    fraction-based bar values.
- Downloader disk-space preflight keeps arbitrary-size required sums and
  reports `DiskSpaceError` predictably.

### B4

- Added `downloader._resolve_path(path, context)`:
  - Calls `Path.resolve()`.
  - Catches `OSError` with `ELOOP` and `RuntimeError` narrowly around
    resolution, mapping them to `DownloadError` with a clear
    `"symbolic link loop"` message and original exception cause.
  - Other `OSError`s retain existing disk/permission/domain mapping.
- Used `_resolve_path` in `_validate_path_arg` (output directory resolution)
  and `_verify_downloaded_file` (downloaded output resolution).
- `_resolve_downloaded_path` detects symlink candidates that do not resolve to
  an existing file (including loops) by resolving them, so loops are reported
  as a structured `DownloadError` instead of a confusing missing-output error.
- Existing cleanup/rollback remains operation-scoped; failures clean workspace
  and published artifacts. Unrelated `RuntimeError`s raised by the downloader
  are still classified as `DownloadError` with the original exception as
  `__cause__`, not swallowed or hidden as another exception type.

### B5

- `formats.MediaFormat`: optional text fields (`ext`, `vcodec`, `acodec`,
  `protocol`, `format_note`) must be strings or `None`; integer fields
  (`width`, `height`, `audio_channels`, `filesize`, `filesize_approx`) must be
  positive integral numbers (integral floats normalized to int); float fields
  (`fps`, `tbr`, `vbr`, `abr`) must be finite positive numbers.
- `formats.FormatSelection`: `video` and `audio` must be `MediaFormat` or
  `None`; existing slot compatibility rules remain.
- `extraction.MediaMetadata`: validates `source_url` string type (invalid URL
  strings remain accepted for downstream `download_media` URL validation),
  normalizes optional text (trim/blank -> `None`), validates positive numeric
  fields, preserves zero view counts, and normalizes date/datetime to `date`.
- `extraction.ExtractionResult`: validates metadata type and tuple of
  `MediaFormat` items; empty formats remain valid.
- `downloader.DownloadedFile`: validates `MediaFormat`, absolute `Path`, and
  positive integer size.
- `downloader.DownloadResult`: validates metadata, selection, absolute output
  directory, tuple of `DownloadedFile` items inside the output directory, and
  boolean `completed`; empty `files` remains allowed because
  `process_download` retains its explicit "no downloaded files" error path.
- `ffmpeg.ProcessedMedia`: validates absolute output path, non-empty string or
  `None` container, positive integer size, valid operation
  (`merge`/`remux`/`none`), and non-empty tuple of absolute source paths.
- `validation.MediaStream`: validates non-negative integer index, non-empty
  codec type (normalized lowercase/trimmed), optional string fields, positive
  integer dimensions/rates/bitrate, positive finite duration, and boolean
  `attached_pic`.
- `validation.MediaMetadata`: validates absolute optional path, field types,
  positive dimensions/size/bitrate, finite duration (negative expectation
  values remain allowed for existing `validate_media` validation behavior),
  tuple of `MediaStream`, and summary consistency with the primary streams.
- `validation.ValidatedMedia`: validates `MediaMetadata` inspection with path
  and size present.
- `progress.DownloadProgress` / `ProcessingProgress`: validate status literals,
  operation type, integer byte/fragment fields, numeric float fields, and
  string metadata fields while preserving existing permissive negative/NaN
  direct-construction behavior used by property tests.

### B6

- Added `filenames._sanitize_surrogates`:
  - Combines valid high+low surrogate pairs into the corresponding
    supplementary Unicode code point (for example `\ud83d\ude00` -> `😀`).
  - Replaces each unpaired surrogate with Unicode replacement character
    `U+FFFD`.
  - Applies to both input text and custom replacement strings before NFC
    normalization and whitespace/illegal-character processing.
- `sanitize_filename` and `build_filename` therefore always produce UTF-8
  encodable results, preserve Persian/other valid Unicode and supplementary
  characters, keep reserved-name, path-separator, trailing-dot, and byte-limit
  guarantees, and sanitize fallback values through the same path.

## 5. Files created, modified, and deleted

Created:

- `tests/test_edge_case_hardening.py` — 43 deterministic regression tests
  covering B3–B6.
- `B3_B6_EDGE_CASES_FIX_REPORT.md` — this report.

Modified:

- `src/mediaforge/progress.py`
- `src/mediaforge/formats.py`
- `src/mediaforge/extraction.py`
- `src/mediaforge/downloader.py`
- `src/mediaforge/validation.py`
- `src/mediaforge/ffmpeg.py`
- `src/mediaforge/cli/_common.py`
- `src/mediaforge/cli/_progress.py`
- `src/mediaforge/filenames.py`
- `README.md` (sanitize_filename surrogate behavior)

Deleted: none.

Existing tests were not modified, skipped, or weakened.

## 6. Regression tests added

`tests/test_edge_case_hardening.py`:

- **B3 `TestHugeIntegerHandling` (11 tests):** progress parser preserves huge
  integer byte counts and computes fractions; progress formatting handles huge
  ints; fraction/remaining/ETA handle huge values; FFmpeg parser ignores
  oversized string/number values; `MediaFormat`/`from_ytdlp`/`parse_formats`
  preserve or ignore huge fields predictably; extraction preserves huge
  integer metadata; validation handles huge probe dimensions/expectations;
  downloader disk-space preflight handles huge requirements;
  CLI/FFmpeg timeout validation and terminal progress rendering handle huge
  values.
- **B4 `TestDownloaderSymlinkLoops` (4 tests):** symlink-loop output directory
  raises a structured `DownloadError`; symlink-loop downloaded output cleans
  the operation workspace and preserves unrelated files; unrelated downloader
  `RuntimeError` remains classified with original cause and cleanup; CLI
  renders the loop failure as a domain error without a traceback.
- **B5 `TestDataclassValidation` (17 tests):** invalid `MediaFormat` optional
  and numeric field types, invalid `FormatSelection` slot types, extraction
  metadata/result validation and normalization, downloader file/result
  invariants, `ProcessedMedia` invariants, validation stream/metadata/result
  invariants and summary consistency, and progress snapshot field/status
  validation.
- **B6 `TestSurrogateFilenameSanitization` (11 tests):** lone high/low
  surrogates, mixed surrogate and valid text, surrogate pairs, valid
  supplementary emoji, Persian text, NFC normalization, byte-limit truncation
  after replacement, replacement/fallback surrogate handling,
  `build_filename` path safety, and UTF-8 encoding validity.

All tests are deterministic and use controlled temporary directories, in-test
fakes for external tools/APIs, and no network or sleep-based synchronization.

## 7. Exact test commands and results

Focused edge-case module repeated five times:

```bash
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m pytest -q \
  -p no:cacheprovider tests/test_edge_case_hardening.py
```

Result: **43 passed** on each of five runs.

Focused class collection counts:

- `TestHugeIntegerHandling`: 11 tests
- `TestDownloaderSymlinkLoops`: 4 tests
- `TestDataclassValidation`: 17 tests
- `TestSurrogateFilenameSanitization`: 11 tests

Relevant related modules:

```bash
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m pytest -q \
  -p no:cacheprovider tests/test_formats.py tests/test_extraction.py \
  tests/test_progress.py tests/test_downloader.py tests/test_filenames.py \
  tests/test_validation.py tests/test_validation_metadata.py \
  tests/test_ffmpeg.py tests/test_cli.py tests/test_cli_progress.py \
  tests/test_terminal_progress.py tests/test_progress_integration.py \
  tests/test_cli_integration.py tests/test_end_to_end.py \
  tests/test_ffmpeg_integration.py tests/test_real_progress_integration.py
```

Result: **1526 passed**.

Complete default test suite:

```bash
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m pytest -q \
  -p no:cacheprovider
```

Result: **1678 passed, 11 skipped, 0 failed** (3 existing opt-in network
skips and 8 existing opt-in packaging skips).

Other checks:

- `git diff --check`: clean.
- `python -m pip check`: `No broken requirements found.`
- `py_compile` for all modified Python modules and the new test module:
  success.
- Ruff is configured in `pyproject.toml` but is not installed in `.venv` or on
  `PATH`; no Ruff verification could be run locally.

## 8. Compatibility considerations

- Public function signatures, CLI command signatures, return types, and
  exception classes are unchanged.
- Domain-error conventions are preserved: format/selection validation uses
  `InvalidFormatError`; extraction metadata/result errors use
  `ExtractionError`/`InvalidURLError`; downloader model and path errors use
  `DownloadError`; FFmpeg model and timeout errors use `FFmpegError`/`ValueError`;
  validation and progress model field checks use `TypeError`/`ValueError`.
- Existing permissive contracts intentionally preserved:
  - `DownloadResult(files=())` remains constructible for `process_download`'s
    explicit no-files error path.
  - `DownloadResult` does not require file/selection count equality, allowing
    `process_download`'s explicit missing-stream error path to remain covered.
  - `validation.MediaMetadata` still allows negative numeric duration
    expectations for `validate_media`'s pre-probe validation.
  - `extraction.MediaMetadata` still accepts invalid URL strings so
    `download_media` can reject them through its existing URL validation, while
    non-string `source_url` is rejected at construction.
  - Progress event dataclasses still allow negative/NaN numeric values where
    existing property tests intentionally construct them; status and field
    types are validated.
- Immutable frozen/slots dataclasses remain frozen/slots; normalization uses
  `object.__setattr__` only inside `__post_init__`.

## 9. Remaining limitations, risks, and unverified behavior

- Local verification was macOS-only; Windows and Linux runtime behavior depends
  on CI when triggered. Symlink-loop tests skip only when the platform cannot
  create symlinks (for example Windows without symlink privilege/Developer
  Mode).
- Python versions differ in whether `Path.resolve()` reports a symlink loop as
  `RuntimeError` or `OSError(ELOOP)`; the downloader handles both and maps
  them to a clear `DownloadError` mentioning a symbolic link loop.
- Python 3.11+ limits decimal string-to-int conversion (4300 digits). Oversized
  numeric strings in validation/progress parsing are treated as unknown/`None`
  rather than parsed with a custom arbitrary-length decimal parser.
- `format_bytes` represents huge integer sizes in PiB with integer-rounded one
  decimal place; very large values produce long strings rather than scientific
  notation.
- Unpaired surrogate replacement uses `U+FFFD`; this is valid Unicode/UTF-8
  but may not match every platform's convention for malformed input.
  Well-formed surrogate pairs are combined into the intended supplementary
  code point, preserving valid emoji and other supplementary characters.
- Existing filesystem race/security characteristics (S1/B2/D1) are unchanged;
  B4 does not weaken symlink rejection or cleanup boundaries.
- No arbitrary global state, shell command, new dependency, CI setting, or
  version change was introduced.

## 10. Verification status summary

- B3 focused tests: verified locally, 11 cases.
- B4 focused tests: verified locally on macOS symlink-capable filesystem,
  4 cases.
- B5 focused tests: verified locally, 17 cases.
- B6 focused tests: verified locally, 11 cases.
- Relevant related modules: verified locally, 1526 passed.
- Complete default suite: verified locally, 1678 passed / 11 skipped.
- Windows/Linux: delegated to CI; no local platform claim is made.
- Ruff: unavailable locally; not claimed as run.

## 11. Final commit hash and Git state

This report is included in the single focused commit created from the verified
starting state above on branch `release/0.1.0` with subject:

`fix: harden edge-case input and filesystem handling`

The exact final commit hash and post-push local/remote verification are
reported in the completion summary, since a commit cannot contain its own
cryptographic hash in a file committed by that same commit.
