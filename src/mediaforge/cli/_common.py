"""Shared helpers for MediaForge command-line commands.

This module contains argument validators and small formatting helpers used
by the CLI layer. It does not contain media processing or download logic;
all such work is delegated to the existing library modules.
"""

from __future__ import annotations

import argparse
import math

EXIT_SUCCESS = 0
"""Exit code for a successful command."""

EXIT_ERROR = 1
"""Exit code for an expected MediaForge domain or operational failure."""

EXIT_INTERRUPTED = 130
"""Exit code used when the user interrupts a command."""

SUPPORTED_PROCESSING_CONTAINERS = ("mp4", "mkv")


def positive_timeout(value: str) -> float:
    """Validate an argparse timeout value as a positive finite number."""
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError(
            f"invalid timeout {value!r}: expected a positive finite number"
        ) from exc
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError(
            f"invalid timeout {value!r}: expected a positive finite number"
        )
    return number


def processing_container(value: str) -> str:
    """Validate an argparse processing container value."""
    normalized = value.strip().lower().lstrip(".")
    if normalized not in SUPPORTED_PROCESSING_CONTAINERS:
        supported = ", ".join(SUPPORTED_PROCESSING_CONTAINERS)
        raise argparse.ArgumentTypeError(
            f"unsupported container {value!r}: choose from {supported}"
        )
    return normalized


def format_size(size_bytes: int | None) -> str:
    """Return a human-readable binary size label."""
    if size_bytes is None:
        return "unknown"
    if size_bytes < 1024:
        return f"{size_bytes} B"
    value = float(size_bytes)
    for unit in ("KiB", "MiB", "GiB", "TiB", "PiB"):
        value /= 1024.0
        if value < 1024.0 or unit == "PiB":
            return f"{value:.1f} {unit}"
    return f"{value:.1f} PiB"


def format_duration(seconds: float | None) -> str | None:
    """Return an ``H:MM:SS`` or ``M:SS`` label, or ``None`` when unknown."""
    if seconds is None:
        return None
    total_seconds = int(seconds)
    hours, remainder = divmod(total_seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def operation_label(operation: str) -> str:
    """Return a user-facing label for a processing operation."""
    return {
        "merge": "Merged",
        "remux": "Remuxed",
        "none": "Validated",
    }.get(operation, "Processed")
