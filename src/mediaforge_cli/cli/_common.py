"""Shared helpers for mediaforge-cli command-line commands.

This module contains argument validators and small formatting helpers used
by the CLI layer. It does not contain media processing or download logic;
all such work is delegated to the existing library modules.
"""

from __future__ import annotations

import argparse
import math

from rich.console import Console
from rich.markup import escape

from mediaforge_cli._network import validate_proxy_url
from mediaforge_cli.duration import (
    ContainerTimelineCheck,
    ContainerTimelineOutcome,
    DurationCheck,
    DurationExactness,
    DurationOutcome,
    StreamDurationCheck,
    StreamDurationOutcome,
)
from mediaforge_cli.ffmpeg import ProcessedMedia
from mediaforge_cli.progress import format_bytes, format_duration as _format_duration
from mediaforge_cli.validation import (
    CodecCheck,
    ContainerCheck,
    MetadataOutcome,
    MetadataSource,
    ResolutionCheck,
    StreamPresenceCheck,
)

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


def _duration_reference_label(check: DurationCheck) -> str:
    """Describe a duration reference by its exactness and provenance."""
    if check.exactness is DurationExactness.APPROXIMATE:
        return f"approximate {check.source.value}"
    return f"expected {check.source.value}"


def render_duration_check(
    console: Console,
    check: DurationCheck,
    *,
    label: str | None = None,
) -> None:
    """Render one duration comparison as a non-fatal diagnostic.

    Only approximate references are described as approximate; exact
    references are described by their expected duration. When ``label`` is
    given (for example ``"processed output"``), the diagnostic identifies
    that output so it cannot be mistaken for a downloaded file.
    """
    subject = label or "media"
    expected = format_duration(check.expected) or f"{check.expected:g}s"
    reference = _duration_reference_label(check)
    if check.outcome is DurationOutcome.UNVERIFIABLE:
        console.print(
            f"[yellow]Note:[/yellow] {subject} duration could not be determined; "
            f"completeness could not be verified against the {escape(reference)} "
            f"duration ({escape(expected)}). The {subject} was kept."
        )
        return
    if not check.drifted or check.actual is None:
        return
    actual = format_duration(check.actual) or f"{check.actual:g}s"
    direction = "shorter" if (check.difference or 0.0) < 0 else "longer"
    if check.outcome is DurationOutcome.SUSPICIOUS_METADATA_DRIFT:
        limit = (
            f"{check.drift_limit:g} seconds"
            if check.drift_limit is not None
            else "the configured drift limit"
        )
        console.print(
            f"[bold yellow]Warning:[/bold yellow] {subject} duration "
            f"({escape(actual)}) is {direction} than the {escape(reference)} "
            f"duration ({escape(expected)}) by more than {escape(limit)}; "
            f"the {subject} was kept, but verify this is the intended rendition."
        )
        return
    console.print(
        f"[yellow]Note:[/yellow] {subject} duration ({escape(actual)}) is "
        f"{direction} than the {escape(reference)} duration "
        f"({escape(expected)}); the {subject} was kept."
    )


def render_stream_check(
    console: Console,
    check: StreamDurationCheck,
    *,
    label: str | None = None,
) -> None:
    """Render one video/audio stream-duration diagnostic.

    An unverifiable comparison (both streams exist but per-stream durations
    were unavailable) is reported as a diagnostic by default, explaining
    that the media was kept rather than implying a match.
    """
    subject = label or "media"
    prefix = f"{label} " if label is not None else ""
    if check.outcome is StreamDurationOutcome.UNVERIFIABLE:
        console.print(
            f"[yellow]Note:[/yellow] video and audio durations for the {subject} "
            "could not be compared because FFprobe did not report per-stream "
            "duration evidence (for example Matroska/WebM outputs); "
            f"the {subject} was kept."
        )
        return
    if check.outcome is not StreamDurationOutcome.DIFFERENT:
        return
    if check.video_duration is None or check.audio_duration is None:
        return
    video = format_duration(check.video_duration) or f"{check.video_duration:g}s"
    audio = format_duration(check.audio_duration) or f"{check.audio_duration:g}s"
    if check.audio_stream_count > 1:
        audio_label = "longest audio track"
    else:
        audio_label = "audio track"
    console.print(
        f"[yellow]Note:[/yellow] {prefix}video duration ({escape(video)}) differs "
        f"from {audio_label} ({escape(audio)}); this difference was accepted "
        "because stream durations can legitimately differ."
    )


