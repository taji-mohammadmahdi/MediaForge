# S1 — FFmpeg Temporary Output Symlink Race Security Report

## 1. Confirmed root cause and exploitability

The vulnerability was confirmed by inspection and deterministic reproduction of
the attack window.

Previous lifecycle:

1. `_create_temp_output(directory, container)` called `tempfile.mkstemp` with
   the public destination directory, creating a hidden temporary file such as
   `output/.mediaforge-abc123.mp4`.
2. The file descriptor was closed before FFmpeg started.
3. FFmpeg was invoked with the public absolute pathname and `-y`.
4. FFmpeg reopened that pathname. If another principal with write permission
   on the output directory unlinked the temporary file and replaced it with a
   symlink before FFmpeg opened it, FFmpeg followed the symlink and truncated
   or overwrote the symlink target.
5. `_verify_temp_output` checked `temp_path.is_symlink()` only after FFmpeg
   had exited, so the target could already be overwritten before detection.

Exploitability:

- **POSIX (macOS/Linux):** another user with write and execute permission on
  the destination directory can replace the temp file entry with a symlink to
  any file writable by the MediaForge user. This is exploitable when the
  output directory is shared/writable by other principals.
- **Windows:** another principal with sufficient directory permissions can
  replace the temp entry with a symlink or reparse point before FFmpeg opens
  it; symlink creation on Windows may require symbolic-link privilege or
  Developer Mode, so the attack depends on those capabilities.
- **Same-user processes:** any process running as the same user can access
  user-owned files regardless; the private-directory boundary primarily
  protects against other principals or processes without access to the private
  directory.

The race window is genuinely between `mkstemp` and FFmpeg's open, not merely a
post-execution check.

## 2. Previous temporary-output lifecycle

- Temporary path created directly in `output_dir` via `tempfile.mkstemp`.
- Descriptor closed immediately.
- FFmpeg invoked with public temp path and `-y`.
- Output verified via `_verify_temp_output(temp_path, directory)`.
- Validated with FFprobe.
- Published via exclusive placeholder + `os.replace` in `output_dir`.
- On any `BaseException`, `_unlink_best_effort(temp_path)` attempted cleanup.

## 3. New security design and why it closes the race

Implemented in `src/mediaforge/ffmpeg.py`:

1. **Operation-private temporary directory:** `_create_temp_workspace(directory)`
   creates a unique hidden `.mediaforge-*` directory inside the destination
   directory with `tempfile.mkdtemp` (exclusive creation), then sets mode
   `0700` on POSIX (`os.chmod` when `os.name != "nt"`).
2. **Isolated temporary file:** `_create_temp_output(workspace, container)`
   creates the hidden temp file with `tempfile.mkstemp` inside that private
   directory. The existing temp filename shape (`.mediaforge-*.{mp4|mkv}`) and
   exclusive creation remain intact, but the pathname is inside the private
   directory.
3. **FFmpeg writes only inside the private directory:** the FFmpeg command
   receives the absolute temp path inside the workspace; a symlink planted in
   the public output directory at the same temporary filename is a separate
   entry and cannot redirect FFmpeg's output.
4. **Verification scoped to the operation workspace:** `_verify_temp_output`
   requires the temp path's parent to equal the private workspace and still
   rejects symlinks, missing files, directories, and empty output.
5. **Same-filesystem atomic publication:** the workspace is inside the
   destination directory, so the existing exclusive placeholder plus
   `os.replace` publication remains atomic.
6. **Ownership-scoped cleanup:** success/failure cleanup removes the private
   workspace tree instead of deleting public directory entries. Cleanup
   helpers return `OSError` diagnostics rather than hiding them.
7. **Cleanup diagnostics:** on failure, cleanup errors are attached as
   exception notes while preserving the original exception; on success after
   publication, a workspace cleanup failure raises `FFmpegError` while keeping
   the published output.
