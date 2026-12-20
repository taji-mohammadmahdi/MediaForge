"""Tests for FFmpeg media processing in mediaforge-cli."""

from __future__ import annotations

import errno
import os
import stat
import subprocess
import tempfile
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import FrozenInstanceError
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

import pytest

from mediaforge_cli import ffmpeg as ffmpeg_module
from mediaforge_cli.downloader import DownloadedFile, DownloadResult
from mediaforge_cli.errors import (
    DiskSpaceError,
    FFmpegError,
    FFmpegExecutionError,
    FFmpegNotFoundError,
    FilenameError,
    OutputValidationError,
    PermissionDeniedError,
)
from mediaforge_cli.extraction import MediaMetadata
from mediaforge_cli.ffmpeg import (
    ProcessedMedia,
    find_ffmpeg,
    merge_video_audio,
    process_download,
    remux_media,
    select_container,
)
from mediaforge_cli.formats import FormatSelection, MediaFormat

VALID_URL = "https://example.com/watch?v=abc123"
BASE_ARGUMENTS = [
    "-hide_banner",
    "-nostats",
    "-nostdin",
    "-loglevel",
    "error",
    "-y",
]
FAKE_FFMPEG = Path("/fake/tools/ffmpeg")


def write_file(path: Path, content: bytes = b"source media bytes") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path.resolve()


@contextmanager
def process_umask(value: int) -> Iterator[None]:
    previous = os.umask(value)
    try:
        yield
    finally:
        os.umask(previous)


def current_umask() -> int:
    previous = os.umask(0)
    os.umask(previous)
    return previous


UMASK_CASES = [
    (0o022, 0o644),
    (0o077, 0o600),
    (0o002, 0o664),
    (0o000, 0o666),
    (0o027, 0o640),
]


@pytest.fixture(autouse=True)
def stub_ffprobe_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    inspection = SimpleNamespace(
        has_video=True,
        has_audio=True,
        video_streams=(object(),),
        audio_streams=(object(),),
    )

    def fake_validate(
        path: object, **kwargs: object
    ) -> SimpleNamespace:
        return SimpleNamespace(
            path=path,
            has_video=inspection.has_video,
            has_audio=inspection.has_audio,
            video_streams=inspection.video_streams,
            audio_streams=inspection.audio_streams,
        )

    monkeypatch.setattr(ffmpeg_module, "validate_media", fake_validate)
    monkeypatch.setattr(
        ffmpeg_module, "inspect_media", lambda *args, **kwargs: inspection
    )


def video_format(
    format_id: str = "137",
    *,
    vcodec: str | None = "avc1",
    acodec: str | None = "none",
    ext: str = "mp4",
    height: int = 1080,
) -> MediaFormat:
    return MediaFormat(
        format_id=format_id,
        ext=ext,
        width=1920,
        height=height,
        vcodec=vcodec,
        acodec=acodec,
    )


def audio_format(
    format_id: str = "140",
    *,
    acodec: str | None = "mp4a",
    ext: str = "m4a",
) -> MediaFormat:
    return MediaFormat(
        format_id=format_id,
        ext=ext,
        vcodec="none",
        acodec=acodec,
        abr=128,
    )


def merge_selection(
    *,
    vcodec: str = "avc1",
    acodec: str = "mp4a",
    video_id: str = "137",
    audio_id: str = "140",
    video_ext: str = "mp4",
    audio_ext: str = "m4a",
) -> FormatSelection:
    return FormatSelection(
        video=video_format(
            video_id,
            vcodec=vcodec,
            acodec="none",
            ext=video_ext,
        ),
        audio=audio_format(audio_id, acodec=acodec, ext=audio_ext),
    )


def muxed_selection(
    *,
    format_id: str = "18",
    ext: str = "mp4",
    vcodec: str = "avc1",
    acodec: str = "mp4a",
) -> FormatSelection:
    return FormatSelection(
        video=video_format(
            format_id,
            vcodec=vcodec,
            acodec=acodec,
            ext=ext,
        )
    )


def audio_selection(
    *,
    format_id: str = "140",
    ext: str = "m4a",
    acodec: str = "mp4a",
) -> FormatSelection:
    return FormatSelection(
        audio=audio_format(format_id, acodec=acodec, ext=ext)
    )


def make_metadata() -> MediaMetadata:
    return MediaMetadata(
        source_url=VALID_URL,
        title="Example Video",
        id="abc123",
    )


def downloaded_file(fmt: MediaFormat, path: Path) -> DownloadedFile:
    resolved = path.resolve()
    return DownloadedFile(
        format=fmt,
        path=resolved,
        size_bytes=resolved.stat().st_size,
    )


def make_result(
    *,
    selection: FormatSelection,
    files: tuple[DownloadedFile, ...],
    output_dir: Path,
) -> DownloadResult:
    return DownloadResult(
        metadata=make_metadata(),
        selection=selection,
        output_dir=output_dir.resolve(),
        files=files,
    )