def render_container_timeline_check(
    console: Console,
    check: ContainerTimelineCheck,
    *,
    label: str | None = None,
) -> None:
    """Render one container/stream timeline representation diagnostic."""
    if check.outcome is not ContainerTimelineOutcome.DIFFERENT:
        return
    container = format_duration(check.container_duration) or f"{check.container_duration:g}s"
    span = format_duration(check.timeline_span) or f"{check.timeline_span:g}s"
    if label is None:
        console.print(
            f"[yellow]Note:[/yellow] container duration ({escape(container)}) differs "
            f"from the stream timeline span ({escape(span)}); the media was kept "
            "because this timeline representation difference alone is not proof of "
            "corruption."
        )
        return
    console.print(
        f"[yellow]Note:[/yellow] container duration of the {label} "
        f"({escape(container)}) differs from the stream timeline span "
        f"({escape(span)}); the {label} was kept because this timeline "
        "representation difference alone is not proof of corruption."
    )


def _dimensions_text(width: int | None, height: int | None) -> str:
    if width is None and height is None:
        return "unknown resolution"
    width_text = str(width) if width is not None else "?"
    height_text = str(height) if height is not None else "?"
    return f"{width_text}x{height_text}"


def _metadata_source_text(source: MetadataSource) -> str:
    return {
        MetadataSource.FORMAT: "format metadata",
        MetadataSource.WEBPAGE: "webpage metadata",
        MetadataSource.CALLER: "caller metadata",
        MetadataSource.UNKNOWN: "supplied metadata",
    }.get(source, "metadata")


def render_stream_presence_check(
    console: Console,
    check: StreamPresenceCheck,
    *,
    label: str | None = None,
) -> None:
    """Render an extractor-derived stream-presence comparison as a diagnostic."""
    if check.outcome is MetadataOutcome.MATCH:
        return
    subject = label or "media"
    prefix = f"{label} " if label is not None else ""
    source = _metadata_source_text(check.source)
    actual = "present" if check.actual_present else "absent"
    if check.outcome is MetadataOutcome.UNVERIFIABLE:
        actual_phrase = (
            f"a {check.stream} stream" if check.actual_present else f"no {check.stream} stream"
        )
        console.print(
            f"[yellow]Note:[/yellow] {prefix}{check.stream} stream presence could not "
            f"be verified against {source}: the extractor codec metadata was "
            f"uncertain (FFprobe reported {actual_phrase}); the {subject} was kept."
        )
        return
    expected = "present" if check.expected_present else "absent"
    console.print(
        f"[yellow]Note:[/yellow] {prefix}{check.stream} stream is {actual} (FFprobe) "
        f"while {source} indicated it was {expected}; the {subject} was kept "
        "because this is a metadata expectation, not proof of media corruption."
    )


def render_container_check(
    console: Console,
    check: ContainerCheck,
    *,
    label: str | None = None,
) -> None:
    """Render an extractor/actual container comparison as a diagnostic."""
    if check.outcome is MetadataOutcome.MATCH:
        return
    subject = label or "downloaded output"
    source = _metadata_source_text(check.source)
    expected = check.expected
    if check.outcome is MetadataOutcome.UNVERIFIABLE:
        if check.actual is None:
            actual = "FFprobe container detection was unavailable"
        else:
            actual = f"FFprobe reported {check.actual!r}"
        console.print(
            f"[yellow]Note:[/yellow] {subject} container could not be verified "
            f"against {source} container {expected!r}: {actual}; the {subject} "
            "was kept without inventing an extension."
        )
        return
    console.print(
        f"[yellow]Note:[/yellow] {subject} container {check.actual!r} differs "
        f"from {source} container {expected!r}; the {subject} was kept and named "
        "from the detected container when possible because this is metadata, "
        "not proof of media corruption."
    )


