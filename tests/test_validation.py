"""Tests for FFprobe inspection, validation, and workflow integration."""

from __future__ import annotations

import errno
import json
import subprocess
import tempfile
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

import pytest

from mediaforge_cli import downloader as downloader_module
from mediaforge_cli import ffmpeg as ffmpeg_module
from mediaforge_cli import validation as validation_module
from mediaforge_cli.downloader import (
    DownloadResult,
    DownloadedFile,
    download_media,
)
from mediaforge_cli.duration import DurationExactness, DurationReference, DurationSource
from mediaforge_cli.errors import (
    DiskSpaceError,
    DownloadError,
    FFmpegExecutionError,
    FFmpegNotFoundError,
    OutputValidationError,
    PermissionDeniedError,
)
from mediaforge_cli.extraction import ExtractionResult, MediaMetadata
from mediaforge_cli.ffmpeg import merge_video_audio, process_download, remux_media
from mediaforge_cli.formats import (
    MediaFormat,
    select_formats_by_id,
)
from mediaforge_cli.validation import (
    CodecCheck,
    ContainerProvenance,
    MediaInspection,
    MediaStream,
    MetadataExpectations,
    MetadataOutcome,
    MetadataSource,
    ResolutionCheck,
    StreamPresenceCheck,
    ValidatedMedia,
    find_ffprobe,
    inspect_media,
    validate_media,
)

VALID_URL = "https://example.com/watch?v=abc123"
FAKE_FFPROBE = Path("/fake/tools/ffprobe")
WEBPAGE_REFERENCE = DurationReference(
    12.5,
    source=DurationSource.WEBPAGE,
    exactness=DurationExactness.APPROXIMATE,
)
FAKE_FFMPEG = Path("/fake/tools/ffmpeg")
MP4_FORMAT_NAME = "mov,mp4,m4a,3gp,3g2,mj2"
MKV_FORMAT_NAME = "matroska,webm"


def make_file(path: Path, content: bytes = b"media bytes") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path.resolve()


def video_stream(
    index: int = 0,
    *,
    codec_name: str = "h264",
    **extra: Any,
) -> dict[str, Any]:
    stream: dict[str, Any] = {
        "index": index,
        "codec_type": "video",
        "codec_name": codec_name,
        "codec_long_name": "H.264 / AVC",
        "width": 1920,
        "height": 1080,
        "pix_fmt": "yuv420p",
        "duration": "10.0",
    }
    stream.update(extra)
    return stream


def audio_stream(
    index: int = 1,
    *,
    codec_name: str = "aac",
    **extra: Any,
) -> dict[str, Any]:
    stream: dict[str, Any] = {
        "index": index,
        "codec_type": "audio",
        "codec_name": codec_name,
        "codec_long_name": "AAC",
        "sample_rate": "48000",
        "channels": 2,
        "duration": "10.0",
    }
    stream.update(extra)
    return stream


def probe_payload(
    *,
    format_name: str = MP4_FORMAT_NAME,
    format_long_name: Any = "QuickTime / MOV",
    duration: Any = "12.5",
    streams: list[Any] | None = None,
    **format_extra: Any,
) -> dict[str, Any]:
    if streams is None:
        streams = [video_stream(0), audio_stream(1)]
    format_info: dict[str, Any] = {
        "format_name": format_name,
        "format_long_name": format_long_name,
    }
    if duration is not None:
        format_info["duration"] = duration
    format_info.update(format_extra)
    return {"format": format_info, "streams": streams}


class FakeFFprobe:
    def __init__(self) -> None:
        self.executables: list[object] = []
        self.commands: list[list[str]] = []
        self.options: list[dict[str, Any]] = []
        self.stdout = ""
        self.stderr = ""
        self.returncode = 0
        self.error: BaseException | None = None

    def find(self, executable: object = None) -> Path:
        self.executables.append(executable)
        return FAKE_FFPROBE

    def run(self, command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        command_list = list(command)
        self.commands.append(command_list)
        self.options.append(kwargs)
        if self.error is not None:
            raise self.error
        return subprocess.CompletedProcess(
            command_list,
            self.returncode,
            stdout=self.stdout,
            stderr=self.stderr,
        )

    def set_payload(self, payload: object) -> None:
        self.stdout = json.dumps(payload)
        self.stderr = ""
        self.returncode = 0
        self.error = None

    def set_failure(
        self,
        *,
        returncode: int = 1,
        stdout: str = "",
        stderr: str = "",
    ) -> None:
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode
        self.error = None


@pytest.fixture
def mock_ffprobe(monkeypatch: pytest.MonkeyPatch) -> FakeFFprobe:
    fake = FakeFFprobe()
    monkeypatch.setattr(validation_module, "find_ffprobe", fake.find)
    monkeypatch.setattr(validation_module.subprocess, "run", fake.run)
    return fake


class FakeDownloaderProbe:
    def __init__(self) -> None:
        self.searched: list[object] = []
        self.calls: list[dict[str, Any]] = []
        self.error: BaseException | None = None
        self.on_validate: Callable[[Path, dict[str, Any]], None] | None = None

    def find(self, executable: object = None) -> Path:
        self.searched.append(executable)
        return FAKE_FFPROBE

    def validate(self, path: object, **kwargs: Any) -> object:
        resolved = Path(path)
        self.calls.append(
            {
                "path": resolved,
                "kwargs": kwargs,
                "existed": resolved.is_file(),
            }
        )
        if self.on_validate is not None:
            self.on_validate(resolved, kwargs)
        if self.error is not None:
            raise self.error
        suffix = resolved.suffix.lstrip(".").lower()
        container = {
            "mp4": "mp4",
            "m4a": "mp4",
            "mov": "mp4",
            "mkv": "mkv",
            "webm": "mkv",
            "ts": "mpegts",
        }.get(suffix, suffix or None)
        if container == "mp4":
            format_name = "mov,mp4,m4a,3gp,3g2,mj2"
        elif container in ("mkv", "webm"):
            format_name = "matroska,webm"
        else:
            format_name = container
        if suffix in ("m4a", "m4b"):
            has_video, has_audio = False, True
            video_codec, audio_codec = None, "aac"
        elif suffix == "webm":
            has_video, has_audio = True, True
            video_codec, audio_codec = "vp9", "opus"
        else:
            has_video, has_audio = True, True
            video_codec, audio_codec = "h264", "aac"
        return SimpleNamespace(
            duration_check=None,
            stream_check=None,
            container_timeline_check=None,
            resolution_check=None,
            codec_checks=(),
            stream_presence_checks=(),
            inspection=SimpleNamespace(
                container=container,
                format_name=format_name,
                has_video=has_video,
                has_audio=has_audio,
                video_codec=video_codec,
                audio_codec=audio_codec,
            ),
        )


@pytest.fixture
def downloader_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> FakeDownloaderProbe:
    probe = FakeDownloaderProbe()
    monkeypatch.setattr(downloader_module, "find_ffprobe", probe.find)
    monkeypatch.setattr(downloader_module, "validate_media", probe.validate)
    return probe


@pytest.fixture
def fake_download(monkeypatch: pytest.MonkeyPatch):
    class FakeYoutubeDL:
        instances: list[FakeYoutubeDL] = []
        files: dict[str, tuple[bytes, str]] = {}

        def __init__(self, options: dict[str, Any]) -> None:
            self.options = options
            type(self).instances.append(self)

        def __enter__(self) -> FakeYoutubeDL:
            return self

        def __exit__(self, *args: object) -> bool:
            return False

        def extract_info(self, url: str, download: bool = True) -> dict[str, Any]:
            format_id = self.options["format"]
            content, extension = type(self).files[format_id]
            template = self.options["outtmpl"]["default"]
            if template.endswith("%(ext)s"):
                output = Path(template[: -len("%(ext)s")].replace("%%", "%") + extension)
            else:
                output = Path(template.replace("%%", "%"))
            output.write_bytes(content)
            return {
                "id": "abc123",
                "format_id": format_id,
                "filepath": str(output),
                "requested_downloads": [
                    {
                        "format_id": format_id,
                        "filepath": str(output),
                    }
                ],
            }

    monkeypatch.setattr(downloader_module, "YoutubeDL", FakeYoutubeDL)

    def configure(
        files: dict[str, tuple[bytes, str]],
    ) -> type[FakeYoutubeDL]:
        FakeYoutubeDL.instances = []
        FakeYoutubeDL.files = dict(files)
        return FakeYoutubeDL

    return configure


def make_extraction() -> ExtractionResult:
    return ExtractionResult(
        metadata=MediaMetadata(
            source_url=VALID_URL,
            title="Download Validation",
            id="abc123",
            uploader="Example Uploader",
            duration=12.5,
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
                abr=128,
            ),
        ),
    )


def make_single_download(
    directory: Path,
    filename: str,
    spec: str = "18",
) -> tuple[DownloadResult, Path]:
    extraction = make_extraction()
    selection = select_formats_by_id(extraction.formats, spec)
    source = make_file(directory / filename, b"downloaded source bytes")
    fmt = selection.formats[0]
    result = DownloadResult(
        metadata=extraction.metadata,
        selection=selection,
        output_dir=directory.resolve(),
        files=(
            DownloadedFile(
                format=fmt,
                path=source,
                size_bytes=source.stat().st_size,
            ),
        ),
    )
    return result, source


def make_merge_download(directory: Path) -> tuple[DownloadResult, Path, Path]:
    extraction = make_extraction()
    selection = select_formats_by_id(extraction.formats, "137+140")
    video = make_file(directory / "Episode.f137.mp4", b"video source bytes")
    audio = make_file(directory / "Episode.f140.m4a", b"audio source bytes")
    video_format, audio_format = selection.formats
    result = DownloadResult(
        metadata=extraction.metadata,
        selection=selection,
        output_dir=directory.resolve(),
        files=(
            DownloadedFile(
                format=video_format,
                path=video,
                size_bytes=video.stat().st_size,
            ),
            DownloadedFile(
                format=audio_format,
                path=audio,
                size_bytes=audio.stat().st_size,
            ),
        ),
    )
    return result, video, audio


def inspection_with_container(
    container: str | None,
    format_name: str | None,
) -> SimpleNamespace:
    return SimpleNamespace(
        has_video=True,
        has_audio=True,
        video_streams=(object(),),
        audio_streams=(object(),),
        container=container,
        format_name=format_name,
    )


