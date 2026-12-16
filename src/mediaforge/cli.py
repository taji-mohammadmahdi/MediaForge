"""Command-line interface scaffold for MediaForge.

At this stage the CLI only exposes version information and a status message.
Media extraction and downloading are available through the library modules;
full CLI commands are added in a later development phase.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence

from rich.console import Console

from mediaforge import __version__


def build_parser() -> argparse.ArgumentParser:
    """Create the top-level argument parser."""
    parser = argparse.ArgumentParser(
        prog="mediaforge",
        description="Download media with yt-dlp, FFmpeg, and a Rich terminal UI.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the MediaForge CLI.

    Args:
        argv: Optional argument list, primarily for testing. Defaults to
            ``sys.argv[1:]`` when ``None``.

    Returns:
        Process exit code.
    """
    parser = build_parser()
    parser.parse_args(argv)

    console = Console()
    console.print(
        "[bold]MediaForge[/bold] library modules are installed, but download "
        "commands are not implemented in the CLI yet."
    )
    return 0
