"""Regression tests for B3-B6 edge-case hardening."""

from __future__ import annotations

import argparse
import io
import json
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console

from mediaforge_cli import downloader as downloader_module
from mediaforge_cli import validation as validation_module
from mediaforge_cli import extraction as extraction_module
from mediaforge_cli.cli import download as download_command
from mediaforge_cli.cli import main
from mediaforge_cli.cli._common import positive_timeout
from mediaforge_cli.cli._progress import TerminalProgress
from mediaforge_cli.downloader import (
    DownloadedFile,
    DownloadResult,
    download_media,
)
from mediaforge_cli.errors import (
    DiskSpaceError,
    DownloadError,
    ExtractionError,
    FFmpegError,
    InvalidFormatError,
)
from mediaforge_cli.extraction import (
    ExtractionResult,
    MediaMetadata as ExtractionMediaMetadata,
)
from mediaforge_cli.filenames import build_filename, sanitize_filename
from mediaforge_cli.ffmpeg import ProcessedMedia, merge_video_audio, remux_media
from mediaforge_cli.formats import (
    FormatSelection,
    MediaFormat,
    parse_formats,
)
from mediaforge_cli.progress import (
    DownloadProgress,
    FFmpegProgressParser,
    ProcessingProgress,
    format_bytes,
    format_duration,
    format_percentage,
    format_rate,
    parse_ytdlp_progress,
)
from mediaforge_cli.validation import (
    CodecCheck,
    MediaMetadata as ValidationMediaMetadata,
    MediaStream,
    MetadataOutcome,
    MetadataSource,
    ResolutionCheck,
    StreamPresenceCheck,
    ValidatedMedia,
    validate_media,
)

VALID_URL = "https://example.com/watch?v=abc123"
HUGE = 10**400


def make_extraction() -> ExtractionResult:
    return ExtractionResult(
        metadata=ExtractionMediaMetadata(
            source_url=VALID_URL,
            title="Example",
        ),
        formats=(
            MediaFormat(
                format_id="18",
                ext="mp4",
                width=640,
                height=480,
                vcodec="avc1",
                acodec="mp4a",
            ),
        ),
    )


def make_selection(extraction: ExtractionResult) -> FormatSelection:
    return FormatSelection(video=extraction.formats[0])


def install_fake_downloader(
    monkeypatch: pytest.MonkeyPatch,
    handler: Any,
) -> None:
    class FakeYoutubeDL:
        def __init__(self, options: dict[str, Any]) -> None:
            self.options = options

        def __enter__(self) -> FakeYoutubeDL:
            return self

        def __exit__(self, *args: object) -> bool:
            return False

        def extract_info(self, url: str, download: bool = True) -> Any:
            return handler(self, url, download)

    monkeypatch.setattr(downloader_module, "YoutubeDL", FakeYoutubeDL)
    monkeypatch.setattr(
        downloader_module,
        "find_ffprobe",
        lambda executable=None: Path("/fake/ffprobe"),
    )
    monkeypatch.setattr(
        downloader_module,
        "validate_media",
        lambda *args, **kwargs: None,
    )


def output_path_from_template(template: str, extension: str = "mp4") -> Path:
    if template.endswith("%(ext)s"):
        prefix = template[: -len("%(ext)s")].replace("%%", "%")
        return Path(f"{prefix}{extension}")
    return Path(template.replace("%%", "%"))


def download_info(
    fake: Any,
    path: Path,
) -> dict[str, Any]:
    format_id = fake.options["format"]
    return {
        "id": "abc123",
        "format_id": format_id,
        "filepath": str(path),
        "requested_downloads": [{"format_id": format_id, "filepath": str(path)}],
    }


def make_symlink(target: Path, link: Path) -> None:
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("Symbolic links are not supported")


