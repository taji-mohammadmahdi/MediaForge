"""Tests for mediaforge-cli's terminal-independent progress model."""

from __future__ import annotations

import math
from dataclasses import FrozenInstanceError
from typing import Any

import pytest

from mediaforge_cli.progress import (
    DownloadProgress,
    FFmpegProgressParser,
    ProcessingProgress,
    format_bytes,
    format_duration,
    format_eta,
    format_percentage,
    format_rate,
    format_speed_multiplier,
    parse_ytdlp_progress,
)


class TestFormatting:
    @pytest.mark.parametrize(
        ("size_bytes", "expected"),
        [
            (None, "unknown"),
            (0, "0 B"),
            (1, "1 B"),
            (1023, "1023 B"),
            (1024, "1.0 KiB"),
            (1536, "1.5 KiB"),
            (1024 * 1024, "1.0 MiB"),
            (5 * 1024**3, "5.0 GiB"),
            (2 * 1024**4, "2.0 TiB"),
            (1024**5, "1.0 PiB"),
            (2048 * 1024**5, "2048.0 PiB"),
        ],
    )
    def test_format_bytes(self, size_bytes: int | None, expected: str) -> None:
        assert format_bytes(size_bytes) == expected

    @pytest.mark.parametrize(
        ("seconds", "expected"),
        [
            (None, None),
            (0.0, "0:00"),
            (0.9, "0:00"),
            (59.9, "0:59"),
            (60.0, "1:00"),
            (123.5, "2:03"),
            (3661.0, "1:01:01"),
            (-1.0, None),
            (math.inf, None),
            (math.nan, None),
        ],
    )
    def test_format_duration(self, seconds: float | None, expected: str | None) -> None:
        assert format_duration(seconds) == expected

    @pytest.mark.parametrize(
        ("seconds", "expected"),
        [
            (None, None),
            (0.0, "0:00"),
            (59.9, "0:59"),
            (3661.0, "1:01:01"),
            (-2.0, None),
            (math.inf, None),
        ],
    )
    def test_format_eta(self, seconds: float | None, expected: str | None) -> None:
        assert format_eta(seconds) == expected

    @pytest.mark.parametrize(
        ("fraction", "expected"),
        [
            (None, None),
            (0.0, "0.0%"),
            (0.425, "42.5%"),
            (0.999, "99.9%"),
            (1.0, "100.0%"),
            (1.5, "100.0%"),
            (-0.2, "0.0%"),
            (math.inf, None),
            (math.nan, None),
        ],
    )
    def test_format_percentage(self, fraction: float | None, expected: str | None) -> None:
        assert format_percentage(fraction) == expected

    @pytest.mark.parametrize(
        ("speed", "expected"),
        [
            (None, None),
            (0.0, None),
            (-1.0, None),
            (math.inf, None),
            (math.nan, None),
            (0.4, "0 B/s"),
            (512.0, "512 B/s"),
            (1024.0, "1.0 KiB/s"),
            (1536.0, "1.5 KiB/s"),
            (5 * 1024**2, "5.0 MiB/s"),
        ],
    )
    def test_format_rate(self, speed: float | None, expected: str | None) -> None:
        assert format_rate(speed) == expected

    @pytest.mark.parametrize(
        ("speed", "expected"),
        [
            (None, None),
            (0.0, None),
            (-1.0, None),
            (math.inf, None),
            (math.nan, None),
            (1.5, "1.5x"),
            (0.25, "0.25x"),
            (5480.0, "5480x"),
        ],
    )
    def test_format_speed_multiplier(self, speed: float | None, expected: str | None) -> None:
        assert format_speed_multiplier(speed) == expected


