# D2: Bounded Subprocess stderr Handling — Hardening Report

Task scope: D2 only. No S2/S3 work, no refactoring outside subprocess capture,
no dependency additions, no CI/Ruff integration, no version/release changes,
and no changes to `main` or tags/GitHub Releases.

## 1. Initial repository and Git state

Verified before any D2 modification:

- Working directory: `/Users/mehdi/Desktop/python/MediaForge`
- Branch: `release/0.1.0` (tracking `origin/release/0.1.0`)
- Starting `HEAD`: `ae633c0e1dc3d431ab149712dd20a4888fa98626`
  (`fix: harden edge-case input and filesystem handling`)
- `main` / `origin/main`: `8b67e094e5a86b3231ea527c73dcdf1705da4c8a`
- Origin: `git@github.com:taji-mohammadmahdi/MediaForge.git`
- Working tree: clean (no modified, staged, or untracked files)
- Recent history inspected: `ae633c0`, `3e9ac82`, `7672cc8`, `0106141`,
  `08d716f` (all prior release-branch hardening commits)
- No branch switch, reset, rebase, amend, or discard was performed.

## 2. Root cause and affected subprocess paths

All external-process execution paths were inspected:

1. **FFmpeg without progress callback** — `src/mediaforge/ffmpeg.py`,
   `_run_ffmpeg`:
   - Used `subprocess.run(command, capture_output=True, text=True,
     encoding="utf-8", errors="replace", timeout=timeout, check=False)`.
   - `capture_output=True` makes `communicate()` retain the entire stdout and
     stderr byte streams in memory before decoding them into strings. Both
     streams were unbounded.
2. **FFmpeg with progress callback** — `src/mediaforge/ffmpeg.py`,
   `_run_ffmpeg_with_progress`:
   - Used `subprocess.Popen(stdout=PIPE, stderr=PIPE, text=True,
     encoding="utf-8", errors="replace", bufsize=1)`.
   - `_drain_stream(stream, stderr_chunks)` appended every 4096-character
     chunk to a Python list for the lifetime of the child; `stderr_chunks` grew
     without bound and was joined only after process completion.
   - Stdout was iterated line-by-line (`for line in stdout_stream`). Python's
     text line iteration can buffer an arbitrarily long line without a newline,
     so a child emitting a huge single line (or huge progress line) could still
     drive unbounded memory growth.
3. **FFprobe** — `src/mediaforge/validation.py`, `_run_ffprobe`:
   - Used the same `subprocess.run(..., capture_output=True, ...)` pattern.
   - Stderr was unbounded, and JSON stdout (normally small) was retained
     without any cap.
4. **Error-reporting paths** — both `ffmpeg.py` and `validation.py`
   `_clean_diagnostic` truncated only to a head slice with `"..."`; the tail
   that typically carries the actionable FFmpeg/FFprobe failure reason could be
   discarded when large output preceded it.
5. **Other processes**: no other subprocess execution path exists in the
   package (CLI, downloader, extraction, and formatters do not spawn
   subprocesses directly); validation and ffmpeg were the only two call sites.

## 3. Why memory usage was unbounded

- `subprocess.run(capture_output=True)` buffers complete child stdout/stderr
  in memory; memory consumption is O(child output size), so a verbose,
  corrupt-media-triggered, or hostile child could cause memory exhaustion.
- The progress path's `stderr_chunks` list retained every chunk until the
  process ended; `"".join(stderr_chunks)` then doubled peak memory.
- Progress stdout line iteration has no line-length bound; a single line with
  no newline can be as large as the entire stdout stream.
- Existing `_clean_diagnostic` bounded the final displayed diagnostic to 2000
  characters, but only after the full streams had already been accumulated in
  memory, so it did not bound capture memory.

## 4. Implementation decisions and justification

Created private module `src/mediaforge/_subprocess.py` (stdlib only: `os`,
`subprocess`, `threading`, `collections`, `typing`) and routed both FFmpeg and
FFprobe capture through it. No public API, function signature, exception
hierarchy, or CLI contract changed.

