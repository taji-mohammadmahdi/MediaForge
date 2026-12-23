"""Tests for the mediaforge-cli command-line interface."""

from __future__ import annotations

import argparse
from datetime import date
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from rich.console import Console

from mediaforge_cli import __version__
from mediaforge_cli.cli import build_parser, main
from mediaforge_cli.cli import download as download_command
from mediaforge_cli.cli import info as info_command
from mediaforge_cli.cli import process as process_command
from mediaforge_cli.cli._common import (
    format_duration,
    format_size,
    operation_label,
    positive_timeout,
    processing_container,
)
from mediaforge_cli.downloader import DownloadedFile, DownloadResult
from mediaforge_cli.duration import StreamDurationCheck, StreamDurationOutcome
from mediaforge_cli.errors import (
    AuthenticationRequiredError,
    DiskSpaceError,
    DownloadError,
    ExtractionError,
    FFmpegError,
    FFmpegExecutionError,
    FFmpegNotFoundError,
    FormatUnavailableError,
    InterruptedDownloadError,
    InvalidURLError,
    MediaForgeError,
    MediaUnavailableError,
    NetworkError,
    OutputValidationError,
    PermissionDeniedError,
    UnsupportedURLError,
)
from mediaforge_cli.extraction import (
    DEFAULT_SOCKET_TIMEOUT,
    ExtractionResult,
    MediaMetadata,
)
from mediaforge_cli.ffmpeg import ProcessedMedia
from mediaforge_cli.formats import FormatSelection, MediaFormat, select_formats_by_id
from mediaforge_cli.validation import (
    CodecCheck,
    ContainerCheck,
    MetadataOutcome,
    MetadataSource,
    ResolutionCheck,
    StreamPresenceCheck,
)

VALID_URL = "https://example.com/watch?v=abc123"
VALID_FFMPEG = "/custom/tools/ffmpeg"
VALID_FFPROBE = "/custom/tools/ffprobe"


def make_console() -> tuple[Console, StringIO]:
    stream = StringIO()
    console = Console(
        file=stream,
        width=180,
        color_system=None,
        force_terminal=False,
    )
    return console, stream


def sample_formats() -> tuple[MediaFormat, ...]:
    return (
        MediaFormat(
            format_id="137",
            ext="mp4",
            width=1920,
            height=1080,
            fps=30.0,
            vcodec="avc1",
            acodec="none",
            tbr=4500.0,
            filesize=123456789,
        ),
        MediaFormat(
            format_id="18",
            ext="mp4",
            width=1280,
            height=720,
            fps=30.0,
            vcodec="avc1",
            acodec="mp4a",
            tbr=2500.0,
            filesize=12345678,
        ),
        MediaFormat(
            format_id="140",
            ext="m4a",
            vcodec="none",
            acodec="mp4a",
            abr=128.0,
            audio_channels=2,
            filesize=1234567,
        ),
    )


def make_extraction(
    *,
    formats: tuple[MediaFormat, ...] | None = None,
    title: str | None = "Example Video",
    identifier: str | None = "abc123",
    description: str | None = "An example description",
    source_url: str = VALID_URL,
) -> ExtractionResult:
    return ExtractionResult(
        metadata=MediaMetadata(
            source_url=source_url,
            webpage_url=source_url,
            id=identifier,
            title=title,
            description=description,
            uploader="Example Uploader",
            extractor="generic",
            duration=123.5,
            width=1920,
            height=1080,
            fps=30.0,
            view_count=1234,
            upload_date=date(2026, 1, 15),
        ),
        formats=formats if formats is not None else sample_formats(),
    )


def make_download_result(
    extraction: ExtractionResult,
    selection: FormatSelection,
    output_dir: str | Path = ".",
    *,
    filename_stem: str | None = None,
) -> DownloadResult:
    directory = Path(output_dir).expanduser().resolve()
    base = filename_stem or extraction.metadata.title or extraction.metadata.id or "media"
    separate = len(selection.formats) > 1
    files: list[DownloadedFile] = []
    for fmt in selection.formats:
        stem = f"{base}.f{fmt.format_id}" if separate else base
        extension = fmt.ext or "bin"
        path = (directory / f"{stem}.{extension}").resolve()
        files.append(
            DownloadedFile(
                format=fmt,
                path=path,
                size_bytes=fmt.estimated_size or 1024,
            )
        )
    return DownloadResult(
        metadata=extraction.metadata,
        selection=selection,
        output_dir=directory,
        files=tuple(files),
    )


def make_processed_result(
    download: DownloadResult,
    *,
    container: str | None = None,
    output_dir: str | Path | None = None,
    output_stem: str | None = None,
) -> ProcessedMedia:
    directory = (
        Path(output_dir).expanduser().resolve() if output_dir is not None else download.output_dir
    )
    if download.needs_merge:
        target = container or "mp4"
        stem = output_stem or download.metadata.title or download.metadata.id or "media"
        path = (directory / f"{stem}.{target}").resolve()
        return ProcessedMedia(
            path=path,
            container=target,
            size_bytes=4096,
            operation="merge",
            source_paths=download.paths,
        )
    source = download.primary_path
    current = source.suffix.lstrip(".").lower() or None
    target = container
    if target is None or target == current:
        return ProcessedMedia(
            path=source,
            container=current,
            size_bytes=download.files[0].size_bytes,
            operation="none",
            source_paths=(source,),
        )
    stem = output_stem or source.stem
    path = (directory / f"{stem}.{target}").resolve()
    return ProcessedMedia(
        path=path,
        container=target,
        size_bytes=4096,
        operation="remux",
        source_paths=(source,),
    )


@pytest.fixture
def info_extract(monkeypatch: pytest.MonkeyPatch) -> Mock:
    mock = Mock(return_value=make_extraction())
    monkeypatch.setattr(info_command, "extract_media", mock)
    return mock