class TestDownloadProgress:
    def test_computes_fraction_and_percentage_from_exact_total(self) -> None:
        event = DownloadProgress(
            status="downloading",
            downloaded_bytes=500,
            total_bytes=2000,
        )

        assert event.expected_total_bytes == 2000
        assert event.is_estimated_total is False
        assert event.fraction == 0.25
        assert event.percentage == 25.0

    def test_uses_estimate_only_when_exact_total_is_missing(self) -> None:
        event = DownloadProgress(
            status="downloading",
            downloaded_bytes=500,
            total_bytes_estimate=2000,
        )

        assert event.expected_total_bytes == 2000
        assert event.is_estimated_total is True
        assert event.fraction == 0.25
        assert event.percentage == 25.0

    def test_prefers_exact_total_over_estimate(self) -> None:
        event = DownloadProgress(
            status="downloading",
            downloaded_bytes=500,
            total_bytes=1000,
            total_bytes_estimate=5000,
        )

        assert event.expected_total_bytes == 1000
        assert event.is_estimated_total is False
        assert event.fraction == 0.5

    def test_unknown_total_has_no_fabricated_fraction(self) -> None:
        event = DownloadProgress(
            status="downloading",
            downloaded_bytes=500,
        )

        assert event.expected_total_bytes is None
        assert event.is_estimated_total is False
        assert event.fraction is None
        assert event.percentage is None

    def test_missing_downloaded_bytes_has_no_fraction(self) -> None:
        event = DownloadProgress(status="downloading", total_bytes=1000)

        assert event.fraction is None
        assert event.percentage is None

    def test_clamps_progress_to_one(self) -> None:
        event = DownloadProgress(
            status="downloading",
            downloaded_bytes=1500,
            total_bytes=1000,
        )

        assert event.fraction == 1.0
        assert event.percentage == 100.0

    def test_zero_or_negative_total_has_no_fraction(self) -> None:
        for total in (0, -10):
            event = DownloadProgress(
                status="downloading",
                downloaded_bytes=5,
                total_bytes=total,
            )
            assert event.fraction is None

    def test_finished_download_is_complete_without_sizes(self) -> None:
        event = DownloadProgress(status="finished")

        assert event.fraction == 1.0
        assert event.percentage == 100.0

    def test_error_and_unknown_statuses_have_no_fraction(self) -> None:
        error = DownloadProgress(
            status="error",
            downloaded_bytes=50,
            total_bytes=100,
        )
        assert error.fraction is None

    def test_is_immutable(self) -> None:
        event = DownloadProgress(status="downloading", downloaded_bytes=1)
        with pytest.raises(FrozenInstanceError):
            event.downloaded_bytes = 2  # type: ignore[misc]