class FakeFFmpeg:
    def __init__(
        self,
        executable: Path,
        content: bytes,
        runner: Callable[[FakeFFmpeg, list[str], dict[str, Any]], Any] | None,
    ) -> None:
        self.executable = executable
        self.content = content
        self.runner = runner
        self.find_calls: list[object] = []
        self.commands: list[list[str]] = []
        self.options: list[dict[str, Any]] = []

    def find(self, executable: object = None) -> Path:
        self.find_calls.append(executable)
        return self.executable

    def run(
        self, command: list[str], **kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        command_list = list(command)
        self.commands.append(command_list)
        self.options.append(kwargs)
        if self.runner is not None:
            return self.runner(self, command_list, kwargs)
        Path(command_list[-1]).write_bytes(self.content)
        return subprocess.CompletedProcess(
            command_list, 0, stdout="", stderr=""
        )


def install_fake_ffmpeg(
    monkeypatch: pytest.MonkeyPatch,
    *,
    runner: Callable[[FakeFFmpeg, list[str], dict[str, Any]], Any] | None = None,
    content: bytes = b"processed media bytes",
    executable: Path = FAKE_FFMPEG,
) -> FakeFFmpeg:
    fake = FakeFFmpeg(executable, content, runner)
    monkeypatch.setattr(ffmpeg_module, "find_ffmpeg", fake.find)
    monkeypatch.setattr(ffmpeg_module.subprocess, "run", fake.run)
    return fake


def completed_runner(
    *,
    returncode: int = 0,
    stdout: str = "",
    stderr: str = "",
    content: bytes | None = None,
) -> Callable[[FakeFFmpeg, list[str], dict[str, Any]], Any]:
    def runner(
        fake: FakeFFmpeg, command: list[str], kwargs: dict[str, Any]
    ) -> subprocess.CompletedProcess[str]:
        if content is not None:
            Path(command[-1]).write_bytes(content)
        return subprocess.CompletedProcess(
            command, returncode, stdout=stdout, stderr=stderr
        )

    return runner


def merge_call(
    video: Path,
    audio: Path,
    output_dir: Path,
    **kwargs: Any,
) -> ProcessedMedia:
    return merge_video_audio(
        video,
        audio,
        selection=merge_selection(),
        output_dir=output_dir,
        **kwargs,
    )


@pytest.fixture
def merge_inputs(tmp_path: Path) -> tuple[Path, Path, Path]:
    source_dir = tmp_path / "source"
    video = write_file(
        source_dir / "Example Video.f137.mp4",
        b"video source bytes",
    )
    audio = write_file(
        source_dir / "Example Video.f140.m4a",
        b"audio source bytes",
    )
    return video, audio, tmp_path / "output"


@pytest.fixture
def private_temp_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    base = tmp_path / "private-temp"
    base.mkdir(mode=0o700)
    if os.name != "nt":
        os.chmod(base, 0o700)
    monkeypatch.setattr(
        ffmpeg_module.tempfile, "gettempdir", lambda: str(base)
    )
    return base.resolve()


class TestFindFFmpeg:
    def test_defaults_to_ffmpeg_on_path(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        executable = write_file(tmp_path / "bin" / "ffmpeg", b"binary")
        calls: list[str] = []
        monkeypatch.setattr(
            ffmpeg_module.shutil,
            "which",
            lambda name: calls.append(name) or str(executable),
        )

        assert find_ffmpeg() == executable
        assert calls == ["ffmpeg"]

    def test_resolves_relative_explicit_result(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        executable = write_file(
            tmp_path / "bin" / "custom-ffmpeg", b"binary"
        )
        calls: list[str] = []

        def which(name: str) -> str:
            calls.append(name)
            return "bin/custom-ffmpeg"

        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(ffmpeg_module.shutil, "which", which)

        assert find_ffmpeg("custom-ffmpeg") == executable
        assert calls == ["custom-ffmpeg"]

    def test_accepts_pathlike_executable(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        executable = write_file(tmp_path / "custom-ffmpeg", b"binary")
        calls: list[str] = []

        class CustomPath(os.PathLike[str]):
            def __fspath__(self) -> str:
                return str(executable)

        def which(name: str) -> str:
            calls.append(name)
            return str(executable)

        monkeypatch.setattr(ffmpeg_module.shutil, "which", which)

        assert find_ffmpeg(CustomPath()) == executable
        assert calls == [str(executable)]

    @pytest.mark.parametrize("value", [123, True, b"ffmpeg", []])
    def test_rejects_invalid_executable_types(self, value: object) -> None:
        with pytest.raises(TypeError, match="executable"):
            find_ffmpeg(value)  # type: ignore[arg-type]

    @pytest.mark.parametrize("value", ["", "   "])
    def test_rejects_empty_executable_without_lookup(
        self, monkeypatch: pytest.MonkeyPatch, value: str
    ) -> None:
        def fail(name: str) -> None:
            raise AssertionError("shutil.which should not be called")

        monkeypatch.setattr(ffmpeg_module.shutil, "which", fail)

        with pytest.raises(FFmpegNotFoundError, match="empty"):
            find_ffmpeg(value)

    def test_missing_executable_raises_not_found(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(ffmpeg_module.shutil, "which", lambda name: None)

        with pytest.raises(FFmpegNotFoundError) as excinfo:
            find_ffmpeg()

        message = str(excinfo.value)
        assert "ffmpeg" in message
        assert "PATH" in message
        assert excinfo.value.__cause__ is None

    def test_custom_missing_executable_message(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(ffmpeg_module.shutil, "which", lambda name: None)

        with pytest.raises(FFmpegNotFoundError, match="custom-ffmpeg"):
            find_ffmpeg("custom-ffmpeg")

    def test_rejects_non_file_executable_result(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(
            ffmpeg_module.shutil, "which", lambda name: str(tmp_path)
        )

        with pytest.raises(FFmpegNotFoundError, match="not a file"):
            find_ffmpeg()


class TestSelectContainer:
    @pytest.mark.parametrize(
        "vcodec",
        [
            "avc1",
            "avc1.640028",
            "avc3.640028",
            "h264",
            "hev1.1.6.L93.B0",
            "hvc1.1.6.L93.B0",
            "hevc",
            "av01.0.05M.08",
            "av1",
            "mp4v.20.9",
            " AVC1.4D401F ",
            "MP4V",
        ],
    )
    @pytest.mark.parametrize(
        "acodec",
        ["aac", "mp4a", "mp4a.40.2", "mp3", " AAC ", "MP4A.40.2"],
    )
    def test_selects_mp4_for_compatible_codecs(
        self, vcodec: str, acodec: str
    ) -> None:
        selection = merge_selection(vcodec=vcodec, acodec=acodec)

        assert select_container(selection) == "mp4"

    @pytest.mark.parametrize(
        ("vcodec", "acodec"),
        [
            ("vp9", "opus"),
            ("vp8", "opus"),
            ("theora", "vorbis"),
            ("mpeg4", "mp4a"),
            ("unknown", "mp4a"),
            ("avc1", "opus"),
            ("avc1", "vorbis"),
            ("avc1", "unknown"),
            ("vp9", "aac"),
            ("VP09.00.10.08", "OPUS"),
            ("AVC1", "PCM_S16LE"),
        ],
    )
    def test_selects_mkv_for_any_incompatible_codec(
        self, vcodec: str, acodec: str
    ) -> None:
        selection = merge_selection(vcodec=vcodec, acodec=acodec)

        assert select_container(selection) == "mkv"

    @pytest.mark.parametrize(
        "selection",
        [muxed_selection(), audio_selection()],
    )
    def test_requires_separate_streams(
        self, selection: FormatSelection
    ) -> None:
        with pytest.raises(FFmpegError, match="separate"):
            select_container(selection)

    @pytest.mark.parametrize("value", [None, "137+140", object()])
    def test_rejects_non_selection_types(self, value: object) -> None:
        with pytest.raises(TypeError, match="FormatSelection"):
            select_container(value)  # type: ignore[arg-type]


class TestMergeValidation:
    def test_rejects_invalid_selection_type(self, tmp_path: Path) -> None:
        video = write_file(tmp_path / "video.mp4")
        audio = write_file(tmp_path / "audio.m4a")

        with pytest.raises(TypeError, match="selection"):
            merge_video_audio(
                video,
                audio,
                selection="137+140",  # type: ignore[arg-type]
            )

    def test_rejects_selection_without_separate_streams(
        self, tmp_path: Path
    ) -> None:
        video = write_file(tmp_path / "video.mp4")
        audio = write_file(tmp_path / "audio.m4a")

        with pytest.raises(FFmpegError, match="separate"):
            merge_video_audio(
                video,
                audio,
                selection=muxed_selection(),
            )

    def test_rejects_identical_input_paths(self, tmp_path: Path) -> None:
        video = write_file(tmp_path / "video.mp4")

        with pytest.raises(FFmpegError, match="different"):
            merge_video_audio(
                video,
                video,
                selection=merge_selection(),
            )

    @pytest.mark.parametrize("missing_video", [True, False])
    def test_rejects_missing_input_files(
        self, tmp_path: Path, missing_video: bool
    ) -> None:
        missing = tmp_path / "missing.mp4"
        video = missing if missing_video else write_file(tmp_path / "v.mp4")
        audio = write_file(tmp_path / "a.m4a") if missing_video else missing

        with pytest.raises(FFmpegError, match="does not exist"):
            merge_video_audio(video, audio, selection=merge_selection())

    @pytest.mark.parametrize("directory_video", [True, False])
    def test_rejects_directory_inputs(
        self, tmp_path: Path, directory_video: bool
    ) -> None:
        directory = tmp_path / "folder"
        directory.mkdir()
        video = directory if directory_video else write_file(tmp_path / "v.mp4")
        audio = write_file(tmp_path / "a.m4a") if directory_video else directory

        with pytest.raises(FFmpegError, match="regular file"):
            merge_video_audio(video, audio, selection=merge_selection())

    @pytest.mark.parametrize("empty_video", [True, False])
    def test_rejects_empty_input_files(
        self, tmp_path: Path, empty_video: bool
    ) -> None:
        empty = write_file(tmp_path / "empty.mp4", b"")
        video = empty if empty_video else write_file(tmp_path / "v.mp4")
        audio = write_file(tmp_path / "a.m4a") if empty_video else empty

        with pytest.raises(FFmpegError, match="empty"):
            merge_video_audio(video, audio, selection=merge_selection())

    def test_rejects_unreadable_input(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        video = write_file(tmp_path / "video.mp4")
        audio = write_file(tmp_path / "audio.m4a")
        real_access = os.access

        def fake_access(
            path: object, mode: int, *args: Any, **kwargs: Any
        ) -> bool:
            if Path(path) == video and mode == os.R_OK:
                return False
            return real_access(path, mode, *args, **kwargs)

        monkeypatch.setattr(ffmpeg_module.os, "access", fake_access)

        with pytest.raises(PermissionDeniedError, match="not readable"):
            merge_video_audio(video, audio, selection=merge_selection())

    @pytest.mark.parametrize(
        "bad_video",
        [None, 123, [], b"video.mp4"],
    )
    def test_rejects_invalid_input_types(self, bad_video: object) -> None:
        with pytest.raises(TypeError, match="video_path"):
            merge_video_audio(
                bad_video,  # type: ignore[arg-type]
                "audio.m4a",
                selection=merge_selection(),
            )

    @pytest.mark.parametrize("timeout", [0, -1, float("inf"), float("nan")])
    def test_rejects_invalid_timeout_values(
        self, tmp_path: Path, timeout: float
    ) -> None:
        video = write_file(tmp_path / "video.mp4")
        audio = write_file(tmp_path / "audio.m4a")

        with pytest.raises(ValueError, match="positive and finite"):
            merge_video_audio(
                video,
                audio,
                selection=merge_selection(),
                timeout=timeout,
            )

    @pytest.mark.parametrize("timeout", [True, False, "10", []])
    def test_rejects_non_numeric_timeout_types(
        self, tmp_path: Path, timeout: object
    ) -> None:
        video = write_file(tmp_path / "video.mp4")
        audio = write_file(tmp_path / "audio.m4a")

        with pytest.raises(TypeError, match="timeout"):
            merge_video_audio(
                video,
                audio,
                selection=merge_selection(),
                timeout=timeout,  # type: ignore[arg-type]
            )

    @pytest.mark.parametrize("container", ["avi", "webm", "", "mp4 mkv"])
    def test_rejects_unsupported_containers(
        self, tmp_path: Path, container: str
    ) -> None:
        video = write_file(tmp_path / "video.mp4")
        audio = write_file(tmp_path / "audio.m4a")

        with pytest.raises(FFmpegError, match="Unsupported output container"):
            merge_video_audio(
                video,
                audio,
                selection=merge_selection(),
                container=container,
            )

    @pytest.mark.parametrize("container", [123, b"mp4", []])
    def test_rejects_non_string_containers(
        self, tmp_path: Path, container: object
    ) -> None:
        video = write_file(tmp_path / "video.mp4")
        audio = write_file(tmp_path / "audio.m4a")

        with pytest.raises(TypeError, match="container"):
            merge_video_audio(
                video,
                audio,
                selection=merge_selection(),
                container=container,  # type: ignore[arg-type]
            )

    @pytest.mark.parametrize("stem", [123, Path("stem"), []])
    def test_rejects_invalid_output_stem_types(
        self, tmp_path: Path, stem: object
    ) -> None:
        video = write_file(tmp_path / "video.mp4")
        audio = write_file(tmp_path / "audio.m4a")

        with pytest.raises(TypeError, match="output_stem"):
            merge_video_audio(
                video,
                audio,
                selection=merge_selection(),
                output_stem=stem,  # type: ignore[arg-type]
            )

    @pytest.mark.parametrize("output_dir", [123, b"out", []])
    def test_rejects_invalid_output_dir_types(
        self, tmp_path: Path, output_dir: object
    ) -> None:
        video = write_file(tmp_path / "video.mp4")
        audio = write_file(tmp_path / "audio.m4a")

        with pytest.raises(TypeError, match="output_dir"):
            merge_video_audio(
                video,
                audio,
                selection=merge_selection(),
                output_dir=output_dir,  # type: ignore[arg-type]
            )


class TestMergeExecution:
    def test_merges_mp4_compatible_selection_with_stream_copy(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
    ) -> None:
        video, audio, output_dir = merge_inputs
        fake = install_fake_ffmpeg(monkeypatch)

        result = merge_call(video, audio, output_dir)

        expected_path = output_dir.resolve() / "Example Video.mp4"
        assert result.path == expected_path
        assert result.container == "mp4"
        assert result.size_bytes == len(b"processed media bytes")
        assert result.operation == "merge"
        assert result.source_paths == (video, audio)
        assert expected_path.read_bytes() == b"processed media bytes"
        assert video.read_bytes() == b"video source bytes"
        assert audio.read_bytes() == b"audio source bytes"
        assert fake.find_calls == [None]
        assert len(fake.commands) == 1
        command = fake.commands[0]
        temp_path = Path(command[-1])
        assert command[:-1] == [
            str(fake.executable),
            *BASE_ARGUMENTS,
            "-protocol_whitelist",
            "file,crypto,data",
            "-i",
            str(video),
            "-protocol_whitelist",
            "file,crypto,data",
            "-i",
            str(audio),
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c",
            "copy",
        ]
        workspace = temp_path.parent
        root = workspace.parent
        assert root.parent == Path(tempfile.gettempdir()).resolve()
        assert root.name.startswith(".mediaforge-cli-")
        assert workspace.name.startswith(".mediaforge-cli-")
        assert temp_path.name.startswith(".mediaforge-cli-")
        assert temp_path.suffix == ".mp4"
        assert not temp_path.exists()
        assert len(fake.options) == 1
        options = fake.options[0]
        assert options["stdout"] is not None
        assert options["stderr"] is not None
        assert options["text"] is True
        assert options["encoding"] == "utf-8"
        assert options["errors"] == "replace"
        assert options["timeout"] is None
        assert options["check"] is False
        assert list(output_dir.iterdir()) == [expected_path]

    def test_forwards_custom_executable_and_timeout(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
    ) -> None:
        video, audio, output_dir = merge_inputs
        fake = install_fake_ffmpeg(monkeypatch)

        result = merge_call(
            video,
            audio,
            output_dir,
            ffmpeg_executable="custom-ffmpeg",
            timeout=2.5,
        )

        assert result.container == "mp4"
        assert fake.find_calls == ["custom-ffmpeg"]
        assert fake.options[0]["timeout"] == 2.5

    def test_selects_mkv_for_incompatible_selection(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
    ) -> None:
        video, audio, output_dir = merge_inputs
        fake = install_fake_ffmpeg(monkeypatch)
        selection = merge_selection(
            vcodec="vp9",
            acodec="opus",
            video_ext="webm",
            audio_ext="webm",
        )

        result = merge_video_audio(
            video,
            audio,
            selection=selection,
            output_dir=output_dir,
        )

        assert result.container == "mkv"
        assert result.path.name == "Example Video.mkv"
        assert Path(fake.commands[0][-1]).suffix == ".mkv"

    def test_explicit_container_overrides_selection_and_normalizes(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
    ) -> None:
        video, audio, output_dir = merge_inputs
        fake = install_fake_ffmpeg(monkeypatch)

        result = merge_call(
            video,
            audio,
            output_dir,
            container=" MKV ",
        )

        assert result.container == "mkv"
        assert result.path.name == "Example Video.mkv"
        assert Path(fake.commands[0][-1]).suffix == ".mkv"

    @pytest.mark.parametrize(
        ("video_name", "audio_name", "expected"),
        [
            ("Video.mp4", "Audio.m4a", "mp4"),
            ("Video.MOV", "Audio.MP3", "mp4"),
            ("Video.mp4", "Audio.aac", "mp4"),
            ("Video.m4v", "Audio.mp3", "mp4"),
            ("Video.mp4", "Audio.opus", "mkv"),
            ("Video.webm", "Audio.m4a", "mkv"),
            ("Video.mkv", "Audio.mkv", "mkv"),
        ],
    )
    def test_infers_container_from_extensions_without_selection(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        video_name: str,
        audio_name: str,
        expected: str,
    ) -> None:
        source_dir = tmp_path / "source"
        video = write_file(source_dir / video_name)
        audio = write_file(source_dir / audio_name)
        output_dir = tmp_path / "output"
        fake = install_fake_ffmpeg(monkeypatch)

        result = merge_video_audio(video, audio, output_dir=output_dir)

        assert result.container == expected
        assert result.path == (
            output_dir.resolve() / f"{video.stem}.{expected}"
        )
        assert result.path.name == f"Video.{expected}"
        assert Path(fake.commands[0][-1]).suffix == f".{expected}"

    @pytest.mark.parametrize(
        ("selection_id", "expected_stem"),
        [
            ("137", "Example Video"),
            ("999", "Example Video.f137"),
            (None, "Example Video.f137"),
        ],
    )
    def test_derives_default_stem_from_matching_format_token(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
        selection_id: str | None,
        expected_stem: str,
    ) -> None:
        video, audio, output_dir = merge_inputs
        install_fake_ffmpeg(monkeypatch)
        selection = (
            None
            if selection_id is None
            else merge_selection(video_id=selection_id)
        )

        result = merge_video_audio(
            video,
            audio,
            selection=selection,
            output_dir=output_dir,
        )

        assert result.path == output_dir.resolve() / f"{expected_stem}.mp4"

    def test_strips_sanitized_format_token_at_end_of_stem(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        source_dir = tmp_path / "source"
        video = write_file(source_dir / "Clip.fa_b.mp4")
        audio = write_file(source_dir / "Clip.f140.m4a")
        output_dir = tmp_path / "output"
        install_fake_ffmpeg(monkeypatch)
        selection = merge_selection(video_id="a/b")

        result = merge_video_audio(
            video,
            audio,
            selection=selection,
            output_dir=output_dir,
        )

        assert result.path.name == "Clip.mp4"

    @pytest.mark.parametrize(
        ("raw_stem", "expected_stem"),
        [
            ("bad:name?", "bad_name_"),
            ("CON", "_CON"),
            ("   ", "media"),
            (" . . ", "media"),
        ],
    )
    def test_sanitizes_explicit_output_stem(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
        raw_stem: str,
        expected_stem: str,
    ) -> None:
        video, audio, output_dir = merge_inputs
        install_fake_ffmpeg(monkeypatch)

        result = merge_call(
            video,
            audio,
            output_dir,
            output_stem=raw_stem,
        )

        assert result.path.name == f"{expected_stem}.mp4"

    def test_output_stem_respects_filename_byte_limit(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
    ) -> None:
        video, audio, output_dir = merge_inputs
        install_fake_ffmpeg(monkeypatch)

        result = merge_call(
            video,
            audio,
            output_dir,
            output_stem="\u00e9" * 150,
        )

        assert len(result.path.name.encode("utf-8")) <= 200
        assert result.path.name.endswith(".mp4")
        assert result.path.name.startswith("\u00e9")

    def test_defaults_to_video_directory(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        source_dir = tmp_path / "media"
        video = write_file(source_dir / "Title.f137.mp4")
        audio = write_file(source_dir / "Title.f140.m4a")
        install_fake_ffmpeg(monkeypatch)

        result = merge_video_audio(
            video,
            audio,
            selection=merge_selection(),
        )

        assert result.path == source_dir.resolve() / "Title.mp4"

    def test_default_directory_collision_avoids_overwriting_source(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        source_dir = tmp_path / "media"
        video = write_file(source_dir / "Clip.mp4", b"source video")
        audio = write_file(source_dir / "Clip.m4a", b"source audio")
        install_fake_ffmpeg(monkeypatch)

        result = merge_video_audio(
            video,
            audio,
            selection=None,
            output_stem=None,
        )

        assert result.path == source_dir.resolve() / "Clip (1).mp4"
        assert video.read_bytes() == b"source video"
        assert audio.read_bytes() == b"source audio"

    def test_numbered_collision_uses_next_available_name(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
    ) -> None:
        video, audio, output_dir = merge_inputs
        output_dir.mkdir()
        original = output_dir / "Example Video.mp4"
        first = output_dir / "Example Video (1).mp4"
        original.write_bytes(b"existing original")
        first.write_bytes(b"existing first")
        install_fake_ffmpeg(monkeypatch)

        result = merge_call(video, audio, output_dir)

        assert result.path == output_dir.resolve() / "Example Video (2).mp4"
        assert original.read_bytes() == b"existing original"
        assert first.read_bytes() == b"existing first"

    def test_case_insensitive_existing_name_is_occupied(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
    ) -> None:
        video, audio, output_dir = merge_inputs
        output_dir.mkdir()
        existing = output_dir / "example video.MP4"
        existing.write_bytes(b"existing")
        install_fake_ffmpeg(monkeypatch)

        result = merge_call(video, audio, output_dir)

        assert result.path.name == "Example Video (1).mp4"
        assert existing.read_bytes() == b"existing"

    def test_unicode_equivalent_name_is_occupied(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
    ) -> None:
        video, audio, output_dir = merge_inputs
        output_dir.mkdir()
        nfd_name = unicodedata.normalize("NFD", "Caf\u00e9")
        existing = output_dir / f"{nfd_name}.mp4"
        existing.write_bytes(b"existing")
        install_fake_ffmpeg(monkeypatch)

        result = merge_call(
            video,
            audio,
            output_dir,
            output_stem="Caf\u00e9",
        )

        assert result.path.name == "Caf\u00e9 (1).mp4"

    @pytest.mark.parametrize("sidecar", [".part", ".ytdl"])
    def test_partial_sidecar_counts_as_occupied(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
        sidecar: str,
    ) -> None:
        video, audio, output_dir = merge_inputs
        output_dir.mkdir()
        sidecar_path = output_dir / f"Example Video.mp4{sidecar}"
        sidecar_path.write_bytes(b"partial")
        install_fake_ffmpeg(monkeypatch)

        result = merge_call(video, audio, output_dir)

        assert result.path.name == "Example Video (1).mp4"
        assert sidecar_path.read_bytes() == b"partial"

    def test_other_container_name_does_not_block_output(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
    ) -> None:
        video, audio, output_dir = merge_inputs
        output_dir.mkdir()
        other = output_dir / "Example Video.mkv"
        other.write_bytes(b"other container")
        install_fake_ffmpeg(monkeypatch)

        result = merge_call(video, audio, output_dir)

        assert result.path == output_dir.resolve() / "Example Video.mp4"
        assert other.read_bytes() == b"other container"

    def test_broken_symlink_counts_as_occupied(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
    ) -> None:
        video, audio, output_dir = merge_inputs
        output_dir.mkdir()
        existing = output_dir / "Example Video.mp4"
        try:
            existing.symlink_to(output_dir / "missing-target")
        except (OSError, NotImplementedError):
            pytest.skip("Symbolic links are not supported")
        install_fake_ffmpeg(monkeypatch)

        result = merge_call(video, audio, output_dir)

        assert result.path.name == "Example Video (1).mp4"
        assert existing.is_symlink()
        assert not existing.exists()

    def test_filename_attempt_exhaustion_cleans_temp(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
    ) -> None:
        video, audio, output_dir = merge_inputs
        output_dir.mkdir()
        existing = [
            output_dir / "Example Video.mp4",
            output_dir / "Example Video (1).mp4",
            output_dir / "Example Video (2).mp4",
        ]
        for index, path in enumerate(existing):
            path.write_bytes(f"existing {index}".encode())
        monkeypatch.setattr(ffmpeg_module, "_MAX_FILENAME_ATTEMPTS", 2)
        fake = install_fake_ffmpeg(monkeypatch)

        with pytest.raises(FilenameError, match="unique output filename"):
            merge_call(video, audio, output_dir)

        assert len(fake.commands) == 1
        assert sorted(path.name for path in output_dir.iterdir()) == sorted(
            path.name for path in existing
        )
        for index, path in enumerate(existing):
            assert path.read_bytes() == f"existing {index}".encode()
        assert not list(output_dir.glob(".mediaforge-cli-*"))


class TestFFmpegExecutionErrors:
    def test_nonzero_exit_raises_execution_error_with_context(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
    ) -> None:
        video, audio, output_dir = merge_inputs
        raw_stderr = "\x1b[31mConversion failed badly\x1b[0m"
        fake = install_fake_ffmpeg(
            monkeypatch,
            runner=completed_runner(
                returncode=2,
                stderr=raw_stderr,
                content=b"partial output",
            ),
        )

        with pytest.raises(FFmpegExecutionError) as excinfo:
            merge_call(video, audio, output_dir)

        error = excinfo.value
        assert error.returncode == 2
        assert error.command == tuple(fake.commands[0])
        assert error.stderr == raw_stderr
        assert "exit code 2" in str(error)
        assert "Conversion failed badly" in str(error)
        assert "\x1b" not in str(error)
        assert list(output_dir.iterdir()) == []
        assert video.read_bytes() == b"video source bytes"
        assert audio.read_bytes() == b"audio source bytes"

    def test_nonzero_exit_uses_stdout_when_stderr_is_empty(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
    ) -> None:
        video, audio, output_dir = merge_inputs
        install_fake_ffmpeg(
            monkeypatch,
            runner=completed_runner(
                returncode=1,
                stdout="\x1b[33mstdout diagnostic\x1b[0m",
                content=b"partial",
            ),
        )

        with pytest.raises(FFmpegExecutionError) as excinfo:
            merge_call(video, audio, output_dir)

        error = excinfo.value
        assert error.stderr is None
        assert "stdout diagnostic" in str(error)
        assert "\x1b" not in str(error)
        assert list(output_dir.iterdir()) == []

    @pytest.mark.parametrize(
        "diagnostic",
        [
            "No space left on device",
            "Disk quota exceeded",
            "Not enough disk space",
            "disk full",
            "No space available",
        ],
    )
    def test_classifies_disk_space_failures(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
        diagnostic: str,
    ) -> None:
        video, audio, output_dir = merge_inputs
        install_fake_ffmpeg(
            monkeypatch,
            runner=completed_runner(
                returncode=1,
                stderr=f"prefix {diagnostic} suffix",
                content=b"partial",
            ),
        )

        with pytest.raises(DiskSpaceError) as excinfo:
            merge_call(video, audio, output_dir)

        error = excinfo.value
        assert isinstance(error.__cause__, FFmpegExecutionError)
        assert error.__cause__.returncode == 1
        assert diagnostic.lower() in str(error).lower()
        assert list(output_dir.iterdir()) == []

    def test_classifies_disk_space_failure_with_embedded_ansi(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
    ) -> None:
        video, audio, output_dir = merge_inputs
        install_fake_ffmpeg(
            monkeypatch,
            runner=completed_runner(
                returncode=1,
                stderr="\x1b[31mNo space\x1b[0m left on device",
                content=b"partial",
            ),
        )

        with pytest.raises(DiskSpaceError, match="disk space"):
            merge_call(video, audio, output_dir)

        assert list(output_dir.iterdir()) == []

    @pytest.mark.parametrize(
        "diagnostic",
        [
            "Permission denied",
            "Operation not permitted",
            "Read-only file system",
            "Access is denied",
        ],
    )
    def test_classifies_permission_failures(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
        diagnostic: str,
    ) -> None:
        video, audio, output_dir = merge_inputs
        install_fake_ffmpeg(
            monkeypatch,
            runner=completed_runner(
                returncode=1,
                stderr=f"prefix {diagnostic} suffix",
                content=b"partial",
            ),
        )

        with pytest.raises(PermissionDeniedError) as excinfo:
            merge_call(video, audio, output_dir)

        error = excinfo.value
        assert isinstance(error.__cause__, FFmpegExecutionError)
        assert error.__cause__.returncode == 1
        assert diagnostic.lower() in str(error).lower()
        assert list(output_dir.iterdir()) == []

    def test_timeout_raises_execution_error_and_cleans_temp(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
    ) -> None:
        video, audio, output_dir = merge_inputs
        observed_timeouts: list[float | None] = []

        def runner(
            fake: FakeFFmpeg, command: list[str], kwargs: dict[str, Any]
        ) -> Any:
            observed_timeouts.append(kwargs["timeout"])
            raise subprocess.TimeoutExpired(
                command,
                1.5,
                output="partial stdout",
                stderr="\x1b[31mtimed out hard\x1b[0m",
            )

        fake = install_fake_ffmpeg(monkeypatch, runner=runner)

        with pytest.raises(FFmpegExecutionError) as excinfo:
            merge_call(video, audio, output_dir, timeout=1.5)

        error = excinfo.value
        assert error.returncode is None
        assert error.command == tuple(fake.commands[0])
        assert error.stderr == "\x1b[31mtimed out hard\x1b[0m"
        assert "timed out after 1.5 seconds" in str(error)
        assert "timed out hard" in str(error)
        assert "\x1b" not in str(error)
        assert observed_timeouts == [1.5]
        assert list(output_dir.iterdir()) == []

    def test_timeout_uses_stdout_bytes_when_stderr_missing(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
    ) -> None:
        video, audio, output_dir = merge_inputs

        def runner(
            fake: FakeFFmpeg, command: list[str], kwargs: dict[str, Any]
        ) -> Any:
            raise subprocess.TimeoutExpired(
                command,
                0.5,
                output=b"byte timeout detail",
            )

        install_fake_ffmpeg(monkeypatch, runner=runner)

        with pytest.raises(FFmpegExecutionError) as excinfo:
            merge_call(video, audio, output_dir, timeout=0.5)

        error = excinfo.value
        assert error.returncode is None
        assert error.stderr is None
        assert "byte timeout detail" in str(error)
        assert list(output_dir.iterdir()) == []

    def test_launch_file_not_found_maps_to_not_found(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
    ) -> None:
        video, audio, output_dir = merge_inputs

        def runner(
            fake: FakeFFmpeg, command: list[str], kwargs: dict[str, Any]
        ) -> Any:
            raise FileNotFoundError(
                errno.ENOENT, "No such file or directory", "ffmpeg"
            )

        install_fake_ffmpeg(monkeypatch, runner=runner)

        with pytest.raises(
            FFmpegNotFoundError, match="could not be started"
        ) as excinfo:
            merge_call(video, audio, output_dir)

        assert isinstance(excinfo.value.__cause__, FileNotFoundError)
        assert list(output_dir.iterdir()) == []

    def test_launch_permission_error_maps_to_permission_denied(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
    ) -> None:
        video, audio, output_dir = merge_inputs

        def runner(
            fake: FakeFFmpeg, command: list[str], kwargs: dict[str, Any]
        ) -> Any:
            raise PermissionError(errno.EACCES, "Permission denied", "ffmpeg")

        install_fake_ffmpeg(monkeypatch, runner=runner)

        with pytest.raises(PermissionDeniedError) as excinfo:
            merge_call(video, audio, output_dir)

        assert isinstance(excinfo.value.__cause__, PermissionError)
        assert "Unable to execute FFmpeg" in str(excinfo.value)
        assert list(output_dir.iterdir()) == []

    @pytest.mark.parametrize(
        ("os_error", "expected_type"),
        [
            (
                OSError(errno.ENOSPC, "No space left on device"),
                DiskSpaceError,
            ),
            (OSError(errno.EACCES, "Permission denied"), PermissionDeniedError),
            (OSError(errno.EINVAL, "Exec format error"), FFmpegExecutionError),
        ],
    )
    def test_launch_os_errors_are_classified(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
        os_error: OSError,
        expected_type: type[Exception],
    ) -> None:
        video, audio, output_dir = merge_inputs

        def runner(
            fake: FakeFFmpeg, command: list[str], kwargs: dict[str, Any]
        ) -> Any:
            raise os_error

        fake = install_fake_ffmpeg(monkeypatch, runner=runner)

        with pytest.raises(expected_type) as excinfo:
            merge_call(video, audio, output_dir)

        error = excinfo.value
        assert isinstance(error.__cause__, OSError)
        assert "Unable to execute FFmpeg" in str(error)
        if expected_type is FFmpegExecutionError:
            assert error.command == tuple(fake.commands[0])
        assert list(output_dir.iterdir()) == []

    def test_keyboard_interrupt_cleans_temp(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
    ) -> None:
        video, audio, output_dir = merge_inputs

        def runner(
            fake: FakeFFmpeg, command: list[str], kwargs: dict[str, Any]
        ) -> Any:
            Path(command[-1]).write_bytes(b"partial")
            raise KeyboardInterrupt()

        install_fake_ffmpeg(monkeypatch, runner=runner)

        with pytest.raises(KeyboardInterrupt):
            merge_call(video, audio, output_dir)

        assert output_dir.exists()
        assert list(output_dir.iterdir()) == []
        assert video.read_bytes() == b"video source bytes"

    def test_zero_byte_output_is_rejected(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
    ) -> None:
        video, audio, output_dir = merge_inputs
        install_fake_ffmpeg(
            monkeypatch,
            runner=completed_runner(returncode=0),
        )

        with pytest.raises(FFmpegError, match="non-empty"):
            merge_call(video, audio, output_dir)

        assert list(output_dir.iterdir()) == []

    def test_missing_output_file_is_rejected(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
    ) -> None:
        video, audio, output_dir = merge_inputs

        def runner(
            fake: FakeFFmpeg, command: list[str], kwargs: dict[str, Any]
        ) -> Any:
            Path(command[-1]).unlink()
            return subprocess.CompletedProcess(
                command, 0, stdout="", stderr=""
            )

        install_fake_ffmpeg(monkeypatch, runner=runner)

        with pytest.raises(FFmpegError, match="regular output file"):
            merge_call(video, audio, output_dir)

        assert list(output_dir.iterdir()) == []

    def test_symlink_output_is_rejected_and_external_target_preserved(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
        tmp_path: Path,
    ) -> None:
        video, audio, output_dir = merge_inputs
        outside = write_file(tmp_path / "outside.bin", b"outside content")

        def runner(
            fake: FakeFFmpeg, command: list[str], kwargs: dict[str, Any]
        ) -> Any:
            temp_path = Path(command[-1])
            temp_path.unlink()
            try:
                temp_path.symlink_to(outside)
            except (OSError, NotImplementedError):
                pytest.skip("Symbolic links are not supported")
            return subprocess.CompletedProcess(
                command, 0, stdout="", stderr=""
            )

        install_fake_ffmpeg(monkeypatch, runner=runner)

        with pytest.raises(FFmpegError, match="symbolic link"):
            merge_call(video, audio, output_dir)

        assert outside.read_bytes() == b"outside content"
        assert list(output_dir.iterdir()) == []


class TestPublishAndFilesystemErrors:
    @pytest.mark.parametrize(
        ("error", "expected_type"),
        [
            (
                OSError(errno.ENOSPC, "No space left on device"),
                DiskSpaceError,
            ),
            (PermissionError(errno.EACCES, "Permission denied"), PermissionDeniedError),
            (OSError(errno.EINVAL, "invalid temp"), FFmpegError),
        ],
    )
    def test_temp_creation_failures_are_classified(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
        error: OSError,
        expected_type: type[Exception],
    ) -> None:
        video, audio, output_dir = merge_inputs
        fake = install_fake_ffmpeg(monkeypatch)

        def fail_mkstemp(*args: Any, **kwargs: Any) -> Any:
            raise error

        monkeypatch.setattr(ffmpeg_module.tempfile, "mkstemp", fail_mkstemp)

        with pytest.raises(expected_type, match="Unable to create temporary"):
            merge_call(video, audio, output_dir)

        assert fake.commands == []
        assert list(output_dir.iterdir()) == []

    def test_output_path_that_is_a_file_is_rejected(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
    ) -> None:
        video, audio, output_dir = merge_inputs
        write_file(output_dir, b"not a directory")
        fake = install_fake_ffmpeg(monkeypatch)

        with pytest.raises(FFmpegError, match="not a directory"):
            merge_call(video, audio, output_dir)

        assert fake.commands == []

    @pytest.mark.parametrize(
        ("error", "expected_type"),
        [
            (PermissionError(errno.EACCES, "Permission denied"), PermissionDeniedError),
            (OSError(errno.ENOSPC, "No space left on device"), DiskSpaceError),
        ],
    )
    def test_output_directory_creation_failures_are_classified(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
        error: OSError,
        expected_type: type[Exception],
    ) -> None:
        video, audio, output_dir = merge_inputs
        fake = install_fake_ffmpeg(monkeypatch)

        def fail_mkdir(
            self: Path, *args: Any, **kwargs: Any
        ) -> None:
            if self == output_dir.resolve():
                raise error
            raise AssertionError(f"Unexpected mkdir: {self}")

        monkeypatch.setattr(ffmpeg_module.Path, "mkdir", fail_mkdir)

        with pytest.raises(expected_type, match="Unable to prepare output"):
            merge_call(video, audio, output_dir)

        assert fake.commands == []
        assert not output_dir.exists()

    def test_unwritable_output_directory_is_rejected(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
    ) -> None:
        video, audio, output_dir = merge_inputs
        output_dir.mkdir()
        fake = install_fake_ffmpeg(monkeypatch)
        real_access = os.access

        def fake_access(
            path: object, mode: int, *args: Any, **kwargs: Any
        ) -> bool:
            if (
                Path(path) == output_dir.resolve()
                and mode & os.W_OK
            ):
                return False
            return real_access(path, mode, *args, **kwargs)

        monkeypatch.setattr(ffmpeg_module.os, "access", fake_access)

        with pytest.raises(PermissionDeniedError, match="not writable"):
            merge_call(video, audio, output_dir)

        assert fake.commands == []
        assert list(output_dir.iterdir()) == []

    @pytest.mark.parametrize(
        ("error", "expected_type"),
        [
            (
                OSError(errno.ENOSPC, "No space left on device"),
                DiskSpaceError,
            ),
            (PermissionError(errno.EACCES, "Permission denied"), PermissionDeniedError),
            (OSError(errno.EIO, "I/O error"), FFmpegError),
        ],
    )
    def test_publish_replace_failure_cleans_placeholder_and_temp(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
        error: OSError,
        expected_type: type[Exception],
    ) -> None:
        video, audio, output_dir = merge_inputs
        output_dir.mkdir()
        install_fake_ffmpeg(monkeypatch)

        def fail_replace(source: object, destination: object) -> None:
            raise error

        monkeypatch.setattr(ffmpeg_module.os, "replace", fail_replace)

        with pytest.raises(expected_type, match="Unable to finalize"):
            merge_call(video, audio, output_dir)

        assert list(output_dir.iterdir()) == []
        assert video.read_bytes() == b"video source bytes"
        assert audio.read_bytes() == b"audio source bytes"

    def test_directory_inspection_permission_error_is_classified(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
    ) -> None:
        video, audio, output_dir = merge_inputs
        output_dir.mkdir()
        install_fake_ffmpeg(monkeypatch)
        real_iterdir = Path.iterdir

        def deny_iterdir(self: Path) -> Any:
            if self == output_dir.resolve():
                raise PermissionError(
                    errno.EACCES, "Permission denied", str(self)
                )
            return real_iterdir(self)

        monkeypatch.setattr(ffmpeg_module.Path, "iterdir", deny_iterdir)

        with pytest.raises(
            PermissionDeniedError, match="Unable to inspect output directory"
        ):
            merge_call(video, audio, output_dir)

        assert os.listdir(output_dir) == []


class TestRemuxMedia:
    def test_remuxes_to_requested_container_with_stream_copy(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        source = write_file(
            tmp_path / "source" / "Original Movie.mkv",
            b"matroska source",
        )
        output_dir = tmp_path / "output"
        fake = install_fake_ffmpeg(
            monkeypatch, content=b"remuxed media bytes"
        )

        result = remux_media(
            source,
            container="MP4",
            output_dir=output_dir,
        )

        expected_path = output_dir.resolve() / "Original Movie.mp4"
        assert result.path == expected_path
        assert result.container == "mp4"
        assert result.size_bytes == len(b"remuxed media bytes")
        assert result.operation == "remux"
        assert result.source_paths == (source,)
        assert expected_path.read_bytes() == b"remuxed media bytes"
        assert source.read_bytes() == b"matroska source"
        assert fake.find_calls == [None]
        command = fake.commands[0]
        temp_path = Path(command[-1])
        assert command[:-1] == [
            str(fake.executable),
            *BASE_ARGUMENTS,
            "-protocol_whitelist",
            "file,crypto,data",
            "-i",
            str(source),
            "-map",
            "0",
            "-c",
            "copy",
        ]
        workspace = temp_path.parent
        root = workspace.parent
        assert root.parent == Path(tempfile.gettempdir()).resolve()
        assert root.name.startswith(".mediaforge-cli-")
        assert workspace.name.startswith(".mediaforge-cli-")
        assert temp_path.name.startswith(".mediaforge-cli-")
        assert temp_path.suffix == ".mp4"
        assert not temp_path.exists()
        assert fake.options[0]["timeout"] is None
        assert fake.options[0]["stdout"] is not None
        assert fake.options[0]["stderr"] is not None
        assert fake.options[0]["text"] is True
        assert fake.options[0]["encoding"] == "utf-8"
        assert fake.options[0]["errors"] == "replace"
        assert fake.options[0]["check"] is False
        assert list(output_dir.iterdir()) == [expected_path]

    def test_forwards_custom_executable_and_timeout(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        source = write_file(tmp_path / "source" / "Movie.mp4")
        output_dir = tmp_path / "output"
        fake = install_fake_ffmpeg(monkeypatch)

        result = remux_media(
            source,
            container="mkv",
            output_dir=output_dir,
            ffmpeg_executable="/custom/ffmpeg",
            timeout=4.5,
        )

        assert result.container == "mkv"
        assert fake.find_calls == ["/custom/ffmpeg"]
        assert fake.options[0]["timeout"] == 4.5

    def test_same_container_uses_default_directory_and_avoids_overwrite(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        source = write_file(tmp_path / "Clip.mp4", b"source mp4")
        fake = install_fake_ffmpeg(monkeypatch)

        result = remux_media(source, container="mp4")

        assert result.path == tmp_path.resolve() / "Clip (1).mp4"
        assert result.operation == "remux"
        assert result.container == "mp4"
        assert source.read_bytes() == b"source mp4"
        temp_path = Path(fake.commands[0][-1])
        assert temp_path.parent.parent.parent == (
            Path(tempfile.gettempdir()).resolve()
        )
        assert not temp_path.is_relative_to(tmp_path.resolve())
        assert temp_path.name.startswith(".mediaforge-cli-")

    def test_sanitizes_explicit_output_stem(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        source = write_file(tmp_path / "source" / "Original.mkv")
        output_dir = tmp_path / "output"
        install_fake_ffmpeg(monkeypatch)

        result = remux_media(
            source,
            container="mp4",
            output_dir=output_dir,
            output_stem="bad:name?",
        )

        assert result.path.name == "bad_name_.mp4"

    @pytest.mark.parametrize("container", ["avi", "webm", "", "mp4 mkv"])
    def test_rejects_unsupported_containers(
        self, tmp_path: Path, container: str
    ) -> None:
        source = write_file(tmp_path / "source.mp4")

        with pytest.raises(FFmpegError, match="Unsupported output container"):
            remux_media(source, container=container)

    @pytest.mark.parametrize("container", [None, 123, b"mp4", []])
    def test_rejects_invalid_container_types(
        self, tmp_path: Path, container: object
    ) -> None:
        source = write_file(tmp_path / "source.mp4")

        with pytest.raises(TypeError, match="container"):
            remux_media(
                source,
                container=container,  # type: ignore[arg-type]
            )

    def test_rejects_missing_or_empty_source(self, tmp_path: Path) -> None:
        with pytest.raises(FFmpegError, match="does not exist"):
            remux_media(tmp_path / "missing.mp4", container="mp4")

        empty = write_file(tmp_path / "empty.mp4", b"")
        with pytest.raises(FFmpegError, match="empty"):
            remux_media(empty, container="mp4")

        directory = tmp_path / "folder"
        directory.mkdir()
        with pytest.raises(FFmpegError, match="regular file"):
            remux_media(directory, container="mp4")

    @pytest.mark.parametrize(
        ("kwargs", "expected_type"),
        [
            ({"output_stem": 123}, TypeError),
            ({"output_dir": 123}, TypeError),
            ({"timeout": True}, TypeError),
            ({"timeout": 0}, ValueError),
            ({"timeout": float("nan")}, ValueError),
        ],
    )
    def test_rejects_invalid_options(
        self,
        tmp_path: Path,
        kwargs: dict[str, Any],
        expected_type: type[Exception],
    ) -> None:
        source = write_file(tmp_path / "source.mp4")

        with pytest.raises(expected_type):
            remux_media(source, container="mp4", **kwargs)

    def test_remux_failure_preserves_source_and_cleans_temp(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        source = write_file(tmp_path / "source" / "Original.mkv")
        output_dir = tmp_path / "output"
        install_fake_ffmpeg(
            monkeypatch,
            runner=completed_runner(
                returncode=1,
                stderr="remux failed",
                content=b"partial",
            ),
        )

        with pytest.raises(FFmpegExecutionError, match="remux failed"):
            remux_media(source, container="mp4", output_dir=output_dir)

        assert source.read_bytes() == b"source media bytes"
        assert list(output_dir.iterdir()) == []


class TestProcessedMedia:
    def test_is_frozen_slots_dataclass(self) -> None:
        root = Path.cwd()
        processed = ProcessedMedia(
            path=root / "out.mp4",
            container="mp4",
            size_bytes=12,
            operation="merge",
            source_paths=(root / "video.mp4",),
        )

        assert processed.path == root / "out.mp4"
        assert not hasattr(processed, "__dict__")
        with pytest.raises(FrozenInstanceError):
            processed.size_bytes = 13  # type: ignore[misc]


def single_download_result(
    directory: Path,
    filename: str,
    *,
    selection: FormatSelection | None = None,
    content: bytes = b"downloaded bytes",
) -> tuple[DownloadResult, Path]:
    directory.mkdir(parents=True, exist_ok=True)
    source = write_file(directory / filename, content)
    if selection is None:
        extension = Path(filename).suffix.lstrip(".") or "mp4"
        selection = muxed_selection(ext=extension)
    fmt = selection.formats[0]
    result = make_result(
        selection=selection,
        files=(downloaded_file(fmt, source),),
        output_dir=directory,
    )
    return result, source


def merge_download_result(
    directory: Path,
    *,
    stem: str = "Episode",
) -> tuple[DownloadResult, Path, Path]:
    directory.mkdir(parents=True, exist_ok=True)
    video = write_file(
        directory / f"{stem}.f137.mp4",
        b"video bytes",
    )
    audio = write_file(
        directory / f"{stem}.f140.m4a",
        b"audio bytes",
    )
    selection = merge_selection()
    video_format_value = selection.video
    audio_format_value = selection.audio
    assert video_format_value is not None
    assert audio_format_value is not None
    result = make_result(
        selection=selection,
        files=(
            downloaded_file(video_format_value, video),
            downloaded_file(audio_format_value, audio),
        ),
        output_dir=directory,
    )
    return result, video, audio


def forbid_ffmpeg(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("FFmpeg must not be invoked")

    monkeypatch.setattr(ffmpeg_module, "find_ffmpeg", fail)
    monkeypatch.setattr(ffmpeg_module.subprocess, "run", fail)


class TestProcessDownload:
    def test_single_file_without_container_is_noop_without_ffmpeg(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        result, source = single_download_result(
            tmp_path / "downloads", "Downloaded.mp4"
        )
        forbid_ffmpeg(monkeypatch)

        processed = process_download(result, remove_sources=True)

        assert processed == ProcessedMedia(
            path=source,
            container="mp4",
            size_bytes=len(b"downloaded bytes"),
            operation="none",
            source_paths=(source,),
        )
        assert source.read_bytes() == b"downloaded bytes"

    @pytest.mark.parametrize(
        ("filename", "container", "expected_container"),
        [
            ("Downloaded.MP4", "mp4", "mp4"),
            ("Downloaded.MP4", " MP4 ", "mp4"),
            ("Downloaded.mp4", ".mp4", "mp4"),
            ("Downloaded.m4a", None, "m4a"),
            ("Downloaded", None, None),
        ],
    )
    def test_matching_single_container_is_noop(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        filename: str,
        container: str | None,
        expected_container: str | None,
    ) -> None:
        selection = (
            audio_selection(ext="m4a")
            if filename.endswith(".m4a")
            else muxed_selection()
        )
        result, source = single_download_result(
            tmp_path / "downloads",
            filename,
            selection=selection,
        )
        forbid_ffmpeg(monkeypatch)

        processed = process_download(
            result,
            container=container,
            remove_sources=True,
        )

        assert processed.path == source
        assert processed.container == expected_container
        assert processed.operation == "none"
        assert processed.source_paths == (source,)
        assert processed.size_bytes == len(b"downloaded bytes")
        assert source.exists()

    @pytest.mark.parametrize("remove_sources", [False, True])
    def test_explicit_different_container_remuxes_single_file(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        remove_sources: bool,
    ) -> None:
        downloads = tmp_path / "downloads"
        result, source = single_download_result(downloads, "Movie.mp4")
        output_dir = tmp_path / "processed"
        fake = install_fake_ffmpeg(
            monkeypatch, content=b"remuxed bytes"
        )

        processed = process_download(
            result,
            container="MKV",
            output_dir=output_dir,
            remove_sources=remove_sources,
        )

        expected_path = output_dir.resolve() / "Movie.mkv"
        assert processed.path == expected_path
        assert processed.container == "mkv"
        assert processed.size_bytes == len(b"remuxed bytes")
        assert processed.operation == "remux"
        assert processed.source_paths == (source,)
        assert expected_path.read_bytes() == b"remuxed bytes"
        assert source.exists() is (not remove_sources)
        assert fake.find_calls == [None]
        command = fake.commands[0]
        assert command[:-1] == [
            str(fake.executable),
            *BASE_ARGUMENTS,
            "-protocol_whitelist",
            "file,crypto,data",
            "-i",
            str(source),
            "-map",
            "0",
            "-c",
            "copy",
        ]
        assert list(output_dir.iterdir()) == [expected_path]

    def test_remux_failure_with_remove_sources_preserves_source(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        result, source = single_download_result(
            tmp_path / "downloads", "Movie.mp4", content=b"original"
        )
        output_dir = tmp_path / "processed"
        install_fake_ffmpeg(
            monkeypatch,
            runner=completed_runner(
                returncode=1,
                stderr="remux failed",
                content=b"partial",
            ),
        )

        with pytest.raises(FFmpegExecutionError, match="remux failed"):
            process_download(
                result,
                container="mkv",
                output_dir=output_dir,
                remove_sources=True,
            )

        assert source.read_bytes() == b"original"
        assert list(output_dir.iterdir()) == []

    def test_merge_uses_result_output_dir_and_preserves_sources(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        downloads = tmp_path / "downloads"
        result, video, audio = merge_download_result(downloads)
        fake = install_fake_ffmpeg(monkeypatch, content=b"merged bytes")

        processed = process_download(result)

        expected_path = downloads.resolve() / "Episode.mp4"
        assert processed.path == expected_path
        assert processed.container == "mp4"
        assert processed.size_bytes == len(b"merged bytes")
        assert processed.operation == "merge"
        assert processed.source_paths == (video, audio)
        assert expected_path.read_bytes() == b"merged bytes"
        assert video.read_bytes() == b"video bytes"
        assert audio.read_bytes() == b"audio bytes"
        command = fake.commands[0]
        assert command[:-1] == [
            str(fake.executable),
            *BASE_ARGUMENTS,
            "-protocol_whitelist",
            "file,crypto,data",
            "-i",
            str(video),
            "-protocol_whitelist",
            "file,crypto,data",
            "-i",
            str(audio),
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c",
            "copy",
        ]
        assert sorted(path.name for path in downloads.iterdir()) == [
            "Episode.f137.mp4",
            "Episode.f140.m4a",
            "Episode.mp4",
        ]

    def test_merge_with_remove_sources_removes_both_after_success(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        downloads = tmp_path / "downloads"
        result, video, audio = merge_download_result(downloads)
        install_fake_ffmpeg(monkeypatch, content=b"merged bytes")

        processed = process_download(result, remove_sources=True)

        assert processed.path == downloads.resolve() / "Episode.mp4"
        assert processed.operation == "merge"
        assert not video.exists()
        assert not audio.exists()
        assert processed.path.read_bytes() == b"merged bytes"
        assert [path.name for path in downloads.iterdir()] == ["Episode.mp4"]
        assert processed.source_paths == (video, audio)

    def test_merge_failure_with_remove_sources_preserves_sources(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        downloads = tmp_path / "downloads"
        result, video, audio = merge_download_result(downloads)
        install_fake_ffmpeg(
            monkeypatch,
            runner=completed_runner(
                returncode=1,
                stderr="merge failed",
                content=b"partial",
            ),
        )

        with pytest.raises(FFmpegExecutionError, match="merge failed"):
            process_download(result, remove_sources=True)

        assert video.read_bytes() == b"video bytes"
        assert audio.read_bytes() == b"audio bytes"
        assert sorted(path.name for path in downloads.iterdir()) == [
            "Episode.f137.mp4",
            "Episode.f140.m4a",
        ]

    def test_merge_honors_container_directory_and_stem_overrides(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        downloads = tmp_path / "downloads"
        result, video, audio = merge_download_result(downloads)
        output_dir = tmp_path / "exports"
        install_fake_ffmpeg(monkeypatch)

        processed = process_download(
            result,
            container="mkv",
            output_dir=output_dir,
            output_stem="Custom:Name",
        )

        assert processed.path == output_dir.resolve() / "Custom_Name.mkv"
        assert processed.container == "mkv"
        assert processed.operation == "merge"
        assert video.exists()
        assert audio.exists()

    @pytest.mark.parametrize("value", [None, "result", object()])
    def test_rejects_invalid_result_types(
        self, tmp_path: Path, value: object
    ) -> None:
        with pytest.raises(TypeError, match="DownloadResult"):
            process_download(value)  # type: ignore[arg-type]

    @pytest.mark.parametrize("value", [1, 0, "true", None])
    def test_rejects_non_boolean_remove_sources(
        self,
        tmp_path: Path,
        value: object,
    ) -> None:
        result, source = single_download_result(
            tmp_path / "downloads", "Downloaded.mp4"
        )

        with pytest.raises(TypeError, match="remove_sources"):
            process_download(
                result,
                remove_sources=value,  # type: ignore[arg-type]
            )

    @pytest.mark.parametrize(
        ("kwargs", "expected_type"),
        [
            ({"output_stem": 123}, TypeError),
            ({"timeout": True}, TypeError),
            ({"timeout": "5"}, TypeError),
            ({"output_dir": 123}, TypeError),
            ({"container": 123}, TypeError),
            ({"timeout": 0}, ValueError),
            ({"timeout": float("inf")}, ValueError),
            ({"container": "avi"}, FFmpegError),
        ],
    )
    def test_rejects_invalid_options(
        self,
        tmp_path: Path,
        kwargs: dict[str, Any],
        expected_type: type[Exception],
    ) -> None:
        result, source = single_download_result(
            tmp_path / "downloads", "Downloaded.mp4"
        )

        with pytest.raises(expected_type):
            process_download(result, **kwargs)

    def test_rejects_result_without_files(self, tmp_path: Path) -> None:
        selection = muxed_selection()
        result = make_result(
            selection=selection,
            files=(),
            output_dir=tmp_path,
        )

        with pytest.raises(FFmpegError, match="no downloaded files"):
            process_download(result)

    def test_rejects_merge_result_missing_audio_path(
        self, tmp_path: Path
    ) -> None:
        selection = merge_selection()
        video_format_value = selection.video
        assert video_format_value is not None
        video = write_file(tmp_path / "video.mp4")
        result = make_result(
            selection=selection,
            files=(downloaded_file(video_format_value, video),),
            output_dir=tmp_path,
        )

        with pytest.raises(FFmpegError, match="both separate video"):
            process_download(result)

    def test_rejects_missing_single_source(
        self, tmp_path: Path
    ) -> None:
        result, source = single_download_result(
            tmp_path / "downloads", "Downloaded.mp4"
        )
        source.unlink()

        with pytest.raises(FFmpegError, match="does not exist"):
            process_download(result)

    def test_rejects_missing_merge_source(
        self, tmp_path: Path
    ) -> None:
        result, video, audio = merge_download_result(tmp_path / "downloads")
        audio.unlink()

        with pytest.raises(FFmpegError, match="does not exist"):
            process_download(result)


class TestFFmpegTemporaryOutputSecurity:
    def test_temp_output_is_inside_private_directory(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
        private_temp_base: Path,
    ) -> None:
        video, audio, output_dir = merge_inputs
        output_dir = output_dir.resolve()
        observed: list[tuple[Path, Path, Path]] = []

        def runner(
            fake: FakeFFmpeg, command: list[str], kwargs: dict[str, Any]
        ) -> subprocess.CompletedProcess[str]:
            temp_path = Path(command[-1])
            workspace = temp_path.parent
            root = workspace.parent
            observed.append((root, workspace, temp_path))
            assert root.parent == private_temp_base
            assert root.name.startswith(".mediaforge-cli-")
            assert workspace.name.startswith(".mediaforge-cli-")
            assert root.is_dir()
            assert workspace.is_dir()
            assert not workspace.is_relative_to(output_dir)
            assert output_dir.exists()
            assert not list(output_dir.glob(".mediaforge-cli-*"))
            assert temp_path.name.startswith(".mediaforge-cli-")
            assert temp_path.suffix == ".mp4"
            if os.name == "posix":
                assert stat.S_IMODE(root.stat().st_mode) == 0o700
                assert stat.S_IMODE(workspace.stat().st_mode) == 0o700
                assert root.stat().st_uid == os.geteuid()
                assert workspace.stat().st_uid == os.geteuid()
                assert stat.S_IMODE(temp_path.stat().st_mode) & 0o077 == 0
            temp_path.write_bytes(b"processed media bytes")
            return subprocess.CompletedProcess(
                command, 0, stdout="", stderr=""
            )

        install_fake_ffmpeg(monkeypatch, runner=runner)

        result = merge_call(video, audio, output_dir)

        assert len(observed) == 1
        root, workspace, temp_path = observed[0]
        assert result.path == output_dir.resolve() / "Example Video.mp4"
        assert result.path.read_bytes() == b"processed media bytes"
        assert not root.exists()
        assert not workspace.exists()
        assert not temp_path.exists()
        assert list(output_dir.iterdir()) == [result.path]
        assert not list(output_dir.glob(".mediaforge-cli-*"))
        assert list(private_temp_base.iterdir()) == []
        assert video.read_bytes() == b"video source bytes"
        assert audio.read_bytes() == b"audio source bytes"

    def test_public_symlink_cannot_redirect_ffmpeg_output(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
        tmp_path: Path,
        private_temp_base: Path,
    ) -> None:
        video, audio, output_dir = merge_inputs
        output_dir = output_dir.resolve()
        output_dir.mkdir()
        outside = tmp_path.resolve() / "outside-victim.bin"
        outside.write_bytes(b"outside victim content")
        user_file = output_dir / "user-notes.txt"
        user_file.write_bytes(b"user content")
        public_links: list[Path] = []
        observed_roots: list[Path] = []

        def runner(
            fake: FakeFFmpeg, command: list[str], kwargs: dict[str, Any]
        ) -> subprocess.CompletedProcess[str]:
            temp_path = Path(command[-1])
            root = temp_path.parent.parent
            observed_roots.append(root)
            assert root.parent == private_temp_base
            public_entry = output_dir / temp_path.name
            assert public_entry != temp_path
            assert not public_entry.exists()
            try:
                public_entry.symlink_to(outside)
            except (OSError, NotImplementedError):
                pytest.skip("Symbolic links are not supported")
            public_links.append(public_entry)
            assert root.is_dir()
            temp_path.write_bytes(b"processed media bytes")
            return subprocess.CompletedProcess(
                command, 0, stdout="", stderr=""
            )

        install_fake_ffmpeg(monkeypatch, runner=runner)

        result = merge_call(video, audio, output_dir)

        assert outside.read_bytes() == b"outside victim content"
        assert user_file.read_bytes() == b"user content"
        assert result.path.read_bytes() == b"processed media bytes"
        assert len(public_links) == 1
        assert public_links[0].is_symlink()
        assert set(output_dir.iterdir()) == {
            result.path,
            user_file,
            public_links[0],
        }
        assert len(observed_roots) == 1
        assert not observed_roots[0].exists()
        assert list(private_temp_base.iterdir()) == []

    def test_public_workspace_replacement_cannot_redirect_ffmpeg_output(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
        tmp_path: Path,
        private_temp_base: Path,
    ) -> None:
        video, audio, output_dir = merge_inputs
        output_dir = output_dir.resolve()
        output_dir.mkdir()
        outside = tmp_path.resolve() / "outside-victim.bin"
        outside.write_bytes(b"outside victim content")
        user_file = output_dir / "user-notes.txt"
        user_file.write_bytes(b"user content")
        replacement_workspace = tmp_path.resolve() / "attacker-workspace"
        replacement_workspace.mkdir()
        observed: list[tuple[Path, Path, Path]] = []
        public_links: list[Path] = []

        def runner(
            fake: FakeFFmpeg, command: list[str], kwargs: dict[str, Any]
        ) -> subprocess.CompletedProcess[str]:
            temp_path = Path(command[-1])
            workspace = temp_path.parent
            root = workspace.parent
            observed.append((root, workspace, temp_path))
            assert root.parent == private_temp_base
            assert not workspace.is_relative_to(output_dir)
            public_workspace_entry = output_dir / workspace.name
            assert not public_workspace_entry.exists()
            assert not public_workspace_entry.is_symlink()
            try:
                (replacement_workspace / temp_path.name).symlink_to(outside)
                public_workspace_entry.symlink_to(replacement_workspace)
            except (OSError, NotImplementedError):
                pytest.skip("Symbolic links are not supported")
            public_links.append(public_workspace_entry)
            assert workspace.is_dir()
            assert root.is_dir()
            assert public_workspace_entry.resolve() == (
                replacement_workspace.resolve()
            )
            temp_path.write_bytes(b"processed media bytes")
            return subprocess.CompletedProcess(
                command, 0, stdout="", stderr=""
            )

        install_fake_ffmpeg(monkeypatch, runner=runner)

        result = merge_call(video, audio, output_dir)

        assert outside.read_bytes() == b"outside victim content"
        assert user_file.read_bytes() == b"user content"
        assert result.path.read_bytes() == b"processed media bytes"
        assert len(observed) == 1
        root, workspace, temp_path = observed[0]
        assert not root.exists()
        assert not workspace.exists()
        assert not temp_path.exists()
        assert len(public_links) == 1
        assert public_links[0].is_symlink()
        assert set(output_dir.iterdir()) == {
            result.path,
            user_file,
            public_links[0],
        }
        assert list(private_temp_base.iterdir()) == []

    @pytest.mark.skipif(
        os.name != "posix", reason="POSIX permission semantics required"
    )
    def test_insecure_temp_base_is_rejected_on_posix(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
        tmp_path: Path,
    ) -> None:
        video, audio, output_dir = merge_inputs
        base = tmp_path.resolve() / "shared-temp"
        base.mkdir()
        os.chmod(base, 0o777)
        monkeypatch.setattr(
            ffmpeg_module.tempfile, "gettempdir", lambda: str(base)
        )
        fake = install_fake_ffmpeg(monkeypatch)

        with pytest.raises(PermissionDeniedError, match="not protected"):
            merge_call(video, audio, output_dir)

        assert fake.commands == []
        assert list(base.iterdir()) == []
        assert list(output_dir.iterdir()) == []

    @pytest.mark.skipif(
        os.name != "posix", reason="POSIX permission semantics required"
    )
    def test_private_directory_secure_failure_cleans_root(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
        private_temp_base: Path,
    ) -> None:
        video, audio, output_dir = merge_inputs
        fake = install_fake_ffmpeg(monkeypatch)

        def fail_chmod(path: object, mode: int) -> None:
            raise PermissionError(errno.EACCES, "Permission denied")

        monkeypatch.setattr(ffmpeg_module.os, "chmod", fail_chmod)

        with pytest.raises(
            PermissionDeniedError,
            match="Unable to secure temporary output directory",
        ):
            merge_call(video, audio, output_dir)

        assert fake.commands == []
        assert list(private_temp_base.iterdir()) == []
        assert list(output_dir.iterdir()) == []

    def test_workspace_creation_failure_cleans_private_parent(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
        private_temp_base: Path,
    ) -> None:
        video, audio, output_dir = merge_inputs
        real_mkdtemp = ffmpeg_module.tempfile.mkdtemp
        calls = 0

        def fail_second(*args: Any, **kwargs: Any) -> Any:
            nonlocal calls
            calls += 1
            if calls == 2:
                raise PermissionError(
                    errno.EACCES, "Permission denied"
                )
            return real_mkdtemp(*args, **kwargs)

        monkeypatch.setattr(
            ffmpeg_module.tempfile, "mkdtemp", fail_second
        )
        fake = install_fake_ffmpeg(monkeypatch)

        with pytest.raises(
            PermissionDeniedError,
            match="Unable to create temporary output workspace",
        ):
            merge_call(video, audio, output_dir)

        assert calls == 2
        assert fake.commands == []
        assert list(private_temp_base.iterdir()) == []
        assert list(output_dir.iterdir()) == []

    def test_validation_failure_cleans_private_workspace_without_publishing(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
        private_temp_base: Path,
    ) -> None:
        video, audio, output_dir = merge_inputs
        output_dir = output_dir.resolve()
        output_dir.mkdir()
        keep = output_dir / "keep.txt"
        keep.write_bytes(b"keep me")
        install_fake_ffmpeg(monkeypatch, content=b"invalid output")

        def fail_validate(path: object, **kwargs: object) -> None:
            raise OutputValidationError("rejected processed output")

        monkeypatch.setattr(ffmpeg_module, "validate_media", fail_validate)

        with pytest.raises(
            OutputValidationError, match="rejected processed output"
        ):
            merge_call(video, audio, output_dir)

        assert keep.read_bytes() == b"keep me"
        assert list(output_dir.iterdir()) == [keep]
        assert list(private_temp_base.iterdir()) == []
        assert video.read_bytes() == b"video source bytes"
        assert audio.read_bytes() == b"audio source bytes"

    @pytest.mark.parametrize("mode", ["failure", "timeout"])
    def test_failure_and_timeout_preserve_unrelated_public_entries(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
        private_temp_base: Path,
        mode: str,
    ) -> None:
        video, audio, output_dir = merge_inputs
        output_dir = output_dir.resolve()
        output_dir.mkdir()
        keep = output_dir / "keep.txt"
        keep.write_bytes(b"keep me")

        def runner(
            fake: FakeFFmpeg, command: list[str], kwargs: dict[str, Any]
        ) -> subprocess.CompletedProcess[str]:
            if mode == "timeout":
                raise subprocess.TimeoutExpired(
                    command, 1.0, output="", stderr="timed out"
                )
            Path(command[-1]).write_bytes(b"partial output")
            return subprocess.CompletedProcess(
                command, 1, stdout="", stderr="ffmpeg failed"
            )

        install_fake_ffmpeg(monkeypatch, runner=runner)

        with pytest.raises(FFmpegExecutionError):
            merge_call(
                video,
                audio,
                output_dir,
                timeout=1.0 if mode == "timeout" else None,
            )

        assert keep.read_bytes() == b"keep me"
        assert list(output_dir.iterdir()) == [keep]
        assert not list(output_dir.glob(".mediaforge-cli-*"))
        assert list(private_temp_base.iterdir()) == []
        assert video.read_bytes() == b"video source bytes"
        assert audio.read_bytes() == b"audio source bytes"

    def test_cleanup_failure_preserves_original_exception_and_reports_note(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
        private_temp_base: Path,
    ) -> None:
        video, audio, output_dir = merge_inputs
        output_dir = output_dir.resolve()
        output_dir.mkdir()
        keep = output_dir / "keep.txt"
        keep.write_bytes(b"keep me")
        observed_roots: list[Path] = []

        def runner(
            fake: FakeFFmpeg, command: list[str], kwargs: dict[str, Any]
        ) -> subprocess.CompletedProcess[str]:
            temp_path = Path(command[-1])
            observed_roots.append(temp_path.parent.parent)
            temp_path.write_bytes(b"partial output")
            return subprocess.CompletedProcess(
                command, 1, stdout="", stderr="processing failed"
            )

        install_fake_ffmpeg(monkeypatch, runner=runner)
        cleanup_error = PermissionError(
            errno.EACCES, "cleanup denied"
        )

        def fail_rmtree(*args: Any, **kwargs: Any) -> None:
            raise cleanup_error

        monkeypatch.setattr(
            ffmpeg_module.shutil, "rmtree", fail_rmtree
        )

        with pytest.raises(
            FFmpegExecutionError, match="processing failed"
        ) as excinfo:
            merge_call(video, audio, output_dir)

        notes = getattr(excinfo.value, "__notes__", ())
        assert any("cleanup" in note.lower() for note in notes)
        assert any("cleanup denied" in note.lower() for note in notes)
        assert list(output_dir.iterdir()) == [keep]
        assert len(observed_roots) == 1
        assert observed_roots[0].parent == private_temp_base
        assert observed_roots[0].exists()
        assert list(private_temp_base.iterdir()) == [observed_roots[0]]
        assert video.read_bytes() == b"video source bytes"
        assert audio.read_bytes() == b"audio source bytes"

    def test_success_cleanup_failure_reports_error_and_keeps_output(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
        private_temp_base: Path,
    ) -> None:
        video, audio, output_dir = merge_inputs
        output_dir = output_dir.resolve()
        output_dir.mkdir()
        observed_roots: list[Path] = []

        def runner(
            fake: FakeFFmpeg, command: list[str], kwargs: dict[str, Any]
        ) -> subprocess.CompletedProcess[str]:
            temp_path = Path(command[-1])
            observed_roots.append(temp_path.parent.parent)
            temp_path.write_bytes(b"processed media bytes")
            return subprocess.CompletedProcess(
                command, 0, stdout="", stderr=""
            )

        install_fake_ffmpeg(monkeypatch, runner=runner)
        cleanup_error = PermissionError(
            errno.EACCES, "cleanup denied"
        )

        def fail_rmtree(*args: Any, **kwargs: Any) -> None:
            raise cleanup_error

        monkeypatch.setattr(
            ffmpeg_module.shutil, "rmtree", fail_rmtree
        )

        with pytest.raises(FFmpegError, match="cleanup failed") as excinfo:
            merge_call(video, audio, output_dir)

        assert excinfo.value.__cause__ is cleanup_error
        final = output_dir / "Example Video.mp4"
        assert final.read_bytes() == b"processed media bytes"
        assert list(output_dir.iterdir()) == [final]
        assert len(observed_roots) == 1
        assert observed_roots[0].parent == private_temp_base
        assert observed_roots[0].exists()
        assert list(private_temp_base.iterdir()) == [observed_roots[0]]

    def test_cross_filesystem_publication_stages_and_publishes_atomically(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
        private_temp_base: Path,
    ) -> None:
        video, audio, output_dir = merge_inputs
        output_dir = output_dir.resolve()
        output_dir.mkdir()
        keep = output_dir / "keep.txt"
        keep.write_bytes(b"keep me")
        observed_temp_paths: list[Path] = []
        content = b"cross filesystem media bytes"

        def runner(
            fake: FakeFFmpeg, command: list[str], kwargs: dict[str, Any]
        ) -> subprocess.CompletedProcess[str]:
            temp_path = Path(command[-1])
            observed_temp_paths.append(temp_path)
            temp_path.write_bytes(content)
            return subprocess.CompletedProcess(
                command, 0, stdout="", stderr=""
            )

        install_fake_ffmpeg(monkeypatch, runner=runner)
        monkeypatch.setattr(
            ffmpeg_module,
            "_same_filesystem",
            lambda source, destination: False,
        )
        replace_calls: list[tuple[Path, Path]] = []
        real_replace = ffmpeg_module.os.replace

        def record_replace(source: object, destination: object) -> None:
            replace_calls.append((Path(source), Path(destination)))
            real_replace(source, destination)

        monkeypatch.setattr(ffmpeg_module.os, "replace", record_replace)

        result = merge_call(video, audio, output_dir)

        assert result.path.read_bytes() == content
        assert keep.read_bytes() == b"keep me"
        assert len(observed_temp_paths) == 1
        assert len(replace_calls) == 1
        staging_path, candidate = replace_calls[0]
        assert staging_path.parent == output_dir
        assert staging_path != observed_temp_paths[0]
        assert staging_path.name.startswith(".mediaforge-cli-stage-")
        assert staging_path.suffix == ".mp4"
        assert candidate == result.path
        assert not staging_path.exists()
        assert not observed_temp_paths[0].exists()
        assert set(output_dir.iterdir()) == {keep, result.path}
        assert list(private_temp_base.iterdir()) == []

    @pytest.mark.parametrize(
        ("error", "expected_type"),
        [
            (
                OSError(errno.ENOSPC, "No space left on device"),
                DiskSpaceError,
            ),
            (
                PermissionError(errno.EACCES, "Permission denied"),
                PermissionDeniedError,
            ),
            (OSError(errno.EIO, "I/O error"), FFmpegError),
        ],
    )
    def test_cross_filesystem_replace_failure_cleans_staging_and_workspace(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
        private_temp_base: Path,
        error: OSError,
        expected_type: type[Exception],
    ) -> None:
        video, audio, output_dir = merge_inputs
        output_dir = output_dir.resolve()
        output_dir.mkdir()
        keep = output_dir / "keep.txt"
        keep.write_bytes(b"keep me")
        install_fake_ffmpeg(
            monkeypatch, content=b"cross filesystem media bytes"
        )
        monkeypatch.setattr(
            ffmpeg_module,
            "_same_filesystem",
            lambda source, destination: False,
        )
        replaced_sources: list[Path] = []

        def fail_replace(source: object, destination: object) -> None:
            replaced_sources.append(Path(source))
            raise error

        monkeypatch.setattr(ffmpeg_module.os, "replace", fail_replace)

        with pytest.raises(
            expected_type, match="Unable to finalize processed output"
        ):
            merge_call(video, audio, output_dir)

        assert len(replaced_sources) == 1
        staging_path = replaced_sources[0]
        assert staging_path.parent == output_dir
        assert staging_path.name.startswith(".mediaforge-cli-stage-")
        assert not staging_path.exists()
        assert list(output_dir.iterdir()) == [keep]
        assert list(private_temp_base.iterdir()) == []
        assert video.read_bytes() == b"video source bytes"
        assert audio.read_bytes() == b"audio source bytes"

    def test_cross_filesystem_staging_failure_cleans_staging_and_workspace(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
        private_temp_base: Path,
    ) -> None:
        video, audio, output_dir = merge_inputs
        output_dir = output_dir.resolve()
        output_dir.mkdir()
        keep = output_dir / "keep.txt"
        keep.write_bytes(b"keep me")
        install_fake_ffmpeg(
            monkeypatch, content=b"cross filesystem media bytes"
        )
        monkeypatch.setattr(
            ffmpeg_module,
            "_same_filesystem",
            lambda source, destination: False,
        )

        def fail_copy(*args: Any, **kwargs: Any) -> None:
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(
            ffmpeg_module.shutil, "copyfileobj", fail_copy
        )

        with pytest.raises(
            DiskSpaceError, match="Unable to stage processed output"
        ):
            merge_call(video, audio, output_dir)

        assert list(output_dir.iterdir()) == [keep]
        assert list(private_temp_base.iterdir()) == []
        assert video.read_bytes() == b"video source bytes"
        assert audio.read_bytes() == b"audio source bytes"

    def test_cross_filesystem_replaced_staging_file_is_rejected(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
        private_temp_base: Path,
    ) -> None:
        video, audio, output_dir = merge_inputs
        output_dir = output_dir.resolve()
        output_dir.mkdir()
        keep = output_dir / "keep.txt"
        keep.write_bytes(b"keep me")
        install_fake_ffmpeg(
            monkeypatch, content=b"cross filesystem media bytes"
        )
        monkeypatch.setattr(
            ffmpeg_module,
            "_same_filesystem",
            lambda source, destination: False,
        )
        real_stage = ffmpeg_module._stage_output_for_publication
        staged_paths: list[Path] = []

        def record_stage(
            *args: Any, **kwargs: Any
        ) -> tuple[Path, tuple[int, int, int]]:
            staging_path, identity = real_stage(*args, **kwargs)
            staged_paths.append(staging_path)
            return staging_path, identity

        monkeypatch.setattr(
            ffmpeg_module, "_stage_output_for_publication", record_stage
        )
        real_occupied = ffmpeg_module._entry_name_occupied
        tampered = False

        def tamper_occupied(directory: Path, filename: str) -> bool:
            nonlocal tampered
            if staged_paths and not tampered:
                staging_path = staged_paths[0]
                staging_path.unlink()
                staging_path.write_bytes(b"tampered staged output")
                tampered = True
            return real_occupied(directory, filename)

        monkeypatch.setattr(
            ffmpeg_module, "_entry_name_occupied", tamper_occupied
        )

        with pytest.raises(
            FFmpegError,
            match="Publication staging file was replaced before publication",
        ):
            merge_call(video, audio, output_dir)

        assert tampered is True
        assert list(output_dir.iterdir()) == [keep]
        assert list(private_temp_base.iterdir()) == []
        assert video.read_bytes() == b"video source bytes"
        assert audio.read_bytes() == b"audio source bytes"

    @pytest.mark.parametrize(
        ("error", "expected_type"),
        [
            (
                OSError(errno.ENOSPC, "No space left on device"),
                DiskSpaceError,
            ),
            (
                PermissionError(errno.EACCES, "Permission denied"),
                PermissionDeniedError,
            ),
            (OSError(errno.EINVAL, "invalid workspace"), FFmpegError),
        ],
    )
    def test_temp_workspace_creation_failures_are_classified(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
        error: OSError,
        expected_type: type[Exception],
    ) -> None:
        video, audio, output_dir = merge_inputs
        fake = install_fake_ffmpeg(monkeypatch)

        def fail_mkdtemp(*args: Any, **kwargs: Any) -> Any:
            raise error

        monkeypatch.setattr(
            ffmpeg_module.tempfile, "mkdtemp", fail_mkdtemp
        )

        with pytest.raises(
            expected_type, match="Unable to create temporary output directory"
        ):
            merge_call(video, audio, output_dir)

        assert fake.commands == []
        assert list(output_dir.iterdir()) == []


class TestFFmpegOutputPermissions:
    @pytest.mark.skipif(
        os.name != "posix", reason="POSIX umask semantics required"
    )
    @pytest.mark.parametrize(
        ("umask_value", "expected_mode"), UMASK_CASES
    )
    def test_same_filesystem_publication_respects_umask(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
        private_temp_base: Path,
        umask_value: int,
        expected_mode: int,
    ) -> None:
        video, audio, output_dir = merge_inputs
        output_dir = output_dir.resolve()
        observed: list[tuple[Path, Path, Path]] = []
        original_umask = current_umask()
        final_path = output_dir / "Example Video.mp4"

        def runner(
            fake: FakeFFmpeg, command: list[str], kwargs: dict[str, Any]
        ) -> subprocess.CompletedProcess[str]:
            temp_path = Path(command[-1])
            workspace = temp_path.parent
            root = workspace.parent
            observed.append((root, workspace, temp_path))
            assert stat.S_IMODE(root.stat().st_mode) == 0o700
            assert stat.S_IMODE(workspace.stat().st_mode) == 0o700
            assert stat.S_IMODE(temp_path.stat().st_mode) == 0o600
            assert not final_path.exists()
            temp_path.write_bytes(b"processed media bytes")
            return subprocess.CompletedProcess(
                command, 0, stdout="", stderr=""
            )

        install_fake_ffmpeg(monkeypatch, runner=runner)

        try:
            with process_umask(umask_value):
                assert current_umask() == umask_value
                result = merge_call(video, audio, output_dir)
                assert current_umask() == umask_value
                assert result.path == final_path
                assert result.path.read_bytes() == b"processed media bytes"
                assert stat.S_IMODE(result.path.stat().st_mode) == (
                    expected_mode
                )
            assert current_umask() == original_umask
        finally:
            assert current_umask() == original_umask

        assert len(observed) == 1
        root, workspace, temp_path = observed[0]
        assert not root.exists()
        assert not workspace.exists()
        assert not temp_path.exists()
        assert list(output_dir.iterdir()) == [result.path]
        assert list(private_temp_base.iterdir()) == []
        assert video.read_bytes() == b"video source bytes"
        assert audio.read_bytes() == b"audio source bytes"

    @pytest.mark.skipif(
        os.name != "posix", reason="POSIX umask semantics required"
    )
    @pytest.mark.parametrize(
        ("umask_value", "expected_mode"), UMASK_CASES
    )
    def test_cross_filesystem_publication_respects_umask(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
        private_temp_base: Path,
        umask_value: int,
        expected_mode: int,
    ) -> None:
        video, audio, output_dir = merge_inputs
        output_dir = output_dir.resolve()
        observed_temp_paths: list[Path] = []
        original_umask = current_umask()
        final_path = output_dir / "Example Video.mp4"

        def runner(
            fake: FakeFFmpeg, command: list[str], kwargs: dict[str, Any]
        ) -> subprocess.CompletedProcess[str]:
            temp_path = Path(command[-1])
            observed_temp_paths.append(temp_path)
            assert stat.S_IMODE(temp_path.stat().st_mode) == 0o600
            assert not final_path.exists()
            temp_path.write_bytes(b"processed media bytes")
            return subprocess.CompletedProcess(
                command, 0, stdout="", stderr=""
            )

        install_fake_ffmpeg(monkeypatch, runner=runner)
        monkeypatch.setattr(
            ffmpeg_module,
            "_same_filesystem",
            lambda source, destination: False,
        )
        replace_observations: list[tuple[Path, Path, int]] = []
        real_replace = ffmpeg_module.os.replace

        def record_replace(source: object, destination: object) -> None:
            staging_path = Path(source)
            replace_observations.append(
                (
                    staging_path,
                    Path(destination),
                    stat.S_IMODE(staging_path.stat().st_mode),
                )
            )
            real_replace(source, destination)

        monkeypatch.setattr(ffmpeg_module.os, "replace", record_replace)

        try:
            with process_umask(umask_value):
                assert current_umask() == umask_value
                result = merge_call(video, audio, output_dir)
                assert current_umask() == umask_value
                assert result.path == final_path
                assert result.path.read_bytes() == b"processed media bytes"
                assert stat.S_IMODE(result.path.stat().st_mode) == (
                    expected_mode
                )
            assert current_umask() == original_umask
        finally:
            assert current_umask() == original_umask

        assert len(observed_temp_paths) == 1
        assert len(replace_observations) == 1
        staging_path, candidate, staging_mode = replace_observations[0]
        assert staging_path.parent == output_dir
        assert staging_path.name.startswith(".mediaforge-cli-stage-")
        assert staging_mode == expected_mode
        assert candidate == result.path
        assert not staging_path.exists()
        assert not observed_temp_paths[0].exists()
        assert list(output_dir.iterdir()) == [result.path]
        assert list(private_temp_base.iterdir()) == []

    @pytest.mark.skipif(
        os.name != "posix", reason="POSIX umask semantics required"
    )
    def test_temporary_media_stays_restrictive_until_validation_completes(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
        private_temp_base: Path,
    ) -> None:
        video, audio, output_dir = merge_inputs
        output_dir = output_dir.resolve()
        final_path = output_dir / "Example Video.mp4"
        runner_modes: list[tuple[int, int, int]] = []
        validation_modes: list[int] = []
        original_umask = current_umask()

        def runner(
            fake: FakeFFmpeg, command: list[str], kwargs: dict[str, Any]
        ) -> subprocess.CompletedProcess[str]:
            temp_path = Path(command[-1])
            workspace = temp_path.parent
            root = workspace.parent
            runner_modes.append(
                (
                    stat.S_IMODE(root.stat().st_mode),
                    stat.S_IMODE(workspace.stat().st_mode),
                    stat.S_IMODE(temp_path.stat().st_mode),
                )
            )
            assert not final_path.exists()
            temp_path.write_bytes(b"processed media bytes")
            return subprocess.CompletedProcess(
                command, 0, stdout="", stderr=""
            )

        def observe_validation(
            path: object, **kwargs: object
        ) -> SimpleNamespace:
            validated_path = Path(path)  # type: ignore[arg-type]
            validation_modes.append(
                stat.S_IMODE(validated_path.stat().st_mode)
            )
            assert not final_path.exists()
            assert stat.S_IMODE(
                validated_path.parent.parent.stat().st_mode
            ) == 0o700
            assert stat.S_IMODE(
                validated_path.parent.stat().st_mode
            ) == 0o700
            return SimpleNamespace(path=validated_path)

        install_fake_ffmpeg(monkeypatch, runner=runner)
        monkeypatch.setattr(
            ffmpeg_module, "validate_media", observe_validation
        )

        try:
            with process_umask(0o000):
                result = merge_call(video, audio, output_dir)
                assert current_umask() == 0o000
                assert stat.S_IMODE(result.path.stat().st_mode) == 0o666
            assert current_umask() == original_umask
        finally:
            assert current_umask() == original_umask

        assert runner_modes == [(0o700, 0o700, 0o600)]
        assert validation_modes == [0o600]
        assert result.path == final_path
        assert list(output_dir.iterdir()) == [result.path]
        assert list(private_temp_base.iterdir()) == []

    @pytest.mark.skipif(
        os.name != "posix", reason="POSIX umask semantics required"
    )
    def test_validation_failure_does_not_publish_permissive_output(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
        private_temp_base: Path,
    ) -> None:
        video, audio, output_dir = merge_inputs
        output_dir = output_dir.resolve()
        output_dir.mkdir()
        keep = output_dir / "keep.txt"
        keep.write_bytes(b"keep me")
        final_path = output_dir / "Example Video.mp4"
        validation_modes: list[int] = []
        original_umask = current_umask()
        install_fake_ffmpeg(monkeypatch, content=b"invalid output")

        def fail_validate(path: object, **kwargs: object) -> None:
            validated_path = Path(path)  # type: ignore[arg-type]
            validation_modes.append(
                stat.S_IMODE(validated_path.stat().st_mode)
            )
            assert not final_path.exists()
            raise OutputValidationError("rejected processed output")

        monkeypatch.setattr(ffmpeg_module, "validate_media", fail_validate)

        try:
            with process_umask(0o000):
                with pytest.raises(
                    OutputValidationError,
                    match="rejected processed output",
                ):
                    merge_call(video, audio, output_dir)
                assert current_umask() == 0o000
            assert current_umask() == original_umask
        finally:
            assert current_umask() == original_umask

        assert validation_modes == [0o600]
        assert not final_path.exists()
        assert list(output_dir.iterdir()) == [keep]
        assert list(private_temp_base.iterdir()) == []

    @pytest.mark.skipif(
        os.name != "posix", reason="POSIX umask semantics required"
    )
    def test_ffmpeg_failure_leaves_no_published_output(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
        private_temp_base: Path,
    ) -> None:
        video, audio, output_dir = merge_inputs
        output_dir = output_dir.resolve()
        output_dir.mkdir()
        keep = output_dir / "keep.txt"
        keep.write_bytes(b"keep me")
        final_path = output_dir / "Example Video.mp4"
        original_umask = current_umask()

        def runner(
            fake: FakeFFmpeg, command: list[str], kwargs: dict[str, Any]
        ) -> subprocess.CompletedProcess[str]:
            temp_path = Path(command[-1])
            assert stat.S_IMODE(temp_path.stat().st_mode) == 0o600
            temp_path.write_bytes(b"partial output")
            return subprocess.CompletedProcess(
                command, 1, stdout="", stderr="ffmpeg failed"
            )

        install_fake_ffmpeg(monkeypatch, runner=runner)

        try:
            with process_umask(0o000):
                with pytest.raises(FFmpegExecutionError):
                    merge_call(video, audio, output_dir)
                assert current_umask() == 0o000
            assert current_umask() == original_umask
        finally:
            assert current_umask() == original_umask

        assert not final_path.exists()
        assert list(output_dir.iterdir()) == [keep]
        assert list(private_temp_base.iterdir()) == []

    @pytest.mark.skipif(
        os.name != "posix", reason="POSIX umask semantics required"
    )
    @pytest.mark.parametrize(
        ("error", "expected_type"),
        [
            (
                PermissionError(errno.EACCES, "Permission denied"),
                PermissionDeniedError,
            ),
            (OSError(errno.EIO, "I/O error"), FFmpegError),
        ],
    )
    def test_permission_update_failure_cleans_placeholder_and_temp(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
        private_temp_base: Path,
        error: OSError,
        expected_type: type[Exception],
    ) -> None:
        video, audio, output_dir = merge_inputs
        output_dir = output_dir.resolve()
        output_dir.mkdir()
        keep = output_dir / "keep.txt"
        keep.write_bytes(b"keep me")
        install_fake_ffmpeg(
            monkeypatch, content=b"processed media bytes"
        )
        original_umask = current_umask()

        def fail_fchmod(file_descriptor: int, mode: int) -> None:
            raise error

        monkeypatch.setattr(ffmpeg_module.os, "fchmod", fail_fchmod)

        try:
            with process_umask(0o000):
                with pytest.raises(
                    expected_type,
                    match="Unable to set output permissions",
                ):
                    merge_call(video, audio, output_dir)
                assert current_umask() == 0o000
            assert current_umask() == original_umask
        finally:
            assert current_umask() == original_umask

        assert not (output_dir / "Example Video.mp4").exists()
        assert list(output_dir.iterdir()) == [keep]
        assert list(private_temp_base.iterdir()) == []
        assert video.read_bytes() == b"video source bytes"
        assert audio.read_bytes() == b"audio source bytes"

    @pytest.mark.skipif(
        os.name != "posix", reason="POSIX umask semantics required"
    )
    def test_collision_preserves_existing_file_and_applies_new_mode(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
        private_temp_base: Path,
    ) -> None:
        video, audio, output_dir = merge_inputs
        output_dir = output_dir.resolve()
        output_dir.mkdir()
        existing = output_dir / "Example Video.mp4"
        existing.write_bytes(b"existing bytes")
        existing.chmod(0o640)
        original_umask = current_umask()
        install_fake_ffmpeg(
            monkeypatch, content=b"processed media bytes"
        )

        try:
            with process_umask(0o077):
                result = merge_call(video, audio, output_dir)
                assert current_umask() == 0o077
                assert result.path.name == "Example Video (1).mp4"
                assert result.path.read_bytes() == (
                    b"processed media bytes"
                )
                assert stat.S_IMODE(result.path.stat().st_mode) == 0o600
            assert current_umask() == original_umask
        finally:
            assert current_umask() == original_umask

        assert existing.read_bytes() == b"existing bytes"
        assert stat.S_IMODE(existing.stat().st_mode) == 0o640
        assert set(output_dir.iterdir()) == {existing, result.path}
        assert list(private_temp_base.iterdir()) == []

    def test_publication_does_not_query_or_change_process_umask(
        self,
        monkeypatch: pytest.MonkeyPatch,
        merge_inputs: tuple[Path, Path, Path],
        private_temp_base: Path,
    ) -> None:
        video, audio, output_dir = merge_inputs
        install_fake_ffmpeg(
            monkeypatch, content=b"processed media bytes"
        )

        def fail_umask(*args: Any, **kwargs: Any) -> None:
            raise AssertionError(
                "implementation must not change process-wide umask"
            )

        monkeypatch.setattr(ffmpeg_module.os, "umask", fail_umask)

        result = merge_call(video, audio, output_dir)

        assert result.path.read_bytes() == b"processed media bytes"
        assert list(private_temp_base.iterdir()) == []

    def test_non_posix_mode_transfer_is_a_noop(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        target = tmp_path / "media.mp4"
        target.write_bytes(b"content")
        if os.name == "posix":
            target.chmod(0o600)
        expected_mode = stat.S_IMODE(target.stat().st_mode)

        def fail_fchmod(file_descriptor: int, mode: int) -> None:
            raise AssertionError("fchmod must be skipped on non-POSIX")

        monkeypatch.setattr(ffmpeg_module.os, "name", "nt")
        monkeypatch.setattr(
            ffmpeg_module.os, "fchmod", fail_fchmod, raising=False
        )

        ffmpeg_module._apply_publication_mode(target, 0o644)

        assert stat.S_IMODE(target.stat().st_mode) == expected_mode
