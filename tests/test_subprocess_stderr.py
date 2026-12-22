"""D2 regression tests for bounded subprocess stderr handling."""

from __future__ import annotations

import io
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from mediaforge_cli import ffmpeg as ffmpeg_module
from mediaforge_cli import validation as validation_module
from mediaforge_cli._subprocess import (
    BoundedTextBuffer,
    iter_bounded_lines,
)
from mediaforge_cli.errors import (
    FFmpegExecutionError,
    FFmpegNotFoundError,
    InvalidMediaFormatError,
)
from mediaforge_cli.ffmpeg import merge_video_audio
from mediaforge_cli.formats import FormatSelection, MediaFormat
from mediaforge_cli.validation import inspect_media

_MODE_ENV = "MEDIAFORGE_CLI_D2_MODE"
_PID_ENV = "MEDIAFORGE_CLI_D2_PID_FILE"

_FFPROBE_JSON = (
    b'{"format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2"}, '
    b'"streams": [{"index": 0, "codec_type": "video", '
    b'"codec_name": "h264", "width": 64, "height": 48}]}'
)


def make_launcher(directory: Path, name: str, body: str) -> Path:
    script = directory / f"{name}.py"
    script.write_text(body, encoding="utf-8")
    if os.name == "nt":
        launcher = directory / f"{name}.cmd"
        launcher.write_text(
            f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n',
            encoding="ascii",
        )
        return launcher
    launcher = directory / name
    launcher.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n',
        encoding="utf-8",
    )
    launcher.chmod(0o755)
    return launcher


FFMPEG_BODY = """\
import os
import sys
import time
from pathlib import Path

mode = os.environ.get("MEDIAFORGE_CLI_D2_MODE", "ok")
stderr = sys.stderr.buffer
stdout = sys.stdout.buffer
pid_file = os.environ.get("MEDIAFORGE_CLI_D2_PID_FILE")

if mode == "small_failure":
    stderr.write(b"small failure detail\\n")
    stderr.flush()
    sys.exit(1)
if mode == "large_failure":
    stderr.write(b"x" * 300000 + b"\\nfinal fatal detail\\n")
    stderr.flush()
    Path(sys.argv[-1]).write_bytes(b"partial")
    sys.exit(1)
if mode == "large_success":
    stderr.write(b"y" * 300000)
    stderr.flush()
    Path(sys.argv[-1]).write_bytes(b"processed media bytes")
    sys.exit(0)
if mode == "unicode_failure":
    stderr.write("خطای شبکه\\n".encode("utf-8"))
    stderr.flush()
    sys.exit(1)
if mode == "simultaneous":
    stdout.write(b"o" * 500000)
    stdout.flush()
    stderr.write(b"e" * 500000)
    stderr.flush()
    sys.exit(1)
if mode == "progress_large_failure":
    stdout.write(b"out_time_us=1000000\\nprogress=continue\\n")
    stdout.flush()
    stderr.write(b"z" * 300000 + b"\\nprogress fatal detail\\n")
    stderr.flush()
    sys.exit(1)
if mode == "progress_large_success":
    stdout.write(
        b"out_time_us=1000000\\nprogress=continue\\n"
        b"out_time_us=2000000\\nprogress=end\\n"
    )
    stdout.flush()
    stderr.write(b"w" * 300000)
    stderr.flush()
    Path(sys.argv[-1]).write_bytes(b"processed media bytes")
    sys.exit(0)
if mode == "timeout":
    stderr.write(b"t" * 200000)
    stderr.flush()
    if pid_file:
        Path(pid_file).write_text(str(os.getpid()), encoding="ascii")
    time.sleep(30)
    sys.exit(0)
stderr.write(b"small warning\\n")
stderr.flush()
Path(sys.argv[-1]).write_bytes(b"processed media bytes")
sys.exit(0)
"""