class TestParseYtdlpProgress:
    def test_parses_full_downloading_mapping(self) -> None:
        data: dict[str, Any] = {
            "status": "downloading",
            "downloaded_bytes": 512,
            "total_bytes": 2048,
            "total_bytes_estimate": 4096,
            "speed": 1024.5,
            "eta": 12.0,
            "elapsed": 3.5,
            "filename": "/downloads/Video.mp4",
            "fragment_index": 2,
            "fragment_count": 8,
            "info_dict": {
                "format_id": "137",
                "title": "Example Video",
            },
        }
        original = dict(data)

        event = parse_ytdlp_progress(data)

        assert event is not None
        assert event.status == "downloading"
        assert event.downloaded_bytes == 512
        assert event.total_bytes == 2048
        assert event.total_bytes_estimate == 4096
        assert event.speed == 1024.5
        assert event.eta == 12.0
        assert event.elapsed == 3.5
        assert event.filename == "/downloads/Video.mp4"
        assert event.format_id == "137"
        assert event.title == "Example Video"
        assert event.fragment_index == 2
        assert event.fragment_count == 8
        assert event.message is None
        assert event.fraction == 0.25
        assert event.percentage == 25.0
        assert data == original

    def test_uses_estimate_when_total_missing(self) -> None:
        event = parse_ytdlp_progress(
            {
                "status": "downloading",
                "downloaded_bytes": 256,
                "total_bytes": None,
                "total_bytes_estimate": 1024,
            }
        )

        assert event is not None
        assert event.total_bytes is None
        assert event.total_bytes_estimate == 1024
        assert event.is_estimated_total is True
        assert event.fraction == 0.25

    def test_missing_total_leaves_fraction_unknown(self) -> None:
        event = parse_ytdlp_progress(
            {
                "status": "downloading",
                "downloaded_bytes": 1024,
                "speed": 512.0,
            }
        )

        assert event is not None
        assert event.expected_total_bytes is None
        assert event.fraction is None
        assert event.speed == 512.0

    @pytest.mark.parametrize(
        "value",
        [0, -1, math.nan, math.inf, -math.inf, True, "1024", None],
    )
    def test_ignores_invalid_totals(self, value: object) -> None:
        event = parse_ytdlp_progress(
            {
                "status": "downloading",
                "downloaded_bytes": 10,
                "total_bytes": value,
                "total_bytes_estimate": value,
            }
        )

        assert event is not None
        assert event.total_bytes is None
        assert event.total_bytes_estimate is None
        assert event.fraction is None

    @pytest.mark.parametrize(
        "value",
        [-1, math.nan, math.inf, -math.inf, True, "512", None],
    )
    def test_ignores_invalid_downloaded_bytes(self, value: object) -> None:
        event = parse_ytdlp_progress(
            {
                "status": "downloading",
                "downloaded_bytes": value,
                "total_bytes": 1000,
            }
        )

        assert event is not None
        assert event.downloaded_bytes is None
        assert event.fraction is None

    def test_truncates_fractional_byte_counts(self) -> None:
        event = parse_ytdlp_progress(
            {
                "status": "downloading",
                "downloaded_bytes": 1234.9,
                "total_bytes": 2000.2,
            }
        )

        assert event is not None
        assert event.downloaded_bytes == 1234
        assert event.total_bytes == 2000

    @pytest.mark.parametrize(
        "value",
        [0, -1, math.nan, math.inf, True, "fast", None],
    )
    def test_ignores_invalid_speed(self, value: object) -> None:
        event = parse_ytdlp_progress({"status": "downloading", "speed": value})

        assert event is not None
        assert event.speed is None

    @pytest.mark.parametrize(
        "value",
        [-1, math.nan, math.inf, True, "soon", None],
    )
    def test_ignores_invalid_eta(self, value: object) -> None:
        event = parse_ytdlp_progress({"status": "downloading", "eta": value})

        assert event is not None
        assert event.eta is None

    def test_accepts_zero_eta_and_zero_elapsed(self) -> None:
        event = parse_ytdlp_progress({"status": "downloading", "eta": 0, "elapsed": 0})

        assert event is not None
        assert event.eta == 0.0
        assert event.elapsed == 0.0

    @pytest.mark.parametrize(
        "value",
        [-1, math.nan, math.inf, True, "long", None],
    )
    def test_ignores_invalid_elapsed(self, value: object) -> None:
        event = parse_ytdlp_progress({"status": "downloading", "elapsed": value})

        assert event is not None
        assert event.elapsed is None

    def test_parses_finished_status(self) -> None:
        event = parse_ytdlp_progress(
            {
                "status": "finished",
                "downloaded_bytes": 2048,
                "total_bytes": 2048,
                "filename": "/downloads/Video.mp4",
                "elapsed": 5.0,
            }
        )

        assert event is not None
        assert event.status == "finished"
        assert event.downloaded_bytes == 2048
        assert event.fraction == 1.0
        assert event.percentage == 100.0

    def test_parses_error_status_with_message(self) -> None:
        event = parse_ytdlp_progress({"status": "error", "error": "connection lost"})

        assert event is not None
        assert event.status == "error"
        assert event.message == "connection lost"
        assert event.fraction is None

    def test_parses_error_status_with_message_key(self) -> None:
        event = parse_ytdlp_progress({"status": "error", "message": "rate limited"})

        assert event is not None
        assert event.message == "rate limited"

    def test_error_status_without_message(self) -> None:
        event = parse_ytdlp_progress({"status": "error"})

        assert event is not None
        assert event.message is None

    def test_title_and_format_from_info_dict(self) -> None:
        event = parse_ytdlp_progress(
            {
                "status": "downloading",
                "info_dict": {"format_id": "140", "title": "Song"},
            }
        )

        assert event is not None
        assert event.format_id == "140"
        assert event.title == "Song"

    def test_format_id_falls_back_to_single_requested_format(self) -> None:
        event = parse_ytdlp_progress(
            {
                "status": "downloading",
                "info_dict": {
                    "requested_formats": [{"format_id": "22"}],
                },
            }
        )

        assert event is not None
        assert event.format_id == "22"

    def test_multiple_requested_formats_do_not_guess_format_id(self) -> None:
        event = parse_ytdlp_progress(
            {
                "status": "downloading",
                "info_dict": {
                    "requested_formats": [
                        {"format_id": "137"},
                        {"format_id": "140"},
                    ],
                },
            }
        )

        assert event is not None
        assert event.format_id is None

    def test_ignores_non_mapping_info_dict(self) -> None:
        event = parse_ytdlp_progress({"status": "downloading", "info_dict": "invalid"})

        assert event is not None
        assert event.format_id is None
        assert event.title is None

    def test_prefers_filename_over_tmpfilename(self) -> None:
        event = parse_ytdlp_progress(
            {
                "status": "downloading",
                "filename": "/downloads/final.mp4",
                "tmpfilename": "/downloads/final.mp4.part",
            }
        )

        assert event is not None
        assert event.filename == "/downloads/final.mp4"

    def test_falls_back_to_tmpfilename(self) -> None:
        event = parse_ytdlp_progress(
            {
                "status": "downloading",
                "filename": "",
                "tmpfilename": "/downloads/partial.mp4.part",
            }
        )

        assert event is not None
        assert event.filename == "/downloads/partial.mp4.part"

    @pytest.mark.parametrize("value", ["", "   ", 123, None])
    def test_ignores_invalid_filename_values(self, value: object) -> None:
        event = parse_ytdlp_progress({"status": "downloading", "filename": value})

        assert event is not None
        assert event.filename is None

    @pytest.mark.parametrize(
        "data",
        [
            None,
            [],
            "downloading",
            42,
            {},
            {"status": 123},
            {"status": "paused"},
            {"status": None},
        ],
    )
    def test_returns_none_for_unrecognized_progress(self, data: object) -> None:
        assert parse_ytdlp_progress(data) is None

    @pytest.mark.parametrize("value", [-1, math.nan, True, "2", None])
    def test_ignores_invalid_fragment_fields(self, value: object) -> None:
        event = parse_ytdlp_progress(
            {
                "status": "downloading",
                "fragment_index": value,
                "fragment_count": value,
            }
        )

        assert event is not None
        assert event.fragment_index is None
        assert event.fragment_count is None


