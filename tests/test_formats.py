"""Tests for media format parsing and quality selection."""

from __future__ import annotations

from typing import Any

import pytest

from mediaforge_cli import formats as formats_module
from mediaforge_cli.errors import (
    FormatUnavailableError,
    InvalidFormatError,
    InvalidQualityError,
)
from mediaforge_cli.formats import (
    FormatSelection,
    MediaFormat,
    Quality,
    QualityLimit,
    StreamLayout,
    StreamPresence,
    parse_formats,
    parse_quality,
    select_format,
    select_formats_by_id,
)


def video_only(
    format_id: str,
    *,
    height: int | None,
    width: int | None = None,
    **kwargs: Any,
) -> MediaFormat:
    return MediaFormat(
        format_id=format_id,
        height=height,
        width=width,
        vcodec="avc1",
        acodec="none",
        **kwargs,
    )


def audio_only(
    format_id: str,
    *,
    abr: float | None = None,
    **kwargs: Any,
) -> MediaFormat:
    return MediaFormat(
        format_id=format_id,
        vcodec="none",
        acodec="mp4a",
        abr=abr,
        **kwargs,
    )


def muxed(
    format_id: str,
    *,
    height: int | None,
    width: int | None = None,
    **kwargs: Any,
) -> MediaFormat:
    return MediaFormat(
        format_id=format_id,
        height=height,
        width=width,
        vcodec="avc1",
        acodec="mp4a",
        **kwargs,
    )


class TestQuality:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("best", Quality.BEST),
            ("BEST", Quality.BEST),
            (" 1080P ", Quality.P1080),
            ("720p", Quality.P720),
            ("480p", Quality.P480),
            ("360p", Quality.P360),
            (Quality.P720, Quality.P720),
        ],
    )
    def test_parse_quality_accepts_supported_values(
        self, raw: Quality | str, expected: Quality
    ) -> None:
        assert parse_quality(raw) is expected

    @pytest.mark.parametrize(
        ("quality", "expected"),
        [
            (Quality.BEST, None),
            (Quality.P1080, 1080),
            (Quality.P720, 720),
            (Quality.P480, 480),
            (Quality.P360, 360),
        ],
    )
    def test_max_height(self, quality: Quality, expected: int | None) -> None:
        assert quality.max_height == expected

    @pytest.mark.parametrize("raw", ["", "  ", "4k", "720", "720i", "high", "0p", "p", None, 720])
    def test_parse_quality_rejects_unsupported_values(self, raw: object) -> None:
        with pytest.raises(InvalidQualityError) as excinfo:
            parse_quality(raw)  # type: ignore[arg-type]

        message = str(excinfo.value)
        assert "Supported qualities" in message
        assert "best" in message

    @pytest.mark.parametrize(
        ("raw", "expected_value", "expected_height"),
        [
            ("2160p", "2160p", 2160),
            ("1440p", "1440p", 1440),
            ("240p", "240p", 240),
            (" 144P ", "144p", 144),
            ("360p", "360p", 360),
        ],
    )
    def test_parse_quality_accepts_explicit_heights(
        self, raw: str, expected_value: str, expected_height: int
    ) -> None:
        parsed = parse_quality(raw)

        assert parsed.value == expected_value
        assert parsed.max_height == expected_height

    def test_preset_members_keep_their_identity(self) -> None:
        # Presets continue to parse to the enum members themselves so existing
        # identity comparisons and ``Quality`` membership stay valid.
        assert parse_quality("best") is Quality.BEST
        assert parse_quality("360p") is Quality.P360
        assert isinstance(parse_quality("240p"), QualityLimit)


