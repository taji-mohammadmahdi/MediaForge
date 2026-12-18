# B2 — FFmpeg Output File Permissions Fix Report

## 1. Confirmed root cause

The FFmpeg processing pipeline created its temporary media file with
`tempfile.mkstemp`. On POSIX, `mkstemp` creates the file with mode `0600`,
independent of the user's `umask`. FFmpeg then wrote into that existing file,
and FFprobe validation inspected it before publication. Publication replaces a
separately reserved destination placeholder inode with the temporary inode via
`os.replace`, so the published output inherited the temporary file's `0600`
mode instead of the normal `0666` filtered by the current `umask`.

Both publication paths were affected:

- Same-filesystem publication replaced the placeholder with the `0600`
  temporary file from the private workspace.
- Cross-filesystem publication copied into a staging file created with
  `tempfile.mkstemp` (also `0600`) and replaced the placeholder with that
  staging inode.

The destination placeholder itself was created with mode `0o666`, so the
kernel did apply the current `umask` to it, but that inode was discarded by
`os.replace`. The restrictive mode was therefore inherited from the
`mkstemp`-created source inode, not from the destination placeholder.

The downloader path (D1) was also inspected: downloaded files are created
normally by yt-dlp/OS file creation and already receive normal
umask-derived or platform-ACL permissions; `os.replace` preserves those.
No downloader changes were needed.

## 2. Previous and corrected permission behavior

Previous behavior on POSIX:

- Private workspace root/workspace: `0700`.
- Temporary media created by `mkstemp`: `0600` during FFmpeg and validation.
- Destination placeholder created with `0o666` filtered by `umask`, but
  replaced and its permissions lost.
- Published output: `0600` regardless of the user's `umask`.

Corrected behavior on POSIX:

- Private workspace root/workspace remain `0700`.
- Temporary media remains `0600` while FFmpeg is writing and while FFprobe
  validation runs.
- The destination placeholder is created with mode `0o666`; the kernel applies
  the current `umask` to that new inode.
- After validation succeeds and the final destination name is reserved, the
  placeholder's effective mode is transferred to the validated source inode
  (same-filesystem temporary file or cross-filesystem staging file) before
  atomic `os.replace`.
- Published output receives mode `0o666 & ~umask` (for example `0644` under
  umask `022`, `0600` under umask `077`, `0664` under umask `002`).
- Existing files keep their original mode and contents; only the newly
  published output receives the calculated mode.

## 3. How the intended mode is calculated

No hardcoded mode and no process-wide umask query are used. The implementation
uses the kernel's own umask application to the exclusive destination
placeholder:

1. `_publish_output()` reserves the collision-free destination name with
   `os.open(candidate, O_CREAT | O_EXCL | O_WRONLY, 0o666)`.
2. Immediately after creation, `os.fstat(file_descriptor).st_mode` is read and
   reduced with `stat.S_IMODE()` to obtain the exact permission bits the
   operating system assigned to that file under the current process umask
   (and any destination-directory default ACL mode mask).
3. That mode is applied to the validated source inode with
   `_apply_publication_mode()`:
   - On POSIX, the source is opened with `O_RDONLY | O_NOFOLLOW`, verified as a
     regular file (and, for cross-filesystem staging, checked against its
     expected `(st_dev, st_ino, st_size)` identity), and changed with
     `os.fchmod(file_descriptor, mode)`.
   - On Windows (`os.name == "nt"`), mode transfer is intentionally skipped.
4. The existing identity verification and atomic `os.replace()` then publish
   the source inode at the reserved destination name.

This gives `0o666 & ~umask` on POSIX without reading or mutating the process
umask. Using `fchmod` on an opened, verified file descriptor avoids a
path-following `chmod` race against staging-file replacement; the existing
staging identity check is still performed immediately before `os.replace`.

## 4. Why the implementation has no process-wide umask race

Python's `os.umask()` getter convention requires setting the umask, which is
process-wide state and would race with other threads creating files.
This implementation never calls `os.umask()`. Instead it:

- lets the kernel apply the current umask while creating the exclusive
  destination placeholder;
- reads the placeholder's resulting mode with `fstat`;
- uses `fchmod` on the validated source inode before publication.

Concurrent FFmpeg operations each reserve their own placeholder and read its
mode, so each operation observes the process umask as applied by the kernel to
its own placeholder without changing any global process state. Regression
tests explicitly monkeypatch `os.umask` to fail during publication to prove
the implementation neither queries nor changes it.

## 5. Same-filesystem and cross-filesystem behavior

- **Same-filesystem:** the validated `.mediaforge-*.{mp4|mkv}` file inside the
  private workspace remains `0600` during FFmpeg and validation. After
  validation and placeholder reservation, `_apply_publication_mode()` applies
  the placeholder-derived mode to the private temporary inode, then
  `_verify_temp_output`/staged identity rules and `os.replace()` publish it
  atomically. On failure, the placeholder and private workspace are cleaned;
  no output is published.
- **Cross-filesystem:** `_stage_output_for_publication()` still creates the
  staging file with `mkstemp` (`0600`), copies and validates the complete
  content, records its identity, and verifies size. `_publish_output()` then
  reserves the destination placeholder, applies the placeholder-derived mode
  to the staging inode through `_apply_publication_mode()` (identity-checked,
  `O_NOFOLLOW`), re-verifies staging identity, and atomically replaces the
  placeholder. Staging, placeholder, and workspace cleanup remain
  operation-scoped on failure.
- **Privacy while processing:** the private root/workspace remain `0700`; the
  temporary media file and staging copy remain `0600` while FFmpeg is writing
  and while validation runs. The final mode is applied only after validation
  succeeds and a destination placeholder exists.