class TestFFmpegProgressParser:
    def test_parses_complete_progress_block(self) -> None:
        parser = FFmpegProgressParser(operation="merge", duration_seconds=10.0)

        assert parser.feed_line("frame=20") is None
        assert parser.feed_line("fps=30.00") is None
        assert parser.feed_line("total_size=35185") is None
        assert parser.feed_line("out_time_us=2000000") is None
        assert parser.feed_line("out_time_ms=2000000") is None
        assert parser.feed_line("out_time=00:00:02.000000") is None
        assert parser.feed_line("speed=6.15e+03x") is None
        event = parser.feed_line("progress=continue")

        assert event is not None
        assert event.status == "progress"
        assert event.operation == "merge"
        assert event.out_time_seconds == 2.0
        assert event.duration_seconds == 10.0
        assert event.speed == 6150.0
        assert event.total_size_bytes == 35185
        assert event.fraction == 0.2
        assert event.percentage == 20.0
        assert event.remaining_seconds == 8.0
        assert event.eta_seconds == pytest.approx(8.0 / 6150.0)
        assert parser.finished is False

    def test_out_time_ms_is_microseconds(self) -> None:
        parser = FFmpegProgressParser(duration_seconds=10.0)
        assert parser.feed_line("out_time_ms=2500000") is None

        event = parser.feed_line("progress=continue")

        assert event is not None
        assert event.out_time_seconds == 2.5

    def test_out_time_clock_fallback(self) -> None:
        parser = FFmpegProgressParser(duration_seconds=120.0)
        parser.feed_line("out_time=00:01:02.500000")

        event = parser.feed_line("progress=continue")

        assert event is not None
        assert event.out_time_seconds == 62.5

    def test_out_time_clock_without_hours(self) -> None:
        parser = FFmpegProgressParser(duration_seconds=120.0)
        parser.feed_line("out_time=01:02.500000")

        event = parser.feed_line("progress=continue")

        assert event is not None
        assert event.out_time_seconds == 62.5

    def test_prefers_out_time_us_over_other_time_fields(self) -> None:
        parser = FFmpegProgressParser(duration_seconds=10.0)
        parser.feed_line("out_time_us=1000000")
        parser.feed_line("out_time_ms=9000000")
        parser.feed_line("out_time=00:00:09.000000")

        event = parser.feed_line("progress=continue")

        assert event is not None
        assert event.out_time_seconds == 1.0

    def test_parses_end_block_as_finished(self) -> None:
        parser = FFmpegProgressParser(operation="remux", duration_seconds=2.0)
        parser.feed_line("total_size=35185")
        parser.feed_line("out_time_us=2000000")
        parser.feed_line("speed=5480x")

        event = parser.feed_line("progress=end")

        assert event is not None
        assert event.status == "finished"
        assert event.operation == "remux"
        assert event.out_time_seconds == 2.0
        assert event.duration_seconds == 2.0
        assert event.speed == 5480.0
        assert event.total_size_bytes == 35185
        assert event.fraction == 1.0
        assert event.percentage == 100.0
        assert parser.finished is True

        assert parser.feed_line("out_time_us=3000000") is None
        assert parser.feed_line("progress=end") is None

    def test_waits_for_block_terminator(self) -> None:
        parser = FFmpegProgressParser(duration_seconds=4.0)

        assert parser.feed_line("out_time_us=1000000") is None
        assert parser.feed_line("progress=continue") is not None

    def test_unknown_terminator_discards_partial_block(self) -> None:
        parser = FFmpegProgressParser(duration_seconds=4.0)
        parser.feed_line("total_size=999")
        parser.feed_line("out_time_us=1000000")

        assert parser.feed_line("progress=weird") is None
        event = parser.feed_line("progress=continue")

        assert event is not None
        assert event.out_time_seconds is None
        assert event.total_size_bytes is None
        assert event.fraction is None

    def test_missing_progress_values_produce_no_fabricated_data(self) -> None:
        parser = FFmpegProgressParser(duration_seconds=4.0)

        event = parser.feed_line("progress=continue")

        assert event is not None
        assert event.out_time_seconds is None
        assert event.duration_seconds == 4.0
        assert event.speed is None
        assert event.total_size_bytes is None
        assert event.fraction is None

    def test_missing_duration_leaves_fraction_unknown(self) -> None:
        parser = FFmpegProgressParser()
        parser.feed_line("out_time_us=1000000")
        parser.feed_line("speed=2x")

        event = parser.feed_line("progress=continue")

        assert event is not None
        assert event.out_time_seconds == 1.0
        assert event.duration_seconds is None
        assert event.fraction is None
        assert event.percentage is None
        assert event.eta_seconds is None

    def test_finished_without_duration_has_no_fraction(self) -> None:
        parser = FFmpegProgressParser()
        parser.feed_line("out_time_us=1000000")

        event = parser.feed_line("progress=end")

        assert event is not None
        assert event.status == "finished"
        assert event.fraction is None

    def test_finished_with_duration_but_without_out_time_is_complete(self) -> None:
        parser = FFmpegProgressParser(duration_seconds=5.0)

        event = parser.feed_line("progress=end")

        assert event is not None
        assert event.fraction == 1.0
        assert event.remaining_seconds == 0.0

    @pytest.mark.parametrize(
        "line",
        ["", "   ", "no_equals_sign", "=value", "progress", "\n"],
    )
    def test_ignores_malformed_lines(self, line: str) -> None:
        parser = FFmpegProgressParser(duration_seconds=5.0)

        assert parser.feed_line(line) is None

    def test_ignores_non_string_lines(self) -> None:
        parser = FFmpegProgressParser(duration_seconds=5.0)

        assert parser.feed_line(None) is None  # type: ignore[arg-type]
        assert parser.feed_line(42) is None  # type: ignore[arg-type]

    def test_unknown_keys_are_ignored(self) -> None:
        parser = FFmpegProgressParser(duration_seconds=5.0)
        parser.feed_line("stream_0_0_q=-1.0")
        parser.feed_line("dup_frames=0")
        parser.feed_line("out_time_us=500000")

        event = parser.feed_line("progress=continue")

        assert event is not None
        assert event.out_time_seconds == 0.5

    def test_handles_na_and_invalid_values(self) -> None:
        parser = FFmpegProgressParser(duration_seconds=5.0)
        parser.feed_line("out_time_us=N/A")
        parser.feed_line("out_time_ms=N/A")
        parser.feed_line("out_time=N/A")
        parser.feed_line("speed=N/A")
        parser.feed_line("total_size=N/A")

        event = parser.feed_line("progress=continue")

        assert event is not None
        assert event.out_time_seconds is None
        assert event.speed is None
        assert event.total_size_bytes is None
        assert event.fraction is None

    @pytest.mark.parametrize(
        "value",
        ["-1000", "nan", "inf", "abc", ""],
    )
    def test_ignores_invalid_microsecond_values(self, value: str) -> None:
        parser = FFmpegProgressParser(duration_seconds=5.0)
        parser.feed_line(f"out_time_us={value}")

        event = parser.feed_line("progress=continue")

        assert event is not None
        assert event.out_time_seconds is None

    @pytest.mark.parametrize(
        "value",
        [
            "-00:00:01.000000",
            "not-a-time",
            "00:00:nan",
        ],
    )
    def test_ignores_invalid_clock_values(self, value: str) -> None:
        parser = FFmpegProgressParser(duration_seconds=5.0)
        parser.feed_line(f"out_time={value}")

        event = parser.feed_line("progress=continue")

        assert event is not None
        assert event.out_time_seconds is None

    @pytest.mark.parametrize(
        "value",
        ["0x", "-1x", "nanx", "infx", "N/A", "x", ""],
    )
    def test_ignores_invalid_speed_values(self, value: str) -> None:
        parser = FFmpegProgressParser(duration_seconds=5.0)
        parser.feed_line(f"speed={value}")

        event = parser.feed_line("progress=continue")

        assert event is not None
        assert event.speed is None

    @pytest.mark.parametrize(
        "value",
        ["-1", "nan", "inf", "abc", ""],
    )
    def test_ignores_invalid_total_size_values(self, value: str) -> None:
        parser = FFmpegProgressParser(duration_seconds=5.0)
        parser.feed_line(f"total_size={value}")

        event = parser.feed_line("progress=continue")

        assert event is not None
        assert event.total_size_bytes is None

    @pytest.mark.parametrize("duration", [0, -1.0, math.nan, math.inf, True, "10"])
    def test_invalid_parser_duration_is_unknown(self, duration: object) -> None:
        parser = FFmpegProgressParser(
            duration_seconds=duration,  # type: ignore[arg-type]
        )
        parser.feed_line("out_time_us=1000000")

        event = parser.feed_line("progress=continue")

        assert event is not None
        assert event.duration_seconds is None
        assert event.fraction is None

    def test_non_string_operation_is_ignored(self) -> None:
        parser = FFmpegProgressParser(
            operation=123,  # type: ignore[arg-type]
            duration_seconds=5.0,
        )
        event = parser.feed_line("progress=continue")

        assert event is not None
        assert event.operation is None

    def test_values_with_surrounding_whitespace(self) -> None:
        parser = FFmpegProgressParser(duration_seconds=5.0)
        parser.feed_line(" out_time_us = 1500000 ")
        parser.feed_line(" speed = 2.5x ")

        event = parser.feed_line(" progress = continue ")

        assert event is not None
        assert event.out_time_seconds == 1.5
        assert event.speed == 2.5