8. **BaseException cleanup:** FFmpeg failure, validation failure,
   `KeyboardInterrupt`, `SystemExit`, timeout, and publication failures clean
   up the owned workspace before propagation.

The private directory is the security boundary: on POSIX its `0700` mode
prevents other users from creating, removing, or replacing entries inside it.
The randomized directory name alone is not relied on as the boundary; it
provides isolation and avoids collisions, while the permission boundary and
operation-scoped path prevent public output-directory entries from redirecting
FFmpeg writes.

## 4. Files created and modified

Created:

- `S1_FFMPEG_TEMP_OUTPUT_SECURITY_REPORT.md` — this report.

Modified:

- `src/mediaforge/ffmpeg.py` — private workspace creation, restrictive POSIX
  permissions, workspace-scoped verification/publication/cleanup, and cleanup
  error reporting.
- `tests/test_ffmpeg.py` — updated two existing temp-path parent assertions
  and added 10 deterministic security test cases.
- `tests/test_validation.py` — updated the FFmpeg validation integration
  temporary-path parent assertion to account for the private workspace.
- `README.md` — documented private temporary directories and public-directory
  symlink isolation.

No downloader, validation behavior, packaging, CLI, dependency, or exception
hierarchy changes were made.

## 5. Exact guarantees and platform assumptions

Guarantees:

- FFmpeg output is created inside an operation-private directory under the
  destination directory.
- On POSIX, that directory is created with mode `0700`.
- FFmpeg output verification requires the temp path to remain inside that
  operation directory and rejects symlink output.
- A symlink in the public output directory at the temporary filename or any
  unrelated name does not redirect FFmpeg's write.
- Existing public files and unrelated public entries are preserved.
- Validation failure publishes no final output.
- FFmpeg failure, timeout, interruption, and `SystemExit` remove only
  operation-owned workspace artifacts.
- Cleanup failure on failure preserves the original exception and adds a
  cleanup diagnostic note.
- Atomic exclusive publication and existing collision naming are unchanged.

Platform assumptions/limitations:

- POSIX mode `0700` protection depends on the local filesystem enforcing POSIX
  permissions; network/FUSE filesystems may have weaker semantics.
- On Windows, `os.chmod` does not provide equivalent ACL restriction;
  `mkdtemp` creates the directory with inherited Windows ACLs. Isolation still
  separates temporary output from public directory entries, but other
  principals with inherited write access to the private directory are governed
  by Windows ACLs.
- A principal able to rename the private directory entry itself in a
  non-sticky parent directory can still redirect path resolution at the
  directory-entry level; this is outside the private-directory-content
  boundary and is not pinned with a directory file descriptor.
- The public symlink regression test skips only when the platform cannot
  create symlinks (`OSError`/`NotImplementedError`). The POSIX permission
  assertion runs only where POSIX permission semantics apply.

## 6. Security regression tests and synchronization strategy

Added in `tests/test_ffmpeg.py::TestFFmpegTemporaryOutputSecurity`:

1. `test_temp_output_is_inside_private_directory` — observes the temp path
   during the controlled FFmpeg subprocess; verifies parent is a hidden
   `.mediaforge-*` directory under the output directory, temp filename/suffix,
   POSIX `0700` mode, cleanup, and final publication.
2. `test_public_symlink_cannot_redirect_ffmpeg_output` — during the fake
   FFmpeg write window, plants a symlink in the public output directory at
   the temporary filename pointing to an outside victim file; verifies the
   victim and an unrelated user file are unchanged and the final output is
   correct. This test targets the exact creation/reopen window.
3. `test_validation_failure_cleans_private_workspace_without_publishing` —
   validation failure removes the workspace, publishes no final output, and
   preserves an unrelated file and source inputs.
4. `test_failure_and_timeout_preserve_unrelated_public_entries` — FFmpeg
   nonzero failure and timeout clean only owned workspace artifacts and keep
   unrelated public files/source inputs intact.