@pytest.fixture
def download_api(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    extraction = make_extraction()
    extract_mock = Mock(return_value=extraction)

    def fake_download(
        extraction_arg: ExtractionResult,
        selection_arg: FormatSelection,
        **kwargs: object,
    ) -> DownloadResult:
        return make_download_result(
            extraction_arg,
            selection_arg,
            str(kwargs["output_dir"]),
            filename_stem=kwargs.get("filename_stem"),  # type: ignore[arg-type]
        )

    download_mock = Mock(side_effect=fake_download)

    def fake_process(
        download_arg: DownloadResult,
        **kwargs: object,
    ) -> ProcessedMedia:
        return make_processed_result(
            download_arg,
            container=kwargs.get("container"),  # type: ignore[arg-type]
            output_dir=kwargs.get("output_dir"),  # type: ignore[arg-type]
            output_stem=kwargs.get("output_stem"),  # type: ignore[arg-type]
        )

    process_mock = Mock(side_effect=fake_process)
    monkeypatch.setattr(download_command, "extract_media", extract_mock)
    monkeypatch.setattr(download_command, "download_media", download_mock)
    monkeypatch.setattr(download_command, "process_download", process_mock)
    return SimpleNamespace(
        extraction=extraction,
        extract=extract_mock,
        download=download_mock,
        process=process_mock,
    )


@pytest.fixture
def process_api(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> SimpleNamespace:
    processed = ProcessedMedia(
        path=(tmp_path / "Merged.mp4").resolve(),
        container="mp4",
        size_bytes=2048,
        operation="merge",
        source_paths=(
            (tmp_path / "video.mp4").resolve(),
            (tmp_path / "audio.m4a").resolve(),
        ),
    )
    remux_processed = ProcessedMedia(
        path=(tmp_path / "Remuxed.mkv").resolve(),
        container="mkv",
        size_bytes=4096,
        operation="remux",
        source_paths=((tmp_path / "source.mp4").resolve(),),
    )
    merge_mock = Mock(return_value=processed)
    remux_mock = Mock(return_value=remux_processed)
    monkeypatch.setattr(process_command, "merge_video_audio", merge_mock)
    monkeypatch.setattr(process_command, "remux_media", remux_mock)
    return SimpleNamespace(
        merge=merge_mock,
        remux=remux_mock,
        processed=processed,
        remux_processed=remux_processed,
    )


def test_version_is_nonempty_string() -> None:
    assert isinstance(__version__, str)
    assert __version__


def test_version_flag_exits_zero(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["--version"])

    assert excinfo.value.code == 0
    captured = capsys.readouterr()
    assert "mediaforge-cli" in captured.out.lower()


def test_main_returns_zero_without_arguments() -> None:
    assert main([]) == 0


class TestParserRegistration:
    def test_main_without_arguments_prints_help(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert main([]) == 0
        captured = capsys.readouterr()
        assert "usage: mediaforge-cli" in captured.out
        assert "info" in captured.out
        assert "download" in captured.out
        assert "process" in captured.out
        assert captured.err == ""

    def test_top_level_help_lists_commands(self, capsys: pytest.CaptureFixture[str]) -> None:
        with pytest.raises(SystemExit) as excinfo:
            main(["--help"])

        assert excinfo.value.code == 0
        captured = capsys.readouterr()
        assert "usage: mediaforge-cli" in captured.out
        assert "info" in captured.out
        assert "download" in captured.out
        assert "process" in captured.out
        assert captured.err == ""

    @pytest.mark.parametrize(
        "argv",
        [
            ["info", "--help"],
            ["download", "--help"],
            ["process", "--help"],
            ["process", "merge", "--help"],
            ["process", "remux", "--help"],
        ],
        ids=["info", "download", "process", "merge", "remux"],
    )
    def test_subcommand_help_succeeds(
        self, argv: list[str], capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit) as excinfo:
            main(argv)

        assert excinfo.value.code == 0
        captured = capsys.readouterr()
        assert f"usage: mediaforge-cli {argv[0]}" in captured.out
        assert captured.err == ""

    def test_info_help_lists_options(self, capsys: pytest.CaptureFixture[str]) -> None:
        with pytest.raises(SystemExit):
            main(["info", "--help"])
        output = capsys.readouterr().out
        assert "--socket-timeout" in output

    def test_download_help_lists_options(self, capsys: pytest.CaptureFixture[str]) -> None:
        with pytest.raises(SystemExit):
            main(["download", "--help"])
        output = capsys.readouterr().out
        for option in (
            "--quality",
            "--format",
            "--output",
            "--filename",
            "--socket-timeout",
            "--container",
            "--no-process",
            "--remove-sources",
            "--ffmpeg",
            "--ffprobe",
            "--process-timeout",
            "--duration-drift-limit",
            "--stream-duration-tolerance",
            "--strict-stream-durations",
            "--strict-duration-drift",
        ):
            assert option in output
        normalized = " ".join(output.split())
        assert "effective duration tolerance in either direction" in normalized
        assert "cannot be verified" in normalized
        assert "cannot be verified because per-stream durations are unavailable" in normalized
        assert "Matroska/WebM" in normalized

    def test_process_help_lists_operations(self, capsys: pytest.CaptureFixture[str]) -> None:
        with pytest.raises(SystemExit):
            main(["process", "--help"])
        output = capsys.readouterr().out
        assert "merge" in output
        assert "remux" in output

    @pytest.mark.parametrize("operation", ["merge", "remux"])
    def test_processing_help_lists_common_options(
        self, operation: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit):
            main(["process", operation, "--help"])
        output = capsys.readouterr().out
        for option in (
            "--container",
            "--output",
            "--output-stem",
            "--ffmpeg",
            "--ffprobe",
            "--timeout",
            "--stream-duration-tolerance",
            "--strict-stream-durations",
        ):
            assert option in output
        normalized = " ".join(output.split())
        assert "cannot be verified because per-stream durations are unavailable" in normalized
        assert "Matroska/WebM" in normalized

    def test_parser_registers_info_command(self) -> None:
        args = build_parser().parse_args(["info", VALID_URL])
        assert args.command == "info"
        assert args.url == VALID_URL
        assert callable(args.handler)

    def test_parser_registers_download_command(self) -> None:
        args = build_parser().parse_args(["download", VALID_URL])
        assert args.command == "download"
        assert args.url == VALID_URL
        assert callable(args.handler)

    @pytest.mark.parametrize("operation", ["merge", "remux"])
    def test_parser_registers_process_commands(self, operation: str) -> None:
        argv = ["process", operation, "input"]
        if operation == "merge":
            argv.append("audio.m4a")
        else:
            argv.extend(["--container", "mkv"])
        args = build_parser().parse_args(argv)
        assert args.command == "process"
        assert args.process_command == operation
        assert callable(args.handler)


class TestArgumentDefaultsAndParsing:
    def test_info_defaults(self) -> None:
        args = build_parser().parse_args(["info", VALID_URL])
        assert args.socket_timeout == DEFAULT_SOCKET_TIMEOUT

    def test_download_defaults(self) -> None:
        args = build_parser().parse_args(["download", VALID_URL])
        assert args.quality == "best"
        assert args.format_spec is None
        assert args.output == "."
        assert args.filename is None
        assert args.socket_timeout == DEFAULT_SOCKET_TIMEOUT
        assert args.container is None
        assert args.no_process is False
        assert args.remove_sources is False
        assert args.ffmpeg is None
        assert args.ffprobe is None
        assert args.process_timeout is None

    def test_download_quality_is_normalized(self) -> None:
        args = build_parser().parse_args(["download", VALID_URL, "--quality", "720P"])
        assert args.quality == "720p"

    def test_download_format_spec_is_parsed(self) -> None:
        args = build_parser().parse_args(["download", VALID_URL, "--format", "137+140"])
        assert args.format_spec == "137+140"

    def test_download_timeouts_are_converted_to_float(self) -> None:
        args = build_parser().parse_args(
            [
                "download",
                VALID_URL,
                "--socket-timeout",
                "4.5",
                "--process-timeout",
                "9",
            ]
        )
        assert args.socket_timeout == 4.5
        assert args.process_timeout == 9.0

    def test_download_container_is_normalized(self) -> None:
        args = build_parser().parse_args(["download", VALID_URL, "--container", "MKV"])
        assert args.container == "mkv"

    def test_download_boolean_flags(self) -> None:
        args = build_parser().parse_args(
            [
                "download",
                VALID_URL,
                "--no-process",
                "--remove-sources",
            ]
        )
        assert args.no_process is True
        assert args.remove_sources is True

    def test_merge_defaults(self) -> None:
        args = build_parser().parse_args(["process", "merge", "video.mp4", "audio.m4a"])
        assert args.video == "video.mp4"
        assert args.audio == "audio.m4a"
        assert args.container is None
        assert args.output is None
        assert args.output_stem is None
        assert args.ffmpeg is None
        assert args.ffprobe is None
        assert args.timeout is None

    def test_merge_timeout_is_converted_to_float(self) -> None:
        args = build_parser().parse_args(
            [
                "process",
                "merge",
                "video.mp4",
                "audio.m4a",
                "--timeout",
                "7.5",
            ]
        )
        assert args.timeout == 7.5

    def test_remux_container_is_normalized(self) -> None:
        args = build_parser().parse_args(["process", "remux", "source.mp4", "--container", ".MKV"])
        assert args.container == "mkv"


class TestUsageErrors:
    @pytest.mark.parametrize(
        "argv",
        [
            ["info"],
            ["download"],
            ["process"],
            ["process", "merge"],
            ["process", "merge", "video.mp4"],
            ["process", "remux"],
            ["process", "remux", "source.mp4"],
        ],
        ids=[
            "info-url",
            "download-url",
            "process-operation",
            "merge-audio",
            "merge-audio-after-video",
            "remux-source",
            "remux-container",
        ],
    )
    def test_missing_required_arguments_exit_two(
        self, argv: list[str], capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit) as excinfo:
            main(argv)

        assert excinfo.value.code == 2
        captured = capsys.readouterr()
        assert "usage: mediaforge-cli" in captured.err
        assert "required" in captured.err

    def test_unknown_command_exits_two(self, capsys: pytest.CaptureFixture[str]) -> None:
        with pytest.raises(SystemExit) as excinfo:
            main(["unknown"])

        assert excinfo.value.code == 2
        assert "invalid choice" in capsys.readouterr().err

    @pytest.mark.parametrize(
        "argv",
        [
            ["info", VALID_URL, "--socket-timeout", "0"],
            ["info", VALID_URL, "--socket-timeout", "-1"],
            ["info", VALID_URL, "--socket-timeout", "abc"],
            ["info", VALID_URL, "--socket-timeout", "inf"],
            ["info", VALID_URL, "--socket-timeout", "nan"],
            ["download", VALID_URL, "--socket-timeout", "0"],
            ["download", VALID_URL, "--process-timeout", "-2"],
            ["process", "merge", "video.mp4", "audio.m4a", "--timeout", "0"],
            [
                "process",
                "remux",
                "source.mp4",
                "--container",
                "mp4",
                "--timeout",
                "inf",
            ],
        ],
        ids=[
            "info-zero",
            "info-negative",
            "info-nonnumeric",
            "info-infinite",
            "info-nan",
            "download-socket-zero",
            "download-process-negative",
            "merge-timeout-zero",
            "remux-timeout-infinite",
        ],
    )
    def test_invalid_timeouts_exit_two(
        self, argv: list[str], capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit) as excinfo:
            main(argv)

        assert excinfo.value.code == 2
        captured = capsys.readouterr()
        assert "invalid timeout" in captured.err

    def test_invalid_quality_exits_two(self, capsys: pytest.CaptureFixture[str]) -> None:
        with pytest.raises(SystemExit) as excinfo:
            main(["download", VALID_URL, "--quality", "4k"])

        assert excinfo.value.code == 2
        captured = capsys.readouterr()
        assert "Unsupported quality" in captured.err

    def test_quality_and_format_are_mutually_exclusive(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit) as excinfo:
            main(
                [
                    "download",
                    VALID_URL,
                    "--quality",
                    "720p",
                    "--format",
                    "18",
                ]
            )

        assert excinfo.value.code == 2
        assert "not allowed with argument" in capsys.readouterr().err

    @pytest.mark.parametrize(
        "argv",
        [
            ["download", VALID_URL, "--container", "avi"],
            [
                "process",
                "merge",
                "video.mp4",
                "audio.m4a",
                "--container",
                "avi",
            ],
            [
                "process",
                "remux",
                "source.mp4",
                "--container",
                "avi",
            ],
        ],
        ids=["download", "merge", "remux"],
    )
    def test_invalid_container_exits_two(
        self, argv: list[str], capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit) as excinfo:
            main(argv)

        assert excinfo.value.code == 2
        assert "unsupported container" in capsys.readouterr().err

    @pytest.mark.parametrize(
        "argv",
        [
            ["download", VALID_URL, "--quality", "720p", "--format", "18"],
            ["download", VALID_URL, "--format"],
        ],
        ids=["mutually-exclusive", "missing-format-value"],
    )
    def test_selection_argument_errors_exit_two(self, argv: list[str]) -> None:
        with pytest.raises(SystemExit) as excinfo:
            main(argv)
        assert excinfo.value.code == 2

    def test_remux_requires_container_before_running(self, process_api: SimpleNamespace) -> None:
        with pytest.raises(SystemExit) as excinfo:
            main(["process", "remux", "source.mp4"])
        assert excinfo.value.code == 2
        process_api.remux.assert_not_called()


class TestCommonHelpers:
    @pytest.mark.parametrize(
        ("size_bytes", "expected"),
        [
            (None, "unknown"),
            (0, "0 B"),
            (1023, "1023 B"),
            (1024, "1.0 KiB"),
            (1024 * 1024, "1.0 MiB"),
            (5 * 1024**3, "5.0 GiB"),
            (2 * 1024**4, "2.0 TiB"),
        ],
    )
    def test_format_size(self, size_bytes: int | None, expected: str) -> None:
        assert format_size(size_bytes) == expected

    @pytest.mark.parametrize(
        ("seconds", "expected"),
        [
            (None, None),
            (0.0, "0:00"),
            (59.9, "0:59"),
            (60.0, "1:00"),
            (123.5, "2:03"),
            (3661.0, "1:01:01"),
        ],
    )
    def test_format_duration(self, seconds: float | None, expected: str | None) -> None:
        assert format_duration(seconds) == expected

    @pytest.mark.parametrize(
        ("operation", "expected"),
        [
            ("merge", "Merged"),
            ("remux", "Remuxed"),
            ("none", "Validated"),
            ("other", "Processed"),
        ],
    )
    def test_operation_label(self, operation: str, expected: str) -> None:
        assert operation_label(operation) == expected

    @pytest.mark.parametrize("value", ["0", "-1", "abc", "inf", "nan"])
    def test_positive_timeout_rejects_invalid_values(self, value: str) -> None:
        with pytest.raises(argparse.ArgumentTypeError):
            positive_timeout(value)

    def test_positive_timeout_accepts_positive_numbers(self) -> None:
        assert positive_timeout("2.5") == 2.5
        assert positive_timeout("30") == 30.0

    @pytest.mark.parametrize(
        ("value", "expected"),
        [("mp4", "mp4"), ("MKV", "mkv"), (".Mp4", "mp4")],
    )
    def test_processing_container_normalizes_values(self, value: str, expected: str) -> None:
        assert processing_container(value) == expected

    def test_processing_container_rejects_unknown_values(self) -> None:
        with pytest.raises(argparse.ArgumentTypeError):
            processing_container("avi")


class TestInfoRendering:
    def test_renders_metadata_and_formats(self) -> None:
        console, stream = make_console()
        info_command.render_media_info(make_extraction(), console)
        output = stream.getvalue()

        assert "Title: Example Video" in output
        assert "ID: abc123" in output
        assert f"URL: {VALID_URL}" in output
        assert "Uploader: Example Uploader" in output
        assert "Extractor: generic" in output
        assert "Duration: 2:03 (123.5 seconds)" in output
        assert "Resolution: 1920x1080" in output
        assert "FPS: 30" in output
        assert "Views: 1,234" in output
        assert "Upload date: 2026-01-15" in output
        assert "Description: An example description" in output
        assert "Available formats (3)" in output

        assert "137" in output
        assert "video only" in output
        assert "1920x1080 @ 30 fps" in output
        assert "avc1" in output
        assert "none" in output
        assert "4500 kbps" in output
        assert "117.7 MiB" in output

        assert "18" in output
        assert "video+audio" in output
        assert "1280x720 @ 30 fps" in output
        assert "mp4a" in output
        assert "2500 kbps" in output
        assert "11.8 MiB" in output

        assert "140" in output
        assert "audio only" in output
        assert "128 kbps" in output
        assert "1.2 MiB" in output
        assert "m4a" in output

    def test_handles_missing_optional_metadata(self) -> None:
        console, stream = make_console()
        result = ExtractionResult(
            metadata=MediaMetadata(source_url=VALID_URL),
            formats=(MediaFormat(format_id="1"),),
        )
        info_command.render_media_info(result, console)
        output = stream.getvalue()

        assert "Title: Unknown title" in output
        assert f"URL: {VALID_URL}" in output
        assert "Available formats (1)" in output
        assert "unknown" in output
        for label in (
            "ID:",
            "Uploader:",
            "Extractor:",
            "Duration:",
            "Resolution:",
            "FPS:",
            "Views:",
            "Upload date:",
            "Description:",
        ):
            assert label not in output

    def test_handles_no_formats(self) -> None:
        console, stream = make_console()
        result = ExtractionResult(
            metadata=MediaMetadata(source_url=VALID_URL, title="No formats"),
            formats=(),
        )
        info_command.render_media_info(result, console)
        output = stream.getvalue()

        assert "Title: No formats" in output
        assert "Formats: none" in output
        assert "Available formats" not in output

    def test_renders_muxed_normalized_format_with_audio_ext_none(self) -> None:
        console, stream = make_console()
        result = ExtractionResult(
            metadata=MediaMetadata(source_url=VALID_URL, title="Muxed"),
            formats=(
                MediaFormat.from_ytdlp(
                    {
                        "format_id": "hls-720",
                        "ext": "mp4",
                        "vcodec": "avc1.64001f",
                        "acodec": "mp4a.40.2",
                        "video_ext": "mp4",
                        "audio_ext": "none",
                        "resolution": "720x576",
                    }
                ),
            ),
        )

        info_command.render_media_info(result, console)
        output = stream.getvalue()

        assert "hls-720" in output
        assert "video+audio" in output

    def test_escapes_markup_in_metadata_and_format_values(self) -> None:
        console, stream = make_console()
        result = ExtractionResult(
            metadata=MediaMetadata(
                source_url=VALID_URL,
                title="[bold]Bracketed[/bold]",
            ),
            formats=(
                MediaFormat(
                    format_id="fmt[red]",
                    ext="mp4",
                    vcodec="[green]avc1[/green]",
                ),
            ),
        )
        info_command.render_media_info(result, console)
        output = stream.getvalue()

        assert "[bold]Bracketed[/bold]" in output
        assert "fmt[red]" in output
        assert "[green]avc1[/green]" in output

    def test_preserves_zero_view_count(self) -> None:
        console, stream = make_console()
        result = ExtractionResult(
            metadata=MediaMetadata(
                source_url=VALID_URL,
                title="Zero views",
                view_count=0,
            ),
            formats=(),
        )
        info_command.render_media_info(result, console)
        assert "Views: 0" in stream.getvalue()

    def test_truncates_long_description(self) -> None:
        console, stream = make_console()
        result = ExtractionResult(
            metadata=MediaMetadata(
                source_url=VALID_URL,
                title="Long description",
                description="word " * 100,
            ),
            formats=(),
        )
        info_command.render_media_info(result, console)
        output = stream.getvalue()

        assert "Description: word word word" in output
        assert "..." in output


class TestInfoCommand:
    def test_uses_default_timeout_and_renders(
        self,
        info_extract: Mock,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        assert main(["info", VALID_URL]) == 0

        info_extract.assert_called_once_with(VALID_URL, socket_timeout=DEFAULT_SOCKET_TIMEOUT)
        captured = capsys.readouterr()
        assert "Title: Example Video" in captured.out
        assert "Available formats (3)" in captured.out
        assert captured.err == ""

    def test_forwards_custom_socket_timeout(
        self,
        info_extract: Mock,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        assert main(["info", VALID_URL, "--socket-timeout", "12.5"]) == 0

        info_extract.assert_called_once_with(VALID_URL, socket_timeout=12.5)
        assert "Title: Example Video" in capsys.readouterr().out

    @pytest.mark.parametrize(
        "error",
        [
            InvalidURLError("bad url"),
            UnsupportedURLError("unsupported url"),
            AuthenticationRequiredError("sign in required"),
            MediaUnavailableError("video unavailable"),
            NetworkError("network down"),
            ExtractionError("extraction failed"),
            MediaForgeError("domain failure"),
        ],
        ids=[
            "invalid-url",
            "unsupported-url",
            "authentication",
            "unavailable",
            "network",
            "extraction",
            "base-error",
        ],
    )
    def test_reports_domain_errors(
        self,
        info_extract: Mock,
        error: MediaForgeError,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        info_extract.side_effect = error

        assert main(["info", VALID_URL]) == 1

        captured = capsys.readouterr()
        assert captured.out == ""
        assert "Error:" in captured.err
        assert str(error) in captured.err

    def test_escapes_error_markup(
        self,
        info_extract: Mock,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        info_extract.side_effect = NetworkError("[red]offline[/red]")

        assert main(["info", VALID_URL]) == 1

        captured = capsys.readouterr()
        assert "[red]offline[/red]" in captured.err

    def test_interrupted_returns_130(
        self,
        info_extract: Mock,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        info_extract.side_effect = KeyboardInterrupt()

        assert main(["info", VALID_URL]) == 130

        captured = capsys.readouterr()
        assert captured.out == ""
        assert "Interrupted." in captured.err


class TestDownloadCommand:
    def test_defaults_select_best_and_merge(
        self,
        download_api: SimpleNamespace,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        assert main(["download", VALID_URL]) == 0

        download_api.extract.assert_called_once_with(
            VALID_URL, socket_timeout=DEFAULT_SOCKET_TIMEOUT
        )
        download_api.download.assert_called_once()
        called_extraction, called_selection = download_api.download.call_args.args
        assert called_extraction is download_api.extraction
        assert called_selection.format_spec == "137+140"
        assert called_selection.needs_merge is True
        assert download_api.download.call_args.kwargs == {
            "output_dir": ".",
            "filename_stem": None,
            "socket_timeout": DEFAULT_SOCKET_TIMEOUT,
            "ffprobe_executable": None,
            "ffmpeg_executable": None,
            "process_timeout": None,
            "duration_drift_limit": 30.0,
            "strict_duration_drift": False,
            "stream_duration_tolerance": 1.0,
            "strict_stream_durations": False,
        }

        download_api.process.assert_called_once()
        called_download = download_api.process.call_args.args[0]
        assert called_download.selection.format_spec == "137+140"
        assert download_api.process.call_args.kwargs == {
            "container": None,
            "output_dir": Path(".").resolve(),
            "output_stem": None,
            "remove_sources": False,
            "ffmpeg_executable": None,
            "timeout": None,
            "ffprobe_executable": None,
            "duration_drift_limit": 30.0,
            "strict_duration_drift": False,
            "stream_duration_tolerance": 1.0,
            "strict_stream_durations": False,
        }

        captured = capsys.readouterr()
        assert "Title: Example Video" in captured.out
        assert "Format: 137+140" in captured.out
        assert "Downloaded files:" in captured.out
        assert "Merged:" in captured.out
        assert captured.err == ""

    def test_quality_cap_selects_muxed_format_without_merging(
        self,
        download_api: SimpleNamespace,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        assert (
            main(
                [
                    "download",
                    VALID_URL,
                    "--quality",
                    "720p",
                    "--output",
                    str(tmp_path),
                ]
            )
            == 0
        )

        called_selection = download_api.download.call_args.args[1]
        assert called_selection.format_spec == "18"
        assert called_selection.needs_merge is False
        download_api.process.assert_not_called()

        captured = capsys.readouterr()
        assert "Format: 18" in captured.out
        assert "Downloaded files:" in captured.out
        assert "Merged:" not in captured.out
        assert "Note:" not in captured.out
        assert captured.err == ""

    def test_explicit_format_spec_is_downloaded(
        self,
        download_api: SimpleNamespace,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        assert (
            main(
                [
                    "download",
                    VALID_URL,
                    "--format",
                    "137+140",
                    "--output",
                    str(tmp_path),
                ]
            )
            == 0
        )

        called_selection = download_api.download.call_args.args[1]
        assert called_selection.format_spec == "137+140"
        assert called_selection.needs_merge is True
        download_api.process.assert_called_once()
        assert "Format: 137+140" in capsys.readouterr().out

    @pytest.mark.parametrize(
        "format_spec",
        ["999", "137+999", "137+140+18", "137+137", "18+140", ""],
        ids=[
            "unknown-single",
            "unknown-pair",
            "three-parts",
            "duplicate",
            "muxed-plus-audio",
            "empty",
        ],
    )
    def test_invalid_format_spec_reports_domain_error(
        self,
        download_api: SimpleNamespace,
        format_spec: str,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        assert (
            main(
                [
                    "download",
                    VALID_URL,
                    "--format",
                    format_spec,
                    "--output",
                    str(tmp_path),
                ]
            )
            == 1
        )

        download_api.download.assert_not_called()
        download_api.process.assert_not_called()
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "Error:" in captured.err

    def test_forwards_all_supported_options(
        self,
        download_api: SimpleNamespace,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        assert (
            main(
                [
                    "download",
                    VALID_URL,
                    "--quality",
                    "720P",
                    "--output",
                    str(tmp_path),
                    "--filename",
                    "My Video",
                    "--socket-timeout",
                    "4.5",
                    "--container",
                    "MKV",
                    "--remove-sources",
                    "--ffmpeg",
                    VALID_FFMPEG,
                    "--ffprobe",
                    VALID_FFPROBE,
                    "--process-timeout",
                    "9",
                    "--duration-drift-limit",
                    "45",
                    "--stream-duration-tolerance",
                    "2.5",
                    "--strict-stream-durations",
                    "--strict-duration-drift",
                ]
            )
            == 0
        )

        called_selection = download_api.download.call_args.args[1]
        assert called_selection.format_spec == "18"
        assert download_api.download.call_args.kwargs == {
            "output_dir": str(tmp_path),
            "filename_stem": "My Video",
            "socket_timeout": 4.5,
            "ffprobe_executable": VALID_FFPROBE,
            "ffmpeg_executable": VALID_FFMPEG,
            "process_timeout": 9.0,
            "duration_drift_limit": 45.0,
            "strict_duration_drift": True,
            "stream_duration_tolerance": 2.5,
            "strict_stream_durations": True,
        }
        assert download_api.process.call_args.kwargs == {
            "container": "mkv",
            "output_dir": tmp_path.resolve(),
            "output_stem": "My Video",
            "remove_sources": True,
            "ffmpeg_executable": VALID_FFMPEG,
            "timeout": 9.0,
            "ffprobe_executable": VALID_FFPROBE,
            "duration_drift_limit": 45.0,
            "strict_duration_drift": True,
            "stream_duration_tolerance": 2.5,
            "strict_stream_durations": True,
        }

        captured = capsys.readouterr()
        assert "Remuxed:" in captured.out
        assert "remux, mkv" in captured.out
        assert captured.err == ""

    def test_remove_sources_is_forwarded_for_merge(
        self,
        download_api: SimpleNamespace,
        tmp_path: Path,
    ) -> None:
        assert (
            main(
                [
                    "download",
                    VALID_URL,
                    "--format",
                    "137+140",
                    "--remove-sources",
                    "--output",
                    str(tmp_path),
                ]
            )
            == 0
        )

        assert download_api.process.call_args.kwargs["remove_sources"] is True
        assert download_api.process.call_args.kwargs["container"] is None

    def test_no_process_skips_merge_and_reports_hint(
        self,
        download_api: SimpleNamespace,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        assert (
            main(
                [
                    "download",
                    VALID_URL,
                    "--format",
                    "137+140",
                    "--no-process",
                    "--output",
                    str(tmp_path),
                ]
            )
            == 0
        )

        download_api.process.assert_not_called()
        captured = capsys.readouterr()
        assert "Downloaded files:" in captured.out
        assert "Note:" in captured.out
        assert "not merged" in captured.out
        assert "mediaforge-cli" in captured.out
        assert "Merged:" not in captured.out
        assert captured.err == ""

    def test_no_process_single_file_has_no_merge_hint(
        self,
        download_api: SimpleNamespace,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        assert (
            main(
                [
                    "download",
                    VALID_URL,
                    "--format",
                    "18",
                    "--no-process",
                    "--output",
                    str(tmp_path),
                ]
            )
            == 0
        )

        download_api.process.assert_not_called()
        captured = capsys.readouterr()
        assert "Downloaded files:" in captured.out
        assert "Note:" not in captured.out
        assert captured.err == ""

    def test_explicit_container_validates_single_file_without_remux(
        self,
        download_api: SimpleNamespace,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        assert (
            main(
                [
                    "download",
                    VALID_URL,
                    "--format",
                    "18",
                    "--container",
                    "mp4",
                    "--output",
                    str(tmp_path),
                ]
            )
            == 0
        )

        download_api.process.assert_called_once()
        assert download_api.process.call_args.kwargs["container"] == "mp4"
        captured = capsys.readouterr()
        assert "Validated:" in captured.out
        assert "none, mp4" in captured.out
        assert captured.err == ""

    def test_no_process_ignores_processing_options(
        self,
        download_api: SimpleNamespace,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        assert (
            main(
                [
                    "download",
                    VALID_URL,
                    "--format",
                    "137+140",
                    "--no-process",
                    "--container",
                    "mkv",
                    "--remove-sources",
                    "--output",
                    str(tmp_path),
                ]
            )
            == 0
        )

        download_api.process.assert_not_called()
        captured = capsys.readouterr()
        assert "Note:" in captured.out
        assert captured.err == ""

    def test_extraction_error_is_reported(
        self,
        download_api: SimpleNamespace,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        download_api.extract.side_effect = InvalidURLError("Invalid media URL")

        assert main(["download", VALID_URL]) == 1

        download_api.download.assert_not_called()
        download_api.process.assert_not_called()
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "Error: Invalid media URL" in captured.err

    @pytest.mark.parametrize(
        "error",
        [
            DownloadError("download failed"),
            NetworkError("connection lost"),
            InterruptedDownloadError("download cancelled"),
            FormatUnavailableError("format gone"),
            DiskSpaceError("disk full"),
            PermissionDeniedError("permission denied"),
            OutputValidationError("invalid output"),
            FFmpegNotFoundError("ffprobe missing"),
        ],
        ids=[
            "download",
            "network",
            "interrupted",
            "format",
            "disk-space",
            "permission",
            "validation",
            "ffprobe",
        ],
    )
    def test_download_errors_are_reported(
        self,
        download_api: SimpleNamespace,
        error: MediaForgeError,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        download_api.download.side_effect = error

        assert main(["download", VALID_URL, "--output", str(tmp_path)]) == 1

        download_api.process.assert_not_called()
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "Error:" in captured.err
        assert str(error) in captured.err

    def test_processing_error_is_reported(
        self,
        download_api: SimpleNamespace,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        download_api.process.side_effect = FFmpegExecutionError(
            "FFmpeg failed with exit code 1",
            command=["ffmpeg"],
            returncode=1,
            stderr="encoder error",
        )

        assert main(["download", VALID_URL, "--output", str(tmp_path)]) == 1

        captured = capsys.readouterr()
        assert captured.out == ""
        assert "Error:" in captured.err
        assert "FFmpeg failed with exit code 1" in captured.err

    def test_strict_duration_drift_failure_reports_error_and_skips_processing(
        self,
        download_api: SimpleNamespace,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        download_api.download.side_effect = OutputValidationError(
            "Output media duration mismatch for /tmp/video.mp4: expected 10 seconds; "
            "the media is 20 seconds longer than the reference"
        )

        assert (
            main(
                [
                    "download",
                    VALID_URL,
                    "--output",
                    str(tmp_path),
                    "--strict-duration-drift",
                ]
            )
            == 1
        )

        assert download_api.download.call_args.kwargs["strict_duration_drift"] is True
        download_api.process.assert_not_called()
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "Error:" in captured.err
        assert "duration mismatch" in captured.err

    def test_download_renders_processed_stream_diagnostic(
        self,
        download_api: SimpleNamespace,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        extraction = download_api.extraction
        selection = select_formats_by_id(extraction.formats, "137+140")
        download = make_download_result(extraction, selection, tmp_path)
        check = StreamDurationCheck(
            video_duration=None,
            audio_duration=None,
            audio_stream_count=1,
            difference=None,
            tolerance=1.0,
            outcome=StreamDurationOutcome.UNVERIFIABLE,
        )
        download_api.download.return_value = download
        download_api.process.side_effect = None
        download_api.process.return_value = ProcessedMedia(
            path=(tmp_path / "Example Video.mp4").resolve(),
            container="mp4",
            size_bytes=4096,
            operation="merge",
            source_paths=download.paths,
            stream_check=check,
        )

        assert main(["download", VALID_URL, "--output", str(tmp_path)]) == 0

        captured = capsys.readouterr()
        assert "Merged:" in captured.out
        assert "Note:" in captured.out
        assert "processed output" in captured.out
        assert "per-stream duration evidence" in captured.out
        assert "Error:" not in captured.out
        assert "failed" not in captured.out.lower()
        assert captured.err == ""

    def test_download_renders_metadata_diagnostics_without_failing(
        self,
        download_api: SimpleNamespace,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        extraction = download_api.extraction
        selection = select_formats_by_id(extraction.formats, "18")
        base = make_download_result(extraction, selection, tmp_path)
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
        download = DownloadResult(
            metadata=base.metadata,
            selection=base.selection,
            output_dir=base.output_dir,
            files=base.files,
            resolution_checks=(resolution_check,),
            codec_checks=(codec_check,),
            stream_presence_checks=(presence_check,),
        )
        download_api.download.side_effect = None
        download_api.download.return_value = download

        assert (
            main(
                [
                    "download",
                    VALID_URL,
                    "--quality",
                    "720p",
                    "--output",
                    str(tmp_path),
                ]
            )
            == 0
        )

        download_api.process.assert_not_called()
        captured = capsys.readouterr()
        normalized = " ".join(captured.out.split())
        assert "media resolution (426x240) differs from format metadata (427x240)" in normalized
        assert "audio stream is absent (FFprobe)" in normalized
        assert "format metadata indicated it was present" in normalized
        assert "not proof of media corruption" in normalized
        assert "Note:" in captured.out
        assert "Error:" not in captured.out
        assert "failed" not in captured.out.lower()
        assert captured.err == ""

    def test_download_renders_container_diagnostics_without_failing(
        self,
        download_api: SimpleNamespace,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        extraction = download_api.extraction
        selection = select_formats_by_id(extraction.formats, "18")
        base = make_download_result(extraction, selection, tmp_path)
        mismatch = ContainerCheck(
            expected="mp4",
            actual="mkv",
            source=MetadataSource.FORMAT,
            outcome=MetadataOutcome.DIFFERENT,
        )
        unverifiable = ContainerCheck(
            expected="webm",
            actual=None,
            source=MetadataSource.FORMAT,
            outcome=MetadataOutcome.UNVERIFIABLE,
        )
        download = DownloadResult(
            metadata=base.metadata,
            selection=base.selection,
            output_dir=base.output_dir,
            files=base.files,
            container_checks=(mismatch, unverifiable),
        )
        download_api.download.side_effect = None
        download_api.download.return_value = download

        assert (
            main(
                [
                    "download",
                    VALID_URL,
                    "--quality",
                    "720p",
                    "--output",
                    str(tmp_path),
                ]
            )
            == 0
        )

        download_api.process.assert_not_called()
        captured = capsys.readouterr()
        normalized = " ".join(captured.out.split())
        assert "downloaded output container 'mkv' differs from format metadata container 'mp4'" in (
            normalized
        )
        assert "kept and named from the detected container" in normalized
        assert "not proof of media corruption" in normalized
        assert (
            "downloaded output container could not be verified against format metadata "
            "container 'webm'" in normalized
        )
        assert "FFprobe container detection was unavailable" in normalized
        assert "was kept without inventing an extension" in normalized
        assert "Error:" not in captured.out
        assert "failed" not in captured.out.lower()
        assert captured.err == ""

    def test_interrupted_download_returns_130(
        self,
        download_api: SimpleNamespace,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        download_api.download.side_effect = KeyboardInterrupt()

        assert main(["download", VALID_URL]) == 130

        captured = capsys.readouterr()
        assert captured.out == ""
        assert "Interrupted." in captured.err

    def test_interrupted_processing_returns_130(
        self,
        download_api: SimpleNamespace,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        download_api.process.side_effect = KeyboardInterrupt()

        assert main(["download", VALID_URL, "--output", str(tmp_path)]) == 130

        captured = capsys.readouterr()
        assert captured.out == ""
        assert "Interrupted." in captured.err


class TestProcessCommand:
    def test_merge_forwards_all_options(
        self,
        process_api: SimpleNamespace,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        result = ProcessedMedia(
            path=(tmp_path / "Result.mkv").resolve(),
            container="mkv",
            size_bytes=4096,
            operation="merge",
            source_paths=(
                (tmp_path / "video.mp4").resolve(),
                (tmp_path / "audio.m4a").resolve(),
            ),
        )
        process_api.merge.return_value = result

        assert (
            main(
                [
                    "process",
                    "merge",
                    "video.mp4",
                    "audio.m4a",
                    "--container",
                    "MKV",
                    "--output",
                    str(tmp_path),
                    "--output-stem",
                    "Result",
                    "--ffmpeg",
                    VALID_FFMPEG,
                    "--ffprobe",
                    VALID_FFPROBE,
                    "--timeout",
                    "15",
                    "--stream-duration-tolerance",
                    "2.5",
                    "--strict-stream-durations",
                ]
            )
            == 0
        )

        process_api.merge.assert_called_once_with(
            "video.mp4",
            "audio.m4a",
            container="mkv",
            output_dir=str(tmp_path),
            output_stem="Result",
            ffmpeg_executable=VALID_FFMPEG,
            timeout=15.0,
            ffprobe_executable=VALID_FFPROBE,
            stream_duration_tolerance=2.5,
            strict_stream_durations=True,
        )
        captured = capsys.readouterr()
        assert "Merged:" in captured.out
        assert "Operation: merge" in captured.out
        assert "Container: mkv" in captured.out
        assert "Size: 4.0 KiB" in captured.out
        assert "Sources:" in captured.out
        assert captured.err == ""

    def test_merge_uses_library_defaults(
        self,
        process_api: SimpleNamespace,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        assert main(["process", "merge", "video.mp4", "audio.m4a"]) == 0

        process_api.merge.assert_called_once_with(
            "video.mp4",
            "audio.m4a",
            container=None,
            output_dir=None,
            output_stem=None,
            ffmpeg_executable=None,
            timeout=None,
            ffprobe_executable=None,
            stream_duration_tolerance=1.0,
            strict_stream_durations=False,
        )
        captured = capsys.readouterr()
        assert "Merged:" in captured.out
        assert captured.err == ""

    def test_remux_forwards_all_options(
        self,
        process_api: SimpleNamespace,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        assert (
            main(
                [
                    "process",
                    "remux",
                    "source.mp4",
                    "--container",
                    "MKV",
                    "--output",
                    str(tmp_path),
                    "--output-stem",
                    "Remuxed",
                    "--ffmpeg",
                    VALID_FFMPEG,
                    "--ffprobe",
                    VALID_FFPROBE,
                    "--timeout",
                    "15",
                    "--stream-duration-tolerance",
                    "2.5",
                    "--strict-stream-durations",
                ]
            )
            == 0
        )

        process_api.remux.assert_called_once_with(
            "source.mp4",
            container="mkv",
            output_dir=str(tmp_path),
            output_stem="Remuxed",
            ffmpeg_executable=VALID_FFMPEG,
            timeout=15.0,
            ffprobe_executable=VALID_FFPROBE,
            stream_duration_tolerance=2.5,
            strict_stream_durations=True,
        )
        captured = capsys.readouterr()
        assert "Remuxed:" in captured.out
        assert "Operation: remux" in captured.out
        assert "Container: mkv" in captured.out
        assert "Size: 4.0 KiB" in captured.out
        assert "Sources:" in captured.out
        assert captured.err == ""

    def test_remux_reports_validated_noop_operation(
        self,
        process_api: SimpleNamespace,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        process_api.remux.return_value = ProcessedMedia(
            path=(tmp_path / "source.mp4").resolve(),
            container="mp4",
            size_bytes=2048,
            operation="none",
            source_paths=((tmp_path / "source.mp4").resolve(),),
        )

        assert (
            main(
                [
                    "process",
                    "remux",
                    "source.mp4",
                    "--container",
                    "mp4",
                ]
            )
            == 0
        )

        captured = capsys.readouterr()
        assert "Validated:" in captured.out
        assert "Operation: none" in captured.out
        assert "Container: mp4" in captured.out
        assert captured.err == ""

    def test_merge_renders_processed_stream_diagnostic_and_succeeds(
        self,
        process_api: SimpleNamespace,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        check = StreamDurationCheck(
            video_duration=5.0,
            audio_duration=9.0,
            audio_stream_count=1,
            difference=4.0,
            tolerance=1.0,
            outcome=StreamDurationOutcome.DIFFERENT,
        )
        process_api.merge.return_value = ProcessedMedia(
            path=(tmp_path / "Merged.mp4").resolve(),
            container="mp4",
            size_bytes=2048,
            operation="merge",
            source_paths=(
                (tmp_path / "video.mp4").resolve(),
                (tmp_path / "audio.m4a").resolve(),
            ),
            stream_check=check,
        )

        assert main(["process", "merge", "video.mp4", "audio.m4a"]) == 0

        captured = capsys.readouterr()
        assert "Merged:" in captured.out
        assert "Note:" in captured.out
        assert "processed output video duration" in captured.out
        assert "Error:" not in captured.out
        assert captured.err == ""

    def test_merge_renders_resolution_and_codec_diagnostics_without_failing(
        self,
        process_api: SimpleNamespace,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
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
            expected="hevc",
            actual="h264",
            source=MetadataSource.FORMAT,
            outcome=MetadataOutcome.DIFFERENT,
        )
        presence_check = StreamPresenceCheck(
            stream="audio",
            expected_present=True,
            actual_present=False,
            source=MetadataSource.FORMAT,
            outcome=MetadataOutcome.DIFFERENT,
        )
        process_api.merge.return_value = ProcessedMedia(
            path=(tmp_path / "Merged.mp4").resolve(),
            container="mp4",
            size_bytes=2048,
            operation="merge",
            source_paths=(
                (tmp_path / "video.mp4").resolve(),
                (tmp_path / "audio.m4a").resolve(),
            ),
            resolution_check=resolution_check,
            codec_checks=(codec_check,),
            stream_presence_checks=(presence_check,),
        )

        assert main(["process", "merge", "video.mp4", "audio.m4a"]) == 0

        captured = capsys.readouterr()
        normalized = " ".join(captured.out.split())
        assert "processed output resolution (426x240) differs from format metadata (427x240)" in (
            normalized
        )
        assert (
            "processed output video codec ('h264') differs from format metadata codec 'hevc'"
            in normalized
        )
        assert (
            "processed output audio stream is absent (FFprobe) while format metadata "
            "indicated it was present" in normalized
        )
        assert (
            "processed output was kept because this is a metadata expectation, "
            "not proof of media corruption" in normalized
        )
        assert "Error:" not in captured.out
        assert captured.err == ""

    def test_merge_strict_stream_duration_failure_returns_error(
        self,
        process_api: SimpleNamespace,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        process_api.merge.side_effect = OutputValidationError(
            "Output media audio and video stream durations could not be verified for "
            "/tmp/Merged.mkv: FFprobe did not report per-stream duration evidence "
            "(strict stream-duration validation requested)"
        )

        assert (
            main(
                [
                    "process",
                    "merge",
                    "video.mp4",
                    "audio.m4a",
                    "--strict-stream-durations",
                ]
            )
            == 1
        )

        captured = capsys.readouterr()
        assert captured.out == ""
        assert "Error:" in captured.err
        assert "per-stream duration evidence" in captured.err

    @pytest.mark.parametrize("operation", ["merge", "remux"])
    @pytest.mark.parametrize(
        "error",
        [
            FFmpegNotFoundError("FFmpeg executable not found"),
            FFmpegExecutionError(
                "FFmpeg failed with exit code 1",
                command=["ffmpeg"],
                returncode=1,
                stderr="encoder error",
            ),
            OutputValidationError("Output media container mismatch"),
            PermissionDeniedError("Permission denied"),
            DiskSpaceError("Insufficient disk space"),
            FFmpegError("Unsupported output container"),
        ],
        ids=[
            "not-found",
            "execution",
            "validation",
            "permission",
            "disk-space",
            "ffmpeg-error",
        ],
    )
    def test_process_errors_are_reported(
        self,
        process_api: SimpleNamespace,
        operation: str,
        error: MediaForgeError,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        if operation == "merge":
            process_api.merge.side_effect = error
            argv = ["process", "merge", "video.mp4", "audio.m4a"]
        else:
            process_api.remux.side_effect = error
            argv = [
                "process",
                "remux",
                "source.mp4",
                "--container",
                "mkv",
            ]

        assert main(argv) == 1

        captured = capsys.readouterr()
        assert captured.out == ""
        assert "Error:" in captured.err
        assert str(error) in captured.err

    def test_interrupted_merge_returns_130(
        self,
        process_api: SimpleNamespace,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        process_api.merge.side_effect = KeyboardInterrupt()

        assert main(["process", "merge", "video.mp4", "audio.m4a"]) == 130

        captured = capsys.readouterr()
        assert captured.out == ""
        assert "Interrupted." in captured.err


class TestInfoDownloadQualityAgreement:
    """`info` and `download --quality` must agree about what is selectable.

    The reported defect: `info` listed 240p formats while
    `download --quality 240p` rejected the value. These tests drive both
    commands over the same extractor payload and assert that every resolution
    advertised by `info` is accepted by `download`.
    """

    @staticmethod
    def _reported_extraction() -> ExtractionResult:
        raw_formats = (
            {"format_id": "240p", "height": 240, "ext": "mp4", "url": "https://e.test/1"},
            {
                "format_id": "hls-412",
                "height": 240,
                "width": 426,
                "ext": "mp4",
                "vcodec": "avc1",
                "acodec": "mp4a",
                "protocol": "m3u8_native",
                "url": "https://e.test/2",
            },
            {"format_id": "480p", "height": 480, "ext": "mp4", "url": "https://e.test/3"},
            {
                "format_id": "hls-943",
                "height": 480,
                "width": 854,
                "ext": "mp4",
                "vcodec": "avc1",
                "acodec": "mp4a",
                "protocol": "m3u8_native",
                "url": "https://e.test/4",
            },
        )
        return ExtractionResult(
            metadata=MediaMetadata(source_url=VALID_URL, title="Example"),
            formats=tuple(MediaFormat.from_ytdlp(item) for item in raw_formats),
        )

    @staticmethod
    def _advertised_heights(result: ExtractionResult) -> set[str]:
        return {f"{fmt.height}p" for fmt in result.formats if fmt.height is not None}

    def test_every_advertised_height_is_accepted_by_quality(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        result = self._reported_extraction()
        parser = build_parser()

        advertised = self._advertised_heights(result)
        assert advertised == {"240p", "480p"}

        for height in sorted(advertised):
            parsed = parser.parse_args(["download", VALID_URL, "--quality", height])
            assert parsed.quality == height

    def test_download_quality_240p_selects_the_240p_stream(self) -> None:
        result = self._reported_extraction()

        selection = download_command.select_format(result.formats, "240p")

        assert selection.format_ids == ("hls-412",)
        assert selection.selected_height == 240

    def test_quality_rejects_values_that_are_not_resolutions(self) -> None:
        parser = build_parser()

        with pytest.raises(SystemExit):
            parser.parse_args(["download", VALID_URL, "--quality", "hd"])

    def test_info_lists_the_same_resolutions_the_cli_accepts(
        self, info_extract: Mock, capsys: pytest.CaptureFixture[str]
    ) -> None:
        result = self._reported_extraction()
        info_extract.return_value = result

        assert main(["info", VALID_URL]) == 0

        output = capsys.readouterr().out
        parser = build_parser()
        for height in self._advertised_heights(result):
            assert f"{height} " in output or f"{height}\n" in output or height in output
            parsed = parser.parse_args(["download", VALID_URL, "--quality", height])
            assert parsed.quality == height