class TestMediaFormat:
    def test_from_ytdlp_parses_full_dictionary(self) -> None:
        raw = {
            "format_id": " 137 ",
            "ext": " MP4 ",
            "width": "1920",
            "height": 1080.0,
            "fps": 30,
            "vcodec": "avc1.640028",
            "acodec": "none",
            "tbr": 5000,
            "vbr": 4500.5,
            "abr": None,
            "audio_channels": None,
            "filesize": 123456,
            "filesize_approx": 999999,
            "protocol": "https",
            "format_note": "1080p",
        }

        fmt = MediaFormat.from_ytdlp(raw)

        assert fmt.format_id == "137"
        assert fmt.ext == "mp4"
        assert fmt.width == 1920
        assert fmt.height == 1080
        assert fmt.fps == 30.0
        assert fmt.vcodec == "avc1.640028"
        assert fmt.acodec == "none"
        assert fmt.tbr == 5000.0
        assert fmt.vbr == 4500.5
        assert fmt.abr is None
        assert fmt.audio_channels is None
        assert fmt.filesize == 123456
        assert fmt.filesize_approx == 999999
        assert fmt.protocol == "https"
        assert fmt.format_note == "1080p"
        assert fmt.has_video is True
        assert fmt.has_audio is False
        assert fmt.estimated_size == 123456
        assert fmt.resolution_label == "1920x1080"

    def test_from_ytdlp_tolerates_invalid_optional_fields(self) -> None:
        raw = {
            "format_id": "x",
            "width": "bad",
            "height": -5,
            "fps": float("nan"),
            "tbr": 0,
            "filesize": "not-a-number",
            "filesize_approx": float("inf"),
            "vcodec": "",
            "acodec": None,
        }

        fmt = MediaFormat.from_ytdlp(raw)

        assert fmt.width is None
        assert fmt.height is None
        assert fmt.fps is None
        assert fmt.tbr is None
        assert fmt.filesize is None
        assert fmt.filesize_approx is None
        assert fmt.vcodec is None
        assert fmt.acodec is None
        assert fmt.has_video is False
        assert fmt.has_audio is False
        assert fmt.estimated_size is None
        assert fmt.resolution_label == "unknown"

    def test_estimated_size_falls_back_to_approximation(self) -> None:
        fmt = MediaFormat.from_ytdlp({"format_id": "x", "filesize": None, "filesize_approx": 500})

        assert fmt.estimated_size == 500

    def test_estimated_size_is_none_when_unknown(self) -> None:
        fmt = MediaFormat.from_ytdlp({"format_id": "x"})

        assert fmt.estimated_size is None

    @pytest.mark.parametrize(
        ("vcodec", "acodec", "has_video", "has_audio"),
        [
            ("avc1", "mp4a", True, True),
            ("avc1", "none", True, False),
            ("none", "mp4a", False, True),
            ("NONE", "NONE", False, False),
            ("unknown", "unknown", True, True),
            (None, None, False, False),
            ("", "", False, False),
        ],
    )
    def test_stream_detection(
        self,
        vcodec: str | None,
        acodec: str | None,
        has_video: bool,
        has_audio: bool,
    ) -> None:
        fmt = MediaFormat(format_id="x", vcodec=vcodec, acodec=acodec)

        assert fmt.has_video is has_video
        assert fmt.has_audio is has_audio

    @pytest.mark.parametrize(
        ("kwargs", "expected"),
        [
            ({"width": 1920, "height": 1080}, "1920x1080"),
            ({"height": 720}, "720p"),
            ({"vcodec": "none", "acodec": "mp4a"}, "audio only"),
            ({"vcodec": "avc1", "acodec": "none"}, "unknown"),
            ({"vcodec": "none", "acodec": "none"}, "unknown"),
        ],
    )
    def test_resolution_label(self, kwargs: dict[str, Any], expected: str) -> None:
        fmt = MediaFormat(format_id="x", **kwargs)

        assert fmt.resolution_label == expected

    def test_direct_construction_strips_format_id(self) -> None:
        fmt = MediaFormat(format_id=" 137 ")

        assert fmt.format_id == "137"

    @pytest.mark.parametrize("bad_id", ["", "   ", 137, None])
    def test_rejects_invalid_format_id_when_constructed(self, bad_id: object) -> None:
        with pytest.raises(InvalidFormatError):
            MediaFormat(format_id=bad_id)  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        ("field_name", "value"),
        [
            ("width", 0),
            ("height", -1),
            ("fps", 0),
            ("tbr", -5),
            ("vbr", 0),
            ("abr", -1),
            ("audio_channels", 0),
            ("filesize", 0),
            ("filesize_approx", -10),
        ],
    )
    def test_rejects_non_positive_numeric_fields(self, field_name: str, value: int) -> None:
        with pytest.raises(InvalidFormatError):
            MediaFormat(format_id="x", **{field_name: value})

    @pytest.mark.parametrize("value", ["1080", True, float("nan"), float("inf")])
    def test_rejects_non_numeric_or_non_finite_fields_when_constructed(self, value: object) -> None:
        with pytest.raises(InvalidFormatError):
            MediaFormat(
                format_id="x",
                height=value,  # type: ignore[arg-type]
            )

    @pytest.mark.parametrize(
        "raw",
        [
            {},
            {"format_id": ""},
            {"format_id": "   "},
            {"format_id": 137},
            {"format_id": None},
        ],
    )
    def test_from_ytdlp_rejects_missing_or_invalid_format_id(self, raw: dict[str, Any]) -> None:
        with pytest.raises(InvalidFormatError):
            MediaFormat.from_ytdlp(raw)

    @pytest.mark.parametrize("raw", [None, [], "format", 123])
    def test_from_ytdlp_rejects_non_mapping(self, raw: object) -> None:
        with pytest.raises(InvalidFormatError):
            MediaFormat.from_ytdlp(raw)  # type: ignore[arg-type]


class TestParseFormats:
    def test_parses_in_order_into_tuple(self) -> None:
        raw = [
            {"format_id": "18", "height": 360, "vcodec": "avc1", "acodec": "mp4a"},
            {"format_id": "137", "height": 1080, "vcodec": "avc1", "acodec": "none"},
        ]

        parsed = parse_formats(raw)

        assert isinstance(parsed, tuple)
        assert [fmt.format_id for fmt in parsed] == ["18", "137"]

    def test_empty_input_returns_empty_tuple(self) -> None:
        assert parse_formats([]) == ()

    def test_propagates_invalid_format_errors(self) -> None:
        with pytest.raises(InvalidFormatError):
            parse_formats([{"ext": "mp4"}])


