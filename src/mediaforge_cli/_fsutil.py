"""Shared private filesystem error and safe-name helpers.

Domain modules keep their own exception classes and messages; this module
centralizes the OS-error classification that must stay consistent across
download, FFmpeg, and validation workflows.
"""

from __future__ import annotations

import errno
from pathlib import Path

from mediaforge_cli._diagnostics import clean_message
from mediaforge_cli.errors import DiskSpaceError, PermissionDeniedError
from mediaforge_cli.filenames import DEFAULT_FILENAME_STEM, sanitize_filename

DISK_ERRNOS = frozenset(
    {errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)}
)
PERMISSION_ERRNOS = frozenset(
    {errno.EACCES, errno.EPERM, getattr(errno, "EROFS", errno.EACCES)}
)
# Windows: ERROR_HANDLE_DISK_FULL, ERROR_DISK_FULL, ERROR_DISK_QUOTA_EXCEEDED.
DISK_WINERRORS = frozenset({39, 112, 1295})
# Windows: ERROR_ACCESS_DENIED, ERROR_SHARING_VIOLATION, ERROR_LOCK_VIOLATION.
PERMISSION_WINERRORS = frozenset({5, 32, 33})

DISK_PATTERNS = (
    "no space left on device",
    "disk quota exceeded",
    "not enough disk space",
    "insufficient disk space",
    "not enough space",
    "disk full",
    "no space available",
)
PERMISSION_PATTERNS = (
    "permission denied",
    "operation not permitted",
    "read-only file system",
    "read only file system",
    "access is denied",
    "cannot write file",
    "failed to write",
)


def os_error_kind(
    exc: OSError,
) -> type[DiskSpaceError] | type[PermissionDeniedError] | None:
    """Classify an OS error as disk-space or permission failure, if known."""
    code = getattr(exc, "errno", None)
    winerror = getattr(exc, "winerror", None)
    message = clean_message(str(exc)).lower()
    if (
        code in DISK_ERRNOS
        or winerror in DISK_WINERRORS
        or any(pattern in message for pattern in DISK_PATTERNS)
    ):
        return DiskSpaceError
    if (
        code in PERMISSION_ERRNOS
        or winerror in PERMISSION_WINERRORS
        or any(pattern in message for pattern in PERMISSION_PATTERNS)
    ):
        return PermissionDeniedError
    return None


def numbered_safe_stem(
    stem: str,
    index: int,
    max_bytes: int,
) -> str | None:
    """Return a sanitized numbered stem within ``max_bytes``, or ``None``."""
    numbering = "" if index == 0 else f" ({index})"
    available = max_bytes - len(numbering.encode("utf-8"))
    if available <= 0:
        return None
    safe_stem = sanitize_filename(
        stem,
        fallback=DEFAULT_FILENAME_STEM,
        max_bytes=available,
    )
    return f"{safe_stem}{numbering}"


def remove_owned_file(path: Path) -> list[OSError]:
    """Unlink an owned file, returning any cleanup errors."""
    try:
        path.unlink()
    except FileNotFoundError:
        return []
    except OSError as exc:
        return [exc]
    return []