def render_resolution_check(
    console: Console,
    check: ResolutionCheck,
    *,
    label: str | None = None,
) -> None:
    """Render an extractor-derived resolution comparison as a diagnostic."""
    if check.outcome is MetadataOutcome.MATCH:
        return
    subject = label or "media"
    expected = _dimensions_text(check.expected_width, check.expected_height)
    actual = _dimensions_text(check.actual_width, check.actual_height)
    source = _metadata_source_text(check.source)
    if check.outcome is MetadataOutcome.UNVERIFIABLE:
        console.print(
            f"[yellow]Note:[/yellow] {subject} resolution could not be verified "
            f"against {source} ({escape(expected)}) because FFprobe did not "
            f"report the required video dimensions; the {subject} was kept."
        )
        return
    console.print(
        f"[yellow]Note:[/yellow] {subject} resolution ({escape(actual)}) differs "
        f"from {source} ({escape(expected)}); the {subject} was kept because "
        "this is a metadata expectation, not proof of media corruption."
    )


def render_codec_check(
    console: Console,
    check: CodecCheck,
    *,
    label: str | None = None,
) -> None:
    """Render an extractor-derived codec comparison as a diagnostic."""
    if check.outcome is MetadataOutcome.MATCH:
        return
    subject = label or "media"
    prefix = f"{label} " if label is not None else ""
    source = _metadata_source_text(check.source)
    expected = escape(f"'{check.expected}'")
    if check.outcome is MetadataOutcome.UNVERIFIABLE:
        actual = escape(f"'{check.actual}'") if check.actual is not None else "no codec name"
        console.print(
            f"[yellow]Note:[/yellow] {prefix}{check.stream} codec could not be "
            f"verified against {source} codec {expected} (FFprobe reported "
            f"{actual}); the {subject} was kept."
        )
        return
    actual = escape(f"'{check.actual or 'unknown'}'")
    console.print(
        f"[yellow]Note:[/yellow] {prefix}{check.stream} codec ({actual}) differs "
        f"from {source} codec {expected}; the {subject} was kept because this "
        "is a metadata expectation, not proof of media corruption."
    )


def render_processed_diagnostics(
    console: Console,
    processed: ProcessedMedia,
    *,
    exclude_duration: tuple[DurationCheck, ...] = (),
    exclude_stream: tuple[StreamDurationCheck, ...] = (),
    exclude_timeline: tuple[ContainerTimelineCheck, ...] = (),
    exclude_resolution: tuple[ResolutionCheck, ...] = (),
    exclude_codecs: tuple[CodecCheck, ...] = (),
    exclude_presence: tuple[StreamPresenceCheck, ...] = (),
) -> None:
    """Render diagnostics recorded while validating a processed output.

    Checks already reported for the downloaded files are skipped when they
    are exactly equal, so a validation-only no-op does not print the same
    diagnostic twice. Older or test processed results without check fields
    render nothing.
    """
    duration_check = getattr(processed, "duration_check", None)
    if duration_check is not None and duration_check not in exclude_duration:
        render_duration_check(console, duration_check, label="processed output")
    stream_check = getattr(processed, "stream_check", None)
    if stream_check is not None and stream_check not in exclude_stream:
        render_stream_check(console, stream_check, label="processed output")
    timeline_check = getattr(processed, "container_timeline_check", None)
    if timeline_check is not None and timeline_check not in exclude_timeline:
        render_container_timeline_check(console, timeline_check, label="processed output")
    resolution_check = getattr(processed, "resolution_check", None)
    if resolution_check is not None and resolution_check not in exclude_resolution:
        render_resolution_check(console, resolution_check, label="processed output")
    for codec_check in getattr(processed, "codec_checks", ()):
        if codec_check not in exclude_codecs:
            render_codec_check(console, codec_check, label="processed output")
    for presence_check in getattr(processed, "stream_presence_checks", ()):
        if presence_check not in exclude_presence:
            render_stream_presence_check(console, presence_check, label="processed output")
