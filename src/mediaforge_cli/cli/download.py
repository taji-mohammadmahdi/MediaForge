"""The ``mediaforge-cli download`` command."""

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
    proxy_url,
    render_codec_check,
    render_container_check,
    render_container_timeline_check,
    render_duration_check,
    render_processed_diagnostics,
    render_resolution_check,
    render_stream_check,
    render_stream_presence_check,
)
from mediaforge_cli.cli._output import make_console
from mediaforge_cli.cli._progress import TerminalProgress
from mediaforge_cli.downloader import DownloadResult, download_media
from mediaforge_cli.duration import DEFAULT_METADATA_DRIFT_LIMIT
from mediaforge_cli.errors import InvalidQualityError, MediaForgeError
from mediaforge_cli.extraction import (
    DEFAULT_SOCKET_TIMEOUT,
    ExtractionResult,
    extract_media,
)
from mediaforge_cli.ffmpeg import (
    ProcessedMedia,
    _planned_download_operation,
    process_download,
)
from mediaforge_cli.formats import (
    Quality,
    parse_quality,
    select_format,
    select_formats_by_id,
)
from mediaforge_cli.validation import STREAM_DURATION_TOLERANCE

__all__ = ["add_parser", "render_download_result", "run"]


def _quality(value: str) -> str:
    try:
        return parse_quality(value).value
    except InvalidQualityError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def add_parser(subparsers: argparse._SubParsersAction) -> None:
    """Register the ``download`` subcommand."""
    parser = subparsers.add_parser(
        "download",
        help="Download media, validate outputs, and merge separate streams",
        description=(
            "Extract a media URL, select formats, download them through "
            "yt-dlp, validate every output with FFprobe, and losslessly merge "
            "separate video and audio streams unless --no-process is used."
        ),
    )
    parser.add_argument("url", help="HTTP(S) media URL to download")
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument(
        "-q",
        "--quality",
        type=_quality,
        default=Quality.BEST.value,
        metavar="QUALITY",
        help=(
            "Maximum video height: a preset (best, 1080p, 720p, 480p, 360p) or "
            "any resolution shown by info, such as 240p (default: %(default)s)."
        ),
    )
    selection.add_argument(
        "-f",
        "--format",
        dest="format_spec",
        default=None,
        metavar="FORMAT",
        help="Specific format ID or video_id+audio_id combination.",
    )
    parser.add_argument(
        "-o",
        "--output",
        default=".",
        metavar="DIR",
        help="Output directory (default: current directory).",
    )
    parser.add_argument(
        "--filename",
        default=None,
        metavar="STEM",
        help="Base filename stem without extension.",
    )
    parser.add_argument(
        "--socket-timeout",
        type=positive_timeout,
        default=DEFAULT_SOCKET_TIMEOUT,
        metavar="SECONDS",
        help="Network timeout in seconds (default: %(default)s).",
    )
    parser.add_argument(
        "--proxy",
        type=proxy_url,
        default=None,
        metavar="URL",
        help=(
            "Explicit HTTP or SOCKS proxy URL. By default connections "
            "are direct and proxy environment variables are ignored."
        ),
    )
    parser.add_argument(
        "--container",
        type=processing_container,
        default=None,
        metavar="CONTAINER",
        help=(
            "Processed output container: mp4 or mkv (ignored with "
            "--no-process). Default: choose MP4 when codecs are compatible, "
            "otherwise MKV."
        ),
    )
    parser.add_argument(
        "--no-process",
        action="store_true",
        help=(
            "Skip optional post-download merging/processing; leave verified "
            "downloaded files as they are. Required HLS container correction "
            "still runs during download."
        ),
    )
    parser.add_argument(
        "--remove-sources",
        action="store_true",
        help=(
            "Remove original downloads after a processed output is published "
            "(ignored with --no-process)."
        ),
    )
    parser.add_argument(
        "--ffmpeg",
        default=None,
        metavar="PATH",
        help=(
            "FFmpeg executable name or path used for processing and HLS "
            "container correction (default: search PATH)."
        ),
    )
    parser.add_argument(
        "--ffprobe",
        default=None,
        metavar="PATH",
        help=(
            "FFprobe executable name or path used for validation, HLS "
            "container checks, and processing (default: search PATH)."
        ),
    )
    parser.add_argument(
        "--process-timeout",
        type=positive_timeout,
        default=None,
        metavar="SECONDS",
        help=(
            "Timeout in seconds for FFmpeg/FFprobe processing and native HLS container correction."
        ),
    )
    parser.add_argument(
        "--duration-drift-limit",
        type=non_negative_tolerance,
        default=DEFAULT_METADATA_DRIFT_LIMIT,
        metavar="SECONDS",
        help=(
            "Absolute difference in seconds from an approximate metadata "
            "duration before the drift is flagged as suspicious (default: "
            "%(default)s)."
        ),
    )
    parser.add_argument(
        "--strict-duration-drift",
        action="store_true",
        help=(
            "Fail when an approximate metadata duration differs beyond the "
            "effective duration tolerance in either direction, or when the media "
            "duration cannot be verified (default: accept and report)."
        ),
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
    parser.set_defaults(handler=run)


def _render_files(console: Console, download: DownloadResult) -> None:
    console.print("[bold]Downloaded files:[/bold]")
    for item in download.files:
        display_path = redact_sensitive_text(str(item.path))
        console.print(f"  {escape(display_path)} ({format_size(item.size_bytes)})")


def _render_duration_notes(console: Console, download: DownloadResult) -> None:
    """Report accepted duration differences without implying a failure."""
    for check in download.duration_checks:
        render_duration_check(console, check)


def _render_stream_notes(console: Console, download: DownloadResult) -> None:
    """Report accepted video/audio duration differences as diagnostics."""
    for check in download.stream_checks:
        render_stream_check(console, check)


def _render_container_timeline_notes(console: Console, download: DownloadResult) -> None:
    """Report accepted container/stream timeline representation differences."""
    for check in download.container_timeline_checks:
        render_container_timeline_check(console, check)


def _render_stream_presence_notes(console: Console, download: DownloadResult) -> None:
    """Report extractor-derived stream-presence comparisons as diagnostics."""
    for check in getattr(download, "stream_presence_checks", ()):
        render_stream_presence_check(console, check)


def _render_container_notes(console: Console, download: DownloadResult) -> None:
    """Report extractor-derived container comparisons as diagnostics."""
    for check in getattr(download, "container_checks", ()):
        render_container_check(console, check)


def _render_resolution_notes(console: Console, download: DownloadResult) -> None:
    """Report extractor-derived resolution comparisons as diagnostics."""
    for check in getattr(download, "resolution_checks", ()):
        render_resolution_check(console, check)


def _render_codec_notes(console: Console, download: DownloadResult) -> None:
    """Report extractor-derived codec comparisons as diagnostics."""
    for check in getattr(download, "codec_checks", ()):
        render_codec_check(console, check)


def render_download_result(
    console: Console,
    extraction: ExtractionResult,
    download: DownloadResult,
    processed: ProcessedMedia | None,
    *,
    process_skipped: bool,
) -> None:
    """Render the outcome of a download and any processing step."""
    title = extraction.metadata.title or extraction.metadata.id
    if title:
        console.print(f"[bold]Title:[/bold] {escape(redact_sensitive_text(title))}")
    console.print(
        f"[bold]Format:[/bold] {escape(redact_sensitive_text(download.selection.format_spec))}"
    )
    _render_files(console, download)
    _render_duration_notes(console, download)
    _render_stream_notes(console, download)
    _render_container_timeline_notes(console, download)
    _render_container_notes(console, download)
    _render_stream_presence_notes(console, download)
    _render_resolution_notes(console, download)
    _render_codec_notes(console, download)
    if processed is not None:
        label = operation_label(processed.operation)
        console.print(
            f"[bold green]{label}:[/bold green] "
            f"{escape(redact_sensitive_text(str(processed.path)))} "
            f"({processed.operation}, "
            f"{escape(redact_sensitive_text(processed.container or 'unknown'))}, "
            f"{format_size(processed.size_bytes)})"
        )
        render_processed_diagnostics(
            console,
            processed,
            exclude_duration=download.duration_checks,
            exclude_stream=download.stream_checks,
            exclude_timeline=download.container_timeline_checks,
            exclude_resolution=getattr(download, "resolution_checks", ()),
            exclude_codecs=getattr(download, "codec_checks", ()),
            exclude_presence=getattr(download, "stream_presence_checks", ()),
        )
    elif download.needs_merge and process_skipped:
        console.print(
            "[yellow]Note:[/yellow] Separate video and audio streams were "
            "downloaded but not merged. Run "
            "`mediaforge-cli process merge VIDEO AUDIO` to combine them."
        )


def run(
    args: argparse.Namespace,
    console: Console,
    *,
    progress_console: Console | None = None,
) -> int:
    """Execute the ``download`` command."""
    reporter = TerminalProgress(progress_console or make_console(stderr=True))
    with reporter:
        reporter.stage("Fetching media information")
        proxy = getattr(args, "proxy", None)
        extraction_kwargs: dict[str, object] = {
            "socket_timeout": args.socket_timeout,
        }
        if proxy is not None:
            extraction_kwargs["proxy"] = proxy
        extraction = extract_media(args.url, **extraction_kwargs)
        if args.format_spec is not None:
            selection = select_formats_by_id(extraction.formats, args.format_spec)
        else:
            selection = select_format(extraction.formats, args.quality)
        reporter.set_formats(selection.formats)

        reporter.stage("Downloading media")
        download_kwargs: dict[str, object] = {
            "output_dir": args.output,
            "filename_stem": args.filename,
            "socket_timeout": args.socket_timeout,
            "ffprobe_executable": args.ffprobe,
            "ffmpeg_executable": args.ffmpeg,
            "process_timeout": args.process_timeout,
            "duration_drift_limit": args.duration_drift_limit,
            "strict_duration_drift": args.strict_duration_drift,
            "stream_duration_tolerance": args.stream_duration_tolerance,
            "strict_stream_durations": args.strict_stream_durations,
        }
        if proxy is not None:
            download_kwargs["proxy"] = proxy
        if reporter.enabled:
            download_kwargs["progress_callback"] = reporter.download_progress
        download = download_media(extraction, selection, **download_kwargs)

        processed: ProcessedMedia | None = None
        should_process = not args.no_process and (
            download.needs_merge or args.container is not None
        )
        if should_process:
            try:
                planned_operation = _planned_download_operation(
                    download,
                    container=args.container,
                    ffprobe_executable=args.ffprobe,
                    timeout=args.process_timeout,
                )
            except MediaForgeError:
                # Stage selection is presentation-only; let process_download
                # surface the real failure inside the active progress context.
                planned_operation = "remux"
            if planned_operation == "none":
                reporter.stage("Validating output")
            else:
                reporter.stage("Processing media")
            process_kwargs: dict[str, object] = {
                "container": args.container,
                "output_dir": download.output_dir,
                "output_stem": args.filename,
                "remove_sources": args.remove_sources,
                "ffmpeg_executable": args.ffmpeg,
                "timeout": args.process_timeout,
                "ffprobe_executable": args.ffprobe,
                "duration_drift_limit": args.duration_drift_limit,
                "strict_duration_drift": args.strict_duration_drift,
                "stream_duration_tolerance": args.stream_duration_tolerance,
                "strict_stream_durations": args.strict_stream_durations,
            }
            if reporter.enabled:
                process_kwargs["progress_callback"] = reporter.processing_progress
            processed = process_download(download, **process_kwargs)

    render_download_result(
        console,
        extraction,
        download,
        processed,
        process_skipped=args.no_process,
    )
    return EXIT_SUCCESS
