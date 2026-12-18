"""Optional live-network verification for MediaForge.

These tests exercise real yt-dlp extraction and downloading against a public
media URL. They are skipped unless ``MEDIAFORGE_NETWORK_TESTS=1`` is set, so
the routine deterministic test suite never requires network access.

The default URL is the public W3C Sintel trailer sample. Override it with the
``MEDIAFORGE_NETWORK_URL`` environment variable if needed.
"""

from __future__ import annotations

import io
import os
import re
import shutil
from pathlib import Path

import pytest
from rich.console import Console

from mediaforge.cli import build_parser, main
from mediaforge.downloader import download_media
from mediaforge.extraction import extract_media
from mediaforge.ffmpeg import process_download
from mediaforge.formats import select_format
from mediaforge.validation import inspect_media

NETWORK_URL = os.environ.get(
    "MEDIAFORGE_NETWORK_URL",
    "https://media.w3.org/2010/05/sintel/trailer.mp4",
)
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")

pytestmark = [
    pytest.mark.skipif(
        os.environ.get("MEDIAFORGE_NETWORK_TESTS") != "1",
        reason=(
            "Set MEDIAFORGE_NETWORK_TESTS=1 to run live network tests"
        ),
    ),
    pytest.mark.skipif(
        shutil.which("ffprobe") is None,
        reason="FFprobe is required for live network validation tests",
    ),
]


def plain(stream: io.StringIO) -> str:
    text = _ANSI_RE.sub("", stream.getvalue())
    return text.replace("\r", "\n")


def test_live_library_extract_select_download_progress_validate(
    tmp_path: Path,
) -> None:
    extraction = extract_media(NETWORK_URL, socket_timeout=30.0)
    assert extraction.has_formats is True

    selection = select_format(extraction.formats, "best")
    assert selection.format_ids
    assert selection.needs_merge is False

    events = []
    result = download_media(
        extraction,
        selection,
        output_dir=tmp_path,
        socket_timeout=30.0,
        progress_callback=events.append,
    )

    assert result.completed is True
    assert result.paths
    for path in result.paths:
        assert path.is_file()
        assert path.stat().st_size > 0
    assert events
    assert events[0].status == "downloading"
    assert events[-1].status == "finished"
    assert events[-1].fraction == 1.0
    assert any(event.format_id is not None for event in events)
    assert any(event.downloaded_bytes is not None for event in events)

    info = inspect_media(result.primary_path)
    assert info.container
    assert info.has_video or info.has_audio

    processed = process_download(result)
    assert processed.path == result.primary_path
    assert processed.operation == "none"
    assert processed.container == info.container


def test_live_cli_info_command(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["info", NETWORK_URL, "--socket-timeout", "30"]) == 0

    captured = capsys.readouterr()
    assert "Title:" in captured.out
    assert "Available formats" in captured.out
    assert captured.err == ""


def test_live_cli_download_with_live_progress(
    tmp_path: Path,
) -> None:
    stdout_stream = io.StringIO()
    stdout_console = Console(
        file=stdout_stream,
        width=200,
        color_system=None,
        force_terminal=False,
    )
    progress_stream = io.StringIO()
    progress_console = Console(
        file=progress_stream,
        width=160,
        color_system=None,
        force_terminal=True,
        legacy_windows=False,
        _environ={"TERM": "xterm-256color"},
    )
    output_dir = tmp_path / "downloads"
    args = build_parser().parse_args(
        [
            "download",
            NETWORK_URL,
            "--filename",
            "Live",
            "--socket-timeout",
            "30",
            "--output",
            str(output_dir),
        ]
    )

    code = args.handler(
        args,
        stdout_console,
        progress_console=progress_console,
    )

    assert code == 0
    progress_text = plain(progress_stream)
    assert "Fetching media information" in progress_text
    assert "Downloading" in progress_text
    assert "Completed" in progress_text
    summary = plain(stdout_stream)
    assert "Downloaded files:" in summary
    downloaded = sorted(output_dir.iterdir())
    assert downloaded
    assert all(path.is_file() and path.stat().st_size > 0 for path in downloaded)
    inspections = [inspect_media(path) for path in downloaded]
    assert any(info.has_video or info.has_audio for info in inspections)
