"""Real local FFmpeg integration tests for Phase 7 progress reporting."""

from __future__ import annotations

import io
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.console import Console

from mediaforge.cli import build_parser
from mediaforge.downloader import DownloadedFile, DownloadResult
from mediaforge.extraction import MediaMetadata
from mediaforge.ffmpeg import merge_video_audio, process_download, remux_media
from mediaforge.formats import FormatSelection, MediaFormat
from mediaforge.progress import ProcessingProgress
from mediaforge.validation import inspect_media

FFMPEG_PATH = shutil.which("ffmpeg")
FFPROBE_PATH = shutil.which("ffprobe")
VALID_URL = "https://example.com/watch?v=abc123"
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")

requires_real_ffmpeg = pytest.mark.skipif(
    FFMPEG_PATH is None or FFPROBE_PATH is None,
    reason="FFmpeg and FFprobe are required for real progress tests",
)


def require_tool(path: str | None, name: str) -> str:
    if path is None:
        pytest.skip(f"{name} executable is not available")
    return path


def run_real_ffmpeg(arguments: list[str]) -> None:
    executable = require_tool(FFMPEG_PATH, "ffmpeg")
    completed = subprocess.run(
        [
            executable,
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-y",
            *arguments,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=60,
    )
    assert completed.returncode == 0, completed.stderr


def available_encoders(executable: str) -> set[str]:
    completed = subprocess.run(
        [executable, "-hide_banner", "-encoders"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
        timeout=60,
    )
    names: set[str] = set()
    for line in completed.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2 and len(parts[0]) == 6 and parts[0][0] in "VAS":
            names.add(parts[1])
    return names


def copy_fixture(source: Path, destination: Path) -> Path:
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, destination)
    return destination.resolve()


def plain(stream: io.StringIO) -> str:
    text = _ANSI_RE.sub("", stream.getvalue())
    return text.replace("\r", "\n")


def terminal_console() -> tuple[Console, io.StringIO]:
    stream = io.StringIO()
    console = Console(
        file=stream,
        width=140,
        color_system=None,
        force_terminal=True,
        legacy_windows=False,
    )
    return console, stream


def summary_console() -> tuple[Console, io.StringIO]:
    stream = io.StringIO()
    console = Console(
        file=stream,
        width=160,
        color_system=None,
        force_terminal=False,
    )
    return console, stream


def merge_selection() -> FormatSelection:
    return FormatSelection(
        video=MediaFormat(
            format_id="137",
            ext="mp4",
            width=64,
            height=48,
            vcodec="avc1",
            acodec="none",
        ),
        audio=MediaFormat(
            format_id="140",
            ext="m4a",
            vcodec="none",
            acodec="mp4a",
            abr=64,
        ),
    )


def metadata() -> MediaMetadata:
    return MediaMetadata(
        source_url=VALID_URL,
        title="Real Progress",
        id="real-progress",
    )


def downloaded_file(fmt: MediaFormat, path: Path) -> DownloadedFile:
    resolved = path.resolve()
    return DownloadedFile(
        format=fmt,
        path=resolved,
        size_bytes=resolved.stat().st_size,
    )


@pytest.fixture(scope="module")
def real_media(tmp_path_factory: pytest.TempPathFactory) -> SimpleNamespace:
    ffmpeg = require_tool(FFMPEG_PATH, "ffmpeg")
    require_tool(FFPROBE_PATH, "ffprobe")
    encoders = available_encoders(ffmpeg)
    if not {"libx264", "aac"} <= encoders:
        pytest.skip("FFmpeg encoders libx264 and aac are required")
    root = tmp_path_factory.mktemp("mediaforge-progress-real-media")
    video = root / "clip.f137.mp4"
    run_real_ffmpeg(
        [
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=64x48:rate=10:duration=0.6",
            "-an",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            str(video),
        ]
    )
    audio = root / "clip.f140.m4a"
    run_real_ffmpeg(
        [
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=44100:duration=0.6",
            "-vn",
            "-c:a",
            "aac",
            "-b:a",
            "64k",
            str(audio),
        ]
    )
    muxed = root / "clip.mp4"
    run_real_ffmpeg(
        [
            "-i",
            str(video),
            "-i",
            str(audio),
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c",
            "copy",
            str(muxed),
        ]
    )
    return SimpleNamespace(video=video, audio=audio, muxed=muxed)


def assert_finished_events(
    events: list[ProcessingProgress],
    *,
    operation: str,
) -> None:
    assert len(events) >= 2
    started = events[0]
    assert started.status == "started"
    assert started.operation == operation
    assert started.duration_seconds is not None
    assert started.duration_seconds > 0
    assert started.fraction is None

    finished = events[-1]
    assert finished.status == "finished"
    assert finished.operation == operation
    assert finished.fraction == 1.0
    assert finished.duration_seconds is not None
    assert finished.duration_seconds > 0
    assert finished.out_time_seconds is not None
    assert finished.out_time_seconds > 0
    assert finished.total_size_bytes is not None
    assert finished.total_size_bytes > 0

    previous = 0.0
    for event in events[1:]:
        assert event.operation == operation
        assert event.duration_seconds == started.duration_seconds
        if event.status == "progress":
            assert event.out_time_seconds is not None
            assert event.out_time_seconds >= previous
            previous = event.out_time_seconds


@requires_real_ffmpeg
class TestRealProgressIntegration:
    def test_real_merge_reports_progress_and_validates_output(
        self,
        tmp_path: Path,
        real_media: SimpleNamespace,
    ) -> None:
        source_dir = tmp_path / "source"
        video = copy_fixture(
            real_media.video,
            source_dir / "clip.f137.mp4",
        )
        audio = copy_fixture(
            real_media.audio,
            source_dir / "clip.f140.m4a",
        )
        video_bytes = video.read_bytes()
        audio_bytes = audio.read_bytes()
        output_dir = tmp_path / "output"
        events: list[ProcessingProgress] = []

        result = merge_video_audio(
            video,
            audio,
            selection=merge_selection(),
            output_dir=output_dir,
            progress_callback=events.append,
        )

        assert result.operation == "merge"
        assert result.container == "mp4"
        assert result.path.is_file()
        assert result.path.stat().st_size > 0
        inspection = inspect_media(result.path)
        assert inspection.container == "mp4"
        assert inspection.has_video is True
        assert inspection.has_audio is True
        assert_finished_events(events, operation="merge")
        assert video.read_bytes() == video_bytes
        assert audio.read_bytes() == audio_bytes

    def test_real_remux_reports_progress_and_keeps_source(
        self,
        tmp_path: Path,
        real_media: SimpleNamespace,
    ) -> None:
        source_dir = tmp_path / "source"
        source = copy_fixture(
            real_media.muxed,
            source_dir / "recording.mp4",
        )
        source_bytes = source.read_bytes()
        output_dir = tmp_path / "output"
        events: list[ProcessingProgress] = []

        result = remux_media(
            source,
            container="mkv",
            output_dir=output_dir,
            progress_callback=events.append,
        )

        assert result.operation == "remux"
        assert result.container == "mkv"
        assert result.path.is_file()
        inspection = inspect_media(result.path)
        assert inspection.container == "mkv"
        assert inspection.has_video is True
        assert inspection.has_audio is True
        assert_finished_events(events, operation="remux")
        assert source.read_bytes() == source_bytes

    def test_real_process_download_merge_reports_progress(
        self,
        tmp_path: Path,
        real_media: SimpleNamespace,
    ) -> None:
        source_dir = tmp_path / "source"
        video = copy_fixture(
            real_media.video,
            source_dir / "lecture.f137.mp4",
        )
        audio = copy_fixture(
            real_media.audio,
            source_dir / "lecture.f140.m4a",
        )
        selection = merge_selection()
        assert selection.video is not None
        assert selection.audio is not None
        result = DownloadResult(
            metadata=metadata(),
            selection=selection,
            output_dir=source_dir.resolve(),
            files=(
                downloaded_file(selection.video, video),
                downloaded_file(selection.audio, audio),
            ),
        )
        output_dir = tmp_path / "output"
        events: list[ProcessingProgress] = []

        processed = process_download(
            result,
            output_dir=output_dir,
            progress_callback=events.append,
        )

        assert processed.operation == "merge"
        assert processed.container == "mp4"
        assert processed.path.is_file()
        inspection = inspect_media(processed.path)
        assert inspection.container == "mp4"
        assert inspection.has_video is True
        assert inspection.has_audio is True
        assert_finished_events(events, operation="merge")
        assert video.is_file()
        assert audio.is_file()

    def test_real_cli_merge_renders_progress_on_terminal_console(
        self,
        tmp_path: Path,
        real_media: SimpleNamespace,
    ) -> None:
        source_dir = tmp_path / "source"
        video = copy_fixture(
            real_media.video,
            source_dir / "clip.f137.mp4",
        )
        audio = copy_fixture(
            real_media.audio,
            source_dir / "clip.f140.m4a",
        )
        output_dir = tmp_path / "output"
        stdout_console, stdout_stream = summary_console()
        progress_console, progress_stream = terminal_console()
        args = build_parser().parse_args(
            [
                "process",
                "merge",
                str(video),
                str(audio),
                "--container",
                "mp4",
                "--output-stem",
                "merged",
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
        progress_output = plain(progress_stream)
        assert "Processing media" in progress_output
        assert "Merging video and audio" in progress_output
        assert "Merged video and audio" in progress_output
        assert "Completed" in progress_output
        summary = plain(stdout_stream)
        assert "Merged:" in summary
        assert "Operation: merge" in summary
        assert "Container: mp4" in summary
        merged = output_dir / "merged.mp4"
        assert merged.is_file()
        assert inspect_media(merged).container == "mp4"

    def test_real_cli_remux_renders_progress_on_terminal_console(
        self,
        tmp_path: Path,
        real_media: SimpleNamespace,
    ) -> None:
        source_dir = tmp_path / "source"
        source = copy_fixture(
            real_media.muxed,
            source_dir / "recording.mp4",
        )
        output_dir = tmp_path / "output"
        stdout_console, stdout_stream = summary_console()
        progress_console, progress_stream = terminal_console()
        args = build_parser().parse_args(
            [
                "process",
                "remux",
                str(source),
                "--container",
                "mkv",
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
        progress_output = plain(progress_stream)
        assert "Processing media" in progress_output
        assert "Remuxing media" in progress_output
        assert "Remuxed media" in progress_output
        assert "Completed" in progress_output
        summary = plain(stdout_stream)
        assert "Remuxed:" in summary
        assert "Operation: remux" in summary
        remuxed = output_dir / "recording.mkv"
        assert remuxed.is_file()
        assert inspect_media(remuxed).container == "mkv"