## 6. Windows behavior and limitations

On Windows, POSIX mode and umask semantics do not apply directly. The
implementation skips `fchmod`/mode transfer and relies on the platform ACL
model:

- Same-filesystem publication moves the temporary file created inside the
  private workspace, so the published file retains the ACL inherited when
  that temporary file was created (normally the per-user temporary-directory
  ACL).
- Cross-filesystem publication creates the staging file in the destination
  directory, so its inherited ACL comes from the destination directory and is
  retained by the published file.
- No explicit Windows ACL copying, verification, or rewriting is attempted
  because Python's standard library provides no portable ACL API and adding an
  external dependency was out of scope.

Local verification was macOS-only; Windows ACL behavior and path behavior
remain dependent on the CI Windows matrix when triggered. POSIX permission
tests are skipped on non-POSIX platforms rather than asserting POSIX mode bits
on Windows.

## 7. Files created and modified

Created:

- `B2_OUTPUT_PERMISSION_FIX_REPORT.md` — this report.

Modified:

- `src/mediaforge/ffmpeg.py` — added `_apply_publication_mode()`; reads the
  placeholder's effective mode with `fstat` and applies it to the validated
  source via descriptor-based `fchmod` before atomic publication; preserves
  S1 workspace isolation, staging identity checks, exclusive reservation,
  cleanup diagnostics, and exception mapping.
- `tests/test_ffmpeg.py` — added `TestFFmpegOutputPermissions` with 18
  deterministic permission regression cases; existing S1 security tests
  continue to run unchanged in behavior.
- `README.md` — documented umask-derived published permissions and privacy of
  temporary artifacts during processing.

No changes were made to `src/mediaforge/downloader.py`, validation behavior,
CLI, packaging, dependencies, `pyproject.toml`, or unrelated modules.

## 8. Tests and exact results

New `tests/test_ffmpeg.py::TestFFmpegOutputPermissions` (18 collected cases):

- POSIX same-filesystem publication across umask values `022`, `077`, `002`,
  `000`, and `027`, asserting normal `0666 & ~umask` modes, private workspace
  (`0700`) and temporary media (`0600`) during FFmpeg, no output before
  publication, final mode, cleanup, and restored process umask.
- POSIX cross-filesystem staging publication across the same five umask
  values, asserting temporary media remains `0600`, staging file receives
  the expected mode before atomic replace, final output receives the expected
  mode, and no staging/workspace artifacts remain.
- Temporary media/workspace remain restrictive through validation and final
  mode is applied only after validation succeeds.
- Validation failure under permissive umask publishes no output; FFmpeg
  failure under permissive umask publishes no output.
- Permission-update failure (`fchmod` `EACCES` and `EIO`) maps to
  `PermissionDeniedError`/`FFmpegError`, cleans placeholder/workspace, and
  preserves unrelated files and sources.
- Collision handling preserves the existing file and its mode/content while
  the new collision-free output receives the expected umask mode.
- Publication does not call or change the process-wide `os.umask()`.
- Non-POSIX mode transfer is a no-op (`fchmod` not called).
- Existing S1/security tests continue to cover private workspace, public
  symlink/replacement attacks, failure/timeout cleanup, cleanup exception
  notes, cross-filesystem replace/copy failure cleanup, and staging identity
  replacement.

Tests run sequentially in isolated temporary directories; the umask helper
saves/restores the previous process umask in `finally` and asserts restoration
after each test. No arbitrary sleeps or concurrent umask mutation are used.

Exact local commands and results (macOS, current environment):

- Focused permission tests repeated five times:
  `tests/test_ffmpeg.py::TestFFmpegOutputPermissions` — **18 passed** on each
  of five runs.
- Complete FFmpeg module: `tests/test_ffmpeg.py` — **289 passed**.
- Relevant integration set:
  `tests/test_ffmpeg.py tests/test_validation.py tests/test_downloader.py
  tests/test_ffmpeg_integration.py tests/test_progress_integration.py
  tests/test_real_progress_integration.py` — **591 passed**.
- Complete default suite: **1620 passed, 11 skipped, 0 failed** (3 existing
  opt-in network skips, 8 existing opt-in packaging skips).
- `git diff --check` — clean.
- `python -m pip check` — `No broken requirements found.`
- `py_compile` for `src/mediaforge/ffmpeg.py` and `tests/test_ffmpeg.py` —
  success.
- Ruff is configured in `pyproject.toml` but is not installed in `.venv` or on
  `PATH`; no ruff run was possible locally.

## 9. Remaining limitations

- Windows has no POSIX mode/umask translation; same-filesystem published
  files retain the private workspace temp ACL, while cross-filesystem files
  retain the destination staging ACL. No explicit ACL copy or verification is
  implemented; Windows runtime verification depends on CI.
- On POSIX, only permission mode bits are transferred from the destination
  placeholder. Extended POSIX ACL entries, extended attributes, and group
  ownership beyond the temporary file's inherited values are not copied from
  the placeholder/destination directory.
- Filesystems that do not enforce POSIX mode/umask semantics (some
  network/FUSE/filesystem mounts) may not show `0666 & ~umask` behavior;
  S1's workspace permission assumptions are unchanged.
- The mode is applied immediately before atomic publication; if `fchmod`
  fails, the operation fails and cleans up without publishing. Existing
  destination placeholder/target races against a writer modifying the public
  output directory remain outside this fix.
- D1 downloader publication behavior was inspected but left unchanged; its
  files rely on yt-dlp/OS-created permissions and existing workspace rules.
