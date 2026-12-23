"""Tests for MediaMetadata, technical validation, and Phase 5 exceptions."""

from __future__ import annotations

import json
import subprocess
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any

import pytest

from mediaforge_cli import validation as validation_module
from mediaforge_cli.errors import (
    FFmpegExecutionError,
    InvalidMediaFormatError,
    MediaForgeError,
    MediaNotFoundError,
    OutputValidationError,
)
from mediaforge_cli.extraction import MediaMetadata as ExtractionMediaMetadata
from mediaforge_cli.validation import (
    DEFAULT_DURATION_TOLERANCE,
    CodecCheck,
    MediaInspection,
    MediaMetadata,
    MediaStream,
    MetadataExpectations,
    MetadataOutcome,
    MetadataSource,
    ResolutionCheck,
    StreamPresenceCheck,
    ValidatedMedia,
    inspect_media,
    validate_media,
)

FAKE_FFPROBE = Path("/fake/tools/ffprobe")
MP4_FORMAT_NAME = "mov,mp4,m4a,3gp,3g2,mj2"


def make_file(path: Path, content: bytes = b"media bytes") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path.resolve()


def video_stream(
    index: int = 0,
    *,
    codec_name: str = "h264",
    width: int | str | None = 1920,
    height: int | str | None = 1080,
    **extra: Any,
) -> dict[str, Any]:
    stream: dict[str, Any] = {
        "index": index,
        "codec_type": "video",
        "codec_name": codec_name,
        "codec_long_name": "H.264 / AVC",
        "width": width,
        "height": height,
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
    duration: Any = "12.5",
    bit_rate: Any = None,
    streams: list[Any] | None = None,
    **format_extra: Any,
) -> dict[str, Any]:
    if streams is None:
        streams = [video_stream(0), audio_stream(1)]
    format_info: dict[str, Any] = {
        "format_name": format_name,
        "format_long_name": "QuickTime / MOV",
    }
    if duration is not None:
        format_info["duration"] = duration
    if bit_rate is not None:
        format_info["bit_rate"] = bit_rate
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


