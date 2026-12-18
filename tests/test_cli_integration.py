"""Real local-media integration tests for the MediaForge CLI."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from mediaforge import downloader as downloader_module
from mediaforge.cli import download as download_command
from mediaforge.cli import main
from mediaforge.extraction import ExtractionResult, MediaMetadata
from mediaforge.formats import MediaFormat
from mediaforge.validation import inspect_media

FFMPEG_PATH = shutil.which("ffmpeg")
FFPROBE_PATH = shutil.which("ffprobe")
VALID_URL = "https://example.com/watch?v=abc123"
requires_real_ffmpeg = pytest.mark.skipif(
    FFMPEG_PATH is None or FFPROBE_PATH is None,
    reason="FFmpeg and FFprobe are required for real CLI integration tests",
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
    )
    names: set[str] = set()
    for line in completed.stdout.splitlines():
        parts = line.split()
        if (
            len(parts) >= 2
            and len(parts[0]) == 6
            and parts[0][0] in "VAS"
        ):
            names.add(parts[1])
    return names


def copy_fixture(source: Path, destination: Path) -> Path:
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, destination)
    return destination.resolve()


@pytest.fixture(scope="module")
def real_media(tmp_path_factory: pytest.TempPathFactory) -> SimpleNamespace:
    ffmpeg = require_tool(FFMPEG_PATH, "ffmpeg")
    require_tool(FFPROBE_PATH, "ffprobe")
    encoders = available_encoders(ffmpeg)
    if not {"libx264", "aac"} <= encoders:
        pytest.skip("FFmpeg encoders libx264 and aac are required")
    root = tmp_path_factory.mktemp("mediaforge-cli-real-media")
    video = root / "lecture.f137.mp4"
    run_real_ffmpeg(
        [
            "-f",
            "lavfi",
            "-i",
            "color=c=navy:s=64x48:r=10:d=0.5",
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
    audio = root / "lecture.f140.m4a"
    run_real_ffmpeg(
        [
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=44100:duration=0.5",
            "-vn",
            "-c:a",
            "aac",
            "-b:a",
            "64k",
            str(audio),
        ]
    )
    muxed = root / "muxed.mp4"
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


def cli_extraction() -> ExtractionResult:
    return ExtractionResult(
        metadata=MediaMetadata(
            source_url=VALID_URL,
            webpage_url=VALID_URL,
            id="lecture",
            title="Lecture",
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


def install_real_content_youtube_dl(
    monkeypatch: pytest.MonkeyPatch,
    content_by_format: dict[str, bytes],
) -> type:
    class FakeYoutubeDL:
        instances: list[FakeYoutubeDL] = []

        def __init__(self, options: dict[str, Any]) -> None:
            self.options = options
            type(self).instances.append(self)

        def __enter__(self) -> FakeYoutubeDL:
            return self

        def __exit__(self, *args: object) -> bool:
            return False

        def extract_info(
            self, url: str, download: bool = True
        ) -> dict[str, Any]:
            format_id = self.options["format"]
            template = self.options["outtmpl"]["default"]
            path = Path(template.replace("%%", "%"))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content_by_format[format_id])
            return {
                "format_id": format_id,
                "filepath": str(path),
                "requested_downloads": [
                    {"format_id": format_id, "filepath": str(path)}
                ],
            }

    monkeypatch.setattr(downloader_module, "YoutubeDL", FakeYoutubeDL)
    return FakeYoutubeDL


@requires_real_ffmpeg
class TestRealCliProcessing:
    def test_process_remux_real_media(
        self,
        tmp_path: Path,
        real_media: SimpleNamespace,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        source = copy_fixture(real_media.muxed, tmp_path / "source.mp4")

        assert (
            main(
                [
                    "process",
                    "remux",
                    str(source),
                    "--container",
                    "mkv",
                    "--output",
                    str(tmp_path),
                ]
            )
            == 0
        )

        captured = capsys.readouterr()
        assert "Remuxed:" in captured.out
        assert captured.err == ""
        output = tmp_path / "source.mkv"
        assert output.is_file()
        assert source.is_file()
        info = inspect_media(output)
        assert info.container == "mkv"
        assert info.has_video is True
        assert info.has_audio is True

    def test_process_merge_real_media(
        self,
        tmp_path: Path,
        real_media: SimpleNamespace,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        video = copy_fixture(real_media.video, tmp_path / "lecture.f137.mp4")
        audio = copy_fixture(real_media.audio, tmp_path / "lecture.f140.m4a")

        assert (
            main(
                [
                    "process",
                    "merge",
                    str(video),
                    str(audio),
                    "--output-stem",
                    "Merged",
                    "--output",
                    str(tmp_path),
                ]
            )
            == 0
        )

        captured = capsys.readouterr()
        assert "Merged:" in captured.out
        assert captured.err == ""
        output = tmp_path / "Merged.mp4"
        assert output.is_file()
        assert video.is_file()
        assert audio.is_file()
        info = inspect_media(output)
        assert info.container == "mp4"
        assert info.has_video is True
        assert info.has_audio is True
        assert info.video_codec == "h264"
        assert info.audio_codec == "aac"


@requires_real_ffmpeg
class TestRealCliDownload:
    def test_download_separate_streams_merges_with_real_ffmpeg(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        real_media: SimpleNamespace,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setattr(
            download_command,
            "extract_media",
            Mock(return_value=cli_extraction()),
        )
        install_real_content_youtube_dl(
            monkeypatch,
            {
                "137": real_media.video.read_bytes(),
                "140": real_media.audio.read_bytes(),
                "18": real_media.muxed.read_bytes(),
            },
        )

        assert (
            main(
                [
                    "download",
                    VALID_URL,
                    "--format",
                    "137+140",
                    "--filename",
                    "Lecture",
                    "--output",
                    str(tmp_path),
                ]
            )
            == 0
        )

        captured = capsys.readouterr()
        assert "Format: 137+140" in captured.out
        assert "Merged:" in captured.out
        assert captured.err == ""
        output = tmp_path / "Lecture.mp4"
        assert output.is_file()
        assert (tmp_path / "Lecture.f137.mp4").is_file()
        assert (tmp_path / "Lecture.f140.m4a").is_file()
        info = inspect_media(output)
        assert info.container == "mp4"
        assert info.has_video is True
        assert info.has_audio is True
        assert info.video_codec == "h264"
        assert info.audio_codec == "aac"

    def test_download_muxed_format_validates_without_processing(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        real_media: SimpleNamespace,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setattr(
            download_command,
            "extract_media",
            Mock(return_value=cli_extraction()),
        )
        process_mock = Mock()
        monkeypatch.setattr(download_command, "process_download", process_mock)
        install_real_content_youtube_dl(
            monkeypatch,
            {
                "137": real_media.video.read_bytes(),
                "140": real_media.audio.read_bytes(),
                "18": real_media.muxed.read_bytes(),
            },
        )

        assert (
            main(
                [
                    "download",
                    VALID_URL,
                    "--format",
                    "18",
                    "--filename",
                    "Muxed",
                    "--output",
                    str(tmp_path),
                ]
            )
            == 0
        )

        captured = capsys.readouterr()
        assert "Downloaded files:" in captured.out
        assert "Merged:" not in captured.out
        assert captured.err == ""
        process_mock.assert_not_called()
        output = tmp_path / "Muxed.mp4"
        assert output.is_file()
        info = inspect_media(output)
        assert info.container == "mp4"
        assert info.has_video is True
        assert info.has_audio is True
