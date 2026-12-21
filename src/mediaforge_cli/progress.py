"""Terminal-independent progress reporting for mediaforge-cli.

This module defines the structured progress events emitted by mediaforge-cli's
download and FFmpeg layers, pure parsers that translate yt-dlp and FFmpeg
progress output into those events, and human-readable formatting helpers.
Nothing here writes to the terminal or depends on Rich; the CLI renders
these events on an interactive terminal.

Progress values are derived only from information actually reported by
yt-dlp or FFmpeg. Missing, malformed, negative, non-finite, or unavailable
values are represented as ``None`` instead of being fabricated.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from mediaforge_cli._redact import redact_sensitive_text

__all__ = [
    "DownloadProgress",
    "DownloadProgressCallback",
    "FFmpegProgressParser",
    "ProcessingProgress",
    "ProcessingProgressCallback",
    "ProgressBasis",
    "format_bytes",
    "format_duration",
    "format_eta",
    "format_percentage",
    "format_rate",
    "format_speed_multiplier",
    "parse_ytdlp_progress",
]

DownloadStatus = Literal["downloading", "finished", "error"]
ProcessingStatus = Literal["started", "progress", "finished"]
ProgressBasis = Literal["exact-bytes", "fragments", "estimated-bytes", "unknown"]
"""Which denominator an authoritative completion fraction can be derived from.

``"exact-bytes"``
    The downloader reported an exact total size in bytes.
``"fragments"``
    The downloader reported an exact completed/total fragment count.
``"estimated-bytes"``
    Only a byte-size estimate is available; the total may still change.
``"unknown"``
    No usable total is available.
