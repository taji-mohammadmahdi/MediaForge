"""Real local-media integration tests for mediaforge-cli FFmpeg processing."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ._integration_helpers import (
    FFMPEG_PATH,
    FFPROBE_PATH,
    available_encoders,
    copy_fixture,
    require_tool,
    run_real_ffmpeg,
)
from mediaforge_cli import downloader as downloader_module
from mediaforge_cli.downloader import DownloadedFile, DownloadResult, download_media
from mediaforge_cli.errors import FFmpegExecutionError, OutputValidationError
from mediaforge_cli.extraction import ExtractionResult, MediaMetadata
from mediaforge_cli.ffmpeg import (
    find_ffmpeg,
    merge_video_audio,
    process_download,
    remux_media,
)
from mediaforge_cli.formats import FormatSelection, MediaFormat
from mediaforge_cli.validation import (
    ContainerProvenance,
    MetadataOutcome,
    MetadataSource,
    find_ffprobe,
    inspect_media,
    validate_media,
)

requires_real_ffmpeg = pytest.mark.skipif(
    FFMPEG_PATH is None or FFPROBE_PATH is None,
    reason="FFmpeg and FFprobe are required for real integration tests",
)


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
        (stream.get("codec_type"), stream.get("codec_name")) for stream in info.get("streams", [])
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


def install_real_content_youtube_dl(monkeypatch: pytest.MonkeyPatch, content: bytes) -> type:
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
            path = Path(self.options["outtmpl"]["default"].replace("%%", "%"))
            path.write_bytes(content)
            return {
                "format_id": format_id,
                "filepath": str(path),
                "requested_downloads": [{"format_id": format_id, "filepath": str(path)}],
            }

    monkeypatch.setattr(downloader_module, "YoutubeDL", FakeYoutubeDL)
    return FakeYoutubeDL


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
        assert Path(error.command[0]).stem == "ffmpeg"
        assert video.read_bytes() == b"not a media file"
        assert audio.exists()
        assert output_dir.exists()
        assert list(output_dir.iterdir()) == []

    def test_real_find_ffprobe_locates_installed_binary(self) -> None:
        expected = Path(require_tool(FFPROBE_PATH, "ffprobe")).resolve()

        assert find_ffprobe() == expected
        assert find_ffprobe(expected) == expected
        assert expected.is_file()

    def test_real_validation_accepts_generated_mp4_and_mkv(
        self, real_media: SimpleNamespace
    ) -> None:
        mp4_path = real_media.muxed_mp4.resolve()
        mp4_bytes = mp4_path.read_bytes()
        mp4_result = validate_media(
            mp4_path,
            expected_container="mp4",
            expect_video=True,
            expect_audio=True,
        )
        assert mp4_result.path == mp4_path
        assert mp4_result.container == "mp4"
        assert "mp4" in mp4_result.format_name.lower()
        assert mp4_result.has_video is True
        assert mp4_result.has_audio is True
        assert mp4_result.size_bytes == len(mp4_bytes) > 0
        assert mp4_result.duration is not None and mp4_result.duration > 0
        assert {stream.codec_name for stream in mp4_result.video_streams} == {"h264"}
        assert {stream.codec_name for stream in mp4_result.audio_streams} == {"aac"}

        mkv_path = real_media.muxed_mkv.resolve()
        mkv_result = validate_media(
            mkv_path,
            expected_container="mkv",
            expect_video=True,
            expect_audio=True,
        )
        assert mkv_result.path == mkv_path
        assert mkv_result.container == "mkv"
        assert "matroska" in mkv_result.format_name.lower()
        assert mkv_result.has_video is True
        assert mkv_result.has_audio is True
        assert mkv_result.size_bytes == mkv_path.stat().st_size
        inspection = inspect_media(mkv_path)
        assert inspection.container == "mkv"
        assert inspection.size_bytes == mkv_path.stat().st_size
        assert len(inspection.video_streams) == 1
        assert len(inspection.audio_streams) == 1

    def test_real_validation_checks_audio_video_expectations_and_containers(
        self, real_media: SimpleNamespace
    ) -> None:
        audio = validate_media(
            real_media.aac_audio,
            expected_container="m4a",
            expect_video=False,
            expect_audio=True,
        )
        assert audio.has_video is False
        assert audio.has_audio is True
        assert audio.video_streams == ()

        if real_media.vp9_video is not None:
            webm = validate_media(
                real_media.vp9_video,
                expected_container="webm",
                expect_video=True,
                expect_audio=False,
            )
            assert webm.has_video is True
            assert webm.has_audio is False
            assert "webm" in webm.format_name.lower()

        with pytest.raises(OutputValidationError, match="container mismatch"):
            validate_media(real_media.muxed_mp4, expected_container="mkv")
        with pytest.raises(OutputValidationError, match="missing an expected audio stream"):
            validate_media(
                real_media.h264_video,
                expect_video=True,
                expect_audio=True,
            )
        with pytest.raises(OutputValidationError, match="missing an expected video stream"):
            validate_media(
                real_media.aac_audio,
                expect_video=True,
                expect_audio=True,
            )
        with pytest.raises(OutputValidationError, match="unexpected audio stream"):
            validate_media(
                real_media.muxed_mp4,
                expect_video=True,
                expect_audio=False,
            )

    def test_real_validation_rejects_corrupt_missing_and_empty_files(self, tmp_path: Path) -> None:
        corrupt = tmp_path / "corrupt.mp4"
        corrupt.write_bytes(b"not a media file")
        empty = tmp_path / "empty.mp4"
        empty.write_bytes(b"")
        missing = tmp_path / "missing.mp4"

        with pytest.raises(FFmpegExecutionError) as excinfo:
            validate_media(corrupt)
        error = excinfo.value
        assert error.returncode not in (None, 0)
        assert error.stderr
        assert error.command is not None
        assert Path(error.command[0]).stem == "ffprobe"

        with pytest.raises(OutputValidationError, match="empty"):
            validate_media(empty)
        with pytest.raises(OutputValidationError, match="does not exist"):
            validate_media(missing)

    def test_real_process_download_noop_validates_existing_media(
        self, tmp_path: Path, real_media: SimpleNamespace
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

        processed = process_download(result, remove_sources=True)

        assert processed.path == source
        assert processed.container == "mp4"
        assert processed.operation == "none"
        assert source.exists()
        assert list(downloads.iterdir()) == [source]

    def test_real_process_download_noop_accepts_fallback_suffix_with_actual_mkv(
        self,
        tmp_path: Path,
        real_media: SimpleNamespace,
    ) -> None:
        downloads = tmp_path / "downloads"
        source = copy_fixture(
            real_media.muxed_mkv,
            downloads / "Fallback.mp4",
        )
        selection = muxed_selection()
        result = DownloadResult(
            metadata=metadata(),
            selection=selection,
            output_dir=downloads.resolve(),
            files=(
                DownloadedFile(
                    format=selection.formats[0],
                    path=source,
                    size_bytes=source.stat().st_size,
                    container=None,
                    container_provenance=ContainerProvenance.FALLBACK,
                ),
            ),
        )

        processed = process_download(result, remove_sources=True)

        assert processed.path == source
        assert processed.operation == "none"
        assert source.exists()
        assert inspect_media(source).container == "mkv"
        assert list(downloads.iterdir()) == [source]

    def test_real_process_download_legacy_provenance_misleading_suffix_fails_validation(
        self,
        tmp_path: Path,
        real_media: SimpleNamespace,
    ) -> None:
        downloads = tmp_path / "downloads"
        source = copy_fixture(
            real_media.muxed_mkv,
            downloads / "Legacy.mp4",
        )
        selection = muxed_selection()
        result = DownloadResult(
            metadata=metadata(),
            selection=selection,
            output_dir=downloads.resolve(),
            files=(
                DownloadedFile(
                    format=selection.formats[0],
                    path=source,
                    size_bytes=source.stat().st_size,
                ),
            ),
        )
        output_dir = tmp_path / "processed"

        with pytest.raises(OutputValidationError, match="container mismatch"):
            process_download(result, container="mp4", output_dir=output_dir)

        assert source.exists()
        assert inspect_media(source).container == "mkv"
        assert list(downloads.iterdir()) == [source]
        assert not output_dir.exists() or list(output_dir.iterdir()) == []

    def test_real_process_download_fallback_suffix_explicit_mp4_remuxes_mkv(
        self,
        tmp_path: Path,
        real_media: SimpleNamespace,
    ) -> None:
        downloads = tmp_path / "downloads"
        source = copy_fixture(
            real_media.muxed_mkv,
            downloads / "Fallback.mp4",
        )
        selection = muxed_selection()
        result = DownloadResult(
            metadata=metadata(),
            selection=selection,
            output_dir=downloads.resolve(),
            files=(
                DownloadedFile(
                    format=selection.formats[0],
                    path=source,
                    size_bytes=source.stat().st_size,
                    container=None,
                    container_provenance=ContainerProvenance.FALLBACK,
                ),
            ),
        )
        output_dir = tmp_path / "processed"

        processed = process_download(result, container="mp4", output_dir=output_dir)

        assert processed.operation == "remux"
        assert processed.container == "mp4"
        assert processed.path == output_dir.resolve() / "Fallback.mp4"
        assert inspect_media(processed.path).container == "mp4"
        assert inspect_media(source).container == "mkv"
        assert source.exists()
        assert list(output_dir.iterdir()) == [processed.path]

    def test_real_process_download_confirmed_matching_mp4_is_noop(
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
            files=(
                DownloadedFile(
                    format=selection.formats[0],
                    path=source,
                    size_bytes=source.stat().st_size,
                    container="mp4",
                    container_provenance=ContainerProvenance.CONFIRMED,
                ),
            ),
        )
        output_dir = tmp_path / "processed"

        processed = process_download(result, container="mp4", output_dir=output_dir)

        assert processed.operation == "none"
        assert processed.container == "mp4"
        assert processed.path == source
        assert source.exists()
        assert list(downloads.iterdir()) == [source]
        assert not output_dir.exists()

    def test_real_process_download_confirmed_differing_mkv_remuxes_mp4(
        self,
        tmp_path: Path,
        real_media: SimpleNamespace,
    ) -> None:
        downloads = tmp_path / "downloads"
        source = copy_fixture(
            real_media.muxed_mkv,
            downloads / "Recording.mkv",
        )
        selection = muxed_selection()
        result = DownloadResult(
            metadata=metadata(),
            selection=selection,
            output_dir=downloads.resolve(),
            files=(
                DownloadedFile(
                    format=selection.formats[0],
                    path=source,
                    size_bytes=source.stat().st_size,
                    container="mkv",
                    container_provenance=ContainerProvenance.CONFIRMED,
                ),
            ),
        )
        output_dir = tmp_path / "processed"

        processed = process_download(result, container="mp4", output_dir=output_dir)

        assert processed.operation == "remux"
        assert processed.container == "mp4"
        assert processed.path == output_dir.resolve() / "Recording.mp4"
        assert inspect_media(processed.path).container == "mp4"
        assert inspect_media(source).container == "mkv"
        assert source.exists()

    def test_real_process_download_unknown_provenance_remuxes_when_actual_differs(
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
            files=(
                DownloadedFile(
                    format=selection.formats[0],
                    path=source,
                    size_bytes=source.stat().st_size,
                    container=None,
                    container_provenance=ContainerProvenance.UNKNOWN,
                ),
            ),
        )
        output_dir = tmp_path / "processed"

        processed = process_download(result, container="mkv", output_dir=output_dir)

        assert processed.operation == "remux"
        assert processed.container == "mkv"
        assert processed.path == output_dir.resolve() / "Recording.mkv"
        assert inspect_media(processed.path).container == "mkv"
        assert inspect_media(source).container == "mp4"
        assert source.exists()

    def test_real_download_validation_accepts_generated_media(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        real_media: SimpleNamespace,
    ) -> None:
        content = real_media.muxed_mp4.read_bytes()
        install_real_content_youtube_dl(monkeypatch, content)
        video_format = MediaFormat(
            format_id="18",
            ext="mp4",
            width=64,
            height=48,
            vcodec="avc1",
            acodec="mp4a",
        )
        extraction = ExtractionResult(
            metadata=MediaMetadata(
                source_url="https://example.com/watch?v=abc123",
                title="Real Download",
                id="abc123",
            ),
            formats=(video_format,),
        )
        selection = FormatSelection(video=video_format)
        output_dir = tmp_path / "downloads"

        result = download_media(extraction, selection, output_dir=output_dir)

        expected_path = output_dir.resolve() / "Real Download.mp4"
        assert result.completed is True
        assert result.paths == (expected_path,)
        assert expected_path.read_bytes() == content
        validation = validate_media(
            expected_path,
            expected_container="mp4",
            expect_video=True,
            expect_audio=True,
        )
        assert validation.has_video is True
        assert validation.has_audio is True

    def test_real_download_video_mp4_with_extractor_m4a_publishes_mp4(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        real_media: SimpleNamespace,
    ) -> None:
        content = real_media.muxed_mp4.read_bytes()
        install_real_content_youtube_dl(monkeypatch, content)
        video_format = MediaFormat(
            format_id="18",
            ext="m4a",
            width=64,
            height=48,
            vcodec="avc1",
            acodec="mp4a",
        )
        extraction = ExtractionResult(
            metadata=MediaMetadata(
                source_url="https://example.com/watch?v=abc123",
                title="Video With M4A Metadata",
                id="abc123",
            ),
            formats=(video_format,),
        )
        selection = FormatSelection(video=video_format)

        result = download_media(extraction, selection, output_dir=tmp_path / "downloads")

        expected_path = tmp_path.resolve() / "downloads" / "Video With M4A Metadata.mp4"
        assert result.primary_path == expected_path
        assert expected_path.read_bytes() == content
        assert result.files[0].container == "mp4"
        assert result.files[0].container_provenance is ContainerProvenance.CONFIRMED

    def test_real_download_audio_only_mp4_with_extractor_m4a_retains_m4a(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        real_media: SimpleNamespace,
    ) -> None:
        content = real_media.aac_audio.read_bytes()
        install_real_content_youtube_dl(monkeypatch, content)
        audio_format = MediaFormat(
            format_id="140",
            ext="m4a",
            vcodec="none",
            acodec="mp4a",
            abr=64,
        )
        extraction = ExtractionResult(
            metadata=MediaMetadata(
                source_url="https://example.com/watch?v=abc123",
                title="Audio With M4A Metadata",
                id="abc123",
            ),
            formats=(audio_format,),
        )
        selection = FormatSelection(audio=audio_format)

        result = download_media(extraction, selection, output_dir=tmp_path / "downloads")

        expected_path = tmp_path.resolve() / "downloads" / "Audio With M4A Metadata.m4a"
        assert result.primary_path == expected_path
        assert expected_path.read_bytes() == content
        assert result.files[0].container == "mp4"
        assert result.files[0].container_provenance is ContainerProvenance.CONFIRMED

    def test_real_download_matroska_with_extractor_webm_publishes_mkv(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        real_media: SimpleNamespace,
    ) -> None:
        content = real_media.muxed_mkv.read_bytes()
        install_real_content_youtube_dl(monkeypatch, content)
        video_format = MediaFormat(
            format_id="18",
            ext="webm",
            width=64,
            height=48,
            vcodec="avc1",
            acodec="mp4a",
        )
        extraction = ExtractionResult(
            metadata=MediaMetadata(
                source_url="https://example.com/watch?v=abc123",
                title="Matroska With WebM Metadata",
                id="abc123",
            ),
            formats=(video_format,),
        )
        selection = FormatSelection(video=video_format)

        result = download_media(extraction, selection, output_dir=tmp_path / "downloads")

        expected_path = tmp_path.resolve() / "downloads" / "Matroska With WebM Metadata.mkv"
        assert result.primary_path == expected_path
        assert expected_path.read_bytes() == content
        assert result.files[0].container == "mkv"
        assert result.files[0].container_provenance is ContainerProvenance.CONFIRMED

    def test_real_download_webm_with_webm_compatible_layout_retains_webm(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        real_media: SimpleNamespace,
    ) -> None:
        if real_media.vp9_video is None:
            pytest.skip("FFmpeg encoder libvpx-vp9 is required for a real WebM fixture")
        content = real_media.vp9_video.read_bytes()
        install_real_content_youtube_dl(monkeypatch, content)
        video_format = MediaFormat(
            format_id="251",
            ext="webm",
            width=64,
            height=48,
            vcodec="vp9",
            acodec="none",
        )
        extraction = ExtractionResult(
            metadata=MediaMetadata(
                source_url="https://example.com/watch?v=abc123",
                title="WebM With WebM Metadata",
                id="abc123",
            ),
            formats=(video_format,),
        )
        selection = FormatSelection(video=video_format)

        result = download_media(extraction, selection, output_dir=tmp_path / "downloads")

        expected_path = tmp_path.resolve() / "downloads" / "WebM With WebM Metadata.webm"
        assert result.primary_path == expected_path
        assert expected_path.read_bytes() == content
        assert result.files[0].container == "mkv"
        assert result.files[0].container_provenance is ContainerProvenance.CONFIRMED

    def test_real_download_incompatible_multistream_webm_publishes_mkv(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        real_media: SimpleNamespace,
    ) -> None:
        if real_media.vp9_video is None or real_media.opus_audio is None:
            pytest.skip("FFmpeg encoders libvpx-vp9 and libopus are required for WebM")
        fixture = tmp_path / "incompatible-multistream.mkv"
        run_real_ffmpeg(
            [
                "-i",
                str(real_media.vp9_video),
                "-i",
                str(real_media.opus_audio),
                "-i",
                str(real_media.h264_video),
                "-i",
                str(real_media.aac_audio),
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
                "-map",
                "2:v:0",
                "-map",
                "3:a:0",
                "-c",
                "copy",
                "-f",
                "matroska",
                str(fixture),
            ]
        )
        content = fixture.read_bytes()
        install_real_content_youtube_dl(monkeypatch, content)
        video_format = MediaFormat(
            format_id="18",
            ext="webm",
            width=64,
            height=48,
            vcodec="vp9",
            acodec="opus",
        )
        extraction = ExtractionResult(
            metadata=MediaMetadata(
                source_url="https://example.com/watch?v=abc123",
                title="Multi Stream WebM",
                id="abc123",
            ),
            formats=(video_format,),
        )
        selection = FormatSelection(video=video_format)
        output_dir = tmp_path / "downloads"

        result = download_media(extraction, selection, output_dir=output_dir)

        expected_path = output_dir.resolve() / "Multi Stream WebM.mkv"
        assert result.primary_path == expected_path
        assert result.files[0].container == "mkv"
        assert result.files[0].container_provenance is ContainerProvenance.CONFIRMED
        assert not expected_path.with_suffix(".webm").exists()
        info = inspect_media(expected_path)
        assert len(info.video_streams) == 2
        assert len(info.audio_streams) == 2
        assert {stream.codec_name for stream in info.video_streams} == {"vp9", "h264"}
        assert {stream.codec_name for stream in info.audio_streams} == {"opus", "aac"}

    def test_real_download_with_extractor_stream_difference_publishes_with_diagnostic(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        real_media: SimpleNamespace,
    ) -> None:
        content = real_media.aac_audio.read_bytes()
        install_real_content_youtube_dl(monkeypatch, content)
        video_format = MediaFormat(
            format_id="18",
            ext="mp4",
            width=64,
            height=48,
            vcodec="avc1",
            acodec="mp4a",
        )
        extraction = ExtractionResult(
            metadata=MediaMetadata(
                source_url="https://example.com/watch?v=abc123",
                title="Extractor Stream Difference",
                id="abc123",
            ),
            formats=(video_format,),
        )
        selection = FormatSelection(video=video_format)
        output_dir = tmp_path / "downloads"

        result = download_media(extraction, selection, output_dir=output_dir)

        expected_path = output_dir.resolve() / "Extractor Stream Difference.mp4"
        assert result.completed is True
        assert result.paths == (expected_path,)
        assert expected_path.read_bytes() == content
        assert [entry.name for entry in output_dir.iterdir()] == [expected_path.name]
        checks = {check.stream: check for check in result.stream_presence_checks}
        assert checks["video"].outcome is MetadataOutcome.DIFFERENT
        assert checks["video"].expected_present is True
        assert checks["video"].actual_present is False
        assert checks["video"].source is MetadataSource.FORMAT
        assert checks["audio"].outcome is MetadataOutcome.MATCH
        assert checks["audio"].expected_present is True
        assert checks["audio"].actual_present is True
        assert checks["audio"].source is MetadataSource.FORMAT

    def test_real_download_validation_rejects_invalid_media_and_cleans_up(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        install_real_content_youtube_dl(monkeypatch, b"not actual media bytes")
        video_format = MediaFormat(
            format_id="18",
            ext="mp4",
            width=64,
            height=48,
            vcodec="avc1",
            acodec="mp4a",
        )
        extraction = ExtractionResult(
            metadata=MediaMetadata(
                source_url="https://example.com/watch?v=abc123",
                title="Invalid Download",
                id="abc123",
            ),
            formats=(video_format,),
        )
        selection = FormatSelection(video=video_format)
        output_dir = tmp_path / "downloads"

        with pytest.raises(FFmpegExecutionError) as excinfo:
            download_media(extraction, selection, output_dir=output_dir)

        assert excinfo.value.returncode not in (None, 0)
        assert output_dir.exists()
        assert list(output_dir.iterdir()) == []
