"""The ``mediaforge-cli info`` command."""

from __future__ import annotations

import argparse

from rich.console import Console
from rich.markup import escape
from rich.table import Table

from mediaforge_cli._redact import redact_sensitive_text
from mediaforge_cli.cli._common import (
    EXIT_SUCCESS,
    format_duration,
    format_size,
    positive_timeout,
    proxy_url,
)
from mediaforge_cli.cli._output import make_console
from mediaforge_cli.cli._progress import TerminalProgress
from mediaforge_cli.extraction import (
    DEFAULT_SOCKET_TIMEOUT,
    ExtractionResult,
    MediaMetadata,
    extract_media,
)
from mediaforge_cli.formats import MediaFormat, StreamLayout

__all__ = ["add_parser", "render_media_info", "run"]


def add_parser(subparsers: argparse._SubParsersAction) -> None:
    """Register the ``info`` subcommand."""
    parser = subparsers.add_parser(
        "info",
        help="Inspect a media URL and display its metadata and formats",
        description=(
            "Inspect a media URL with yt-dlp and print the media information "
            "and available formats supported by mediaforge-cli."
        ),
    )
    parser.add_argument("url", help="HTTP(S) media URL to inspect")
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
    parser.set_defaults(handler=run)


def _field(console: Console, label: str, value: object) -> None:
    console.print(f"[bold]{label}:[/bold] {escape(redact_sensitive_text(str(value)))}")


def _format_type(fmt: MediaFormat) -> str:
    layout = fmt.stream_layout
    if layout is StreamLayout.MUXED:
        return "video+audio"
    if layout is StreamLayout.VIDEO_ONLY:
        return "video only"
    if layout is StreamLayout.AUDIO_ONLY:
        return "audio only"
    return "unknown"


def _format_resolution(fmt: MediaFormat) -> str:
    label = fmt.resolution_label
    if fmt.has_video and fmt.fps is not None:
        return f"{label} @ {fmt.fps:g} fps"
    return label


def _format_bitrate(fmt: MediaFormat) -> str:
    for value in (fmt.tbr, fmt.vbr, fmt.abr):
        if value is not None:
            return f"{value:g} kbps"
    return "unknown"


def _format_codec(value: str | None) -> str:
    if value is None:
        return "unknown"
    return value


def _render_metadata(console: Console, metadata: MediaMetadata) -> None:
    _field(console, "Title", metadata.title or "Unknown title")
    if metadata.id is not None:
        _field(console, "ID", metadata.id)
    _field(console, "URL", metadata.webpage_url or metadata.source_url)
    if metadata.uploader is not None:
        _field(console, "Uploader", metadata.uploader)
    if metadata.extractor is not None:
        _field(console, "Extractor", metadata.extractor)
    duration = format_duration(metadata.duration)
    if duration is not None and metadata.duration is not None:
        _field(
            console,
            "Duration",
            f"{duration} ({metadata.duration:g} seconds)",
        )
    if metadata.width is not None or metadata.height is not None:
        width = str(metadata.width) if metadata.width is not None else "?"
        height = str(metadata.height) if metadata.height is not None else "?"
        _field(console, "Resolution", f"{width}x{height}")
    if metadata.fps is not None:
        _field(console, "FPS", f"{metadata.fps:g}")
    if metadata.view_count is not None:
        _field(console, "Views", f"{metadata.view_count:,}")
    if metadata.upload_date is not None:
        _field(console, "Upload date", metadata.upload_date.isoformat())
    if metadata.description:
        description = redact_sensitive_text(metadata.description)
        description = " ".join(description.split())
        if len(description) > 200:
            description = description[:197].rstrip() + "..."
        _field(console, "Description", description)


def _render_formats(console: Console, formats: tuple[MediaFormat, ...]) -> None:
    if not formats:
        console.print("[bold]Formats:[/bold] none")
        return
    table = Table(
        title=f"Available formats ({len(formats)})",
        header_style="bold",
    )
    for column in (
        "ID",
        "Type",
        "Resolution",
        "Video",
        "Audio",
        "Bitrate",
        "Size",
        "Ext",
    ):
        table.add_column(column)
    for fmt in formats:
        table.add_row(
            escape(redact_sensitive_text(fmt.format_id)),
            _format_type(fmt),
            escape(redact_sensitive_text(_format_resolution(fmt))),
            escape(redact_sensitive_text(_format_codec(fmt.vcodec))),
            escape(redact_sensitive_text(_format_codec(fmt.acodec))),
            _format_bitrate(fmt),
            format_size(fmt.estimated_size),
            escape(redact_sensitive_text(fmt.ext or "-")),
        )
    console.print(table)


def render_media_info(result: ExtractionResult, console: Console) -> None:
    """Render extracted metadata and available formats."""
    _render_metadata(console, result.metadata)
    console.print()
    _render_formats(console, result.formats)


def run(
    args: argparse.Namespace,
    console: Console,
    *,
    progress_console: Console | None = None,
) -> int:
    """Execute the ``info`` command."""
    reporter = TerminalProgress(progress_console or make_console(stderr=True))
    with reporter:
        reporter.stage("Fetching media information")
        extraction_kwargs: dict[str, object] = {
            "socket_timeout": args.socket_timeout,
        }
        proxy = getattr(args, "proxy", None)
        if proxy is not None:
            extraction_kwargs["proxy"] = proxy
        result = extract_media(args.url, **extraction_kwargs)
    render_media_info(result, console)
    return EXIT_SUCCESS
