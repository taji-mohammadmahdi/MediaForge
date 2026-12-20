# D1 — Concurrent Download Race Condition Fix Report

## Root cause and failure mechanism

The previous downloader allocated destination names with `_allocate_known_path` /
`_allocate_unknown_extension_template`, which only checked the output directory
for occupied names. It did not reserve the selected name or create an
operation-owned workspace. yt-dlp was then invoked directly with the allocated
final path, `overwrites=True`, and `continuedl=True`, so two operations could
select the same final path and write to the same `.part`/final files.

On any failure, `_cleanup_artifacts` removed every downloaded path, every
planned expected path, and every directory entry matching an unknown-extension
prefix. There was no ownership record distinguishing files created by this
operation from files created by another concurrent operation. This allowed
cleanup from one operation to delete another operation's downloaded file or
sidecar.

The race affected both threads and separate processes because allocation and
cleanup relied on non-atomic directory-existence checks and unprotected shared
destination paths.

## Previous behavior vs corrected behavior

Previous behavior:

- Destination names were selected before download from a directory scan.
- yt-dlp wrote directly to final destination paths, making files visible before
  format identity, filesystem integrity, and FFprobe validation completed.
- Two operations could choose the same path; `overwrites=True` could replace or
  interleave files, and `.part` files could collide.
- Failure cleanup removed all artifacts matching plan paths/prefixes regardless
  of which operation created them.
- `SystemExit`/other non-`Exception` termination could bypass cleanup.

Corrected behavior:

- Each `download_media` call creates a private, randomly named temporary
  workspace inside `output_dir` with exclusive directory creation.
- Each selected format downloads into its own subworkspace, so intermediate
  files, `.part` files, and `.ytdl` sidecars cannot collide between operations
  or between selected formats.
- All selected formats are downloaded, resolved, filesystem-verified, and
  FFprobe-validated inside the workspace before any final output file is
  published.
- Final destination allocation uses exclusive `os.open(..., O_CREAT | O_EXCL)`
  reservation followed by atomic `os.replace` publication. Concurrent
  operations therefore cannot claim the same final destination; each loser
  retries the next deterministic numbered name.
- Existing destination files, stale `.part`/`.ytdl` sidecars, case variants,
  Unicode-equivalent names, and unknown-extension prefixed files are preserved
  and treated as occupied exactly as before.
- Cleanup removes only this operation's private workspace and this operation's
  newly published outputs. Publication is rolled back on failure without
  touching pre-existing or other operations' files.
- Workspace cleanup failures are surfaced rather than silently ignored:
  - On failure, cleanup details are attached as exception notes to the original
    failure while preserving its type, cause, and identity.
  - On success, a `DownloadError` reports the cleanup failure while retaining
    the already-published outputs.
- `KeyboardInterrupt`, `SystemExit`, and other `BaseException` termination
  paths still clean up the owned workspace before propagating.

## Chosen design and justification

1. **Private per-operation root workspace** via `tempfile.mkdtemp` inside
   `output_dir`, with a unique hidden `.mediaforge-download-*` name. This is
   atomic, cross-platform, avoids predictable shared temporary names, and keeps
   workspace and final publication on the same filesystem so `os.replace` is
   atomic.
2. **Per-format subworkspaces** (`format-0`, `format-1`, ...) inside the root
   workspace. This guarantees isolation even when independent selected formats
   would otherwise generate the same internal stem, while the root workspace
   remains a single cleanup boundary.
3. **Download and validation before publication.** yt-dlp writes only to the
   operation workspace. Final output paths do not exist until all selected
   formats have been downloaded, verified as regular non-empty files without
   partial sidecars, and validated with FFprobe.
4. **Atomic destination reservation and publication.** The final name is
   reserved with `O_CREAT | O_EXCL` and published with `os.replace` over the
   reserved placeholder. The pre-check remains as a fast path for naming, but
   correctness depends on the atomic `O_EXCL` creation. Existing naming,
   numbering, sanitization, case/Unicode collision behavior, and unknown
   extension rules are preserved.
