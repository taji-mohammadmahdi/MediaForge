# S1 — FFmpeg Temporary Output Symlink Race Security Report

> Follow-up status: sections 1–9 document the initial operation-private
> workspace mitigation. The parent-directory workspace replacement follow-up
> in section 10 supersedes the workspace location, guarantees, and limitations
> described there. Section 10 is authoritative for the current implementation.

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

## 10. Follow-up: parent-directory workspace replacement hardening

### 10.1 Original remaining limitation

The initial S1 mitigation moved FFmpeg's temporary output into a hidden
operation workspace created directly inside the public destination directory
with `tempfile.mkdtemp` and mode `0700`. Mode `0700` protects the workspace's
contents, not its directory entry. A principal with write permission on the
public destination directory could rename or replace the workspace entry
itself, redirecting path resolution at the directory-entry level. Section 5
explicitly recorded this as a remaining limitation.

### 10.2 Attack scenario and practical exploitability

Attack against the initial S1 layout:

1. MediaForge creates `output/.mediaforge-W/` (mode `0700`) and
   `output/.mediaforge-W/.mediaforge-T.mp4`.
2. An attacker with write and search permission on `output/` renames
   `.mediaforge-W` even though the workspace itself is `0700`; renaming a
   directory entry requires permission on the parent directory, not on the
   entry itself.
3. The attacker creates a replacement directory or symlink at
   `output/.mediaforge-W` whose `.mediaforge-T.mp4` is a symlink to a victim
   file writable by the MediaForge user.
4. FFmpeg opens the public pathname and follows the attacker's symlink,
   truncating or overwriting the victim. The race window is between workspace
   /temp creation and FFmpeg's open; post-execution checks are too late.

Practical exploitability:

- **Other users with output-directory write access:** genuinely exploitable
  on POSIX when the public output directory is writable by other users and is
  not sticky, or when the attacker is the directory owner (sticky-bit
  semantics exempt the directory owner). On a sticky directory, other users
  cannot rename entries they do not own; the public output directory is often
  not sticky.
- **Windows:** another principal with sufficient delete/rename-child
  permissions on the output directory can replace the workspace entry
  similarly; symlink or reparse-point creation may depend on privileges or
  Developer Mode, while renaming a directory and planting a replacement
  directory depends on the directory ACL.
- **Same-user processes:** inside the threat boundary; they can access and
  rename all user-owned entries regardless of `0700`.
- **Elevated/root/administrator principals:** trusted; they can override
  directory permissions and ownership.
- **Attacker controlling the parent directory:** can rename entries in that
  parent unless its own permissions or sticky bit prevent it; this is the
  general parent-directory trust assumption.

The previous mitigation did not eliminate this limitation; it only protected
entries inside the workspace after the workspace entry itself was resolved.

### 10.3 Selected mitigation and rationale

Implemented in `src/mediaforge/ffmpeg.py`:

1. **Trusted private temporary base:** `_trusted_temp_base()` resolves
   `tempfile.gettempdir()`. On POSIX it verifies that the base is a directory,
   is writable/searchable by the current user, and is protected from other
   users by either:
   - ownership by the current effective user with no group/other write bits,
     or with the sticky bit set; or
   - ownership by root (uid 0) with the sticky bit set (normal `/tmp`/`/var/tmp`
     configuration).

   An unprotected base raises `PermissionDeniedError` rather than silently
   weakening the guarantee. On Windows it resolves the base and relies on the
   operating system's per-user temporary-directory ACLs (no explicit ACL
   rewrite is performed).

2. **Operation-private private root and workspace:** `_create_temp_workspace()`
   creates an operation root `.mediaforge-*` inside the trusted base with
   exclusive `mkdtemp`, then creates the workspace `.mediaforge-*` inside that
   root. On POSIX both directories are `chmod 0700` and verified with `lstat`
   as non-symlink directories owned by the current effective user with no
   group/other permission bits. Partial creation/verification failures remove
   only the created root tree and attach cleanup diagnostics to the original
   exception.

3. **FFmpeg and FFprobe remain pathname-based but inside the protected tree:**
   the temporary file `.mediaforge-*.{mp4|mkv}` is created with `mkstemp` inside
   the workspace, and FFmpeg/FFprobe receive its absolute path under the
   private root. Neither the operation root nor the workspace is an entry in
   the public output directory.

4. **Publication:** `_same_filesystem()` compares the private workspace and
   destination filesystem. When they are the same, the existing exclusive
   placeholder plus atomic `os.replace` publication is preserved. When they
   differ, `_stage_output_for_publication()` copies the validated output into
   an exclusively created `.mediaforge-stage-*.{container}` staging file in the
   destination directory, checks the copied size against the validated size,
   records `(st_dev, st_ino, st_size)`, and verifies the staging entry's
   identity before and immediately before `os.replace`. Staging, placeholder,
   and private workspace cleanup are attempted on failures with diagnostics.