class TestProcessingProgress:
    def test_started_has_no_fraction(self) -> None:
        event = ProcessingProgress(
            status="started",
            operation="merge",
            duration_seconds=10.0,
        )

        assert event.fraction is None
        assert event.percentage is None
        assert event.remaining_seconds == 10.0

    def test_progress_fraction_and_percentage(self) -> None:
        event = ProcessingProgress(
            status="progress",
            operation="merge",
            out_time_seconds=3.0,
            duration_seconds=12.0,
        )

        assert event.fraction == 0.25
        assert event.percentage == 25.0
        assert event.remaining_seconds == 9.0

    def test_progress_without_duration_has_no_fraction(self) -> None:
        event = ProcessingProgress(
            status="progress",
            out_time_seconds=3.0,
        )

        assert event.fraction is None
        assert event.remaining_seconds is None
        assert event.eta_seconds is None

    def test_progress_clamps_fraction(self) -> None:
        event = ProcessingProgress(
            status="progress",
            out_time_seconds=15.0,
            duration_seconds=10.0,
        )

        assert event.fraction == 1.0
        assert event.remaining_seconds == 0.0

    def test_finished_with_duration_is_complete(self) -> None:
        event = ProcessingProgress(
            status="finished",
            duration_seconds=10.0,
        )

        assert event.fraction == 1.0
        assert event.percentage == 100.0
        assert event.remaining_seconds == 0.0

    def test_finished_without_duration_has_no_fraction(self) -> None:
        event = ProcessingProgress(
            status="finished",
            out_time_seconds=10.0,
        )

        assert event.fraction is None
        assert event.remaining_seconds is None

    def test_eta_uses_speed_multiplier(self) -> None:
        event = ProcessingProgress(
            status="progress",
            out_time_seconds=4.0,
            duration_seconds=10.0,
            speed=2.0,
        )

        assert event.remaining_seconds == 6.0
        assert event.eta_seconds == 3.0

    @pytest.mark.parametrize("speed", [None, 0.0, -1.0, math.nan, math.inf])
    def test_eta_is_unknown_for_invalid_speed(self, speed: float | None) -> None:
        event = ProcessingProgress(
            status="progress",
            out_time_seconds=4.0,
            duration_seconds=10.0,
            speed=speed,
        )

        assert event.eta_seconds is None

    def test_is_immutable(self) -> None:
        event = ProcessingProgress(status="started")
        with pytest.raises(FrozenInstanceError):
            event.status = "finished"  # type: ignore[misc]


