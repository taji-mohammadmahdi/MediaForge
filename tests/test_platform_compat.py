"""Cross-platform compatibility checks for mediaforge-cli.

These tests run on every supported operating system. Windows error-code
mapping is simulated with OSError subclasses carrying ``winerror`` so it can be
verified on any platform. Real executable-discovery and filesystem/process
tests exercise paths with spaces and Unicode characters; media tests are
skipped only when FFmpeg/FFprobe or the required encoders are unavailable.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from mediaforge_cli import downloader as downloader_module
from mediaforge_cli import ffmpeg as ffmpeg_module
from mediaforge_cli import validation as validation_module
from mediaforge_cli.errors import (
    DiskSpaceError,
    FFmpegNotFoundError,
    PermissionDeniedError,
)
from mediaforge_cli.ffmpeg import find_ffmpeg, merge_video_audio
from mediaforge_cli.formats import FormatSelection, MediaFormat
from mediaforge_cli.validation import find_ffprobe, inspect_media

FFMPEG_PATH = shutil.which("ffmpeg")
FFPROBE_PATH = shutil.which("ffprobe")


class WindowsStyleOSError(OSError):
    def __init__(self, winerror: int, message: str = "simulated Windows error"):
        super().__init__(message)
        self.winerror = winerror


class TestWindowsErrorMapping:
    @pytest.mark.parametrize("winerror", [39, 112, 1295])
    def test_disk_space_winerrors_map_to_disk_space_error(
        self,
        winerror: int,
    ) -> None:
        error = WindowsStyleOSError(winerror)

        assert downloader_module._os_error_kind(error) is DiskSpaceError
        assert ffmpeg_module._os_error_kind(error) is DiskSpaceError
        assert validation_module._os_error_kind(error) is DiskSpaceError

    @pytest.mark.parametrize("winerror", [5, 32, 33])
    def test_permission_winerrors_map_to_permission_denied_error(
        self,
        winerror: int,
    ) -> None:
        error = WindowsStyleOSError(winerror)

        assert (
            downloader_module._os_error_kind(error)
            is PermissionDeniedError
        )
        assert ffmpeg_module._os_error_kind(error) is PermissionDeniedError
        assert (
            validation_module._os_error_kind(error)
            is PermissionDeniedError
        )

    def test_unknown_winerror_is_not_misclassified(self) -> None:
        error = WindowsStyleOSError(1234)

        assert downloader_module._os_error_kind(error) is None
        assert ffmpeg_module._os_error_kind(error) is None
        assert validation_module._os_error_kind(error) is None

    @pytest.mark.parametrize(
        "message",
        ["cannot write file", "failed to write"],
    )
    def test_write_error_messages_map_consistently(
        self,
        message: str,
    ) -> None:
        error = OSError(message)

        assert (
            downloader_module._os_error_kind(error)
            is PermissionDeniedError
        )
        assert ffmpeg_module._os_error_kind(error) is PermissionDeniedError
        assert (
            validation_module._os_error_kind(error)
            is PermissionDeniedError
        )


def create_fake_executable(directory: Path, name: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        path = directory / f"{name}.cmd"
        path.write_text("@echo off\r\nexit /b 0\r\n", encoding="ascii")
    else:
        path = directory / name
        path.write_text("#!/bin/sh\nexit 0\n", encoding="ascii")
        path.chmod(0o755)
    return path


class TestExecutableDiscovery:
    def test_finds_tools_on_path_and_by_explicit_path(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        bin_dir = tmp_path / "bin dir é"
        ffmpeg = create_fake_executable(bin_dir, "ffmpeg")
        ffprobe = create_fake_executable(bin_dir, "ffprobe")
        monkeypatch.setenv("PATH", str(bin_dir))
        if os.name == "nt":
            pathext = os.environ.get("PATHEXT", "")
            entries = [item for item in pathext.split(os.pathsep) if item]
            if ".CMD" not in {item.upper() for item in entries}:
                entries.append(".CMD")
                monkeypatch.setenv("PATHEXT", os.pathsep.join(entries))

        assert find_ffmpeg() == ffmpeg.resolve()
        assert find_ffprobe() == ffprobe.resolve()
        assert find_ffmpeg(str(ffmpeg)) == ffmpeg.resolve()
        assert find_ffprobe(str(ffprobe)) == ffprobe.resolve()

    def test_missing_tools_raise_not_found(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        empty_bin = tmp_path / "empty bin"
        empty_bin.mkdir()
        work_dir = tmp_path / "work"
        work_dir.mkdir()
        monkeypatch.setenv("PATH", str(empty_bin))
        monkeypatch.chdir(work_dir)

        with pytest.raises(FFmpegNotFoundError):
            find_ffmpeg()
        with pytest.raises(FFmpegNotFoundError):
            find_ffprobe()


def require_real_tools() -> None:
    if FFMPEG_PATH is None or FFPROBE_PATH is None:
        pytest.skip("FFmpeg and FFprobe are required")


@pytest.fixture(scope="module")
def space_path_media(tmp_path_factory: pytest.TempPathFactory) -> SimpleNamespace:
    require_real_tools()
    assert FFMPEG_PATH is not None
    encoders = subprocess.run(
        [FFMPEG_PATH, "-hide_banner", "-encoders"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
        timeout=60,
    )
    if "libx264" not in encoders.stdout or "aac" not in encoders.stdout:
        pytest.skip("FFmpeg encoders libx264 and aac are required")
    root = tmp_path_factory.mktemp("mediaforge-cli space path fixtures")
    source_dir = root / "source dir é"
    source_dir.mkdir()

    def run_ffmpeg(arguments: list[str]) -> None:
        completed = subprocess.run(
            [
                FFMPEG_PATH,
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

    video = source_dir / "vidéo clip.f137.mp4"
    run_ffmpeg(
        [
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=64x48:rate=10:duration=0.4",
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
    audio = source_dir / "áudio clip.f140.m4a"
    run_ffmpeg(
        [
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=44100:duration=0.4",
            "-vn",
            "-c:a",
            "aac",
            "-b:a",
            "64k",
            str(audio),
        ]
    )
    return SimpleNamespace(
        root=root,
        video=video.resolve(),
        audio=audio.resolve(),
    )


def test_real_merge_handles_paths_with_spaces_and_unicode(
    space_path_media: SimpleNamespace,
) -> None:
    video = space_path_media.video
    audio = space_path_media.audio
    video_bytes = video.read_bytes()
    audio_bytes = audio.read_bytes()
    output_dir = space_path_media.root / "output dir é"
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

    processed = merge_video_audio(
        video,
        audio,
        selection=selection,
        output_dir=output_dir,
        output_stem="média résultat",
    )

    assert processed.operation == "merge"
    assert processed.path.parent == output_dir.resolve()
    assert processed.path.name == "média résultat.mp4"
    assert processed.path.is_file()
    assert processed.path.stat().st_size > 0
    info = inspect_media(processed.path)
    assert info.container == "mp4"
    assert info.has_video is True
    assert info.has_audio is True
    assert info.video_codec == "h264"
    assert info.audio_codec == "aac"
    assert video.read_bytes() == video_bytes
    assert audio.read_bytes() == audio_bytes