- **`BoundedTextBuffer(limit)`**:
  - Validates a positive limit and splits it into a head half (`limit // 2`)
    and tail half (`limit - head`).
  - Retains the first head characters once and a rolling tail deque trimmed to
    the tail limit, tracking exact total and omitted character counts.
  - `get_text()` returns exact text when nothing was omitted; otherwise returns
    `head + "\n...[truncated N characters]...\n" + tail`, where `N` is the
    exact omitted count. Memory is O(limit), independent of stream size.
  - Chosen over head-only truncation so failure tails and patterns stay
    usable; the explicit marker and count preserve diagnostic clarity.
- **`drain_text_stream(stream, buffer)`**:
  - Reads 4096-character chunks continuously until EOF into a bounded buffer,
    ignores `(OSError, ValueError)` from interrupted/closed streams, and closes
    the stream in `finally`. Used by daemon reader threads so a child never
    blocks on a full pipe.
- **`iter_bounded_lines(stream, max_line_chars=64*1024)`**:
  - Reads chunks and splits lines incrementally instead of relying on
    unbounded `readline`/line iteration; caps each yielded line at the limit
    (including the newline when present) with a `"..."` suffix.
  - Falls back to plain iterable streams for test doubles that only implement
    iteration. Progress parsing uses these bounded lines; event semantics are
    unchanged.
- **`run_bounded_subprocess(...)`**:
  - Retains the `subprocess.run(...)` call shape and arguments (`text=True`,
    `encoding="utf-8"`, `errors="replace"`, `timeout`, `check=False`) while
    passing `stdout=` and `stderr=` file objects backed by `os.pipe()` write
    ends; two concurrent daemon reader threads drain the read ends into
    bounded buffers.
  - Keeping `subprocess.run` preserves existing/hidden test monkeypatching of
    `subprocess.run` and its CompletedProcess/TimeoutExpired behavior; moving
    to raw `Popen` would have broken those contracts.
  - For test doubles that return `CompletedProcess.stdout/stderr` or raise
    `TimeoutExpired` with `stdout/stderr` strings, those values are appended to
    the bounded buffers as well. `TimeoutExpired.output`/`stderr` are replaced
    with bounded text (or `None`), and the returned `CompletedProcess` carries
    bounded `stdout`/`stderr` plus private metadata attributes
    (`stdout_truncated`, `stderr_truncated`, `stdout_omitted_length`,
    `stderr_omitted_length`).
  - Uses pipes and threads only: no temporary files, so no disk/temp
    accumulation or new cleanup obligations.
  - Parent write ends are closed in `finally`; reader threads are joined with
    a 5-second timeout. Pipe creation, `os.fdopen`, and thread-start failures
    close any still-open raw fds/handles so partial setup cannot leak.
- **Limits**:
  - `DEFAULT_DIAGNOSTIC_LIMIT = 64 * 1024` characters for stderr and
    non-progress stdout diagnostics.
  - `PROBE_STDOUT_LIMIT = 8 * 1024 * 1024` characters for FFprobe JSON stdout,
    generous for legitimate complex metadata while still finite.
  - `MAX_LINE_CHARS = 64 * 1024` for streamed progress stdout lines.
  - Constants are internal defaults; no new configuration or public options.
- **Callers**:
  - `ffmpeg._run_ffmpeg` (no-progress) calls `run_bounded_subprocess` with
    64 KiB limits for both streams.
  - `ffmpeg._run_ffmpeg_with_progress` keeps its existing `Popen` arguments,
    timeout timer, process kill/wait, output publication, and error mapping;
    stderr now drains into `BoundedTextBuffer(64 KiB)` and stdout iterates via
    `iter_bounded_lines`.
  - `validation._run_ffprobe` calls `run_bounded_subprocess` with an 8 MiB
    stdout limit and 64 KiB stderr limit. On success, if stdout was truncated,
    it raises `InvalidMediaFormatError` stating the retention limit, path, and
    omitted character count, rather than parsing incomplete JSON.
  - Existing `_clean_diagnostic` in both modules now keeps head and tail with
    an explicit `"\n... [truncated] ...\n"` marker within the existing
    2000-character limit.

## 5. Files created, modified, deleted