FFPROBE_BODY = f"""\
import os
import sys
import time
from pathlib import Path

mode = os.environ.get("MEDIAFORGE_CLI_D2_MODE", "ok")
stderr = sys.stderr.buffer
payload = {_FFPROBE_JSON!r}
pid_file = os.environ.get("MEDIAFORGE_CLI_D2_PID_FILE")

if mode == "small_failure":
    stderr.write(b"probe small failure\\n")
    stderr.flush()
    sys.exit(1)
if mode == "large_failure":
    stderr.write(b"x" * 300000 + b"\\nInvalid data found when processing input\\n")
    stderr.flush()
    sys.exit(1)
if mode == "large_success":
    stderr.write(b"y" * 300000)
    stderr.flush()
    sys.stdout.buffer.write(payload)
    sys.stdout.buffer.flush()
    sys.exit(0)
if mode == "unicode_failure":
    stderr.write("خطای پروب\\n".encode("utf-8"))
    stderr.flush()
    sys.exit(1)
if mode == "timeout":
    stderr.write(b"t" * 200000)
    stderr.flush()
    if pid_file:
        Path(pid_file).write_text(str(os.getpid()), encoding="ascii")
    time.sleep(30)
    sys.exit(0)
stderr.write(b"small probe warning\\n")
stderr.flush()
sys.stdout.buffer.write(payload)
sys.stdout.buffer.flush()
sys.exit(0)
"""


@pytest.fixture
def ffmpeg_launcher(tmp_path: Path) -> Path:
    return make_launcher(tmp_path, "fake_ffmpeg", FFMPEG_BODY)


@pytest.fixture
def ffprobe_launcher(tmp_path: Path) -> Path:
    return make_launcher(tmp_path, "fake_ffprobe", FFPROBE_BODY)


