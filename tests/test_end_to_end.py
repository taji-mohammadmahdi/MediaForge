"""Deterministic end-to-end verification for the complete MediaForge system.

These tests combine real local FFmpeg/FFprobe fixtures and the real CLI and
library workflows with a deterministic fake yt-dlp transport. They do not
require network access; live external-service checks live separately in
``test_network_optional.py``.
"""

from __future__ import annotations

import io
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from rich.console import Console

from mediaforge import downloader as downloader_module
from mediaforge.cli import build_parser, main
from mediaforge.cli import download as download_command
from mediaforge.downloader import download_media
from mediaforge.errors import (
    FFmpegExecutionError,
    FormatUnavailableError,
    InvalidFormatError,
)
from mediaforge.extraction import ExtractionResult, MediaMetadata
from mediaforge.ffmpeg import merge_video_audio, process_download, remux_media
from mediaforge.formats import (
    FormatSelection,
    MediaFormat,
    select_format,
    select_formats_by_id,
)
from mediaforge.validation import inspect_media

FFMPEG_PATH = shutil.which("ffmpeg")
FFPROBE_PATH = shutil.which("ffprobe")
VALID_URL = "https://example.com/watch?v=e2e123"
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")

requires_real_ffmpeg = pytest.mark.skipif(
    FFMPEG_PATH is None or FFPROBE_PATH is None,
    reason="FFmpeg and FFprobe are required for real end-to-end tests",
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


def normalized_output(text: str) -> str:
    """Collapse terminal soft wrapping and styling for output assertions."""
    return " ".join(_ANSI_RE.sub("", text).split())


def terminal_console() -> tuple[Console, io.StringIO]:
    stream = io.StringIO()
    console = Console(
        file=stream,
        width=160,
        color_system=None,
        force_terminal=True,
        legacy_windows=False,
        _environ={"TERM": "xterm-256color"},
    )
    return console, stream


def summary_console() -> tuple[Console, io.StringIO]:
    stream = io.StringIO()
    console = Console(
        file=stream,
        width=200,
        color_system=None,
        force_terminal=False,
    )
    return console, stream


def run_cli(
    argv: list[str],
    *,
    terminal_progress: bool = False,
) -> tuple[int, io.StringIO, io.StringIO]:
    stdout_console, stdout_stream = summary_console()
    if terminal_progress:
        progress_console, progress_stream = terminal_console()
    else:
        progress_console, progress_stream = summary_console()
    args = build_parser().parse_args(argv)
    code = args.handler(
        args,
        stdout_console,
        progress_console=progress_console,
    )
    return code, stdout_stream, progress_stream


def e2e_extraction(
    *,
    title: str = "E2E Video",
    identifier: str = "e2e123",
) -> ExtractionResult:
    return ExtractionResult(
        metadata=MediaMetadata(
            source_url=VALID_URL,
            webpage_url=VALID_URL,
            id=identifier,
            title=title,
            extractor="generic",
            duration=0.6,
        ),
        formats=(
            MediaFormat(
                format_id="137",
                ext="mp4",
                width=64,
                height=48,
                vcodec="avc1",
                acodec="none",
            ),
            MediaFormat(
                format_id="18",
                ext="mp4",
                width=64,
                height=48,
                vcodec="avc1",
                acodec="mp4a",
            ),
            MediaFormat(
                format_id="140",
                ext="m4a",
                vcodec="none",
                acodec="mp4a",
                abr=64,
            ),
        ),
    )


def generic_extraction() -> ExtractionResult:
    return ExtractionResult(
        metadata=MediaMetadata(
            source_url=VALID_URL,
            webpage_url=VALID_URL,
            id="generic",
            title="Generic Media",
            extractor="generic",
        ),
        formats=(
            MediaFormat(
                format_id="mp4",
                ext="mp4",
                vcodec=None,
                acodec=None,
            ),
        ),
    )


def install_fake_ytdlp(
    monkeypatch: pytest.MonkeyPatch,
    content_by_format: dict[str, bytes],
    *,
    handler: Any = None,
) -> type:
    class FakeYoutubeDL:
        instances: list[FakeYoutubeDL] = []

        def __init__(self, options: dict[str, Any]) -> None:
            self.options = options
            self.calls: list[tuple[str, bool]] = []
            type(self).instances.append(self)

        def __enter__(self) -> FakeYoutubeDL:
            return self

        def __exit__(self, *args: object) -> bool:
            return False

        def extract_info(
            self, url: str, download: bool = True
        ) -> dict[str, Any]:
            self.calls.append((url, download))
            if handler is not None:
                return handler(self, url, download)
            format_id = self.options["format"]
            template = self.options["outtmpl"]["default"]
            path = Path(template.replace("%%", "%"))
            path.parent.mkdir(parents=True, exist_ok=True)
            content = content_by_format[format_id]
            path.write_bytes(content)
            info = {"format_id": format_id, "title": "E2E Video"}
            total = len(content)
            hooks = self.options.get("progress_hooks", [])
            for hook in hooks:
                hook(
                    {
                        "status": "downloading",
                        "downloaded_bytes": max(1, total // 2),
                        "total_bytes": total,
                        "speed": max(1, total * 2),
                        "eta": 1,
                        "filename": str(path),
                        "info_dict": info,
                    }
                )
                hook(
                    {
                        "status": "finished",
                        "downloaded_bytes": total,
                        "total_bytes": total,
                        "filename": str(path),
                        "info_dict": info,
                    }
                )
            return {
                "requested_downloads": [
                    {"format_id": format_id, "filepath": str(path)}
                ]
            }

    monkeypatch.setattr(downloader_module, "YoutubeDL", FakeYoutubeDL)
    return FakeYoutubeDL


def install_fake_download(
    monkeypatch: pytest.MonkeyPatch,
    extraction: ExtractionResult,
    content_by_format: dict[str, bytes],
) -> type:
    monkeypatch.setattr(
        download_command,
        "extract_media",
        Mock(return_value=extraction),
    )
    return install_fake_ytdlp(monkeypatch, content_by_format)


@pytest.fixture(scope="module")
def real_media(tmp_path_factory: pytest.TempPathFactory) -> SimpleNamespace:
    ffmpeg = require_tool(FFMPEG_PATH, "ffmpeg")
    require_tool(FFPROBE_PATH, "ffprobe")
    encoders = available_encoders(ffmpeg)
    if not {"libx264", "aac"} <= encoders:
        pytest.skip("FFmpeg encoders libx264 and aac are required")
    root = tmp_path_factory.mktemp("mediaforge-phase8-media")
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
    second_audio = root / "clip.f250.m4a"
    run_real_ffmpeg(
        [
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=660:sample_rate=44100:duration=0.6",
            "-vn",
            "-c:a",
            "aac",
            "-b:a",
            "64k",
            str(second_audio),
        ]
    )
    muxed_mp4 = root / "muxed.mp4"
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
            str(muxed_mp4),
        ]
    )
    muxed_mkv = root / "muxed.mkv"
    run_real_ffmpeg(
        [
            "-i",
            str(muxed_mp4),
            "-map",
            "0",
            "-c",
            "copy",
            str(muxed_mkv),
        ]
    )
    multi_audio_mp4 = root / "multi-audio.mp4"
    run_real_ffmpeg(
        [
            "-i",
            str(video),
            "-i",
            str(audio),
            "-i",
            str(second_audio),
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-map",
            "2:a:0",
            "-c",
            "copy",
            str(multi_audio_mp4),
        ]
    )
    return SimpleNamespace(
        video=video,
        audio=audio,
        muxed_mp4=muxed_mp4,
        muxed_mkv=muxed_mkv,
        multi_audio_mp4=multi_audio_mp4,
    )