Created:

- `src/mediaforge/_subprocess.py` — shared bounded capture/drain helpers.
- `tests/test_subprocess_stderr.py` — 24 deterministic D2 regression tests.
- `D2_SUBPROCESS_STDERR_HARDENING_REPORT.md` — this report.

Modified:

- `src/mediaforge/ffmpeg.py` — bounded no-progress capture, bounded progress
  stderr/stdout, head/tail cleaned diagnostics, removed local `_drain_stream`.
- `src/mediaforge/validation.py` — bounded FFprobe capture, oversized stdout
  error, head/tail cleaned diagnostics.
- `tests/test_ffmpeg.py` — updated two existing option assertions that
  required literal `capture_output=True`; now assert the same `text`,
  `encoding`, `errors`, `timeout`, and `check` values plus non-`None`
  `stdout`/`stderr` file objects. No other assertions changed.
- `tests/test_validation.py` — updated one equivalent option assertion in the
  same way. No other assertions changed.
- `README.md` — documented bounded diagnostics and limits in the validation
  and FFmpeg sections.

Deleted: none.

## 6. Diagnostic preservation

- Small stderr/stdout diagnostics are preserved exactly (UTF-8 decoding with
  `errors="replace"`, unchanged from prior behavior).
- Large streams keep a head slice and tail slice with an explicit truncation
  marker containing the exact omitted character count at the capture layer,
  and an explicit `[truncated]` marker in cleaned diagnostics.
- Failure classification uses the bounded stream diagnostic (not a lossy
  head-only view), so tail patterns such as `Invalid data found when
  processing input`, disk-space, and permission diagnostics remain visible.
- FFmpeg progress behavior is unchanged: progress events still flow to
  callbacks, at most 50 non-progress stdout lines are retained, callback
  exceptions are still isolated, and non-progress error messages still include
  cleaned stderr.
- Unicode diagnostics are decoded and preserved; the regression test uses
  Persian failure text through real child processes.
- FFprobe JSON stdout retains existing malformed/invalid JSON error behavior
  up to the 8 MiB retention limit; exceeding the limit produces a clear
  `InvalidMediaFormatError` instead of silent truncation.

## 7. Timeout, failure, interruption, and cleanup handling

- **Timeout**: `subprocess.run` raises `TimeoutExpired` after killing and
  waiting for the child. The helper closes parent write ends, joins readers,
  merges any explicit `TimeoutExpired` output into bounded buffers, rewrites
  `TimeoutExpired.output`/`stderr` to bounded strings or `None`, and re-raises.
  FFmpeg/FFprobe wrap this as `FFmpegExecutionError` with
  `returncode=None` and a `TimeoutExpired` cause; existing messages and temp
  cleanup are unchanged. The progress path keeps its timer, kill, wait, and
  error behavior; its stderr thread is joined in `finally`.
- **Nonzero failure**: exit codes are preserved unchanged; bounded stderr is
  attached to domain errors, and FFprobe failure classification runs against
  the bounded diagnostic.
- **Launch failure**: `FileNotFoundError`, `PermissionError`, and other
  `OSError` values propagate through the helper after parent fds/readers are
  cleaned up; existing `FFmpegNotFoundError`, `PermissionDeniedError`, and
  `FFmpegExecutionError` mappings are untouched.
- **Interruption**: the helper catches `BaseException`, cleans up parent
  handles and reader threads in `finally`, and re-raises; `subprocess.run`'s
  existing kill-on-`KeyboardInterrupt` behavior and the progress path's
  existing `except BaseException` kill/wait handling remain in place.
- **Cleanup**: no temp files are used by capture; all pipe descriptors are
  closed on success/error/partial setup, reader threads are daemon threads
  joined with a 5-second bound and exit on EOF, and stream-closing errors are
  suppressed safely. Tests verify reader threads are finished after success,
  failure, timeout, launch failure, and five repeated runs.

## 8. Regression tests and coverage

New file `tests/test_subprocess_stderr.py` (24 tests, deterministic, no
network, real fake executable scripts invoked through public APIs):