class TestFormatSelectionObject:
    def test_muxed_selection(self) -> None:
        fmt = muxed("22", height=720, width=1280)

        selection = FormatSelection(video=fmt)

        assert selection.formats == (fmt,)
        assert selection.format_ids == ("22",)
        assert selection.format_spec == "22"
        assert selection.needs_merge is False
        assert selection.is_audio_only is False
        assert selection.selected_height == 720

    def test_video_audio_selection(self) -> None:
        video = video_only("137", height=1080, width=1920)
        audio = audio_only("140", abr=128)

        selection = FormatSelection(video=video, audio=audio)

        assert selection.formats == (video, audio)
        assert selection.format_ids == ("137", "140")
        assert selection.format_spec == "137+140"
        assert selection.needs_merge is True
        assert selection.is_audio_only is False
        assert selection.selected_height == 1080

    def test_audio_only_selection(self) -> None:
        audio = audio_only("140", abr=128)

        selection = FormatSelection(audio=audio)

        assert selection.formats == (audio,)
        assert selection.format_ids == ("140",)
        assert selection.format_spec == "140"
        assert selection.needs_merge is False
        assert selection.is_audio_only is True
        assert selection.selected_height is None

    def test_rejects_empty_selection(self) -> None:
        with pytest.raises(InvalidFormatError):
            FormatSelection(video=None, audio=None)

    def test_rejects_audio_in_video_slot(self) -> None:
        with pytest.raises(InvalidFormatError):
            FormatSelection(video=audio_only("140"))

    def test_rejects_video_in_audio_slot(self) -> None:
        with pytest.raises(InvalidFormatError):
            FormatSelection(audio=video_only("137", height=1080))

    def test_rejects_muxed_format_in_audio_slot(self) -> None:
        with pytest.raises(InvalidFormatError):
            FormatSelection(audio=muxed("22", height=720))

    def test_rejects_muxed_video_with_separate_audio(self) -> None:
        with pytest.raises(InvalidFormatError):
            FormatSelection(
                video=muxed("22", height=720),
                audio=audio_only("140", abr=128),
            )