5. **Scoped cleanup and rollback.** The root workspace is owned by the
   operation; rollback tracks only final paths this operation published.
   Failure cleanup cannot remove another operation's workspace or files. The
   operation's root workspace is always removed on normal completion.
6. **Explicit cleanup error reporting.** Cleanup helpers return `OSError`
   values rather than silently swallowing them. Failure paths add notes to the
   original exception; the success path raises `DownloadError` with the cleanup
   context after outputs have been safely published.

## Concurrency guarantees

- **Thread-level:** Verified by deterministic thread/barrier/event tests.
  Concurrent downloads in the same output directory use distinct workspaces,
  publish distinct final paths, and clean up only their own artifacts.
- **Process-level:** Destination reservation uses OS-level atomic exclusive file
  creation (`O_CREAT | O_EXCL`) and workspace creation uses exclusive
  directory creation. A real two-process test confirms that two simultaneous
  processes requesting the same filename produce distinct final files with the
  correct contents and no leftover workspaces.
- **Publication visibility:** Final output paths are not created until all
  selected formats have passed filesystem and FFprobe validation. A
  deterministic test holds a download inside its handler and verifies that only
  the hidden workspace exists, not a final output path.
- **Existing files:** Pre-existing final files, stale sidecars, and orphan
  workspaces are never overwritten or removed.
- **Failure/interruption:** In-process download failures, validation failures,
  publication failures, `KeyboardInterrupt`, `SystemExit`, and cleanup failures
  preserve ownership and do not delete unrelated artifacts. Publication
  failure rolls back only files published by the same call.
- **Cleanup failure:** Does not hide the failure; the original exception gets
  an explanatory note, or a success cleanup failure is reported as a
  `DownloadError` while published outputs remain intact.

## Limitations and unresolved concerns

- **Hard process crash:** `SIGKILL`, power loss, or `os._exit` cannot run
  cleanup handlers. Such a crash can leave a hidden `.mediaforge-download-*`
  workspace, and a crash between multi-format publications can leave a partial
  published set. No stale-workspace reaper or crash journal is implemented;
  stale workspaces are ignored safely by later operations and are not deleted.
- **Atomicity scope:** `O_EXCL` + `os.replace` guarantees correct behavior on
  local filesystems that provide atomic exclusive create/rename semantics.
  Weaker guarantees on some network/shared filesystems are inherited from the
  OS/filesystem.
- **External non-MediaForge writers:** A non-MediaForge process that ignores
  MediaForge reservations can still race the placeholder/publication window.
  MediaForge-to-MediaForge concurrency uses the atomic reservation protocol.
- **Unknown-extension naming:** Two concurrent operations downloading the same
  unknown-extension stem with different actual extensions may publish distinct
  files (for example `Title.mp4` and `Title.webm`); exact destination paths
  remain unique and existing files are never overwritten. Sequential
  unknown-extension prefix-collision behavior is preserved.
- **Progress callbacks:** yt-dlp progress hooks/callbacks observe temporary
  workspace filenames while downloading; `DownloadResult` paths are the final
  published paths.
- **Cleanup failure notes:** Failure-path cleanup diagnostics are attached via
  `BaseException.add_note`; programmatic callers can inspect `__notes__`, while
  the current CLI concise-error printer does not display exception notes.
- **Cross-platform execution:** Local execution and the process-level test
  were run on macOS. Code uses cross-platform `tempfile.mkdtemp`, `os.open`
  exclusive creation, `os.replace`, `shutil.rmtree`, and Python subprocess
  pipes; Windows/Linux runtime execution is delegated to the project's CI
  matrix, not executed locally in this environment.

## Files created and modified

Created:

- `D1_CONCURRENCY_FIX_REPORT.md` — this report.

Modified:

- `src/mediaforge/downloader.py` — workspace isolation, atomic reservation and
  publication, scoped cleanup/rollback, cleanup error reporting, and API
  documentation.
- `tests/test_downloader.py` — 13 new deterministic concurrency/failure tests
  and supporting test helpers.
- `tests/test_validation.py` — updated the downloader validation integration
  path assertion to verify validation now occurs inside the isolated operation
  workspace before final publication; all existing expectation assertions were
  preserved.