class TestProgressBasis:
    """Progress must rest on an authoritative denominator where one exists.

    yt-dlp reports, for segmented downloads, a ``total_bytes_estimate`` that it
    recomputes after every fragment as a running mean of fragment sizes
    (``(bytes_so_far / fragments_done) * fragment_count``). Because fragment
    sizes are uneven, that estimate moves in both directions while the transfer
    runs, so a ratio derived from it can fall. The exact fragment counters are
    the authoritative measure for those downloads.
    """

    def test_exact_total_is_the_preferred_basis(self) -> None:
        event = DownloadProgress(
            status="downloading",
            downloaded_bytes=500,
            total_bytes=2000,
            total_bytes_estimate=8000,
            fragment_index=1,
            fragment_count=4,
        )

        assert event.progress_basis == "exact-bytes"
        assert event.fraction == 0.25
        assert event.percentage == 25.0

    def test_fragment_count_is_the_basis_when_only_an_estimate_exists(self) -> None:
        event = DownloadProgress(
            status="downloading",
            downloaded_bytes=500,
            total_bytes_estimate=8000,
            fragment_index=2,
            fragment_count=8,
        )

        assert event.progress_basis == "fragments"
        assert event.fragment_fraction == 0.25

    def test_byte_estimate_alone_is_reported_as_estimated(self) -> None:
        event = DownloadProgress(
            status="downloading",
            downloaded_bytes=500,
            total_bytes_estimate=2000,
        )

        assert event.progress_basis == "estimated-bytes"
        assert event.fragment_fraction is None

    def test_unknown_total_is_reported_as_unknown(self) -> None:
        event = DownloadProgress(status="downloading", downloaded_bytes=500)

        assert event.progress_basis == "unknown"

    def test_finished_download_is_an_exact_basis(self) -> None:
        event = DownloadProgress(status="finished", downloaded_bytes=10885760)

        assert event.progress_basis == "exact-bytes"

    def test_error_status_has_no_basis(self) -> None:
        event = DownloadProgress(status="error", downloaded_bytes=10, total_bytes=100)

        assert event.progress_basis == "unknown"

    def test_fragment_fraction_is_ignored_outside_downloading(self) -> None:
        for status in ("finished", "error"):
            event = DownloadProgress(status=status, fragment_index=1, fragment_count=4)
            assert event.fragment_fraction is None

    @pytest.mark.parametrize("count", [0, -1, None])
    def test_fragment_fraction_requires_a_usable_count(self, count: int | None) -> None:
        event = DownloadProgress(
            status="downloading",
            fragment_index=1,
            fragment_count=count,
        )

        assert event.fragment_fraction is None

    def test_fragment_eta_uses_fragment_progress_and_elapsed_time(self) -> None:
        event = DownloadProgress(
            status="downloading",
            downloaded_bytes=1000,
            total_bytes_estimate=9000,
            fragment_index=5,
            fragment_count=10,
            elapsed=50.0,
        )

        # 50s for 5 fragments -> 10s per fragment -> 5 remaining -> 50s.
        assert event.fragment_eta == 50.0

    def test_fragment_eta_requires_elapsed_time_and_counters(self) -> None:
        assert (
            DownloadProgress(status="downloading", fragment_index=5, fragment_count=10).fragment_eta
            is None
        )
        assert (
            DownloadProgress(
                status="downloading", elapsed=5.0, fragment_index=0, fragment_count=10
            ).fragment_eta
            is None
        )

    def test_fragment_eta_is_zero_when_all_fragments_are_done(self) -> None:
        event = DownloadProgress(
            status="downloading",
            elapsed=10.0,
            fragment_index=10,
            fragment_count=10,
        )

        assert event.fragment_eta == 0.0


