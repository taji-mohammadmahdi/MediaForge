"""Media format representation and selection for mediaforge-cli.

This module is intentionally independent of yt-dlp's download machinery. It
parses yt-dlp format dictionaries into immutable :class:`MediaFormat` objects
and provides deterministic quality selection that never exceeds a requested
maximum video height.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from mediaforge_cli._diagnostics import (
    coerce_optional_text as _coerce_text,
    coerce_positive_float as _coerce_positive_float,
)
from mediaforge_cli._redact import redact_sensitive_text
from mediaforge_cli.errors import (
    FormatUnavailableError,
    InvalidFormatError,
    InvalidQualityError,
)

__all__ = [
    "FormatSelection",
    "MediaFormat",
    "Quality",
    "QualityLimit",
    "QualityRequest",
    "parse_formats",
    "parse_quality",
    "select_format",
    "select_formats_by_id",
    "supported_qualities_text",
]


def _coerce_positive_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    number = _coerce_positive_float(value)
    if number is None:
        return None
    result = int(number)
    return result if result > 0 else None


def _codec_present(codec: str | None) -> bool:
    if codec is None:
        return False
    return codec.strip().lower() not in ("", "none")


@dataclass(frozen=True, slots=True)
class MediaFormat:
    """Normalized representation of a single media format.

    Instances are usually created from raw yt-dlp format dictionaries with
    :meth:`from_ytdlp`, but can also be constructed directly with normalized
    field values. Numeric fields, when provided, must be positive.

    ``duration`` is the duration yt-dlp reports on this format dictionary,
    when the extractor provides one. yt-dlp does not define ``duration`` as a
    standard format field and most extractors report it only for the media
    item as a whole; extractors that do populate it commonly copy webpage or
    API metadata onto the format rather than measuring the rendition.
    MediaForge therefore treats a format-level duration as an approximate
    reference. Callers with a verified exact rendition duration can pass a
    :class:`~mediaforge_cli.duration.DurationReference` explicitly.
    """

    format_id: str
    ext: str | None = None
    width: int | None = None
    height: int | None = None
    fps: float | None = None
    vcodec: str | None = None
    acodec: str | None = None
    tbr: float | None = None
    vbr: float | None = None
    abr: float | None = None
    audio_channels: int | None = None
    filesize: int | None = None
    filesize_approx: int | None = None
    protocol: str | None = None
    format_note: str | None = None
    duration: float | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.format_id, str):
            raise InvalidFormatError("format_id must be a string")
        cleaned_id = self.format_id.strip()
        if not cleaned_id:
            raise InvalidFormatError("format_id must be a non-empty string")
        if cleaned_id != self.format_id:
            object.__setattr__(self, "format_id", cleaned_id)

        for field_name in (
            "ext",
            "vcodec",
            "acodec",
            "protocol",
            "format_note",
        ):
            value = getattr(self, field_name)
            if value is not None and not isinstance(value, str):
                raise InvalidFormatError(f"{field_name} must be a string or None")
        note = self.format_note
        if isinstance(note, str):
            redacted_note = redact_sensitive_text(note)
            if redacted_note != note:
                object.__setattr__(self, "format_note", redacted_note)

        for field_name in (
            "width",
            "height",
            "audio_channels",
            "filesize",
            "filesize_approx",
        ):
            value = getattr(self, field_name)
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise InvalidFormatError(f"{field_name} must be a positive integer or None")
            if isinstance(value, float):
                if not math.isfinite(value) or value <= 0 or not value.is_integer():
                    raise InvalidFormatError(f"{field_name} must be a positive integer or None")
                object.__setattr__(self, field_name, int(value))
            elif value <= 0:
                raise InvalidFormatError(f"{field_name} must be a positive integer or None")

        for field_name in ("fps", "tbr", "vbr", "abr", "duration"):
            value = getattr(self, field_name)
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise InvalidFormatError(f"{field_name} must be a positive number when provided")
            try:
                number = float(value)
            except OverflowError:
                raise InvalidFormatError(
                    f"{field_name} must be a finite positive number when provided"
                ) from None
            if not math.isfinite(number) or number <= 0:
                raise InvalidFormatError(f"{field_name} must be a positive number when provided")
            if isinstance(value, int):
                object.__setattr__(self, field_name, number)

    @classmethod
    def from_ytdlp(cls, data: Mapping[str, Any]) -> MediaFormat:
        """Create a format from a raw yt-dlp format dictionary.

        Optional numeric fields that are missing, non-numeric, non-finite, or
        non-positive are treated as unknown (``None``) rather than causing
        extraction to fail. A missing or empty ``format_id`` is an error.

        Args:
            data: Mapping returned by yt-dlp in an ``info_dict`` formats list.

        Returns:
            A normalized :class:`MediaFormat`.

        Raises:
            InvalidFormatError: If ``data`` is not a mapping or does not
                contain a non-empty string ``format_id``.
        """
        if not isinstance(data, Mapping):
            raise InvalidFormatError("Format data must be a mapping")

        raw_id = data.get("format_id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            raise InvalidFormatError("Format data must include a non-empty string 'format_id'")

        ext = _coerce_text(data.get("ext"))
        if ext is not None:
            ext = ext.lower()

        return cls(
            format_id=raw_id.strip(),
            ext=ext,
            width=_coerce_positive_int(data.get("width")),
            height=_coerce_positive_int(data.get("height")),
            fps=_coerce_positive_float(data.get("fps")),
            vcodec=_coerce_text(data.get("vcodec")),
            acodec=_coerce_text(data.get("acodec")),
            tbr=_coerce_positive_float(data.get("tbr")),
            vbr=_coerce_positive_float(data.get("vbr")),
            abr=_coerce_positive_float(data.get("abr")),
            audio_channels=_coerce_positive_int(data.get("audio_channels")),
            filesize=_coerce_positive_int(data.get("filesize")),
            filesize_approx=_coerce_positive_int(data.get("filesize_approx")),
            protocol=_coerce_text(data.get("protocol")),
            format_note=_coerce_text(data.get("format_note")),
            duration=_coerce_positive_float(data.get("duration")),
        )

    @property
    def has_video(self) -> bool:
        """Whether the format contains a video stream."""
        return _codec_present(self.vcodec)

    @property
    def has_audio(self) -> bool:
        """Whether the format contains an audio stream."""
        return _codec_present(self.acodec)

    @property
    def estimated_size(self) -> int | None:
        """Best available size estimate in bytes, or ``None`` if unknown."""
        if self.filesize is not None:
            return self.filesize
        return self.filesize_approx

    @property
    def resolution_label(self) -> str:
        """Human-readable resolution or stream-type label."""
        if self.width is not None and self.height is not None:
            return f"{self.width}x{self.height}"
        if self.height is not None:
            return f"{self.height}p"
        if self.has_video:
            return "unknown"
        if self.has_audio:
            return "audio only"
        return "unknown"


def _has_unknown_streams(fmt: MediaFormat) -> bool:
    """Whether both stream codecs are unreported rather than explicitly absent.

    A format reported by yt-dlp without codec metadata (for example a direct
    media URL handled by the generic extractor) cannot be classified as video,
    audio, or muxed, but it is still a selectable single format.
    """
    return fmt.vcodec is None and fmt.acodec is None


class Quality(StrEnum):
    """Convenience quality presets for automatic format selection.

    Membership is intentionally limited to the documented presets. Use
    :func:`parse_quality` to interpret user input, which also accepts any
    ``<height>p`` value such as ``"240p"`` and returns a :class:`QualityLimit`
    for heights that are not presets.
    """

    BEST = "best"
    P1080 = "1080p"
    P720 = "720p"
    P480 = "480p"
    P360 = "360p"

    @property
    def max_height(self) -> int | None:
        """Maximum allowed video height in pixels, or ``None`` for no cap."""
        if self is Quality.BEST:
            return None
        return int(self.value.removesuffix("p"))


@dataclass(frozen=True, slots=True)
class QualityLimit:
    """A quality request expressed as an explicit maximum video height.

    Produced by :func:`parse_quality` for ``<height>p`` input that is not one of
    the :class:`Quality` presets, so that any resolution an extractor reports can
    also be requested. Behaves like a preset for selection purposes: it exposes
    ``value`` and ``max_height``.

    Attributes:
        value: The normalized quality string, for example ``"240p"``.
        max_height: The maximum allowed video height in pixels.
    """

    value: str
    max_height: int

    def __post_init__(self) -> None:
        if not isinstance(self.value, str) or not self.value:
            raise InvalidQualityError("Quality value must be a non-empty string")
        if isinstance(self.max_height, bool) or not isinstance(self.max_height, int):
            raise InvalidQualityError("Quality max_height must be an integer")
        if self.max_height <= 0:
            raise InvalidQualityError("Quality max_height must be positive")


QualityRequest = Quality | QualityLimit
"""A parsed quality request: a documented preset or an explicit height limit."""

_HEIGHT_QUALITY_RE = re.compile(r"^(?P<height>[0-9]+)p$")


def supported_qualities_text() -> str:
    """Return the documented user-facing quality vocabulary.

    Presets are listed first because they are the supported, documented
    shortcuts; the trailing clause makes the general height form discoverable so
    that a resolution shown by ``info`` can always be requested.
    """
    return f"{_supported_qualities_text()}, or any resolution such as 240p"


def _supported_qualities_text() -> str:
    return ", ".join(quality.value for quality in Quality)


def parse_quality(value: QualityRequest | str) -> QualityRequest:
    """Parse a quality request from user input.

    Accepts the documented presets (``"best"``, ``"1080p"``, ``"720p"``,
    ``"480p"``, ``"360p"``) and any ``<height>p`` value such as ``"240p"`` or
    ``"1440p"``. A height is interpreted exactly like a preset: as a maximum
    video height. Heights outside the preset list are returned as a
    :class:`QualityLimit`, so every resolution reported by an extractor and
    displayed by ``info`` can also be selected.

    Args:
        value: A :class:`Quality` member, a :class:`QualityLimit`, or a string
            such as ``"best"`` or ``"240p"``.

    Returns:
        The corresponding :class:`Quality` preset, or a :class:`QualityLimit`
        for an explicit height.

    Raises:
        InvalidQualityError: If ``value`` is not a supported quality request.
    """
    if isinstance(value, (Quality, QualityLimit)):
        return value
    if not isinstance(value, str):
        raise InvalidQualityError(
            f"Unsupported quality {value!r}. Supported qualities: {supported_qualities_text()}."
        )
    normalized = value.strip().lower()
    try:
        return Quality(normalized)
    except ValueError:
        pass
    match = _HEIGHT_QUALITY_RE.match(normalized)
    if match is not None:
        height = int(match.group("height"))
        if height > 0:
            return QualityLimit(value=normalized, max_height=height)
    raise InvalidQualityError(
        f"Unsupported quality {value!r}. Supported qualities: {supported_qualities_text()}."
    )


@dataclass(frozen=True, slots=True)
class FormatSelection:
    """A selected video stream, audio stream, or video/audio pair.

    A selection with ``audio=None`` and a video format that already contains
    audio, or whose stream metadata is entirely unknown, represents a
    directly downloadable single format. A selection with both ``video`` and
    ``audio`` represents separate streams that must be merged, and ``video``
    is guaranteed to be video-only.
    """

    video: MediaFormat | None = None
    audio: MediaFormat | None = None

    def __post_init__(self) -> None:
        if self.video is not None and not isinstance(self.video, MediaFormat):
            raise InvalidFormatError("video must be a MediaFormat or None")
        if self.audio is not None and not isinstance(self.audio, MediaFormat):
            raise InvalidFormatError("audio must be a MediaFormat or None")
        if self.video is None and self.audio is None:
            raise InvalidFormatError("FormatSelection requires at least one selected format")
        if (
            self.video is not None
            and not self.video.has_video
            and not _has_unknown_streams(self.video)
        ):
            raise InvalidFormatError("Selected video format must contain a video stream")
        if self.audio is not None:
            if not self.audio.has_audio or self.audio.has_video:
                raise InvalidFormatError("Selected audio format must be an audio-only format")
            if self.video is not None and self.video.has_audio:
                raise InvalidFormatError(
                    "A video format containing audio cannot be combined with "
                    "a separate audio format"
                )

    @property
    def formats(self) -> tuple[MediaFormat, ...]:
        """Selected formats in download order (video first, then audio)."""
        selected: list[MediaFormat] = []
        if self.video is not None:
            selected.append(self.video)
        if self.audio is not None:
            selected.append(self.audio)
        return tuple(selected)

    @property
    def format_ids(self) -> tuple[str, ...]:
        """Format IDs of the selected formats in download order."""
        return tuple(fmt.format_id for fmt in self.formats)

    @property
    def format_spec(self) -> str:
        """yt-dlp style format specification such as ``"137+140"``."""
        return "+".join(self.format_ids)

    @property
    def needs_merge(self) -> bool:
        """Whether separate video and audio streams must be merged."""
        return self.video is not None and self.audio is not None

    @property
    def is_audio_only(self) -> bool:
        """Whether the selection contains only an audio stream."""
        return self.video is None and self.audio is not None

    @property
    def selected_height(self) -> int | None:
        """Height of the selected video stream, if known."""
        return self.video.height if self.video is not None else None


def parse_formats(
    raw_formats: Iterable[Mapping[str, Any]],
) -> tuple[MediaFormat, ...]:
    """Parse raw yt-dlp format dictionaries into :class:`MediaFormat` objects.

    Args:
        raw_formats: Iterable of yt-dlp format dictionaries.

    Returns:
        Tuple of normalized formats in the same order.

    Raises:
        InvalidFormatError: If any entry is not a valid format mapping.
    """
    return tuple(MediaFormat.from_ytdlp(data) for data in raw_formats)


def _normalize_formats(formats: Iterable[MediaFormat]) -> list[MediaFormat]:
    normalized = list(formats)
    for fmt in normalized:
        if not isinstance(fmt, MediaFormat):
            raise InvalidFormatError("formats must contain MediaFormat instances")
    return normalized


def _video_score(fmt: MediaFormat) -> tuple[int, int, float, float, int]:
    bitrate = fmt.vbr if fmt.vbr is not None else (fmt.tbr or 0.0)
    return (
        fmt.height or 0,
        fmt.width or 0,
        fmt.fps or 0.0,
        bitrate,
        fmt.estimated_size or 0,
    )


def _audio_score(fmt: MediaFormat) -> tuple[float, int, int]:
    bitrate = fmt.abr if fmt.abr is not None else (fmt.tbr or 0.0)
    return (
        bitrate,
        fmt.audio_channels or 0,
        fmt.estimated_size or 0,
    )


def _available_heights_text(video_formats: Sequence[MediaFormat]) -> str:
    heights = sorted(
        {fmt.height for fmt in video_formats if fmt.height is not None},
        reverse=True,
    )
    if not heights:
        return "unknown"
    return ", ".join(f"{height}p" for height in heights)


def select_format(
    formats: Sequence[MediaFormat],
    quality: QualityRequest | str = Quality.BEST,
) -> FormatSelection:
    """Select the best format or video/audio pair for a quality constraint.

    The requested quality is treated as a maximum video height. Formats with an
    unknown height are excluded when a height cap is active so that the cap is
    never silently exceeded. When a video-only stream is chosen and audio-only
    streams exist, the best audio-only stream is selected for merging. If no
    audio-only stream exists but a muxed stream satisfies the constraint, the
    best muxed stream is preferred so that the output retains audio. Audio-only
    sources are selected when the source has no video formats at all. When a
    source has neither classified video nor audio-only formats, a single
    format whose video and audio codecs are both unreported (for example a
    direct media URL handled by yt-dlp's generic extractor) is selected as a
    directly downloadable format, subject to the height cap.

    Args:
        formats: Available normalized media formats.
        quality: Quality preset or string to select.

    Returns:
        A :class:`FormatSelection` describing the chosen stream or streams.

    Raises:
        InvalidQualityError: If ``quality`` is not a supported preset.
        InvalidFormatError: If ``formats`` contains non-``MediaFormat`` items.
        FormatUnavailableError: If no format satisfies the request.
    """
    parsed_quality = parse_quality(quality)
    available = _normalize_formats(formats)
    if not available:
        raise FormatUnavailableError("No media formats are available for selection")

    max_height = parsed_quality.max_height
    video_formats = [fmt for fmt in available if fmt.has_video]
    audio_only_formats = [fmt for fmt in available if fmt.has_audio and not fmt.has_video]
    eligible_video = [
        fmt
        for fmt in video_formats
        if max_height is None or (fmt.height is not None and fmt.height <= max_height)
    ]

    if eligible_video:
        best_video = max(eligible_video, key=_video_score)
        if best_video.has_audio:
            return FormatSelection(video=best_video)

        if audio_only_formats:
            best_audio = max(audio_only_formats, key=_audio_score)
            return FormatSelection(video=best_video, audio=best_audio)

        muxed_video = [fmt for fmt in eligible_video if fmt.has_audio]
        if muxed_video:
            return FormatSelection(video=max(muxed_video, key=_video_score))
        return FormatSelection(video=best_video)

    if max_height is not None and video_formats:
        raise FormatUnavailableError(
            f"No video format at or below {max_height}p is available "
            f"(available heights: {_available_heights_text(video_formats)})"
        )

    if audio_only_formats:
        return FormatSelection(audio=max(audio_only_formats, key=_audio_score))

    unknown_formats = [fmt for fmt in available if _has_unknown_streams(fmt)]
    if unknown_formats:
        eligible_unknown = [
            fmt
            for fmt in unknown_formats
            if max_height is None or (fmt.height is not None and fmt.height <= max_height)
        ]
        if eligible_unknown:
            return FormatSelection(video=max(eligible_unknown, key=_video_score))
        if max_height is not None:
            raise FormatUnavailableError(
                f"No video format at or below {max_height}p is available "
                f"(available heights: "
                f"{_available_heights_text(unknown_formats)})"
            )

    raise FormatUnavailableError("No usable video or audio format is available")


def select_formats_by_id(
    formats: Sequence[MediaFormat],
    format_spec: str,
) -> FormatSelection:
    """Select explicitly requested format IDs.

    ``format_spec`` is one format ID or two IDs joined by ``"+"`` in the form
    ``video_id+audio_id``. A single ID may refer to a muxed, video-only,
    audio-only, or generic format with unreported codec metadata. A pair must
    consist of one video-only format and one audio-only format.

    Args:
        formats: Available normalized media formats.
        format_spec: Format ID or ``video_id+audio_id`` specification.

    Returns:
        A :class:`FormatSelection` for the requested formats.

    Raises:
        InvalidFormatError: If the specification is malformed, contains
            duplicate IDs, or requests an invalid combination of streams.
        FormatUnavailableError: If a requested format ID is not available.
    """
    if not isinstance(format_spec, str):
        raise InvalidFormatError("Format specification must be a string")

    parts = [part.strip() for part in format_spec.split("+")]
    if not parts or any(not part for part in parts):
        raise InvalidFormatError(
            "Format specification must contain one or two non-empty format IDs"
        )
    if len(set(parts)) != len(parts):
        raise InvalidFormatError(f"Format specification contains duplicate IDs: {format_spec!r}")

    available = _normalize_formats(formats)
    formats_by_id: dict[str, MediaFormat] = {}
    for fmt in available:
        formats_by_id.setdefault(fmt.format_id, fmt)

    missing = [part for part in parts if part not in formats_by_id]
    if missing:
        missing_text = ", ".join(repr(item) for item in missing)
        raise FormatUnavailableError(f"Requested format ID(s) not available: {missing_text}")

    selected = [formats_by_id[part] for part in parts]
    if len(selected) == 1:
        fmt = selected[0]
        if fmt.has_video:
            return FormatSelection(video=fmt)
        if fmt.has_audio:
            return FormatSelection(audio=fmt)
        if _has_unknown_streams(fmt):
            return FormatSelection(video=fmt)
        raise InvalidFormatError(
            f"Format {fmt.format_id!r} has no recognized video or audio stream"
        )

    if len(selected) != 2:
        raise InvalidFormatError(
            "Format specification may combine at most one video and one audio format"
        )

    video_formats = [fmt for fmt in selected if fmt.has_video]
    audio_formats = [fmt for fmt in selected if fmt.has_audio and not fmt.has_video]
    if len(video_formats) != 1 or len(audio_formats) != 1:
        raise InvalidFormatError(
            "A two-part format specification must contain one video format "
            "and one audio-only format"
        )

    video = video_formats[0]
    audio = audio_formats[0]
    if video.has_audio:
        raise InvalidFormatError(
            f"Video format {video.format_id!r} already includes audio and "
            "cannot be combined with another audio format"
        )
    return FormatSelection(video=video, audio=audio)
