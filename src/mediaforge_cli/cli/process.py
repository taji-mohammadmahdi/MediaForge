"""The ``mediaforge-cli process`` command group."""

from __future__ import annotations

import argparse

from rich.console import Console
from rich.markup import escape

from mediaforge_cli._redact import redact_sensitive_text
from mediaforge_cli.cli._common import (
    EXIT_SUCCESS,
    format_size,
    non_negative_tolerance,
    operation_label,
    positive_timeout,
    processing_container,
    render_processed_diagnostics,
)
from mediaforge_cli.cli._output import make_console
from mediaforge_cli.cli._progress import TerminalProgress
from mediaforge_cli.ffmpeg import (
    ProcessedMedia,
    merge_video_audio,
    remux_media,
)
from mediaforge_cli.validation import STREAM_DURATION_TOLERANCE

__all__ = ["add_parser", "render_processed_media", "run_merge", "run_remux"]


def _add_common_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "-o",
        "--output",
        default=None,
        metavar="DIR",
        help="Destination directory (default: input file's directory).",
    )
    parser.add_argument(
        "--output-stem",
        default=None,
        metavar="STEM",
        help="Output filename stem without extension.",
    )
    parser.add_argument(
        "--ffmpeg",
        default=None,
        metavar="PATH",
        help="FFmpeg executable name or path (default: search PATH).",
    )
    parser.add_argument(
        "--ffprobe",
        default=None,
        metavar="PATH",
        help="FFprobe executable name or path (default: search PATH).",
    )
    parser.add_argument(
        "--timeout",
        type=positive_timeout,
        default=None,
        metavar="SECONDS",
        help="Timeout in seconds for FFmpeg and FFprobe operations.",
    )
    parser.add_argument(
        "--stream-duration-tolerance",
        type=non_negative_tolerance,
        default=STREAM_DURATION_TOLERANCE,
        metavar="SECONDS",
        help=(
            "Tolerance in seconds for the video/audio duration diagnostic (default: %(default)s)."
        ),
    )
    parser.add_argument(
        "--strict-stream-durations",
        action="store_true",
        help=(
            "Fail when video and audio durations differ beyond the stream-duration "
            "tolerance, or cannot be verified because per-stream durations are "
            "unavailable (for example Matroska/WebM) (default: record the "
            "difference as a diagnostic)."
        ),
    )


def add_parser(subparsers: argparse._SubParsersAction) -> None:
    """Register the ``process`` command group."""
    parser = subparsers.add_parser(
        "process",
        help="Merge or remux media files losslessly with FFmpeg",
        description=(
            "Expose mediaforge-cli's existing lossless FFmpeg processing "
            "operations: merging separate video and audio files and remuxing "
            "media into another container. Outputs are validated with FFprobe "
            "before they are published."
        ),
    )
    operations = parser.add_subparsers(dest="process_command", metavar="OPERATION")
    operations.required = True

    merge = operations.add_parser(
        "merge",
        help="Losslessly combine separate video and audio files",
        description=(
            "Combine one video file and one audio file with FFmpeg stream "
            "copy and validate the result with FFprobe."
        ),
    )
    merge.add_argument("video", help="Path to the video input file")
    merge.add_argument("audio", help="Path to the audio input file")
    merge.add_argument(
        "--container",
        type=processing_container,
        default=None,
        metavar="CONTAINER",
        help=(
            "Output container: mp4 or mkv. Default: choose MP4 when codecs "
            "are compatible, otherwise MKV."
        ),
    )
    _add_common_arguments(merge)
    merge.set_defaults(handler=run_merge)

    remux = operations.add_parser(
        "remux",
        help="Losslessly copy a media file into another container",
        description=(
            "Copy every stream from an input media file into an mp4 or mkv "
            "container with FFmpeg and validate the result with FFprobe."
        ),
    )
    remux.add_argument("source", help="Path to the input media file")
    remux.add_argument(
        "--container",
        type=processing_container,
        required=True,
        metavar="CONTAINER",
        help="Target output container: mp4 or mkv (required).",
    )
    _add_common_arguments(remux)
    remux.set_defaults(handler=run_remux)


def render_processed_media(console: Console, processed: ProcessedMedia) -> None:
    """Render the outcome of an FFmpeg processing command."""
    label = operation_label(processed.operation)
    console.print(
        f"[bold green]{label}:[/bold green] {escape(redact_sensitive_text(str(processed.path)))}"
    )
    console.print(f"Operation: {escape(redact_sensitive_text(processed.operation))}")
    console.print(f"Container: {escape(redact_sensitive_text(processed.container or 'unknown'))}")
    console.print(f"Size: {format_size(processed.size_bytes)}")
    if processed.source_paths:
        sources = ", ".join(redact_sensitive_text(str(path)) for path in processed.source_paths)
        console.print(f"Sources: {escape(sources)}")
    render_processed_diagnostics(console, processed)


def run_merge(
    args: argparse.Namespace,
    console: Console,
    *,
    progress_console: Console | None = None,
) -> int:
    """Execute ``mediaforge-cli process merge``."""
    reporter = TerminalProgress(progress_console or make_console(stderr=True))
    merge_kwargs: dict[str, object] = {
        "container": args.container,
        "output_dir": args.output,
        "output_stem": args.output_stem,
        "ffmpeg_executable": args.ffmpeg,
        "timeout": args.timeout,
        "ffprobe_executable": args.ffprobe,
        "stream_duration_tolerance": args.stream_duration_tolerance,
        "strict_stream_durations": args.strict_stream_durations,
    }
    with reporter:
        reporter.stage("Processing media")
        if reporter.enabled:
            merge_kwargs["progress_callback"] = reporter.processing_progress
        processed = merge_video_audio(args.video, args.audio, **merge_kwargs)
    render_processed_media(console, processed)
    return EXIT_SUCCESS


def run_remux(
    args: argparse.Namespace,
    console: Console,
    *,
    progress_console: Console | None = None,
) -> int:
    """Execute ``mediaforge-cli process remux``."""
    reporter = TerminalProgress(progress_console or make_console(stderr=True))
    remux_kwargs: dict[str, object] = {
        "container": args.container,
        "output_dir": args.output,
        "output_stem": args.output_stem,
        "ffmpeg_executable": args.ffmpeg,
        "timeout": args.timeout,
        "ffprobe_executable": args.ffprobe,
        "stream_duration_tolerance": args.stream_duration_tolerance,
        "strict_stream_durations": args.strict_stream_durations,
    }
    with reporter:
        reporter.stage("Processing media")
        if reporter.enabled:
            remux_kwargs["progress_callback"] = reporter.processing_progress
        processed = remux_media(args.source, **remux_kwargs)
    render_processed_media(console, processed)
    return EXIT_SUCCESS