def format_content(real_media: SimpleNamespace) -> dict[str, bytes]:
    return {
        "137": real_media.video.read_bytes(),
        "140": real_media.audio.read_bytes(),
        "18": real_media.muxed_mp4.read_bytes(),
        "mp4": real_media.muxed_mp4.read_bytes(),
    }


@requires_real_ffmpeg
class TestFullCliDownloadLifecycle:
    def test_separate_streams_merge_progress_and_remove_sources(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        real_media: SimpleNamespace,
    ) -> None:
        fake = install_fake_download(
            monkeypatch,
            e2e_extraction(title="Lecture"),
            format_content(real_media),
        )
        output_dir = tmp_path / "downloads"

        code, stdout, progress = run_cli(
            [
                "download",
                VALID_URL,
                "--format",
                "137+140",
                "--filename",
                "Lecture",
                "--remove-sources",
                "--output",
                str(output_dir),
            ],
            terminal_progress=True,
        )

        assert code == 0
        progress_output = plain(progress)
        assert "Fetching media information" in progress_output
        assert "Downloading media" in progress_output
        assert "Downloading video f137" in progress_output
        assert "Downloaded video f137" in progress_output
        assert "Downloading audio f140" in progress_output
        assert "Merging video and audio" in progress_output
        assert "Merged video and audio" in progress_output
        assert "Completed" in progress_output

        assert [p.name for p in output_dir.iterdir()] == ["Lecture.mp4"]
        merged = output_dir / "Lecture.mp4"
        info = inspect_media(merged)
        assert info.container == "mp4"
        assert info.has_video is True
        assert info.has_audio is True
        assert info.video_codec == "h264"
        assert info.audio_codec == "aac"
        assert info.width == 64
        assert info.height == 48
        assert info.duration is not None
        assert abs(info.duration - 0.6) <= 1.0
        assert len(fake.instances) == 2
        assert all(
            instance.options["noprogress"] is True
            for instance in fake.instances
        )
        assert all(
            instance.options["format"] in ("137", "140")
            for instance in fake.instances
        )
        summary = plain(stdout)
        assert "Title: Lecture" in summary
        assert "Format: 137+140" in summary
        assert "Downloaded files:" in summary
        assert "Merged:" in summary
        assert "(merge, mp4" in summary

    def test_muxed_remux_progress_and_remove_sources(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        real_media: SimpleNamespace,
    ) -> None:
        install_fake_download(
            monkeypatch,
            e2e_extraction(title="Mux"),
            format_content(real_media),
        )
        output_dir = tmp_path / "downloads"

        code, stdout, progress = run_cli(
            [
                "download",
                VALID_URL,
                "--format",
                "18",
                "--filename",
                "Mux",
                "--container",
                "mkv",
                "--remove-sources",
                "--output",
                str(output_dir),
            ],
            terminal_progress=True,
        )

        assert code == 0
        progress_output = plain(progress)
        assert "Downloading f18" in progress_output
        assert "Remuxing media" in progress_output
        assert "Remuxed media" in progress_output
        assert "Completed" in progress_output
        assert [p.name for p in output_dir.iterdir()] == ["Mux.mkv"]
        info = inspect_media(output_dir / "Mux.mkv")
        assert info.container == "mkv"
        assert info.has_video is True
        assert info.has_audio is True
        assert info.video_codec == "h264"
        assert info.audio_codec == "aac"
        summary = plain(stdout)
        assert "Remuxed:" in summary
        assert "(remux, mkv" in summary

    def test_muxed_validation_only_does_not_require_ffmpeg(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        real_media: SimpleNamespace,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        fake = install_fake_download(
            monkeypatch,
            e2e_extraction(title="Mux"),
            format_content(real_media),
        )
        output_dir = tmp_path / "downloads"
        missing_ffmpeg = tmp_path / "no-such-ffmpeg"

        assert (
            main(
                [
                    "download",
                    VALID_URL,
                    "--format",
                    "18",
                    "--filename",
                    "Mux",
                    "--container",
                    "mp4",
                    "--ffmpeg",
                    str(missing_ffmpeg),
                    "--output",
                    str(output_dir),
                ]
            )
            == 0
        )

        captured = capsys.readouterr()
        assert "Validated:" in captured.out
        assert "(none, mp4" in captured.out
        assert captured.err == ""
        assert [p.name for p in output_dir.iterdir()] == ["Mux.mp4"]
        info = inspect_media(output_dir / "Mux.mp4")
        assert info.container == "mp4"
        assert info.has_video is True
        assert info.has_audio is True
        assert len(fake.instances) == 1

    def test_no_process_keeps_validated_streams_and_warning(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        real_media: SimpleNamespace,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        install_fake_download(
            monkeypatch,
            e2e_extraction(title="Separate"),
            format_content(real_media),
        )
        output_dir = tmp_path / "downloads"

        assert (
            main(
                [
                    "download",
                    VALID_URL,
                    "--format",
                    "137+140",
                    "--filename",
                    "Separate",
                    "--no-process",
                    "--remove-sources",
                    "--output",
                    str(output_dir),
                ]
            )
            == 0
        )

        captured = capsys.readouterr()
        assert "Note:" in captured.out
        assert "not merged" in captured.out
        assert "Merged:" not in captured.out
        assert captured.err == ""
        assert {p.name for p in output_dir.iterdir()} == {
            "Separate.f137.mp4",
            "Separate.f140.m4a",
        }
        video_info = inspect_media(output_dir / "Separate.f137.mp4")
        assert video_info.has_video is True
        assert video_info.has_audio is False
        assert video_info.video_codec == "h264"
        audio_info = inspect_media(output_dir / "Separate.f140.m4a")
        assert audio_info.has_video is False
        assert audio_info.has_audio is True
        assert audio_info.audio_codec == "aac"

    @pytest.mark.parametrize(
        (
            "format_id",
            "filename",
            "extension",
            "has_video",
            "has_audio",
            "video_codec",
            "audio_codec",
        ),
        [
            ("137", "VideoOnly", "mp4", True, False, "h264", None),
            ("140", "AudioOnly", "m4a", False, True, None, "aac"),
        ],
        ids=["video-only", "audio-only"],
    )
    def test_single_stream_downloads_validate_real_media(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        real_media: SimpleNamespace,
        capsys: pytest.CaptureFixture[str],
        format_id: str,
        filename: str,
        extension: str,
        has_video: bool,
        has_audio: bool,
        video_codec: str | None,
        audio_codec: str | None,
    ) -> None:
        install_fake_download(
            monkeypatch,
            e2e_extraction(title=filename),
            format_content(real_media),
        )
        output_dir = tmp_path / "downloads"

        assert (
            main(
                [
                    "download",
                    VALID_URL,
                    "--format",
                    format_id,
                    "--filename",
                    filename,
                    "--output",
                    str(output_dir),
                ]
            )
            == 0
        )

        captured = capsys.readouterr()
        assert f"Format: {format_id}" in captured.out
        assert "Merged:" not in captured.out
        assert captured.err == ""
        expected = output_dir / f"{filename}.{extension}"
        assert [p.name for p in output_dir.iterdir()] == [expected.name]
        info = inspect_media(expected)
        assert info.has_video is has_video
        assert info.has_audio is has_audio
        assert info.video_codec == video_codec
        assert info.audio_codec == audio_codec

    def test_generic_unknown_codec_format_downloads_and_validates(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        real_media: SimpleNamespace,
    ) -> None:
        extraction = generic_extraction()
        generic = extraction.formats[0]
        assert generic.has_video is False
        assert generic.has_audio is False

        selection = select_format(extraction.formats, "best")
        assert selection.format_ids == ("mp4",)
        assert selection.video is generic
        assert selection.audio is None
        assert selection.needs_merge is False
        assert selection.is_audio_only is False
        assert selection.selected_height is None
        by_id = select_formats_by_id(extraction.formats, "mp4")
        assert by_id.format_ids == ("mp4",)
        assert by_id.video is generic
        with pytest.raises(FormatUnavailableError, match="unknown"):
            select_format(extraction.formats, "720p")

        explicit_empty = MediaFormat(
            format_id="empty",
            vcodec="none",
            acodec="none",
        )
        with pytest.raises(FormatUnavailableError):
            select_format([explicit_empty], "best")
        with pytest.raises(InvalidFormatError):
            select_formats_by_id([explicit_empty], "empty")

        install_fake_download(
            monkeypatch,
            extraction,
            format_content(real_media),
        )
        output_dir = tmp_path / "downloads"

        code, stdout, progress = run_cli(
            [
                "download",
                VALID_URL,
                "--format",
                "mp4",
                "--filename",
                "Generic",
                "--output",
                str(output_dir),
            ],
            terminal_progress=True,
        )

        assert code == 0
        progress_output = plain(progress)
        assert "Downloading fmp4" in progress_output
        assert "Downloaded fmp4" in progress_output
        assert "Completed" in progress_output
        summary = plain(stdout)
        assert "Format: mp4" in summary
        assert "Downloaded files:" in summary
        assert "Merged:" not in summary
        assert [p.name for p in output_dir.iterdir()] == ["Generic.mp4"]
        info = inspect_media(output_dir / "Generic.mp4")
        assert info.container == "mp4"
        assert info.has_video is True
        assert info.has_audio is True
        assert info.video_codec == "h264"
        assert info.audio_codec == "aac"

    def test_collision_preserves_existing_outputs_and_removes_only_new_sources(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        real_media: SimpleNamespace,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        install_fake_download(
            monkeypatch,
            e2e_extraction(title="Clash"),
            format_content(real_media),
        )
        output_dir = tmp_path / "downloads"
        output_dir.mkdir()
        existing_merged = output_dir / "Clash.mp4"
        existing_video = output_dir / "Clash.f137.mp4"
        existing_merged.write_bytes(b"existing merged bytes")
        existing_video.write_bytes(b"existing video bytes")

        assert (
            main(
                [
                    "download",
                    VALID_URL,
                    "--format",
                    "137+140",
                    "--filename",
                    "Clash",
                    "--remove-sources",
                    "--output",
                    str(output_dir),
                ]
            )
            == 0
        )

        captured = capsys.readouterr()
        assert "Merged:" in captured.out
        assert "Clash (1).mp4" in normalized_output(captured.out)
        assert captured.err == ""
        assert existing_merged.read_bytes() == b"existing merged bytes"
        assert existing_video.read_bytes() == b"existing video bytes"
        assert {p.name for p in output_dir.iterdir()} == {
            "Clash.mp4",
            "Clash.f137.mp4",
            "Clash (1).mp4",
        }
        info = inspect_media(output_dir / "Clash (1).mp4")
        assert info.container == "mp4"
        assert info.has_video is True
        assert info.has_audio is True
        assert info.video_codec == "h264"
        assert info.audio_codec == "aac"

    def test_real_validation_failure_reports_error_and_cleans_outputs(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        real_media: SimpleNamespace,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        audio_bytes = real_media.audio.read_bytes()
        install_fake_download(
            monkeypatch,
            e2e_extraction(title="Broken"),
            {"18": audio_bytes},
        )
        output_dir = tmp_path / "downloads"

        assert (
            main(
                [
                    "download",
                    VALID_URL,
                    "--format",
                    "18",
                    "--filename",
                    "Broken",
                    "--output",
                    str(output_dir),
                ]
            )
            == 1
        )

        captured = capsys.readouterr()
        assert captured.out == ""
        assert "Error:" in captured.err
        assert "missing an expected video stream" in captured.err
        assert output_dir.exists()
        assert list(output_dir.iterdir()) == []

    def test_missing_ffprobe_executable_stops_before_download(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        real_media: SimpleNamespace,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        fake = install_fake_download(
            monkeypatch,
            e2e_extraction(title="NoProbe"),
            format_content(real_media),
        )
        output_dir = tmp_path / "downloads"
        missing_ffprobe = tmp_path / "no-such-ffprobe"

        assert (
            main(
                [
                    "download",
                    VALID_URL,
                    "--format",
                    "18",
                    "--ffprobe",
                    str(missing_ffprobe),
                    "--output",
                    str(output_dir),
                ]
            )
            == 1
        )

        captured = capsys.readouterr()
        assert captured.out == ""
        assert "Error:" in captured.err
        assert "FFprobe executable not found" in captured.err
        assert not output_dir.exists()
        assert fake.instances == []


@requires_real_ffmpeg
class TestRealProcessingReliability:
    def test_cli_merge_missing_input_reports_error(
        self,
        tmp_path: Path,
        real_media: SimpleNamespace,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        audio = copy_fixture(
            real_media.audio,
            tmp_path / "audio.f140.m4a",
        )
        missing = tmp_path / "missing.f137.mp4"
        output_dir = tmp_path / "output"

        assert (
            main(
                [
                    "process",
                    "merge",
                    str(missing),
                    str(audio),
                    "--output",
                    str(output_dir),
                ]
            )
            == 1
        )

        captured = capsys.readouterr()
        assert captured.out == ""
        assert "Error:" in captured.err
        assert "does not exist" in captured.err
        assert not output_dir.exists()

    def test_cli_remux_corrupt_input_cleans_temporary_output(
        self,
        tmp_path: Path,
        real_media: SimpleNamespace,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        corrupted = tmp_path / "corrupt.mp4"
        corrupted.write_bytes(b"not a media file")
        corrupted_bytes = corrupted.read_bytes()
        output_dir = tmp_path / "output"

        assert (
            main(
                [
                    "process",
                    "remux",
                    str(corrupted),
                    "--container",
                    "mkv",
                    "--output",
                    str(output_dir),
                ]
            )
            == 1
        )

        captured = capsys.readouterr()
        assert captured.out == ""
        assert "Error:" in captured.err
        assert "FFmpeg failed" in captured.err
        assert corrupted.read_bytes() == corrupted_bytes
        assert output_dir.exists()
        assert list(output_dir.iterdir()) == []

    def test_cli_processing_timeout_reports_error_and_cleans_temp(
        self,
        tmp_path: Path,
        real_media: SimpleNamespace,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        video = copy_fixture(
            real_media.video,
            tmp_path / "video.f137.mp4",
        )
        audio = copy_fixture(
            real_media.audio,
            tmp_path / "audio.f140.m4a",
        )
        video_bytes = video.read_bytes()
        audio_bytes = audio.read_bytes()
        output_dir = tmp_path / "output"

        assert (
            main(
                [
                    "process",
                    "merge",
                    str(video),
                    str(audio),
                    "--timeout",
                    "0.0001",
                    "--output",
                    str(output_dir),
                ]
            )
            == 1
        )

        captured = capsys.readouterr()
        assert captured.out == ""
        assert "Error:" in captured.err
        assert "timed out after 0.0001 seconds" in captured.err
        assert video.read_bytes() == video_bytes
        assert audio.read_bytes() == audio_bytes
        assert output_dir.exists()
        assert list(output_dir.iterdir()) == []

    def test_cli_missing_ffmpeg_executable_reports_error(
        self,
        tmp_path: Path,
        real_media: SimpleNamespace,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        source = copy_fixture(
            real_media.muxed_mp4,
            tmp_path / "recording.mp4",
        )
        source_bytes = source.read_bytes()
        output_dir = tmp_path / "output"
        missing_ffmpeg = tmp_path / "no-such-ffmpeg"

        assert (
            main(
                [
                    "process",
                    "remux",
                    str(source),
                    "--container",
                    "mkv",
                    "--ffmpeg",
                    str(missing_ffmpeg),
                    "--output",
                    str(output_dir),
                ]
            )
            == 1
        )

        captured = capsys.readouterr()
        assert captured.out == ""
        assert "Error:" in captured.err
        assert "FFmpeg executable not found" in captured.err
        assert source.read_bytes() == source_bytes
        assert not output_dir.exists()

    def test_cli_output_path_is_file_reports_error(
        self,
        tmp_path: Path,
        real_media: SimpleNamespace,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        source = copy_fixture(
            real_media.muxed_mp4,
            tmp_path / "recording.mp4",
        )
        source_bytes = source.read_bytes()
        output_path = tmp_path / "not-a-directory"
        output_path.write_bytes(b"file, not directory")

        assert (
            main(
                [
                    "process",
                    "remux",
                    str(source),
                    "--container",
                    "mkv",
                    "--output",
                    str(output_path),
                ]
            )
            == 1
        )

        captured = capsys.readouterr()
        assert captured.out == ""
        assert "Error:" in captured.err
        assert "not a directory" in captured.err
        assert output_path.read_bytes() == b"file, not directory"
        assert source.read_bytes() == source_bytes

    def test_cli_remux_same_container_publishes_collision_free_output(
        self,
        tmp_path: Path,
        real_media: SimpleNamespace,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        source = copy_fixture(
            real_media.muxed_mp4,
            tmp_path / "recording.mp4",
        )
        source_bytes = source.read_bytes()

        assert (
            main(
                [
                    "process",
                    "remux",
                    str(source),
                    "--container",
                    "mp4",
                    "--output",
                    str(tmp_path),
                ]
            )
            == 0
        )

        captured = capsys.readouterr()
        assert "Remuxed:" in captured.out
        assert "recording (1).mp4" in normalized_output(captured.out)
        assert captured.err == ""
        output = tmp_path / "recording (1).mp4"
        assert output.is_file()
        assert source.read_bytes() == source_bytes
        assert {p.name for p in tmp_path.iterdir()} == {
            "recording.mp4",
            "recording (1).mp4",
        }
        info = inspect_media(output)
        assert info.container == "mp4"
        assert info.has_video is True
        assert info.has_audio is True
        assert info.video_codec == "h264"
        assert info.audio_codec == "aac"

    def test_real_remux_preserves_multiple_audio_streams(
        self,
        tmp_path: Path,
        real_media: SimpleNamespace,
    ) -> None:
        source = copy_fixture(
            real_media.multi_audio_mp4,
            tmp_path / "source" / "multi.mp4",
        )
        source_bytes = source.read_bytes()
        source_info = inspect_media(source)
        assert len(source_info.video_streams) == 1
        assert len(source_info.audio_streams) == 2
        output_dir = tmp_path / "output"

        processed = remux_media(
            source,
            container="mkv",
            output_dir=output_dir,
        )

        assert processed.operation == "remux"
        assert processed.container == "mkv"
        assert source.read_bytes() == source_bytes
        assert [p.name for p in output_dir.iterdir()] == ["multi.mkv"]
        info = inspect_media(processed.path)
        assert info.container == "mkv"
        assert len(info.video_streams) == 1
        assert len(info.audio_streams) == 2
        assert info.video_codec == "h264"
        assert info.audio_codec == "aac"
        assert [stream.codec_name for stream in info.audio_streams] == [
            "aac",
            "aac",
        ]
        assert info.duration is not None
        assert source_info.duration is not None
        assert abs(info.duration - source_info.duration) <= 1.0

    @pytest.mark.parametrize(
        "progress_callback",
        [False, True],
        ids=["without-progress-callback", "with-progress-callback"],
    )
    def test_real_timeout_terminates_ffmpeg_and_cleans_temp(
        self,
        tmp_path: Path,
        real_media: SimpleNamespace,
        progress_callback: bool,
    ) -> None:
        video = copy_fixture(
            real_media.video,
            tmp_path / "source" / "clip.f137.mp4",
        )
        audio = copy_fixture(
            real_media.audio,
            tmp_path / "source" / "clip.f140.m4a",
        )
        video_bytes = video.read_bytes()
        audio_bytes = audio.read_bytes()
        output_dir = tmp_path / "output"
        selection = FormatSelection(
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
            ),
        )
        events: list[Any] = []

        with pytest.raises(FFmpegExecutionError) as excinfo:
            merge_video_audio(
                video,
                audio,
                selection=selection,
                output_dir=output_dir,
                timeout=0.0001,
                progress_callback=events.append if progress_callback else None,
            )

        error = excinfo.value
        assert error.returncode is None
        assert "timed out after 0.0001 seconds" in str(error)
        assert error.command is not None
        assert Path(error.command[0]).stem == "ffmpeg"
        assert isinstance(error.__cause__, subprocess.TimeoutExpired)
        assert video.read_bytes() == video_bytes
        assert audio.read_bytes() == audio_bytes
        assert output_dir.exists()
        assert list(output_dir.iterdir()) == []
        if progress_callback:
            assert events
            assert events[0].status == "started"
        else:
            assert events == []


@requires_real_ffmpeg
class TestCliInputErrors:
    def test_invalid_urls_report_clean_errors_without_network(
        self,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        assert main(["info", "ftp://example.com/video"]) == 1
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "Error:" in captured.err
        assert "Unsupported URL scheme" in captured.err

        assert main(["download", "not a url"]) == 1
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "Error:" in captured.err
        assert "Invalid media URL" in captured.err


def test_library_generic_download_and_noop_processing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    real_media: SimpleNamespace,
) -> None:
    extraction = generic_extraction()
    selection = select_format(extraction.formats, "best")
    install_fake_ytdlp(
        monkeypatch,
        format_content(real_media),
    )
    output_dir = tmp_path / "downloads"
    events: list[Any] = []

    result = download_media(
        extraction,
        selection,
        output_dir=output_dir,
        progress_callback=events.append,
    )

    assert result.completed is True
    assert result.needs_merge is False
    assert result.is_audio_only is False
    assert result.primary_path.name == "Generic Media.mp4"
    assert [event.status for event in events] == [
        "downloading",
        "finished",
    ]
    assert all(event.format_id == "mp4" for event in events)
    processed = process_download(result)
    assert processed.operation == "none"
    assert processed.path == result.primary_path
    info = inspect_media(processed.path)
    assert info.container == "mp4"
    assert info.has_video is True
    assert info.has_audio is True
    assert info.video_codec == "h264"
    assert info.audio_codec == "aac"
    assert list(output_dir.iterdir()) == [result.primary_path]