class TestMediaMetadataModel:
    def test_inspection_is_media_metadata_and_exposes_summary_fields(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4", b"media content")
        mock_ffprobe.set_payload(probe_payload(bit_rate="1500000"))

        inspection = inspect_media(path)

        assert isinstance(inspection, MediaMetadata)
        assert isinstance(inspection, MediaInspection)
        assert MediaInspection is MediaMetadata
        assert inspection.path == path
        assert inspection.width == 1920
        assert inspection.height == 1080
        assert inspection.resolution == (1920, 1080)
        assert inspection.video_codec == "h264"
        assert inspection.audio_codec == "aac"
        assert inspection.bitrate == 1500000
        assert inspection.bit_rate == 1500000
        assert inspection.primary_video_stream is inspection.video_streams[0]
        assert inspection.primary_audio_stream is inspection.audio_streams[0]
        assert inspection.size_bytes == len(b"media content")

    def test_metadata_is_frozen_slots_and_derives_summary_from_streams(
        self,
    ) -> None:
        stream = MediaStream(
            index=0,
            codec_type="video",
            codec_name="h264",
            width=1280,
            height=720,
        )
        metadata = MediaMetadata(streams=(stream,))

        assert metadata.width == 1280
        assert metadata.height == 720
        assert metadata.video_codec == "h264"
        assert metadata.resolution == (1280, 720)
        assert metadata.has_video is True
        assert metadata.has_audio is False
        assert not hasattr(metadata, "__dict__")
        with pytest.raises(FrozenInstanceError):
            metadata.width = 1920  # type: ignore[misc]

    def test_metadata_can_be_constructed_with_optional_fields_only(self) -> None:
        metadata = MediaMetadata(
            duration=12.5,
            width=1920,
            height=1080,
            video_codec="h264",
            audio_codec="aac",
            bitrate=1500000,
        )

        assert metadata.path is None
        assert metadata.duration == 12.5
        assert metadata.resolution == (1920, 1080)
        assert metadata.video_streams == ()
        assert metadata.audio_streams == ()

    def test_validated_media_exposes_metadata_and_technical_properties(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4", b"media content")
        mock_ffprobe.set_payload(probe_payload(bit_rate="1500000"))

        result = validate_media(path)

        assert isinstance(result, ValidatedMedia)
        assert result.metadata is result.inspection
        assert result.width == 1920
        assert result.height == 1080
        assert result.resolution == (1920, 1080)
        assert result.video_codec == "h264"
        assert result.audio_codec == "aac"
        assert result.bitrate == 1500000
        assert result.bit_rate == 1500000
        assert result.primary_video_stream is result.video_streams[0]
        assert result.primary_audio_stream is result.audio_streams[0]

    def test_inspect_parses_stream_bitrate_when_format_bitrate_missing(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(
            probe_payload(
                streams=[
                    video_stream(0, bit_rate="900000"),
                    audio_stream(1, bit_rate="128000"),
                ]
            )
        )

        inspection = inspect_media(path)

        assert inspection.bitrate == 1028000
        assert inspection.video_streams[0].bit_rate == 900000
        assert inspection.audio_streams[0].bit_rate == 128000

    def test_attached_picture_is_not_primary_video_metadata(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "cover.m4a")
        mock_ffprobe.set_payload(
            probe_payload(
                streams=[
                    audio_stream(0),
                    video_stream(
                        1,
                        codec_name="mjpeg",
                        width=500,
                        height=500,
                        disposition={"attached_pic": 1},
                    ),
                ]
            )
        )

        inspection = inspect_media(path)

        assert inspection.has_video is False
        assert inspection.primary_video_stream is None
        assert inspection.width is None
        assert inspection.height is None
        assert inspection.video_codec is None
        assert inspection.audio_codec == "aac"


class TestValidationExceptions:
    def test_missing_file_raises_media_not_found(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = tmp_path / "missing.mp4"

        with pytest.raises(MediaNotFoundError, match="does not exist") as excinfo:
            inspect_media(path)

        assert isinstance(excinfo.value, OutputValidationError)
        assert isinstance(excinfo.value, MediaForgeError)
        assert mock_ffprobe.commands == []

    def test_directory_raises_media_not_found(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        directory = tmp_path / "directory.mp4"
        directory.mkdir()

        with pytest.raises(MediaNotFoundError, match="not a regular file"):
            inspect_media(directory)

        assert mock_ffprobe.commands == []

    def test_symlink_remains_output_validation_error(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        target = make_file(tmp_path / "target.mp4")
        link = tmp_path / "link.mp4"
        try:
            link.symlink_to(target)
        except OSError:
            pytest.skip("Symbolic links are not supported")

        with pytest.raises(OutputValidationError, match="symbolic link"):
            inspect_media(link)

        assert mock_ffprobe.commands == []

    def test_empty_file_raises_invalid_media_format(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "empty.mp4", b"")

        with pytest.raises(InvalidMediaFormatError, match="empty") as excinfo:
            inspect_media(path)

        assert isinstance(excinfo.value, OutputValidationError)
        assert mock_ffprobe.commands == []

    @pytest.mark.parametrize(
        ("stdout", "match"),
        [
            ("", "no inspection output"),
            ("{not json", "malformed JSON"),
            ('"just a string"', "top-level result is not an object"),
            (json.dumps({"format": {"format_name": "mp4"}}), "streams"),
            (
                json.dumps(
                    {
                        "format": {"format_name": "mp4"},
                        "streams": [{"codec_type": "video"}],
                    }
                ),
                "valid non-negative integer index",
            ),
            (
                json.dumps(
                    {
                        "format": {"format_name": "mp4"},
                        "streams": [],
                        "error": {"code": 1, "string": "Invalid data found"},
                    }
                ),
                "reported an error",
            ),
        ],
    )
    def test_malformed_or_invalid_probe_output_raises_invalid_media_format(
        self,
        mock_ffprobe: FakeFFprobe,
        tmp_path: Path,
        stdout: str,
        match: str,
    ) -> None:
        path = make_file(tmp_path / "media.mp4")
        mock_ffprobe.set_failure(returncode=0, stdout=stdout)

        with pytest.raises(InvalidMediaFormatError, match=match):
            inspect_media(path)

    def test_media_without_playable_streams_raises_invalid_media_format(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "subtitles.mkv")
        mock_ffprobe.set_payload(
            probe_payload(
                format_name="matroska,webm",
                streams=[{"index": 0, "codec_type": "subtitle", "codec_name": "srt"}],
            )
        )

        with pytest.raises(InvalidMediaFormatError, match="no audio or video streams"):
            validate_media(path)

    def test_process_failures_remain_execution_errors(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "corrupt.mp4")
        mock_ffprobe.set_failure(returncode=1, stderr="unexpected probe failure")

        with pytest.raises(FFmpegExecutionError, match="exit code 1") as excinfo:
            inspect_media(path)

        assert not isinstance(excinfo.value, InvalidMediaFormatError)

    def test_corrupt_media_is_invalid_media_format_and_execution_error(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "corrupt.mp4")
        mock_ffprobe.set_failure(
            returncode=1,
            stderr="Invalid data found when processing input",
        )

        with pytest.raises(InvalidMediaFormatError, match="exit code 1") as excinfo:
            inspect_media(path)

        error = excinfo.value
        assert isinstance(error, OutputValidationError)
        assert isinstance(error, FFmpegExecutionError)
        assert isinstance(error.__cause__, FFmpegExecutionError)
        assert error.returncode == 1
        assert error.stderr == "Invalid data found when processing input"
        assert error.command is not None
        assert error.command[-1] == str(path)


class TestDurationValidation:
    def test_default_tolerance_accepts_nearby_duration(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(probe_payload(duration="12.5"))

        for expected in (12.5, 11.6, 13.5):
            result = validate_media(path, expected_duration=expected)
            assert result.duration == 12.5

        assert DEFAULT_DURATION_TOLERANCE == 1.0

    def test_duration_beyond_default_tolerance_fails(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(probe_payload(duration="12.5"))

        with pytest.raises(OutputValidationError, match="duration mismatch") as excinfo:
            validate_media(path, expected_duration=11.4)

        message = str(excinfo.value)
        assert "11.4" in message
        assert "12.5" in message

    def test_custom_tolerance_is_applied(self, mock_ffprobe: FakeFFprobe, tmp_path: Path) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(probe_payload(duration="12.5"))

        validate_media(path, expected_duration=10.0, duration_tolerance=2.5)
        with pytest.raises(OutputValidationError, match="duration mismatch"):
            validate_media(path, expected_duration=10.0, duration_tolerance=2.0)
        validate_media(path, expected_duration=12.5, duration_tolerance=0)

    def test_fractional_boundary_within_tolerance(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(probe_payload(duration="9.1"))

        validate_media(path, expected_duration=10.1)

    def test_duration_falls_back_to_stream_duration(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(
            probe_payload(
                duration=None,
                streams=[
                    video_stream(0, duration="12.0"),
                    audio_stream(1, duration="12.0"),
                ],
            )
        )

        validate_media(path, expected_duration=12.0)

    def test_missing_actual_duration_is_unverifiable_by_default(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(
            probe_payload(
                duration=None,
                streams=[
                    video_stream(0, duration="N/A"),
                    audio_stream(1, duration="N/A"),
                ],
            )
        )

        result = validate_media(path, expected_duration=10.0)

        assert result.duration_check is not None
        assert result.duration_check.outcome.value == "unverifiable"
        assert result.duration_check.accepted is True
        with pytest.raises(OutputValidationError, match="duration could not be determined"):
            validate_media(path, expected_duration=10.0, strict_duration_drift=True)

    @pytest.mark.parametrize("value", [True, "12.5", object()])
    def test_rejects_non_numeric_expected_duration(
        self,
        mock_ffprobe: FakeFFprobe,
        tmp_path: Path,
        value: object,
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")

        with pytest.raises(TypeError, match="expected_duration"):
            validate_media(
                path,
                expected_duration=value,  # type: ignore[arg-type]
            )

        assert mock_ffprobe.commands == []

    @pytest.mark.parametrize("value", [0, -1, float("nan"), float("inf"), 10**400])
    def test_rejects_invalid_expected_duration_value(
        self,
        mock_ffprobe: FakeFFprobe,
        tmp_path: Path,
        value: float,
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")

        with pytest.raises(ValueError, match="expected_duration"):
            validate_media(path, expected_duration=value)

        assert mock_ffprobe.commands == []

    @pytest.mark.parametrize("value", [True, "1", None, object()])
    def test_rejects_invalid_duration_tolerance_type(
        self,
        mock_ffprobe: FakeFFprobe,
        tmp_path: Path,
        value: object,
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")

        with pytest.raises(TypeError, match="duration_tolerance"):
            validate_media(
                path,
                duration_tolerance=value,  # type: ignore[arg-type]
            )

        assert mock_ffprobe.commands == []

    @pytest.mark.parametrize("value", [-1, -0.5, float("nan"), float("inf"), 10**400])
    def test_rejects_invalid_duration_tolerance_value(
        self,
        mock_ffprobe: FakeFFprobe,
        tmp_path: Path,
        value: float,
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")

        with pytest.raises(ValueError, match="duration_tolerance"):
            validate_media(path, duration_tolerance=value)

        assert mock_ffprobe.commands == []


class TestResolutionValidation:
    @pytest.mark.parametrize(
        "kwargs",
        [
            {"expected_width": 1920, "expected_height": 1080},
            {"expected_width": 1920},
            {"expected_height": 1080},
            {"expected_resolution": (1920, 1080)},
        ],
    )
    def test_matching_dimensions_pass(
        self,
        mock_ffprobe: FakeFFprobe,
        tmp_path: Path,
        kwargs: dict[str, Any],
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(probe_payload())

        result = validate_media(path, **kwargs)

        assert result.resolution == (1920, 1080)

    @pytest.mark.parametrize(
        ("kwargs", "expected_text", "actual_text"),
        [
            ({"expected_width": 1280}, "1280x?", "1920x1080"),
            ({"expected_height": 720}, "?x720", "1920x1080"),
            (
                {"expected_width": 1280, "expected_height": 720},
                "1280x720",
                "1920x1080",
            ),
            ({"expected_resolution": (1280, 720)}, "1280x720", "1920x1080"),
        ],
    )
    def test_dimension_mismatch_fails(
        self,
        mock_ffprobe: FakeFFprobe,
        tmp_path: Path,
        kwargs: dict[str, Any],
        expected_text: str,
        actual_text: str,
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(probe_payload())

        with pytest.raises(OutputValidationError, match="resolution mismatch") as excinfo:
            validate_media(path, **kwargs)

        message = str(excinfo.value)
        assert expected_text in message
        assert actual_text in message

    def test_audio_only_media_cannot_satisfy_expected_resolution(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "audio.m4a")
        mock_ffprobe.set_payload(probe_payload(streams=[audio_stream(0)]))

        with pytest.raises(
            OutputValidationError,
            match="missing an expected video stream for resolution validation",
        ):
            validate_media(path, expected_width=1920)

    def test_attached_picture_does_not_satisfy_expected_resolution(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "cover.m4a")
        mock_ffprobe.set_payload(
            probe_payload(
                streams=[
                    audio_stream(0),
                    video_stream(
                        1,
                        codec_name="mjpeg",
                        width=500,
                        height=500,
                        disposition={"attached_pic": 1},
                    ),
                ]
            )
        )

        with pytest.raises(
            OutputValidationError,
            match="missing an expected video stream for resolution validation",
        ):
            validate_media(path, expected_height=500)

    @pytest.mark.parametrize("name", ["expected_width", "expected_height"])
    @pytest.mark.parametrize("value", [True, "1920", object()])
    def test_rejects_invalid_dimension_type(
        self,
        mock_ffprobe: FakeFFprobe,
        tmp_path: Path,
        name: str,
        value: object,
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        kwargs: dict[str, Any] = {name: value}

        with pytest.raises(TypeError, match=name):
            validate_media(path, **kwargs)

        assert mock_ffprobe.commands == []

    @pytest.mark.parametrize("name", ["expected_width", "expected_height"])
    @pytest.mark.parametrize("value", [0, -1, 1.5, float("nan"), float("inf")])
    def test_rejects_invalid_dimension_value(
        self,
        mock_ffprobe: FakeFFprobe,
        tmp_path: Path,
        name: str,
        value: object,
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        kwargs: dict[str, Any] = {name: value}

        with pytest.raises(ValueError, match=name):
            validate_media(path, **kwargs)

        assert mock_ffprobe.commands == []

    @pytest.mark.parametrize("value", [1920, "1920x1080", (1920,), (1920, 1080, 1)])
    def test_rejects_invalid_expected_resolution_shape(
        self,
        mock_ffprobe: FakeFFprobe,
        tmp_path: Path,
        value: object,
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")

        with pytest.raises((TypeError, ValueError), match="expected_resolution"):
            validate_media(
                path,
                expected_resolution=value,  # type: ignore[arg-type]
            )

        assert mock_ffprobe.commands == []

    def test_rejects_conflicting_expected_resolution_and_dimensions(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")

        with pytest.raises(ValueError, match="expected_width conflicts"):
            validate_media(
                path,
                expected_width=1280,
                expected_resolution=(1920, 1080),
            )
        with pytest.raises(ValueError, match="expected_height conflicts"):
            validate_media(
                path,
                expected_height=720,
                expected_resolution=(1920, 1080),
            )
        assert mock_ffprobe.commands == []

    def test_expected_resolution_combines_with_matching_dimension(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(probe_payload())

        result = validate_media(
            path,
            expected_width=1920,
            expected_resolution=(1920, 1080),
        )

        assert result.width == 1920
        assert result.height == 1080


class TestCodecValidation:
    @pytest.mark.parametrize(
        ("expected_video", "expected_audio"),
        [
            ("h264", "aac"),
            ("H264", "AAC"),
            ("avc1", "mp4a"),
            ("avc1.640028", "mp4a.40.2"),
            ("avc", "aac_latm"),
            (None, "mp4a"),
            ("h264", None),
        ],
    )
    def test_matching_codecs_and_aliases_pass(
        self,
        mock_ffprobe: FakeFFprobe,
        tmp_path: Path,
        expected_video: str | None,
        expected_audio: str | None,
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(probe_payload())

        result = validate_media(
            path,
            expected_video_codec=expected_video,
            expected_audio_codec=expected_audio,
        )

        assert result.video_codec == "h264"
        assert result.audio_codec == "aac"

    def test_video_codec_mismatch_fails(self, mock_ffprobe: FakeFFprobe, tmp_path: Path) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(probe_payload())

        with pytest.raises(OutputValidationError, match="video codec mismatch") as excinfo:
            validate_media(path, expected_video_codec="hevc")

        message = str(excinfo.value)
        assert "hevc" in message
        assert "h264" in message

    def test_audio_codec_mismatch_fails(self, mock_ffprobe: FakeFFprobe, tmp_path: Path) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(probe_payload())

        with pytest.raises(OutputValidationError, match="audio codec mismatch") as excinfo:
            validate_media(path, expected_audio_codec="opus")

        message = str(excinfo.value)
        assert "opus" in message
        assert "aac" in message

    def test_missing_reported_codec_cannot_be_verified(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(
            probe_payload(
                streams=[
                    video_stream(0, codec_name=None),
                    audio_stream(1, codec_name=None),
                ]
            )
        )

        with pytest.raises(
            OutputValidationError,
            match="video codec could not be determined",
        ):
            validate_media(path, expected_video_codec="h264")
        with pytest.raises(
            OutputValidationError,
            match="audio codec could not be determined",
        ):
            validate_media(path, expected_audio_codec="aac")

    def test_expected_none_codec_requires_absent_stream(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "audio.m4a")
        mock_ffprobe.set_payload(probe_payload(streams=[audio_stream(0)]))

        result = validate_media(path, expected_video_codec="none")
        assert result.has_video is False
        with pytest.raises(
            OutputValidationError,
            match="missing an expected video stream for codec validation",
        ):
            validate_media(path, expected_video_codec="h264")

        path = make_file(tmp_path / "video.mp4")
        mock_ffprobe.set_payload(probe_payload(streams=[video_stream(0)]))
        with pytest.raises(OutputValidationError, match="unexpected video stream"):
            validate_media(path, expected_video_codec="none")
        result = validate_media(path, expected_audio_codec="none")
        assert result.has_audio is False
        with pytest.raises(
            OutputValidationError,
            match="missing an expected audio stream for codec validation",
        ):
            validate_media(path, expected_audio_codec="aac")

        mock_ffprobe.set_payload(probe_payload())
        with pytest.raises(OutputValidationError, match="unexpected audio stream"):
            validate_media(path, expected_audio_codec="none")

    def test_expected_codec_requires_present_stream(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "audio.m4a")
        mock_ffprobe.set_payload(probe_payload(streams=[audio_stream(0)]))

        with pytest.raises(
            OutputValidationError,
            match="missing an expected video stream for codec validation",
        ):
            validate_media(path, expected_video_codec="h264")

        path = make_file(tmp_path / "video.mp4")
        mock_ffprobe.set_payload(probe_payload(streams=[video_stream(0)]))
        with pytest.raises(
            OutputValidationError,
            match="missing an expected audio stream for codec validation",
        ):
            validate_media(path, expected_audio_codec="aac")

    def test_attached_picture_does_not_conflict_with_video_codec_expectation(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(
            probe_payload(
                streams=[
                    video_stream(0, codec_name="h264"),
                    audio_stream(1),
                    video_stream(
                        2,
                        codec_name="mjpeg",
                        width=500,
                        height=500,
                        disposition={"attached_pic": 1},
                    ),
                ]
            )
        )

        result = validate_media(path, expected_video_codec="avc1", expected_audio_codec="mp4a")

        assert result.video_codec == "h264"
        assert len(result.streams) == 3

    def test_unknown_codec_names_compare_normalized(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(
            probe_payload(
                streams=[
                    video_stream(0, codec_name="Custom"),
                    audio_stream(1, codec_name="CustomAudio"),
                ]
            )
        )

        validate_media(
            path,
            expected_video_codec="custom",
            expected_audio_codec="customaudio",
        )

    @pytest.mark.parametrize("name", ["expected_video_codec", "expected_audio_codec"])
    @pytest.mark.parametrize("value", [123, b"h264", object()])
    def test_rejects_invalid_codec_type(
        self,
        mock_ffprobe: FakeFFprobe,
        tmp_path: Path,
        name: str,
        value: object,
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        kwargs: dict[str, Any] = {name: value}

        with pytest.raises(TypeError, match=name):
            validate_media(path, **kwargs)

        assert mock_ffprobe.commands == []

    @pytest.mark.parametrize("name", ["expected_video_codec", "expected_audio_codec"])
    @pytest.mark.parametrize("value", ["", "   ", "\t"])
    def test_rejects_empty_codec_expectation(
        self,
        mock_ffprobe: FakeFFprobe,
        tmp_path: Path,
        name: str,
        value: str,
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        kwargs: dict[str, Any] = {name: value}

        with pytest.raises(ValueError, match=name):
            validate_media(path, **kwargs)

        assert mock_ffprobe.commands == []


class TestBitrateValidation:
    def test_range_accepts_bitrate_inside_bounds(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(probe_payload(bit_rate="1000000"))

        result = validate_media(path, min_bitrate=500000, max_bitrate=1500000)

        assert result.bitrate == 1000000
        validate_media(path, min_bitrate=1000000, max_bitrate=1000000)
        validate_media(path, min_bitrate=1000000.0, max_bitrate=1000000.5)

    def test_bitrate_below_minimum_fails(self, mock_ffprobe: FakeFFprobe, tmp_path: Path) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(probe_payload(bit_rate="1000000"))

        with pytest.raises(OutputValidationError, match="below the minimum") as excinfo:
            validate_media(path, min_bitrate=2000000)

        assert "1000000 bps" in str(excinfo.value)
        assert "2000000 bps" in str(excinfo.value)

    def test_bitrate_above_maximum_fails(self, mock_ffprobe: FakeFFprobe, tmp_path: Path) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(probe_payload(bit_rate="1000000"))

        with pytest.raises(OutputValidationError, match="above the maximum") as excinfo:
            validate_media(path, max_bitrate=500000)

        assert "1000000 bps" in str(excinfo.value)
        assert "500000 bps" in str(excinfo.value)

    def test_bitrate_is_derived_from_size_and_duration_when_missing(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4", b"x" * 1250)
        mock_ffprobe.set_payload(probe_payload(duration="10.0"))

        result = validate_media(path, min_bitrate=1000, max_bitrate=1000)

        assert result.size_bytes == 1250
        assert result.duration == 10.0
        with pytest.raises(OutputValidationError, match="below the minimum"):
            validate_media(path, min_bitrate=1001)
        with pytest.raises(OutputValidationError, match="above the maximum"):
            validate_media(path, max_bitrate=999)

    def test_bitrate_falls_back_to_reported_stream_bitrates(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(
            probe_payload(
                duration=None,
                streams=[
                    video_stream(0, duration="N/A", bit_rate="900000"),
                    audio_stream(1, duration="N/A", bit_rate="128000"),
                ],
            )
        )

        result = validate_media(path, min_bitrate=1028000, max_bitrate=1028000)

        assert result.bitrate == 1028000

    def test_missing_bitrate_fails_when_bounds_supplied(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(
            probe_payload(
                duration=None,
                streams=[
                    video_stream(0, duration="N/A"),
                    audio_stream(1, duration="N/A"),
                ],
            )
        )

        with pytest.raises(OutputValidationError, match="bitrate could not be determined"):
            validate_media(path, min_bitrate=1)

    @pytest.mark.parametrize("name", ["min_bitrate", "max_bitrate"])
    @pytest.mark.parametrize("value", [True, "1000", object()])
    def test_rejects_invalid_bitrate_bound_type(
        self,
        mock_ffprobe: FakeFFprobe,
        tmp_path: Path,
        name: str,
        value: object,
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        kwargs: dict[str, Any] = {name: value}

        with pytest.raises(TypeError, match=name):
            validate_media(path, **kwargs)

        assert mock_ffprobe.commands == []

    @pytest.mark.parametrize("name", ["min_bitrate", "max_bitrate"])
    @pytest.mark.parametrize("value", [0, -1, float("nan"), float("inf"), 10**400])
    def test_rejects_invalid_bitrate_bound_value(
        self,
        mock_ffprobe: FakeFFprobe,
        tmp_path: Path,
        name: str,
        value: float,
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        kwargs: dict[str, Any] = {name: value}

        with pytest.raises(ValueError, match=name):
            validate_media(path, **kwargs)

        assert mock_ffprobe.commands == []

    def test_rejects_inverted_bitrate_range(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")

        with pytest.raises(ValueError, match="min_bitrate must not exceed"):
            validate_media(path, min_bitrate=2000, max_bitrate=1000)

        assert mock_ffprobe.commands == []


class TestExpectedMetadataValidation:
    def test_validation_metadata_can_drive_expectations(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(probe_payload())
        expected = MediaMetadata(
            duration=12.5,
            width=1920,
            height=1080,
            video_codec="h264",
            audio_codec="aac",
        )

        result = validate_media(path, expected_metadata=expected)

        assert result.width == 1920
        assert result.video_codec == "h264"

    @pytest.mark.parametrize(
        ("expected", "match"),
        [
            (MediaMetadata(duration=11.0), "duration mismatch"),
            (MediaMetadata(width=1280), "resolution mismatch"),
            (MediaMetadata(height=720), "resolution mismatch"),
            (MediaMetadata(video_codec="hevc"), "video codec mismatch"),
            (MediaMetadata(audio_codec="opus"), "audio codec mismatch"),
        ],
    )
    def test_expected_metadata_mismatch_fails(
        self,
        mock_ffprobe: FakeFFprobe,
        tmp_path: Path,
        expected: MediaMetadata,
        match: str,
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(probe_payload())

        with pytest.raises(OutputValidationError, match=match):
            validate_media(path, expected_metadata=expected)

    def test_extracted_source_metadata_can_drive_expectations(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(probe_payload())
        source_metadata = ExtractionMediaMetadata(
            source_url="https://example.com/watch?v=abc123",
            title="Example",
            duration=12.5,
            width=1920,
            height=1080,
        )

        result = validate_media(path, expected_metadata=source_metadata)

        assert result.metadata.duration == 12.5

        # Extracted source metadata is webpage-derived and therefore an
        # approximate reference: a shorter page claim than the media is
        # accepted and recorded as metadata drift rather than rejected.
        shorter_claim = ExtractionMediaMetadata(
            source_url="https://example.com/watch?v=abc123",
            duration=8.0,
        )
        drifted = validate_media(path, expected_metadata=shorter_claim)
        assert drifted.duration_check is not None
        assert drifted.duration_check.source.value == "webpage"
        assert drifted.duration_check.exactness.value == "approximate"
        assert drifted.duration_check.outcome.value == "accepted_metadata_drift"

        # A page claim longer than the media is accepted drift by default;
        # strict duration mode may reject it.
        longer_claim = ExtractionMediaMetadata(
            source_url="https://example.com/watch?v=abc123",
            duration=16.0,
        )
        shorter = validate_media(path, expected_metadata=longer_claim)
        assert shorter.duration_check is not None
        assert shorter.duration_check.outcome.value == "accepted_metadata_drift"
        assert shorter.duration_check.difference == pytest.approx(-3.5)
        with pytest.raises(OutputValidationError, match="shorter than the reference"):
            validate_media(
                path,
                expected_metadata=longer_claim,
                strict_duration_drift=True,
            )

        # Validation metadata is measured technical metadata and remains exact.
        with pytest.raises(OutputValidationError, match="duration mismatch"):
            validate_media(
                path,
                expected_metadata=MediaMetadata(duration=11.0),
            )

        # A compatible object with unknown provenance is treated as approximate.
        class CustomMetadata:
            duration = 8.0

        custom = validate_media(path, expected_metadata=CustomMetadata())
        assert custom.duration_check is not None
        assert custom.duration_check.exactness.value == "approximate"
        assert custom.duration_check.outcome.value == "accepted_metadata_drift"

    def test_explicit_arguments_override_expected_metadata(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(probe_payload())
        expected = MediaMetadata(
            duration=12.5,
            width=1920,
            height=1080,
            video_codec="h264",
        )

        with pytest.raises(OutputValidationError, match="duration mismatch"):
            validate_media(
                path,
                expected_metadata=expected,
                expected_duration=8.0,
            )

    @pytest.mark.parametrize("value", ["metadata", 123, b"meta", object()])
    def test_rejects_invalid_expected_metadata_type(
        self,
        mock_ffprobe: FakeFFprobe,
        tmp_path: Path,
        value: object,
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")

        with pytest.raises(TypeError, match="expected_metadata"):
            validate_media(
                path,
                expected_metadata=value,  # type: ignore[arg-type]
            )

        assert mock_ffprobe.commands == []

    def test_invalid_metadata_values_are_validated_before_probe(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")

        with pytest.raises(ValueError, match="expected_duration"):
            validate_media(
                path,
                expected_metadata=MediaMetadata(duration=-1.0),
            )

        assert mock_ffprobe.commands == []


class TestTechnicalValidationCombined:
    def test_all_expectations_can_pass_together(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4", b"combined validation bytes")
        mock_ffprobe.set_payload(probe_payload(duration="12.5", bit_rate="1500000"))

        result = validate_media(
            path,
            expected_container="mp4",
            expect_video=True,
            expect_audio=True,
            expected_duration=12.2,
            expected_width=1920,
            expected_height=1080,
            expected_video_codec="avc1.640028",
            expected_audio_codec="mp4a.40.2",
            min_bitrate=1000000,
            max_bitrate=2000000,
        )

        assert result.path == path
        assert result.metadata.duration == 12.5
        assert mock_ffprobe.options[0]["timeout"] is None

    def test_technical_validation_runs_after_container_and_stream_checks(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(probe_payload())

        with pytest.raises(OutputValidationError, match="container mismatch"):
            validate_media(
                path,
                expected_container="mkv",
                expected_width=1280,
            )

    def test_invalid_technical_args_prevent_probe_execution(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")

        with pytest.raises(ValueError, match="expected_width"):
            validate_media(path, expected_width=0)
        with pytest.raises(ValueError, match="expected_video_codec"):
            validate_media(path, expected_video_codec=" ")
        with pytest.raises(ValueError, match="min_bitrate"):
            validate_media(path, min_bitrate=2000, max_bitrate=1000)

        assert mock_ffprobe.commands == []


class TestMetadataExpectationModels:
    def test_metadata_expectations_defaults_and_validation(self) -> None:
        empty = MetadataExpectations()
        assert empty.source is MetadataSource.FORMAT
        assert empty.has_resolution is False
        assert empty.has_codecs is False

        populated = MetadataExpectations(
            width=426,
            height=240,
            video_codec=" vp9 ",
            audio_codec=" aac ",
            source="format",  # type: ignore[arg-type]
        )
        assert populated.video_codec == "vp9"
        assert populated.audio_codec == "aac"
        assert populated.source is MetadataSource.FORMAT
        assert populated.has_resolution is True
        assert populated.has_codecs is True
        assert populated.video_presence_observed is True
        assert populated.audio_presence_observed is True
        assert populated.video_present is True
        assert populated.audio_present is True

        absent = MetadataExpectations(video_codec=" none ", audio_codec="mp4a")
        assert absent.video_codec == "none"
        assert absent.video_presence_observed is True
        assert absent.video_present is False
        assert absent.audio_presence_observed is True
        assert absent.audio_present is True

        unknown = MetadataExpectations(video_codec="unknown", audio_codec="custom")
        assert unknown.video_presence_observed is True
        assert unknown.video_present is None
        assert unknown.audio_presence_observed is True
        assert unknown.audio_present is None

        missing = MetadataExpectations(width=426, height=240)
        assert missing.video_presence_observed is False
        assert missing.audio_presence_observed is False
        assert missing.video_present is None
        assert missing.audio_present is None

        with pytest.raises(TypeError, match="width"):
            MetadataExpectations(width=True)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="height"):
            MetadataExpectations(height=0)
        with pytest.raises(TypeError, match="video_codec"):
            MetadataExpectations(video_codec=123)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="audio_codec"):
            MetadataExpectations(audio_codec="   ")
        with pytest.raises(TypeError, match="video_present"):
            MetadataExpectations(video_present="yes")  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="audio_presence_observed"):
            MetadataExpectations(audio_presence_observed=1)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="MetadataSource"):
            MetadataExpectations(source="invalid")  # type: ignore[arg-type]

    def test_resolution_check_validation(self) -> None:
        check = ResolutionCheck(
            expected_width=427,
            expected_height=240,
            actual_width=426,
            actual_height=240,
            source=MetadataSource.FORMAT,
            outcome=MetadataOutcome.DIFFERENT,
        )
        assert check.differs is True
        assert check.unverifiable is False

        with pytest.raises(ValueError, match="expected width or height"):
            ResolutionCheck(
                expected_width=None,
                expected_height=None,
                actual_width=426,
                actual_height=240,
                source=MetadataSource.FORMAT,
                outcome=MetadataOutcome.DIFFERENT,
            )
        with pytest.raises(TypeError, match="actual_width"):
            ResolutionCheck(
                expected_width=427,
                expected_height=240,
                actual_width=True,  # type: ignore[arg-type]
                actual_height=240,
                source=MetadataSource.FORMAT,
                outcome=MetadataOutcome.DIFFERENT,
            )
        with pytest.raises(ValueError, match="MetadataOutcome"):
            ResolutionCheck(
                expected_width=427,
                expected_height=240,
                actual_width=426,
                actual_height=240,
                source=MetadataSource.FORMAT,
                outcome="bad",  # type: ignore[arg-type]
            )

    def test_codec_check_validation(self) -> None:
        check = CodecCheck(
            stream="video",
            expected="vp09.00.31.08",
            actual="vp9",
            source=MetadataSource.FORMAT,
            outcome=MetadataOutcome.MATCH,
        )
        assert check.differs is False
        assert check.unverifiable is False

        with pytest.raises(ValueError, match="stream"):
            CodecCheck(
                stream="subtitle",
                expected="h264",
                actual="h264",
                source=MetadataSource.FORMAT,
                outcome=MetadataOutcome.MATCH,
            )
        with pytest.raises(ValueError, match="expected"):
            CodecCheck(
                stream="video",
                expected="   ",
                actual="h264",
                source=MetadataSource.FORMAT,
                outcome=MetadataOutcome.MATCH,
            )
        with pytest.raises(ValueError, match="actual"):
            CodecCheck(
                stream="video",
                expected="h264",
                actual="   ",
                source=MetadataSource.FORMAT,
                outcome=MetadataOutcome.MATCH,
            )
        with pytest.raises(TypeError, match="actual"):
            CodecCheck(
                stream="video",
                expected="h264",
                actual=123,  # type: ignore[arg-type]
                source=MetadataSource.FORMAT,
                outcome=MetadataOutcome.MATCH,
            )

    def test_stream_presence_check_validation(self) -> None:
        check = StreamPresenceCheck(
            stream="audio",
            expected_present=True,
            actual_present=False,
            source=MetadataSource.FORMAT,
            outcome=MetadataOutcome.DIFFERENT,
        )
        assert check.differs is True
        assert check.unverifiable is False

        with pytest.raises(ValueError, match="stream"):
            StreamPresenceCheck(
                stream="subtitle",
                expected_present=True,
                actual_present=False,
                source=MetadataSource.FORMAT,
                outcome=MetadataOutcome.DIFFERENT,
            )
        with pytest.raises(TypeError, match="expected_present"):
            StreamPresenceCheck(
                stream="video",
                expected_present="yes",  # type: ignore[arg-type]
                actual_present=True,
                source=MetadataSource.FORMAT,
                outcome=MetadataOutcome.MATCH,
            )
        with pytest.raises(TypeError, match="actual_present"):
            StreamPresenceCheck(
                stream="video",
                expected_present=True,
                actual_present=1,  # type: ignore[arg-type]
                source=MetadataSource.FORMAT,
                outcome=MetadataOutcome.MATCH,
            )
        with pytest.raises(ValueError, match="MetadataOutcome"):
            StreamPresenceCheck(
                stream="video",
                expected_present=True,
                actual_present=True,
                source=MetadataSource.FORMAT,
                outcome="bad",  # type: ignore[arg-type]
            )

    def test_validated_media_validates_new_diagnostics(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(probe_payload())
        inspection = inspect_media(path)

        with pytest.raises(TypeError, match="resolution_check"):
            ValidatedMedia(
                inspection=inspection,
                resolution_check="bad",  # type: ignore[arg-type]
            )
        with pytest.raises(TypeError, match="codec_checks"):
            ValidatedMedia(
                inspection=inspection,
                codec_checks=("bad",),  # type: ignore[arg-type]
            )
        with pytest.raises(TypeError, match="codec_checks"):
            ValidatedMedia(
                inspection=inspection,
                codec_checks=[],  # type: ignore[arg-type]
            )
        with pytest.raises(TypeError, match="stream_presence_checks"):
            ValidatedMedia(
                inspection=inspection,
                stream_presence_checks=[],  # type: ignore[arg-type]
            )
        with pytest.raises(TypeError, match="StreamPresenceCheck"):
            ValidatedMedia(
                inspection=inspection,
                stream_presence_checks=("bad",),  # type: ignore[arg-type]
            )


class TestDiagnosticResolutionExpectations:
    @pytest.mark.parametrize(
        ("expected_width", "expected_height", "actual_width", "actual_height"),
        [
            (427, 240, 426, 240),
            (853, 480, 852, 480),
        ],
    )
    def test_extractor_dimension_differences_are_non_fatal_diagnostics(
        self,
        mock_ffprobe: FakeFFprobe,
        tmp_path: Path,
        expected_width: int,
        expected_height: int,
        actual_width: int,
        actual_height: int,
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(
            probe_payload(
                streams=[
                    video_stream(0, width=actual_width, height=actual_height),
                    audio_stream(1),
                ]
            )
        )

        result = validate_media(
            path,
            metadata_expectations=MetadataExpectations(
                width=expected_width,
                height=expected_height,
                source=MetadataSource.FORMAT,
            ),
        )

        check = result.resolution_check
        assert check is not None
        assert check.outcome is MetadataOutcome.DIFFERENT
        assert check.differs is True
        assert check.unverifiable is False
        assert check.expected_width == expected_width
        assert check.expected_height == expected_height
        assert check.actual_width == actual_width
        assert check.actual_height == actual_height
        assert check.source is MetadataSource.FORMAT
        assert result.width == actual_width
        assert result.height == actual_height

    def test_matching_extractor_dimensions_are_recorded_as_match(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(
            probe_payload(streams=[video_stream(0, width=426, height=240), audio_stream(1)])
        )

        result = validate_media(
            path,
            metadata_expectations=MetadataExpectations(
                width=426,
                height=240,
                source=MetadataSource.FORMAT,
            ),
        )

        check = result.resolution_check
        assert check is not None
        assert check.outcome is MetadataOutcome.MATCH
        assert check.differs is False
        assert check.unverifiable is False

    def test_missing_actual_dimensions_are_unverifiable_diagnostic(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(
            probe_payload(
                streams=[
                    video_stream(0, width="N/A", height="N/A"),
                    audio_stream(1),
                ]
            )
        )

        result = validate_media(
            path,
            metadata_expectations=MetadataExpectations(
                width=427,
                height=240,
                source=MetadataSource.FORMAT,
            ),
        )

        check = result.resolution_check
        assert check is not None
        assert check.outcome is MetadataOutcome.UNVERIFIABLE
        assert check.unverifiable is True
        assert check.differs is False
        assert check.actual_width is None
        assert check.actual_height is None

    def test_explicit_resolution_mismatch_remains_fatal(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(
            probe_payload(streams=[video_stream(0, width=426, height=240), audio_stream(1)])
        )

        with pytest.raises(OutputValidationError, match="resolution mismatch"):
            validate_media(path, expected_width=427)

        # A diagnostic expectation does not mask an explicit mismatch.
        with pytest.raises(OutputValidationError, match="resolution mismatch"):
            validate_media(
                path,
                expected_width=427,
                metadata_expectations=MetadataExpectations(
                    width=426,
                    height=240,
                    source=MetadataSource.FORMAT,
                ),
            )

    def test_explicit_matching_dimensions_take_precedence_over_diagnostics(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(
            probe_payload(streams=[video_stream(0, width=426, height=240), audio_stream(1)])
        )

        result = validate_media(
            path,
            expected_width=426,
            expected_height=240,
            metadata_expectations=MetadataExpectations(
                width=427,
                height=240,
                source=MetadataSource.FORMAT,
            ),
        )

        assert result.width == 426
        assert result.height == 240
        assert result.resolution_check is None

    def test_extracted_source_metadata_dimensions_are_diagnostic_webpage_source(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(
            probe_payload(streams=[video_stream(0, width=426, height=240), audio_stream(1)])
        )
        source_metadata = ExtractionMediaMetadata(
            source_url="https://example.com/watch?v=abc123",
            title="Example",
            duration=12.5,
            width=427,
            height=240,
        )

        result = validate_media(path, expected_metadata=source_metadata)

        check = result.resolution_check
        assert check is not None
        assert check.outcome is MetadataOutcome.DIFFERENT
        assert check.source is MetadataSource.WEBPAGE
        assert check.expected_width == 427
        assert check.actual_width == 426

    def test_unknown_metadata_object_dimensions_are_diagnostic_unknown_source(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        class CustomMetadata:
            width = 427
            height = 240

        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(
            probe_payload(streams=[video_stream(0, width=426, height=240), audio_stream(1)])
        )

        result = validate_media(path, expected_metadata=CustomMetadata())

        check = result.resolution_check
        assert check is not None
        assert check.outcome is MetadataOutcome.DIFFERENT
        assert check.source is MetadataSource.UNKNOWN

    def test_structural_video_presence_remains_fatal_with_diagnostics(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "audio.m4a")
        mock_ffprobe.set_payload(probe_payload(streams=[audio_stream(0)]))

        with pytest.raises(
            OutputValidationError,
            match="missing an expected video stream",
        ):
            validate_media(
                path,
                expect_video=True,
                metadata_expectations=MetadataExpectations(
                    width=427,
                    height=240,
                    source=MetadataSource.FORMAT,
                ),
            )

    def test_no_playable_streams_remains_fatal_with_diagnostics(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "empty.mp4")
        mock_ffprobe.set_payload(probe_payload(streams=[]))

        with pytest.raises(InvalidMediaFormatError, match="no audio or video streams"):
            validate_media(
                path,
                metadata_expectations=MetadataExpectations(
                    width=427,
                    height=240,
                    source=MetadataSource.FORMAT,
                ),
            )


class TestDiagnosticCodecExpectations:
    @pytest.mark.parametrize(
        ("expected_video", "actual_video"),
        [
            ("vp09.00.31.08", "vp9"),
            ("vp09", "vp9"),
            ("vp08.00.41.08", "vp8"),
            ("vp08", "vp8"),
            ("vc-1", "vc1"),
            ("avc1.640028", "h264"),
        ],
    )
    def test_extractor_codec_aliases_match_diagnostically(
        self,
        mock_ffprobe: FakeFFprobe,
        tmp_path: Path,
        expected_video: str,
        actual_video: str,
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(
            probe_payload(
                streams=[
                    video_stream(0, codec_name=actual_video),
                    audio_stream(1),
                ]
            )
        )

        result = validate_media(
            path,
            metadata_expectations=MetadataExpectations(
                video_codec=expected_video,
                audio_codec="mp4a.40.2",
                source=MetadataSource.FORMAT,
            ),
        )

        video_check = next(check for check in result.codec_checks if check.stream == "video")
        assert video_check.outcome is MetadataOutcome.MATCH
        assert video_check.differs is False
        assert video_check.expected == expected_video
        assert video_check.actual == actual_video
        assert video_check.source is MetadataSource.FORMAT
        audio_check = next(check for check in result.codec_checks if check.stream == "audio")
        assert audio_check.outcome is MetadataOutcome.MATCH

    def test_known_incompatible_codecs_are_different_diagnostics(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(probe_payload())

        result = validate_media(
            path,
            metadata_expectations=MetadataExpectations(
                video_codec="hevc",
                audio_codec="opus",
                source=MetadataSource.FORMAT,
            ),
        )

        video_check = next(check for check in result.codec_checks if check.stream == "video")
        audio_check = next(check for check in result.codec_checks if check.stream == "audio")
        assert video_check.outcome is MetadataOutcome.DIFFERENT
        assert video_check.differs is True
        assert audio_check.outcome is MetadataOutcome.DIFFERENT
        assert audio_check.differs is True

    @pytest.mark.parametrize(
        ("expected_video", "actual_video"),
        [
            ("custom", "h264"),
            ("unknown", "h264"),
            ("h264", "Custom"),
        ],
    )
    def test_unrecognized_codec_names_are_unverifiable_diagnostics(
        self,
        mock_ffprobe: FakeFFprobe,
        tmp_path: Path,
        expected_video: str,
        actual_video: str,
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(
            probe_payload(
                streams=[
                    video_stream(0, codec_name=actual_video),
                    audio_stream(1),
                ]
            )
        )

        result = validate_media(
            path,
            metadata_expectations=MetadataExpectations(
                video_codec=expected_video,
                source=MetadataSource.FORMAT,
            ),
        )

        video_check = next(check for check in result.codec_checks if check.stream == "video")
        assert video_check.outcome is MetadataOutcome.UNVERIFIABLE
        assert video_check.unverifiable is True
        assert video_check.differs is False

    def test_missing_actual_codec_name_is_unverifiable_diagnostic(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(
            probe_payload(
                streams=[
                    video_stream(0, codec_name=None),
                    audio_stream(1),
                ]
            )
        )

        result = validate_media(
            path,
            metadata_expectations=MetadataExpectations(
                video_codec="h264",
                source=MetadataSource.FORMAT,
            ),
        )

        video_check = next(check for check in result.codec_checks if check.stream == "video")
        assert video_check.outcome is MetadataOutcome.UNVERIFIABLE
        assert video_check.actual is None

    @pytest.mark.parametrize(
        ("expected_video", "actual_video"),
        [
            ("vp09.00.31.08", "vp9"),
            ("vp08", "vp8"),
            ("vc-1", "vc1"),
            ("VP09.00.31.08", "VP9"),
        ],
    )
    def test_explicit_equivalent_codec_aliases_pass(
        self,
        mock_ffprobe: FakeFFprobe,
        tmp_path: Path,
        expected_video: str,
        actual_video: str,
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(
            probe_payload(
                streams=[
                    video_stream(0, codec_name=actual_video),
                    audio_stream(1),
                ]
            )
        )

        result = validate_media(path, expected_video_codec=expected_video)

        assert result.video_codec == actual_video

    def test_explicit_incompatible_codec_remains_fatal(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(
            probe_payload(streams=[video_stream(0, codec_name="vp9"), audio_stream(1)])
        )

        with pytest.raises(OutputValidationError, match="video codec mismatch"):
            validate_media(path, expected_video_codec="vp8")

    def test_explicit_codec_mismatch_not_masked_by_diagnostics(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(probe_payload())

        with pytest.raises(OutputValidationError, match="video codec mismatch"):
            validate_media(
                path,
                expected_video_codec="hevc",
                metadata_expectations=MetadataExpectations(
                    video_codec="h264",
                    source=MetadataSource.FORMAT,
                ),
            )

    def test_explicit_audio_codec_ac3_alias_passes_and_incompatible_fails(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(
            probe_payload(
                streams=[
                    video_stream(0, codec_name="h264"),
                    audio_stream(1, codec_name="ac3"),
                ]
            )
        )

        result = validate_media(path, expected_audio_codec="ac-3")
        assert result.audio_codec == "ac3"

        with pytest.raises(OutputValidationError, match="audio codec mismatch"):
            validate_media(path, expected_audio_codec="opus")

    def test_extractor_ac3_alias_matches_diagnostically(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(
            probe_payload(
                streams=[
                    video_stream(0, codec_name="h264"),
                    audio_stream(1, codec_name="ac3"),
                ]
            )
        )

        result = validate_media(
            path,
            metadata_expectations=MetadataExpectations(
                video_codec="avc1",
                audio_codec="ac-3",
                source=MetadataSource.FORMAT,
            ),
        )

        audio_codec = next(check for check in result.codec_checks if check.stream == "audio")
        assert audio_codec.outcome is MetadataOutcome.MATCH
        audio_presence = next(
            check for check in result.stream_presence_checks if check.stream == "audio"
        )
        assert audio_presence.outcome is MetadataOutcome.MATCH

    @pytest.mark.parametrize("extractor_codec", ["dvh1", "dvhe"])
    def test_dolby_vision_codec_tags_remain_unmapped_and_unverifiable(
        self,
        mock_ffprobe: FakeFFprobe,
        tmp_path: Path,
        extractor_codec: str,
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(
            probe_payload(
                streams=[
                    video_stream(0, codec_name="hevc"),
                    audio_stream(1),
                ]
            )
        )

        result = validate_media(
            path,
            metadata_expectations=MetadataExpectations(
                video_codec=extractor_codec,
                source=MetadataSource.FORMAT,
            ),
        )

        video_codec = next(check for check in result.codec_checks if check.stream == "video")
        assert video_codec.outcome is MetadataOutcome.UNVERIFIABLE
        video_presence = next(
            check for check in result.stream_presence_checks if check.stream == "video"
        )
        assert video_presence.outcome is MetadataOutcome.UNVERIFIABLE
        assert video_presence.expected_present is None
        assert video_presence.actual_present is True


class TestDiagnosticStreamPresenceExpectations:
    def test_extractor_presence_mismatches_are_recorded_as_diagnostics(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "video.mp4")
        mock_ffprobe.set_payload(probe_payload(streams=[video_stream(0)]))

        result = validate_media(
            path,
            metadata_expectations=MetadataExpectations(
                video_codec="avc1",
                audio_codec="mp4a",
                source=MetadataSource.FORMAT,
            ),
        )

        checks = {check.stream: check for check in result.stream_presence_checks}
        assert checks["video"].outcome is MetadataOutcome.MATCH
        assert checks["video"].expected_present is True
        assert checks["video"].actual_present is True
        assert checks["audio"].outcome is MetadataOutcome.DIFFERENT
        assert checks["audio"].expected_present is True
        assert checks["audio"].actual_present is False
        assert checks["audio"].source is MetadataSource.FORMAT

    def test_extractor_none_records_expected_absence_diagnostic(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "media.mp4")
        mock_ffprobe.set_payload(probe_payload())

        result = validate_media(
            path,
            metadata_expectations=MetadataExpectations(
                video_codec="none",
                audio_codec="mp4a",
                source=MetadataSource.FORMAT,
            ),
        )

        checks = {check.stream: check for check in result.stream_presence_checks}
        assert checks["video"].outcome is MetadataOutcome.DIFFERENT
        assert checks["video"].expected_present is False
        assert checks["video"].actual_present is True
        assert checks["audio"].outcome is MetadataOutcome.MATCH
        assert not any(check.stream == "video" for check in result.codec_checks)

    @pytest.mark.parametrize("extractor_codec", ["unknown", "custom"])
    def test_unknown_or_unrecognized_extractor_codec_is_unverifiable(
        self,
        mock_ffprobe: FakeFFprobe,
        tmp_path: Path,
        extractor_codec: str,
    ) -> None:
        path = make_file(tmp_path / "media.mp4")
        mock_ffprobe.set_payload(probe_payload())

        result = validate_media(
            path,
            metadata_expectations=MetadataExpectations(
                video_codec=extractor_codec,
                source=MetadataSource.FORMAT,
            ),
        )

        check = next(check for check in result.stream_presence_checks if check.stream == "video")
        assert check.outcome is MetadataOutcome.UNVERIFIABLE
        assert check.expected_present is None
        assert check.actual_present is True
        assert check.unverifiable is True
        assert check.differs is False

    def test_missing_extractor_codec_records_no_presence_observation(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "media.mp4")
        mock_ffprobe.set_payload(probe_payload())

        result = validate_media(
            path,
            metadata_expectations=MetadataExpectations(
                width=426,
                height=240,
                source=MetadataSource.FORMAT,
            ),
        )

        assert result.stream_presence_checks == ()

    def test_explicit_stream_expectation_remains_fatal_with_uncertain_observation(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "media.m4a")
        mock_ffprobe.set_payload(probe_payload(streams=[audio_stream(0)]))

        with pytest.raises(OutputValidationError, match="missing an expected video stream"):
            validate_media(
                path,
                expect_video=True,
                metadata_expectations=MetadataExpectations(
                    video_codec="unknown",
                    source=MetadataSource.FORMAT,
                ),
            )

    def test_explicit_absence_requirement_and_extractor_presence_stay_separate(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "media.m4a")
        mock_ffprobe.set_payload(probe_payload(streams=[audio_stream(0)]))

        result = validate_media(
            path,
            expect_video=False,
            metadata_expectations=MetadataExpectations(
                video_codec="avc1",
                audio_codec="mp4a",
                source=MetadataSource.FORMAT,
            ),
        )

        checks = {check.stream: check for check in result.stream_presence_checks}
        assert checks["video"].outcome is MetadataOutcome.DIFFERENT
        assert checks["video"].expected_present is True
        assert checks["video"].actual_present is False
        assert checks["audio"].outcome is MetadataOutcome.MATCH
