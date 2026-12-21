"""Shared private diagnostic and error-classification helpers.

This module holds small, genuinely shared primitives used by multiple
mediaforge-cli domain layers. Domain-specific exception mapping and public APIs
remain in their respective modules.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterator

from mediaforge_cli._redact import redact_exception_chain_in_place, redact_sensitive_text

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
DEFAULT_MESSAGE_DIAGNOSTIC_LIMIT = 2000

# Shared "the source redirected us elsewhere" classification used by extraction
# and downloading. Some extractors treat a redirect away from the requested
# media page as fatal and report both possible causes in one message, which is
# accurate but ambiguous: the media may be gone, or it may be restricted to
# signed-in viewers. MediaForge keeps the extractor's wording and adds the
# mechanism so the failure is not mistaken for a tool defect.
REDIRECT_PATTERNS = ("redirection detected",)

REDIRECT_DETAIL = (
    "the source redirected the request to a different page instead of serving the "
    "requested media, which usually means it was removed, made private, or is only "
    "available to signed-in viewers"
)

# Shared network failure classification used by extraction and downloading.
NETWORK_PATTERNS = (
    "unable to download video data",
    "unable to download webpage",
    "unable to download api page",
    "unable to download",
    "unable to connect",
    "failed to resolve",
    "connection refused",
    "connection reset",
    "connection aborted",
    "connection timed out",
    "remote end closed connection",
    "reset by peer",
    "broken pipe",
    "timed out",
    "timeout",
    "temporary failure in name resolution",
    "name or service not known",
    "nodename nor servname",
    "getaddrinfo",
    "getaddrinfo failed",
    "network is unreachable",
    "no route to host",
    "certificate verify failed",
    "ssl:",
    "proxy",
    "too many requests",
    "rate limit",
    "rate-limit",
    "throttled",
    "http error 429",
    "http error 500",
    "http error 502",
    "http error 503",
    "http error 504",
    "http error 5",
    "bad gateway",
    "service unavailable",
    "server error",
)


def strip_ansi(text: str) -> str:
    """Remove ANSI escape sequences from diagnostic text."""
    return _ANSI_ESCAPE_RE.sub("", text)


def iter_exception_chain(exc: BaseException) -> Iterator[BaseException]:
    """Yield an exception and its safe, seen-filtered related chain."""
    seen: set[int] = set()
    stack: list[BaseException] = [exc]
    while stack:
        current = stack.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        yield current

        related: list[BaseException] = []
        exc_info = getattr(current, "exc_info", None)
        if (
            isinstance(exc_info, tuple)
            and len(exc_info) >= 2
            and isinstance(exc_info[1], BaseException)
        ):
            related.append(exc_info[1])
        cause_attr = getattr(current, "cause", None)
        if isinstance(cause_attr, BaseException):
            related.append(cause_attr)
        if current.__cause__ is not None:
            related.append(current.__cause__)
        if current.__context__ is not None:
            related.append(current.__context__)
        stack.extend(reversed(related))


def clean_message(message: str) -> str:
    """Normalize, unredact, and redact one exception/error message."""
    cleaned = strip_ansi(message)
    cleaned = " ".join(cleaned.split())
    if cleaned.upper().startswith("ERROR:"):
        cleaned = cleaned[len("ERROR:") :].strip()
    return redact_sensitive_text(cleaned)


def collect_messages(chain: list[BaseException]) -> list[str]:
    """Collect unique cleaned messages from an exception chain."""
    messages: list[str] = []
    for item in chain:
        raw = str(item)
        if not raw.strip():
            continue
        cleaned = clean_message(raw)
        if cleaned and cleaned not in messages:
            messages.append(cleaned)
    return messages


def clean_diagnostic(
    text: str,
    limit: int = DEFAULT_MESSAGE_DIAGNOSTIC_LIMIT,
) -> str:
    """Normalize, redact, and head/tail-truncate a diagnostic block."""
    cleaned = strip_ansi(text)
    lines = [" ".join(line.split()) for line in cleaned.splitlines() if line.strip()]
    result = redact_sensitive_text("\n".join(lines))
    if len(result) > limit:
        marker = "\n... [truncated] ...\n"
        available = limit - len(marker)
        head = available // 2
        tail = available - head
        result = result[:head].rstrip() + marker + result[-tail:].lstrip()
    return result


def coerce_text(value: object) -> str:
    """Decode subprocess/diagnostic text consistently."""
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def coerce_optional_text(value: object) -> str | None:
    """Return stripped non-empty text or ``None`` for optional fields."""
    if isinstance(value, str):
        cleaned = value.strip()
        return cleaned or None
    return None


def coerce_positive_float(value: object) -> float | None:
    """Return a finite positive float or ``None`` for optional numeric fields."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number) or number <= 0:
        return None
    return number


def validate_timeout(timeout: object) -> float | None:
    """Validate an optional positive finite timeout in seconds."""
    if timeout is None:
        return None
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise TypeError("timeout must be a positive number or None")
    try:
        value = float(timeout)
    except OverflowError as exc:
        raise ValueError("timeout must be positive and finite") from exc
    if not math.isfinite(value) or value <= 0:
        raise ValueError("timeout must be positive and finite")
    return value


def codec_expectation(codec: str | None) -> bool | None:
    """Convert a codec string into a stream-presence expectation."""
    if codec is None:
        return None
    normalized = codec.strip().lower()
    if not normalized:
        return None
    return normalized != "none"


def codec_name_expectation(codec: str | None) -> str | None:
    """Normalize a codec name for an explicit expectation, when present."""
    if codec is None:
        return None
    normalized = codec.strip().lower()
    return normalized or None


def cleanup_error_text(
    error: BaseException,
    *,
    diagnostic_limit: int | None = None,
) -> str:
    """Return a redacted cleanup error description."""
    redact_exception_chain_in_place(error)
    if diagnostic_limit is None:
        return clean_message(str(error)) or type(error).__name__
    detail = clean_diagnostic(str(error), diagnostic_limit)
    return " ".join(detail.split()) or type(error).__name__


def cleanup_note_text(
    error: BaseException,
    *,
    diagnostic_limit: int | None = None,
) -> str:
    """Return a redacted cleanup note for an exception."""
    return f"Cleanup failed: {cleanup_error_text(error, diagnostic_limit=diagnostic_limit)}"


def add_cleanup_notes(
    exc: BaseException,
    cleanup_errors: list[OSError],
    *,
    diagnostic_limit: int | None = None,
) -> None:
    """Attach redacted cleanup failure notes to an exception best-effort."""
    for cleanup_error in cleanup_errors:
        try:
            exc.add_note(
                cleanup_note_text(
                    cleanup_error,
                    diagnostic_limit=diagnostic_limit,
                )
            )
        except Exception:
            pass
