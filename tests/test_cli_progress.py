"""Tests for interactive and non-interactive CLI progress wiring."""

from __future__ import annotations

import io
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from rich.console import Console

from ._integration_helpers import plain
from mediaforge_cli.cli import build_parser
from mediaforge_cli.cli import download as download_command
from mediaforge_cli.cli import info as info_command
from mediaforge_cli.cli import process as process_command
from mediaforge_cli.downloader import DownloadedFile, DownloadResult
from mediaforge_cli.errors import DownloadError
from mediaforge_cli.extraction import ExtractionResult, MediaMetadata
from mediaforge_cli.ffmpeg import ProcessedMedia
from mediaforge_cli.formats import FormatSelection, MediaFormat
from mediaforge_cli.progress import DownloadProgress, ProcessingProgress

VALID_URL = "https://example.com/watch?v=abc123"


def make_console() -> tuple[Console, io.StringIO]:
    stream = io.StringIO()
    console = Console(
        file=stream,
        width=160,
        color_system=None,
        force_terminal=False,
    )
    return console, stream


def make_terminal_console() -> tuple[Console, io.StringIO]:
    stream = io.StringIO()
    console = Console(
        file=stream,
        width=140,
        color_system=None,
        force_terminal=True,
        legacy_windows=False,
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
            filesize=4 * 1024 * 1024,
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
            filesize=2 * 1024 * 1024,
        ),
        MediaFormat(
            format_id="140",
            ext="m4a",
            vcodec="none",
            acodec="mp4a",
            abr=128.0,
            audio_channels=2,
            filesize=1024 * 1024,
        ),
    )