class TestSelectFormat:
    @pytest.mark.parametrize(
        ("quality", "expected_id", "expected_height"),
        [
            ("best", "2160", 2160),
            ("1080p", "1080", 1080),
            ("720p", "720", 720),
            ("480p", "480", 480),
            ("360p", "360", 360),
        ],
    )
    def test_respects_maximum_height(
        self, quality: str, expected_id: str, expected_height: int
    ) -> None:
        formats = [
            muxed(str(height), height=height, width=height * 16 // 9)
            for height in (2160, 1440, 1080, 720, 480, 360)
        ]

        selection = select_format(formats, quality)

        assert selection.format_ids == (expected_id,)
        assert selection.selected_height == expected_height
        max_height = parse_quality(quality).max_height
        if max_height is not None:
            assert selection.selected_height is not None
            assert selection.selected_height <= max_height

    def test_selects_best_muxed_format(self) -> None:
        formats = [
            muxed("18", height=360, width=640),
            muxed("22", height=720, width=1280),
        ]

        selection = select_format(formats, "best")

        assert selection.format_ids == ("22",)
        assert selection.audio is None
        assert selection.needs_merge is False

    def test_selects_best_video_and_audio_for_merge(self) -> None:
        formats = [
            video_only("137", height=1080, width=1920, tbr=4000),
            video_only("136", height=720, width=1280, tbr=2500),
            audio_only("140", abr=128, audio_channels=2),
            audio_only("251", abr=160, audio_channels=2),
            muxed("18", height=360, width=640, tbr=800),
        ]

        selection = select_format(formats, "1080p")

        assert selection.format_ids == ("137", "251")
        assert selection.format_spec == "137+251"
        assert selection.video is formats[0]
        assert selection.audio is formats[3]
        assert selection.needs_merge is True
        assert selection.selected_height == 1080

    def test_capped_selection_picks_video_under_cap(self) -> None:
        formats = [
            video_only("137", height=1080, width=1920),
            video_only("136", height=720, width=1280),
            audio_only("140", abr=128),
        ]

        selection = select_format(formats, "720p")

        assert selection.format_ids == ("136", "140")
        assert selection.selected_height == 720

    def test_never_exceeds_cap_when_only_higher_formats_exist(self) -> None:
        formats = [
            video_only("137", height=1080, width=1920),
            video_only("136", height=720, width=1280),
            audio_only("140", abr=128),
        ]

        with pytest.raises(FormatUnavailableError) as excinfo:
            select_format(formats, "480p")

        message = str(excinfo.value)
        assert "480p" in message
        assert "1080p, 720p" in message

    def test_height_at_cap_boundary_is_allowed(self) -> None:
        formats = [video_only("720", height=720), audio_only("140", abr=128)]

        assert select_format(formats, "720p").format_ids == ("720", "140")

    def test_height_above_cap_is_excluded(self) -> None:
        formats = [video_only("721", height=721), audio_only("140", abr=128)]

        with pytest.raises(FormatUnavailableError):
            select_format(formats, "720p")

    def test_unknown_height_excluded_when_cap_is_active(self) -> None:
        formats = [
            video_only("unknown", height=None, tbr=9000),
            video_only("known", height=480, tbr=1000),
            audio_only("140", abr=128),
        ]

        selection = select_format(formats, "480p")

        assert selection.format_ids == ("known", "140")

    def test_unknown_height_is_allowed_for_best_quality(self) -> None:
        formats = [
            video_only("unknown", height=None, tbr=3000),
            audio_only("140", abr=128),
        ]

        selection = select_format(formats, "best")

        assert selection.format_ids == ("unknown", "140")

    def test_cap_raises_when_all_video_heights_are_unknown(self) -> None:
        formats = [
            video_only("unknown", height=None, tbr=3000),
            audio_only("140", abr=128),
        ]

        with pytest.raises(FormatUnavailableError, match="available heights: unknown"):
            select_format(formats, "720p")

    def test_prefers_muxed_when_no_audio_only_stream_exists(self) -> None:
        formats = [
            video_only("137", height=1080, width=1920),
            muxed("22", height=720, width=1280),
        ]

        selection = select_format(formats, "1080p")

        assert selection.format_ids == ("22",)
        assert selection.audio is None
        assert selection.needs_merge is False

    def test_returns_video_only_when_no_audio_is_available(self) -> None:
        formats = [video_only("137", height=1080, width=1920)]

        selection = select_format(formats, "best")

        assert selection.format_ids == ("137",)
        assert selection.audio is None
        assert selection.needs_merge is False

    def test_selects_audio_only_when_source_has_no_video(self) -> None:
        formats = [
            audio_only("140", abr=128),
            audio_only("251", abr=160, audio_channels=2),
        ]

        selection = select_format(formats, "720p")

        assert selection.format_ids == ("251",)
        assert selection.video is None
        assert selection.is_audio_only is True
        assert selection.needs_merge is False
        assert selection.selected_height is None

    def test_audio_tie_breakers(self) -> None:
        stereo = audio_only("a", abr=128, audio_channels=2, filesize=1000)
        surround = audio_only("b", abr=128, audio_channels=6, filesize=1000)
        larger = audio_only("c", abr=128, audio_channels=6, filesize=2000)

        assert select_format([stereo, surround]).format_ids == ("b",)
        assert select_format([surround, larger]).format_ids == ("c",)

    def test_audio_uses_tbr_when_abr_is_missing(self) -> None:
        low = audio_only("low", abr=None, tbr=100)
        high = audio_only("high", abr=None, tbr=200)

        assert select_format([low, high]).format_ids == ("high",)

    def test_video_tie_breaker_uses_fps(self) -> None:
        low = video_only("low", height=1080, width=1920, fps=30.0)
        high = video_only("high", height=1080, width=1920, fps=60.0)

        assert select_format([low, high]).format_ids == ("high",)

    def test_raises_for_empty_format_list(self) -> None:
        with pytest.raises(FormatUnavailableError):
            select_format([], "best")

    def test_raises_when_no_format_has_streams(self) -> None:
        unusable = MediaFormat(format_id="x", vcodec="none", acodec="none")

        with pytest.raises(FormatUnavailableError):
            select_format([unusable], "best")

    def test_validates_quality_before_formats(self) -> None:
        with pytest.raises(InvalidQualityError):
            select_format([], "4k")

    def test_rejects_non_media_format_items(self) -> None:
        with pytest.raises(InvalidFormatError):
            select_format([{"format_id": "137"}], "best")  # type: ignore[list-item]


class TestSelectFormatsById:
    @staticmethod
    def make_formats() -> list[MediaFormat]:
        return [
            muxed("22", height=720, width=1280),
            video_only("137", height=1080, width=1920),
            audio_only("140", abr=128),
            audio_only("251", abr=160),
        ]

    def test_selects_single_muxed_format(self) -> None:
        formats = self.make_formats()

        selection = select_formats_by_id(formats, "22")

        assert selection.format_ids == ("22",)
        assert selection.video is formats[0]
        assert selection.audio is None
        assert selection.needs_merge is False

    def test_selects_single_video_only_format(self) -> None:
        formats = self.make_formats()

        selection = select_formats_by_id(formats, "137")

        assert selection.format_ids == ("137",)
        assert selection.video is formats[1]
        assert selection.audio is None
        assert selection.needs_merge is False

    def test_selects_single_audio_only_format(self) -> None:
        formats = self.make_formats()

        selection = select_formats_by_id(formats, "140")

        assert selection.format_ids == ("140",)
        assert selection.video is None
        assert selection.audio is formats[2]
        assert selection.is_audio_only is True

    @pytest.mark.parametrize("spec", ["137+140", "140+137", " 137 + 140 "])
    def test_selects_video_audio_pair_and_normalizes_order(self, spec: str) -> None:
        formats = self.make_formats()

        selection = select_formats_by_id(formats, spec)

        assert selection.format_ids == ("137", "140")
        assert selection.video is formats[1]
        assert selection.audio is formats[2]
        assert selection.needs_merge is True

    def test_missing_single_id_raises(self) -> None:
        with pytest.raises(FormatUnavailableError) as excinfo:
            select_formats_by_id(self.make_formats(), "999")

        assert "999" in str(excinfo.value)

    def test_missing_pair_member_raises(self) -> None:
        with pytest.raises(FormatUnavailableError) as excinfo:
            select_formats_by_id(self.make_formats(), "137+999")

        assert "999" in str(excinfo.value)

    def test_duplicate_ids_are_rejected(self) -> None:
        with pytest.raises(InvalidFormatError):
            select_formats_by_id(self.make_formats(), "137+137")

    @pytest.mark.parametrize("spec", ["", "   ", "+", "137+", "+140", "137++140", None, 137])
    def test_malformed_specifications_are_rejected(self, spec: object) -> None:
        with pytest.raises(InvalidFormatError):
            select_formats_by_id(
                self.make_formats(),
                spec,  # type: ignore[arg-type]
            )

    def test_rejects_more_than_two_formats(self) -> None:
        with pytest.raises(InvalidFormatError):
            select_formats_by_id(self.make_formats(), "137+140+22")

    def test_rejects_two_video_formats(self) -> None:
        with pytest.raises(InvalidFormatError):
            select_formats_by_id(self.make_formats(), "137+22")

    def test_rejects_two_audio_formats(self) -> None:
        with pytest.raises(InvalidFormatError):
            select_formats_by_id(self.make_formats(), "140+251")

    def test_rejects_muxed_video_plus_audio(self) -> None:
        with pytest.raises(InvalidFormatError, match="already includes audio"):
            select_formats_by_id(self.make_formats(), "22+140")

    def test_rejects_format_without_recognized_streams(self) -> None:
        formats = [
            *self.make_formats(),
            MediaFormat(format_id="empty", vcodec="none", acodec="none"),
        ]

        with pytest.raises(InvalidFormatError):
            select_formats_by_id(formats, "empty")

    def test_rejects_missing_id_when_no_formats_exist(self) -> None:
        with pytest.raises(FormatUnavailableError):
            select_formats_by_id([], "137")

    def test_rejects_non_media_format_items(self) -> None:
        with pytest.raises(InvalidFormatError):
            select_formats_by_id(
                [{"format_id": "137"}],  # type: ignore[list-item]
                "137",
            )


class TestFormatIntegration:
    def test_parse_formats_selection_pipeline(self) -> None:
        raw_formats = [
            {
                "format_id": "18",
                "ext": "mp4",
                "width": 640,
                "height": 360,
                "vcodec": "avc1",
                "acodec": "mp4a",
                "filesize": 100000,
            },
            {
                "format_id": "137",
                "ext": "mp4",
                "width": 1920,
                "height": 1080,
                "vcodec": "avc1",
                "acodec": "none",
                "filesize_approx": 500000,
            },
            {
                "format_id": "140",
                "ext": "m4a",
                "vcodec": "none",
                "acodec": "mp4a",
                "abr": 128,
                "filesize": 20000,
            },
        ]

        parsed = parse_formats(raw_formats)

        capped = select_format(parsed, "720p")
        assert capped.format_ids == ("18",)

        best = select_format(parsed, "1080p")
        assert best.format_ids == ("137", "140")
        assert best.needs_merge is True

        explicit = select_formats_by_id(parsed, "137+140")
        assert explicit.format_ids == ("137", "140")
        assert explicit.needs_merge is True


class TestProvenanceAwareStreamClassification:
    @staticmethod
    def hls_audio_format(
        format_id: str = "default-audio-group-stream_5",
        *,
        acodec: str | None = None,
        resolution: str | None = "audio only",
    ) -> MediaFormat:
        raw = {
            "format_id": format_id,
            "ext": "mp4",
            "vcodec": "none",
            "acodec": acodec,
            "video_ext": "none",
            "audio_ext": "mp4",
            "protocol": "m3u8_native",
            "format_note": "stream_5",
        }
        if resolution is not None:
            raw["resolution"] = resolution
        return MediaFormat.from_ytdlp(raw)

    @staticmethod
    def hls_video_format(format_id: str = "1410") -> MediaFormat:
        return MediaFormat.from_ytdlp(
            {
                "format_id": format_id,
                "ext": "mp4",
                "width": 640,
                "height": 480,
                "vcodec": "avc1.4d401f",
                "acodec": "none",
                "video_ext": "mp4",
                "audio_ext": "none",
                "resolution": "640x480",
                "protocol": "m3u8_native",
            }
        )

    def test_hls_audio_rendition_with_missing_codec_uses_normalized_evidence(self) -> None:
        fmt = self.hls_audio_format()

        assert fmt.vcodec == "none"
        assert fmt.acodec is None
        assert fmt.video_ext == "none"
        assert fmt.audio_ext == "mp4"
        assert fmt.video_presence is StreamPresence.ABSENT
        assert fmt.audio_presence is StreamPresence.PRESENT
        assert fmt.stream_layout is StreamLayout.AUDIO_ONLY
        assert fmt.has_video is False
        assert fmt.has_audio is True
        assert fmt.resolution_label == "audio only"

    def test_hls_audio_rendition_with_explicit_audio_codec_is_audio_only(self) -> None:
        fmt = self.hls_audio_format(acodec="mp4a.40.2", resolution=None)

        assert fmt.audio_presence is StreamPresence.PRESENT
        assert fmt.video_presence is StreamPresence.ABSENT
        assert fmt.stream_layout is StreamLayout.AUDIO_ONLY

    def test_video_only_hls_rendition_is_confirmed_video_only(self) -> None:
        fmt = self.hls_video_format()

        assert fmt.video_presence is StreamPresence.PRESENT
        assert fmt.audio_presence is StreamPresence.ABSENT
        assert fmt.stream_layout is StreamLayout.VIDEO_ONLY
        assert fmt.has_video is True
        assert fmt.has_audio is False

    def test_ordinary_audio_only_format_is_confirmed_audio_only(self) -> None:
        fmt = MediaFormat.from_ytdlp(
            {
                "format_id": "140",
                "ext": "m4a",
                "vcodec": "none",
                "acodec": "mp4a",
                "video_ext": "none",
                "audio_ext": "m4a",
            }
        )

        assert fmt.video_presence is StreamPresence.ABSENT
        assert fmt.audio_presence is StreamPresence.PRESENT
        assert fmt.stream_layout is StreamLayout.AUDIO_ONLY

    def test_muxed_audio_video_format_is_confirmed_muxed(self) -> None:
        fmt = MediaFormat.from_ytdlp(
            {
                "format_id": "hls-720",
                "ext": "mp4",
                "vcodec": "avc1.64001f",
                "acodec": "mp4a.40.2",
                "video_ext": "mp4",
                "audio_ext": "none",
                "resolution": "720x576",
            }
        )

        assert fmt.stream_layout is StreamLayout.MUXED
        assert fmt.video_presence is StreamPresence.PRESENT
        assert fmt.audio_presence is StreamPresence.PRESENT
        assert fmt.has_video is True
        assert fmt.has_audio is True

        selection = select_format([fmt], "best")
        assert selection.format_ids == ("hls-720",)
        assert selection.needs_merge is False
        by_id = select_formats_by_id([fmt], "hls-720")
        assert by_id.format_ids == ("hls-720",)

    def test_missing_audio_codec_with_audio_ext_none_remains_unknown(self) -> None:
        fmt = MediaFormat.from_ytdlp(
            {
                "format_id": "video-audio-unknown",
                "ext": "mp4",
                "vcodec": "avc1.64001f",
                "acodec": None,
                "video_ext": "mp4",
                "audio_ext": "none",
            }
        )

        assert fmt.video_presence is StreamPresence.PRESENT
        assert fmt.audio_presence is StreamPresence.UNKNOWN
        assert fmt.stream_layout is StreamLayout.UNKNOWN

    @pytest.mark.parametrize(
        "raw",
        [
            {"format_id": "missing", "video_ext": "mp4", "audio_ext": "none"},
            {
                "format_id": "empty",
                "vcodec": "",
                "acodec": "",
                "video_ext": "mp4",
                "audio_ext": "none",
            },
            {
                "format_id": "unrecognized",
                "vcodec": "weirdvideo",
                "acodec": "weirdaudio",
                "video_ext": "mp4",
                "audio_ext": "none",
            },
        ],
        ids=["missing", "empty", "unrecognized"],
    )
    def test_missing_empty_and_unrecognized_codecs_remain_unknown(
        self,
        raw: dict[str, Any],
    ) -> None:
        fmt = MediaFormat.from_ytdlp(raw)

        assert fmt.video_presence is StreamPresence.UNKNOWN
        assert fmt.audio_presence is StreamPresence.UNKNOWN
        assert fmt.stream_layout is StreamLayout.UNKNOWN

    def test_contradictory_codec_and_extension_metadata_remains_unknown(self) -> None:
        fmt = MediaFormat.from_ytdlp(
            {
                "format_id": "contradictory",
                "ext": "mp4",
                "vcodec": "avc1.64001f",
                "acodec": "mp4a.40.2",
                "video_ext": "none",
                "audio_ext": "mp4",
            }
        )

        assert fmt.video_presence is StreamPresence.UNKNOWN
        assert fmt.audio_presence is StreamPresence.PRESENT
        assert fmt.stream_layout is StreamLayout.UNKNOWN

    def test_unrecognized_codec_selection_stays_permissive_with_unknown_layout(self) -> None:
        fmt = MediaFormat.from_ytdlp(
            {
                "format_id": "weird-video",
                "ext": "webm",
                "vcodec": "weirdvideo",
                "acodec": "aac",
                "height": 720,
            }
        )

        assert fmt.video_presence is StreamPresence.UNKNOWN
        assert fmt.audio_presence is StreamPresence.PRESENT
        assert fmt.stream_layout is StreamLayout.UNKNOWN
        assert fmt.has_video is True
        assert fmt.has_audio is True

        selection = select_format([fmt], "best")
        assert selection.video is fmt
        assert selection.audio is None
        assert selection.needs_merge is False

        by_id = select_formats_by_id([fmt], fmt.format_id)
        assert by_id.video is fmt
        assert by_id.audio is None

    def test_unrecognized_video_codec_can_be_selected_as_compatibility_component(self) -> None:
        video = MediaFormat.from_ytdlp(
            {
                "format_id": "weird-video",
                "ext": "webm",
                "vcodec": "weirdvideo",
                "acodec": "none",
            }
        )
        audio = MediaFormat.from_ytdlp(
            {
                "format_id": "140",
                "ext": "m4a",
                "vcodec": "none",
                "acodec": "mp4a",
            }
        )

        assert video.video_presence is StreamPresence.UNKNOWN
        assert video.stream_layout is StreamLayout.UNKNOWN

        selection = select_formats_by_id([video, audio], "weird-video+140")
        assert selection.video is video
        assert selection.audio is audio
        assert selection.needs_merge is True

    def test_unknown_generic_format_preserves_uncertainty(self) -> None:
        # yt-dlp synthesizes video_ext for generic URL formats whose codecs
        # are both unknown; that heuristic must not become confirmed
        # video-only or muxed metadata.
        fmt = MediaFormat.from_ytdlp(
            {
                "format_id": "mp4",
                "ext": "mp4",
                "vcodec": None,
                "acodec": None,
                "video_ext": "mp4",
                "audio_ext": "none",
                "protocol": "https",
                "format": "mp4 - unknown",
            }
        )

        assert fmt.video_presence is StreamPresence.UNKNOWN
        assert fmt.audio_presence is StreamPresence.UNKNOWN
        assert fmt.stream_layout is StreamLayout.UNKNOWN

        selection = select_format([fmt], "best")
        assert selection.video is fmt
        assert selection.audio is None
        assert selection.is_audio_only is False
        assert selection.needs_merge is False

        by_id = select_formats_by_id([fmt], "mp4")
        assert by_id.video is fmt
        assert by_id.audio is None

    def test_audio_group_looking_id_without_evidence_stays_unknown(self) -> None:
        fmt = MediaFormat.from_ytdlp(
            {
                "format_id": "default-audio-group-stream_5",
                "ext": "mp4",
                "vcodec": "none",
                "acodec": None,
                "protocol": "m3u8_native",
                "format_note": "stream_5",
            }
        )
        video = self.hls_video_format()

        assert fmt.video_presence is StreamPresence.ABSENT
        assert fmt.audio_presence is StreamPresence.UNKNOWN
        assert fmt.stream_layout is StreamLayout.UNKNOWN
        assert fmt.has_audio is False

        single = select_formats_by_id([fmt], fmt.format_id)
        assert single.video is fmt
        assert single.audio is None
        assert single.is_audio_only is False

        with pytest.raises(InvalidFormatError):
            select_formats_by_id(
                [video, fmt],
                f"{video.format_id}+{fmt.format_id}",
            )

    def test_invalid_two_part_selection_combinations_are_rejected(self) -> None:
        video = self.hls_video_format()
        audio = self.hls_audio_format("default-audio-group-stream_5")
        other_audio = self.hls_audio_format(
            "default-audio-group-stream_6",
            acodec="mp4a.40.2",
        )
        muxed_format = muxed("18", height=360)
        unknown = MediaFormat(format_id="unknown")

        with pytest.raises(InvalidFormatError):
            select_formats_by_id(
                [audio, other_audio],
                f"{audio.format_id}+{other_audio.format_id}",
            )
        with pytest.raises(InvalidFormatError, match="already includes audio"):
            select_formats_by_id(
                [muxed_format, audio],
                f"{muxed_format.format_id}+{audio.format_id}",
            )
        with pytest.raises(InvalidFormatError):
            select_formats_by_id(
                [unknown, audio],
                f"{unknown.format_id}+{audio.format_id}",
            )
        with pytest.raises(InvalidFormatError):
            select_formats_by_id(
                [video, muxed_format],
                f"{video.format_id}+{muxed_format.format_id}",
            )

    def test_selects_video_plus_reliably_identified_alternate_audio(self) -> None:
        video = self.hls_video_format()
        alternate_audio = self.hls_audio_format("default-audio-group-stream_5")
        other_audio = self.hls_audio_format(
            "default-audio-group-stream_6",
            acodec="mp4a.40.2",
        )

        selection = select_formats_by_id(
            [video, alternate_audio, other_audio],
            f"{video.format_id}+{alternate_audio.format_id}",
        )

        assert selection.video is video
        assert selection.audio is alternate_audio
        assert selection.needs_merge is True
        assert selection.format_spec == ("1410+default-audio-group-stream_5")

        quality_selection = select_format(
            [video, alternate_audio, other_audio],
            "480p",
        )
        assert quality_selection.video is video
        assert quality_selection.audio is alternate_audio
        assert quality_selection.needs_merge is True

    def test_unrelated_unknown_formats_are_not_misclassified_as_audio_only(self) -> None:
        first = MediaFormat.from_ytdlp(
            {
                "format_id": "direct-a",
                "ext": "mp4",
                "vcodec": None,
                "acodec": None,
            }
        )
        second = MediaFormat.from_ytdlp(
            {
                "format_id": "direct-b",
                "ext": "webm",
                "vcodec": None,
                "acodec": None,
            }
        )

        assert first.stream_layout is StreamLayout.UNKNOWN
        assert second.stream_layout is StreamLayout.UNKNOWN
        selection = select_format([first, second], "best")

        assert selection.video is first
        assert selection.audio is None
        assert selection.is_audio_only is False
        assert selection.needs_merge is False

    def test_merge_input_selection_validation_remains_enforced(self) -> None:
        video = self.hls_video_format()
        alternate_audio = self.hls_audio_format("default-audio-group-stream_5")
        muxed_format = muxed("18", height=360)
        unknown = MediaFormat(format_id="unknown")

        valid = FormatSelection(video=video, audio=alternate_audio)
        assert valid.needs_merge is True

        with pytest.raises(InvalidFormatError, match="containing audio"):
            FormatSelection(video=muxed_format, audio=alternate_audio)
        with pytest.raises(InvalidFormatError, match="confirmed video presence"):
            FormatSelection(video=unknown, audio=alternate_audio)
        with pytest.raises(InvalidFormatError, match="audio-only"):
            FormatSelection(video=video, audio=unknown)
        with pytest.raises(InvalidFormatError, match="video stream"):
            FormatSelection(video=alternate_audio)


def test_public_api_is_exposed() -> None:
    for name in formats_module.__all__:
        assert hasattr(formats_module, name)


class TestDiscoverySelectionAgreement:
    """Every resolution that ``info`` displays must be requestable and selectable.

    The reported defect: ``info`` listed 240p rows while ``download --quality
    240p`` rejected the value, because the quality vocabulary was a closed set of
    presets. These fixtures mirror the extractor output that produced it (generic
    quality-labelled rows with no codec metadata alongside HLS variants).
    """

    @staticmethod
    def _reported_formats() -> list[MediaFormat]:
        raw = [
            {"format_id": "240p", "height": 240, "ext": "mp4", "url": "https://example.test/1"},
            {
                "format_id": "hls-412",
                "height": 240,
                "width": 426,
                "ext": "mp4",
                "vcodec": "avc1.64001e",
                "acodec": "mp4a.40.2",
                "protocol": "m3u8_native",
                "url": "https://example.test/2",
            },
            {"format_id": "480p", "height": 480, "ext": "mp4", "url": "https://example.test/3"},
            {
                "format_id": "hls-943",
                "height": 480,
                "width": 854,
                "ext": "mp4",
                "vcodec": "avc1.64001f",
                "acodec": "mp4a.40.2",
                "protocol": "m3u8_native",
                "url": "https://example.test/4",
            },
            {"format_id": "720p", "height": 720, "ext": "mp4", "url": "https://example.test/5"},
            {
                "format_id": "hls-1662",
                "height": 720,
                "width": 1280,
                "ext": "mp4",
                "vcodec": "avc1.640020",
                "acodec": "mp4a.40.2",
                "protocol": "m3u8_native",
                "url": "https://example.test/6",
            },
            {"format_id": "1080p", "height": 1080, "ext": "mp4", "url": "https://example.test/7"},
            {
                "format_id": "hls-3373",
                "height": 1080,
                "width": 1920,
                "ext": "mp4",
                "vcodec": "avc1.640028",
                "acodec": "mp4a.40.2",
                "protocol": "m3u8_native",
                "url": "https://example.test/8",
            },
        ]
        return parse_formats(raw)

    def test_downloadable_240p_is_selectable_by_height(self) -> None:
        formats = self._reported_formats()

        selection = select_format(formats, "240p")

        # The real 240p stream is the HLS variant; the generic row is not a
        # classified video stream, so it must not shadow it.
        assert selection.format_ids == ("hls-412",)
        assert selection.selected_height == 240

    @pytest.mark.parametrize(
        ("quality", "expected_id", "expected_height"),
        [
            ("240p", "hls-412", 240),
            ("360p", "hls-412", 240),
            ("480p", "hls-943", 480),
            ("720p", "hls-1662", 720),
            ("1080p", "hls-3373", 1080),
            ("best", "hls-3373", 1080),
        ],
    )
    def test_every_advertised_height_is_selectable(
        self, quality: str, expected_id: str, expected_height: int
    ) -> None:
        formats = self._reported_formats()

        selection = select_format(formats, quality)

        assert selection.format_ids == (expected_id,)
        assert selection.selected_height == expected_height
        max_height = parse_quality(quality).max_height
        if max_height is not None:
            assert selection.selected_height is not None
            assert selection.selected_height <= max_height

    def test_generic_height_row_is_selected_when_it_is_the_only_option(self) -> None:
        # A source that reports only generic quality rows (no codec metadata and
        # no classified video stream) must still be selectable by that height.
        formats = parse_formats(
            [{"format_id": "240p", "height": 240, "ext": "mp4", "url": "https://example.test/a"}]
        )

        selection = select_format(formats, "240p")

        assert selection.format_ids == ("240p",)
        assert selection.selected_height == 240

    def test_generic_height_row_above_the_requested_cap_is_rejected(self) -> None:
        formats = parse_formats(
            [{"format_id": "480p", "height": 480, "ext": "mp4", "url": "https://example.test/a"}]
        )

        with pytest.raises(FormatUnavailableError) as excinfo:
            select_format(formats, "240p")

        assert "240p" in str(excinfo.value)
        assert "480p" in str(excinfo.value)

    def test_heights_are_matched_by_resolution_not_format_id(self) -> None:
        # Format IDs are extractor-specific labels; the cap must use metadata.
        formats = parse_formats(
            [
                {
                    "format_id": "hd",
                    "height": 720,
                    "width": 1280,
                    "vcodec": "avc1",
                    "acodec": "mp4a",
                    "url": "https://example.test/hd",
                },
                {
                    "format_id": "sd",
                    "height": 240,
                    "width": 426,
                    "vcodec": "avc1",
                    "acodec": "mp4a",
                    "url": "https://example.test/sd",
                },
            ]
        )

        assert select_format(formats, "240p").format_ids == ("sd",)
        assert select_format(formats, "720p").format_ids == ("hd",)
        with pytest.raises(FormatUnavailableError):
            select_format(formats, "144p")

    def test_explicit_format_ids_still_work(self) -> None:
        formats = self._reported_formats()

        assert select_formats_by_id(formats, "240p").format_ids == ("240p",)
        assert select_formats_by_id(formats, "hls-412").format_ids == ("hls-412",)

    def test_unavailable_height_reports_available_heights(self) -> None:
        formats = parse_formats(
            [
                {
                    "format_id": "720",
                    "height": 720,
                    "width": 1280,
                    "vcodec": "avc1",
                    "acodec": "mp4a",
                    "url": "https://example.test/a",
                }
            ]
        )

        with pytest.raises(FormatUnavailableError) as excinfo:
            select_format(formats, "240p")

        message = str(excinfo.value)
        assert "No video format at or below 240p" in message
        assert "720p" in message