class TestHugeIntegerHandling:
    def test_progress_parser_preserves_huge_byte_counts(self) -> None:
        event = parse_ytdlp_progress(
            {
                "status": "downloading",
                "downloaded_bytes": HUGE,
                "total_bytes": 2 * HUGE,
                "speed": HUGE,
                "fragment_index": HUGE,
                "fragment_count": HUGE,
            }
        )

        assert event is not None
        assert event.downloaded_bytes == HUGE
        assert event.total_bytes == 2 * HUGE
        assert event.speed is None
        assert event.fragment_index == HUGE
        assert event.fragment_count == HUGE
        assert event.fraction == 0.5
        assert event.percentage == 50.0

    def test_progress_formatting_handles_huge_int_without_overflow(
        self,
    ) -> None:
        size = format_bytes(HUGE)

        assert isinstance(size, str)
        assert size.endswith(" PiB")
        assert format_bytes(1024**5) == "1.0 PiB"
        assert format_duration(HUGE) == (
            f"{HUGE // 3600}:{(HUGE % 3600) // 60:02d}:{HUGE % 60:02d}"
        )
        assert format_percentage(HUGE) == "100.0%"
        assert format_rate(HUGE) == f"{size}/s"

    def test_progress_fraction_handles_huge_values(self) -> None:
        download = DownloadProgress(
            status="downloading",
            downloaded_bytes=HUGE,
            total_bytes=2 * HUGE,
        )
        completed = DownloadProgress(
            status="downloading",
            downloaded_bytes=HUGE,
            total_bytes=1,
        )
        processing = ProcessingProgress(
            status="progress",
            out_time_seconds=HUGE,
            duration_seconds=2 * HUGE,
            speed=2.0,
        )

        assert download.fraction == 0.5
        assert completed.fraction == 1.0
        assert processing.fraction == 0.5
        assert processing.remaining_seconds == HUGE
        assert processing.eta_seconds is None

    def test_ffmpeg_progress_parser_ignores_oversized_values(self) -> None:
        parser = FFmpegProgressParser(duration_seconds=HUGE)
        parser.feed_line("out_time=" + "9" * 5000 + ":00:00.000")
        parser.feed_line("total_size=" + "9" * 5000)
        parser.feed_line("speed=" + "9" * 5000 + "x")

        event = parser.feed_line("progress=continue")

        assert event is not None
        assert event.duration_seconds is None
        assert event.out_time_seconds is None
        assert event.total_size_bytes is None
        assert event.speed is None
        assert event.fraction is None

    def test_media_format_handles_huge_integer_fields(self) -> None:
        raw = MediaFormat.from_ytdlp(
            {
                "format_id": "x",
                "width": HUGE,
                "filesize": HUGE,
                "fps": HUGE,
            }
        )
        parsed = parse_formats([{"format_id": "x", "width": HUGE, "filesize": HUGE}])
        direct = MediaFormat(format_id="x", width=HUGE, filesize=HUGE)

        assert raw.width == HUGE
        assert raw.filesize == HUGE
        assert raw.fps is None
        assert parsed[0].width == HUGE
        assert parsed[0].filesize == HUGE
        assert direct.width == HUGE
        assert direct.estimated_size == HUGE
        assert MediaFormat(format_id="x", height=1080.0).height == 1080
        with pytest.raises(InvalidFormatError):
            MediaFormat(format_id="x", fps=HUGE)

    def test_extraction_preserves_huge_integer_metadata(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        info = {
            "webpage_url": VALID_URL,
            "title": "Huge",
            "duration": HUGE,
            "width": HUGE,
            "height": HUGE,
            "view_count": HUGE,
            "formats": [{"format_id": "18", "filesize": HUGE}],
        }

        class FakeYoutubeDL:
            def __init__(self, options: dict[str, Any]) -> None:
                self.options = options

            def __enter__(self) -> FakeYoutubeDL:
                return self

            def __exit__(self, *args: object) -> bool:
                return False

            def extract_info(self, url: str, download: bool = True) -> dict[str, Any]:
                return info

        monkeypatch.setattr(extraction_module, "YoutubeDL", FakeYoutubeDL)
        result = extraction_module.extract_media(VALID_URL)
        direct = ExtractionMediaMetadata(
            source_url=VALID_URL,
            width=HUGE,
            view_count=HUGE,
        )

        assert result.metadata.duration is None
        assert result.metadata.width == HUGE
        assert result.metadata.height == HUGE
        assert result.metadata.view_count == HUGE
        assert result.formats[0].filesize == HUGE
        assert direct.width == HUGE
        assert direct.view_count == HUGE
        with pytest.raises(ExtractionError):
            ExtractionMediaMetadata(source_url=VALID_URL, duration=HUGE)

    def test_validation_handles_huge_integer_values(
        self,
        tmp_path: Path,
    ) -> None:
        path = tmp_path / "media.mp4"
        metadata = ValidationMediaMetadata(
            width=HUGE,
            bitrate=HUGE,
            duration=HUGE,
        )
        stream = MediaStream(
            index=0,
            codec_type="video",
            bit_rate=HUGE,
        )

        assert metadata.width == HUGE
        assert metadata.bitrate == HUGE
        assert stream.bit_rate == HUGE
        with pytest.raises(ValueError, match="expected_duration"):
            validate_media(path, expected_duration=HUGE)
        with pytest.raises(ValueError, match="expected_duration"):
            validate_media(path, expected_metadata=metadata)
        with pytest.raises(ValueError):
            MediaStream(
                index=0,
                codec_type="video",
                duration=HUGE,
            )

    def test_inspect_media_handles_huge_probe_dimensions(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        path = tmp_path / "media.mp4"
        path.write_bytes(b"media bytes")
        payload = {
            "format": {"format_name": "mp4", "duration": "1.0"},
            "streams": [
                {
                    "index": 0,
                    "codec_type": "video",
                    "width": HUGE,
                    "height": "9" * 5000,
                }
            ],
        }
        completed = type(
            "Completed",
            (),
            {
                "returncode": 0,
                "stdout": json.dumps(payload),
                "stderr": "",
            },
        )()
        monkeypatch.setattr(
            validation_module,
            "find_ffprobe",
            lambda executable=None: Path("/fake/ffprobe"),
        )
        monkeypatch.setattr(
            validation_module.subprocess,
            "run",
            lambda *args, **kwargs: completed,
        )

        inspection = validation_module.inspect_media(path)

        assert inspection.width == HUGE
        assert inspection.height is None
        assert inspection.streams[0].width == HUGE
        assert inspection.streams[0].height is None

    def test_downloader_disk_check_handles_huge_file_size(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        url = VALID_URL
        metadata = ExtractionMediaMetadata(
            source_url=url,
            title="Huge",
        )
        fmt = MediaFormat(
            format_id="18",
            ext="mp4",
            filesize=HUGE,
            vcodec="avc1",
            acodec="mp4a",
        )
        extraction = ExtractionResult(metadata=metadata, formats=(fmt,))
        selection = FormatSelection(video=fmt)
        monkeypatch.setattr(
            downloader_module,
            "find_ffprobe",
            lambda executable=None: Path("/fake/ffprobe"),
        )

        with pytest.raises(DiskSpaceError, match="Insufficient disk space"):
            download_media(extraction, selection, output_dir=tmp_path / "outputs")

        assert list((tmp_path / "outputs").iterdir()) == []

    def test_cli_and_ffmpeg_timeouts_handle_huge_integers(
        self,
        tmp_path: Path,
    ) -> None:
        video = tmp_path / "video.mp4"
        audio = tmp_path / "audio.m4a"
        source = tmp_path / "source.mp4"
        for path in (video, audio, source):
            path.write_bytes(b"media")

        with pytest.raises(argparse.ArgumentTypeError):
            positive_timeout(HUGE)
        with pytest.raises(ValueError, match="timeout"):
            merge_video_audio(
                video,
                audio,
                selection=FormatSelection(
                    video=MediaFormat(
                        format_id="137",
                        vcodec="avc1",
                        acodec="none",
                    ),
                    audio=MediaFormat(
                        format_id="140",
                        vcodec="none",
                        acodec="mp4a",
                    ),
                ),
                timeout=HUGE,
            )
        with pytest.raises(ValueError, match="timeout"):
            remux_media(source, container="mp4", timeout=HUGE)

    def test_terminal_progress_handles_huge_values(self) -> None:
        stream = io.StringIO()
        console = Console(
            file=stream,
            width=120,
            color_system=None,
            force_terminal=True,
            legacy_windows=False,
        )
        reporter = TerminalProgress(console, transient=False)

        with reporter:
            reporter.download_progress(
                DownloadProgress(
                    status="downloading",
                    downloaded_bytes=HUGE,
                    total_bytes=2 * HUGE,
                    filename="video.mp4",
                )
            )
            reporter.processing_progress(
                ProcessingProgress(
                    status="progress",
                    operation="merge",
                    out_time_seconds=HUGE,
                    duration_seconds=2 * HUGE,
                )
            )
            assert reporter.enabled is True

        assert "Downloading" in stream.getvalue()
        assert "Merging video and audio" in stream.getvalue()


class TestDownloaderSymlinkLoops:
    def test_symlink_loop_output_directory_raises_download_error(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        extraction = make_extraction()
        selection = make_selection(extraction)
        loop = tmp_path / "loop"
        make_symlink(loop, loop)
        install_fake_downloader(
            monkeypatch,
            lambda fake, url, download: download_info(
                fake,
                output_path_from_template(fake.options["outtmpl"]["default"]),
            ),
        )

        with pytest.raises(DownloadError) as excinfo:
            download_media(extraction, selection, output_dir=loop)

        assert "loop" in str(excinfo.value).lower()
        assert list(tmp_path.iterdir()) == [loop]

    def test_symlink_loop_downloaded_output_cleans_workspace(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        extraction = make_extraction()
        selection = make_selection(extraction)
        output_dir = tmp_path / "outputs"
        output_dir.mkdir()
        existing = output_dir / "keep.txt"
        existing.write_bytes(b"keep me")

        def handler(fake: Any, url: str, download: bool) -> Any:
            path = output_path_from_template(fake.options["outtmpl"]["default"])
            make_symlink(path, path)
            return download_info(fake, path)

        install_fake_downloader(monkeypatch, handler)

        with pytest.raises(DownloadError) as excinfo:
            download_media(extraction, selection, output_dir=output_dir)

        assert "loop" in str(excinfo.value).lower()
        assert existing.read_bytes() == b"keep me"
        assert list(output_dir.iterdir()) == [existing]

    def test_downloader_unexpected_runtime_error_is_preserved_as_cause(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        extraction = make_extraction()
        selection = make_selection(extraction)
        error = RuntimeError("unexpected failure")

        def handler(fake: Any, url: str, download: bool) -> Any:
            path = output_path_from_template(fake.options["outtmpl"]["default"])
            path.write_bytes(b"partial")
            raise error

        install_fake_downloader(monkeypatch, handler)

        with pytest.raises(DownloadError, match="unexpected failure") as exc:
            download_media(extraction, selection, output_dir=tmp_path / "outputs")

        assert exc.value.__cause__ is error
        assert list((tmp_path / "outputs").iterdir()) == []

    def test_cli_reports_symlink_loop_as_domain_error(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        loop = tmp_path / "loop"
        make_symlink(loop, loop)
        extraction = make_extraction()
        monkeypatch.setattr(
            download_command,
            "extract_media",
            lambda url, socket_timeout: extraction,
        )

        assert (
            main(
                [
                    "download",
                    VALID_URL,
                    "--format",
                    "18",
                    "--no-process",
                    "--output",
                    str(loop),
                ]
            )
            == 1
        )

        captured = capsys.readouterr()
        assert captured.out == ""
        assert "Error:" in captured.err
        assert "loop" in captured.err.lower()
        assert "Traceback" not in captured.err


class TestDataclassValidation:
    @pytest.mark.parametrize(
        "kwargs",
        [
            {"ext": 123},
            {"vcodec": 123},
            {"acodec": False},
            {"protocol": []},
            {"format_note": 1},
            {"width": 1920.5},
            {"height": "1080"},
            {"filesize": 1.5},
            {"fps": "30"},
            {"tbr": HUGE},
        ],
    )
    def test_media_format_validates_optional_fields(
        self,
        kwargs: dict[str, Any],
    ) -> None:
        with pytest.raises(InvalidFormatError):
            MediaFormat(format_id="x", **kwargs)

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"video": "bad"},
            {"audio": 123},
        ],
    )
    def test_format_selection_validates_slot_types(
        self,
        kwargs: dict[str, Any],
    ) -> None:
        with pytest.raises(InvalidFormatError):
            FormatSelection(**kwargs)

    def test_extraction_dataclasses_validate_and_normalize(self) -> None:
        metadata = ExtractionMediaMetadata(
            source_url=VALID_URL,
            title="  Trimmed  ",
            width=1080.0,
            view_count=0,
            upload_date=datetime(2026, 1, 15, 12, 0),
        )

        assert metadata.title == "Trimmed"
        assert metadata.width == 1080
        assert metadata.view_count == 0
        assert metadata.upload_date == date(2026, 1, 15)
        with pytest.raises(ExtractionError):
            ExtractionMediaMetadata(source_url=123)  # type: ignore[arg-type]
        with pytest.raises(ExtractionError):
            ExtractionMediaMetadata(source_url=VALID_URL, duration=0)
        with pytest.raises(ExtractionError):
            ExtractionMediaMetadata(source_url=VALID_URL, width=-1)
        with pytest.raises(ExtractionError):
            ExtractionMediaMetadata(source_url=VALID_URL, fps=float("nan"))
        with pytest.raises(ExtractionError):
            ExtractionMediaMetadata(source_url=VALID_URL, view_count=-1)
        with pytest.raises(ExtractionError):
            ExtractionMediaMetadata(
                source_url=VALID_URL,
                upload_date="2026-01-15",  # type: ignore[arg-type]
            )
        with pytest.raises(ExtractionError):
            ExtractionResult(metadata="bad", formats=())  # type: ignore[arg-type]
        with pytest.raises(ExtractionError):
            ExtractionResult(
                metadata=metadata,
                formats=[metadata],  # type: ignore[list-item]
            )
        with pytest.raises(ExtractionError):
            ExtractionResult(
                metadata=metadata,
                formats=("bad",),  # type: ignore[arg-type]
            )
        assert ExtractionResult(metadata=metadata, formats=()).formats == ()

    def test_downloader_dataclasses_validate_invariants(
        self,
        tmp_path: Path,
    ) -> None:
        extraction = make_extraction()
        selection = make_selection(extraction)
        output_dir = tmp_path / "outputs"
        output_dir.mkdir()
        source = output_dir / "Example.mp4"
        source.write_bytes(b"downloaded")
        fmt = selection.formats[0]
        valid_file = DownloadedFile(
            format=fmt,
            path=source,
            size_bytes=source.stat().st_size,
        )

        assert valid_file.is_video is True
        with pytest.raises(DownloadError):
            DownloadedFile(
                format="bad",  # type: ignore[arg-type]
                path=source,
                size_bytes=1,
            )
        with pytest.raises(DownloadError):
            DownloadedFile(
                format=fmt,
                path=Path("relative.mp4"),
                size_bytes=1,
            )
        with pytest.raises(DownloadError):
            DownloadedFile(
                format=fmt,
                path=source,
                size_bytes=0,
            )
        with pytest.raises(DownloadError):
            DownloadedFile(
                format=fmt,
                path=source,
                size_bytes=True,  # type: ignore[arg-type]
            )
        empty_result = DownloadResult(
            metadata=extraction.metadata,
            selection=selection,
            output_dir=output_dir,
            files=(),
        )
        assert empty_result.total_bytes == 0
        assert DownloadResult(
            metadata=extraction.metadata,
            selection=selection,
            output_dir=output_dir,
            files=(valid_file,),
        ).paths == (source,)
        with pytest.raises(DownloadError):
            DownloadResult(
                metadata="bad",  # type: ignore[arg-type]
                selection=selection,
                output_dir=output_dir,
                files=(valid_file,),
            )
        with pytest.raises(DownloadError):
            DownloadResult(
                metadata=extraction.metadata,
                selection="bad",  # type: ignore[arg-type]
                output_dir=output_dir,
                files=(valid_file,),
            )
        with pytest.raises(DownloadError):
            DownloadResult(
                metadata=extraction.metadata,
                selection=selection,
                output_dir=Path("relative"),
                files=(valid_file,),
            )
        with pytest.raises(DownloadError):
            DownloadResult(
                metadata=extraction.metadata,
                selection=selection,
                output_dir=output_dir,
                files=[valid_file],  # type: ignore[arg-type]
            )
        with pytest.raises(DownloadError):
            DownloadResult(
                metadata=extraction.metadata,
                selection=selection,
                output_dir=output_dir,
                files=("bad",),  # type: ignore[arg-type]
            )
        outside = tmp_path / "outside.mp4"
        outside.write_bytes(b"outside")
        outside_file = DownloadedFile(
            format=fmt,
            path=outside,
            size_bytes=outside.stat().st_size,
        )
        with pytest.raises(DownloadError):
            DownloadResult(
                metadata=extraction.metadata,
                selection=selection,
                output_dir=output_dir,
                files=(outside_file,),
            )
        with pytest.raises(DownloadError):
            DownloadResult(
                metadata=extraction.metadata,
                selection=selection,
                output_dir=output_dir,
                files=(valid_file,),
                completed="yes",  # type: ignore[arg-type]
            )

    def test_processed_media_validates_invariants(self, tmp_path: Path) -> None:
        output = tmp_path / "out.mp4"
        source = tmp_path / "source.mp4"
        output.write_bytes(b"output")
        source.write_bytes(b"source")

        valid = ProcessedMedia(
            path=output,
            container=None,
            size_bytes=6,
            operation="none",
            source_paths=(source,),
        )
        assert valid.path == output
        with pytest.raises(FFmpegError):
            ProcessedMedia(
                path=Path("relative.mp4"),
                container="mp4",
                size_bytes=1,
                operation="none",
                source_paths=(source,),
            )
        with pytest.raises(FFmpegError):
            ProcessedMedia(
                path=output,
                container=" ",
                size_bytes=1,
                operation="none",
                source_paths=(source,),
            )
        with pytest.raises(FFmpegError):
            ProcessedMedia(
                path=output,
                container="mp4",
                size_bytes=0,
                operation="none",
                source_paths=(source,),
            )
        with pytest.raises(FFmpegError):
            ProcessedMedia(
                path=output,
                container="mp4",
                size_bytes=True,  # type: ignore[arg-type]
                operation="none",
                source_paths=(source,),
            )
        with pytest.raises(FFmpegError):
            ProcessedMedia(
                path=output,
                container="mp4",
                size_bytes=1,
                operation="bad",  # type: ignore[arg-type]
                source_paths=(source,),
            )
        with pytest.raises(FFmpegError):
            ProcessedMedia(
                path=output,
                container="mp4",
                size_bytes=1,
                operation="none",
                source_paths=(),
            )
        with pytest.raises(FFmpegError):
            ProcessedMedia(
                path=output,
                container="mp4",
                size_bytes=1,
                operation="none",
                source_paths=[source],  # type: ignore[arg-type]
            )
        with pytest.raises(FFmpegError):
            ProcessedMedia(
                path=output,
                container="mp4",
                size_bytes=1,
                operation="none",
                source_paths=(Path("relative.mp4"),),
            )
        resolution_check = ResolutionCheck(
            expected_width=427,
            expected_height=240,
            actual_width=426,
            actual_height=240,
            source=MetadataSource.FORMAT,
            outcome=MetadataOutcome.DIFFERENT,
        )
        codec_check = CodecCheck(
            stream="video",
            expected="vp09.00.31.08",
            actual="vp9",
            source=MetadataSource.FORMAT,
            outcome=MetadataOutcome.MATCH,
        )
        presence_check = StreamPresenceCheck(
            stream="audio",
            expected_present=True,
            actual_present=False,
            source=MetadataSource.FORMAT,
            outcome=MetadataOutcome.DIFFERENT,
        )
        with pytest.raises(FFmpegError, match="resolution_check"):
            ProcessedMedia(
                path=output,
                container="mp4",
                size_bytes=1,
                operation="none",
                source_paths=(source,),
                resolution_check="bad",  # type: ignore[arg-type]
            )
        with pytest.raises(FFmpegError, match="codec_checks must be a tuple"):
            ProcessedMedia(
                path=output,
                container="mp4",
                size_bytes=1,
                operation="none",
                source_paths=(source,),
                codec_checks=[codec_check],  # type: ignore[arg-type]
            )
        with pytest.raises(FFmpegError, match="must contain CodecCheck instances"):
            ProcessedMedia(
                path=output,
                container="mp4",
                size_bytes=1,
                operation="none",
                source_paths=(source,),
                codec_checks=("bad",),  # type: ignore[arg-type]
            )
        with pytest.raises(FFmpegError, match="stream_presence_checks must be a tuple"):
            ProcessedMedia(
                path=output,
                container="mp4",
                size_bytes=1,
                operation="none",
                source_paths=(source,),
                stream_presence_checks=[presence_check],  # type: ignore[arg-type]
            )
        with pytest.raises(
            FFmpegError,
            match="must contain StreamPresenceCheck instances",
        ):
            ProcessedMedia(
                path=output,
                container="mp4",
                size_bytes=1,
                operation="none",
                source_paths=(source,),
                stream_presence_checks=("bad",),  # type: ignore[arg-type]
            )
        valid_with_checks = ProcessedMedia(
            path=output,
            container="mp4",
            size_bytes=6,
            operation="none",
            source_paths=(source,),
            resolution_check=resolution_check,
            codec_checks=(codec_check,),
            stream_presence_checks=(presence_check,),
        )
        assert valid_with_checks.resolution_check is resolution_check
        assert valid_with_checks.codec_checks == (codec_check,)
        assert valid_with_checks.stream_presence_checks == (presence_check,)

    def test_validation_dataclasses_validate_invariants(
        self,
        tmp_path: Path,
    ) -> None:
        stream = MediaStream(
            index=0,
            codec_type=" Video ",
            width=1280,
            height=720,
            codec_name="h264",
        )
        metadata = ValidationMediaMetadata(streams=(stream,))
        path = tmp_path / "movie.mp4"

        assert stream.codec_type == "video"
        assert metadata.width == 1280
        assert metadata.height == 720
        assert metadata.video_codec == "h264"
        with pytest.raises(ValueError):
            MediaStream(index=-1, codec_type="video")
        with pytest.raises(ValueError):
            MediaStream(index=True, codec_type="video")  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            MediaStream(index=0, codec_type="  ")
        with pytest.raises(ValueError):
            MediaStream(index=0, codec_type="video", width=0)
        with pytest.raises(TypeError):
            MediaStream(index=0, codec_type="video", width="1280")  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            MediaStream(index=0, codec_type="video", duration=0)
        with pytest.raises(ValueError):
            MediaStream(index=0, codec_type="video", duration=float("nan"))
        with pytest.raises(TypeError):
            MediaStream(index=0, codec_type="video", attached_pic=1)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            ValidationMediaMetadata(path=Path("relative.mp4"))
        with pytest.raises(TypeError):
            ValidationMediaMetadata(path="/tmp/movie.mp4")  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            ValidationMediaMetadata(streams=[stream])  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            ValidationMediaMetadata(streams=("bad",))  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            ValidationMediaMetadata(streams=(stream,), width=1920)
        with pytest.raises(ValueError):
            ValidationMediaMetadata(duration=float("nan"))
        with pytest.raises(ValueError):
            ValidationMediaMetadata(size_bytes=0)
        with pytest.raises(ValueError, match="expected_duration"):
            validate_media(
                path,
                expected_metadata=ValidationMediaMetadata(duration=-1.0),
            )
        validated = ValidatedMedia(
            inspection=ValidationMediaMetadata(
                path=path,
                size_bytes=10,
            )
        )
        assert validated.path == path
        with pytest.raises(TypeError):
            ValidatedMedia(inspection="bad")  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            ValidatedMedia(inspection=ValidationMediaMetadata(size_bytes=10))
        with pytest.raises(ValueError):
            ValidatedMedia(inspection=ValidationMediaMetadata(path=path))

    def test_progress_dataclasses_validate_field_types(self) -> None:
        with pytest.raises(ValueError):
            DownloadProgress(status="bogus")  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            DownloadProgress(
                status="downloading",
                downloaded_bytes="1",  # type: ignore[arg-type]
            )
        with pytest.raises(TypeError):
            DownloadProgress(
                status="downloading",
                downloaded_bytes=True,  # type: ignore[arg-type]
            )
        with pytest.raises(TypeError):
            DownloadProgress(
                status="downloading",
                speed="fast",  # type: ignore[arg-type]
            )
        with pytest.raises(TypeError):
            DownloadProgress(
                status="downloading",
                filename=123,  # type: ignore[arg-type]
            )
        with pytest.raises(ValueError):
            ProcessingProgress(status="bogus")  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            ProcessingProgress(status="started", operation=123)  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            ProcessingProgress(
                status="progress",
                out_time_seconds="1",  # type: ignore[arg-type]
            )
        with pytest.raises(TypeError):
            ProcessingProgress(
                status="progress",
                total_size_bytes=True,  # type: ignore[arg-type]
            )
        assert ProcessingProgress(status="started", operation="other").operation == "other"


class TestSurrogateFilenameSanitization:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("\ud800", "\ufffd"),
            ("\udc00", "\ufffd"),
            ("a\ud800b\udc00c", "a\ufffdb\ufffdc"),
            ("\ud83d\ude00", "\U0001f600"),
            ("\U0001f600", "\U0001f600"),
            ("سلام دنیا", "سلام دنیا"),
            ("Cafe\u0301", "Caf\u00e9"),
            ("a\ud800\ud83d\ude00b", "a\ufffd\U0001f600b"),
        ],
    )
    def test_sanitizes_surrogates_and_preserves_valid_unicode(
        self,
        raw: str,
        expected: str,
    ) -> None:
        result = sanitize_filename(raw)

        assert result == expected
        assert result.encode("utf-8").decode("utf-8") == expected
        assert all(not (0xD800 <= ord(char) <= 0xDFFF) for char in result)

    def test_surrogate_sanitization_respects_max_bytes(self) -> None:
        result = sanitize_filename("\ud800abcdef", max_bytes=4)

        assert result == "\ufffda"
        assert len(result.encode("utf-8")) <= 4
        assert all(not (0xD800 <= ord(char) <= 0xDFFF) for char in result)

    def test_replacement_and_fallback_surrogates_are_sanitized(self) -> None:
        assert sanitize_filename("a:b", replacement="\ud800") == "a\ufffdb"
        assert sanitize_filename("a:b", replacement="\ud83d\ude00") == "a\U0001f600b"
        assert sanitize_filename("", fallback="\ud800") == "\ufffd"

    def test_build_filename_handles_surrogate_stems(self) -> None:
        result = build_filename("../\ud800\ud83d\ude00", "mp4")

        assert result == ".._\ufffd\U0001f600.mp4"
        assert "/" not in result
        assert "\\" not in result
        result.encode("utf-8")
