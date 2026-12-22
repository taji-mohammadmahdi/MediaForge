"""The ``mediaforge-cli download`` command."""

from __future__ import annotations

import argparse

from rich.console import Console
from rich.markup import escape

from mediaforge_cli._redact import redact_sensitive_text
from mediaforge_cli.cli._common import (
    EXIT_SUCCESS,
    format_duration,
    format_size,
    non_negative_tolerance,
    operation_label,
    positive_timeout,
    processing_container,
    proxy_url,
)
from mediaforge_cli.cli._output import make_console
from mediaforge_cli.cli._progress import TerminalProgress
from mediaforge_cli.downloader import DownloadResult, download_media
from mediaforge_cli.duration import (
    DEFAULT_METADATA_DRIFT_LIMIT,
    ContainerTimelineOutcome,
    DurationOutcome,
    StreamDurationOutcome,
)
from mediaforge_cli.errors import InvalidQualityError
from mediaforge_cli.extraction import (
    DEFAULT_SOCKET_TIMEOUT,
    ExtractionResult,
    extract_media,
)
from mediaforge_cli.ffmpeg import ProcessedMedia, process_download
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
            "Absolute difference in seconds from approximate webpage duration "
            "before the drift is flagged as suspicious (default: %(default)s)."
        ),
    )
    parser.add_argument(
        "--strict-duration-drift",
        action="store_true",
        help=(
            "Fail when an approximate metadata duration differs beyond the "
            "duration tolerance in either direction (default: accept and report)."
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
            "tolerance (default: record the difference as a diagnostic)."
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
        expected = format_duration(check.expected) or f"{check.expected:g}s"
        source = check.source.value
        if check.outcome is DurationOutcome.UNVERIFIABLE:
            console.print(
                f"[yellow]Note:[/yellow] media duration could not be determined; "
                f"completeness could not be verified against the approximate "
                f"{escape(source)} duration ({escape(expected)}). The media was kept."
            )
            continue
        if not check.drifted or check.actual is None:
            continue
        actual = format_duration(check.actual) or f"{check.actual:g}s"
        direction = "shorter" if (check.difference or 0.0) < 0 else "longer"
        if check.outcome is DurationOutcome.SUSPICIOUS_METADATA_DRIFT:
            limit = (
                f"{check.drift_limit:g} seconds"
                if check.drift_limit is not None
                else "the configured drift limit"
            )
            console.print(
                f"[bold yellow]Warning:[/bold yellow] media duration ({escape(actual)}) "
                f"is {direction} than the approximate {escape(source)} duration "
                f"({escape(expected)}) by more than {escape(limit)}; the media was "
                "kept, but verify this is the intended rendition."
            )
            continue
        console.print(
            f"[yellow]Note:[/yellow] media duration ({escape(actual)}) is {direction} "
            f"than the approximate {escape(source)} duration ({escape(expected)}); "
            "the media was kept."
        )


def _render_stream_notes(console: Console, download: DownloadResult) -> None:
    """Report accepted video/audio duration differences as diagnostics."""
    for check in download.stream_checks:
        if check.outcome is not StreamDurationOutcome.DIFFERENT:
            continue
        video = format_duration(check.video_duration) or f"{check.video_duration:g}s"
        audio = format_duration(check.audio_duration) or f"{check.audio_duration:g}s"
        if check.audio_stream_count > 1:
            audio_label = "longest audio track"
        else:
            audio_label = "audio track"
        console.print(
            f"[yellow]Note:[/yellow] video duration ({escape(video)}) differs from "
            f"{audio_label} ({escape(audio)}); this difference was accepted because "
            "stream durations can legitimately differ."
        )


def _render_container_timeline_notes(console: Console, download: DownloadResult) -> None:
    """Report accepted container/stream timeline representation differences."""
    for check in download.container_timeline_checks:
        if check.outcome is not ContainerTimelineOutcome.DIFFERENT:
            continue
        container = format_duration(check.container_duration) or (f"{check.container_duration:g}s")
        span = format_duration(check.timeline_span) or f"{check.timeline_span:g}s"
        console.print(
            f"[yellow]Note:[/yellow] container duration ({escape(container)}) differs "
            f"from the stream timeline span ({escape(span)}); the media was kept "
            "because this timeline representation difference alone is not proof of "
            "corruption."
        )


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
    if processed is not None:
        label = operation_label(processed.operation)
        console.print(
            f"[bold green]{label}:[/bold green] "
            f"{escape(redact_sensitive_text(str(processed.path)))} "
            f"({processed.operation}, "
            f"{escape(redact_sensitive_text(processed.container or 'unknown'))}, "
            f"{format_size(processed.size_bytes)})"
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
            current_container = download.primary_path.suffix.lstrip(".").lower() or None
            if download.needs_merge or args.container != current_container:
                reporter.stage("Processing media")
            else:
                reporter.stage("Validating output")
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