5. **Operation-scoped cleanup:** `_cleanup_temp_workspace()` removes only the
   operation root tree under the trusted temporary base. Failure-path cleanup
   also removes only the owned staging file; unrelated public entries and
   source files are preserved.

Why this prevents the directory-entry attack under the stated boundary: an
attacker with write access to the public output directory has no entry for
either the operation root or the workspace in that directory and cannot
traverse the private base/root permissions to rename or replace them. Symlinks
or replacement directories planted in the public output directory are separate
entries and cannot affect FFmpeg's output pathname resolution. The attack now
requires write access to the trusted temporary base (or the private root),
which is a different and narrower capability than output-directory write
access.

### 10.4 D1 downloader workspace assessment

The D1 implementation (`downloader._create_download_workspace`) creates its
workspace directly inside the public output directory with `tempfile.mkdtemp`
and does not apply a restrictive mode or use a protected parent. Its workspace
entry remains vulnerable to the same parent-directory replacement threat.
Because D1 was out of scope and was not a safer reusable mechanism for this
specific threat, it was left unchanged; only the FFmpeg module was hardened.

### 10.5 Platform-specific security behavior and verification status

- **macOS:** `tempfile.gettempdir()` is a per-user directory under
  `/var/folders/.../T` (mode `0700`, owned by the user). Local macOS tests
  verified base acceptance, root/workspace mode `0700`, ownership, staging,
  cleanup, and the directory-entry redirection scenarios. Real macOS
  temporary-directory and POSIX permission semantics were exercised locally.
  Tests run as the single test user; another-principal capability is simulated
  by performing attacker operations limited to the public output directory
  during the FFmpeg open window, while POSIX `0700`/ownership/base-sticky
  assertions establish the cross-user boundary without requiring a second OS
  user or elevated privileges.
- **Linux:** the same POSIX logic accepts normal root-owned sticky `/tmp`
  (`1777`) or a private/sticky user temporary directory, and rejects
  unprotected shared bases. Linux runtime verification was not executed
  locally; the POSIX-specific tests run under CI when the workflow is
  triggered.
- **Windows:** no POSIX mode/ownership checks are applied (`os.name == "nt"`).
  Workspaces are created inside the resolved Windows temporary directory with
  inherited ACLs; protection from other users depends on the default per-user
  `%TEMP%`/`%TMP%` ACL. No explicit Windows ACL inspection or rewriting is
  implemented because Python's standard library provides no portable ACL API.
  Windows-specific runtime and ACL verification was not possible locally;
  generic placement, redirection, cleanup, and cross-filesystem tests are
  written to run on Windows when CI is triggered, while POSIX permission tests
  skip there. Local tests cannot prove Windows ACL behavior.

### 10.6 Exact guarantees and assumptions

Guarantees under the stated threat model:

- FFmpeg temporary output is created inside an operation workspace under a
  trusted private temporary root, not directly in the public output directory.
- On POSIX, the temporary base is checked to be per-user protected or sticky
  root-owned, and the operation root and workspace are created exclusively,
  set to `0700`, and verified as current-user owned, non-symlink directories;
  otherwise the operation fails closed with `PermissionDeniedError`.
- On Windows, the root/workspace inherit the temporary base ACLs; no POSIX
  mode guarantee is claimed.
- Another unprivileged user with write access to the public output directory
  cannot rename or replace the workspace through that directory; planting a
  symlink or replacement directory in the public output directory does not
  redirect FFmpeg's write or validation read path.
- Same-filesystem publication remains atomic via `os.replace`; cross-filesystem
  publication stages a complete copy in the destination directory, verifies
  its size and identity, and publishes atomically via `os.replace`.
- Validation occurs before publication; existing unrelated files, collision
  naming, source preservation, exception classification, public APIs, CLI
  behavior, and ownership-scoped cleanup are preserved.
- Failure, timeout, validation failure, publication failure, staging failure,
  and interruption clean up owned workspace/staging/placeholder artifacts;
  cleanup errors preserve the original failure and add diagnostics.

Assumptions and boundaries:

- Protection depends on the operating system enforcing POSIX ownership, mode,
  and sticky-bit semantics (or Windows ACLs) on the local filesystem. Network
  or FUSE filesystems may implement weaker semantics.
- POSIX verification trusts the temporary base path and its ancestors as
  configured by the OS/user. If `TMPDIR` points to an unprotected shared
  directory, the operation rejects it; an attacker controlling the temporary
  base or an ancestor directory outside the verified conditions can still
  rename entries.
- Windows security depends on inherited per-user temporary-directory ACLs;
  a redirected/shared temp directory with broad ACLs weakens the boundary.