- **`TestFFmpegBoundedStderr`** (8 tests): small stderr failure diagnostic
  preservation; 300 KB stderr failure truncation with tail detail; 300 KB
  stderr success publication/cleanup; timeout with active large stderr kills
  process (POSIX PID check) and cleans output; Unicode stderr failure;
  simultaneous 500 KB stdout + 500 KB stderr without deadlock; progress path
  large stderr failure and success.
- **`TestFFprobeBoundedStderr`** (8 tests): small stderr success; large stderr
  success; large stderr failure classification (`InvalidMediaFormatError`
  with tail detail); timeout with large stderr kills process (POSIX PID
  check); Unicode failure; oversized stdout (> monkeypatched 32-character
  limit) raises clear `InvalidMediaFormatError`; repeated five-run loop leaves
  no reader threads.
- **`TestBoundedDiagnosticsUnit`** (6 tests): exact small-text preservation,
  exact-limit no-marker behavior, overflow head/tail with exact omitted
  count, many small chunks staying bounded, positive-limit validation, and
  bounded line iteration for streams and plain iterables.
- **`TestLaunchFailuresCleanUpReaders`** (2 tests): missing FFmpeg and missing
  FFprobe executables raise existing `FFmpegNotFoundError` and leave no
  reader threads.

Test fixtures use POSIX shell launchers (working with interpreter paths that
contain spaces) and Windows `.cmd` launchers. Child scripts use `sleep` only
to trigger timeouts; test code uses no arbitrary sleeps. Existing tests were
not weakened or disabled; the full pre-D2 suite still passes unchanged except
the three `capture_output` option assertions described above.

## 9. Exact verification commands and results

Environment: macOS arm64 (`macOS-27.2.1-arm64-arm-64bit`), Python 3.11.18 from
`.venv`.

- Repeated D2 suite (5 consecutive runs):
  - Command: `for i in 1 2 3 4 5; do .venv/bin/python -m pytest -q
    -p no:cacheprovider tests/test_subprocess_stderr.py; done`
  - Results: `24 passed` each run; durations 9.59s, 10.13s, 9.74s, 9.79s,
    9.51s.
- Focused existing + D2 related suites:
  - Command: `.venv/bin/python -m pytest -q -p no:cacheprovider
    tests/test_ffmpeg.py tests/test_validation.py
    tests/test_validation_metadata.py tests/test_edge_case_hardening.py
    tests/test_progress_integration.py tests/test_real_progress_integration.py
    tests/test_ffmpeg_integration.py tests/test_end_to_end.py
    tests/test_cli.py tests/test_platform_compat.py`
  - Result: `830 passed in 3.39s`.
- Byte-compilation:
  - Command: `.venv/bin/python -m py_compile src/mediaforge/_subprocess.py
    src/mediaforge/ffmpeg.py src/mediaforge/validation.py
    tests/test_subprocess_stderr.py tests/test_ffmpeg.py
    tests/test_validation.py`
  - Result: success (`PY_COMPILE_OK`).
- Dependency check:
  - Command: `.venv/bin/python -m pip check`
  - Result: `No broken requirements found.` (environment printed a pip cache
    ownership warning; package state was consistent).
- Whitespace check:
  - Command: `git diff --check`
  - Result: clean (`DIFF_CHECK_OK`).
- Line length check (`awk 'length > 100'` over all changed source/test files
  and README): no changed source or test line exceeded 100 characters; only
  pre-existing README lines 9, 758, 759, 760, 990, and 991 exceeded 100.
- Direct helper check (ad-hoc Python invocation): child writing 5000 stdout
  and 5000 stderr characters then exiting 1 with limits of 100 returned
  `returncode 1`, `len(stdout) 135`, `len(stderr) 135`, both truncated flags
  `True`, and omitted counts `4900` each (50 head + marker + 50 tail).
- Ruff: unavailable in this environment (`No module named ruff`; `pip show
  ruff` reported not found), so Ruff was not run.

## 10. Full test suite results

- Command: `.venv/bin/python -m pytest -q -p no:cacheprovider`
- Result: **`1702 passed, 11 skipped in 13.17s`**.
- The 11 skips are the existing opt-in packaging tests in
  `tests/test_packaging.py` requiring `MEDIAFORGE_PACKAGING_TESTS=1`; they are
  unchanged from baseline.