def make_extraction() -> ExtractionResult:
    return ExtractionResult(
        metadata=MediaMetadata(
            source_url=VALID_URL,
            webpage_url=VALID_URL,
            id="abc123",
            title="Progress Example",
            description="An example",
            uploader="Uploader",
            extractor="generic",
            duration=123.5,
        ),
        formats=sample_formats(),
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
                size_bytes=fmt.filesize or 1024,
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
        return ProcessedMedia(
            path=(directory / f"{stem}.{target}").resolve(),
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
    return ProcessedMedia(
        path=(directory / f"{stem}.{target}").resolve(),
        container=target,
        size_bytes=4096,
        operation="remux",
        source_paths=(source,),
    )


def emit_download_events(
    callback: Any,
    selection: FormatSelection,
) -> None:
    for fmt in selection.formats:
        callback(
            DownloadProgress(
                status="downloading",
                format_id=fmt.format_id,
                title="Progress Example",
                downloaded_bytes=1024 * 1024,
                total_bytes=4 * 1024 * 1024,
                speed=512 * 1024,
                eta=6,
            )
        )
        callback(
            DownloadProgress(
                status="finished",
                format_id=fmt.format_id,
                title="Progress Example",
                downloaded_bytes=4 * 1024 * 1024,
                total_bytes=4 * 1024 * 1024,
            )
        )


def emit_processing_events(
    callback: Any,
    operation: str,
    *,
    duration: float = 10.0,
) -> None:
    callback(
        ProcessingProgress(
            status="started",
            operation=operation,
            duration_seconds=duration,
        )
    )
    callback(
        ProcessingProgress(
            status="progress",
            operation=operation,
            out_time_seconds=3.0,
            duration_seconds=duration,
            speed=2.0,
        )
    )
    callback(
        ProcessingProgress(
            status="finished",
            operation=operation,
            out_time_seconds=duration,
            duration_seconds=duration,
            total_size_bytes=4096,
        )
    )


@pytest.fixture
def interactive_download_api(
    monkeypatch: pytest.MonkeyPatch,
) -> SimpleNamespace:
    extraction = make_extraction()
    extract_mock = Mock(return_value=extraction)

    def fake_download(
        extraction_arg: ExtractionResult,
        selection_arg: FormatSelection,
        **kwargs: Any,
    ) -> DownloadResult:
        callback = kwargs.get("progress_callback")
        if callback is not None:
            emit_download_events(callback, selection_arg)
        return make_download_result(
            extraction_arg,
            selection_arg,
            str(kwargs["output_dir"]),
            filename_stem=kwargs.get("filename_stem"),
        )

    def fake_process(
        download_arg: DownloadResult,
        **kwargs: Any,
    ) -> ProcessedMedia:
        callback = kwargs.get("progress_callback")
        if download_arg.needs_merge:
            if callback is not None:
                emit_processing_events(callback, "merge")
        elif kwargs.get("container") is not None:
            if callback is not None:
                current = download_arg.primary_path.suffix.lstrip(".").lower()
                if kwargs["container"] != current:
                    emit_processing_events(callback, "remux")
        return make_processed_result(
            download_arg,
            container=kwargs.get("container"),
            output_dir=kwargs.get("output_dir"),
            output_stem=kwargs.get("output_stem"),
        )

    download_mock = Mock(side_effect=fake_download)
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


def run_parsed(
    argv: list[str],
    console: Console,
    progress_console: Console,
) -> int:
    args = build_parser().parse_args(argv)
    return args.handler(
        args,
        console,
        progress_console=progress_console,
    )


class TestInteractiveDownloadCommand:
    def test_passes_callback_and_renders_download_and_processing(
        self,
        interactive_download_api: SimpleNamespace,
        tmp_path: Path,
    ) -> None:
        console, out_stream = make_console()
        progress_console, progress_stream = make_terminal_console()

        code = run_parsed(
            ["download", VALID_URL, "--output", str(tmp_path)],
            console,
            progress_console,
        )

        assert code == 0
        download_kwargs = interactive_download_api.download.call_args.kwargs
        assert callable(download_kwargs["progress_callback"])
        process_kwargs = interactive_download_api.process.call_args.kwargs
        assert callable(process_kwargs["progress_callback"])

        progress_output = plain(progress_stream)
        assert "Fetching media information" in progress_output
        assert "Downloading video f137" in progress_output
        assert "1.0 MiB / 4.0 MiB (25.0%)" in progress_output
        assert "512.0 KiB/s" in progress_output
        assert "ETA 0:06" in progress_output
        assert "Downloading audio f140" in progress_output
        assert "Merging video and audio" in progress_output
        assert "0:00 / 0:10" in progress_output
        assert "Merged video and audio" in progress_output
        assert "Completed (0:10, 4.0 KiB)" in progress_output

        summary = plain(out_stream)
        assert "Title: Progress Example" in summary
        assert "Format: 137+140" in summary
        assert "Downloaded files:" in summary
        assert "Merged:" in summary

    def test_no_process_passes_callback_and_preserves_warning(
        self,
        interactive_download_api: SimpleNamespace,
        tmp_path: Path,
    ) -> None:
        console, out_stream = make_console()
        progress_console, progress_stream = make_terminal_console()

        code = run_parsed(
            [
                "download",
                VALID_URL,
                "--format",
                "137+140",
                "--no-process",
                "--output",
                str(tmp_path),
            ],
            console,
            progress_console,
        )

        assert code == 0
        assert callable(interactive_download_api.download.call_args.kwargs["progress_callback"])
        interactive_download_api.process.assert_not_called()
        progress_output = plain(progress_stream)
        assert "Downloading video f137" in progress_output
        assert "Downloaded audio f140" in progress_output
        assert "4.0 MiB transferred" in progress_output
        summary = plain(out_stream)
        assert "Note:" in summary
        assert "not merged" in summary

    def test_interactive_validation_stage(self, interactive_download_api) -> None:
        console, out_stream = make_console()
        progress_console, progress_stream = make_terminal_console()

        code = run_parsed(
            [
                "download",
                VALID_URL,
                "--format",
                "18",
                "--container",
                "mp4",
            ],
            console,
            progress_console,
        )

        assert code == 0
        assert callable(interactive_download_api.process.call_args.kwargs["progress_callback"])
        progress_output = plain(progress_stream)
        assert "Fetching media information" in progress_output
        assert "Downloading f18" in progress_output
        assert "Validating output" in progress_output
        summary = plain(out_stream)
        assert "Validated:" in summary

    def test_single_file_without_container_has_no_processing_stage(
        self,
        interactive_download_api: SimpleNamespace,
        tmp_path: Path,
    ) -> None:
        console, out_stream = make_console()
        progress_console, progress_stream = make_terminal_console()

        code = run_parsed(
            [
                "download",
                VALID_URL,
                "--format",
                "18",
                "--output",
                str(tmp_path),
            ],
            console,
            progress_console,
        )

        assert code == 0
        interactive_download_api.process.assert_not_called()
        progress_output = plain(progress_stream)
        assert "Fetching media information" in progress_output
        assert "Downloading f18" in progress_output
        assert "Processing media" not in progress_output
        assert "Validating output" not in progress_output
        summary = plain(out_stream)
        assert "Downloaded files:" in summary

    def test_non_interactive_console_omits_callback_and_progress(
        self,
        interactive_download_api: SimpleNamespace,
        tmp_path: Path,
    ) -> None:
        console, out_stream = make_console()
        non_terminal, non_terminal_stream = make_console()

        code = run_parsed(
            ["download", VALID_URL, "--output", str(tmp_path)],
            console,
            non_terminal,
        )

        assert code == 0
        assert "progress_callback" not in (interactive_download_api.download.call_args.kwargs)
        assert "progress_callback" not in (interactive_download_api.process.call_args.kwargs)
        assert non_terminal_stream.getvalue() == ""
        assert out_stream.getvalue() != ""

    def test_interactive_download_failure_marks_progress_failed(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        extraction = make_extraction()
        download_mock = Mock()

        def failing_download(*args: Any, **kwargs: Any) -> Any:
            callback = kwargs.get("progress_callback")
            if callback is not None:
                callback(
                    DownloadProgress(
                        status="downloading",
                        format_id="18",
                        downloaded_bytes=10,
                        total_bytes=100,
                    )
                )
            raise DownloadError("download exploded")

        download_mock.side_effect = failing_download
        monkeypatch.setattr(download_command, "extract_media", Mock(return_value=extraction))
        monkeypatch.setattr(download_command, "download_media", download_mock)
        console, _ = make_console()
        progress_console, progress_stream = make_terminal_console()

        with pytest.raises(DownloadError, match="download exploded"):
            run_parsed(
                ["download", VALID_URL],
                console,
                progress_console,
            )

        progress_output = plain(progress_stream)
        assert "Downloading f18" in progress_output
        assert "Failed" in progress_output

    def test_interactive_download_interrupt_marks_progress(
        self,
        interactive_download_api: SimpleNamespace,
    ) -> None:
        interactive_download_api.download.side_effect = KeyboardInterrupt
        console, _ = make_console()
        progress_console, progress_stream = make_terminal_console()

        with pytest.raises(KeyboardInterrupt):
            run_parsed(
                ["download", VALID_URL],
                console,
                progress_console,
            )

        progress_output = plain(progress_stream)
        assert "Fetching media information" in progress_output
        assert "Interrupted" in progress_output


class TestInteractiveInfoCommand:
    def test_renders_fetching_stage_and_summary(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        extraction = make_extraction()
        monkeypatch.setattr(info_command, "extract_media", Mock(return_value=extraction))
        console, out_stream = make_console()
        progress_console, progress_stream = make_terminal_console()

        code = run_parsed(
            ["info", VALID_URL],
            console,
            progress_console,
        )

        assert code == 0
        progress_output = plain(progress_stream)
        assert "Fetching media information" in progress_output
        summary = plain(out_stream)
        assert "Title: Progress Example" in summary
        assert "Available formats" in summary

    def test_non_interactive_info_has_no_progress_output(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        extraction = make_extraction()
        monkeypatch.setattr(info_command, "extract_media", Mock(return_value=extraction))
        console, out_stream = make_console()
        non_terminal, progress_stream = make_console()

        code = run_parsed(
            ["info", VALID_URL],
            console,
            non_terminal,
        )

        assert code == 0
        assert progress_stream.getvalue() == ""
        assert "Title: Progress Example" in plain(out_stream)


class TestInteractiveProcessCommand:
    def test_merge_passes_callback_and_renders_progress(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        processed = ProcessedMedia(
            path=(tmp_path / "Merged.mp4").resolve(),
            container="mp4",
            size_bytes=4096,
            operation="merge",
            source_paths=(
                (tmp_path / "video.mp4").resolve(),
                (tmp_path / "audio.m4a").resolve(),
            ),
        )

        def fake_merge(*args: Any, **kwargs: Any) -> ProcessedMedia:
            callback = kwargs.get("progress_callback")
            if callback is not None:
                emit_processing_events(callback, "merge")
            return processed

        merge_mock = Mock(side_effect=fake_merge)
        monkeypatch.setattr(process_command, "merge_video_audio", merge_mock)
        console, out_stream = make_console()
        progress_console, progress_stream = make_terminal_console()

        code = run_parsed(
            [
                "process",
                "merge",
                "video.mp4",
                "audio.m4a",
                "--output",
                str(tmp_path),
            ],
            console,
            progress_console,
        )

        assert code == 0
        assert callable(merge_mock.call_args.kwargs["progress_callback"])
        progress_output = plain(progress_stream)
        assert "Processing media" in progress_output
        assert "Merging video and audio" in progress_output
        assert "0:00 / 0:10" in progress_output
        assert "Merged video and audio" in progress_output
        assert "Completed (0:10, 4.0 KiB)" in progress_output
        summary = plain(out_stream)
        assert "Merged:" in summary
        assert "Operation: merge" in summary

    def test_merge_non_interactive_omits_callback(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        processed = ProcessedMedia(
            path=(tmp_path / "Merged.mp4").resolve(),
            container="mp4",
            size_bytes=4096,
            operation="merge",
            source_paths=((tmp_path / "video.mp4").resolve(),),
        )
        merge_mock = Mock(return_value=processed)
        monkeypatch.setattr(process_command, "merge_video_audio", merge_mock)
        console, _ = make_console()
        non_terminal, progress_stream = make_console()

        code = run_parsed(
            ["process", "merge", "video.mp4", "audio.m4a"],
            console,
            non_terminal,
        )

        assert code == 0
        assert "progress_callback" not in merge_mock.call_args.kwargs
        assert progress_stream.getvalue() == ""

    def test_remux_passes_callback_and_renders_progress(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        processed = ProcessedMedia(
            path=(tmp_path / "Remuxed.mkv").resolve(),
            container="mkv",
            size_bytes=4096,
            operation="remux",
            source_paths=((tmp_path / "source.mp4").resolve(),),
        )

        def fake_remux(*args: Any, **kwargs: Any) -> ProcessedMedia:
            callback = kwargs.get("progress_callback")
            if callback is not None:
                emit_processing_events(callback, "remux")
            return processed

        remux_mock = Mock(side_effect=fake_remux)
        monkeypatch.setattr(process_command, "remux_media", remux_mock)
        console, out_stream = make_console()
        progress_console, progress_stream = make_terminal_console()

        code = run_parsed(
            [
                "process",
                "remux",
                "source.mp4",
                "--container",
                "mkv",
                "--output",
                str(tmp_path),
            ],
            console,
            progress_console,
        )

        assert code == 0
        assert callable(remux_mock.call_args.kwargs["progress_callback"])
        progress_output = plain(progress_stream)
        assert "Processing media" in progress_output
        assert "Remuxing media" in progress_output
        assert "0:00 / 0:10" in progress_output
        assert "Remuxed media" in progress_output
        assert "Completed (0:10, 4.0 KiB)" in progress_output
        summary = plain(out_stream)
        assert "Remuxed:" in summary
        assert "Operation: remux" in summary

    def test_remux_non_interactive_omits_callback(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        processed = ProcessedMedia(
            path=(tmp_path / "Remuxed.mkv").resolve(),
            container="mkv",
            size_bytes=4096,
            operation="remux",
            source_paths=((tmp_path / "source.mp4").resolve(),),
        )
        remux_mock = Mock(return_value=processed)
        monkeypatch.setattr(process_command, "remux_media", remux_mock)
        console, _ = make_console()
        non_terminal, progress_stream = make_console()

        code = run_parsed(
            [
                "process",
                "remux",
                "source.mp4",
                "--container",
                "mkv",
            ],
            console,
            non_terminal,
        )

        assert code == 0
        assert "progress_callback" not in remux_mock.call_args.kwargs
        assert progress_stream.getvalue() == ""

    def test_process_failure_marks_progress_failed(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        def failing_merge(*args: Any, **kwargs: Any) -> ProcessedMedia:
            callback = kwargs.get("progress_callback")
            if callback is not None:
                callback(
                    ProcessingProgress(
                        status="started",
                        operation="merge",
                        duration_seconds=10.0,
                    )
                )
            raise DownloadError("processing failed")

        monkeypatch.setattr(
            process_command,
            "merge_video_audio",
            Mock(side_effect=failing_merge),
        )
        console, _ = make_console()
        progress_console, progress_stream = make_terminal_console()

        with pytest.raises(DownloadError, match="processing failed"):
            run_parsed(
                ["process", "merge", "video.mp4", "audio.m4a"],
                console,
                progress_console,
            )

        progress_output = plain(progress_stream)
        assert "Merging video and audio" in progress_output
        assert "Failed" in progress_output
