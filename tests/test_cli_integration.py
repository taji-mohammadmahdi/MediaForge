"""Real local-media integration tests for the mediaforge-cli CLI."""

from __future__ import annotations

import io
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from rich.console import Console

from ._integration_helpers import (
    FFMPEG_PATH,
    FFPROBE_PATH,
    available_encoders,
    copy_fixture,
    plain,
    require_tool,
    run_real_ffmpeg,
)
from mediaforge_cli import downloader as downloader_module
from mediaforge_cli.cli import build_parser, main
from mediaforge_cli.cli import download as download_command
from mediaforge_cli.downloader import DownloadedFile, DownloadResult
from mediaforge_cli.extraction import ExtractionResult, MediaMetadata
from mediaforge_cli.formats import FormatSelection, MediaFormat
from mediaforge_cli.validation import ContainerProvenance, inspect_media

VALID_URL = "https://example.com/watch?v=abc123"
requires_real_ffmpeg = pytest.mark.skipif(
    FFMPEG_PATH is None or FFPROBE_PATH is None,
    reason="FFmpeg and FFprobe are required for real CLI integration tests",
)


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


def single_format_download_result(
    extraction: ExtractionResult,
    *,
    source: Path,
    container: str | None,
    provenance: ContainerProvenance | None,
) -> DownloadResult:
    fmt = next(fmt for fmt in extraction.formats if fmt.format_id == "18")
    selection = FormatSelection(video=fmt)
    resolved = source.resolve()
    return DownloadResult(
        metadata=extraction.metadata,
        selection=selection,
        output_dir=resolved.parent,
        files=(
            DownloadedFile(
                format=fmt,
                path=resolved,
                size_bytes=resolved.stat().st_size,
                container=container,
                container_provenance=provenance,
            ),
        ),
    )


def run_interactive_download(
    monkeypatch: pytest.MonkeyPatch,
    extraction: ExtractionResult,
    result: DownloadResult,
    argv: list[str],
) -> tuple[int, str, str]:
    monkeypatch.setattr(download_command, "extract_media", Mock(return_value=extraction))
    monkeypatch.setattr(download_command, "download_media", Mock(return_value=result))
    stdout = io.StringIO()
    console = Console(
        file=stdout,
        width=160,
        color_system=None,
        force_terminal=False,
    )
    progress_stream = io.StringIO()
    progress_console = Console(
        file=progress_stream,
        width=140,
        color_system=None,
        force_terminal=True,
        legacy_windows=False,
    )
    args = build_parser().parse_args(argv)
    code = args.handler(args, console, progress_console=progress_console)
    return code, plain(stdout), plain(progress_stream)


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

        def extract_info(self, url: str, download: bool = True) -> dict[str, Any]:
            format_id = self.options["format"]
            template = self.options["outtmpl"]["default"]
            path = Path(template.replace("%%", "%"))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content_by_format[format_id])
            return {
                "format_id": format_id,
                "filepath": str(path),
                "requested_downloads": [{"format_id": format_id, "filepath": str(path)}],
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

    def test_download_fallback_suffix_explicit_container_reports_processing_stage(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        real_media: SimpleNamespace,
    ) -> None:
        extraction = cli_extraction()
        downloads = tmp_path / "downloads"
        downloads.mkdir()
        mkv_fixture = tmp_path / "source.mkv"
        run_real_ffmpeg(
            [
                "-i",
                str(real_media.muxed),
                "-map",
                "0",
                "-c",
                "copy",
                str(mkv_fixture),
            ]
        )
        source = copy_fixture(mkv_fixture, downloads / "Fallback.mp4")
        result = single_format_download_result(
            extraction,
            source=source,
            container=None,
            provenance=ContainerProvenance.FALLBACK,
        )

        code, summary, progress = run_interactive_download(
            monkeypatch,
            extraction,
            result,
            [
                "download",
                VALID_URL,
                "--format",
                "18",
                "--container",
                "mp4",
                "--filename",
                "Output",
                "--output",
                str(downloads),
            ],
        )

        assert code == 0
        assert "Processing media" in progress
        assert "Remuxing media" in progress
        assert "Validating output" not in progress
        assert "Remuxed:" in summary
        output = downloads / "Output.mp4"
        assert output.is_file()
        assert inspect_media(output).container == "mp4"
        assert inspect_media(source).container == "mkv"

    def test_download_confirmed_matching_container_reports_validation_stage(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        real_media: SimpleNamespace,
    ) -> None:
        extraction = cli_extraction()
        downloads = tmp_path / "downloads"
        downloads.mkdir()
        source = copy_fixture(real_media.muxed, downloads / "Confirmed.mp4")
        result = single_format_download_result(
            extraction,
            source=source,
            container="mp4",
            provenance=ContainerProvenance.CONFIRMED,
        )

        code, summary, progress = run_interactive_download(
            monkeypatch,
            extraction,
            result,
            [
                "download",
                VALID_URL,
                "--format",
                "18",
                "--container",
                "mp4",
                "--filename",
                "Confirmed",
                "--output",
                str(downloads),
            ],
        )

        assert code == 0
        assert "Validating output" in progress
        assert "Processing media" not in progress
        assert "Validated:" in summary
        assert source.is_file()
        assert list(downloads.iterdir()) == [source]

    @pytest.mark.parametrize(
        "provenance",
        [ContainerProvenance.FALLBACK, ContainerProvenance.UNKNOWN],
        ids=["fallback", "unknown"],
    )
    def test_download_untrusted_provenance_matching_actual_reports_validation_stage(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        real_media: SimpleNamespace,
        provenance: ContainerProvenance,
    ) -> None:
        extraction = cli_extraction()
        downloads = tmp_path / "downloads"
        downloads.mkdir()
        source = copy_fixture(real_media.muxed, downloads / "Inspected.mp4")
        result = single_format_download_result(
            extraction,
            source=source,
            container=None,
            provenance=provenance,
        )

        code, summary, progress = run_interactive_download(
            monkeypatch,
            extraction,
            result,
            [
                "download",
                VALID_URL,
                "--format",
                "18",
                "--container",
                "mp4",
                "--filename",
                "Inspected",
                "--output",
                str(downloads),
            ],
        )

        assert code == 0
        assert "Validating output" in progress
        assert "Processing media" not in progress
        assert "Validated:" in summary
        assert source.is_file()
        assert list(downloads.iterdir()) == [source]
