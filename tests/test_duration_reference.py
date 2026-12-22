"""Unit coverage for provenance-aware duration references and their policy.

These tests exercise :mod:`mediaforge_cli.duration` and the duration comparison
inside :func:`mediaforge_cli.validation.validate_media` with a fake FFprobe, so
the exact policy is pinned without any real media or network access.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from mediaforge_cli import validation as validation_module
from mediaforge_cli.duration import (
    DEFAULT_DURATION_TOLERANCE,
    DurationExactness,
    DurationOutcome,
    DurationReference,
    DurationSource,
    compare_durations,
)
from mediaforge_cli.errors import (
    InvalidMediaFormatError,
    MediaCompletenessError,
    OutputValidationError,
)
from mediaforge_cli.validation import (
    MediaStream,
    ValidatedMedia,
    inspect_media,
    validate_media,
)

FAKE_FFPROBE = Path("/fake/tools/ffprobe")
MP4_FORMAT_NAME = "mov,mp4,m4a,3gp,3g2,mj2"

WEBPAGE = DurationSource.WEBPAGE
FORMAT = DurationSource.FORMAT
EXACT = DurationExactness.EXACT
APPROXIMATE = DurationExactness.APPROXIMATE


def make_file(path: Path, content: bytes = b"media bytes") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path.resolve()


def video_stream(
    index: int = 0,
    *,
    duration: Any = "10.0",
    start_time: Any = None,
    avg_frame_rate: Any = "25/1",
    **extra: Any,
) -> dict[str, Any]:
    stream: dict[str, Any] = {
        "index": index,
        "codec_type": "video",
        "codec_name": "h264",
        "width": 64,
        "height": 48,
        "pix_fmt": "yuv420p",
        "duration": duration,
        "avg_frame_rate": avg_frame_rate,
    }
    if start_time is not None:
        stream["start_time"] = start_time
    stream.update(extra)
    return stream


def audio_stream(
    index: int = 1,
    *,
    duration: Any = "10.0",
    start_time: Any = None,
    **extra: Any,
) -> dict[str, Any]:
    stream: dict[str, Any] = {
        "index": index,
        "codec_type": "audio",
        "codec_name": "aac",
        "sample_rate": "44100",
        "channels": 2,
        "duration": duration,
        "avg_frame_rate": "0/0",
    }
    if start_time is not None:
        stream["start_time"] = start_time
    stream.update(extra)
    return stream


def probe_payload(
    *,
    duration: Any = "10.0",
    streams: list[Any] | None = None,
    format_name: str = MP4_FORMAT_NAME,
) -> dict[str, Any]:
    if streams is None:
        streams = [video_stream(), audio_stream()]
    format_info: dict[str, Any] = {"format_name": format_name}
    if duration is not None:
        format_info["duration"] = duration
    return {"format": format_info, "streams": streams}


class FakeFFprobe:
    def __init__(self) -> None:
        self.stdout = ""
        self.stderr = ""
        self.returncode = 0

    def find(self, executable: object = None) -> Path:
        return FAKE_FFPROBE

    def run(self, command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            list(command),
            self.returncode,
            stdout=self.stdout,
            stderr=self.stderr,
        )

    def set_payload(self, payload: dict[str, Any]) -> None:
        self.stdout = json.dumps(payload)
        self.stderr = ""
        self.returncode = 0


@pytest.fixture
def mock_ffprobe(monkeypatch: pytest.MonkeyPatch) -> FakeFFprobe:
    fake = FakeFFprobe()
    monkeypatch.setattr(validation_module, "find_ffprobe", fake.find)
    monkeypatch.setattr(validation_module.subprocess, "run", fake.run)
    return fake


class TestDurationReferenceModel:
    def test_defaults_are_exact_caller_reference(self) -> None:
        reference = DurationReference(123.5)

        assert reference.seconds == 123.5
        assert reference.source is DurationSource.CALLER
        assert reference.exactness is DurationExactness.EXACT
        assert reference.is_approximate is False

    def test_accepts_enums_and_their_string_values(self) -> None:
        reference = DurationReference(
            569,
            source="webpage",  # type: ignore[arg-type]
            exactness="approximate",  # type: ignore[arg-type]
        )

        assert reference.source is DurationSource.WEBPAGE
        assert reference.exactness is DurationExactness.APPROXIMATE
        assert reference.is_approximate is True
        assert isinstance(reference.seconds, float)

    @pytest.mark.parametrize("value", [True, "12.5", object(), None])
    def test_rejects_non_numeric_seconds(self, value: object) -> None:
        with pytest.raises(TypeError, match="seconds"):
            DurationReference(value)  # type: ignore[arg-type]

    @pytest.mark.parametrize("value", [0, -1, float("nan"), float("inf"), 10**400])
    def test_rejects_invalid_seconds(self, value: float) -> None:
        with pytest.raises(ValueError, match="seconds"):
            DurationReference(value)


class TestCompareDurations:
    def test_exact_reference_within_tolerance_matches(self) -> None:
        check = compare_durations(DurationReference(10.0, FORMAT, EXACT), 10.4)

        assert check.outcome is DurationOutcome.MATCH
        assert check.accepted is True
        assert check.drifted is False
        assert check.difference == pytest.approx(0.4)

    def test_exact_reference_rejects_shortfall_and_surplus(self) -> None:
        reference = DurationReference(10.0, FORMAT, EXACT)

        shortfall = compare_durations(reference, 8.9)
        surplus = compare_durations(reference, 12.1)

        assert shortfall.outcome is DurationOutcome.MISMATCH
        assert shortfall.difference == pytest.approx(-1.1)
        assert surplus.outcome is DurationOutcome.MISMATCH
        assert surplus.difference == pytest.approx(2.1)

    def test_exact_reference_rejects_five_second_surplus(self) -> None:
        check = compare_durations(DurationReference(10.0, FORMAT, EXACT), 15.0)

        assert check.outcome is DurationOutcome.MISMATCH
        assert check.accepted is False

    def test_approximate_reference_accepts_surplus_as_metadata_drift(self) -> None:
        # The reported incident: a site claiming 569 s for 572.325733 s of media.
        check = compare_durations(
            DurationReference(569.0, WEBPAGE, APPROXIMATE),
            572.325733,
        )

        assert check.outcome is DurationOutcome.ACCEPTED_METADATA_DRIFT
        assert check.accepted is True
        assert check.drifted is True
        assert check.difference == pytest.approx(3.325733)
        assert check.tolerance == DEFAULT_DURATION_TOLERANCE

    def test_approximate_reference_accepts_integer_rounding(self) -> None:
        check = compare_durations(DurationReference(10.0, WEBPAGE, APPROXIMATE), 10.4)

        assert check.outcome is DurationOutcome.MATCH
        assert check.drifted is False

    def test_approximate_reference_rejects_shortfall_beyond_tolerance(self) -> None:
        check = compare_durations(DurationReference(600.0, WEBPAGE, APPROXIMATE), 572.325733)

        assert check.outcome is DurationOutcome.MISMATCH
        assert check.difference == pytest.approx(-27.674267)

    def test_approximate_reference_accepts_shortfall_within_tolerance(self) -> None:
        check = compare_durations(DurationReference(10.0, WEBPAGE, APPROXIMATE), 9.2)

        assert check.outcome is DurationOutcome.MATCH

    def test_unknown_actual_duration_is_unverifiable(self) -> None:
        check = compare_durations(DurationReference(10.0, WEBPAGE, APPROXIMATE), None)

        assert check.outcome is DurationOutcome.UNVERIFIABLE
        assert check.accepted is False
        assert check.actual is None
        assert check.difference is None

    def test_tolerance_boundary_is_inclusive_and_deterministic(self) -> None:
        reference = DurationReference(10.0, FORMAT, EXACT)

        assert compare_durations(reference, 11.0).outcome is DurationOutcome.MATCH
        assert compare_durations(reference, 9.0).outcome is DurationOutcome.MATCH
        assert compare_durations(reference, 11.001).outcome is DurationOutcome.MISMATCH
        assert compare_durations(reference, 8.999).outcome is DurationOutcome.MISMATCH

    def test_tolerance_boundary_is_inclusive_for_approximate_shortfall(self) -> None:
        reference = DurationReference(10.0, WEBPAGE, APPROXIMATE)

        assert compare_durations(reference, 9.0).outcome is DurationOutcome.MATCH
        assert compare_durations(reference, 8.999).outcome is DurationOutcome.MISMATCH

    def test_frame_interval_widens_tolerance_to_two_frames(self) -> None:
        reference = DurationReference(10.0, FORMAT, EXACT)

        strict = compare_durations(reference, 10.05, tolerance=0.0)
        widened = compare_durations(reference, 10.05, tolerance=0.0, frame_interval=0.04)

        assert strict.outcome is DurationOutcome.MISMATCH
        assert widened.outcome is DurationOutcome.MATCH
        assert widened.tolerance == pytest.approx(0.08)

    def test_configured_tolerance_is_never_narrowed(self) -> None:
        reference = DurationReference(10.0, FORMAT, EXACT)

        check = compare_durations(reference, 12.2, tolerance=2.5, frame_interval=0.04)

        assert check.outcome is DurationOutcome.MATCH
        assert check.tolerance == pytest.approx(2.5)

    @pytest.mark.parametrize("tolerance", [-0.1, float("nan"), float("inf")])
    def test_rejects_invalid_tolerance(self, tolerance: float) -> None:
        with pytest.raises(ValueError, match="tolerance"):
            compare_durations(DurationReference(10.0), 10.0, tolerance=tolerance)

    @pytest.mark.parametrize("interval", [0, -1, float("nan")])
    def test_rejects_invalid_frame_interval(self, interval: float) -> None:
        with pytest.raises(ValueError, match="frame_interval"):
            compare_durations(DurationReference(10.0), 10.0, frame_interval=interval)

    def test_rejects_non_reference(self) -> None:
        with pytest.raises(TypeError, match="DurationReference"):
            compare_durations(10.0, 10.0)  # type: ignore[arg-type]


class TestMediaStreamTimingModel:
    def test_start_time_defaults_to_none_and_accepts_negative_offsets(self) -> None:
        stream = MediaStream(index=0, codec_type="video")

        assert stream.start_time is None
        assert stream.frame_rate is None

        offset = MediaStream(index=0, codec_type="video", start_time=-1.4)
        assert offset.start_time == -1.4

    def test_frame_rate_must_be_positive(self) -> None:
        with pytest.raises(ValueError, match="frame_rate"):
            MediaStream(index=0, codec_type="video", frame_rate=0)

    def test_non_finite_start_time_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="start_time"):
            MediaStream(index=0, codec_type="video", start_time=float("nan"))


class TestValidateMediaDurationPolicy:
    def test_exact_match_is_accepted(self, mock_ffprobe: FakeFFprobe, tmp_path: Path) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(probe_payload(duration="10.0"))

        result = validate_media(
            path,
            duration_reference=DurationReference(10.0, FORMAT, EXACT),
        )

        assert result.duration_check is not None
        assert result.duration_check.outcome is DurationOutcome.MATCH

    def test_integer_rounding_of_approximate_metadata_is_accepted(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(probe_payload(duration="10.42"))

        result = validate_media(
            path,
            duration_reference=DurationReference(10.0, WEBPAGE, APPROXIMATE),
        )

        assert result.duration_check is not None
        assert result.duration_check.outcome is DurationOutcome.MATCH

    def test_approximate_understatement_is_accepted_and_recorded(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(probe_payload(duration="572.325733"))

        result = validate_media(
            path,
            duration_reference=DurationReference(569.0, WEBPAGE, APPROXIMATE),
        )

        check = result.duration_check
        assert check is not None
        assert check.outcome is DurationOutcome.ACCEPTED_METADATA_DRIFT
        assert check.drifted is True
        assert check.expected == 569.0
        assert check.actual == pytest.approx(572.325733)
        assert check.source is DurationSource.WEBPAGE

    def test_approximate_overstatement_beyond_tolerance_is_rejected(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(probe_payload(duration="572.325733"))

        with pytest.raises(OutputValidationError, match="duration mismatch") as excinfo:
            validate_media(
                path,
                duration_reference=DurationReference(600.0, WEBPAGE, APPROXIMATE),
            )

        message = str(excinfo.value)
        assert "600" in message
        assert "shorter than the reference" in message

    def test_exact_surplus_is_rejected(self, mock_ffprobe: FakeFFprobe, tmp_path: Path) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(probe_payload(duration="15.0"))

        with pytest.raises(OutputValidationError, match="duration mismatch") as excinfo:
            validate_media(
                path,
                duration_reference=DurationReference(10.0, FORMAT, EXACT),
            )

        assert "longer than the reference" in str(excinfo.value)

    def test_exact_shortfall_is_rejected(self, mock_ffprobe: FakeFFprobe, tmp_path: Path) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(probe_payload(duration="6.0"))

        with pytest.raises(OutputValidationError, match="duration mismatch"):
            validate_media(
                path,
                duration_reference=DurationReference(10.0, FORMAT, EXACT),
            )

    def test_legacy_expected_duration_is_treated_as_exact(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(probe_payload(duration="12.5"))

        result = validate_media(path, expected_duration=12.5)

        assert result.duration_check is not None
        assert result.duration_check.outcome is DurationOutcome.MATCH
        assert result.duration_check.source is DurationSource.CALLER
        assert result.duration_check.exactness is DurationExactness.EXACT

    def test_legacy_expected_duration_still_rejects_large_surplus(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(probe_payload(duration="20.0"))

        with pytest.raises(OutputValidationError, match="duration mismatch"):
            validate_media(path, expected_duration=12.5)

    def test_legacy_duration_tolerance_is_honoured(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(probe_payload(duration="12.5"))

        validate_media(path, expected_duration=10.0, duration_tolerance=2.5)
        with pytest.raises(OutputValidationError, match="duration mismatch"):
            validate_media(path, expected_duration=10.0, duration_tolerance=2.0)

    def test_conflicting_duration_arguments_are_rejected(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")

        with pytest.raises(ValueError, match="conflicts"):
            validate_media(
                path,
                expected_duration=10.0,
                duration_reference=DurationReference(10.0, FORMAT, EXACT),
            )

    def test_invalid_duration_reference_type_is_rejected(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")

        with pytest.raises(TypeError, match="duration_reference"):
            validate_media(path, duration_reference=10.0)  # type: ignore[arg-type]

    def test_frame_aware_tolerance_applies_through_validation(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(
            probe_payload(
                duration="10.05",
                streams=[
                    video_stream(duration="10.05", avg_frame_rate="25/1"),
                    audio_stream(duration="10.05"),
                ],
            )
        )

        result = validate_media(
            path,
            duration_reference=DurationReference(10.0, FORMAT, EXACT),
            duration_tolerance=0.0,
        )

        assert result.duration_check is not None
        assert result.duration_check.tolerance == pytest.approx(0.08)
        assert result.duration_check.outcome is DurationOutcome.MATCH


class TestUnknownDuration:
    def test_unknown_duration_raises_completeness_error(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(
            probe_payload(
                duration=None,
                streams=[
                    video_stream(duration="N/A"),
                    audio_stream(duration="N/A"),
                ],
            )
        )

        with pytest.raises(MediaCompletenessError) as excinfo:
            validate_media(
                path,
                duration_reference=DurationReference(10.0, WEBPAGE, APPROXIMATE),
            )

        message = str(excinfo.value)
        assert "duration could not be determined" in message
        assert "completeness cannot be verified" in message
        # Not a fabricated numerical mismatch, and not an invalid-media error.
        assert "duration mismatch" not in message
        assert not isinstance(excinfo.value, InvalidMediaFormatError)
        assert isinstance(excinfo.value, OutputValidationError)

    def test_unknown_duration_without_reference_is_accepted(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(
            probe_payload(
                duration=None,
                streams=[
                    video_stream(duration="N/A"),
                    audio_stream(duration="N/A"),
                ],
            )
        )

        result = validate_media(path)

        assert result.duration_check is None


class TestStreamConsistency:
    def test_matching_stream_durations_are_accepted(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(
            probe_payload(
                duration="10.0",
                streams=[video_stream(duration="10.0"), audio_stream(duration="10.0")],
            )
        )

        result = validate_media(path, duration_reference=None)

        assert result.duration is None or result.duration == 10.0

    def test_stream_duration_mismatch_is_rejected(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(
            probe_payload(
                duration="10.0",
                streams=[video_stream(duration="6.0"), audio_stream(duration="10.0")],
            )
        )

        with pytest.raises(OutputValidationError, match="audio and video durations disagree"):
            validate_media(path)

    def test_stream_duration_tolerance_is_configurable(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(path := tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(
            probe_payload(
                duration="12.0",
                streams=[video_stream(duration="10.0"), audio_stream(duration="12.0")],
            )
        )

        validate_media(path, stream_duration_tolerance=2.5)
        with pytest.raises(OutputValidationError, match="audio and video durations disagree"):
            validate_media(path, stream_duration_tolerance=1.0)

    def test_audio_only_media_is_accepted(self, mock_ffprobe: FakeFFprobe, tmp_path: Path) -> None:
        path = make_file(tmp_path / "audio.m4a")
        mock_ffprobe.set_payload(
            probe_payload(
                duration="10.0",
                streams=[audio_stream(index=0, duration="10.0")],
            )
        )

        validate_media(path, expect_video=False, expect_audio=True)

    def test_video_only_media_is_accepted(self, mock_ffprobe: FakeFFprobe, tmp_path: Path) -> None:
        path = make_file(tmp_path / "video.mp4")
        mock_ffprobe.set_payload(
            probe_payload(
                duration="10.0",
                streams=[video_stream(index=0, duration="10.0")],
            )
        )

        validate_media(path, expect_video=True, expect_audio=False)

    def test_container_offset_is_reconciled_with_stream_timestamps(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        # Container duration includes the initial video DTS offset.
        mock_ffprobe.set_payload(
            probe_payload(
                duration="10.066733",
                streams=[
                    video_stream(duration="10.0", start_time="0.066733"),
                    audio_stream(duration="10.0", start_time="0.0"),
                ],
            )
        )

        validate_media(path)

    def test_container_with_mpegts_span_convention_is_accepted(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "stream.ts")
        # MPEG-TS reports non-zero stream start times and a container duration
        # that spans from the earliest start to the latest end.
        mock_ffprobe.set_payload(
            probe_payload(
                duration="8.023222",
                format_name="mpegts",
                streams=[
                    video_stream(duration="8.0", start_time="1.423222"),
                    audio_stream(duration="7.964433", start_time="1.4"),
                ],
            )
        )

        validate_media(path)

    def test_container_duration_inconsistent_with_streams_is_rejected(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(
            probe_payload(
                duration="10.0",
                streams=[
                    video_stream(duration="6.0", start_time="0.0"),
                    audio_stream(duration="6.0", start_time="0.0"),
                ],
            )
        )

        # The A/V agreement check fires first; keep durations equal and the
        # container stale to isolate the reconciliation check.
        mock_ffprobe.set_payload(
            probe_payload(
                duration="10.0",
                streams=[
                    video_stream(duration="6.0", start_time="0.0"),
                    audio_stream(duration="6.0", start_time="0.0"),
                ],
            )
        )

        with pytest.raises(OutputValidationError, match="container duration is inconsistent"):
            validate_media(path)

    def test_missing_timestamps_skip_reconciliation(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        # No start_time at all: the relationship cannot be checked and must
        # not be guessed.
        mock_ffprobe.set_payload(
            probe_payload(
                duration="12.5",
                streams=[video_stream(duration="10.0"), audio_stream(duration="10.0")],
            )
        )

        validate_media(path)

    def test_missing_stream_durations_skip_reconciliation(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mkv")
        # Matroska reports container duration but no per-stream durations.
        mock_ffprobe.set_payload(
            probe_payload(
                duration="8.023",
                format_name="matroska,webm",
                streams=[
                    video_stream(duration="N/A"),
                    audio_stream(duration="N/A"),
                ],
            )
        )

        validate_media(path)


class TestValidatedMediaCompatibility:
    def test_duration_check_defaults_to_none(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(probe_payload(duration="10.0"))

        inspection = inspect_media(path)
        result = ValidatedMedia(inspection=inspection)

        assert result.duration_check is None
        assert result.metadata is inspection
        assert result.duration == 10.0

    def test_rejects_invalid_duration_check(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(probe_payload(duration="10.0"))
        inspection = inspect_media(path)

        with pytest.raises(TypeError, match="duration_check"):
            ValidatedMedia(inspection=inspection, duration_check="drift")  # type: ignore[arg-type]

    def test_inspection_captures_start_time_and_frame_rate(
        self, mock_ffprobe: FakeFFprobe, tmp_path: Path
    ) -> None:
        path = make_file(tmp_path / "movie.mp4")
        mock_ffprobe.set_payload(
            probe_payload(
                duration="10.066733",
                streams=[
                    video_stream(
                        duration="10.0",
                        start_time="0.066733",
                        avg_frame_rate="30000/1001",
                    ),
                    audio_stream(duration="10.0", start_time="0.0"),
                ],
            )
        )

        inspection = inspect_media(path)

        video = inspection.video_streams[0]
        assert video.start_time == pytest.approx(0.066733)
        assert video.frame_rate == pytest.approx(30000 / 1001)
        assert inspection.audio_streams[0].start_time == 0.0
        assert inspection.audio_streams[0].frame_rate is None
