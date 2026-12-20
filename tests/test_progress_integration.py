"""Tests for structured progress integration in downloader and FFmpeg APIs."""

from __future__ import annotations

import errno
import io
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from yt_dlp.utils import DownloadCancelled

from mediaforge_cli import downloader as downloader_module
from mediaforge_cli import ffmpeg as ffmpeg_module
from mediaforge_cli.downloader import DownloadedFile, DownloadResult, download_media
from mediaforge_cli.errors import (
    DownloadError,
    FFmpegExecutionError,
    FFmpegNotFoundError,
    InterruptedDownloadError,
    PermissionDeniedError,
)
from mediaforge_cli.extraction import ExtractionResult, MediaMetadata
from mediaforge_cli.ffmpeg import (
    merge_video_audio,
    process_download,
    remux_media,
)
from mediaforge_cli.formats import (
    FormatSelection,
    MediaFormat,
    select_formats_by_id,
)
from mediaforge_cli.progress import DownloadProgress, ProcessingProgress

VALID_URL = "https://example.com/watch?v=abc123"
FAKE_FFMPEG = Path("/fake/tools/ffmpeg")


# ---------------------------------------------------------------------------
# Downloader progress integration
# ---------------------------------------------------------------------------


def extraction() -> ExtractionResult:
    return ExtractionResult(
        metadata=MediaMetadata(
            source_url=VALID_URL,
            webpage_url=VALID_URL,
            id="abc123",
            title="Progress Video",
            duration=120.0,
        ),
        formats=(
            MediaFormat(
                format_id="137",
                ext="mp4",
                width=1920,
                height=1080,
                vcodec="avc1",
                acodec="none",
                filesize=100,
            ),
            MediaFormat(
                format_id="18",
                ext="mp4",
                width=1280,
                height=720,
                vcodec="avc1",
                acodec="mp4a",
                filesize=100,
            ),
            MediaFormat(
                format_id="140",
                ext="m4a",
                vcodec="none",
                acodec="mp4a",
                filesize=50,
            ),
        ),
    )


class ProgressFakeYoutubeDL:
    instances: list[ProgressFakeYoutubeDL] = []
    transport: Any = None

    def __init__(self, options: dict[str, Any]) -> None:
        self.options = options
        self.entered = False
        self.exited = False
        type(self).instances.append(self)

    def __enter__(self) -> ProgressFakeYoutubeDL:
        self.entered = True
        return self

    def __exit__(self, *args: object) -> bool:
        self.exited = True
        return False

    def extract_info(self, url: str, download: bool = True) -> Any:
        return type(self).transport(self, url, download)


def output_path(fake: ProgressFakeYoutubeDL) -> Path:
    return Path(fake.options["outtmpl"]["default"].replace("%%", "%"))


def emit_progress(
    fake: ProgressFakeYoutubeDL,
    *,
    statuses: tuple[str, ...] = ("downloading", "downloading", "finished"),
) -> None:
    path = output_path(fake)
    format_id = fake.options["format"]
    info_dict = {"format_id": format_id, "title": "Progress Video"}
    hooks = fake.options.get("progress_hooks", [])
    values = (
        (25, 100, 10.0, 8.0),
        (60, 100, 20.0, 2.0),
        (100, 100, None, None),
    )
    for status, (downloaded, total, speed, eta) in zip(statuses, values):
        data: dict[str, Any] = {
            "status": status,
            "downloaded_bytes": downloaded,
            "total_bytes": total,
            "filename": str(path),
            "info_dict": info_dict,
        }
        if speed is not None:
            data["speed"] = speed
        if eta is not None:
            data["eta"] = eta
        for hook in hooks:
            hook(data)