- Processes running as the same user, and root/administrator/elevated
  principals, are outside the protection boundary.
- On hard process crash (`SIGKILL`/`os._exit`), cleanup handlers cannot run;
  an operation root can remain under the system temporary directory. No stale
  reaper was added.
- Cross-filesystem staging necessarily creates a staging entry in the public
  output directory. A writer with output-directory access can attempt to race
  that staging entry; the implementation checks size and identity before and
  immediately before `os.replace`, but the final pathname lookup-to-rename
  window cannot be eliminated portably with `rename` while the file is a path.
  FFmpeg's temporary output redirection is already prevented before staging.
- Existing public-directory publication races against a writer able to modify
  the destination directory itself (for example, replacing the collision
  placeholder or target name) are unchanged and outside this follow-up.
- Progress callbacks now expose temporary paths under the system temporary
  directory during processing; returned `ProcessedMedia.path` remains the
  published destination path.

### 10.7 Tests, synchronization, and exact results

New and updated coverage in `tests/test_ffmpeg.py::TestFFmpegTemporaryOutputSecurity`
(20 collected cases):

- Workspace placement under the injected trusted private temporary base, with
  `0700`/owner assertions for the operation root and workspace on POSIX, temp
  file permissions, absence of `.mediaforge-*` entries in the public output
  directory, and cleanup.
- Public-directory symlink planted at the temporary filename during the
  controlled FFmpeg open/write window; victim and unrelated user file remain
  unchanged and final output is correct.
- Public-directory replacement workspace symlink planted at the workspace name
  with a nested temporary symlink to a victim; original workspace path remains
  unaffected and output is correct.
- POSIX rejection of an unprotected world-writable non-sticky temporary base;
  chmod failure classification and cleanup; workspace creation failure cleaning
  the private root.
- Validation failure, FFmpeg failure, and timeout cleanup preserving unrelated
  public entries and sources; cleanup failure preserving original exception and
  adding notes, and success-path cleanup failure reporting `FFmpegError` while
  keeping published output.
- Cross-filesystem staging publication with recorded staging path inside the
  destination directory, atomic replace, staging/workspace cleanup, replace
  failure classification (`ENOSPC`, `EACCES`, `EIO`), copy failure cleanup,
  and replacement-of-staging identity rejection.
- Existing path assertions in `tests/test_validation.py` were updated for the
  new private-root/workspace layout.

Synchronization uses the existing fake FFmpeg runner and monkeypatched
`subprocess.run`/`Popen` hooks to plant links and write output inside the
exact FFmpeg open/write window. Cross-filesystem behavior is selected by
monkeypatching `_same_filesystem`; no sleeps are used. POSIX permission tests
skip on non-POSIX platforms only where permission semantics genuinely differ.

Exact local command results (macOS, current environment):

- Focused security class repeated five times:
  `tests/test_ffmpeg.py::TestFFmpegTemporaryOutputSecurity` — **20 passed**
  on each of five runs.
- Complete FFmpeg module: `tests/test_ffmpeg.py` plus
  `tests/test_validation.py::TestFFmpegValidationIntegration` — **287 passed**.
- Validation and end-to-end modules:
  `tests/test_validation.py tests/test_end_to_end.py` — **157 passed**.
- FFmpeg/progress integration modules:
  `tests/test_ffmpeg_integration.py tests/test_progress_integration.py
  tests/test_real_progress_integration.py` — **50 passed**.
- Complete default suite: **1602 passed, 11 skipped, 0 failed** (the 11 skips
  are the existing 3 opt-in network tests and 8 opt-in packaging tests).
- `git diff --check` — clean.
- `python -m pip check` — `No broken requirements found.`
- `py_compile` on `src/mediaforge/ffmpeg.py`, `tests/test_ffmpeg.py`, and
  `tests/test_validation.py` — success.
- Ruff is configured in `pyproject.toml` but is not installed in `.venv` or
  available on `PATH`; no ruff run was possible locally.

### 10.8 Remaining limitations

- The guarantee is for other unprivileged users without access to the trusted
  temporary base/private root; same-user processes and root/administrator
  principals remain inside or above the boundary.
- POSIX protection assumes local filesystem permission/sticky enforcement and
  a trusted temporary base/ancestor path; FUSE/network filesystems may weaken
  it.
- Windows relies on inherited per-user temporary ACLs; no explicit ACL
  hardening, inspection, or local verification was performed.
- Hard-crash leftovers in the system temporary directory are not reaped.
- Cross-filesystem publication has a residual staging-path race at the final
  identity-check-to-`os.replace` boundary for an attacker with write access to
  the public output directory; FFmpeg temporary-output redirection itself is
  prevented before that stage.
- Existing destination-name collision and placeholder races against a writer
  modifying the public output directory are unchanged and outside this
  follow-up; D1 downloader workspace handling is unchanged.