- Prior D2 baseline before changes was 1678 passed / 11 skipped; the 24 new
  D2 tests account for the increase to 1702 passed. No existing test failures.

## 11. Cross-platform considerations

- Implementation uses only portable standard-library APIs (`os.pipe`,
  `os.fdopen`, `os.close`, `subprocess.run`, `threading`, UTF-8 text decoding
  with `errors="replace"`); no POSIX-only calls are in production code.
- Production code is compatible with the project's declared Python `>=3.11`
  and has no OS-conditional behavior.
- Tests generate `.cmd` launchers on Windows and POSIX `/bin/sh` launchers
  elsewhere; PID-liveness assertions run only when `os.name == "posix"`.
- **Verified on:** macOS arm64, Python 3.11.18 only.
- **Not executed here:** Linux and Windows, and Python 3.12–3.14. On Windows,
  `.cmd` launcher execution, pipe handle inheritance, and timeout kill
  behavior (where killing `cmd.exe` may not kill its Python child) are
  unverified; the Windows tests do not assert child PID termination. These
  are assumptions based on standard library behavior, not verified runs.

## 12. Remaining limitations, risks, and unverified items

- `run_bounded_subprocess` intentionally retains `subprocess.run` for mock
  compatibility; on timeout it kills the direct child, matching prior
  behavior. If a child spawns descendants that keep pipes open, reader
  threads can remain daemon threads after the 5-second join, but buffers stay
  bounded and success/timeout/cleanup behavior for normal FFmpeg/FFprobe
  processes is verified on macOS.
- A dedicated signal/`KeyboardInterrupt` injection test for the no-progress
  path was not added; cleanup relies on the shared `finally`/`BaseException`
  path and `subprocess.run`'s documented interrupt handling. The progress
  path retains its existing interrupt kill/wait code.
- Limits are measured in decoded Python characters, not bytes; worst-case
  multibyte Unicode memory is a small constant multiple of the configured
  character limits, still bounded.
- `_clean_diagnostic` keeps head and tail within 2000 characters; a failure
  classification pattern located strictly in the omitted middle of an
  already-bounded diagnostic could be missed, though before this change only
  the head was kept, so tail preservation is strictly better. FFprobe stdout
  above 8 MiB now raises `InvalidMediaFormatError`; legitimate media with
  enormous metadata beyond 8 MiB would hit this explicit limit.
- Progress stdout lines longer than 64 KiB are capped; the progress parser
  still consumes the bounded line, and any excess tail of that single line is
  dropped rather than retained unbounded.
- Ruff is not installed in the environment, so Ruff lint could not be run;
  `py_compile`, line-length inspection, and `git diff --check` passed.
- The 11 opt-in packaging tests remain skipped by design; packaging/build
  installation was not re-run. Linux/Windows and Python 3.12–3.14 were not
  executed in this environment.

## 13. Final commit and Git state

- The D2 change is a single focused commit on `release/0.1.0` with parent
  `ae633c0e1dc3d431ab149712dd20a4888fa98626`, subject:
  `fix: bound subprocess stderr memory usage`, and the required four-line
  body.
- Files included: `src/mediaforge/_subprocess.py`, `src/mediaforge/ffmpeg.py`,
  `src/mediaforge/validation.py`, `tests/test_subprocess_stderr.py`,
  `tests/test_ffmpeg.py`, `tests/test_validation.py`, `README.md`, and this
  report. Only these explicitly reviewed files are staged (never `git add .`
  or `-A`).
- This report is part of that commit, so its own commit SHA cannot be embedded
  here without changing the commit hash (self-reference). The exact final SHA,
  push result, local/remote hash equality, clean-tree confirmation, and
  unchanged `main` (`8b67e094e5a86b3231ea527c73dcdf1705da4c8a`) are reported in
  the task completion summary and can be verified with `git rev-parse HEAD`
  and `git ls-remote origin refs/heads/release/0.1.0`.
- No tags, GitHub Releases, PyPI publication, or `main` changes were made.
