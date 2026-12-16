"""Real local-media integration tests for MediaForge FFmpeg processing."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from mediaforge.downloader import DownloadedFile, DownloadResult
from mediaforge.errors import FFmpegExecutionError
from mediaforge.extraction import MediaMetadata
from mediaforge.ffmpeg import (
    find_ffmpeg,
    merge_video_audio,
    process_download,
    remux_media,
)
from mediaforge.formats import FormatSelection, MediaFormat

FFMPEG_PATH = shutil.which("ffmpeg")
FFPROBE_PATH = shutil.which("ffprobe")
requires_real_ffmpeg = pytest.mark.skipif(
    FFMPEG_PATH is None or FFPROBE_PATH is None,
    reason="FFmpeg and FFprobe are required for real integration tests",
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


def probe_media(path: Path) -> dict[str, Any]:
    executable = require_tool(FFPROBE_PATH, "ffprobe")
    completed = subprocess.run(
        [
            executable,
            "-v",
            "error",
            "-show_entries",
            "format=format_name:stream=codec_type,codec_name",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return json.loads(completed.stdout)


def probe_streams(path: Path) -> set[tuple[str | None, str | None]]:
    info = probe_media(path)
    return {
        (stream.get("codec_type"), stream.get("codec_name"))
        for stream in info.get("streams", [])
    }


def probe_format_name(path: Path) -> str:
    info = probe_media(path)
    format_info = info.get("format", {})
    return str(format_info.get("format_name", "")).lower()


def merge_selection(
    *,
    video_id: str = "137",
    audio_id: str = "140",
    vcodec: str = "avc1",
    acodec: str = "mp4a",
    video_ext: str = "mp4",
    audio_ext: str = "m4a",
) -> FormatSelection:
    return FormatSelection(
        video=MediaFormat(
            format_id=video_id,
            ext=video_ext,
            width=64,
            height=48,
            vcodec=vcodec,
            acodec="none",
        ),
        audio=MediaFormat(
            format_id=audio_id,
            ext=audio_ext,
            vcodec="none",
            acodec=acodec,
            abr=64,
        ),
    )


def muxed_selection(
    *,
    format_id: str = "18",
    ext: str = "mp4",
) -> FormatSelection:
    return FormatSelection(
        video=MediaFormat(
            format_id=format_id,
            ext=ext,
            width=64,
            height=48,
            vcodec="avc1",
            acodec="mp4a",
        )
    )


def metadata() -> MediaMetadata:
    return MediaMetadata(
        source_url="https://example.com/watch?v=abc123",
        title="Real Integration",
        id="abc123",
    )


def downloaded_file(fmt: MediaFormat, path: Path) -> DownloadedFile:
    resolved = path.resolve()
    return DownloadedFile(
        format=fmt,
        path=resolved,
        size_bytes=resolved.stat().st_size,
    )


@pytest.fixture(scope="module")
def real_media(tmp_path_factory: pytest.TempPathFactory) -> SimpleNamespace:
    ffmpeg = require_tool(FFMPEG_PATH, "ffmpeg")
    require_tool(FFPROBE_PATH, "ffprobe")
    encoders = available_encoders(ffmpeg)
    if not {"libx264", "aac"} <= encoders:
        pytest.skip("FFmpeg encoders libx264 and aac are required")
    root = tmp_path_factory.mktemp("mediaforge-real-media")
    h264_video = root / "lecture.f137.mp4"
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
            str(h264_video),
        ]
    )
    aac_audio = root / "lecture.f140.m4a"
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
            str(aac_audio),
        ]
    )
    muxed_mp4 = root / "muxed.mp4"
    run_real_ffmpeg(
        [
            "-i",
            str(h264_video),
            "-i",
            str(aac_audio),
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
    vp9_video: Path | None = None
    opus_audio: Path | None = None
    if {"libvpx-vp9", "libopus"} <= encoders:
        vp9_video = root / "clip.f251.webm"
        run_real_ffmpeg(
            [
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=64x48:rate=10:duration=0.4",
                "-an",
                "-c:v",
                "libvpx-vp9",
                "-deadline",
                "realtime",
                "-cpu-used",
                "8",
                "-b:v",
                "80k",
                "-pix_fmt",
                "yuv420p",
                str(vp9_video),
            ]
        )
        opus_audio = root / "clip.f250.webm"
        run_real_ffmpeg(
            [
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=660:sample_rate=48000:duration=0.4",
                "-vn",
                "-c:a",
                "libopus",
                "-b:a",
                "48k",
                str(opus_audio),
            ]
        )
    return SimpleNamespace(
        h264_video=h264_video,
        aac_audio=aac_audio,
        muxed_mp4=muxed_mp4,
        muxed_mkv=muxed_mkv,
        vp9_video=vp9_video,
        opus_audio=opus_audio,
    )


@requires_real_ffmpeg
class TestRealFFmpegIntegration:
    def test_real_find_ffmpeg_locates_installed_binary(self) -> None:
        expected = Path(require_tool(FFMPEG_PATH, "ffmpeg")).resolve()

        assert find_ffmpeg() == expected
        assert find_ffmpeg(expected) == expected
        assert expected.is_file()

    def test_real_merge_h264_aac_creates_mp4_and_keeps_sources(
        self,
        tmp_path: Path,
        real_media: SimpleNamespace,
    ) -> None:
        source_dir = tmp_path / "source"
        video = copy_fixture(
            real_media.h264_video,
            source_dir / "Lecture.f137.mp4",
        )
        audio = copy_fixture(
            real_media.aac_audio,
            source_dir / "Lecture.f140.m4a",
        )
        output_dir = tmp_path / "output"
        video_bytes = video.read_bytes()
        audio_bytes = audio.read_bytes()

        processed = merge_video_audio(
            video,
            audio,
            selection=merge_selection(),
            output_dir=output_dir,
        )

        expected_path = output_dir.resolve() / "Lecture.mp4"
        assert processed.path == expected_path
        assert processed.container == "mp4"
        assert processed.operation == "merge"
        assert processed.source_paths == (video, audio)
        assert processed.size_bytes == expected_path.stat().st_size > 0
        assert video.read_bytes() == video_bytes
        assert audio.read_bytes() == audio_bytes
        assert "mp4" in probe_format_name(expected_path)
        assert probe_streams(expected_path) == {
            ("video", "h264"),
            ("audio", "aac"),
        }
        assert [path.name for path in output_dir.iterdir()] == ["Lecture.mp4"]

    def test_real_merge_vp9_opus_falls_back_to_mkv(
        self,
        tmp_path: Path,
        real_media: SimpleNamespace,
    ) -> None:
        if real_media.vp9_video is None or real_media.opus_audio is None:
            pytest.skip("VP9 and Opus encoders are not available")
        source_dir = tmp_path / "source"
        video = copy_fixture(
            real_media.vp9_video,
            source_dir / "Clip.f251.webm",
        )
        audio = copy_fixture(
            real_media.opus_audio,
            source_dir / "Clip.f250.webm",
        )
        output_dir = tmp_path / "output"
        selection = merge_selection(
            video_id="251",
            audio_id="250",
            vcodec="vp9",
            acodec="opus",
            video_ext="webm",
            audio_ext="webm",
        )

        processed = merge_video_audio(
            video,
            audio,
            selection=selection,
            output_dir=output_dir,
        )

        expected_path = output_dir.resolve() / "Clip.mkv"
        assert processed.path == expected_path
        assert processed.container == "mkv"
        assert processed.operation == "merge"
        assert processed.source_paths == (video, audio)
        assert video.exists()
        assert audio.exists()
        assert "matroska" in probe_format_name(expected_path)
        assert probe_streams(expected_path) == {
            ("video", "vp9"),
            ("audio", "opus"),
        }
        assert [path.name for path in output_dir.iterdir()] == ["Clip.mkv"]

    def test_real_process_download_remuxes_muxed_mp4_to_mkv(
        self,
        tmp_path: Path,
        real_media: SimpleNamespace,
    ) -> None:
        downloads = tmp_path / "downloads"
        source = copy_fixture(
            real_media.muxed_mp4,
            downloads / "Recording.mp4",
        )
        selection = muxed_selection()
        result = DownloadResult(
            metadata=metadata(),
            selection=selection,
            output_dir=downloads.resolve(),
            files=(downloaded_file(selection.formats[0], source),),
        )

        processed = process_download(
            result,
            container="mkv",
            remove_sources=True,
        )

        expected_path = downloads.resolve() / "Recording.mkv"
        assert processed.path == expected_path
        assert processed.container == "mkv"
        assert processed.operation == "remux"
        assert processed.source_paths == (source,)
        assert processed.size_bytes == expected_path.stat().st_size > 0
        assert not source.exists()
        assert [path.name for path in downloads.iterdir()] == ["Recording.mkv"]
        assert "matroska" in probe_format_name(expected_path)
        assert probe_streams(expected_path) == {
            ("video", "h264"),
            ("audio", "aac"),
        }

    def test_real_remux_mkv_to_mp4_preserves_streams(
        self,
        tmp_path: Path,
        real_media: SimpleNamespace,
    ) -> None:
        source = copy_fixture(
            real_media.muxed_mkv,
            tmp_path / "source" / "Archive.mkv",
        )
        output_dir = tmp_path / "output"
        source_bytes = source.read_bytes()

        processed = remux_media(
            source,
            container="mp4",
            output_dir=output_dir,
        )

        expected_path = output_dir.resolve() / "Archive.mp4"
        assert processed.path == expected_path
        assert processed.container == "mp4"
        assert processed.operation == "remux"
        assert processed.source_paths == (source,)
        assert processed.size_bytes == expected_path.stat().st_size > 0
        assert source.read_bytes() == source_bytes
        assert "mp4" in probe_format_name(expected_path)
        assert probe_streams(expected_path) == {
            ("video", "h264"),
            ("audio", "aac"),
        }
        assert [path.name for path in output_dir.iterdir()] == ["Archive.mp4"]

    def test_real_process_download_merges_selection_and_removes_sources(
        self,
        tmp_path: Path,
        real_media: SimpleNamespace,
    ) -> None:
        downloads = tmp_path / "downloads"
        video = copy_fixture(
            real_media.h264_video,
            downloads / "Episode.f137.mp4",
        )
        audio = copy_fixture(
            real_media.aac_audio,
            downloads / "Episode.f140.m4a",
        )
        selection = merge_selection()
        video_format_value = selection.video
        audio_format_value = selection.audio
        assert video_format_value is not None
        assert audio_format_value is not None
        result = DownloadResult(
            metadata=metadata(),
            selection=selection,
            output_dir=downloads.resolve(),
            files=(
                downloaded_file(video_format_value, video),
                downloaded_file(audio_format_value, audio),
            ),
        )

        processed = process_download(result, remove_sources=True)

        expected_path = downloads.resolve() / "Episode.mp4"
        assert processed.path == expected_path
        assert processed.container == "mp4"
        assert processed.operation == "merge"
        assert processed.source_paths == (video, audio)
        assert processed.size_bytes == expected_path.stat().st_size > 0
        assert not video.exists()
        assert not audio.exists()
        assert [path.name for path in downloads.iterdir()] == ["Episode.mp4"]
        assert "mp4" in probe_format_name(expected_path)
        assert probe_streams(expected_path) == {
            ("video", "h264"),
            ("audio", "aac"),
        }

    def test_real_merge_collision_preserves_existing_output(
        self,
        tmp_path: Path,
        real_media: SimpleNamespace,
    ) -> None:
        source_dir = tmp_path / "source"
        video = copy_fixture(
            real_media.h264_video,
            source_dir / "Lecture.f137.mp4",
        )
        audio = copy_fixture(
            real_media.aac_audio,
            source_dir / "Lecture.f140.m4a",
        )
        output_dir = tmp_path / "output"
        output_dir.mkdir()
        existing = output_dir / "Lecture.mp4"
        existing.write_bytes(b"keep existing")

        processed = merge_video_audio(
            video,
            audio,
            selection=merge_selection(),
            output_dir=output_dir,
        )

        expected_path = output_dir.resolve() / "Lecture (1).mp4"
        assert processed.path == expected_path
        assert processed.operation == "merge"
        assert existing.read_bytes() == b"keep existing"
        assert video.exists()
        assert audio.exists()
        assert "mp4" in probe_format_name(expected_path)
        assert probe_streams(expected_path) == {
            ("video", "h264"),
            ("audio", "aac"),
        }
        assert {path.name for path in output_dir.iterdir()} == {
            "Lecture.mp4",
            "Lecture (1).mp4",
        }

    def test_real_corrupted_input_fails_cleanly_and_preserves_sources(
        self,
        tmp_path: Path,
        real_media: SimpleNamespace,
    ) -> None:
        source_dir = tmp_path / "source"
        source_dir.mkdir()
        corrupted = source_dir / "Broken.f137.mp4"
        corrupted.write_bytes(b"not a media file")
        video = corrupted.resolve()
        audio = copy_fixture(
            real_media.aac_audio,
            source_dir / "Broken.f140.m4a",
        )
        output_dir = tmp_path / "output"

        with pytest.raises(FFmpegExecutionError) as excinfo:
            merge_video_audio(
                video,
                audio,
                selection=merge_selection(),
                output_dir=output_dir,
            )

        error = excinfo.value
        assert error.returncode not in (None, 0)
        assert error.stderr
        assert error.command is not None
        assert error.command[0].endswith("ffmpeg")
        assert video.read_bytes() == b"not a media file"
        assert audio.exists()
        assert output_dir.exists()
        assert list(output_dir.iterdir()) == []