- `README.md` — clarified concurrent download workspace, atomic publication,
  cleanup ownership, and cleanup-failure behavior.

## Tests added and purpose

Thread-level tests (`TestConcurrentDownloads`):

1. `test_concurrent_same_filename_allocates_distinct_outputs` — two threads
   requesting the same filename produce `Shared.mp4` and `Shared (1).mp4` with
   their own contents.
2. `test_multiple_concurrent_auto_named_downloads` — four threads without a
   filename stem generate four distinct collision-free names and contents.
3. `test_concurrent_different_filenames_same_directory` — different requested
   filenames publish independently in one directory.
4. `test_concurrent_downloads_preserve_existing_destination_files` — two
   concurrent same-name downloads preserve an existing `Shared.mp4` and publish
   at `Shared (1).mp4` / `Shared (2).mp4`.
5. `test_failed_cleanup_preserves_active_operation_workspace` — one operation
   fails while the other is blocked with an active workspace; the failed
   operation removes only its own workspace and never deletes the active one.
6. `test_final_output_is_not_visible_until_download_completes` — while the
   downloader is held inside its handler, only the hidden workspace exists;
   the final path appears only after completion.
7. `test_failed_download_can_be_retried_with_same_filename` — a failed
   download leaves no final/temp artifacts and a retry publishes `Retry.mp4`.
8. `test_preexisting_orphan_workspace_is_not_deleted` — cleanup ignores and
   preserves a pre-existing orphan workspace and its contents.

Failure-handling tests (`TestDownloadConcurrencyFailureHandling`):

9. `test_publication_failure_rolls_back_only_owned_outputs` — a failure on the
   second of two publications rolls back the first owned output and leaves no
   final or temporary artifacts.
10. `test_cleanup_failure_preserves_original_failure_with_note` — workspace
    cleanup failure preserves the original classified exception, cause, and
    adds a cleanup note.
11. `test_success_cleanup_failure_is_reported_without_losing_output` — a
    workspace cleanup failure after publication raises `DownloadError` while
    the final output remains intact.
12. `test_system_exit_cleans_workspace_and_propagates` — `SystemExit` still
    removes the workspace and propagates unchanged.

Separate-process test:

13. `test_concurrent_download_processes_publish_distinct_outputs` — two real
    Python child processes synchronize through deterministic stdin/stdout pipe
    barriers while holding temporary workspace files, then publish distinct
    final paths with their own contents; verifies no final path is visible
    before release and no temporary workspace remains afterward.

No test relies on arbitrary sleeps for race reproduction; synchronization uses
`threading.Barrier`, `threading.Event`, thread joins, and process pipe reads.

## Verification commands and results

Focused concurrency tests repeated five times:

```bash
for i in 1 2 3 4 5; do
  PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m pytest -q \
    -p no:cacheprovider tests/test_downloader.py \
    -k "TestConcurrentDownloads or TestDownloadConcurrencyFailureHandling or test_concurrent_download_processes"
done
```

Result: each run **13 passed, 103 deselected** (five identical runs).

Downloader module:

```bash
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m pytest -q \
  -p no:cacheprovider tests/test_downloader.py
```

Result: **116 passed**.

Validation integration:

```bash
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m pytest -q \
  -p no:cacheprovider tests/test_validation.py::TestDownloaderValidationIntegration
```

Result: **9 passed**.

Complete default suite:

```bash
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m pytest -q \
  -p no:cacheprovider
```

Result: **1582 passed, 11 skipped, 0 failed**. Skips are the 3 existing opt-in
network tests and 8 existing opt-in packaging installation tests.

Other checks:

- `git diff --check` — clean.
- `python -m pip check` — `No broken requirements found.`
- `py_compile` on the modified downloader module — success.
- The repository's configured `ruff` tool is not installed in `.venv` or on
  `PATH`; no `ruff` command was available to run.

## Remaining work

- No D1 follow-up is required for the tested thread/process concurrency paths;
  optional future hardening could add stale-workspace reaping after hard
  crashes, CLI display of cleanup exception notes, and explicit network
  filesystem atomicity documentation.
