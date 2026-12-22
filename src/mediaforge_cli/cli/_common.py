"""Shared helpers for mediaforge-cli command-line commands.

This module contains argument validators and small formatting helpers used
by the CLI layer. It does not contain media processing or download logic;
all such work is delegated to the existing library modules.
"""

from __future__ import annotations

import argparse
import math

from mediaforge_cli._network import validate_proxy_url
from mediaforge_cli.progress import format_bytes, format_duration as _format_duration

EXIT_SUCCESS = 0
"""Exit code for a successful command."""

EXIT_ERROR = 1
"""Exit code for an expected mediaforge-cli domain or operational failure."""

EXIT_INTERRUPTED = 130
"""Exit code used when the user interrupts a command."""

SUPPORTED_PROCESSING_CONTAINERS = ("mp4", "mkv")


def positive_timeout(value: str) -> float:
    """Validate an argparse timeout value as a positive finite number."""
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise argparse.ArgumentTypeError(
            f"invalid timeout {value!r}: expected a positive finite number"
        ) from exc
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError(
            f"invalid timeout {value!r}: expected a positive finite number"
        )
    return number


def non_negative_tolerance(value: str) -> float:
    """Validate an argparse tolerance value as a non-negative finite number."""
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise argparse.ArgumentTypeError(
            f"invalid tolerance {value!r}: expected a non-negative finite number"
        ) from exc
    if not math.isfinite(number) or number < 0:
        raise argparse.ArgumentTypeError(
            f"invalid tolerance {value!r}: expected a non-negative finite number"
        )
    return number


def proxy_url(value: str) -> str:
    """Validate an argparse proxy URL value."""
    try:
        validated = validate_proxy_url(value)
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc
    assert validated is not None
    return validated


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
    return format_bytes(size_bytes)


def format_duration(seconds: float | None) -> str | None:
    """Return an ``H:MM:SS`` or ``M:SS`` label, or ``None`` when unknown."""
    return _format_duration(seconds)


def operation_label(operation: str) -> str:
    """Return a user-facing label for a processing operation."""
    return {
        "merge": "Merged",
        "remux": "Remuxed",
        "none": "Validated",
    }.get(operation, "Processed")
