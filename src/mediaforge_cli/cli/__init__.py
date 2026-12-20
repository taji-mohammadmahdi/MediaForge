"""Command-line interface for mediaforge-cli.

The CLI exposes mediaforge-cli's existing media information, download, and
lossless FFmpeg processing capabilities through argparse subcommands. The
CLI layer validates command-line arguments, delegates all media work to the
library packages, and translates expected domain errors into concise stderr
messages and exit codes.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence

from rich.markup import escape

from mediaforge_cli import __version__
from mediaforge_cli._redact import redact_sensitive_text
from mediaforge_cli.cli import download, info, process
from mediaforge_cli.cli._common import (
    EXIT_ERROR,
    EXIT_INTERRUPTED,
    EXIT_SUCCESS,
)
from mediaforge_cli.cli._output import SafeArgumentParser, make_console
from mediaforge_cli.errors import MediaForgeError

__all__ = ["build_parser", "main"]


def build_parser() -> argparse.ArgumentParser:
    """Create the top-level mediaforge-cli argument parser."""
    parser = SafeArgumentParser(
        prog="mediaforge-cli",
        description=(
            "Inspect, download, and losslessly process media from the "
            "command line with yt-dlp, FFmpeg, and FFprobe."
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    subparsers = parser.add_subparsers(dest="command", metavar="COMMAND")
    info.add_parser(subparsers)
    download.add_parser(subparsers)
    process.add_parser(subparsers)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the mediaforge-cli CLI.

    Args:
        argv: Optional argument list, primarily for testing. Defaults to
            ``sys.argv[1:]`` when ``None``.

    Returns:
        Process exit code: ``0`` on success, ``1`` for an expected domain
        or operational failure, ``130`` when interrupted, or ``2`` for
        command-line usage errors reported by ``argparse``.
    """
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command is None:
        parser.print_help()
        return EXIT_SUCCESS

    console = make_console()
    error_console = make_console(stderr=True)
    handler = args.handler

    try:
        return handler(args, console)
    except MediaForgeError as exc:
        error_console.print(
            f"[bold red]Error:[/bold red] {escape(redact_sensitive_text(str(exc)))}"
        )
        return EXIT_ERROR
    except KeyboardInterrupt:
        error_console.print("[yellow]Interrupted.[/yellow]")
        return EXIT_INTERRUPTED