"""

_OUT_TIME_RE = re.compile(
    r"^(?P<sign>-)?(?:(?P<hours>\d+):)?(?P<minutes>\d{1,2}):"
    r"(?P<seconds>\d{1,2}(?:\.\d+)?)$"
)


def _finite_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    if not math.isfinite(number):
        return None
    return number


def _non_negative_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    number = _finite_number(value)
    if number is None or number < 0:
        return None
    return int(number)


def _positive_int(value: object) -> int | None:
    number = _non_negative_int(value)
    if number is None or number <= 0:
        return None
    return number


def _positive_float(value: object) -> float | None:
    number = _finite_number(value)
    if number is None or number <= 0:
        return None
    return number


def _non_negative_float(value: object) -> float | None:
    number = _finite_number(value)
    if number is None or number < 0:
        return None
    return number


def _clamped_fraction(
    numerator: int | float | None,
    denominator: int | float | None,
) -> float | None:
    if numerator is None or denominator is None or denominator <= 0:
        return None
    if numerator <= 0:
        return 0.0
    if numerator >= denominator:
        return 1.0
    try:
        value = numerator / denominator
    except OverflowError:
        return None
    if not math.isfinite(value):
        return None
    return min(max(value, 0.0), 1.0)


def _non_empty_string(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return value
    return None


@dataclass(frozen=True, slots=True)
class DownloadProgress:
    """A normalized progress snapshot for one download operation.

    Attributes:
        status: ``"downloading"``, ``"finished"``, or ``"error"``.
        downloaded_bytes: Bytes written so far, when reported.
        total_bytes: Exact total size in bytes, when reported.
        total_bytes_estimate: Estimated total size in bytes, when reported.
        speed: Current transfer speed in bytes per second, when reported.
        eta: Estimated remaining download time in seconds, when reported.
        elapsed: Elapsed download time in seconds, when reported.
        filename: Final or temporary output filename, when reported.
        format_id: mediaforge-cli/yt-dlp format identifier being downloaded.
        title: Media title associated with the download, when reported.
        fragment_index: Current fragment number for segmented downloads.
        fragment_count: Total fragment count for segmented downloads.
        message: Error message for an ``"error"`` snapshot, when provided.
    """

    status: DownloadStatus
    downloaded_bytes: int | None = None
    total_bytes: int | None = None
    total_bytes_estimate: int | None = None
    speed: float | None = None
    eta: float | None = None
    elapsed: float | None = None
    filename: str | None = None
    format_id: str | None = None
    title: str | None = None
    fragment_index: int | None = None
    fragment_count: int | None = None
    message: str | None = None

    def __post_init__(self) -> None:
        if self.status not in ("downloading", "finished", "error"):
            raise ValueError(
                "DownloadProgress status must be 'downloading', 'finished', or 'error'"
            )
        for field_name in (
            "downloaded_bytes",
            "total_bytes",
            "total_bytes_estimate",
            "fragment_index",
            "fragment_count",
        ):
            value = getattr(self, field_name)
            if value is not None and (isinstance(value, bool) or not isinstance(value, int)):
                raise TypeError(f"DownloadProgress {field_name} must be an integer or None")
        for field_name in ("speed", "eta", "elapsed"):
            value = getattr(self, field_name)
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, (int, float))
            ):
                raise TypeError(f"DownloadProgress {field_name} must be a number or None")
        for field_name in ("filename", "format_id", "title", "message"):
            value = getattr(self, field_name)
            if value is not None and not isinstance(value, str):
                raise TypeError(f"DownloadProgress {field_name} must be a string or None")
            if value is not None:
                redacted = redact_sensitive_text(value)
                if redacted != value:
                    object.__setattr__(self, field_name, redacted)

    @property
    def expected_total_bytes(self) -> int | None:
        """Return the exact total size, falling back to a reported estimate."""
        if self.total_bytes is not None:
            return self.total_bytes
        return self.total_bytes_estimate

    @property
    def is_estimated_total(self) -> bool:
        """Whether the usable total size is only an estimate."""
        return self.total_bytes is None and self.total_bytes_estimate is not None

    @property
    def fragment_fraction(self) -> float | None:
        """Return completed fragments as a fraction, or ``None`` if unknown.

        ``fragment_index`` counts fragments the downloader has finished, so this
        ratio is exact when both counters were reported. It is the only
        authoritative completion measure for segmented downloads, whose byte
        totals can only be estimated.
        """
        if self.status != "downloading":
            return None
        index = self.fragment_index
        count = self.fragment_count
        if index is None or count is None or count <= 0:
            return None
        return _clamped_fraction(index, count)

    @property
    def progress_basis(self) -> ProgressBasis:
        """Return the most authoritative denominator available for completion.

        An exact byte total is preferred, then an exact fragment count. A byte
        estimate is reported as such because the downloader may revise it while
        the transfer runs, which can move a ratio derived from it in either
        direction.

        Returns ``"exact-bytes"`` for a finished download as well, because the
        downloader reports the final size as an exact total at that point.
        """
        if self.status == "finished":
            return "exact-bytes"
        if self.status != "downloading":
            return "unknown"
        if self.total_bytes is not None and self.total_bytes > 0:
            return "exact-bytes"
        if self.fragment_fraction is not None:
            return "fragments"
        if self.total_bytes_estimate is not None and self.total_bytes_estimate > 0:
            return "estimated-bytes"
        return "unknown"

    @property
    def fraction(self) -> float | None:
        """Return completed progress in ``[0, 1]``, or ``None`` if unknown.

        A finished download is complete regardless of whether a total size was
        reported. While downloading, a fraction is computed only when both the
        downloaded byte count and a usable total are available.

        This ratio is byte-based. When the only available total is an estimate
        the ratio follows that estimate, which the downloader may revise; use
        :attr:`progress_basis` (and :attr:`fragment_fraction` for segmented
        downloads) to present progress that does not move backwards with an
        estimate.
        """
        if self.status == "finished":
            return 1.0
        if self.status != "downloading":
            return None
        total = self.expected_total_bytes
        downloaded = self.downloaded_bytes
        if total is None or downloaded is None or total <= 0:
            return None
        return _clamped_fraction(downloaded, total)

    @property
    def percentage(self) -> float | None:
        """Return completed progress as a percentage, or ``None`` if unknown."""
        fraction = self.fraction
        if fraction is None:
            return None
        return fraction * 100.0

    @property
    def fragment_eta(self) -> float | None:
        """Return remaining time estimated from fragment progress, or ``None``.

        Derived from the elapsed time and the exact completed/total fragment
        counts, so it stays consistent with :attr:`fragment_fraction` instead of
        mixing a fragment-based percentage with a byte-estimate ETA. ``None``
        when the counters, the elapsed time, or a completed fragment are
        missing.
        """
        if self.status != "downloading":
            if self.status == "finished":
                return 0.0
            return None
        index = self.fragment_index
        count = self.fragment_count
        elapsed = self.elapsed
        if index is None or count is None or index <= 0 or count <= 0:
            return None
        if elapsed is None or elapsed <= 0:
            return None
        remaining = count - index
        if remaining <= 0:
            return 0.0
        try:
            eta = elapsed / index * remaining
        except (OverflowError, ZeroDivisionError):
            return None
        if not math.isfinite(eta) or eta < 0:
            return None
        return eta


@dataclass(frozen=True, slots=True)
class ProcessingProgress:
    """A normalized progress snapshot for FFmpeg media processing.

    Attributes:
        status: ``"started"``, ``"progress"``, or ``"finished"``.
        operation: The processing operation (``"merge"`` or ``"remux"``).
        out_time_seconds: Media time processed so far, when reported.
        duration_seconds: Known total media duration, when available.
        speed: FFmpeg processing speed multiplier (for example ``10.0`` for
            ten seconds of media per second of wall time), when reported.
        total_size_bytes: Bytes written to the temporary output, when
            reported by FFmpeg.
    """

    status: ProcessingStatus
    operation: str | None = None
    out_time_seconds: float | None = None
    duration_seconds: float | None = None
    speed: float | None = None
    total_size_bytes: int | None = None

    def __post_init__(self) -> None:
        if self.status not in ("started", "progress", "finished"):
            raise ValueError(
                "ProcessingProgress status must be 'started', 'progress', or 'finished'"
            )
        if self.operation is not None and not isinstance(self.operation, str):
            raise TypeError("ProcessingProgress operation must be a string or None")
        for field_name in (
            "out_time_seconds",
            "duration_seconds",
            "speed",
        ):
            value = getattr(self, field_name)
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, (int, float))
            ):
                raise TypeError(f"ProcessingProgress {field_name} must be a number or None")
        if self.total_size_bytes is not None and (
            isinstance(self.total_size_bytes, bool) or not isinstance(self.total_size_bytes, int)
        ):
            raise TypeError("ProcessingProgress total_size_bytes must be an integer or None")

    @property
    def fraction(self) -> float | None:
        """Return processed media progress in ``[0, 1]``, or ``None``.

        A finished processing operation is complete when the total media
        duration is known. Progress fractions require both the processed
        media time and a known total duration.
        """
        if self.status == "started":
            return None
        if self.status == "finished":
            if self.duration_seconds is not None and self.duration_seconds > 0:
                return 1.0
            return None
        if (
            self.out_time_seconds is None
            or self.duration_seconds is None
            or self.duration_seconds <= 0
        ):
            return None
        return _clamped_fraction(self.out_time_seconds, self.duration_seconds)

    @property
    def percentage(self) -> float | None:
        """Return processed media progress as a percentage, or ``None``."""
        fraction = self.fraction
        if fraction is None:
            return None
        return fraction * 100.0

    @property
    def remaining_seconds(self) -> float | None:
        """Return remaining media time in seconds, when it can be computed."""
        if self.status == "finished":
            if self.duration_seconds is not None:
                return 0.0
            return None
        if self.out_time_seconds is None:
            if self.status == "started" and self.duration_seconds is not None:
                return self.duration_seconds
            return None
        if self.duration_seconds is None:
            return None
        try:
            remaining = self.duration_seconds - self.out_time_seconds
        except OverflowError:
            if self.out_time_seconds >= self.duration_seconds:
                return 0.0
            return self.duration_seconds
        return max(remaining, 0.0)

    @property
    def eta_seconds(self) -> float | None:
        """Return estimated wall-clock time remaining, when computable."""
        remaining = self.remaining_seconds
        if remaining is None or self.speed is None or self.speed <= 0:
            return None
        if not math.isfinite(self.speed):
            return None
        try:
            eta = remaining / self.speed
        except OverflowError:
            return None
        if not math.isfinite(eta):
            return None
        return eta


DownloadProgressCallback = Callable[[DownloadProgress], Any]
"""Callback invoked with normalized download progress snapshots."""

ProcessingProgressCallback = Callable[[ProcessingProgress], Any]
"""Callback invoked with normalized FFmpeg processing snapshots."""


def parse_ytdlp_progress(data: object) -> DownloadProgress | None:
    """Convert a yt-dlp progress-hook mapping into a snapshot.

    Only entries actually reported in ``data`` are used. Unknown statuses,
    missing statuses, and non-mapping inputs return ``None`` so callers can
    safely ignore progress information they cannot interpret. The input
    mapping is never modified.

    Args:
        data: A mapping passed to a yt-dlp progress hook.

    Returns:
        A :class:`DownloadProgress` snapshot, or ``None`` when ``data`` does
        not describe a recognized progress status.
    """
    if not isinstance(data, Mapping):
        return None
    status_value = data.get("status")
    if not isinstance(status_value, str):
        return None
    if status_value not in ("downloading", "finished", "error"):
        return None

    info = data.get("info_dict")
    info_map: Mapping[str, Any] = info if isinstance(info, Mapping) else {}
    format_id = _non_empty_string(info_map.get("format_id"))
    if format_id is None:
        requested = info_map.get("requested_formats")
        if (
            isinstance(requested, (list, tuple))
            and len(requested) == 1
            and isinstance(requested[0], Mapping)
        ):
            format_id = _non_empty_string(requested[0].get("format_id"))
    title = _non_empty_string(info_map.get("title"))
    filename = _non_empty_string(data.get("filename"))
    if filename is None:
        filename = _non_empty_string(data.get("tmpfilename"))

    message: str | None = None
    if status_value == "error":
        message = _non_empty_string(data.get("error"))
        if message is None:
            message = _non_empty_string(data.get("message"))

    return DownloadProgress(
        status=status_value,
        downloaded_bytes=_non_negative_int(data.get("downloaded_bytes")),
        total_bytes=_positive_int(data.get("total_bytes")),
        total_bytes_estimate=_positive_int(data.get("total_bytes_estimate")),
        speed=_positive_float(data.get("speed")),
        eta=_non_negative_float(data.get("eta")),
        elapsed=_non_negative_float(data.get("elapsed")),
        filename=filename,
        format_id=format_id,
        title=title,
        fragment_index=_non_negative_int(data.get("fragment_index")),
        fragment_count=_positive_int(data.get("fragment_count")),
        message=message,
    )


def _parse_microseconds(value: str) -> float | None:
    try:
        number = float(value.strip())
    except (ValueError, OverflowError):
        return None
    if not math.isfinite(number) or number < 0:
        return None
    return number / 1_000_000.0


def _parse_out_time(value: str) -> float | None:
    match = _OUT_TIME_RE.match(value.strip())
    if match is None or match.group("sign"):
        return None
    try:
        hours = int(match.group("hours") or 0)
        minutes = int(match.group("minutes"))
        seconds = float(match.group("seconds"))
    except (ValueError, OverflowError):
        return None
    if not math.isfinite(seconds):
        return None
    try:
        total = hours * 3600 + minutes * 60 + seconds
    except OverflowError:
        return None
    if not math.isfinite(total) or total < 0:
        return None
    return total


def _parse_ffmpeg_speed(value: str) -> float | None:
    text = value.strip().lower()
    if text.endswith("x"):
        text = text[:-1].strip()
    try:
        number = float(text)
    except (ValueError, OverflowError):
        return None
    if not math.isfinite(number) or number <= 0:
        return None
    return number


def _parse_ffmpeg_total_size(value: str) -> int | None:
    text = value.strip()
    try:
        number = float(text)
    except (ValueError, OverflowError):
        return None
    if not math.isfinite(number) or number < 0:
        return None
    return int(number)


class FFmpegProgressParser:
    """Incrementally parse FFmpeg ``-progress`` key/value output.

    FFmpeg writes blocks of ``key=value`` lines and terminates each block
    with ``progress=continue`` or ``progress=end``. The parser emits one
    :class:`ProcessingProgress` snapshot when a block is complete and ignores
    malformed lines, unknown keys, and unavailable values.

    Args:
        operation: Optional processing operation name included in snapshots.
        duration_seconds: Optional known total media duration attached to
            every emitted snapshot. Non-positive or non-finite values are
            treated as unknown.
    """

    def __init__(
        self,
        *,
        operation: str | None = None,
        duration_seconds: float | None = None,
    ) -> None:
        self._operation = operation if isinstance(operation, str) and operation else None
        self._duration = _positive_float(duration_seconds)
        self._values: dict[str, str] = {}
        self._finished = False

    @property
    def finished(self) -> bool:
        """Whether a ``progress=end`` block has been parsed."""
        return self._finished

    def feed_line(self, line: str) -> ProcessingProgress | None:
        """Feed one output line and return a snapshot when a block ends.

        Args:
            line: One line of FFmpeg ``-progress`` output.

        Returns:
            A :class:`ProcessingProgress` snapshot when the line completes a
            known progress block, otherwise ``None``.
        """
        if self._finished or not isinstance(line, str):
            return None
        stripped = line.strip()
        if not stripped or "=" not in stripped:
            return None
        key, _, raw_value = stripped.partition("=")
        key = key.strip()
        if not key:
            return None
        value = raw_value.strip()
        if key != "progress":
            self._values[key] = value
            return None
        if value not in ("continue", "end"):
            self._values.clear()
            return None

        status: ProcessingStatus = "finished" if value == "end" else "progress"
        event = self._build_event(status)
        self._values.clear()
        if status == "finished":
            self._finished = True
        return event

    def _out_time_seconds(self) -> float | None:
        for key in ("out_time_us", "out_time_ms"):
            if key in self._values:
                parsed = _parse_microseconds(self._values[key])
                if parsed is not None:
                    return parsed
        if "out_time" in self._values:
            return _parse_out_time(self._values["out_time"])
        return None

    def _build_event(self, status: ProcessingStatus) -> ProcessingProgress:
        speed: float | None = None
        if "speed" in self._values:
            speed = _parse_ffmpeg_speed(self._values["speed"])
        total_size: int | None = None
        if "total_size" in self._values:
            total_size = _parse_ffmpeg_total_size(self._values["total_size"])
        return ProcessingProgress(
            status=status,
            operation=self._operation,
            out_time_seconds=self._out_time_seconds(),
            duration_seconds=self._duration,
            speed=speed,
            total_size_bytes=total_size,
        )


def format_bytes(size_bytes: int | None) -> str:
    """Return a human-readable binary size label."""
    if size_bytes is None or isinstance(size_bytes, bool):
        return "unknown"
    if size_bytes < 1024:
        return f"{size_bytes} B"
    try:
        value = float(size_bytes)
    except OverflowError:
        return _format_large_bytes(size_bytes)
    for unit in ("KiB", "MiB", "GiB", "TiB", "PiB"):
        value /= 1024.0
        if value < 1024.0 or unit == "PiB":
            return f"{value:.1f} {unit}"
    return f"{value:.1f} PiB"


def _format_large_bytes(size_bytes: int) -> str:
    divisor = 1024**5
    whole, remainder = divmod(size_bytes, divisor)
    tenths = (remainder * 10 + divisor // 2) // divisor
    if tenths >= 10:
        whole += 1
        tenths = 0
    return f"{whole}.{tenths} PiB"


def format_duration(seconds: float | None) -> str | None:
    """Return an ``H:MM:SS`` or ``M:SS`` label, or ``None`` when unknown."""
    if seconds is None:
        return None
    if isinstance(seconds, bool):
        return None
    if isinstance(seconds, int):
        if seconds < 0:
            return None
        total_seconds = seconds
    else:
        number = _finite_number(seconds)
        if number is None or number < 0:
            return None
        total_seconds = int(number)
    hours, remainder = divmod(total_seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def format_eta(seconds: float | None) -> str | None:
    """Return an ETA label in ``H:MM:SS`` or ``M:SS`` form, or ``None``."""
    return format_duration(seconds)


def format_percentage(fraction: float | None) -> str | None:
    """Return a percentage label for a ``[0, 1]`` progress fraction."""
    if fraction is None or isinstance(fraction, bool):
        return None
    if isinstance(fraction, int):
        if fraction <= 0:
            clamped = 0.0
        elif fraction >= 1:
            clamped = 1.0
        else:
            clamped = float(fraction)
    else:
        number = _finite_number(fraction)
        if number is None:
            return None
        clamped = min(max(number, 0.0), 1.0)
    return f"{clamped * 100.0:.1f}%"


def format_rate(bytes_per_second: float | None) -> str | None:
    """Return a transfer-rate label in bytes or binary units per second."""
    if bytes_per_second is None or isinstance(bytes_per_second, bool):
        return None
    if isinstance(bytes_per_second, int):
        if bytes_per_second <= 0:
            return None
        if bytes_per_second < 1024:
            return f"{bytes_per_second} B/s"
        return f"{format_bytes(bytes_per_second)}/s"
    number = _positive_float(bytes_per_second)
    if number is None:
        return None
    if number < 1024:
        return f"{number:.0f} B/s"
    return f"{format_bytes(int(number))}/s"


def format_speed_multiplier(speed: float | None) -> str | None:
    """Return an FFmpeg speed-multiplier label such as ``1.5x``."""
    if speed is None or isinstance(speed, bool):
        return None
    if isinstance(speed, int):
        if speed <= 0:
            return None
        return f"{speed}x"
    number = _positive_float(speed)
    if number is None:
        return None
    return f"{number:g}x"