class TestEstimateRevisionDoesNotInvertProgress:
    """A revised byte estimate must not move authoritative progress backwards.

    These fixtures replay the numbers yt-dlp actually produces for an uneven
    segment list: the estimate changes after every fragment while the fragment
    counter advances. The invariant is that the authoritative fraction never
    decreases, while the byte-based ratio is free to move because its
    denominator is only an estimate.
    """

    # (downloaded_bytes, total_bytes_estimate, fragment_index) observed from a
    # real yt-dlp run against 8 segments sized 200k, 200k, 3M, 3M, 1M x4.
    # The estimate moves in both directions because yt-dlp recomputes it as a
    # running mean of fragment sizes.
    OBSERVED = (
        (1024, 1600000, 0),
        (130048, 2116096, 0),
        (200000, 3200000, 1),
        (201024, 1600000, 1),
        (400000, 2400000, 2),
        (401024, 9455274, 2),
        (8788608, 13114880, 5),
        (8789632, 11242496, 6),
        (10885760, 11934336, 8),
    )

    def test_authoritative_fraction_never_decreases(self) -> None:
        fractions = []
        for downloaded, estimate, index in self.OBSERVED:
            event = DownloadProgress(
                status="downloading",
                downloaded_bytes=downloaded,
                total_bytes_estimate=estimate,
                fragment_index=index,
                fragment_count=8,
            )
            assert event.progress_basis == "fragments"
            fractions.append(event.fragment_fraction)

        assert fractions == sorted(fractions)

    def test_byte_ratio_really_does_invert_with_a_revised_estimate(self) -> None:
        # Documents why the byte estimate cannot be the denominator: the same
        # real data moves the ratio backwards (66.7% -> 4.2% here) purely
        # because the estimate tripled between consecutive fragments.
        ratios = [
            DownloadProgress(
                status="downloading",
                downloaded_bytes=downloaded,
                total_bytes_estimate=estimate,
            ).fraction
            for downloaded, estimate, _ in self.OBSERVED
        ]
        decreases = sum(
            1
            for earlier, later in zip(ratios, ratios[1:])
            if earlier is not None and later is not None and later < earlier
        )

        assert decreases >= 1

    def test_final_event_carries_an_exact_total(self) -> None:
        event = DownloadProgress(
            status="finished",
            downloaded_bytes=10885760,
            total_bytes=10885760,
        )

        assert event.progress_basis == "exact-bytes"
        assert event.fraction == 1.0
        assert event.percentage == 100.0