class FakeWorkflow:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.find_calls: list[object] = []
        self.commands: list[list[str]] = []
        self.run_options: list[dict[str, Any]] = []
        self.inspect_calls: list[tuple[Path, dict[str, Any]]] = []
        self.validate_calls: list[tuple[Path, dict[str, Any]]] = []
        self.content = b"processed media bytes"
        self.validation_error: BaseException | None = None
        self.inspection_error: BaseException | None = None
        self.on_validate: Callable[[Path, dict[str, Any]], None] | None = None
        self.source_inspection = SimpleNamespace(
            has_video=True,
            has_audio=True,
            video_streams=(object(),),
            audio_streams=(object(),),
        )
        self.validated_media = SimpleNamespace(
            has_video=True,
            has_audio=True,
            video_streams=self.source_inspection.video_streams,
            audio_streams=self.source_inspection.audio_streams,
            size_bytes=len(self.content),
            duration_check=None,
            stream_check=None,
            container_timeline_check=None,
            resolution_check=None,
            codec_checks=(),
            stream_presence_checks=(),
        )
        monkeypatch.setattr(ffmpeg_module, "find_ffmpeg", self._find)
        monkeypatch.setattr(ffmpeg_module.subprocess, "run", self._run)
        monkeypatch.setattr(ffmpeg_module, "validate_media", self._validate)
        monkeypatch.setattr(ffmpeg_module, "inspect_media", self._inspect)

    def _find(self, executable: object = None) -> Path:
        self.find_calls.append(executable)
        return FAKE_FFMPEG

    def _run(self, command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        command_list = list(command)
        self.commands.append(command_list)
        self.run_options.append(kwargs)
        Path(command_list[-1]).write_bytes(self.content)
        return subprocess.CompletedProcess(command_list, 0, stdout="", stderr="")

    def _inspect(self, path: object, **kwargs: Any) -> object:
        source = Path(path)
        self.inspect_calls.append((source, kwargs))
        if self.inspection_error is not None:
            raise self.inspection_error
        return self.source_inspection

    def _validate(self, path: object, **kwargs: Any) -> object:
        resolved = Path(path)
        self.validate_calls.append((resolved, kwargs))
        if self.on_validate is not None:
            self.on_validate(resolved, kwargs)
        if self.validation_error is not None:
            raise self.validation_error
        return self.validated_media


@pytest.fixture
def workflow(monkeypatch: pytest.MonkeyPatch) -> FakeWorkflow:
    return FakeWorkflow(monkeypatch)


class TestFindFFprobe:
    def test_default_searches_for_ffprobe_on_path(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        executable = make_file(tmp_path / "bin" / "ffprobe", b"binary")
        requested: list[str] = []

        def which(name: str) -> str:
            requested.append(name)
            return str(executable)

        monkeypatch.setattr(validation_module.shutil, "which", which)

        assert find_ffprobe() == executable
        assert requested == ["ffprobe"]

    @pytest.mark.parametrize("as_path", [False, True])
    def test_explicit_executable_is_located(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        as_path: bool,
    ) -> None:
        executable = make_file(tmp_path / "custom-ffprobe", b"binary")
        requested: list[str] = []

        def which(name: str) -> str:
            requested.append(name)
            return str(executable)

        monkeypatch.setattr(validation_module.shutil, "which", which)
        value: object = executable if as_path else str(executable)

        assert find_ffprobe(value) == executable
        assert requested == [str(executable)]

    @pytest.mark.parametrize("value", [123, object(), b"ffprobe", ["ffprobe"]])
    def test_rejects_non_string_executable(self, value: object) -> None:
        with pytest.raises(TypeError, match="ffprobe executable"):
            find_ffprobe(value)

    @pytest.mark.parametrize("value", ["", "   ", "\t"])
    def test_rejects_empty_executable(self, monkeypatch: pytest.MonkeyPatch, value: str) -> None:
        def fail_which(name: str) -> str:
            raise AssertionError("shutil.which must not be called")

        monkeypatch.setattr(validation_module.shutil, "which", fail_which)

        with pytest.raises(FFmpegNotFoundError, match="empty"):
            find_ffprobe(value)

    def test_missing_executable_raises_not_found(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(validation_module.shutil, "which", lambda name: None)

        with pytest.raises(FFmpegNotFoundError, match="not found"):
            find_ffprobe("missing-ffprobe")

    def test_non_file_result_raises_not_found(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(
            validation_module.shutil,
            "which",
            lambda name: str(tmp_path),
        )

        with pytest.raises(FFmpegNotFoundError, match="not a file"):
            find_ffprobe()


class TestInspectMediaInput:
    @pytest.mark.parametrize("value", [None, 123, b"file.mp4", object()])
    def test_rejects_invalid_path_type(self, value: object) -> None:
        with pytest.raises(TypeError, match="path must be"):
            inspect_media(value)  # type: ignore[arg-type]

    @pytest.mark.parametrize("timeout", [True, "5", object()])
    def test_rejects_non_numeric_timeout(self, tmp_path: Path, timeout: object) -> None:
        path = make_file(tmp_path / "media.mp4")

        with pytest.raises(TypeError, match="timeout"):
            inspect_media(path, timeout=timeout)  # type: ignore[arg-type]

    @pytest.mark.parametrize("timeout", [0, -1, float("nan"), float("inf")])
    def test_rejects_invalid_timeout_value(self, tmp_path: Path, timeout: float) -> None:
        path = make_file(tmp_path / "media.mp4")

        with pytest.raises(ValueError, match="timeout"):
            inspect_media(path, timeout=timeout)

    def test_rejects_missing_file(self, mock_ffprobe: FakeFFprobe, tmp_path: Path) -> None:
        path = tmp_path / "missing.mp4"

        with pytest.raises(OutputValidationError, match="does not exist"):
            inspect_media(path)

        assert mock_ffprobe.commands == []

    def test_rejects_directory(self, mock_ffprobe: FakeFFprobe, tmp_path: Path) -> None:
        directory = tmp_path / "directory.mp4"
        directory.mkdir()

        with pytest.raises(OutputValidationError, match="not a regular file"):
            inspect_media(directory)

        assert mock_ffprobe.commands == []

    def test_rejects_symbolic_link(self, mock_ffprobe: FakeFFprobe, tmp_path: Path) -> None:
        target = make_file(tmp_path / "target.mp4")
        link = tmp_path / "link.mp4"
        try:
            link.symlink_to(target)
        except OSError:
            pytest.skip("Symbolic links are not supported")

        with pytest.raises(OutputValidationError, match="symbolic link"):
            inspect_media(link)

        assert mock_ffprobe.commands == []

    def test_rejects_empty_file(self, mock_ffprobe: FakeFFprobe, tmp_path: Path) -> None:
        path = make_file(tmp_path / "empty.mp4", b"")

        with pytest.raises(OutputValidationError, match="empty"):
            inspect_media(path)

        assert mock_ffprobe.commands == []

    def test_rejects_unreadable_file(
        self,
        monkeypatch: pytest.MonkeyPatch,
        mock_ffprobe: FakeFFprobe,
        tmp_path: Path,
    ) -> None:
        path = make_file(tmp_path / "unreadable.mp4")
        monkeypatch.setattr(validation_module.os, "access", lambda target, mode: False)

        with pytest.raises(PermissionDeniedError, match="not readable"):
            inspect_media(path)

        assert mock_ffprobe.commands == []


class TestInspectMediaExecution:
    def test_runs_ffprobe_and_parses_structured_metadata(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4", b"media content")
        payload = probe_payload(
            duration="12.5",
            streams=[
                video_stream(
                    0,
                    codec_long_name="H.264 / AVC",
                    width="1920",
                    height=1080,
                    duration="10.0",
                ),
                audio_stream(
                    1,
                    codec_long_name="AAC",
                    sample_rate="48000",
                    channels=2,
                    duration=10.5,
                ),
                {
                    "index": 2,
                    "codec_type": "subtitle",
                    "codec_name": "mov_text",
                },
                {
                    "index": 3,
                    "codec_type": "audio",
                    "codec_name": "mp3",
                    "sample_rate": "N/A",
                    "channels": -1,
                    "duration": "N/A",
                },
                {
                    "index": 4,
                    "codec_type": "video",
                    "codec_name": "mjpeg",
                    "width": 500,
                    "height": 500,
                    "disposition": {"attached_pic": 1},
                },
            ],
        )
        mock_ffprobe.set_payload(payload)

        inspection = inspect_media(path, timeout=2.5)

        assert isinstance(inspection, MediaInspection)
        assert inspection.path == path
        assert inspection.format_name == MP4_FORMAT_NAME
        assert inspection.format_names == (
            "mov",
            "mp4",
            "m4a",
            "3gp",
            "3g2",
            "mj2",
        )
        assert inspection.format_long_name == "QuickTime / MOV"
        assert inspection.container == "mp4"
        assert inspection.duration == 12.5
        assert inspection.size_bytes == len(b"media content")
        assert len(inspection.streams) == 5
        video = inspection.streams[0]
        assert video == MediaStream(
            index=0,
            codec_type="video",
            codec_name="h264",
            codec_long_name="H.264 / AVC",
            width=1920,
            height=1080,
            pix_fmt="yuv420p",
            sample_rate=None,
            channels=None,
            duration=10.0,
            attached_pic=False,
        )
        audio = inspection.streams[1]
        assert audio.sample_rate == 48000
        assert audio.channels == 2
        assert audio.duration == 10.5
        assert inspection.streams[2].is_video is False
        assert inspection.streams[2].is_audio is False
        assert inspection.streams[3].sample_rate is None
        assert inspection.streams[3].channels is None
        assert inspection.streams[3].duration is None
        assert inspection.streams[4].attached_pic is True
        assert inspection.streams[4].is_video is False
        assert [stream.index for stream in inspection.video_streams] == [0]
        assert [stream.index for stream in inspection.audio_streams] == [1, 3]
        assert inspection.has_video is True
        assert inspection.has_audio is True

        assert mock_ffprobe.executables == [None]
        assert mock_ffprobe.commands == [
            [
                str(FAKE_FFPROBE),
                "-v",
                "error",
                "-protocol_whitelist",
                "file,crypto,data",
                "-print_format",
                "json",
                "-show_format",
                "-show_streams",
                "-show_error",
                str(path),
            ]
        ]
        assert len(mock_ffprobe.options) == 1
        options = mock_ffprobe.options[0]
        assert options["stdout"] is not None
        assert options["stderr"] is not None
        assert options["text"] is True
        assert options["encoding"] == "utf-8"
        assert options["errors"] == "replace"
        assert options["timeout"] == 2.5
        assert options["check"] is False

    def test_forwards_custom_executable(self, mock_ffprobe: FakeFFprobe, tmp_path: Path) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(probe_payload())
        custom = Path("/custom/bin/ffprobe")

        inspect_media(path, ffprobe_executable=custom)

        assert mock_ffprobe.executables == [custom]
        assert mock_ffprobe.commands[0][0] == str(FAKE_FFPROBE)

    @pytest.mark.parametrize(
        ("format_name", "expected_container"),
        [
            (MP4_FORMAT_NAME, "mp4"),
            (MKV_FORMAT_NAME, "mkv"),
            ("mp3", "mp3"),
            ("mpegts", "mpegts"),
            ("ogg", "ogg"),
            (" MATROSKA , WebM ", "mkv"),
        ],
    )
    def test_detects_canonical_container(
        self,
        mock_ffprobe: FakeFFprobe,
        tmp_path: Path,
        format_name: str,
        expected_container: str,
    ) -> None:
        path = make_file(tmp_path / "media.bin")
        mock_ffprobe.set_payload(probe_payload(format_name=format_name))

        inspection = inspect_media(path)

        assert inspection.container == expected_container

    def test_ignores_invalid_optional_metadata(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "media.mp4")
        payload = {
            "format": {
                "format_name": "mp4",
                "format_long_name": 123,
                "duration": "N/A",
            },
            "streams": [
                {
                    "index": 0,
                    "codec_type": " VIDEO ",
                    "codec_name": 42,
                    "codec_long_name": [],
                    "width": "N/A",
                    "height": 0,
                    "pix_fmt": False,
                    "sample_rate": -1,
                    "channels": True,
                    "duration": "N/A",
                    "disposition": {"attached_pic": "0"},
                }
            ],
        }
        mock_ffprobe.set_payload(payload)

        inspection = inspect_media(path)

        assert inspection.duration is None
        assert inspection.format_long_name is None
        stream = inspection.streams[0]
        assert stream.codec_type == "video"
        assert stream.codec_name is None
        assert stream.codec_long_name is None
        assert stream.width is None
        assert stream.height is None
        assert stream.pix_fmt is None
        assert stream.sample_rate is None
        assert stream.channels is None
        assert stream.duration is None
        assert stream.attached_pic is False
        assert stream.is_video is True

    def test_accepts_audio_only_media(self, mock_ffprobe: FakeFFprobe, tmp_path: Path) -> None:
        path = make_file(tmp_path / "audio.m4a")
        mock_ffprobe.set_payload(probe_payload(streams=[audio_stream(0)]))

        inspection = inspect_media(path)

        assert inspection.has_video is False
        assert inspection.has_audio is True
        assert inspection.video_streams == ()
        assert len(inspection.audio_streams) == 1

    def test_accepts_video_only_media(self, mock_ffprobe: FakeFFprobe, tmp_path: Path) -> None:
        path = make_file(tmp_path / "video.mp4")
        mock_ffprobe.set_payload(probe_payload(streams=[video_stream(0)], duration=None))

        inspection = inspect_media(path)

        assert inspection.has_video is True
        assert inspection.has_audio is False
        assert inspection.duration is None


class TestInspectMediaFailures:
    def test_timeout_raises_execution_error_with_context(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        timeout_error = subprocess.TimeoutExpired(
            ["ffprobe"],
            2.5,
            output=b"partial output",
            stderr=b"probe timed out",
        )
        mock_ffprobe.error = timeout_error

        with pytest.raises(FFmpegExecutionError, match="timed out after 2.5") as excinfo:
            inspect_media(path, timeout=2.5)

        error = excinfo.value
        assert error.__cause__ is timeout_error
        assert error.returncode is None
        assert error.stderr == "probe timed out"
        assert error.command is not None
        assert error.command[0] == str(FAKE_FFPROBE)
        assert "probe timed out" in str(error)

    def test_timeout_without_diagnostic_still_reports_duration(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.error = subprocess.TimeoutExpired(["ffprobe"], 1)

        with pytest.raises(FFmpegExecutionError, match="timed out after 1"):
            inspect_media(path, timeout=1)

    def test_missing_executable_at_execution_time(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.error = FileNotFoundError("ffprobe")

        with pytest.raises(FFmpegNotFoundError, match="could not be started"):
            inspect_media(path)

    @pytest.mark.parametrize(
        "error",
        [
            PermissionError(errno.EACCES, "denied"),
            OSError(errno.EPERM, "not permitted"),
        ],
    )
    def test_permission_errors_while_starting_probe(
        self,
        mock_ffprobe: FakeFFprobe,
        tmp_path: Path,
        error: OSError,
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.error = error

        with pytest.raises(PermissionDeniedError):
            inspect_media(path)

    def test_disk_space_error_while_starting_probe(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.error = OSError(errno.ENOSPC, "No space left")

        with pytest.raises(DiskSpaceError, match="Unable to execute FFprobe"):
            inspect_media(path)

    def test_other_os_error_becomes_execution_error(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.error = OSError(errno.EIO, "Input/output error")

        with pytest.raises(FFmpegExecutionError, match="Unable to execute FFprobe"):
            inspect_media(path)

    def test_nonzero_exit_raises_execution_error_with_cleaned_diagnostic(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "corrupt.mp4")
        raw_stderr = "\x1b[31mInvalid data found\x1b[0m\n\nwhen processing input"
        mock_ffprobe.set_failure(returncode=1, stderr=raw_stderr)

        with pytest.raises(FFmpegExecutionError) as excinfo:
            inspect_media(path)

        error = excinfo.value
        assert str(error) == (
            "FFprobe failed with exit code 1: Invalid data found\nwhen processing input"
        )
        assert error.returncode == 1
        assert error.stderr == raw_stderr
        assert error.command is not None
        assert error.command[-1] == str(path)

    def test_nonzero_exit_uses_stdout_when_stderr_empty(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "corrupt.mp4")
        mock_ffprobe.set_failure(returncode=2, stdout="bad media")

        with pytest.raises(FFmpegExecutionError, match="exit code 2: bad media") as excinfo:
            inspect_media(path)

        assert excinfo.value.stderr is None

    def test_permission_diagnostic_is_classified(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "blocked.mp4")
        mock_ffprobe.set_failure(returncode=1, stderr="blocked.mp4: Permission denied")

        with pytest.raises(PermissionDeniedError, match="permission error") as excinfo:
            inspect_media(path)

        assert isinstance(excinfo.value.__cause__, FFmpegExecutionError)

    def test_disk_diagnostic_is_classified(self, mock_ffprobe: FakeFFprobe, tmp_path: Path) -> None:
        path = make_file(tmp_path / "media.mp4")
        mock_ffprobe.set_failure(returncode=1, stderr="No space left on device")

        with pytest.raises(DiskSpaceError, match="disk space is insufficient"):
            inspect_media(path)

    def test_keyboard_interrupt_propagates_without_wrapping(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "media.mp4")
        mock_ffprobe.error = KeyboardInterrupt()

        with pytest.raises(KeyboardInterrupt):
            inspect_media(path)

    @pytest.mark.parametrize(
        ("stdout", "match"),
        [
            ("", "no inspection output"),
            ("   \n", "no inspection output"),
            ("{not json", "malformed JSON"),
            ('"just a string"', "top-level result is not an object"),
            ("null", "top-level result is not an object"),
        ],
    )
    def test_rejects_empty_or_malformed_json(
        self,
        mock_ffprobe: FakeFFprobe,
        tmp_path: Path,
        stdout: str,
        match: str,
    ) -> None:
        path = make_file(tmp_path / "media.mp4")
        mock_ffprobe.set_failure(returncode=0, stdout=stdout)

        with pytest.raises(OutputValidationError, match=match):
            inspect_media(path)

    @pytest.mark.parametrize(
        ("payload", "match"),
        [
            ({}, r"missing or invalid 'format'"),
            ({"format": "mp4", "streams": []}, r"missing or invalid 'format'"),
            ({"format": {"format_name": ""}, "streams": []}, "format name"),
            ({"format": {"format_name": 12}, "streams": []}, "format name"),
            ({"format": {"format_name": ","}, "streams": []}, "no tokens"),
            ({"format": {"format_name": "mp4"}}, r"missing or invalid 'streams'"),
            (
                {"format": {"format_name": "mp4"}, "streams": "bad"},
                r"missing or invalid 'streams'",
            ),
            (
                {"format": {"format_name": "mp4"}, "streams": [1]},
                "stream entry is not an object",
            ),
            (
                {
                    "format": {"format_name": "mp4"},
                    "streams": [{"codec_type": "video"}],
                },
                "valid non-negative integer index",
            ),
            (
                {
                    "format": {"format_name": "mp4"},
                    "streams": [{"index": -1, "codec_type": "video"}],
                },
                "valid non-negative integer index",
            ),
            (
                {
                    "format": {"format_name": "mp4"},
                    "streams": [{"index": "0", "codec_type": "video"}],
                },
                "valid non-negative integer index",
            ),
            (
                {
                    "format": {"format_name": "mp4"},
                    "streams": [{"index": 0, "codec_type": ""}],
                },
                "valid codec_type",
            ),
            (
                {
                    "format": {"format_name": "mp4"},
                    "streams": [],
                    "error": {"code": 1, "string": "Invalid data found"},
                },
                "reported an error",
            ),
        ],
    )
    def test_rejects_invalid_probe_payload_structure(
        self,
        mock_ffprobe: FakeFFprobe,
        tmp_path: Path,
        payload: dict[str, Any],
        match: str,
    ) -> None:
        path = make_file(tmp_path / "media.mp4")
        mock_ffprobe.set_payload(payload)

        with pytest.raises(OutputValidationError, match=match):
            inspect_media(path)


class TestValidateMedia:
    def test_returns_validated_media_for_matching_output(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4", b"actual output")
        mock_ffprobe.set_payload(probe_payload())

        result = validate_media(
            path,
            expected_container="mp4",
            expect_video=True,
            expect_audio=True,
        )

        assert isinstance(result, ValidatedMedia)
        assert result.path == path
        assert result.format_name == MP4_FORMAT_NAME
        assert result.format_long_name == "QuickTime / MOV"
        assert result.container == "mp4"
        assert result.duration == 12.5
        assert result.size_bytes == len(b"actual output")
        assert len(result.streams) == 2
        assert len(result.video_streams) == 1
        assert len(result.audio_streams) == 1
        assert result.has_video is True
        assert result.has_audio is True
        assert not hasattr(result, "__dict__")
        with pytest.raises(FrozenInstanceError):
            result.inspection = result.inspection  # type: ignore[misc]

    def test_public_models_are_frozen_slots_dataclasses(self) -> None:
        stream = MediaStream(index=0, codec_type="video")
        inspection = MediaInspection(
            path=Path.cwd() / "movie.mp4",
            format_name="mp4",
            format_long_name=None,
            container="mp4",
            duration=None,
            size_bytes=10,
            streams=(stream,),
        )

        assert not hasattr(stream, "__dict__")
        assert not hasattr(inspection, "__dict__")
        with pytest.raises(FrozenInstanceError):
            stream.index = 1  # type: ignore[misc]
        with pytest.raises(FrozenInstanceError):
            inspection.container = "mkv"  # type: ignore[misc]

    @pytest.mark.parametrize(
        ("format_name", "expected_container"),
        [
            (MP4_FORMAT_NAME, "mp4"),
            (MP4_FORMAT_NAME, ".M4A"),
            (MP4_FORMAT_NAME, "mov"),
            ("m4a", "mp4"),
            (MKV_FORMAT_NAME, "mkv"),
            (MKV_FORMAT_NAME, "webm"),
            (MKV_FORMAT_NAME, "matroska"),
            ("webm", "mkv"),
            ("mpegts", "ts"),
            ("mpegts", "mts"),
            ("ogg", "opus"),
            ("mp3", "mp3"),
            ("custom", "custom"),
        ],
    )
    def test_accepts_matching_container_aliases(
        self,
        mock_ffprobe: FakeFFprobe,
        tmp_path: Path,
        format_name: str,
        expected_container: str,
    ) -> None:
        path = make_file(tmp_path / "media.bin")
        mock_ffprobe.set_payload(probe_payload(format_name=format_name))

        result = validate_media(path, expected_container=expected_container)

        assert result.path == path

    @pytest.mark.parametrize(
        ("format_name", "expected_container"),
        [
            (MP4_FORMAT_NAME, "mkv"),
            (MKV_FORMAT_NAME, "mp4"),
            (MP4_FORMAT_NAME, "avi"),
            ("mp3", "mkv"),
        ],
    )
    def test_rejects_container_mismatch(
        self,
        mock_ffprobe: FakeFFprobe,
        tmp_path: Path,
        format_name: str,
        expected_container: str,
    ) -> None:
        path = make_file(tmp_path / "media.bin")
        mock_ffprobe.set_payload(probe_payload(format_name=format_name))

        with pytest.raises(OutputValidationError, match="container mismatch") as excinfo:
            validate_media(path, expected_container=expected_container)

        message = str(excinfo.value)
        assert expected_container in message
        assert format_name in message

    def test_rejects_missing_expected_video(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "audio.m4a")
        mock_ffprobe.set_payload(probe_payload(streams=[audio_stream(0)]))

        with pytest.raises(OutputValidationError, match="missing an expected video stream"):
            validate_media(path, expect_video=True, expect_audio=True)

    def test_rejects_unexpected_video(self, mock_ffprobe: FakeFFprobe, tmp_path: Path) -> None:
        path = make_file(tmp_path / "media.mp4")
        mock_ffprobe.set_payload(probe_payload())

        with pytest.raises(OutputValidationError) as excinfo:
            validate_media(path, expect_video=False)

        assert str(excinfo.value) == (f"Output media contains an unexpected video stream: {path}")
        assert "is contains" not in str(excinfo.value)

    def test_rejects_missing_expected_audio(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "video.mp4")
        mock_ffprobe.set_payload(probe_payload(streams=[video_stream(0)]))

        with pytest.raises(OutputValidationError, match="missing an expected audio stream"):
            validate_media(path, expect_video=True, expect_audio=True)

    def test_rejects_unexpected_audio(self, mock_ffprobe: FakeFFprobe, tmp_path: Path) -> None:
        path = make_file(tmp_path / "media.mp4")
        mock_ffprobe.set_payload(probe_payload())

        with pytest.raises(OutputValidationError) as excinfo:
            validate_media(path, expect_audio=False)

        assert str(excinfo.value) == (f"Output media contains an unexpected audio stream: {path}")
        assert "is contains" not in str(excinfo.value)

    def test_audio_only_with_cover_art_satisfies_no_video_expectation(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "song.m4a")
        mock_ffprobe.set_payload(
            probe_payload(
                streams=[
                    audio_stream(0),
                    video_stream(
                        1,
                        codec_name="mjpeg",
                        disposition={"attached_pic": 1},
                    ),
                ]
            )
        )

        result = validate_media(
            path,
            expected_container="m4a",
            expect_video=False,
            expect_audio=True,
        )

        assert result.has_video is False
        assert result.has_audio is True
        assert result.video_streams == ()
        assert len(result.streams) == 2

    def test_unconstrained_validation_accepts_either_stream_layout(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "video_only.mp4")
        mock_ffprobe.set_payload(probe_payload(streams=[video_stream(0)]))

        result = validate_media(path)

        assert result.has_video is True
        assert result.has_audio is False

    def test_rejects_media_without_audio_or_video_streams(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "subtitles.mkv")
        mock_ffprobe.set_payload(
            probe_payload(
                format_name=MKV_FORMAT_NAME,
                streams=[{"index": 0, "codec_type": "subtitle", "codec_name": "srt"}],
            )
        )

        assert inspect_media(path).has_video is False
        assert inspect_media(path).has_audio is False
        with pytest.raises(OutputValidationError, match="no audio or video streams"):
            validate_media(path)

    def test_rejects_media_without_streams_even_if_both_expected_absent(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "attachment.mkv")
        mock_ffprobe.set_payload(
            probe_payload(
                format_name=MKV_FORMAT_NAME,
                streams=[{"index": 0, "codec_type": "attachment", "codec_name": None}],
            )
        )

        with pytest.raises(OutputValidationError, match="no audio or video streams"):
            validate_media(path, expect_video=False, expect_audio=False)

    @pytest.mark.parametrize("value", [123, b"mp4", object()])
    def test_rejects_invalid_expected_container_type(
        self,
        mock_ffprobe: FakeFFprobe,
        tmp_path: Path,
        value: object,
    ) -> None:
        path = make_file(tmp_path / "media.mp4")

        with pytest.raises(TypeError, match="expected_container"):
            validate_media(path, expected_container=value)  # type: ignore[arg-type]

        assert mock_ffprobe.commands == []

    @pytest.mark.parametrize("value", ["", "   ", "."])
    def test_rejects_empty_expected_container(
        self,
        mock_ffprobe: FakeFFprobe,
        tmp_path: Path,
        value: str,
    ) -> None:
        path = make_file(tmp_path / "media.mp4")

        with pytest.raises(ValueError, match="expected_container"):
            validate_media(path, expected_container=value)

        assert mock_ffprobe.commands == []

    @pytest.mark.parametrize("name", ["expect_video", "expect_audio"])
    @pytest.mark.parametrize("value", [1, 0, "yes", object()])
    def test_rejects_invalid_stream_expectation_type(
        self,
        mock_ffprobe: FakeFFprobe,
        tmp_path: Path,
        name: str,
        value: object,
    ) -> None:
        path = make_file(tmp_path / "media.mp4")
        kwargs: dict[str, Any] = {name: value}

        with pytest.raises(TypeError, match=name):
            validate_media(path, **kwargs)

        assert mock_ffprobe.commands == []

    def test_forwards_executable_and_timeout(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "media.mp4")
        mock_ffprobe.set_payload(probe_payload())
        custom = Path("/custom/ffprobe")

        validate_media(path, ffprobe_executable=custom, timeout=4.0)

        assert mock_ffprobe.executables == [custom]
        assert mock_ffprobe.options[0]["timeout"] == 4.0


class TestDownloaderValidationIntegration:
    @pytest.mark.parametrize(
        ("spec", "files", "expected_calls"),
        [
            (
                "18",
                {"18": (b"muxed media", "mp4")},
                [
                    (
                        "mp4",
                        {
                            "duration_reference": WEBPAGE_REFERENCE,
                            "metadata_expectations": MetadataExpectations(
                                width=64,
                                height=48,
                                video_codec="avc1",
                                audio_codec="mp4a",
                                source=MetadataSource.FORMAT,
                            ),
                        },
                    )
                ],
            ),
            (
                "140",
                {"140": (b"audio media", "m4a")},
                [
                    (
                        "m4a",
                        {
                            "duration_reference": WEBPAGE_REFERENCE,
                            "metadata_expectations": MetadataExpectations(
                                video_codec="none",
                                audio_codec="mp4a",
                                source=MetadataSource.FORMAT,
                            ),
                        },
                    )
                ],
            ),
            (
                "137+140",
                {
                    "137": (b"video media", "mp4"),
                    "140": (b"audio media", "m4a"),
                },
                [
                    (
                        "mp4",
                        {
                            "duration_reference": WEBPAGE_REFERENCE,
                            "metadata_expectations": MetadataExpectations(
                                width=64,
                                height=48,
                                video_codec="avc1",
                                audio_codec="none",
                                source=MetadataSource.FORMAT,
                            ),
                        },
                    ),
                    (
                        "m4a",
                        {
                            "duration_reference": WEBPAGE_REFERENCE,
                            "metadata_expectations": MetadataExpectations(
                                video_codec="none",
                                audio_codec="mp4a",
                                source=MetadataSource.FORMAT,
                            ),
                        },
                    ),
                ],
            ),
        ],
    )
    def test_downloader_validates_every_output_with_format_expectations(
        self,
        downloader_probe: FakeDownloaderProbe,
        fake_download: Callable[[dict[str, tuple[bytes, str]]], Any],
        tmp_path: Path,
        spec: str,
        files: dict[str, tuple[bytes, str]],
        expected_calls: list[tuple[str, dict[str, Any]]],
    ) -> None:
        fake_download(files)
        extraction = make_extraction()
        selection = select_formats_by_id(extraction.formats, spec)
        custom_probe = Path("/custom/ffprobe")
        output_dir = tmp_path / "downloads"

        result = download_media(
            extraction,
            selection,
            output_dir=output_dir,
            ffprobe_executable=custom_probe,
        )

        assert result.completed is True
        assert downloader_probe.searched == [custom_probe]
        assert len(downloader_probe.calls) == len(expected_calls)
        for call, expected, output_path in zip(
            downloader_probe.calls, expected_calls, result.paths
        ):
            container, technical = expected
            validation_path = call["path"]
            assert validation_path.name == output_path.name
            assert validation_path.parent.parent.parent == output_dir.resolve()
            assert validation_path.parent.name.startswith("format-")
            assert validation_path.parent.parent.name.startswith(".mediaforge-cli-download-")
            assert call["existed"] is True
            expected_kwargs = {
                "ffprobe_executable": FAKE_FFPROBE,
                "duration_drift_limit": 30.0,
                "strict_duration_drift": False,
                "stream_duration_tolerance": 1.0,
                "strict_stream_durations": False,
            }
            expected_kwargs.update(technical)
            assert call["kwargs"] == expected_kwargs
            assert "expect_video" not in call["kwargs"]
            assert "expect_audio" not in call["kwargs"]
            assert output_path.is_file()

    def test_downloader_forwards_strict_duration_and_stream_options(
        self,
        downloader_probe: FakeDownloaderProbe,
        fake_download: Callable[[dict[str, tuple[bytes, str]]], Any],
        tmp_path: Path,
    ) -> None:
        fake_download({"18": (b"muxed media", "mp4")})
        extraction = make_extraction()
        selection = select_formats_by_id(extraction.formats, "18")

        result = download_media(
            extraction,
            selection,
            output_dir=tmp_path / "downloads",
            duration_drift_limit=12.5,
            strict_duration_drift=True,
            stream_duration_tolerance=2.5,
            strict_stream_durations=True,
        )

        assert result.completed is True
        assert len(downloader_probe.calls) == 1
        kwargs = downloader_probe.calls[0]["kwargs"]
        assert kwargs["duration_drift_limit"] == 12.5
        assert kwargs["strict_duration_drift"] is True
        assert kwargs["stream_duration_tolerance"] == 2.5
        assert kwargs["strict_stream_durations"] is True
        assert kwargs["duration_reference"] == WEBPAGE_REFERENCE
        assert result.duration_references == (WEBPAGE_REFERENCE,)

    def test_downloader_records_selected_duration_reference(
        self,
        downloader_probe: FakeDownloaderProbe,
        fake_download: Callable[[dict[str, tuple[bytes, str]]], Any],
        tmp_path: Path,
    ) -> None:
        fake_download({"18": (b"muxed media", "mp4")})
        metadata = replace(make_extraction().metadata, duration=100.0)
        formats = (
            MediaFormat(
                format_id="18",
                ext="mp4",
                vcodec="avc1",
                acodec="mp4a",
                duration=12.5,
            ),
        )
        extraction = ExtractionResult(metadata=metadata, formats=formats)
        selection = select_formats_by_id(extraction.formats, "18")
        expected_reference = DurationReference(
            12.5,
            source=DurationSource.FORMAT,
            exactness=DurationExactness.APPROXIMATE,
        )

        result = download_media(extraction, selection, output_dir=tmp_path / "downloads")

        assert downloader_probe.calls[0]["kwargs"]["duration_reference"] == expected_reference
        assert result.duration_references == (expected_reference,)

    def test_downloader_uses_unconstrained_expectations_for_unknown_codecs(
        self,
        downloader_probe: FakeDownloaderProbe,
        fake_download: Callable[[dict[str, tuple[bytes, str]]], Any],
        tmp_path: Path,
    ) -> None:
        fake_download(
            {
                "7": (b"muxed media", "mp4"),
                "8": (b"audio media", "m4a"),
            }
        )
        metadata = make_extraction().metadata
        extraction = ExtractionResult(
            metadata=metadata,
            formats=(
                MediaFormat(
                    format_id="7",
                    ext="mp4",
                    vcodec="avc1",
                    acodec=None,
                ),
                MediaFormat(
                    format_id="8",
                    ext="   ",
                    vcodec=None,
                    acodec="mp4a",
                ),
            ),
        )
        selection = select_formats_by_id(extraction.formats, "7+8")

        result = download_media(extraction, selection, output_dir=tmp_path / "downloads")

        assert result.completed is True
        assert [call["kwargs"] for call in downloader_probe.calls] == [
            {
                "ffprobe_executable": FAKE_FFPROBE,
                "duration_drift_limit": 30.0,
                "strict_duration_drift": False,
                "stream_duration_tolerance": 1.0,
                "strict_stream_durations": False,
                "duration_reference": WEBPAGE_REFERENCE,
                "metadata_expectations": MetadataExpectations(
                    video_codec="avc1",
                    source=MetadataSource.FORMAT,
                ),
            },
            {
                "ffprobe_executable": FAKE_FFPROBE,
                "duration_drift_limit": 30.0,
                "strict_duration_drift": False,
                "stream_duration_tolerance": 1.0,
                "strict_stream_durations": False,
                "duration_reference": WEBPAGE_REFERENCE,
                "metadata_expectations": MetadataExpectations(
                    audio_codec="mp4a",
                    source=MetadataSource.FORMAT,
                ),
            },
        ]
        for call in downloader_probe.calls:
            assert "expect_video" not in call["kwargs"]
            assert "expect_audio" not in call["kwargs"]

    def test_missing_ffprobe_fails_before_download_or_output_preparation(
        self,
        monkeypatch: pytest.MonkeyPatch,
        downloader_probe: FakeDownloaderProbe,
        fake_download: Callable[[dict[str, tuple[bytes, str]]], Any],
        tmp_path: Path,
    ) -> None:
        fake = fake_download({"18": (b"muxed media", "mp4")})
        extraction = make_extraction()
        selection = select_formats_by_id(extraction.formats, "18")
        output_dir = tmp_path / "downloads"
        error = FFmpegNotFoundError("FFprobe executable not found")

        def fail_find(executable: object = None) -> Path:
            raise error

        monkeypatch.setattr(downloader_module, "find_ffprobe", fail_find)

        with pytest.raises(FFmpegNotFoundError) as excinfo:
            download_media(extraction, selection, output_dir=output_dir)

        assert excinfo.value is error
        assert fake.instances == []
        assert downloader_probe.calls == []
        assert not output_dir.exists()

    @pytest.mark.parametrize("fail_on_call", [1, 2])
    def test_validation_failure_cleans_new_artifacts_and_preserves_existing_files(
        self,
        downloader_probe: FakeDownloaderProbe,
        fake_download: Callable[[dict[str, tuple[bytes, str]]], Any],
        tmp_path: Path,
        fail_on_call: int,
    ) -> None:
        fake_download(
            {
                "137": (b"new video", "mp4"),
                "140": (b"new audio", "m4a"),
            }
        )
        extraction = make_extraction()
        selection = select_formats_by_id(extraction.formats, "137+140")
        output_dir = tmp_path / "downloads"
        output_dir.mkdir()
        existing = output_dir / "Download Validation.f137.mp4"
        existing.write_bytes(b"existing video")
        keep = output_dir / "keep.txt"
        keep.write_bytes(b"keep me")
        error = OutputValidationError("downloaded output failed validation")

        def fail_on_selected_call(path: Path, kwargs: dict[str, Any]) -> None:
            if len(downloader_probe.calls) == fail_on_call:
                raise error

        downloader_probe.on_validate = fail_on_selected_call

        with pytest.raises(OutputValidationError) as excinfo:
            download_media(extraction, selection, output_dir=output_dir)

        assert excinfo.value is error
        assert existing.read_bytes() == b"existing video"
        assert keep.read_bytes() == b"keep me"
        assert {entry.name for entry in output_dir.iterdir()} == {
            existing.name,
            keep.name,
        }

    def test_ffmpeg_execution_failure_during_validation_cleans_outputs(
        self,
        downloader_probe: FakeDownloaderProbe,
        fake_download: Callable[[dict[str, tuple[bytes, str]]], Any],
        tmp_path: Path,
    ) -> None:
        fake_download({"18": (b"invalid media", "mp4")})
        extraction = make_extraction()
        selection = select_formats_by_id(extraction.formats, "18")
        output_dir = tmp_path / "downloads"
        error = FFmpegExecutionError(
            "FFprobe failed with exit code 1: invalid data",
            command=["ffprobe", "file.mp4"],
            returncode=1,
            stderr="invalid data",
        )
        downloader_probe.error = error

        with pytest.raises(FFmpegExecutionError) as excinfo:
            download_media(extraction, selection, output_dir=output_dir)

        assert excinfo.value is error
        assert output_dir.exists()
        assert list(output_dir.iterdir()) == []

    def test_keyboard_interrupt_during_validation_cleans_artifacts(
        self,
        downloader_probe: FakeDownloaderProbe,
        fake_download: Callable[[dict[str, tuple[bytes, str]]], Any],
        tmp_path: Path,
    ) -> None:
        fake_download(
            {
                "137": (b"new video", "mp4"),
                "140": (b"new audio", "m4a"),
            }
        )
        extraction = make_extraction()
        selection = select_formats_by_id(extraction.formats, "137+140")
        output_dir = tmp_path / "downloads"
        output_dir.mkdir()
        existing = output_dir / "keep.txt"
        existing.write_bytes(b"keep me")

        def interrupt(path: Path, kwargs: dict[str, Any]) -> None:
            if len(downloader_probe.calls) == 2:
                raise KeyboardInterrupt

        downloader_probe.on_validate = interrupt

        with pytest.raises(KeyboardInterrupt):
            download_media(extraction, selection, output_dir=output_dir)

        assert existing.read_bytes() == b"keep me"
        assert [entry.name for entry in output_dir.iterdir()] == ["keep.txt"]


class TestFFmpegValidationIntegration:
    @pytest.mark.parametrize(
        ("explicit_container", "expected_container"),
        [(None, "mp4"), ("mkv", "mkv")],
    )
    def test_merge_validates_temporary_output_before_publication(
        self,
        workflow: FakeWorkflow,
        tmp_path: Path,
        explicit_container: str | None,
        expected_container: str,
    ) -> None:
        extraction = make_extraction()
        selection = select_formats_by_id(extraction.formats, "137+140")
        source_dir = tmp_path / "source"
        video = make_file(source_dir / "Talk.f137.mp4", b"video source bytes")
        audio = make_file(source_dir / "Talk.f140.m4a", b"audio source bytes")
        output_dir = tmp_path / "output"
        observed_exists: list[bool] = []
        custom_probe = Path("/custom/ffprobe")

        def observe(path: Path, kwargs: dict[str, Any]) -> None:
            observed_exists.append(path.is_file())

        workflow.on_validate = observe
        processed = merge_video_audio(
            video,
            audio,
            selection=selection,
            container=explicit_container,
            output_dir=output_dir,
            timeout=7.5,
            ffprobe_executable=custom_probe,
        )

        assert observed_exists == [True]
        assert len(workflow.validate_calls) == 1
        validated_path, kwargs = workflow.validate_calls[0]
        workspace = validated_path.parent
        root = workspace.parent
        assert root.parent == Path(tempfile.gettempdir()).resolve()
        assert root.name.startswith(".mediaforge-cli-")
        assert workspace.name.startswith(".mediaforge-cli-")
        assert validated_path.name.startswith(".mediaforge-cli-")
        assert validated_path.suffix == f".{expected_container}"
        assert validated_path != processed.path
        assert not validated_path.exists()
        assert kwargs == {
            "expected_container": expected_container,
            "expect_video": True,
            "expect_audio": True,
            "ffprobe_executable": custom_probe,
            "timeout": 7.5,
            "stream_duration_tolerance": 1.0,
            "strict_stream_durations": False,
            "metadata_expectations": MetadataExpectations(
                width=64,
                height=48,
                video_codec="avc1",
                audio_codec="mp4a",
                source=MetadataSource.FORMAT,
            ),
        }
        assert workflow.inspect_calls == []
        assert processed.path == output_dir.resolve() / f"Talk.{expected_container}"
        assert processed.path.read_bytes() == workflow.content
        assert [entry.name for entry in output_dir.iterdir()] == [processed.path.name]
        assert video.read_bytes() == b"video source bytes"
        assert audio.read_bytes() == b"audio source bytes"

    def test_merge_validation_remains_fatal_when_required_stream_is_missing(
        self,
        monkeypatch: pytest.MonkeyPatch,
        mock_ffprobe: FakeFFprobe,
        tmp_path: Path,
    ) -> None:
        temp_path = make_file(tmp_path / "merged.mp4", b"merged media bytes")
        mock_ffprobe.set_payload(probe_payload(streams=[video_stream(0, width=64, height=48)]))
        monkeypatch.setattr(ffmpeg_module, "validate_media", validation_module.validate_media)
        selection = select_formats_by_id(make_extraction().formats, "137+140")

        with pytest.raises(OutputValidationError, match="missing an expected audio stream"):
            ffmpeg_module._validate_temp_output(
                temp_path=temp_path,
                container="mp4",
                operation="merge",
                source_paths=(temp_path,),
                ffprobe_executable=None,
                timeout=None,
                selection=selection,
            )

    def test_merge_validation_failure_removes_temporary_output_and_preserves_sources(
        self, workflow: FakeWorkflow, tmp_path: Path
    ) -> None:
        extraction = make_extraction()
        selection = select_formats_by_id(extraction.formats, "137+140")
        source_dir = tmp_path / "source"
        video = make_file(source_dir / "Talk.f137.mp4", b"video source bytes")
        audio = make_file(source_dir / "Talk.f140.m4a", b"audio source bytes")
        output_dir = tmp_path / "output"
        output_dir.mkdir()
        existing = output_dir / "Talk.mkv"
        existing.write_bytes(b"existing output")
        error = OutputValidationError("FFprobe rejected merged output")
        workflow.validation_error = error

        with pytest.raises(OutputValidationError) as excinfo:
            merge_video_audio(video, audio, selection=selection, container="mkv")

        assert excinfo.value is error
        assert existing.read_bytes() == b"existing output"
        assert {entry.name for entry in output_dir.iterdir()} == {"Talk.mkv"}
        assert video.read_bytes() == b"video source bytes"
        assert audio.read_bytes() == b"audio source bytes"

    def test_validation_interrupt_cleans_temporary_output_and_preserves_sources(
        self, workflow: FakeWorkflow, tmp_path: Path
    ) -> None:
        extraction = make_extraction()
        selection = select_formats_by_id(extraction.formats, "137+140")
        source_dir = tmp_path / "source"
        video = make_file(source_dir / "Talk.f137.mp4", b"video source bytes")
        audio = make_file(source_dir / "Talk.f140.m4a", b"audio source bytes")
        output_dir = tmp_path / "output"
        workflow.validation_error = KeyboardInterrupt()

        with pytest.raises(KeyboardInterrupt):
            merge_video_audio(video, audio, selection=selection, output_dir=output_dir)

        assert list(output_dir.iterdir()) == []
        assert video.read_bytes() == b"video source bytes"
        assert audio.read_bytes() == b"audio source bytes"

    def test_remux_inspects_source_and_validates_preserved_stream_layout(
        self, workflow: FakeWorkflow, tmp_path: Path
    ) -> None:
        source = make_file(tmp_path / "source" / "Archive.mp4", b"source bytes")
        output_dir = tmp_path / "output"
        custom_probe = Path("/custom/ffprobe")
        workflow.source_inspection = SimpleNamespace(
            has_video=False,
            has_audio=True,
            video_streams=(),
            audio_streams=(object(),),
        )
        workflow.validated_media = SimpleNamespace(
            has_video=False,
            has_audio=True,
            video_streams=(),
            audio_streams=(object(),),
            size_bytes=len(workflow.content),
            duration_check=None,
            stream_check=None,
            container_timeline_check=None,
        )

        processed = remux_media(
            source,
            container="mkv",
            output_dir=output_dir,
            timeout=3.25,
            ffprobe_executable=custom_probe,
        )

        assert workflow.inspect_calls == [
            (
                source,
                {
                    "ffprobe_executable": custom_probe,
                    "timeout": 3.25,
                },
            )
        ]
        assert len(workflow.validate_calls) == 1
        validated_path, kwargs = workflow.validate_calls[0]
        assert validated_path.suffix == ".mkv"
        assert validated_path.name.startswith(".mediaforge-cli-")
        assert not validated_path.exists()
        assert kwargs == {
            "expected_container": "mkv",
            "expect_video": False,
            "expect_audio": True,
            "ffprobe_executable": custom_probe,
            "timeout": 3.25,
            "stream_duration_tolerance": 1.0,
            "strict_stream_durations": False,
        }
        assert processed.path == output_dir.resolve() / "Archive.mkv"
        assert processed.path.read_bytes() == workflow.content
        assert source.read_bytes() == b"source bytes"
        assert [entry.name for entry in output_dir.iterdir()] == ["Archive.mkv"]

    def test_remux_rejects_stream_layout_mismatch_and_cleans_temp(
        self, workflow: FakeWorkflow, tmp_path: Path
    ) -> None:
        source = make_file(tmp_path / "source" / "Archive.mp4", b"source bytes")
        output_dir = tmp_path / "output"
        workflow.source_inspection = SimpleNamespace(
            has_video=True,
            has_audio=True,
            video_streams=(object(), object()),
            audio_streams=(object(),),
        )
        workflow.validated_media = SimpleNamespace(
            has_video=True,
            has_audio=True,
            video_streams=(object(),),
            audio_streams=(object(),),
            size_bytes=len(workflow.content),
        )

        with pytest.raises(OutputValidationError, match="stream layout"):
            remux_media(source, container="mkv", output_dir=output_dir)

        assert list(output_dir.iterdir()) == []
        assert source.read_bytes() == b"source bytes"

    def test_remux_validation_failure_cleans_temp_and_preserves_source(
        self, workflow: FakeWorkflow, tmp_path: Path
    ) -> None:
        source = make_file(tmp_path / "source" / "Archive.mp4", b"source bytes")
        output_dir = tmp_path / "output"
        workflow.validation_error = OutputValidationError("remux invalid")

        with pytest.raises(OutputValidationError, match="remux invalid"):
            remux_media(source, container="mkv", output_dir=output_dir)

        assert list(output_dir.iterdir()) == []
        assert source.read_bytes() == b"source bytes"

    @pytest.mark.parametrize(
        (
            "spec",
            "filename",
            "expected_container",
            "expected_technical",
        ),
        [
            (
                "18",
                "Video.mp4",
                "mp4",
                {
                    "duration_reference": WEBPAGE_REFERENCE,
                    "metadata_expectations": MetadataExpectations(
                        width=64,
                        height=48,
                        video_codec="avc1",
                        audio_codec="mp4a",
                        source=MetadataSource.FORMAT,
                    ),
                },
            ),
            (
                "140",
                "Audio.m4a",
                "m4a",
                {
                    "duration_reference": WEBPAGE_REFERENCE,
                    "metadata_expectations": MetadataExpectations(
                        video_codec="none",
                        audio_codec="mp4a",
                        source=MetadataSource.FORMAT,
                    ),
                },
            ),
            (
                "137",
                "VideoOnly.mp4",
                "mp4",
                {
                    "duration_reference": WEBPAGE_REFERENCE,
                    "metadata_expectations": MetadataExpectations(
                        width=64,
                        height=48,
                        video_codec="avc1",
                        audio_codec="none",
                        source=MetadataSource.FORMAT,
                    ),
                },
            ),
        ],
    )
    def test_process_download_noop_validates_source_without_invoking_ffmpeg(
        self,
        workflow: FakeWorkflow,
        tmp_path: Path,
        spec: str,
        filename: str,
        expected_container: str,
        expected_technical: dict[str, Any],
    ) -> None:
        result, source = make_single_download(tmp_path / "downloads", filename, spec)
        custom_probe = Path("/custom/ffprobe")

        processed = process_download(
            result,
            remove_sources=True,
            ffprobe_executable=custom_probe,
            timeout=4.5,
        )

        assert workflow.find_calls == []
        assert workflow.commands == []
        assert workflow.inspect_calls == []
        expected_kwargs = {
            "expected_container": expected_container,
            "ffprobe_executable": custom_probe,
            "timeout": 4.5,
            "duration_drift_limit": 30.0,
            "strict_duration_drift": False,
            "stream_duration_tolerance": 1.0,
            "strict_stream_durations": False,
        }
        expected_kwargs.update(expected_technical)
        assert workflow.validate_calls == [(source, expected_kwargs)]
        assert "expect_video" not in workflow.validate_calls[0][1]
        assert "expect_audio" not in workflow.validate_calls[0][1]
        assert processed.path == source
        assert processed.container == expected_container
        assert processed.operation == "none"
        assert processed.size_bytes == len(b"downloaded source bytes")
        assert processed.source_paths == (source,)
        assert source.read_bytes() == b"downloaded source bytes"

    def test_process_download_noop_uses_confirmed_actual_container(
        self,
        workflow: FakeWorkflow,
        tmp_path: Path,
    ) -> None:
        result, source = make_single_download(tmp_path / "downloads", "Misnamed.mp4", "18")
        result = replace(
            result,
            files=(
                replace(
                    result.files[0],
                    container="mkv",
                    container_provenance=ContainerProvenance.CONFIRMED,
                ),
            ),
        )

        processed = process_download(result)

        assert workflow.validate_calls[0][1]["expected_container"] == "mkv"
        assert processed.operation == "none"
        assert processed.path == source
        assert processed.container == "mkv"

    @pytest.mark.parametrize(
        ("provenance", "filename"),
        [
            (ContainerProvenance.FALLBACK, "FallbackSuffix.mp4"),
            (ContainerProvenance.UNKNOWN, "UnknownContainer.mp4"),
        ],
        ids=["fallback-suffix", "unknown-container"],
    )
    def test_process_download_noop_does_not_make_fallback_suffix_fatal(
        self,
        workflow: FakeWorkflow,
        tmp_path: Path,
        provenance: ContainerProvenance,
        filename: str,
    ) -> None:
        result, source = make_single_download(tmp_path / "downloads", filename, "18")
        result = replace(
            result,
            files=(
                replace(
                    result.files[0],
                    container=None,
                    container_provenance=provenance,
                ),
            ),
        )

        processed = process_download(result)

        assert workflow.validate_calls[0][1]["expected_container"] is None
        assert processed.operation == "none"
        assert processed.path == source

    def test_process_download_explicit_target_remuxes_fallback_suffix_actual_mkv(
        self,
        workflow: FakeWorkflow,
        tmp_path: Path,
    ) -> None:
        result, source = make_single_download(tmp_path / "downloads", "Fallback.mp4", "18")
        result = replace(
            result,
            files=(
                replace(
                    result.files[0],
                    container=None,
                    container_provenance=ContainerProvenance.FALLBACK,
                ),
            ),
        )
        workflow.source_inspection = inspection_with_container("mkv", "matroska,webm")
        output_dir = tmp_path / "processed"

        processed = process_download(result, container="mp4", output_dir=output_dir)

        assert workflow.inspect_calls
        assert len(workflow.commands) == 1
        assert processed.operation == "remux"
        assert processed.container == "mp4"
        assert processed.path == output_dir.resolve() / "Fallback.mp4"
        assert any(call[1]["expected_container"] == "mp4" for call in workflow.validate_calls)
        assert source.read_bytes() == b"downloaded source bytes"

    def test_process_download_explicit_target_remuxes_unknown_provenance_differing_actual(
        self,
        workflow: FakeWorkflow,
        tmp_path: Path,
    ) -> None:
        result, source = make_single_download(tmp_path / "downloads", "Unknown.mkv", "18")
        result = replace(
            result,
            files=(
                replace(
                    result.files[0],
                    container=None,
                    container_provenance=ContainerProvenance.UNKNOWN,
                ),
            ),
        )
        workflow.source_inspection = inspection_with_container(
            "mp4",
            "mov,mp4,m4a,3gp,3g2,mj2",
        )
        output_dir = tmp_path / "processed"

        processed = process_download(result, container="mkv", output_dir=output_dir)

        assert workflow.inspect_calls
        assert len(workflow.commands) == 1
        assert processed.operation == "remux"
        assert processed.container == "mkv"
        assert processed.path == output_dir.resolve() / "Unknown.mkv"
        assert any(call[1]["expected_container"] == "mkv" for call in workflow.validate_calls)
        assert source.read_bytes() == b"downloaded source bytes"

    def test_process_download_confirmed_matching_target_is_noop_without_processing(
        self,
        workflow: FakeWorkflow,
        tmp_path: Path,
    ) -> None:
        result, source = make_single_download(tmp_path / "downloads", "Downloaded.mp4", "18")
        result = replace(
            result,
            files=(
                replace(
                    result.files[0],
                    container="mp4",
                    container_provenance=ContainerProvenance.CONFIRMED,
                ),
            ),
        )

        processed = process_download(
            result,
            container="mp4",
            output_dir=tmp_path / "processed",
        )

        assert workflow.find_calls == []
        assert workflow.commands == []
        assert workflow.inspect_calls == []
        assert processed.operation == "none"
        assert processed.container == "mp4"
        assert processed.path == source
        assert workflow.validate_calls[0][1]["expected_container"] == "mp4"

    def test_process_download_confirmed_differing_target_remuxes(
        self,
        workflow: FakeWorkflow,
        tmp_path: Path,
    ) -> None:
        result, source = make_single_download(tmp_path / "downloads", "Confirmed.mkv", "18")
        result = replace(
            result,
            files=(
                replace(
                    result.files[0],
                    container="mkv",
                    container_provenance=ContainerProvenance.CONFIRMED,
                ),
            ),
        )
        workflow.source_inspection = inspection_with_container("mkv", "matroska,webm")
        output_dir = tmp_path / "processed"

        processed = process_download(result, container="mp4", output_dir=output_dir)

        assert len(workflow.commands) == 1
        assert processed.operation == "remux"
        assert processed.container == "mp4"
        assert processed.path == output_dir.resolve() / "Confirmed.mp4"
        assert any(call[1]["expected_container"] == "mp4" for call in workflow.validate_calls)
        assert source.read_bytes() == b"downloaded source bytes"

    def test_process_download_fallback_actual_matching_target_noops_after_inspection(
        self,
        workflow: FakeWorkflow,
        tmp_path: Path,
    ) -> None:
        result, source = make_single_download(tmp_path / "downloads", "Fallback.mp4", "18")
        result = replace(
            result,
            files=(
                replace(
                    result.files[0],
                    container=None,
                    container_provenance=ContainerProvenance.FALLBACK,
                ),
            ),
        )
        workflow.source_inspection = inspection_with_container(
            "mp4",
            "mov,mp4,m4a,3gp,3g2,mj2",
        )

        processed = process_download(
            result,
            container="mp4",
            output_dir=tmp_path / "processed",
        )

        assert workflow.commands == []
        assert workflow.inspect_calls
        assert processed.operation == "none"
        assert processed.container == "mp4"
        assert processed.path == source
        assert workflow.validate_calls[0][1]["expected_container"] == "mp4"

    @pytest.mark.parametrize(
        ("container", "format_name"),
        [(None, None), ("weird-container", "weird-container")],
        ids=["missing-container", "unrecognized-container"],
    )
    def test_process_download_unverifiable_actual_container_honors_explicit_target(
        self,
        workflow: FakeWorkflow,
        tmp_path: Path,
        container: str | None,
        format_name: str | None,
    ) -> None:
        result, source = make_single_download(tmp_path / "downloads", "Fallback.mp4", "18")
        result = replace(
            result,
            files=(
                replace(
                    result.files[0],
                    container=None,
                    container_provenance=ContainerProvenance.FALLBACK,
                ),
            ),
        )
        workflow.source_inspection = inspection_with_container(container, format_name)
        output_dir = tmp_path / "processed"

        processed = process_download(result, container="mp4", output_dir=output_dir)

        assert len(workflow.commands) == 1
        assert processed.operation == "remux"
        assert processed.container == "mp4"
        assert processed.path == output_dir.resolve() / "Fallback.mp4"
        assert any(call[1]["expected_container"] == "mp4" for call in workflow.validate_calls)
        assert source.read_bytes() == b"downloaded source bytes"

    def test_process_download_unverifiable_actual_inspection_failure_preserves_source(
        self,
        workflow: FakeWorkflow,
        tmp_path: Path,
    ) -> None:
        result, source = make_single_download(tmp_path / "downloads", "Fallback.mp4", "18")
        result = replace(
            result,
            files=(
                replace(
                    result.files[0],
                    container=None,
                    container_provenance=ContainerProvenance.FALLBACK,
                ),
            ),
        )
        workflow.inspection_error = OutputValidationError("actual container could not be inspected")
        output_dir = tmp_path / "processed"

        with pytest.raises(OutputValidationError, match="actual container could not be inspected"):
            process_download(result, container="mp4", output_dir=output_dir)

        assert workflow.inspect_calls
        assert workflow.commands == []
        assert source.read_bytes() == b"downloaded source bytes"
        assert not output_dir.exists() or list(output_dir.iterdir()) == []

    def test_process_download_unverifiable_actual_remux_failure_is_surfaced_safely(
        self,
        workflow: FakeWorkflow,
        tmp_path: Path,
    ) -> None:
        result, source = make_single_download(tmp_path / "downloads", "Fallback.mp4", "18")
        result = replace(
            result,
            files=(
                replace(
                    result.files[0],
                    container=None,
                    container_provenance=ContainerProvenance.FALLBACK,
                ),
            ),
        )
        workflow.source_inspection = inspection_with_container(None, None)
        workflow.validation_error = OutputValidationError("remuxed output invalid")
        output_dir = tmp_path / "processed"

        with pytest.raises(OutputValidationError, match="remuxed output invalid"):
            process_download(result, container="mp4", output_dir=output_dir)

        assert workflow.inspect_calls
        assert len(workflow.commands) == 1
        assert source.read_bytes() == b"downloaded source bytes"
        assert output_dir.exists()
        assert list(output_dir.iterdir()) == []

    @pytest.mark.parametrize(
        (
            "selected",
            "filename",
            "expected_technical",
        ),
        [
            (
                MediaFormat(
                    format_id="mux",
                    ext="mp4",
                    vcodec="avc1",
                    acodec=None,
                ),
                "Video.mp4",
                {
                    "duration_reference": WEBPAGE_REFERENCE,
                    "metadata_expectations": MetadataExpectations(
                        video_codec="avc1",
                        source=MetadataSource.FORMAT,
                    ),
                },
            ),
            (
                MediaFormat(
                    format_id="audio",
                    ext="m4a",
                    vcodec=None,
                    acodec="mp4a",
                ),
                "Audio.m4a",
                {
                    "duration_reference": WEBPAGE_REFERENCE,
                    "metadata_expectations": MetadataExpectations(
                        audio_codec="mp4a",
                        source=MetadataSource.FORMAT,
                    ),
                },
            ),
        ],
        ids=["unknown-audio-codec", "unknown-video-codec"],
    )
    def test_process_download_noop_uses_unconstrained_expectations_for_unknown_codecs(
        self,
        workflow: FakeWorkflow,
        tmp_path: Path,
        selected: MediaFormat,
        filename: str,
        expected_technical: dict[str, Any],
    ) -> None:
        selection = select_formats_by_id((selected,), selected.format_id)
        directory = tmp_path / "downloads"
        source = make_file(directory / filename, b"downloaded source bytes")
        result = DownloadResult(
            metadata=make_extraction().metadata,
            selection=selection,
            output_dir=directory.resolve(),
            files=(
                DownloadedFile(
                    format=selected,
                    path=source,
                    size_bytes=source.stat().st_size,
                ),
            ),
        )

        processed = process_download(result)

        assert processed.operation == "none"
        expected_kwargs = {
            "expected_container": selected.ext,
            "ffprobe_executable": None,
            "timeout": None,
            "duration_drift_limit": 30.0,
            "strict_duration_drift": False,
            "stream_duration_tolerance": 1.0,
            "strict_stream_durations": False,
        }
        expected_kwargs.update(expected_technical)
        assert workflow.validate_calls == [(source, expected_kwargs)]

    def test_download_result_rejects_invalid_duration_references(self, tmp_path: Path) -> None:
        extraction = make_extraction()
        selection = select_formats_by_id(extraction.formats, "18")
        directory = tmp_path / "downloads"
        source = make_file(directory / "Video.mp4", b"downloaded source bytes")
        downloaded = DownloadedFile(
            format=selection.formats[0],
            path=source,
            size_bytes=source.stat().st_size,
        )

        with pytest.raises(DownloadError, match="duration_references must be a tuple"):
            DownloadResult(
                metadata=extraction.metadata,
                selection=selection,
                output_dir=directory.resolve(),
                files=(downloaded,),
                duration_references=[WEBPAGE_REFERENCE],  # type: ignore[arg-type]
            )
        with pytest.raises(DownloadError, match="must contain DurationReference instances"):
            DownloadResult(
                metadata=extraction.metadata,
                selection=selection,
                output_dir=directory.resolve(),
                files=(downloaded,),
                duration_references=("not-a-reference",),  # type: ignore[arg-type]
            )

    def test_download_result_rejects_invalid_metadata_diagnostics(self, tmp_path: Path) -> None:
        extraction = make_extraction()
        selection = select_formats_by_id(extraction.formats, "18")
        directory = tmp_path / "downloads"
        source = make_file(directory / "Video.mp4", b"downloaded source bytes")
        downloaded = DownloadedFile(
            format=selection.formats[0],
            path=source,
            size_bytes=source.stat().st_size,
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

        with pytest.raises(DownloadError, match="resolution_checks must be a tuple"):
            DownloadResult(
                metadata=extraction.metadata,
                selection=selection,
                output_dir=directory.resolve(),
                files=(downloaded,),
                resolution_checks=[resolution_check],  # type: ignore[arg-type]
            )
        with pytest.raises(DownloadError, match="must contain ResolutionCheck instances"):
            DownloadResult(
                metadata=extraction.metadata,
                selection=selection,
                output_dir=directory.resolve(),
                files=(downloaded,),
                resolution_checks=("bad",),  # type: ignore[arg-type]
            )
        with pytest.raises(DownloadError, match="codec_checks must be a tuple"):
            DownloadResult(
                metadata=extraction.metadata,
                selection=selection,
                output_dir=directory.resolve(),
                files=(downloaded,),
                codec_checks=[codec_check],  # type: ignore[arg-type]
            )
        with pytest.raises(DownloadError, match="must contain CodecCheck instances"):
            DownloadResult(
                metadata=extraction.metadata,
                selection=selection,
                output_dir=directory.resolve(),
                files=(downloaded,),
                codec_checks=("bad",),  # type: ignore[arg-type]
            )
        with pytest.raises(DownloadError, match="stream_presence_checks must be a tuple"):
            DownloadResult(
                metadata=extraction.metadata,
                selection=selection,
                output_dir=directory.resolve(),
                files=(downloaded,),
                stream_presence_checks=[presence_check],  # type: ignore[arg-type]
            )
        with pytest.raises(
            DownloadError,
            match="must contain StreamPresenceCheck instances",
        ):
            DownloadResult(
                metadata=extraction.metadata,
                selection=selection,
                output_dir=directory.resolve(),
                files=(downloaded,),
                stream_presence_checks=("bad",),  # type: ignore[arg-type]
            )

    def test_process_download_noop_reuses_selected_duration_reference(
        self, workflow: FakeWorkflow, tmp_path: Path
    ) -> None:
        result, source = make_single_download(tmp_path / "downloads", "Video.mp4", "18")
        reference = DurationReference(
            12.5,
            source=DurationSource.CALLER,
            exactness=DurationExactness.EXACT,
        )
        result = replace(result, duration_references=(reference,))

        processed = process_download(
            result,
            strict_duration_drift=True,
            stream_duration_tolerance=2.5,
            strict_stream_durations=True,
        )

        kwargs = workflow.validate_calls[0][1]
        assert kwargs["duration_reference"] is reference
        assert kwargs["strict_duration_drift"] is True
        assert kwargs["stream_duration_tolerance"] == 2.5
        assert kwargs["strict_stream_durations"] is True
        assert processed.operation == "none"
        assert processed.path == source
        assert source.read_bytes() == b"downloaded source bytes"

    @pytest.mark.parametrize("claimed_duration", [100.0, None])
    def test_process_download_noop_prefers_format_duration_over_webpage_metadata(
        self,
        workflow: FakeWorkflow,
        tmp_path: Path,
        claimed_duration: float | None,
    ) -> None:
        extraction = make_extraction()
        metadata = replace(extraction.metadata, duration=claimed_duration)
        formats = (
            MediaFormat(
                format_id="18",
                ext="mp4",
                vcodec="avc1",
                acodec="mp4a",
                duration=12.5,
            ),
        )
        selection = select_formats_by_id(formats, "18")
        directory = tmp_path / "downloads"
        source = make_file(directory / "Video.mp4", b"downloaded source bytes")
        result = DownloadResult(
            metadata=metadata,
            selection=selection,
            output_dir=directory.resolve(),
            files=(
                DownloadedFile(
                    format=formats[0],
                    path=source,
                    size_bytes=source.stat().st_size,
                ),
            ),
        )

        processed = process_download(result, strict_duration_drift=True)

        expected_reference = DurationReference(
            12.5,
            source=DurationSource.FORMAT,
            exactness=DurationExactness.APPROXIMATE,
        )
        assert workflow.validate_calls[0][1]["duration_reference"] == expected_reference
        assert workflow.validate_calls[0][1]["strict_duration_drift"] is True
        assert processed.operation == "none"

    def test_process_download_noop_validation_failure_preserves_source(
        self, workflow: FakeWorkflow, tmp_path: Path
    ) -> None:
        result, source = make_single_download(tmp_path / "downloads", "Video.mp4", "18")
        error = OutputValidationError("downloaded file failed validation")
        workflow.validation_error = error

        with pytest.raises(OutputValidationError) as excinfo:
            process_download(result, remove_sources=True)

        assert excinfo.value is error
        assert source.read_bytes() == b"downloaded source bytes"
        assert workflow.find_calls == []
        assert workflow.commands == []

    def test_process_download_merge_success_validates_and_removes_sources(
        self, workflow: FakeWorkflow, tmp_path: Path
    ) -> None:
        result, video, audio = make_merge_download(tmp_path / "downloads")
        output_dir = tmp_path / "processed"
        custom_probe = Path("/custom/ffprobe")

        processed = process_download(
            result,
            output_dir=output_dir,
            remove_sources=True,
            timeout=6.0,
            ffprobe_executable=custom_probe,
        )

        assert workflow.validate_calls[0][1]["expected_container"] == "mp4"
        assert workflow.validate_calls[0][1]["expect_video"] is True
        assert workflow.validate_calls[0][1]["expect_audio"] is True
        assert workflow.validate_calls[0][1]["ffprobe_executable"] == custom_probe
        assert workflow.validate_calls[0][1]["timeout"] == 6.0
        assert processed.operation == "merge"
        assert processed.path == output_dir.resolve() / "Episode.mp4"
        assert processed.path.exists()
        assert not video.exists()
        assert not audio.exists()

    def test_process_download_merge_validation_failure_preserves_sources(
        self, workflow: FakeWorkflow, tmp_path: Path
    ) -> None:
        result, video, audio = make_merge_download(tmp_path / "downloads")
        output_dir = tmp_path / "processed"
        error = OutputValidationError("merged output invalid")
        workflow.validation_error = error

        with pytest.raises(OutputValidationError) as excinfo:
            process_download(result, output_dir=output_dir, remove_sources=True)

        assert excinfo.value is error
        assert video.read_bytes() == b"video source bytes"
        assert audio.read_bytes() == b"audio source bytes"
        assert output_dir.exists()
        assert list(output_dir.iterdir()) == []

    def test_process_download_remux_validation_failure_preserves_source(
        self, workflow: FakeWorkflow, tmp_path: Path
    ) -> None:
        result, source = make_single_download(tmp_path / "downloads", "Archive.mp4", "18")
        output_dir = tmp_path / "processed"
        error = OutputValidationError("remuxed output invalid")
        workflow.validation_error = error

        with pytest.raises(OutputValidationError) as excinfo:
            process_download(
                result,
                container="mkv",
                output_dir=output_dir,
                remove_sources=True,
            )

        assert excinfo.value is error
        assert source.read_bytes() == b"downloaded source bytes"
        assert output_dir.exists()
        assert list(output_dir.iterdir()) == []


class TestExtractorMetadataDiagnosticsIntegration:
    @staticmethod
    def _format_extraction(
        *,
        width: int | None = 427,
        height: int | None = 240,
        vcodec: str | None = "avc1",
        acodec: str | None = "mp4a",
        format_id: str = "18",
    ) -> ExtractionResult:
        base = make_extraction()
        fmt = MediaFormat(
            format_id=format_id,
            ext="mp4",
            width=width,
            height=height,
            vcodec=vcodec,
            acodec=acodec,
        )
        return ExtractionResult(metadata=base.metadata, formats=(fmt,))

    @staticmethod
    def _enable_real_validation(
        monkeypatch: pytest.MonkeyPatch,
        mock_ffprobe: FakeFFprobe,
    ) -> None:
        monkeypatch.setattr(downloader_module, "find_ffprobe", mock_ffprobe.find)
        monkeypatch.setattr(downloader_module, "validate_media", validation_module.validate_media)

    @pytest.mark.parametrize(
        (
            "expected_width",
            "expected_height",
            "actual_width",
            "actual_height",
            "outcome",
        ),
        [
            (427, 240, 426, 240, MetadataOutcome.DIFFERENT),
            (853, 480, 852, 480, MetadataOutcome.DIFFERENT),
            (426, 240, 426, 240, MetadataOutcome.MATCH),
        ],
    )
    def test_downloader_publishes_with_resolution_diagnostics(
        self,
        monkeypatch: pytest.MonkeyPatch,
        mock_ffprobe: FakeFFprobe,
        fake_download: Callable[[dict[str, tuple[bytes, str]]], Any],
        tmp_path: Path,
        expected_width: int,
        expected_height: int,
        actual_width: int,
        actual_height: int,
        outcome: MetadataOutcome,
    ) -> None:
        fake_download({"18": (b"muxed media", "mp4")})
        extraction = self._format_extraction(
            width=expected_width,
            height=expected_height,
        )
        selection = select_formats_by_id(extraction.formats, "18")
        mock_ffprobe.set_payload(
            probe_payload(
                streams=[
                    video_stream(0, width=actual_width, height=actual_height),
                    audio_stream(1),
                ]
            )
        )
        self._enable_real_validation(monkeypatch, mock_ffprobe)
        output_dir = tmp_path / "downloads"

        result = download_media(extraction, selection, output_dir=output_dir)

        assert result.completed is True
        assert result.primary_path.is_file()
        assert [entry.name for entry in output_dir.iterdir()] == [result.primary_path.name]
        assert len(result.resolution_checks) == 1
        check = result.resolution_checks[0]
        assert check.outcome is outcome
        assert check.source is MetadataSource.FORMAT
        assert check.expected_width == expected_width
        assert check.expected_height == expected_height
        assert check.actual_width == actual_width
        assert check.actual_height == actual_height

    @pytest.mark.parametrize(
        ("expected_video", "actual_video", "outcome"),
        [
            ("vp09.00.31.08", "vp9", MetadataOutcome.MATCH),
            ("vp08.00.41.08", "vp8", MetadataOutcome.MATCH),
            ("vc-1", "vc1", MetadataOutcome.MATCH),
            ("hevc", "h264", MetadataOutcome.DIFFERENT),
            ("custom", "h264", MetadataOutcome.UNVERIFIABLE),
            ("avc1", None, MetadataOutcome.UNVERIFIABLE),
        ],
    )
    def test_downloader_publishes_with_codec_diagnostics(
        self,
        monkeypatch: pytest.MonkeyPatch,
        mock_ffprobe: FakeFFprobe,
        fake_download: Callable[[dict[str, tuple[bytes, str]]], Any],
        tmp_path: Path,
        expected_video: str,
        actual_video: str | None,
        outcome: MetadataOutcome,
    ) -> None:
        fake_download({"18": (b"muxed media", "mp4")})
        extraction = self._format_extraction(
            width=426,
            height=240,
            vcodec=expected_video,
            acodec="mp4a",
        )
        selection = select_formats_by_id(extraction.formats, "18")
        mock_ffprobe.set_payload(
            probe_payload(
                streams=[
                    video_stream(0, codec_name=actual_video, width=426, height=240),
                    audio_stream(1, codec_name="aac"),
                ]
            )
        )
        self._enable_real_validation(monkeypatch, mock_ffprobe)
        output_dir = tmp_path / "downloads"

        result = download_media(extraction, selection, output_dir=output_dir)

        assert result.completed is True
        assert result.primary_path.is_file()
        video_check = next(check for check in result.codec_checks if check.stream == "video")
        assert video_check.outcome is outcome
        assert video_check.source is MetadataSource.FORMAT
        assert video_check.expected == expected_video
        assert video_check.actual == actual_video
        audio_check = next(check for check in result.codec_checks if check.stream == "audio")
        assert audio_check.outcome is MetadataOutcome.MATCH

    @pytest.mark.parametrize(
        (
            "extractor_vcodec",
            "extractor_acodec",
            "actual_layout",
            "video_outcome",
            "video_expected",
            "video_actual",
            "audio_outcome",
            "audio_expected",
            "audio_actual",
        ),
        [
            (
                "avc1",
                "mp4a",
                "video-only",
                MetadataOutcome.MATCH,
                True,
                True,
                MetadataOutcome.DIFFERENT,
                True,
                False,
            ),
            (
                "avc1",
                "mp4a",
                "audio-only",
                MetadataOutcome.DIFFERENT,
                True,
                False,
                MetadataOutcome.MATCH,
                True,
                True,
            ),
            (
                "avc1",
                "none",
                "muxed",
                MetadataOutcome.MATCH,
                True,
                True,
                MetadataOutcome.DIFFERENT,
                False,
                True,
            ),
            (
                "none",
                "mp4a",
                "muxed",
                MetadataOutcome.DIFFERENT,
                False,
                True,
                MetadataOutcome.MATCH,
                True,
                True,
            ),
        ],
        ids=[
            "muxed-metadata-actual-video-only",
            "muxed-metadata-actual-audio-only",
            "video-only-metadata-actual-muxed",
            "audio-only-metadata-actual-muxed",
        ],
    )
    def test_downloader_publishes_with_extractor_stream_presence_diagnostics(
        self,
        monkeypatch: pytest.MonkeyPatch,
        mock_ffprobe: FakeFFprobe,
        fake_download: Callable[[dict[str, tuple[bytes, str]]], Any],
        tmp_path: Path,
        extractor_vcodec: str,
        extractor_acodec: str,
        actual_layout: str,
        video_outcome: MetadataOutcome,
        video_expected: bool,
        video_actual: bool,
        audio_outcome: MetadataOutcome,
        audio_expected: bool,
        audio_actual: bool,
    ) -> None:
        fake_download({"18": (b"muxed media", "mp4")})
        extraction = self._format_extraction(
            width=426,
            height=240,
            vcodec=extractor_vcodec,
            acodec=extractor_acodec,
        )
        selection = select_formats_by_id(extraction.formats, "18")
        if actual_layout == "video-only":
            streams = [video_stream(0, width=426, height=240)]
        elif actual_layout == "audio-only":
            streams = [audio_stream(0, codec_name="aac")]
        else:
            streams = [
                video_stream(0, width=426, height=240),
                audio_stream(1, codec_name="aac"),
            ]
        mock_ffprobe.set_payload(probe_payload(streams=streams))
        self._enable_real_validation(monkeypatch, mock_ffprobe)
        output_dir = tmp_path / "downloads"

        result = download_media(extraction, selection, output_dir=output_dir)

        assert result.completed is True
        assert result.primary_path.is_file()
        assert [entry.name for entry in output_dir.iterdir()] == [result.primary_path.name]
        checks = {check.stream: check for check in result.stream_presence_checks}
        assert checks["video"].outcome is video_outcome
        assert checks["video"].expected_present is video_expected
        assert checks["video"].actual_present is video_actual
        assert checks["video"].source is MetadataSource.FORMAT
        assert checks["audio"].outcome is audio_outcome
        assert checks["audio"].expected_present is audio_expected
        assert checks["audio"].actual_present is audio_actual
        assert checks["audio"].source is MetadataSource.FORMAT

    def test_downloader_unknown_extractor_codec_presence_is_unverifiable_and_publishes(
        self,
        monkeypatch: pytest.MonkeyPatch,
        mock_ffprobe: FakeFFprobe,
        fake_download: Callable[[dict[str, tuple[bytes, str]]], Any],
        tmp_path: Path,
    ) -> None:
        fake_download({"18": (b"muxed media", "mp4")})
        extraction = self._format_extraction(
            width=426,
            height=240,
            vcodec="unknown",
            acodec="unknown",
        )
        selection = select_formats_by_id(extraction.formats, "18")
        mock_ffprobe.set_payload(
            probe_payload(
                streams=[
                    video_stream(0, width=426, height=240),
                    audio_stream(1, codec_name="aac"),
                ]
            )
        )
        self._enable_real_validation(monkeypatch, mock_ffprobe)
        output_dir = tmp_path / "downloads"

        result = download_media(extraction, selection, output_dir=output_dir)

        assert result.completed is True
        assert result.primary_path.is_file()
        assert len(result.stream_presence_checks) == 2
        for check in result.stream_presence_checks:
            assert check.expected_present is None
            assert check.actual_present is True
            assert check.outcome is MetadataOutcome.UNVERIFIABLE
            assert check.source is MetadataSource.FORMAT

    def test_downloader_unrecognized_extractor_codec_publishes_with_diagnostic(
        self,
        monkeypatch: pytest.MonkeyPatch,
        mock_ffprobe: FakeFFprobe,
        fake_download: Callable[[dict[str, tuple[bytes, str]]], Any],
        tmp_path: Path,
    ) -> None:
        fake_download({"18": (b"muxed media", "mp4")})
        extraction = self._format_extraction(
            width=426,
            height=240,
            vcodec="weirdvideo",
            acodec="mp4a",
        )
        selection = select_formats_by_id(extraction.formats, "18")
        mock_ffprobe.set_payload(
            probe_payload(
                streams=[
                    video_stream(0, width=426, height=240),
                    audio_stream(1, codec_name="aac"),
                ]
            )
        )
        self._enable_real_validation(monkeypatch, mock_ffprobe)
        output_dir = tmp_path / "downloads"

        result = download_media(extraction, selection, output_dir=output_dir)

        assert result.completed is True
        assert result.primary_path.is_file()
        assert [entry.name for entry in output_dir.iterdir()] == [result.primary_path.name]
        video_check = next(check for check in result.codec_checks if check.stream == "video")
        assert video_check.expected == "weirdvideo"
        assert video_check.actual == "h264"
        assert video_check.outcome is MetadataOutcome.UNVERIFIABLE
        assert video_check.source is MetadataSource.FORMAT
        audio_check = next(check for check in result.codec_checks if check.stream == "audio")
        assert audio_check.outcome is MetadataOutcome.MATCH

    def test_downloader_missing_extractor_codec_metadata_invents_no_presence_requirement(
        self,
        monkeypatch: pytest.MonkeyPatch,
        mock_ffprobe: FakeFFprobe,
        fake_download: Callable[[dict[str, tuple[bytes, str]]], Any],
        tmp_path: Path,
    ) -> None:
        fake_download({"18": (b"muxed media", "mp4")})
        extraction = self._format_extraction(
            width=None,
            height=None,
            vcodec=None,
            acodec=None,
        )
        selection = select_formats_by_id(extraction.formats, "18")
        mock_ffprobe.set_payload(
            probe_payload(
                streams=[
                    video_stream(0, width=426, height=240),
                    audio_stream(1, codec_name="aac"),
                ]
            )
        )
        self._enable_real_validation(monkeypatch, mock_ffprobe)
        output_dir = tmp_path / "downloads"

        result = download_media(extraction, selection, output_dir=output_dir)

        assert result.completed is True
        assert result.primary_path.is_file()
        assert result.stream_presence_checks == ()

    def test_process_download_noop_records_extractor_diagnostics(
        self,
        monkeypatch: pytest.MonkeyPatch,
        mock_ffprobe: FakeFFprobe,
        tmp_path: Path,
    ) -> None:
        extraction = self._format_extraction(
            width=427,
            height=240,
            vcodec="vp09.00.31.08",
            acodec="mp4a.40.2",
        )
        selection = select_formats_by_id(extraction.formats, "18")
        directory = tmp_path / "downloads"
        source = make_file(directory / "Video.mp4", b"downloaded source bytes")
        result = DownloadResult(
            metadata=extraction.metadata,
            selection=selection,
            output_dir=directory.resolve(),
            files=(
                DownloadedFile(
                    format=selection.formats[0],
                    path=source,
                    size_bytes=source.stat().st_size,
                ),
            ),
        )
        mock_ffprobe.set_payload(
            probe_payload(
                streams=[
                    video_stream(0, codec_name="vp9", width=426, height=240),
                    audio_stream(1, codec_name="aac"),
                ]
            )
        )
        monkeypatch.setattr(ffmpeg_module, "validate_media", validation_module.validate_media)

        processed = process_download(result)

        assert processed.operation == "none"
        assert processed.path == source
        assert processed.resolution_check is not None
        assert processed.resolution_check.outcome is MetadataOutcome.DIFFERENT
        assert processed.resolution_check.source is MetadataSource.FORMAT
        video_check = next(check for check in processed.codec_checks if check.stream == "video")
        assert video_check.outcome is MetadataOutcome.MATCH
        audio_check = next(check for check in processed.codec_checks if check.stream == "audio")
        assert audio_check.outcome is MetadataOutcome.MATCH
        presence = {check.stream: check for check in processed.stream_presence_checks}
        assert presence["video"].outcome is MetadataOutcome.MATCH
        assert presence["video"].expected_present is True
        assert presence["video"].actual_present is True
        assert presence["audio"].outcome is MetadataOutcome.MATCH
        assert presence["audio"].expected_present is True
        assert presence["audio"].actual_present is True

    def test_merge_propagates_extractor_diagnostics_to_processed_media(
        self,
        workflow: FakeWorkflow,
        tmp_path: Path,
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
        workflow.validated_media = SimpleNamespace(
            has_video=True,
            has_audio=True,
            video_streams=workflow.source_inspection.video_streams,
            audio_streams=workflow.source_inspection.audio_streams,
            size_bytes=len(workflow.content),
            duration_check=None,
            stream_check=None,
            container_timeline_check=None,
            resolution_check=resolution_check,
            codec_checks=(codec_check,),
            stream_presence_checks=(presence_check,),
        )
        extraction = make_extraction()
        selection = select_formats_by_id(extraction.formats, "137+140")
        video = make_file(tmp_path / "source" / "Talk.f137.mp4", b"video source bytes")
        audio = make_file(tmp_path / "source" / "Talk.f140.m4a", b"audio source bytes")
        output_dir = tmp_path / "output"

        processed = merge_video_audio(
            video,
            audio,
            selection=selection,
            output_dir=output_dir,
        )

        assert processed.resolution_check is resolution_check
        assert processed.codec_checks == (codec_check,)
        assert processed.stream_presence_checks == (presence_check,)
        kwargs = workflow.validate_calls[0][1]
        assert kwargs["metadata_expectations"] == MetadataExpectations(
            width=64,
            height=48,
            video_codec="avc1",
            audio_codec="mp4a",
            source=MetadataSource.FORMAT,
        )

    def test_remux_preserves_source_measured_exact_expectations(
        self,
        workflow: FakeWorkflow,
        tmp_path: Path,
    ) -> None:
        source = make_file(tmp_path / "source" / "Archive.mp4", b"source bytes")
        output_dir = tmp_path / "output"
        workflow.source_inspection = SimpleNamespace(
            has_video=True,
            has_audio=True,
            video_streams=(object(),),
            audio_streams=(object(),),
            duration=4.0,
            width=64,
            height=48,
            video_codec="h264",
            audio_codec="aac",
        )
        workflow.validated_media = SimpleNamespace(
            has_video=True,
            has_audio=True,
            video_streams=workflow.source_inspection.video_streams,
            audio_streams=workflow.source_inspection.audio_streams,
            size_bytes=len(workflow.content),
            duration_check=None,
            stream_check=None,
            container_timeline_check=None,
            resolution_check=None,
            codec_checks=(),
        )

        processed = remux_media(
            source,
            container="mkv",
            output_dir=output_dir,
        )

        kwargs = workflow.validate_calls[0][1]
        assert kwargs["expected_duration"] == 4.0
        assert kwargs["expected_width"] == 64
        assert kwargs["expected_height"] == 48
        assert kwargs["expected_video_codec"] == "h264"
        assert kwargs["expected_audio_codec"] == "aac"
        assert "metadata_expectations" not in kwargs
        assert processed.operation == "remux"
        assert processed.path.is_file()