5. `test_cleanup_failure_preserves_original_exception_and_reports_note` —
   simulated cleanup failure preserves the original processing exception and
   adds cleanup diagnostics to exception notes.
6. `test_success_cleanup_failure_reports_error_and_keeps_output` — simulated
   cleanup failure after publication reports `FFmpegError` and preserves the
   published output.
7. `test_temp_workspace_creation_failures_are_classified` — workspace
   creation errors classify into `DiskSpaceError`, `PermissionDeniedError`, or
   `FFmpegError` and invoke no FFmpeg.
8. Existing FFmpeg failure, timeout, symlink-output, publish-replace,
   collision, and validation tests continue to cover regression behavior.

Synchronization strategy:

- All tests use the controlled fake FFmpeg subprocess; the runner inspects and
  writes the output path at the exact point FFmpeg would open/write it.
- The public symlink test performs the malicious symlink replacement inside
  that runner window, not after execution.
- No arbitrary sleeps are used. The existing progress tests use deterministic
  event/callback barriers; the new security tests are fully deterministic.

## 7. Test commands and exact results

Focused security tests repeated five times:

```bash
for i in 1 2 3 4 5; do
  PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m pytest -q \
    -p no:cacheprovider tests/test_ffmpeg.py::TestFFmpegTemporaryOutputSecurity
done
```

Result: each run **10 passed** (five identical runs).

Complete FFmpeg module:

```bash
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m pytest -q \
  -p no:cacheprovider tests/test_ffmpeg.py
```

Result: **261 passed**.

FFmpeg validation integration:

```bash
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m pytest -q \
  -p no:cacheprovider tests/test_validation.py::TestFFmpegValidationIntegration
```

Result: **16 passed**.

FFmpeg integration/progress modules:

```bash
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m pytest -q \
  -p no:cacheprovider tests/test_ffmpeg_integration.py \
  tests/test_progress_integration.py tests/test_real_progress_integration.py
```

Result: **50 passed**.

Complete default suite:

```bash
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m pytest -q \
  -p no:cacheprovider
```

Result: **1592 passed, 11 skipped, 0 failed**. Skips are the 3 existing
opt-in network tests and 8 existing opt-in packaging installation tests.
Packaging tests were not otherwise affected.

Other checks:

- `git diff --check` — clean.
- `python -m pip check` — `No broken requirements found.`
- `py_compile` on modified Python files — success.
- The configured `ruff` tool is not installed in `.venv` or on `PATH`.
- Local execution was macOS-only; Windows/Linux runtime verification depends
  on CI (the existing workflow runs on main pushes and pull requests; push to
  `release/0.1.0` does not trigger a new matrix run).

## 8. Remaining limitations and threat-model boundaries

- Private-directory contents are protected on POSIX by `0700` mode; a writer
  who can rename the private directory entry in the parent directory can still
  redirect path resolution at the directory-entry level unless the parent is
  sticky/permission-protected.
- Windows ACL behavior is inherited from the parent directory; POSIX `0700`
  semantics do not apply.
- Network/FUSE filesystems may not enforce local permission or exclusive
  creation semantics reliably.
- Same-user processes are inside the threat boundary (they can access all
  user-owned files).
- On hard process crash (`SIGKILL`/`os._exit`), cleanup handlers cannot run;
  a hidden workspace can remain. Normal failure, timeout, interruption, and
  `SystemExit` paths are covered.
- Progress callbacks report the private temporary output pathname during
  processing; final `ProcessedMedia.path` remains the published output path.
- Failure cleanup diagnostics are available through exception notes; the
  existing CLI concise error printer does not display notes.

## 9. Required follow-up

No follow-up is required for the tested S1 threat model. Optional future
hardening: directory-entry identity pinning on POSIX via directory file
descriptors, explicit Windows ACL hardening, stale-workspace cleanup after
hard crashes, and Windows/Linux CI verification of the security tests.