@pytest.fixture
def progress_ytdlp(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    class Fake(ProgressFakeYoutubeDL):
        instances = []

    def default_transport(
        fake: ProgressFakeYoutubeDL, url: str, download: bool
    ) -> dict[str, Any]:
        emit_progress(fake)
        path = output_path(fake)
        path.write_bytes(b"downloaded media bytes")
        format_id = fake.options["format"]
        return {
            "requested_downloads": [
                {"format_id": format_id, "filepath": str(path)}
            ]
        }

    Fake.transport = default_transport
    monkeypatch.setattr(downloader_module, "YoutubeDL", Fake)
    monkeypatch.setattr(
        downloader_module,
        "find_ffprobe",
        lambda executable=None: Path("/fake/tools/ffprobe"),
    )
    validated: list[object] = []

    def fake_validate(path: object, **kwargs: object) -> None:
        validated.append(path)

    monkeypatch.setattr(downloader_module, "validate_media", fake_validate)
    return SimpleNamespace(fake=Fake, validated=validated)


class TestDownloadProgressCallback:
    def test_emits_structured_events_for_muxed_download(
        self,
        progress_ytdlp: SimpleNamespace,
        tmp_path: Path,
    ) -> None:
        events: list[DownloadProgress] = []
        extraction_result = extraction()
        selection = select_formats_by_id(extraction_result.formats, "18")

        result = download_media(
            extraction_result,
            selection,
            output_dir=tmp_path,
            progress_callback=events.append,
        )

        assert result.completed is True
        assert len(events) == 3
        assert all(isinstance(event, DownloadProgress) for event in events)
        assert [event.status for event in events] == [
            "downloading",
            "downloading",
            "finished",
        ]
        assert events[0].format_id == "18"
        assert events[0].title == "Progress Video"
        assert events[0].downloaded_bytes == 25
        assert events[0].total_bytes == 100
        assert events[0].fraction == 0.25
        assert events[0].speed == 10.0
        assert events[0].eta == 8.0
        assert events[1].fraction == 0.6
        assert events[2].fraction == 1.0
        assert events[2].percentage == 100.0

        fake = progress_ytdlp.fake.instances[0]
        assert fake.entered is True
        assert fake.exited is True
        hooks = fake.options["progress_hooks"]
        assert len(hooks) == 1
        assert callable(hooks[0])
        assert fake.options["noprogress"] is True
        assert fake.options["format"] == "18"

    def test_emits_events_for_each_separate_format(
        self,
        progress_ytdlp: SimpleNamespace,
        tmp_path: Path,
    ) -> None:
        events: list[DownloadProgress] = []
        extraction_result = extraction()
        selection = select_formats_by_id(
            extraction_result.formats, "137+140"
        )

        result = download_media(
            extraction_result,
            selection,
            output_dir=tmp_path,
            progress_callback=events.append,
        )

        assert result.needs_merge is True
        assert len(events) == 6
        assert [event.format_id for event in events] == [
            "137",
            "137",
            "137",
            "140",
            "140",
            "140",
        ]
        assert [event.status for event in events if event.format_id == "137"] == [
            "downloading",
            "downloading",
            "finished",
        ]
        assert [event.status for event in events if event.format_id == "140"] == [
            "downloading",
            "downloading",
            "finished",
        ]
        assert len(progress_ytdlp.fake.instances) == 2
        for instance in progress_ytdlp.fake.instances:
            assert instance.options["noprogress"] is True
            assert len(instance.options["progress_hooks"]) == 1

    def test_raw_progress_hook_is_preserved_alongside_callback(
        self,
        progress_ytdlp: SimpleNamespace,
        tmp_path: Path,
    ) -> None:
        raw_calls: list[dict[str, Any]] = []
        events: list[DownloadProgress] = []
        extraction_result = extraction()
        selection = select_formats_by_id(extraction_result.formats, "18")

        def raw_hook(data: dict[str, Any]) -> None:
            raw_calls.append(dict(data))

        download_media(
            extraction_result,
            selection,
            output_dir=tmp_path,
            progress_hook=raw_hook,
            progress_callback=events.append,
        )

        fake = progress_ytdlp.fake.instances[0]
        hooks = fake.options["progress_hooks"]
        assert len(hooks) == 2
        assert hooks[0] is raw_hook
        assert len(raw_calls) == 3
        assert raw_calls[0]["downloaded_bytes"] == 25
        assert raw_calls[0]["info_dict"]["format_id"] == "18"
        assert len(events) == 3

    def test_callback_exceptions_do_not_interrupt_download(
        self,
        progress_ytdlp: SimpleNamespace,
        tmp_path: Path,
    ) -> None:
        calls: list[DownloadProgress] = []

        def failing_callback(event: DownloadProgress) -> None:
            calls.append(event)
            raise RuntimeError("rendering failed")

        extraction_result = extraction()
        selection = select_formats_by_id(extraction_result.formats, "18")

        result = download_media(
            extraction_result,
            selection,
            output_dir=tmp_path,
            progress_callback=failing_callback,
        )

        assert len(calls) == 3
        assert result.completed is True
        assert (tmp_path / "Progress Video.mp4").is_file()
        assert len(progress_ytdlp.validated) == 1

    def test_unrecognized_progress_mappings_are_ignored(
        self,
        progress_ytdlp: SimpleNamespace,
        tmp_path: Path,
    ) -> None:
        events: list[DownloadProgress] = []

        def transport(
            fake: ProgressFakeYoutubeDL, url: str, download: bool
        ) -> dict[str, Any]:
            path = output_path(fake)
            format_id = fake.options["format"]
            for hook in fake.options["progress_hooks"]:
                hook({"status": "unknown"})
                hook("not-a-mapping")  # type: ignore[arg-type]
                hook({"status": "downloading", "downloaded_bytes": "bad"})
                hook(
                    {
                        "status": "finished",
                        "downloaded_bytes": 10,
                        "total_bytes": 10,
                        "filename": str(path),
                        "info_dict": {"format_id": format_id},
                    }
                )
            path.write_bytes(b"downloaded media bytes")
            return {
                "requested_downloads": [
                    {"format_id": format_id, "filepath": str(path)}
                ]
            }

        progress_ytdlp.fake.transport = transport
        extraction_result = extraction()
        selection = select_formats_by_id(extraction_result.formats, "18")

        result = download_media(
            extraction_result,
            selection,
            output_dir=tmp_path,
            progress_callback=events.append,
        )

        assert result.completed is True
        assert [event.status for event in events] == [
            "downloading",
            "finished",
        ]
        assert events[0].downloaded_bytes is None
        assert events[1].fraction == 1.0

    def test_interrupted_download_preserves_error_and_partial_events(
        self,
        progress_ytdlp: SimpleNamespace,
        tmp_path: Path,
    ) -> None:
        events: list[DownloadProgress] = []

        def transport(
            fake: ProgressFakeYoutubeDL, url: str, download: bool
        ) -> dict[str, Any]:
            path = output_path(fake)
            for hook in fake.options["progress_hooks"]:
                hook(
                    {
                        "status": "downloading",
                        "downloaded_bytes": 40,
                        "total_bytes": 100,
                        "filename": str(path),
                        "info_dict": {"format_id": fake.options["format"]},
                    }
                )
            raise DownloadCancelled("download cancelled")

        progress_ytdlp.fake.transport = transport
        extraction_result = extraction()
        selection = select_formats_by_id(extraction_result.formats, "18")

        with pytest.raises(InterruptedDownloadError):
            download_media(
                extraction_result,
                selection,
                output_dir=tmp_path,
                progress_callback=events.append,
            )

        assert len(events) == 1
        assert events[0].downloaded_bytes == 40
        assert events[0].fraction == 0.4
        assert list(tmp_path.iterdir()) == []

    def test_download_failure_is_not_swallowed(
        self,
        progress_ytdlp: SimpleNamespace,
        tmp_path: Path,
    ) -> None:
        events: list[DownloadProgress] = []

        def transport(
            fake: ProgressFakeYoutubeDL, url: str, download: bool
        ) -> dict[str, Any]:
            raise DownloadError("download failed")

        progress_ytdlp.fake.transport = transport
        extraction_result = extraction()
        selection = select_formats_by_id(extraction_result.formats, "18")

        with pytest.raises(DownloadError, match="download failed"):
            download_media(
                extraction_result,
                selection,
                output_dir=tmp_path,
                progress_callback=events.append,
            )

        assert events == []

    def test_invalid_progress_callback_type_is_rejected(
        self,
        progress_ytdlp: SimpleNamespace,
        tmp_path: Path,
    ) -> None:
        extraction_result = extraction()
        selection = select_formats_by_id(extraction_result.formats, "18")

        with pytest.raises(TypeError, match="progress_callback"):
            download_media(
                extraction_result,
                selection,
                output_dir=tmp_path,
                progress_callback="not-callable",  # type: ignore[arg-type]
            )

        assert progress_ytdlp.fake.instances == []


# ---------------------------------------------------------------------------
# FFmpeg progress integration (deterministic fake subprocess)
# ---------------------------------------------------------------------------


class BlockingStdout:
    def __init__(self, process: FakeFFmpegProcess) -> None:
        self._process = process
        self.closed = False

    def __iter__(self) -> BlockingStdout:
        return self

    def __next__(self) -> str:
        self._process.gone.wait(timeout=10.0)
        raise StopIteration

    def close(self) -> None:
        self.closed = True


class FakeFFmpegProcess:
    def __init__(
        self,
        command: list[str],
        *,
        stdout_text: str,
        stderr_text: str,
        returncode: int,
        content: bytes | None,
        block: bool,
    ) -> None:
        self.command = list(command)
        self.kwargs: dict[str, Any] = {}
        self.returncode: int | None = returncode
        self.killed = False
        self.gone = threading.Event()
        if not block:
            self.gone.set()
        self.stdout: Any = (
            BlockingStdout(self) if block else io.StringIO(stdout_text)
        )
        self.stderr = io.StringIO(stderr_text)
        if content is not None:
            Path(command[-1]).write_bytes(content)

    def kill(self) -> None:
        self.killed = True
        if self.returncode is None or self.returncode == 0:
            self.returncode = -9
        self.gone.set()

    def wait(self, timeout: float | None = None) -> int:
        if not self.gone.wait(timeout):
            raise subprocess.TimeoutExpired(self.command, timeout or 0.0)
        assert self.returncode is not None
        return self.returncode


class PopenRecorder:
    def __init__(self) -> None:
        self.instances: list[FakeFFmpegProcess] = []
        self.calls: list[tuple[list[str], dict[str, Any]]] = []
        self.launch_error: BaseException | None = None
        self.config: dict[str, Any] = {}

    def configure(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        stdout_text: str = "",
        stderr_text: str = "",
        returncode: int = 0,
        content: bytes | None = b"processed media bytes",
        block: bool = False,
        launch_error: BaseException | None = None,
    ) -> None:
        self.instances = []
        self.calls = []
        self.launch_error = launch_error
        self.config = {
            "stdout_text": stdout_text,
            "stderr_text": stderr_text,
            "returncode": returncode,
            "content": content,
            "block": block,
        }

        def factory(command: list[str], **kwargs: Any) -> FakeFFmpegProcess:
            self.calls.append((list(command), kwargs))
            if self.launch_error is not None:
                raise self.launch_error
            process = FakeFFmpegProcess(
                [str(item) for item in command],
                **self.config,
            )
            process.kwargs = kwargs
            self.instances.append(process)
            return process

        monkeypatch.setattr(ffmpeg_module.subprocess, "Popen", factory)


def inspection(*, duration: float | None = 10.0) -> SimpleNamespace:
    return SimpleNamespace(
        has_video=True,
        has_audio=True,
        video_streams=(object(),),
        audio_streams=(object(),),
        duration=duration,
        width=1920,
        height=1080,
        video_codec="avc1",
        audio_codec="mp4a",
        container="mp4",
    )


def validated() -> SimpleNamespace:
    return SimpleNamespace(
        has_video=True,
        has_audio=True,
        video_streams=(object(),),
        audio_streams=(object(),),
    )


@pytest.fixture
def fake_ffmpeg(monkeypatch: pytest.MonkeyPatch) -> PopenRecorder:
    recorder = PopenRecorder()
    recorder.configure(monkeypatch)
    monkeypatch.setattr(
        ffmpeg_module,
        "find_ffmpeg",
        lambda executable=None: FAKE_FFMPEG,
    )
    validated_paths: list[object] = []
    inspected_paths: list[object] = []

    def fake_validate(path: object, **kwargs: object) -> SimpleNamespace:
        validated_paths.append(path)
        return validated()

    def fake_inspect(path: object, **kwargs: object) -> SimpleNamespace:
        inspected_paths.append(path)
        return inspection()

    monkeypatch.setattr(ffmpeg_module, "validate_media", fake_validate)
    monkeypatch.setattr(ffmpeg_module, "inspect_media", fake_inspect)
    return recorder


@pytest.fixture
def merge_inputs(tmp_path: Path) -> tuple[Path, Path, Path]:
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    video = source_dir / "Example.f137.mp4"
    audio = source_dir / "Example.f140.m4a"
    video.write_bytes(b"video source bytes")
    audio.write_bytes(b"audio source bytes")
    return video.resolve(), audio.resolve(), tmp_path / "output"


def merge_selection() -> FormatSelection:
    return FormatSelection(
        video=MediaFormat(
            format_id="137",
            ext="mp4",
            width=1920,
            height=1080,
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


def muxed_selection() -> FormatSelection:
    return FormatSelection(
        video=MediaFormat(
            format_id="18",
            ext="mp4",
            width=1280,
            height=720,
            vcodec="avc1",
            acodec="mp4a",
        )
    )


def merge_result(
    video: Path, audio: Path, output_dir: Path
) -> DownloadResult:
    selection = merge_selection()
    assert selection.video is not None
    assert selection.audio is not None
    files = (
        DownloadedFile(
            format=selection.video,
            path=video,
            size_bytes=video.stat().st_size,
        ),
        DownloadedFile(
            format=selection.audio,
            path=audio,
            size_bytes=audio.stat().st_size,
        ),
    )
    return DownloadResult(
        metadata=MediaMetadata(
            source_url=VALID_URL,
            title="Example",
            id="abc123",
        ),
        selection=selection,
        output_dir=output_dir.resolve(),
        files=files,
    )


def single_result(source: Path, output_dir: Path) -> DownloadResult:
    selection = muxed_selection()
    assert selection.video is not None
    return DownloadResult(
        metadata=MediaMetadata(
            source_url=VALID_URL,
            title="Example",
            id="abc123",
        ),
        selection=selection,
        output_dir=output_dir.resolve(),
        files=(
            DownloadedFile(
                format=selection.video,
                path=source,
                size_bytes=source.stat().st_size,
            ),
        ),
    )


PROGRESS_OUTPUT = (
    "total_size=1024\n"
    "out_time_us=3000000\n"
    "speed=2.5x\n"
    "progress=continue\n"
    "total_size=2048\n"
    "out_time_us=10000000\n"
    "speed=4.0x\n"
    "progress=end\n"
)


class TestFFmpegProgressCallback:
    def test_merge_emits_started_progress_and_finished_events(
        self,
        fake_ffmpeg: PopenRecorder,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
    ) -> None:
        video, audio, output_dir = merge_inputs
        fake_ffmpeg.configure(
            monkeypatch,
            stdout_text=PROGRESS_OUTPUT,
            returncode=0,
        )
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
        assert len(events) == 3
        started, progress, finished = events
        assert started.status == "started"
        assert started.operation == "merge"
        assert started.duration_seconds == 10.0
        assert started.fraction is None
        assert progress.status == "progress"
        assert progress.operation == "merge"
        assert progress.out_time_seconds == 3.0
        assert progress.duration_seconds == 10.0
        assert progress.speed == 2.5
        assert progress.total_size_bytes == 1024
        assert progress.fraction == 0.3
        assert finished.status == "finished"
        assert finished.operation == "merge"
        assert finished.out_time_seconds == 10.0
        assert finished.speed == 4.0
        assert finished.total_size_bytes == 2048
        assert finished.fraction == 1.0
        assert finished.percentage == 100.0

        command, kwargs = fake_ffmpeg.calls[0]
        assert command[0] == str(FAKE_FFMPEG)
        progress_index = command.index("-progress")
        assert command[progress_index + 1] == "pipe:1"
        assert "-c" in command
        assert command[command.index("-c") + 1] == "copy"
        assert command[-1].endswith(".mp4")
        assert kwargs["text"] is True
        assert kwargs["encoding"] == "utf-8"
        assert kwargs["errors"] == "replace"
        assert kwargs["stdout"] is subprocess.PIPE
        assert kwargs["stderr"] is subprocess.PIPE
        map_index = command.index("-map")
        assert command[map_index + 1] == "0:v:0"
        map_index = command.index("-map", map_index + 1)
        assert command[map_index + 1] == "1:a:0"

    def test_remux_emits_events_with_remux_operation(
        self,
        fake_ffmpeg: PopenRecorder,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        source = tmp_path / "source.mp4"
        source.write_bytes(b"source media bytes")
        output_dir = tmp_path / "output"
        fake_ffmpeg.configure(
            monkeypatch,
            stdout_text=PROGRESS_OUTPUT,
            returncode=0,
        )
        events: list[ProcessingProgress] = []

        result = remux_media(
            source,
            container="mkv",
            output_dir=output_dir,
            progress_callback=events.append,
        )

        assert result.operation == "remux"
        assert result.container == "mkv"
        assert [event.status for event in events] == [
            "started",
            "progress",
            "finished",
        ]
        assert all(event.operation == "remux" for event in events)
        command = fake_ffmpeg.calls[0][0]
        assert command[command.index("-progress") + 1] == "pipe:1"
        assert "-map" in command
        assert command[command.index("-map") + 1] == "0"
        assert command[command.index("-c") + 1] == "copy"

    def test_callback_exceptions_do_not_interrupt_processing(
        self,
        fake_ffmpeg: PopenRecorder,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
    ) -> None:
        video, audio, output_dir = merge_inputs
        fake_ffmpeg.configure(
            monkeypatch,
            stdout_text=PROGRESS_OUTPUT,
            returncode=0,
        )
        calls: list[ProcessingProgress] = []

        def failing(event: ProcessingProgress) -> None:
            calls.append(event)
            raise RuntimeError("progress renderer failed")

        result = merge_video_audio(
            video,
            audio,
            selection=merge_selection(),
            output_dir=output_dir,
            progress_callback=failing,
        )

        assert result.path.is_file()
        assert len(calls) == 3
        assert len(fake_ffmpeg.instances) == 1

    def test_callback_keyboard_interrupt_cleans_up_subprocess_and_temp(
        self,
        fake_ffmpeg: PopenRecorder,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
    ) -> None:
        video, audio, output_dir = merge_inputs
        fake_ffmpeg.configure(
            monkeypatch,
            stdout_text=PROGRESS_OUTPUT,
            returncode=0,
        )

        def interrupting(event: ProcessingProgress) -> None:
            if event.status == "progress":
                raise KeyboardInterrupt

        with pytest.raises(KeyboardInterrupt):
            merge_video_audio(
                video,
                audio,
                selection=merge_selection(),
                output_dir=output_dir,
                progress_callback=interrupting,
            )

        process = fake_ffmpeg.instances[0]
        assert process.killed is True
        assert list(output_dir.iterdir()) == []
        assert video.read_bytes() == b"video source bytes"
        assert audio.read_bytes() == b"audio source bytes"

    def test_missing_progress_output_emits_no_fabricated_events(
        self,
        fake_ffmpeg: PopenRecorder,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
    ) -> None:
        video, audio, output_dir = merge_inputs
        fake_ffmpeg.configure(monkeypatch, stdout_text="", returncode=0)
        events: list[ProcessingProgress] = []

        result = merge_video_audio(
            video,
            audio,
            selection=merge_selection(),
            output_dir=output_dir,
            progress_callback=events.append,
        )

        assert result.path.is_file()
        assert len(events) == 1
        assert events[0].status == "started"
        assert events[0].out_time_seconds is None

    def test_malformed_progress_lines_are_ignored(
        self,
        fake_ffmpeg: PopenRecorder,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
    ) -> None:
        video, audio, output_dir = merge_inputs
        stdout_text = (
            "garbage\n"
            "=bad\n"
            "out_time_us=1000000\n"
            "speed=N/A\n"
            "progress=continue\n"
            "progress=end\n"
        )
        fake_ffmpeg.configure(
            monkeypatch, stdout_text=stdout_text, returncode=0
        )
        events: list[ProcessingProgress] = []

        merge_video_audio(
            video,
            audio,
            selection=merge_selection(),
            output_dir=output_dir,
            progress_callback=events.append,
        )

        assert [event.status for event in events] == [
            "started",
            "progress",
            "finished",
        ]
        assert events[1].out_time_seconds == 1.0
        assert events[1].speed is None
        assert events[2].fraction == 1.0

    def test_failure_after_progress_preserves_error_and_cleans_temp(
        self,
        fake_ffmpeg: PopenRecorder,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
    ) -> None:
        video, audio, output_dir = merge_inputs
        fake_ffmpeg.configure(
            monkeypatch,
            stdout_text=(
                "out_time_us=1000000\n"
                "progress=continue\n"
            ),
            stderr_text="encoder failed",
            returncode=1,
        )
        events: list[ProcessingProgress] = []

        with pytest.raises(FFmpegExecutionError) as excinfo:
            merge_video_audio(
                video,
                audio,
                selection=merge_selection(),
                output_dir=output_dir,
                progress_callback=events.append,
            )

        error = excinfo.value
        assert error.returncode == 1
        assert error.stderr == "encoder failed"
        assert "failed with exit code 1" in str(error)
        assert "encoder failed" in str(error)
        assert [event.status for event in events] == [
            "started",
            "progress",
        ]
        assert list(output_dir.iterdir()) == []

    def test_permission_failure_is_classified_with_progress_enabled(
        self,
        fake_ffmpeg: PopenRecorder,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
    ) -> None:
        video, audio, output_dir = merge_inputs
        fake_ffmpeg.configure(
            monkeypatch,
            stderr_text="Permission denied",
            returncode=1,
        )

        with pytest.raises(PermissionDeniedError) as excinfo:
            merge_video_audio(
                video,
                audio,
                selection=merge_selection(),
                output_dir=output_dir,
                progress_callback=lambda event: None,
            )

        assert isinstance(excinfo.value.__cause__, FFmpegExecutionError)
        assert list(output_dir.iterdir()) == []

    def test_timeout_kills_process_and_reports_timeout(
        self,
        fake_ffmpeg: PopenRecorder,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
    ) -> None:
        video, audio, output_dir = merge_inputs
        fake_ffmpeg.configure(
            monkeypatch,
            stderr_text="\x1b[31mtimed out hard\x1b[0m",
            returncode=0,
            block=True,
        )
        started_at = time.monotonic()

        with pytest.raises(FFmpegExecutionError) as excinfo:
            merge_video_audio(
                video,
                audio,
                selection=merge_selection(),
                output_dir=output_dir,
                timeout=0.05,
                progress_callback=lambda event: None,
            )

        elapsed = time.monotonic() - started_at
        error = excinfo.value
        assert elapsed < 5.0
        assert error.returncode is None
        assert error.stderr == "\x1b[31mtimed out hard\x1b[0m"
        assert "timed out after 0.05 seconds" in str(error)
        assert "timed out hard" in str(error)
        assert "\x1b" not in str(error)
        assert isinstance(error.__cause__, subprocess.TimeoutExpired)
        process = fake_ffmpeg.instances[0]
        assert process.killed is True
        assert list(output_dir.iterdir()) == []

    @pytest.mark.parametrize(
        ("launch_error", "expected_type", "message"),
        [
            (
                FileNotFoundError(2, "No such file or directory", "ffmpeg"),
                FFmpegNotFoundError,
                "could not be started",
            ),
            (
                PermissionError(13, "Permission denied", "ffmpeg"),
                PermissionDeniedError,
                "Unable to execute FFmpeg",
            ),
            (
                OSError(13, "Permission denied"),
                PermissionDeniedError,
                "Unable to execute FFmpeg",
            ),
            (
                OSError(errno.EINVAL, "Exec format error"),
                FFmpegExecutionError,
                "Unable to execute FFmpeg",
            ),
        ],
        ids=["not-found", "permission-error", "os-permission", "os-error"],
    )
    def test_launch_failures_are_mapped_with_progress_enabled(
        self,
        fake_ffmpeg: PopenRecorder,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
        launch_error: BaseException,
        expected_type: type[Exception],
        message: str,
    ) -> None:
        video, audio, output_dir = merge_inputs
        fake_ffmpeg.configure(monkeypatch, launch_error=launch_error)

        with pytest.raises(expected_type, match=message) as excinfo:
            merge_video_audio(
                video,
                audio,
                selection=merge_selection(),
                output_dir=output_dir,
                progress_callback=lambda event: None,
            )

        assert excinfo.value.__cause__ is launch_error
        assert list(output_dir.iterdir()) == []

    def test_duration_probe_failure_leaves_duration_unknown(
        self,
        fake_ffmpeg: PopenRecorder,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
    ) -> None:
        video, audio, output_dir = merge_inputs
        fake_ffmpeg.configure(
            monkeypatch, stdout_text=PROGRESS_OUTPUT, returncode=0
        )

        def failing_inspect(path: object, **kwargs: object) -> SimpleNamespace:
            raise FFmpegExecutionError("probe failed", command=["ffprobe"])

        monkeypatch.setattr(ffmpeg_module, "inspect_media", failing_inspect)
        events: list[ProcessingProgress] = []

        result = merge_video_audio(
            video,
            audio,
            selection=merge_selection(),
            output_dir=output_dir,
            progress_callback=events.append,
        )

        assert result.path.is_file()
        assert events[0].status == "started"
        assert events[0].duration_seconds is None
        assert events[1].fraction is None
        assert events[2].status == "finished"
        assert events[2].fraction is None

    def test_duration_probe_falls_back_to_other_source(
        self,
        fake_ffmpeg: PopenRecorder,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
    ) -> None:
        video, audio, output_dir = merge_inputs
        fake_ffmpeg.configure(
            monkeypatch, stdout_text=PROGRESS_OUTPUT, returncode=0
        )
        durations = iter([None, 7.5])
        calls: list[object] = []

        def fake_inspect(path: object, **kwargs: object) -> SimpleNamespace:
            calls.append(path)
            return inspection(duration=next(durations))

        monkeypatch.setattr(ffmpeg_module, "inspect_media", fake_inspect)
        events: list[ProcessingProgress] = []

        merge_video_audio(
            video,
            audio,
            selection=merge_selection(),
            output_dir=output_dir,
            progress_callback=events.append,
        )

        assert events[0].duration_seconds == 7.5
        assert calls == [video, audio]

    def test_process_download_forwards_callback_for_merge(
        self,
        fake_ffmpeg: PopenRecorder,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
    ) -> None:
        video, audio, output_dir = merge_inputs
        fake_ffmpeg.configure(
            monkeypatch, stdout_text=PROGRESS_OUTPUT, returncode=0
        )
        result = merge_result(video, audio, video.parent)
        events: list[ProcessingProgress] = []

        processed = process_download(
            result,
            output_dir=output_dir,
            progress_callback=events.append,
        )

        assert processed.operation == "merge"
        assert processed.path.is_file()
        assert [event.status for event in events] == [
            "started",
            "progress",
            "finished",
        ]
        assert events[0].operation == "merge"

    def test_process_download_forwards_callback_for_remux(
        self,
        fake_ffmpeg: PopenRecorder,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        source = tmp_path / "source.mp4"
        source.write_bytes(b"source media bytes")
        output_dir = tmp_path / "output"
        fake_ffmpeg.configure(
            monkeypatch, stdout_text=PROGRESS_OUTPUT, returncode=0
        )
        result = single_result(source, tmp_path)
        events: list[ProcessingProgress] = []

        processed = process_download(
            result,
            container="mkv",
            output_dir=output_dir,
            progress_callback=events.append,
        )

        assert processed.operation == "remux"
        assert processed.container == "mkv"
        assert [event.status for event in events] == [
            "started",
            "progress",
            "finished",
        ]
        assert all(event.operation == "remux" for event in events)

    def test_process_download_noop_does_not_invoke_progress_callback(
        self,
        fake_ffmpeg: PopenRecorder,
        tmp_path: Path,
    ) -> None:
        source = tmp_path / "source.mp4"
        source.write_bytes(b"source media bytes")
        result = single_result(source, tmp_path)
        events: list[ProcessingProgress] = []

        processed = process_download(
            result,
            progress_callback=events.append,
        )

        assert processed.operation == "none"
        assert processed.path == source.resolve()
        assert events == []
        assert fake_ffmpeg.calls == []

    @pytest.mark.parametrize("value", ["not-callable", 42, []])
    def test_invalid_progress_callback_type_is_rejected(
        self,
        fake_ffmpeg: PopenRecorder,
        merge_inputs: tuple[Path, Path, Path],
        value: object,
    ) -> None:
        video, audio, output_dir = merge_inputs

        with pytest.raises(TypeError, match="progress_callback"):
            merge_video_audio(
                video,
                audio,
                selection=merge_selection(),
                output_dir=output_dir,
                progress_callback=value,  # type: ignore[arg-type]
            )
        with pytest.raises(TypeError, match="progress_callback"):
            remux_media(
                video,
                container="mkv",
                output_dir=output_dir,
                progress_callback=value,  # type: ignore[arg-type]
            )
        result = single_result(video, video.parent)
        with pytest.raises(TypeError, match="progress_callback"):
            process_download(
                result,
                output_dir=output_dir,
                progress_callback=value,  # type: ignore[arg-type]
            )
        assert fake_ffmpeg.calls == []