def merge_call(
    tmp_path: Path,
    launcher: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    mode: str,
    progress_callback: object = None,
    timeout: float | None = 5.0,
    pid_file: Path | None = None,
) -> SimpleNamespace:
    video = tmp_path / "video.mp4"
    audio = tmp_path / "audio.mp4"
    video.write_bytes(b"video bytes")
    audio.write_bytes(b"audio bytes")
    output_dir = tmp_path / "output"
    monkeypatch.setenv(_MODE_ENV, mode)
    if pid_file is not None:
        monkeypatch.setenv(_PID_ENV, str(pid_file))
    else:
        monkeypatch.delenv(_PID_ENV, raising=False)
    monkeypatch.setattr(
        ffmpeg_module,
        "find_ffmpeg",
        lambda executable=None: launcher,
    )
    monkeypatch.setattr(
        ffmpeg_module,
        "validate_media",
        lambda *args, **kwargs: SimpleNamespace(
            duration_check=None,
            stream_check=None,
            container_timeline_check=None,
        ),
    )
    monkeypatch.setattr(
        ffmpeg_module,
        "inspect_media",
        lambda *args, **kwargs: SimpleNamespace(
            has_video=True,
            has_audio=True,
            video_streams=(object(),),
            audio_streams=(object(),),
            duration=None,
            width=64,
            height=48,
            video_codec="avc1",
            audio_codec="mp4a",
        ),
    )
    selection = FormatSelection(
        video=MediaFormat(
            format_id="137",
            ext="mp4",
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
    return SimpleNamespace(
        call=lambda: merge_video_audio(
            video,
            audio,
            selection=selection,
            output_dir=output_dir,
            ffmpeg_executable=launcher,
            timeout=timeout,
            progress_callback=progress_callback,  # type: ignore[arg-type]
        ),
        output_dir=output_dir,
        video=video,
        audio=audio,
    )


def inspect_call(
    tmp_path: Path,
    launcher: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    mode: str,
    timeout: float | None = 5.0,
    pid_file: Path | None = None,
) -> SimpleNamespace:
    path = tmp_path / "media.mp4"
    path.write_bytes(b"media content")
    monkeypatch.setenv(_MODE_ENV, mode)
    if pid_file is not None:
        monkeypatch.setenv(_PID_ENV, str(pid_file))
    else:
        monkeypatch.delenv(_PID_ENV, raising=False)
    monkeypatch.setattr(
        validation_module,
        "find_ffprobe",
        lambda executable=None: launcher,
    )
    return SimpleNamespace(
        call=lambda: inspect_media(
            path,
            ffprobe_executable=launcher,
            timeout=timeout,
        ),
        path=path,
    )


def assert_mediaforge_reader_threads_finished() -> None:
    alive = [
        thread.name
        for thread in threading.enumerate()
        if thread.name
        in (
            "mediaforge-cli-stdout",
            "mediaforge-cli-stderr",
            "mediaforge-cli-ffmpeg-stderr",
        )
        and thread.is_alive()
    ]
    assert alive == []


def capture_timeout_process_ready(
    monkeypatch: pytest.MonkeyPatch,
    pid_file: Path,
) -> list[int]:
    """Capture spawned PIDs and wait for the fake child's ready marker.

    The fake child writes its bounded-stderr burst and then its pid file
    before sleeping. Waiting for that marker inside the Popen wrapper
    ensures the production timeout measures a started child that has already
    produced stderr, instead of racing interpreter startup under load. The
    returned process ids are the real spawned Popen ids used for cleanup
    assertions; no timing threshold or production timeout is changed.
    """
    original_popen = subprocess.Popen
    launched_pids: list[int] = []

    def ready_popen(*args: Any, **kwargs: Any) -> Any:
        process = original_popen(*args, **kwargs)
        launched_pids.append(process.pid)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and process.poll() is None:
            if pid_file.is_file():
                break
            time.sleep(0.01)
        return process

    monkeypatch.setattr(subprocess, "Popen", ready_popen)
    return launched_pids


class TestFFmpegBoundedStderr:
    def test_small_stderr_failure_preserves_diagnostic(
        self,
        tmp_path: Path,
        ffmpeg_launcher: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        setup = merge_call(tmp_path, ffmpeg_launcher, monkeypatch, mode="small_failure")

        with pytest.raises(FFmpegExecutionError) as excinfo:
            setup.call()

        error = excinfo.value
        assert error.stderr is not None
        assert "small failure detail" in error.stderr
        assert "small failure detail" in str(error)
        assert list(setup.output_dir.iterdir()) == []

    def test_large_stderr_failure_is_truncated_with_tail_diagnostic(
        self,
        tmp_path: Path,
        ffmpeg_launcher: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        setup = merge_call(tmp_path, ffmpeg_launcher, monkeypatch, mode="large_failure")

        with pytest.raises(FFmpegExecutionError) as excinfo:
            setup.call()

        error = excinfo.value
        assert error.stderr is not None
        assert len(error.stderr) < 300000
        assert "truncated" in error.stderr
        assert "final fatal detail" in error.stderr
        assert "final fatal detail" in str(error)
        assert "truncated" in str(error)
        assert list(setup.output_dir.iterdir()) == []

    def test_large_stderr_success_publishes_output(
        self,
        tmp_path: Path,
        ffmpeg_launcher: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        setup = merge_call(tmp_path, ffmpeg_launcher, monkeypatch, mode="large_success")

        result = setup.call()

        assert result.path.read_bytes() == b"processed media bytes"
        assert list(setup.output_dir.iterdir()) == [result.path]
        assert list(setup.output_dir.glob(".mediaforge-cli-*")) == []

    def test_timeout_with_large_stderr_kills_process_and_cleans(
        self,
        tmp_path: Path,
        ffmpeg_launcher: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        pid_file = tmp_path / "ffmpeg.pid"
        setup = merge_call(
            tmp_path,
            ffmpeg_launcher,
            monkeypatch,
            mode="timeout",
            timeout=1.5,
            pid_file=pid_file,
        )
        launched_pids = capture_timeout_process_ready(monkeypatch, pid_file)
        started_at = time.monotonic()

        with pytest.raises(FFmpegExecutionError) as excinfo:
            setup.call()

        elapsed = time.monotonic() - started_at
        error = excinfo.value
        assert elapsed >= 1.45
        assert elapsed < 5.0
        assert error.returncode is None
        assert isinstance(error.__cause__, subprocess.TimeoutExpired)
        assert error.stderr is not None
        assert len(error.stderr) < 200000
        assert "timed out" in str(error)
        assert list(setup.output_dir.iterdir()) == []
        assert launched_pids
        if os.name == "posix":
            for pid in launched_pids:
                with pytest.raises(ProcessLookupError):
                    os.kill(pid, 0)

    def test_unicode_stderr_preserves_characters(
        self,
        tmp_path: Path,
        ffmpeg_launcher: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        setup = merge_call(tmp_path, ffmpeg_launcher, monkeypatch, mode="unicode_failure")

        with pytest.raises(FFmpegExecutionError) as excinfo:
            setup.call()

        error = excinfo.value
        assert error.stderr is not None
        assert "خطای شبکه" in error.stderr
        assert "خطای شبکه" in str(error)
        assert list(setup.output_dir.iterdir()) == []

    def test_simultaneous_large_stdout_and_stderr_do_not_deadlock(
        self,
        tmp_path: Path,
        ffmpeg_launcher: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        setup = merge_call(
            tmp_path,
            ffmpeg_launcher,
            monkeypatch,
            mode="simultaneous",
            timeout=5.0,
        )
        started_at = time.monotonic()

        with pytest.raises(FFmpegExecutionError) as excinfo:
            setup.call()

        elapsed = time.monotonic() - started_at
        error = excinfo.value
        assert elapsed < 5.0
        assert error.stderr is not None
        assert len(error.stderr) < 500000
        assert "truncated" in error.stderr
        assert list(setup.output_dir.iterdir()) == []
        assert_mediaforge_reader_threads_finished()

    def test_progress_path_bounds_large_stderr_on_failure(
        self,
        tmp_path: Path,
        ffmpeg_launcher: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        events: list[object] = []
        setup = merge_call(
            tmp_path,
            ffmpeg_launcher,
            monkeypatch,
            mode="progress_large_failure",
            progress_callback=events.append,
        )

        with pytest.raises(FFmpegExecutionError) as excinfo:
            setup.call()

        error = excinfo.value
        assert error.stderr is not None
        assert len(error.stderr) < 300000
        assert "truncated" in error.stderr
        assert "progress fatal detail" in error.stderr
        assert "progress fatal detail" in str(error)
        assert events
        assert list(setup.output_dir.iterdir()) == []
        assert_mediaforge_reader_threads_finished()

    def test_progress_path_large_stderr_success(
        self,
        tmp_path: Path,
        ffmpeg_launcher: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        events: list[object] = []
        setup = merge_call(
            tmp_path,
            ffmpeg_launcher,
            monkeypatch,
            mode="progress_large_success",
            progress_callback=events.append,
        )

        result = setup.call()

        assert result.path.read_bytes() == b"processed media bytes"
        assert len(events) >= 2
        assert list(setup.output_dir.iterdir()) == [result.path]
        assert_mediaforge_reader_threads_finished()


class TestFFprobeBoundedStderr:
    def test_small_stderr_success(
        self,
        tmp_path: Path,
        ffprobe_launcher: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        setup = inspect_call(tmp_path, ffprobe_launcher, monkeypatch, mode="ok")

        inspection = setup.call()

        assert inspection.width == 64
        assert inspection.height == 48
        assert_mediaforge_reader_threads_finished()

    def test_large_stderr_success(
        self,
        tmp_path: Path,
        ffprobe_launcher: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        setup = inspect_call(tmp_path, ffprobe_launcher, monkeypatch, mode="large_success")

        inspection = setup.call()

        assert inspection.width == 64
        assert_mediaforge_reader_threads_finished()

    def test_large_stderr_failure_is_bounded_and_classified(
        self,
        tmp_path: Path,
        ffprobe_launcher: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        setup = inspect_call(tmp_path, ffprobe_launcher, monkeypatch, mode="large_failure")

        with pytest.raises(InvalidMediaFormatError) as excinfo:
            setup.call()

        error = excinfo.value
        assert error.stderr is not None
        assert len(error.stderr) < 300000
        assert "truncated" in error.stderr
        assert "Invalid data found" in error.stderr
        assert "truncated" in str(error)
        assert_mediaforge_reader_threads_finished()

    def test_timeout_with_large_stderr_kills_process(
        self,
        tmp_path: Path,
        ffprobe_launcher: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        pid_file = tmp_path / "ffprobe.pid"
        setup = inspect_call(
            tmp_path,
            ffprobe_launcher,
            monkeypatch,
            mode="timeout",
            timeout=1.5,
            pid_file=pid_file,
        )
        launched_pids = capture_timeout_process_ready(monkeypatch, pid_file)
        started_at = time.monotonic()

        with pytest.raises(FFmpegExecutionError) as excinfo:
            setup.call()

        elapsed = time.monotonic() - started_at
        error = excinfo.value
        assert elapsed >= 1.45
        assert elapsed < 5.0
        assert error.returncode is None
        assert isinstance(error.__cause__, subprocess.TimeoutExpired)
        assert error.stderr is not None
        assert len(error.stderr) < 200000
        assert "timed out" in str(error)
        assert launched_pids
        if os.name == "posix":
            for pid in launched_pids:
                with pytest.raises(ProcessLookupError):
                    os.kill(pid, 0)
        assert_mediaforge_reader_threads_finished()

    def test_unicode_stderr_failure(
        self,
        tmp_path: Path,
        ffprobe_launcher: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        setup = inspect_call(tmp_path, ffprobe_launcher, monkeypatch, mode="unicode_failure")

        with pytest.raises(FFmpegExecutionError) as excinfo:
            setup.call()

        error = excinfo.value
        assert error.stderr is not None
        assert "خطای پروب" in error.stderr
        assert "خطای پروب" in str(error)
        assert_mediaforge_reader_threads_finished()

    def test_oversized_stdout_is_bounded_with_clear_error(
        self,
        tmp_path: Path,
        ffprobe_launcher: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(validation_module, "PROBE_STDOUT_LIMIT", 32)
        setup = inspect_call(tmp_path, ffprobe_launcher, monkeypatch, mode="ok")

        with pytest.raises(InvalidMediaFormatError, match="retention limit"):
            setup.call()

        assert_mediaforge_reader_threads_finished()

    def test_repeated_runs_do_not_leave_reader_threads(
        self,
        tmp_path: Path,
        ffprobe_launcher: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        setup = inspect_call(tmp_path, ffprobe_launcher, monkeypatch, mode="large_failure")

        for _ in range(5):
            with pytest.raises(InvalidMediaFormatError):
                setup.call()
            assert_mediaforge_reader_threads_finished()


class TestBoundedDiagnosticsUnit:
    def test_small_text_is_preserved_exactly(self) -> None:
        buffer = BoundedTextBuffer(16)

        buffer.append("small diagnostic")

        assert buffer.get_text() == "small diagnostic"
        assert buffer.truncated is False
        assert buffer.omitted_length == 0

    def test_exact_limit_is_not_marked_truncated(self) -> None:
        buffer = BoundedTextBuffer(10)

        buffer.append("0123456789")

        assert buffer.get_text() == "0123456789"
        assert buffer.truncated is False
        assert buffer.omitted_length == 0

    def test_overflow_retains_head_tail_and_exact_omitted_count(self) -> None:
        buffer = BoundedTextBuffer(10)

        buffer.append("HEAD!" + "x" * 100 + "!TAIL")

        text = buffer.get_text()
        assert buffer.truncated is True
        assert buffer.omitted_length == 110 - 10
        assert text.startswith("HEAD!")
        assert text.endswith("!TAIL")
        assert f"truncated {buffer.omitted_length} characters" in text

    def test_many_small_chunks_keep_memory_bounded(self) -> None:
        buffer = BoundedTextBuffer(32)

        for index in range(1000):
            buffer.append(chr(ord("a") + index % 26))

        text = buffer.get_text()
        assert buffer.truncated is True
        assert buffer.omitted_length == 1000 - 32
        assert len(text) < 100
        assert text.startswith("abcdefghijklmnop")
        assert text.endswith("wxyzabcdefghijkl")

    def test_limit_must_be_positive(self) -> None:
        with pytest.raises(ValueError, match="positive"):
            BoundedTextBuffer(0)

    def test_iter_bounded_lines_caps_oversized_line(self) -> None:
        stream = io.StringIO("first\n" + "L" * 200 + "\nlast\n")

        lines = list(iter_bounded_lines(stream, max_line_chars=16))

        assert lines[0] == "first\n"
        assert len(lines[1]) <= 16
        assert lines[1].endswith("...\n")
        assert lines[-1] == "last\n"

    def test_iter_bounded_lines_accepts_plain_iterable(self) -> None:
        lines = list(iter_bounded_lines(["ok\n", "M" * 50 + "\n"], max_line_chars=12))

        assert lines[0] == "ok\n"
        assert len(lines[1]) <= 12
        assert lines[1].endswith("...\n")


class TestLaunchFailuresCleanUpReaders:
    def test_missing_ffmpeg_executable_cleans_reader_threads(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        setup = merge_call(
            tmp_path,
            tmp_path / "missing-ffmpeg",
            monkeypatch,
            mode="ok",
        )

        with pytest.raises(FFmpegNotFoundError, match="could not be started"):
            setup.call()

        assert_mediaforge_reader_threads_finished()

    def test_missing_ffprobe_executable_cleans_reader_threads(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        setup = inspect_call(
            tmp_path,
            tmp_path / "missing-ffprobe",
            monkeypatch,
            mode="ok",
        )

        with pytest.raises(FFmpegNotFoundError, match="could not be started"):
            setup.call()

        assert_mediaforge_reader_threads_finished()
