"""FFprobe media inspection and output validation for mediaforge-cli.

This module locates FFprobe, inspects media files by parsing FFprobe JSON
output, normalizes technical metadata, and validates that an output file exists
as a readable, non-empty regular media file with the expected container,
stream layout, duration, resolution, codecs, and optional bitrate range. It
does not modify, move, or delete media files; callers remain responsible for
their own cleanup policies.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Protocol, TypeAlias

from mediaforge_cli._diagnostics import (
    clean_diagnostic as _clean_diagnostic,
    coerce_text as _coerce_text,
    strip_ansi,
    validate_timeout as _validate_timeout,
)
from mediaforge_cli._fsutil import (
    DISK_PATTERNS as _DISK_PATTERNS,
    PERMISSION_PATTERNS as _PERMISSION_PATTERNS,
    os_error_kind as _os_error_kind,
)
from mediaforge_cli._redact import redact_exception_chain_in_place
from mediaforge_cli._subprocess import (
    DEFAULT_DIAGNOSTIC_LIMIT,
    LOCAL_MEDIA_PROTOCOL_WHITELIST,
    PROBE_STDOUT_LIMIT,
    run_bounded_subprocess,
)
from mediaforge_cli.duration import (
    DEFAULT_DURATION_TOLERANCE,
    DEFAULT_METADATA_DRIFT_LIMIT,
    ContainerTimelineCheck,
    ContainerTimelineOutcome,
    DurationCheck,
    DurationExactness,
    DurationOutcome,
    DurationReference,
    DurationSource,
    StreamDurationCheck,
    StreamDurationOutcome,
    compare_durations,
)
from mediaforge_cli.errors import (
    DiskSpaceError,
    FFmpegExecutionError,
    FFmpegNotFoundError,
    InvalidMediaFormatError,
    MediaCompletenessError,
    MediaForgeError,
    MediaNotFoundError,
    OutputValidationError,
    PermissionDeniedError,
)
from mediaforge_cli.formats import StreamPresence

__all__ = [
    "DEFAULT_DURATION_TOLERANCE",
    "DEFAULT_METADATA_DRIFT_LIMIT",
    "CodecCheck",
    "ContainerCheck",
    "DurationCheck",
    "DurationExactness",
    "DurationOutcome",
    "DurationReference",
    "DurationSource",
    "ContainerTimelineCheck",
    "ContainerTimelineOutcome",
    "ExpectedMediaMetadata",
    "MediaInspection",
    "MediaMetadata",
    "MediaStream",
    "MetadataExpectations",
    "MetadataOutcome",
    "MetadataSource",
    "ResolutionCheck",
    "StreamDurationCheck",
    "StreamDurationOutcome",
    "StreamPresenceCheck",
    "ValidatedMedia",
    "find_ffprobe",
    "inspect_media",
    "validate_media",
]

STREAM_DURATION_TOLERANCE = 1.0
"""Default tolerance in seconds for audio/video duration agreement."""

CONTAINER_DURATION_TOLERANCE = 0.5
"""Default tolerance in seconds for container/stream timeline agreement."""

_COMPARISON_EPSILON = 1e-9

_INVALID_MEDIA_PATTERNS = (
    "invalid data found",
    "invalid data",
    "bad media",
    "corrupt",
    "moov atom not found",
    "header missing",
    "end of file",
    "truncated",
    "could not find codec parameters",
    "error while decoding",
    "invalid nal",
    "unreadable",
    "not a media",
)

_MP4_FAMILY_TOKENS = frozenset(
    {
        "mp4",
        "m4v",
        "m4a",
        "m4b",
        "mov",
        "3gp",
        "3g2",
        "mj2",
        "f4v",
        "psp",
        "ism",
        "ismv",
        "isma",
    }
)
_MATROSKA_FAMILY_TOKENS = frozenset({"matroska", "webm"})
_MPEGTS_FAMILY_TOKENS = frozenset({"mpegts"})

_CONTAINER_EXPECTATION_TOKENS: dict[str, frozenset[str]] = {
    **{token: _MP4_FAMILY_TOKENS for token in _MP4_FAMILY_TOKENS},
    **{
        token: _MATROSKA_FAMILY_TOKENS
        for token in (
            "mkv",
            "matroska",
            "mka",
            "mk3d",
            "mks",
            "webm",
            "weba",
        )
    },
    "mp3": frozenset({"mp3"}),
    "aac": frozenset({"aac"}),
    "ogg": frozenset({"ogg"}),
    "oga": frozenset({"ogg"}),
    "ogv": frozenset({"ogg"}),
    "opus": frozenset({"ogg"}),
    "flac": frozenset({"flac"}),
    "wav": frozenset({"wav"}),
    "ts": _MPEGTS_FAMILY_TOKENS,
    "m2ts": _MPEGTS_FAMILY_TOKENS,
    "mts": _MPEGTS_FAMILY_TOKENS,
    "flv": frozenset({"flv"}),
    "avi": frozenset({"avi"}),
}

_CODEC_ALIASES: dict[str, str] = {
    "avc": "h264",
    "avc1": "h264",
    "avc3": "h264",
    "x264": "h264",
    "h264": "h264",
    "hevc": "hevc",
    "h265": "hevc",
    "hvc1": "hevc",
    "hev1": "hevc",
    "x265": "hevc",
    "av1": "av1",
    "av01": "av1",
    "vp8": "vp8",
    "vp08": "vp8",
    "vp9": "vp9",
    "vp09": "vp9",
    "mpeg4": "mpeg4",
    "mp4v": "mpeg4",
    "xvid": "mpeg4",
    "divx": "mpeg4",
    "mpeg2": "mpeg2video",
    "mpeg2video": "mpeg2video",
    "mjpeg": "mjpeg",
    "theora": "theora",
    "prores": "prores",
    "vc1": "vc1",
    "vc-1": "vc1",
    "wmv3": "wmv3",
    "aac": "aac",
    "aac_latm": "aac",
    "mp4a": "aac",
    "he-aac": "aac",
    "mp3": "mp3",
    "mp3float": "mp3",
    "libmp3lame": "mp3",
    "opus": "opus",
    "libopus": "opus",
    "vorbis": "vorbis",
    "flac": "flac",
    "ac3": "ac3",
    "ac-3": "ac3",
    "eac3": "eac3",
    "ec-3": "eac3",
    "alac": "alac",
    "dts": "dts",
    "truehd": "truehd",
    "wmav2": "wmav2",
    "pcm_s16le": "pcm_s16le",
    "pcm_s24le": "pcm_s24le",
    "pcm_s32le": "pcm_s32le",
    "pcm_f32le": "pcm_f32le",
    "pcm_f64le": "pcm_f64le",
    "pcm_u8": "pcm_u8",
    "pcm_s16be": "pcm_s16be",
    "pcm_s24be": "pcm_s24be",
    "pcm_f32be": "pcm_f32be",
}


@dataclass(frozen=True, slots=True)
class MediaStream:
    """Normalized description of one stream reported by FFprobe.

    Attributes:
        index: Stream index reported by FFprobe.
        codec_type: Lowercase stream type such as ``"video"`` or ``"audio"``.
        codec_name: Short codec name, if reported.
        codec_long_name: Descriptive codec name, if reported.
        width: Video width in pixels, if reported.
        height: Video height in pixels, if reported.
        pix_fmt: Video pixel format, if reported.
        sample_rate: Audio sample rate in Hz, if reported.
        channels: Audio channel count, if reported.
        duration: Stream duration in seconds, if reported positively.
        start_time: First presentation timestamp of the stream in seconds, if
            reported. Negative and zero values are preserved: containers
            legitimately start at a non-zero offset (for example MPEG-TS
            streams begin after an initial decoder delay), and that offset is
            needed to reconcile container duration with stream durations.
        frame_rate: Average frame rate in frames per second for video streams,
            if reported positively. It is used only to derive a frame-aware
            duration tolerance and never to reject media on its own.
        attached_pic: Whether the stream is embedded cover art or artwork
            rather than a playable video stream.
        bit_rate: Stream bitrate in bits per second, if reported positively.
    """

    index: int
    codec_type: str
    codec_name: str | None = None
    codec_long_name: str | None = None
    width: int | None = None
    height: int | None = None
    pix_fmt: str | None = None
    sample_rate: int | None = None
    channels: int | None = None
    duration: float | None = None
    start_time: float | None = None
    frame_rate: float | None = None
    attached_pic: bool = False
    bit_rate: int | None = None

    def __post_init__(self) -> None:
        if isinstance(self.index, bool) or not isinstance(self.index, int) or self.index < 0:
            raise ValueError("MediaStream index must be a non-negative integer")
        if not isinstance(self.codec_type, str) or not self.codec_type.strip():
            raise ValueError("MediaStream codec_type must be a non-empty string")
        normalized_type = self.codec_type.strip().lower()
        if normalized_type != self.codec_type:
            object.__setattr__(self, "codec_type", normalized_type)
        for field_name in ("codec_name", "codec_long_name", "pix_fmt"):
            value = getattr(self, field_name)
            if value is not None and not isinstance(value, str):
                raise TypeError(f"MediaStream {field_name} must be a string or None")
        for field_name in (
            "width",
            "height",
            "sample_rate",
            "channels",
            "bit_rate",
        ):
            value = getattr(self, field_name)
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"MediaStream {field_name} must be an integer or None")
            if value <= 0:
                raise ValueError(f"MediaStream {field_name} must be positive")
        if self.duration is not None:
            if isinstance(self.duration, bool) or not isinstance(self.duration, (int, float)):
                raise TypeError("MediaStream duration must be a number or None")
            try:
                duration = float(self.duration)
            except OverflowError:
                raise ValueError("MediaStream duration must be a positive finite number") from None
            if not math.isfinite(duration) or duration <= 0:
                raise ValueError("MediaStream duration must be a positive finite number")
            if isinstance(self.duration, int):
                object.__setattr__(self, "duration", duration)
        for field_name in ("start_time", "frame_rate"):
            value = getattr(self, field_name)
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise TypeError(f"MediaStream {field_name} must be a number or None")
            try:
                number = float(value)
            except OverflowError:
                raise ValueError(f"MediaStream {field_name} must be a finite number") from None
            if not math.isfinite(number):
                raise ValueError(f"MediaStream {field_name} must be a finite number")
            if field_name == "frame_rate" and number <= 0:
                raise ValueError("MediaStream frame_rate must be a positive finite number")
            object.__setattr__(self, field_name, number)
        if not isinstance(self.attached_pic, bool):
            raise TypeError("MediaStream attached_pic must be a boolean")

    @property
    def is_video(self) -> bool:
        """Whether the stream is a playable video stream."""
        return self.codec_type == "video" and not self.attached_pic

    @property
    def is_audio(self) -> bool:
        """Whether the stream is an audio stream."""
        return self.codec_type == "audio"


@dataclass(frozen=True, slots=True)
class MediaMetadata:
    """Normalized technical metadata for a media file inspected by FFprobe.

    This is the public metadata model returned by :func:`inspect_media`
    (through :class:`MediaInspection`, its backwards-compatible alias) and
    exposed by :class:`ValidatedMedia`. It is deliberately distinct from
    :class:`mediaforge_cli.extraction.MediaMetadata`, which describes extracted
    source metadata from yt-dlp; the two models share some field names but
    are not interchangeable.

    All summary fields are optional so a metadata object can also be
    constructed for expectations or reference comparisons; missing values are
    represented as ``None`` rather than fabricated. Direct construction
    accepts finite non-positive duration values for reference/expectation
    use; ``validate_media`` rejects a non-positive expected duration when
    checking a file.

    Attributes:
        path: Absolute path of the inspected regular file.
        format_name: Raw FFprobe ``format_name`` value.
        format_long_name: Descriptive format name, if reported.
        container: Canonical container label. MP4-compatible demuxers are
            labeled ``"mp4"``, Matroska/WebM demuxers are labeled ``"mkv"``,
            and other formats use their first FFprobe format token.
        duration: Container duration in seconds, if reported positively.
        size_bytes: Actual inspected file size in bytes.
        streams: All normalized streams in FFprobe order.
        width: Width of the primary playable video stream, if reported.
        height: Height of the primary playable video stream, if reported.
        video_codec: Codec name of the primary playable video stream.
        audio_codec: Codec name of the primary audio stream.
        bitrate: Container bitrate in bits per second, if reported.
    """

    path: Path | None = None
    format_name: str | None = None
    format_long_name: str | None = None
    container: str | None = None
    duration: float | None = None
    size_bytes: int | None = None
    streams: tuple[MediaStream, ...] = ()
    width: int | None = None
    height: int | None = None
    video_codec: str | None = None
    audio_codec: str | None = None
    bitrate: int | None = None

    def __post_init__(self) -> None:
        if self.path is not None:
            if not isinstance(self.path, Path):
                raise TypeError("MediaMetadata path must be a pathlib.Path or None")
            if not self.path.is_absolute():
                raise ValueError(f"MediaMetadata path must be absolute: {self.path}")
        for field_name in (
            "format_name",
            "format_long_name",
            "container",
            "video_codec",
            "audio_codec",
        ):
            value = getattr(self, field_name)
            if value is not None and not isinstance(value, str):
                raise TypeError(f"MediaMetadata {field_name} must be a string or None")
        if self.duration is not None:
            if isinstance(self.duration, bool) or not isinstance(self.duration, (int, float)):
                raise TypeError("MediaMetadata duration must be a number or None")
            if isinstance(self.duration, float) and not math.isfinite(self.duration):
                raise ValueError("MediaMetadata duration must be finite")
        for field_name in ("size_bytes", "width", "height", "bitrate"):
            value = getattr(self, field_name)
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"MediaMetadata {field_name} must be an integer or None")
            if value <= 0:
                raise ValueError(f"MediaMetadata {field_name} must be positive")
        if not isinstance(self.streams, tuple):
            raise TypeError("MediaMetadata streams must be a tuple of MediaStream instances")
        for stream in self.streams:
            if not isinstance(stream, MediaStream):
                raise TypeError("MediaMetadata streams must contain MediaStream instances")

        video = self.primary_video_stream
        if video is not None:
            if self.width is None and video.width is not None:
                object.__setattr__(self, "width", video.width)
            if self.height is None and video.height is not None:
                object.__setattr__(self, "height", video.height)
            if self.video_codec is None and video.codec_name is not None:
                object.__setattr__(self, "video_codec", video.codec_name)
            if video.width is not None and self.width is not None and self.width != video.width:
                raise ValueError("MediaMetadata width does not match the primary video stream")
            if video.height is not None and self.height is not None and self.height != video.height:
                raise ValueError("MediaMetadata height does not match the primary video stream")
            if (
                video.codec_name is not None
                and self.video_codec is not None
                and self.video_codec.strip().lower() != _canonical_codec(video.codec_name)
                and _canonical_codec(self.video_codec) != _canonical_codec(video.codec_name)
            ):
                raise ValueError(
                    "MediaMetadata video_codec does not match the primary video stream"
                )
        audio = self.primary_audio_stream
        if audio is not None:
            if audio.codec_name is not None and self.audio_codec is None:
                object.__setattr__(self, "audio_codec", audio.codec_name)
            if (
                audio.codec_name is not None
                and self.audio_codec is not None
                and _canonical_codec(self.audio_codec) != _canonical_codec(audio.codec_name)
            ):
                raise ValueError(
                    "MediaMetadata audio_codec does not match the primary audio stream"
                )

    @property
    def format_names(self) -> tuple[str, ...]:
        """Lowercase comma-separated FFprobe format names."""
        return _format_tokens(self.format_name or "")

    @property
    def video_streams(self) -> tuple[MediaStream, ...]:
        """Playable video streams, excluding attached cover artwork."""
        return tuple(stream for stream in self.streams if stream.is_video)

    @property
    def audio_streams(self) -> tuple[MediaStream, ...]:
        """Audio streams reported by FFprobe."""
        return tuple(stream for stream in self.streams if stream.is_audio)

    @property
    def primary_video_stream(self) -> MediaStream | None:
        """First playable video stream, or ``None`` when absent."""
        streams = self.video_streams
        return streams[0] if streams else None

    @property
    def primary_audio_stream(self) -> MediaStream | None:
        """First audio stream, or ``None`` when absent."""
        streams = self.audio_streams
        return streams[0] if streams else None

    @property
    def has_video(self) -> bool:
        """Whether at least one playable video stream is present."""
        return bool(self.video_streams)

    @property
    def has_audio(self) -> bool:
        """Whether at least one audio stream is present."""
        return bool(self.audio_streams)

    @property
    def resolution(self) -> tuple[int, int] | None:
        """``(width, height)`` of the primary video stream, if both known."""
        if self.width is not None and self.height is not None:
            return (self.width, self.height)
        return None

    @property
    def bit_rate(self) -> int | None:
        """Alias for :attr:`bitrate` in bits per second."""
        return self.bitrate


# ``MediaInspection`` is the original public name of the normalized inspection
# model. Keeping it as an alias preserves existing imports and isinstance
# checks while ``MediaMetadata`` is the documented metadata interface.
MediaInspection = MediaMetadata


class _HasDuration(Protocol):
    """Structural contract for metadata providing an expected duration."""

    @property
    def duration(self) -> object: ...


class _HasWidth(Protocol):
    """Structural contract for metadata providing an expected width."""

    @property
    def width(self) -> object: ...


class _HasHeight(Protocol):
    """Structural contract for metadata providing an expected height."""

    @property
    def height(self) -> object: ...


ExpectedMediaMetadata: TypeAlias = MediaMetadata | _HasDuration | _HasWidth | _HasHeight
"""Accepted reference metadata for :func:`validate_media`.

Validation metadata, extracted source metadata from
:mod:`mediaforge_cli.extraction`, and compatible objects exposing duration,
width, and/or height attributes are accepted. Codec expectations are used
when the supplied object also exposes ``video_codec`` or ``audio_codec``.
"""


class MetadataSource(str, Enum):
    """Where an extractor-derived technical expectation came from.

    Attributes:
        FORMAT: Metadata reported for the selected format by the extractor or
            an HLS manifest.
        WEBPAGE: Whole-item/page metadata reported by the extractor.
        CALLER: Metadata supplied by a caller as a diagnostic expectation.
        UNKNOWN: Compatible metadata object with unknown provenance.
    """

    FORMAT = "format"
    WEBPAGE = "webpage"
    CALLER = "caller"
    UNKNOWN = "unknown"


class MetadataOutcome(str, Enum):
    """Classification of an extractor-derived metadata comparison.

    Attributes:
        MATCH: FFprobe's actual metadata agrees with the expectation after
            normalization.
        DIFFERENT: Both values were reliably comparable and differ. This is a
            diagnostic by default and is not independent proof of corruption.
        UNVERIFIABLE: The expectation could not be reliably compared with
            FFprobe output (missing dimensions or codec evidence, or an
            unrecognized codec name). Diagnostic by default; never an
            invented integrity failure.
    """

    MATCH = "match"
    DIFFERENT = "different"
    UNVERIFIABLE = "unverifiable"


@dataclass(frozen=True, slots=True)
class MetadataExpectations:
    """Extractor-derived technical expectations for diagnostic comparison.

    These expectations are compared with actual FFprobe output and reported
    as diagnostics. They never fail validation on their own; explicit
    ``validate_media`` arguments and source-measured remux checks remain
    exact and fatal on mismatch.

    Codec strings and stream-presence observations are tracked separately.
    A supplied codec string such as ``"avc1"`` or ``"h264"`` implies that
    the extractor reported a stream as present, while ``"none"`` implies
    that it reported the stream as absent. Missing codec metadata records no
    presence observation at all; ``"unknown"`` and unrecognized codec names
    record an uncertain observation that is reported as unverifiable rather
    than as proof that a stream exists.

    Attributes:
        width: Expected primary video width in pixels, if reported.
        height: Expected primary video height in pixels, if reported.
        video_codec: Expected video codec string, if reported.
        audio_codec: Expected audio codec string, if reported.
        source: Provenance of these expectations.
        video_present: Extractor-derived expected video-stream presence, or
            ``None`` when the observation is uncertain or unreported.
        audio_present: Extractor-derived expected audio-stream presence, or
            ``None`` when the observation is uncertain or unreported.
        video_presence_observed: Whether extractor metadata supplied a video
            presence observation, including an uncertain one.
        audio_presence_observed: Whether extractor metadata supplied an audio
            presence observation, including an uncertain one.
    """

    width: int | None = None
    height: int | None = None
    video_codec: str | None = None
    audio_codec: str | None = None
    source: MetadataSource = MetadataSource.FORMAT
    video_present: bool | None = None
    audio_present: bool | None = None
    video_presence_observed: bool = False
    audio_presence_observed: bool = False

    def __post_init__(self) -> None:
        for name in ("width", "height"):
            value = getattr(self, name)
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"metadata expectation {name} must be a positive integer or None")
            if value <= 0:
                raise ValueError(f"metadata expectation {name} must be a positive integer or None")
        for name in ("video_codec", "audio_codec"):
            value = getattr(self, name)
            if value is None:
                continue
            if not isinstance(value, str):
                raise TypeError(f"metadata expectation {name} must be a string or None")
            cleaned = value.strip()
            if not cleaned:
                raise ValueError(f"metadata expectation {name} must be a non-empty string")
            object.__setattr__(self, name, cleaned)
        for name in ("video_present", "audio_present"):
            value = getattr(self, name)
            if value is not None and not isinstance(value, bool):
                raise TypeError(f"metadata expectation {name} must be a boolean or None")
        for name in ("video_presence_observed", "audio_presence_observed"):
            if not isinstance(getattr(self, name), bool):
                raise TypeError(f"metadata expectation {name} must be a boolean")
        object.__setattr__(self, "source", MetadataSource(self.source))
        for stream in ("video", "audio"):
            observed_name = f"{stream}_presence_observed"
            present_name = f"{stream}_present"
            if getattr(self, observed_name):
                continue
            present = getattr(self, present_name)
            if present is not None:
                object.__setattr__(self, observed_name, True)
                continue
            codec = getattr(self, f"{stream}_codec")
            if codec is None:
                continue
            object.__setattr__(self, observed_name, True)
            object.__setattr__(self, present_name, _extractor_stream_presence(codec))

    @property
    def has_resolution(self) -> bool:
        """Whether an expected width or height was supplied."""
        return self.width is not None or self.height is not None

    @property
    def has_codecs(self) -> bool:
        """Whether an expected video or audio codec was supplied."""
        return self.video_codec is not None or self.audio_codec is not None


@dataclass(frozen=True, slots=True)
class ResolutionCheck:
    """Diagnostic comparison of extractor dimensions with FFprobe output.

    Attributes:
        expected_width: Expected width in pixels, if known.
        expected_height: Expected height in pixels, if known.
        actual_width: Width reported by FFprobe, if available.
        actual_height: Height reported by FFprobe, if available.
        source: Provenance of the expected dimensions.
        outcome: Classification of the comparison. ``DIFFERENT`` and
            ``UNVERIFIABLE`` are diagnostics, not integrity failures.
    """

    expected_width: int | None
    expected_height: int | None
    actual_width: int | None
    actual_height: int | None
    source: MetadataSource
    outcome: MetadataOutcome

    def __post_init__(self) -> None:
        if self.expected_width is None and self.expected_height is None:
            raise ValueError("resolution check requires an expected width or height")
        for name in ("expected_width", "expected_height", "actual_width", "actual_height"):
            value = getattr(self, name)
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"resolution check {name} must be a positive integer or None")
            if value <= 0:
                raise ValueError(f"resolution check {name} must be a positive integer or None")
        object.__setattr__(self, "source", MetadataSource(self.source))
        object.__setattr__(self, "outcome", MetadataOutcome(self.outcome))

    @property
    def differs(self) -> bool:
        """Whether actual dimensions were available and differed."""
        return self.outcome is MetadataOutcome.DIFFERENT

    @property
    def unverifiable(self) -> bool:
        """Whether actual dimensions were unavailable for comparison."""
        return self.outcome is MetadataOutcome.UNVERIFIABLE


@dataclass(frozen=True, slots=True)
class CodecCheck:
    """Diagnostic comparison of an extractor codec name with FFprobe output.

    Attributes:
        stream: ``"video"`` or ``"audio"``.
        expected: Codec string supplied by extractor metadata.
        actual: Codec name reported by FFprobe, if available.
        source: Provenance of the expected codec string.
        outcome: Classification after equivalent codec names are normalized.
            ``DIFFERENT`` and ``UNVERIFIABLE`` are diagnostics, not
            integrity failures.
    """

    stream: str
    expected: str
    actual: str | None
    source: MetadataSource
    outcome: MetadataOutcome

    def __post_init__(self) -> None:
        if self.stream not in ("video", "audio"):
            raise ValueError("codec check stream must be 'video' or 'audio'")
        if not isinstance(self.expected, str):
            raise TypeError("codec check expected must be a string")
        expected = self.expected.strip()
        if not expected:
            raise ValueError("codec check expected must be a non-empty string")
        object.__setattr__(self, "expected", expected)
        if self.actual is not None:
            if not isinstance(self.actual, str):
                raise TypeError("codec check actual must be a string or None")
            actual = self.actual.strip()
            if not actual:
                raise ValueError("codec check actual must be a non-empty string or None")
            object.__setattr__(self, "actual", actual)
        object.__setattr__(self, "source", MetadataSource(self.source))
        object.__setattr__(self, "outcome", MetadataOutcome(self.outcome))

    @property
    def differs(self) -> bool:
        """Whether reliable codec evidence differed."""
        return self.outcome is MetadataOutcome.DIFFERENT

    @property
    def unverifiable(self) -> bool:
        """Whether codec evidence could not be reliably compared."""
        return self.outcome is MetadataOutcome.UNVERIFIABLE


@dataclass(frozen=True, slots=True)
class StreamPresenceCheck:
    """Diagnostic comparison of extractor-derived stream presence.

    Attributes:
        stream: ``"video"`` or ``"audio"``.
        expected_present: Extractor-derived expected presence: ``True`` for a
            reported stream, ``False`` for codec metadata ``"none"``, or
            ``None`` when the extractor codec metadata was uncertain.
        actual_present: Presence reported by FFprobe for the final output.
        source: Provenance of the extractor expectation.
        outcome: Classification of the comparison. ``DIFFERENT`` and
            ``UNVERIFIABLE`` are diagnostics, not integrity failures.
    """

    stream: str
    expected_present: bool | None
    actual_present: bool
    source: MetadataSource
    outcome: MetadataOutcome

    def __post_init__(self) -> None:
        if self.stream not in ("video", "audio"):
            raise ValueError("stream presence check stream must be 'video' or 'audio'")
        if self.expected_present is not None and not isinstance(self.expected_present, bool):
            raise TypeError("stream presence check expected_present must be a boolean or None")
        if not isinstance(self.actual_present, bool):
            raise TypeError("stream presence check actual_present must be a boolean")
        object.__setattr__(self, "source", MetadataSource(self.source))
        object.__setattr__(self, "outcome", MetadataOutcome(self.outcome))

    @property
    def differs(self) -> bool:
        """Whether reliable presence evidence differed."""
        return self.outcome is MetadataOutcome.DIFFERENT

    @property
    def unverifiable(self) -> bool:
        """Whether extractor presence evidence could not be compared."""
        return self.outcome is MetadataOutcome.UNVERIFIABLE


@dataclass(frozen=True, slots=True)
class ContainerCheck:
    """Diagnostic comparison of extractor container metadata with FFprobe.

    The extractor format extension is metadata, not proof of the downloaded
    container. For ordinary downloads, a disagreement is reported here and
    does not reject valid media. An explicit
    :func:`validate_media` ``expected_container`` argument remains a fatal
    structural requirement separate from this diagnostic.

    Attributes:
        expected: Container label supplied by extractor format metadata.
        actual: Container detected from the downloaded artifact by FFprobe,
            or ``None`` when detection was unavailable.
        source: Provenance of the expected container metadata.
        outcome: Classification of the comparison. ``DIFFERENT`` and
            ``UNVERIFIABLE`` are diagnostics, not integrity failures.
    """

    expected: str
    actual: str | None
    source: MetadataSource
    outcome: MetadataOutcome

    def __post_init__(self) -> None:
        if not isinstance(self.expected, str):
            raise TypeError("container check expected must be a string")
        expected = self.expected.strip().lower().lstrip(".")
        if not expected:
            raise ValueError("container check expected must be a non-empty string")
        object.__setattr__(self, "expected", expected)
        if self.actual is not None:
            if not isinstance(self.actual, str):
                raise TypeError("container check actual must be a string or None")
            actual = self.actual.strip().lower().lstrip(".")
            if not actual:
                raise ValueError("container check actual must be a non-empty string or None")
            object.__setattr__(self, "actual", actual)
        object.__setattr__(self, "source", MetadataSource(self.source))
        object.__setattr__(self, "outcome", MetadataOutcome(self.outcome))

    @property
    def differs(self) -> bool:
        """Whether reliable container evidence differed."""
        return self.outcome is MetadataOutcome.DIFFERENT

    @property
    def unverifiable(self) -> bool:
        """Whether actual container detection was unavailable or uncertain."""
        return self.outcome is MetadataOutcome.UNVERIFIABLE


@dataclass(frozen=True, slots=True)
class ValidatedMedia:
    """Result of successfully validating a media output file.

    Attributes:
        inspection: Normalized technical metadata reported by FFprobe.
        duration_check: Comparison against an external duration reference, if
            one was supplied.
        stream_check: Diagnostic comparison of the file's video and audio
            durations, if both durations were reported. A
            :attr:`StreamDurationOutcome.DIFFERENT` outcome is recorded even
            when it was accepted; it is raised as an error only when strict
            stream-duration validation was requested.
        container_timeline_check: Diagnostic comparison of the container
            duration with the playable stream timeline span, when both were
            reported. A discrepancy is recorded and accepted by default; it
            is not treated as independent proof of corruption.
        resolution_check: Diagnostic comparison of extractor-derived expected
            dimensions with actual FFprobe dimensions, when such an
            expectation was supplied. Differences or unavailable evidence
            are recorded and accepted by default.
        codec_checks: Diagnostic comparisons of extractor-derived expected
            codec names with actual FFprobe codec names, in video/audio
            order. Equivalent names are normalized; differences or
            unavailable evidence are recorded and accepted by default.
        stream_presence_checks: Diagnostic comparisons of extractor-derived
            expected video/audio stream presence with actual FFprobe stream
            presence, in video/audio order. Differences or uncertain
            extractor codec evidence are recorded and accepted by default.
    """

    inspection: MediaInspection
    duration_check: DurationCheck | None = None
    stream_check: StreamDurationCheck | None = None
    container_timeline_check: ContainerTimelineCheck | None = None
    resolution_check: ResolutionCheck | None = None
    codec_checks: tuple[CodecCheck, ...] = ()
    stream_presence_checks: tuple[StreamPresenceCheck, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.inspection, MediaMetadata):
            raise TypeError("ValidatedMedia inspection must be a MediaMetadata instance")
        if self.inspection.path is None:
            raise ValueError("ValidatedMedia inspection must include a path")
        if self.inspection.size_bytes is None:
            raise ValueError("ValidatedMedia inspection must include size_bytes")
        if self.duration_check is not None and not isinstance(self.duration_check, DurationCheck):
            raise TypeError("ValidatedMedia duration_check must be a DurationCheck or None")
        if self.stream_check is not None and not isinstance(self.stream_check, StreamDurationCheck):
            raise TypeError("ValidatedMedia stream_check must be a StreamDurationCheck or None")
        if self.container_timeline_check is not None and not isinstance(
            self.container_timeline_check, ContainerTimelineCheck
        ):
            raise TypeError(
                "ValidatedMedia container_timeline_check must be a ContainerTimelineCheck or None"
            )
        if self.resolution_check is not None and not isinstance(
            self.resolution_check, ResolutionCheck
        ):
            raise TypeError("ValidatedMedia resolution_check must be a ResolutionCheck or None")
        if not isinstance(self.codec_checks, tuple):
            raise TypeError("ValidatedMedia codec_checks must be a tuple")
        for check in self.codec_checks:
            if not isinstance(check, CodecCheck):
                raise TypeError("ValidatedMedia codec_checks must contain CodecCheck instances")
        if not isinstance(self.stream_presence_checks, tuple):
            raise TypeError("ValidatedMedia stream_presence_checks must be a tuple")
        for check in self.stream_presence_checks:
            if not isinstance(check, StreamPresenceCheck):
                raise TypeError(
                    "ValidatedMedia stream_presence_checks must contain "
                    "StreamPresenceCheck instances"
                )

    @property
    def metadata(self) -> MediaMetadata:
        """Normalized technical metadata of the validated file."""
        return self.inspection

    @property
    def path(self) -> Path:
        """Absolute path of the validated file."""
        return self.inspection.path  # type: ignore[return-value]

    @property
    def format_name(self) -> str:
        """Raw FFprobe format name of the validated file."""
        return self.inspection.format_name  # type: ignore[return-value]

    @property
    def format_long_name(self) -> str | None:
        """Descriptive FFprobe format name, if reported."""
        return self.inspection.format_long_name

    @property
    def container(self) -> str:
        """Canonical container label detected by FFprobe."""
        return self.inspection.container  # type: ignore[return-value]

    @property
    def duration(self) -> float | None:
        """Container duration in seconds, if reported positively."""
        return self.inspection.duration

    @property
    def size_bytes(self) -> int:
        """Actual validated file size in bytes."""
        return self.inspection.size_bytes  # type: ignore[return-value]

    @property
    def streams(self) -> tuple[MediaStream, ...]:
        """All streams reported for the validated file."""
        return self.inspection.streams

    @property
    def video_streams(self) -> tuple[MediaStream, ...]:
        """Playable video streams in the validated file."""
        return self.inspection.video_streams

    @property
    def audio_streams(self) -> tuple[MediaStream, ...]:
        """Audio streams in the validated file."""
        return self.inspection.audio_streams

    @property
    def primary_video_stream(self) -> MediaStream | None:
        """First playable video stream, if present."""
        return self.inspection.primary_video_stream

    @property
    def primary_audio_stream(self) -> MediaStream | None:
        """First audio stream, if present."""
        return self.inspection.primary_audio_stream

    @property
    def has_video(self) -> bool:
        """Whether the validated file contains playable video."""
        return self.inspection.has_video

    @property
    def has_audio(self) -> bool:
        """Whether the validated file contains audio."""
        return self.inspection.has_audio

    @property
    def width(self) -> int | None:
        """Width of the primary playable video stream, if known."""
        return self.inspection.width

    @property
    def height(self) -> int | None:
        """Height of the primary playable video stream, if known."""
        return self.inspection.height

    @property
    def video_codec(self) -> str | None:
        """Codec name of the primary playable video stream, if reported."""
        return self.inspection.video_codec

    @property
    def audio_codec(self) -> str | None:
        """Codec name of the primary audio stream, if reported."""
        return self.inspection.audio_codec

    @property
    def resolution(self) -> tuple[int, int] | None:
        """``(width, height)`` of the primary video stream, if known."""
        return self.inspection.resolution

    @property
    def bitrate(self) -> int | None:
        """Container bitrate in bits per second, if reported."""
        return self.inspection.bitrate

    @property
    def bit_rate(self) -> int | None:
        """Alias for :attr:`bitrate` in bits per second."""
        return self.inspection.bitrate


def find_ffprobe(
    executable: str | os.PathLike[str] | None = None,
) -> Path:
    """Locate a usable FFprobe executable.

    Args:
        executable: Optional executable name or path. When omitted,
            ``"ffprobe"`` is searched on ``PATH``.

    Returns:
        Absolute path to the located executable.

    Raises:
        TypeError: If ``executable`` is not a string or path-like object.
        FFmpegNotFoundError: If the executable cannot be found.
    """
    if executable is None:
        requested = "ffprobe"
    elif isinstance(executable, (str, os.PathLike)):
        requested = os.fspath(executable)
    else:
        raise TypeError("ffprobe executable must be a string, path-like object, or None")

    if not requested.strip():
        raise FFmpegNotFoundError(
            "FFprobe executable not found: an empty executable name was supplied"
        )

    located = shutil.which(requested)
    if located is None:
        raise FFmpegNotFoundError(
            f"FFprobe executable not found: {requested!r}. Install FFmpeg "
            "(including FFprobe) and ensure it is available on PATH, or "
            "supply an explicit executable path."
        )

    path = Path(located)
    if not path.is_file():
        raise FFmpegNotFoundError(f"FFprobe executable not found: {located!r} is not a file")
    return path.resolve()


def _validate_expected_container(expected_container: object) -> str | None:
    if expected_container is None:
        return None
    if not isinstance(expected_container, str):
        raise TypeError("expected_container must be a string or None")
    normalized = expected_container.strip().lower().lstrip(".")
    if not normalized:
        raise ValueError("expected_container must be a non-empty string")
    return normalized


def _validate_expectation(value: object, name: str) -> bool | None:
    if value is None or isinstance(value, bool):
        return value
    raise TypeError(f"{name} must be a boolean or None")


def _validate_expected_duration(value: object) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError("expected_duration must be a positive number or None")
    try:
        number = float(value)
    except OverflowError as exc:
        raise ValueError("expected_duration must be a positive finite number or None") from exc
    if not math.isfinite(number) or number <= 0:
        raise ValueError("expected_duration must be a positive finite number or None")
    return number


def _validate_duration_reference(
    value: object,
    *,
    expected_duration: float | None,
) -> DurationReference | None:
    """Validate an optional provenance-aware duration reference."""
    if value is None:
        return None
    if not isinstance(value, DurationReference):
        raise TypeError("duration_reference must be a DurationReference instance or None")
    if expected_duration is not None:
        raise ValueError("expected_duration conflicts with duration_reference")
    return value


def _validate_duration_tolerance(value: object, name: str = "duration_tolerance") -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a non-negative number")
    try:
        number = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} must be a non-negative finite number") from exc
    if not math.isfinite(number) or number < 0:
        raise ValueError(f"{name} must be a non-negative finite number")
    return number


def _validate_expected_dimension(value: object, name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a positive integer or None")
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise ValueError(f"{name} must be a positive integer or None")
    number = int(value)
    if number <= 0:
        raise ValueError(f"{name} must be a positive integer or None")
    return number


def _validate_expected_resolution(
    value: object,
) -> tuple[int, int] | None:
    if value is None:
        return None
    if isinstance(value, (str, bytes)) or not isinstance(value, (tuple, list)):
        raise TypeError("expected_resolution must be a (width, height) pair or None")
    if len(value) != 2:
        raise ValueError("expected_resolution must contain exactly width and height")
    width = _validate_expected_dimension(value[0], "expected_resolution width")
    height = _validate_expected_dimension(value[1], "expected_resolution height")
    if width is None or height is None:
        raise ValueError("expected_resolution must contain positive integer dimensions")
    return width, height


def _validate_bitrate_bound(value: object, name: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a positive number or None")
    try:
        number = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} must be a positive finite number or None") from exc
    if not math.isfinite(number) or number <= 0:
        raise ValueError(f"{name} must be a positive finite number or None")
    return number


def _validate_expected_codec(value: object, name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a string or None")
    cleaned = value.strip().lower()
    if not cleaned:
        raise ValueError(f"{name} must be a non-empty string")
    return cleaned


def _validate_expected_metadata(value: object) -> object | None:
    if value is None:
        return None
    if isinstance(value, MediaMetadata):
        return value
    if isinstance(value, (str, bytes, bytearray, int, float, bool)):
        raise TypeError("expected_metadata must be a MediaMetadata object or None")
    if any(hasattr(value, attribute) for attribute in ("duration", "width", "height")):
        return value
    raise TypeError("expected_metadata must be a MediaMetadata object or None")


def _is_extracted_source_metadata(value: object) -> bool:
    """Whether a value is extracted webpage metadata rather than measured metadata."""
    if value is None:
        return False
    try:
        from mediaforge_cli.extraction import MediaMetadata as ExtractionMediaMetadata
    except Exception:
        return False
    return isinstance(value, ExtractionMediaMetadata)


def _metadata_duration_reference(
    metadata: object | None,
    duration: float,
) -> DurationReference:
    """Classify a duration supplied through ``expected_metadata``.

    Validation metadata is measured technical metadata and keeps its exact
    caller contract. Extracted source metadata comes from the website and is
    approximate. Any other compatible object has unknown provenance, so it is
    treated as approximate rather than silently claiming exactness; callers
    that know their value is exact can pass ``duration_reference`` explicitly.
    """
    if isinstance(metadata, MediaMetadata):
        return DurationReference(
            duration,
            source=DurationSource.CALLER,
            exactness=DurationExactness.EXACT,
        )
    if _is_extracted_source_metadata(metadata):
        return DurationReference(
            duration,
            source=DurationSource.WEBPAGE,
            exactness=DurationExactness.APPROXIMATE,
        )
    return DurationReference(
        duration,
        source=DurationSource.CALLER,
        exactness=DurationExactness.APPROXIMATE,
    )


def _metadata_value(metadata: object | None, attribute: str) -> object | None:
    if metadata is None:
        return None
    return getattr(metadata, attribute, None)


def _optional_expectation_dimension(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def _optional_expectation_codec(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    # Preserve the literal "none": codec identity checks skip it, while the
    # MetadataExpectations model uses it as an explicit absence observation.
    return cleaned


def _build_metadata_expectations(
    *,
    width: int | None,
    height: int | None,
    video_codec: str | None,
    audio_codec: str | None,
    source: MetadataSource,
    video_present: bool | None = None,
    audio_present: bool | None = None,
    video_presence_observed: bool = False,
    audio_presence_observed: bool = False,
) -> MetadataExpectations | None:
    if (
        width is None
        and height is None
        and video_codec is None
        and audio_codec is None
        and not video_presence_observed
        and not audio_presence_observed
    ):
        return None
    return MetadataExpectations(
        width=width,
        height=height,
        video_codec=video_codec,
        audio_codec=audio_codec,
        source=source,
        video_present=video_present,
        audio_present=audio_present,
        video_presence_observed=video_presence_observed,
        audio_presence_observed=audio_presence_observed,
    )


def _presence_expectation(
    fmt: object | None,
    stream: str,
) -> tuple[bool | None, bool]:
    if fmt is None:
        return None, False
    presence = getattr(fmt, f"{stream}_presence", None)
    if isinstance(presence, StreamPresence) and presence is not StreamPresence.UNKNOWN:
        return presence is StreamPresence.PRESENT, True
    return None, False


def _format_metadata_expectations(fmt: object | None) -> MetadataExpectations | None:
    """Build diagnostic expectations from selected format metadata.

    Format width, height, codec names, and provenance-aware stream-presence
    observations are extractor/HLS metadata, not measured properties of the
    output. They are compared diagnostically and never fail validation by
    themselves. Explicit stream-presence, dimension, codec, and container
    checks remain structural and separate. Normalized HLS audio renditions
    therefore contribute reliable audio presence even when ``acodec`` is
    missing.
    """
    if fmt is None:
        return None
    video_present, video_presence_observed = _presence_expectation(fmt, "video")
    audio_present, audio_presence_observed = _presence_expectation(fmt, "audio")
    return _build_metadata_expectations(
        width=_optional_expectation_dimension(getattr(fmt, "width", None)),
        height=_optional_expectation_dimension(getattr(fmt, "height", None)),
        video_codec=_optional_expectation_codec(getattr(fmt, "vcodec", None)),
        audio_codec=_optional_expectation_codec(getattr(fmt, "acodec", None)),
        source=MetadataSource.FORMAT,
        video_present=video_present,
        audio_present=audio_present,
        video_presence_observed=video_presence_observed,
        audio_presence_observed=audio_presence_observed,
    )


def _merge_metadata_expectations(
    video: object | None,
    audio: object | None,
) -> MetadataExpectations | None:
    """Build diagnostic expectations for separate video/audio formats."""
    if video is None and audio is None:
        return None
    video_present, video_presence_observed = _presence_expectation(video, "video")
    audio_present, audio_presence_observed = _presence_expectation(audio, "audio")
    return _build_metadata_expectations(
        width=(
            _optional_expectation_dimension(getattr(video, "width", None))
            if video is not None
            else None
        ),
        height=(
            _optional_expectation_dimension(getattr(video, "height", None))
            if video is not None
            else None
        ),
        video_codec=(
            _optional_expectation_codec(getattr(video, "vcodec", None))
            if video is not None
            else None
        ),
        audio_codec=(
            _optional_expectation_codec(getattr(audio, "acodec", None))
            if audio is not None
            else None
        ),
        source=MetadataSource.FORMAT,
        video_present=video_present,
        audio_present=audio_present,
        video_presence_observed=video_presence_observed,
        audio_presence_observed=audio_presence_observed,
    )


def _metadata_expectations_from_metadata(
    metadata: object | None,
) -> MetadataExpectations | None:
    """Convert non-validation ``expected_metadata`` into diagnostics.

    Validation :class:`MediaMetadata` keeps its exact measured-metadata
    contract. Extracted source metadata is webpage-derived and any other
    compatible object has unknown provenance, so their dimensions and codec
    fields are diagnostic expectations rather than fatal integrity checks.
    """
    if metadata is None or isinstance(metadata, MediaMetadata):
        return None
    width = _validate_expected_dimension(_metadata_value(metadata, "width"), "expected_width")
    height = _validate_expected_dimension(_metadata_value(metadata, "height"), "expected_height")
    video_codec = _optional_expectation_codec(
        _validate_expected_codec(
            _metadata_value(metadata, "video_codec"),
            "expected_video_codec",
        )
    )
    audio_codec = _optional_expectation_codec(
        _validate_expected_codec(
            _metadata_value(metadata, "audio_codec"),
            "expected_audio_codec",
        )
    )
    source = (
        MetadataSource.WEBPAGE
        if _is_extracted_source_metadata(metadata)
        else MetadataSource.UNKNOWN
    )
    return _build_metadata_expectations(
        width=width,
        height=height,
        video_codec=video_codec,
        audio_codec=audio_codec,
        source=source,
    )


def _validate_metadata_expectations(value: object) -> MetadataExpectations | None:
    if value is None:
        return None
    if not isinstance(value, MetadataExpectations):
        raise TypeError("metadata_expectations must be a MetadataExpectations instance or None")
    return value


def _filter_metadata_expectations(
    expectations: MetadataExpectations | None,
    *,
    skip_width: bool,
    skip_height: bool,
    skip_video_codec: bool,
    skip_audio_codec: bool,
) -> MetadataExpectations | None:
    """Drop diagnostic fields already covered by exact expectations."""
    if expectations is None:
        return None
    return _build_metadata_expectations(
        width=None if skip_width else expectations.width,
        height=None if skip_height else expectations.height,
        video_codec=None if skip_video_codec else expectations.video_codec,
        audio_codec=None if skip_audio_codec else expectations.audio_codec,
        source=expectations.source,
        video_present=expectations.video_present,
        audio_present=expectations.audio_present,
        video_presence_observed=expectations.video_presence_observed,
        audio_presence_observed=expectations.audio_presence_observed,
    )


def _filesystem_error(exc: OSError, context: str) -> MediaForgeError:
    redact_exception_chain_in_place(exc)
    detail = " ".join(_clean_diagnostic(str(exc)).split()) or type(exc).__name__
    message = f"{context}: {detail}"
    kind = _os_error_kind(exc)
    if kind is DiskSpaceError:
        return DiskSpaceError(message)
    if kind is PermissionDeniedError:
        return PermissionDeniedError(message)
    return OutputValidationError(message)


def _inspect_output_path(path: object) -> tuple[Path, int]:
    if not isinstance(path, (str, os.PathLike)):
        raise TypeError("path must be a string or path-like object")
    candidate = Path(path).expanduser()
    try:
        if candidate.is_symlink():
            raise OutputValidationError(
                f"Output media path must not be a symbolic link: {candidate}"
            )
        exists = candidate.exists()
    except OSError as exc:
        raise _filesystem_error(exc, f"Unable to inspect output media path {candidate}") from exc
    if not exists:
        raise MediaNotFoundError(f"Output media file does not exist: {candidate}")
    try:
        is_file = candidate.is_file()
    except OSError as exc:
        raise _filesystem_error(exc, f"Unable to inspect output media path {candidate}") from exc
    if not is_file:
        raise MediaNotFoundError(f"Output media path is not a regular file: {candidate}")
    if not os.access(candidate, os.R_OK):
        raise PermissionDeniedError(f"Output media file is not readable: {candidate}")
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        if isinstance(exc, OSError):
            raise _filesystem_error(
                exc, f"Unable to resolve output media path {candidate}"
            ) from exc
        redact_exception_chain_in_place(exc)
        raise OutputValidationError(
            f"Unable to resolve output media path {candidate}: {exc}"
        ) from exc
    try:
        size = resolved.stat().st_size
    except OSError as exc:
        raise _filesystem_error(exc, f"Unable to inspect output media file {resolved}") from exc
    if size <= 0:
        raise InvalidMediaFormatError(f"Output media file is empty: {resolved}")
    return resolved, size


def _classify_probe_failure(
    diagnostic: str,
    error: FFmpegExecutionError,
) -> None:
    cleaned = strip_ansi(diagnostic)
    analysis = " ".join(cleaned.lower().split())
    detail = _clean_diagnostic(diagnostic)
    if any(pattern in analysis for pattern in _DISK_PATTERNS):
        message = "FFprobe could not inspect media because disk space is insufficient"
        if detail:
            message = f"{message}: {detail}"
        raise DiskSpaceError(message) from error
    if any(pattern in analysis for pattern in _PERMISSION_PATTERNS):
        message = "FFprobe could not inspect media because of a permission error"
        if detail:
            message = f"{message}: {detail}"
        raise PermissionDeniedError(message) from error
    if any(pattern in analysis for pattern in _INVALID_MEDIA_PATTERNS):
        raise InvalidMediaFormatError(
            str(error),
            command=error.command,
            returncode=error.returncode,
            stderr=error.stderr,
        ) from error
    raise error


def _run_ffprobe(
    executable: Path,
    path: Path,
    timeout: float | None,
) -> str:
    command = [
        str(executable),
        "-v",
        "error",
        "-protocol_whitelist",
        LOCAL_MEDIA_PROTOCOL_WHITELIST,
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        "-show_error",
        str(path),
    ]
    try:
        completed = run_bounded_subprocess(
            command,
            timeout=timeout,
            stdout_limit=PROBE_STDOUT_LIMIT,
            stderr_limit=DEFAULT_DIAGNOSTIC_LIMIT,
        )
    except subprocess.TimeoutExpired as exc:
        redact_exception_chain_in_place(exc)
        stderr = _coerce_text(getattr(exc, "stderr", None))
        stdout = _coerce_text(getattr(exc, "stdout", None))
        diagnostic = _clean_diagnostic(stderr or stdout)
        if timeout is None:
            message = "FFprobe timed out"
        else:
            message = f"FFprobe timed out after {timeout:g} seconds"
        if diagnostic:
            message = f"{message}: {diagnostic}"
        raise FFmpegExecutionError(
            message,
            command=command,
            returncode=None,
            stderr=stderr or None,
        ) from exc
    except FileNotFoundError as exc:
        redact_exception_chain_in_place(exc)
        raise FFmpegNotFoundError(f"FFprobe executable could not be started: {executable}") from exc
    except PermissionError as exc:
        redact_exception_chain_in_place(exc)
        raise PermissionDeniedError(f"Unable to execute FFprobe executable: {executable}") from exc
    except OSError as exc:
        mapped = _filesystem_error(exc, f"Unable to execute FFprobe executable {executable}")
        if isinstance(mapped, (DiskSpaceError, PermissionDeniedError)):
            raise mapped from exc
        raise FFmpegExecutionError(str(mapped), command=command) from exc

    stderr = _coerce_text(getattr(completed, "stderr", None))
    stdout = _coerce_text(getattr(completed, "stdout", None))
    returncode = getattr(completed, "returncode", None)
    if returncode != 0:
        diagnostic_source = stderr or stdout
        diagnostic = _clean_diagnostic(diagnostic_source)
        suffix = f": {diagnostic}" if diagnostic else ""
        error = FFmpegExecutionError(
            f"FFprobe failed with exit code {returncode}{suffix}",
            command=command,
            returncode=returncode,
            stderr=stderr or None,
        )
        _classify_probe_failure(diagnostic_source, error)
    if getattr(completed, "stdout_truncated", False):
        omitted = getattr(completed, "stdout_omitted_length", 0)
        detail = f" ({omitted} characters omitted)" if omitted else ""
        raise InvalidMediaFormatError(
            f"FFprobe output exceeded the {PROBE_STDOUT_LIMIT}-character "
            f"retention limit for {path}{detail}"
        )
    return stdout


def _format_tokens(format_name: str) -> tuple[str, ...]:
    return tuple(
        token for token in (part.strip().lower() for part in format_name.split(",")) if token
    )


def _detect_container(format_tokens: tuple[str, ...]) -> str:
    if "matroska" in format_tokens or "webm" in format_tokens:
        return "mkv"
    if any(token in _MP4_FAMILY_TOKENS for token in format_tokens):
        return "mp4"
    return format_tokens[0]


_KNOWN_CONTAINER_LABELS = (
    frozenset(_CONTAINER_EXPECTATION_TOKENS)
    | frozenset(token for tokens in _CONTAINER_EXPECTATION_TOKENS.values() for token in tokens)
    | frozenset({"mpegts"})
)


def _normalize_container_label(value: str) -> str:
    cleaned = value.strip().lower().lstrip(".")
    if "," in cleaned:
        tokens = _format_tokens(cleaned)
        if tokens:
            return _detect_container(tokens)
    return cleaned


def _container_label_tokens(label: str) -> frozenset[str]:
    normalized = _normalize_container_label(label)
    return _CONTAINER_EXPECTATION_TOKENS.get(normalized, frozenset({normalized}))


def _container_labels_compatible(expected: str, actual: str) -> bool:
    expected_tokens = _container_label_tokens(expected)
    actual_tokens = _container_label_tokens(actual)
    return bool(expected_tokens.intersection(actual_tokens))


def _container_label_recognized(label: str) -> bool:
    return _normalize_container_label(label) in _KNOWN_CONTAINER_LABELS


def _inspection_container_label(inspection: object) -> str | None:
    if inspection is None:
        return None
    container = getattr(inspection, "container", None)
    if isinstance(container, str) and container.strip():
        return _normalize_container_label(container)
    format_name = getattr(inspection, "format_name", None)
    if isinstance(format_name, str) and format_name.strip():
        tokens = _format_tokens(format_name)
        if tokens:
            return _detect_container(tokens)
    return None


def _container_inspection_matches(inspection: object, expected_container: str) -> bool:
    expected = _normalize_container_label(expected_container)
    if not expected:
        return False
    if isinstance(inspection, MediaMetadata):
        return _container_matches(inspection, expected)
    format_name = getattr(inspection, "format_name", None)
    if isinstance(format_name, str) and format_name.strip():
        tokens = _format_tokens(format_name)
        accepted_tokens = _CONTAINER_EXPECTATION_TOKENS.get(
            expected,
            frozenset({expected}),
        )
        if tokens:
            return bool(accepted_tokens.intersection(tokens))
    actual = _inspection_container_label(inspection)
    if actual is None:
        return False
    return _container_labels_compatible(expected, actual)


def _container_metadata_outcome(
    expected_container: str,
    inspection: object,
) -> MetadataOutcome:
    actual = _inspection_container_label(inspection)
    if actual is None or not _container_label_recognized(actual):
        return MetadataOutcome.UNVERIFIABLE
    if _container_inspection_matches(inspection, expected_container):
        return MetadataOutcome.MATCH
    return MetadataOutcome.DIFFERENT


def _clean_optional_text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned or None


def _parse_optional_positive_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, float):
        if not math.isfinite(value) or value <= 0 or not value.is_integer():
            return None
        return int(value)
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.isdigit():
            try:
                parsed = int(stripped)
            except (ValueError, OverflowError):
                return None
            return parsed if parsed > 0 else None
    return None


def _parse_optional_positive_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        if isinstance(value, (int, float)):
            number = float(value)
        elif isinstance(value, str):
            number = float(value.strip())
        else:
            return None
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number) or number <= 0:
        return None
    return number


def _parse_optional_finite_float(value: Any) -> float | None:
    """Parse an optional finite float, preserving zero and negative values.

    Stream timestamps legitimately start at zero or at a negative offset, so
    unlike :func:`_parse_optional_positive_float` this helper keeps them.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        if isinstance(value, (int, float)):
            number = float(value)
        elif isinstance(value, str):
            number = float(value.strip())
        else:
            return None
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _parse_frame_rate(value: Any) -> float | None:
    """Parse an FFprobe frame rate such as ``"30000/1001"`` or ``"25"``.

    FFprobe reports frame rates as fractions, and uses ``"0/0"`` when the rate
    is unknown or variable in a way it cannot express. Unusable values are
    treated as unknown rather than as an error, because the rate only widens a
    tolerance and never gates acceptance on its own.
    """
    if isinstance(value, str):
        numerator_text, separator, denominator_text = value.strip().partition("/")
        if separator:
            try:
                numerator = float(numerator_text)
                denominator = float(denominator_text)
            except (TypeError, ValueError, OverflowError):
                return None
            if not math.isfinite(numerator) or not math.isfinite(denominator):
                return None
            if denominator <= 0 or numerator <= 0:
                return None
            return numerator / denominator
    number = _parse_optional_positive_float(value)
    return number


def _invalid_probe_payload(path: Path, detail: str) -> InvalidMediaFormatError:
    return InvalidMediaFormatError(f"FFprobe returned invalid inspection data for {path}: {detail}")


def _parse_stream(raw: object, path: Path) -> MediaStream:
    if not isinstance(raw, Mapping):
        raise _invalid_probe_payload(path, "stream entry is not an object")
    raw_index = raw.get("index")
    if isinstance(raw_index, bool) or not isinstance(raw_index, int) or raw_index < 0:
        raise _invalid_probe_payload(path, "stream is missing a valid non-negative integer index")
    raw_type = raw.get("codec_type")
    if not isinstance(raw_type, str) or not raw_type.strip():
        raise _invalid_probe_payload(path, f"stream {raw_index} is missing a valid codec_type")
    cleanup_name = _clean_optional_text
    disposition = raw.get("disposition")
    attached_pic = False
    if isinstance(disposition, Mapping):
        flag = disposition.get("attached_pic")
        attached_pic = flag is True or flag == 1 or flag == "1"
    return MediaStream(
        index=raw_index,
        codec_type=raw_type.strip().lower(),
        codec_name=cleanup_name(raw.get("codec_name")),
        codec_long_name=cleanup_name(raw.get("codec_long_name")),
        width=_parse_optional_positive_int(raw.get("width")),
        height=_parse_optional_positive_int(raw.get("height")),
        pix_fmt=cleanup_name(raw.get("pix_fmt")),
        sample_rate=_parse_optional_positive_int(raw.get("sample_rate")),
        channels=_parse_optional_positive_int(raw.get("channels")),
        duration=_parse_optional_positive_float(raw.get("duration")),
        start_time=_parse_optional_finite_float(raw.get("start_time")),
        frame_rate=_parse_frame_rate(raw.get("avg_frame_rate")),
        attached_pic=attached_pic,
        bit_rate=_parse_optional_positive_int(raw.get("bit_rate")),
    )


def _parse_probe_output(
    stdout: str,
    path: Path,
    size_bytes: int,
) -> MediaMetadata:
    if not stdout.strip():
        raise InvalidMediaFormatError(f"FFprobe returned no inspection output for {path}")
    try:
        payload = json.loads(stdout)
    except (json.JSONDecodeError, ValueError) as exc:
        redact_exception_chain_in_place(exc)
        raise InvalidMediaFormatError(f"FFprobe returned malformed JSON for {path}: {exc}") from exc
    if not isinstance(payload, Mapping):
        raise _invalid_probe_payload(path, "top-level result is not an object")
    error_info = payload.get("error")
    if error_info:
        if isinstance(error_info, Mapping):
            detail = _clean_optional_text(error_info.get("string")) or str(dict(error_info))
        else:
            detail = str(error_info)
        raise InvalidMediaFormatError(
            f"FFprobe reported an error for {path}: {_clean_diagnostic(detail)}"
        )

    format_info = payload.get("format")
    if not isinstance(format_info, Mapping):
        raise _invalid_probe_payload(path, "missing or invalid 'format' object")
    raw_format_name = format_info.get("format_name")
    if not isinstance(raw_format_name, str) or not raw_format_name.strip():
        raise _invalid_probe_payload(path, "missing or invalid format name")
    format_name = raw_format_name.strip()
    format_tokens = _format_tokens(format_name)
    if not format_tokens:
        raise _invalid_probe_payload(path, "format name contains no tokens")

    raw_streams = payload.get("streams")
    if not isinstance(raw_streams, list):
        raise _invalid_probe_payload(path, "missing or invalid 'streams' list")
    streams = tuple(_parse_stream(raw, path) for raw in raw_streams)
    primary_video = next((stream for stream in streams if stream.is_video), None)
    primary_audio = next((stream for stream in streams if stream.is_audio), None)
    bitrate = _parse_optional_positive_int(format_info.get("bit_rate"))
    if bitrate is None:
        stream_bitrates = [stream.bit_rate for stream in streams if stream.bit_rate is not None]
        if stream_bitrates:
            bitrate = sum(stream_bitrates)
    return MediaMetadata(
        path=path,
        format_name=format_name,
        format_long_name=_clean_optional_text(format_info.get("format_long_name")),
        container=_detect_container(format_tokens),
        duration=_parse_optional_positive_float(format_info.get("duration")),
        size_bytes=size_bytes,
        streams=streams,
        width=(primary_video.width if primary_video is not None else None),
        height=(primary_video.height if primary_video is not None else None),
        video_codec=(primary_video.codec_name if primary_video is not None else None),
        audio_codec=(primary_audio.codec_name if primary_audio is not None else None),
        bitrate=bitrate,
    )


def inspect_media(
    path: str | os.PathLike[str],
    *,
    ffprobe_executable: str | os.PathLike[str] | None = None,
    timeout: float | None = None,
) -> MediaMetadata:
    """Inspect a media file with FFprobe and normalize its metadata.

    Args:
        path: Path to an existing, readable, non-empty regular media file.
        ffprobe_executable: Optional FFprobe name or path. Defaults to
            searching for ``"ffprobe"`` on ``PATH``.
        timeout: Optional positive FFprobe execution timeout in seconds.

    Returns:
        A structured :class:`MediaMetadata` (also exported as
        :class:`MediaInspection`) with actual container, stream, duration,
        resolution, codec, and bitrate information reported by FFprobe.

    Raises:
        TypeError: If an argument has an invalid type.
        ValueError: If ``timeout`` is not positive and finite.
        MediaNotFoundError: If the file does not exist or is not a regular
            file.
        InvalidMediaFormatError: If the file is empty or FFprobe output is
            missing, malformed, or structurally invalid.
        PermissionDeniedError: If the file or executable is not accessible.
        DiskSpaceError: If FFprobe reports insufficient disk space.
        FFmpegNotFoundError: If FFprobe cannot be located or started.
        FFmpegExecutionError: If FFprobe times out or exits unsuccessfully.
        OutputValidationError: For other output validation failures.
    """
    validated_timeout = _validate_timeout(timeout)
    inspected_path, size_bytes = _inspect_output_path(path)
    ffprobe_path = find_ffprobe(ffprobe_executable)
    stdout = _run_ffprobe(ffprobe_path, inspected_path, validated_timeout)
    return _parse_probe_output(stdout, inspected_path, size_bytes)


def _container_matches(inspection: MediaMetadata, expected_container: str) -> bool:
    accepted_tokens = _CONTAINER_EXPECTATION_TOKENS.get(
        expected_container, frozenset({expected_container})
    )
    return bool(accepted_tokens.intersection(inspection.format_names))


def _validate_expectations(
    inspection: MediaMetadata,
    expected_container: str | None,
    expect_video: bool | None,
    expect_audio: bool | None,
) -> None:
    path = inspection.path
    if expected_container is not None and not _container_matches(inspection, expected_container):
        raise OutputValidationError(
            f"Output media container mismatch for {path}: expected "
            f"{expected_container!r}, but FFprobe reported "
            f"{inspection.format_name!r} (detected {inspection.container!r})"
        )
    video_present = inspection.has_video
    audio_present = inspection.has_audio
    if expect_video is not None and video_present != expect_video:
        if expect_video:
            message = f"Output media is missing an expected video stream: {path}"
        else:
            message = f"Output media contains an unexpected video stream: {path}"
        raise OutputValidationError(message)
    if expect_audio is not None and audio_present != expect_audio:
        if expect_audio:
            message = f"Output media is missing an expected audio stream: {path}"
        else:
            message = f"Output media contains an unexpected audio stream: {path}"
        raise OutputValidationError(message)
    if not video_present and not audio_present:
        raise InvalidMediaFormatError(f"Output media contains no audio or video streams: {path}")


def _effective_duration(metadata: MediaMetadata) -> float | None:
    if metadata.duration is not None:
        return metadata.duration
    durations = [
        stream.duration
        for stream in (*metadata.video_streams, *metadata.audio_streams)
        if stream.duration is not None
    ]
    if not durations:
        return None
    return max(durations)


def _frame_interval(metadata: MediaMetadata) -> float | None:
    """Duration of one frame of the primary video stream, if known."""
    video = metadata.primary_video_stream
    if video is None or video.frame_rate is None:
        return None
    return 1.0 / video.frame_rate


def _timeline_span(metadata: MediaMetadata) -> float | None:
    """Playable span implied by stream timestamps, if fully reported.

    FFprobe's container duration follows one of two conventions depending on
    the demuxer: it is either the latest stream end timestamp, or the span
    from the earliest start timestamp to the latest end timestamp. MPEG-TS
    uses the span convention, which is why the earliest start is subtracted
    here; for containers whose streams start at zero the two are identical.

    The reconciliation needs both a start timestamp and a duration for at
    least one playable stream. Matroska and WebM report stream durations as
    unavailable, and some streams have no timestamps at all; in those cases
    the container/stream relationship cannot be checked and ``None`` is
    returned rather than assuming a convention.
    """
    spans = [
        (stream.start_time, stream.duration)
        for stream in (*metadata.video_streams, *metadata.audio_streams)
        if stream.start_time is not None and stream.duration is not None
    ]
    if not spans:
        return None
    earliest = min(start for start, _duration in spans)
    latest_end = max(start + duration for start, duration in spans)
    return latest_end - earliest


def _stream_duration_check(
    metadata: MediaMetadata,
    *,
    stream_duration_tolerance: float,
) -> StreamDurationCheck | None:
    """Compare the primary video duration with the longest audio track.

    The comparison applies only to media that contain both video and audio
    streams. Audio-only and video-only media have no A/V pair to compare and
    return ``None``. When both stream kinds exist but FFprobe does not report
    enough per-stream duration evidence (for example Matroska/WebM outputs),
    the result is an explicit :attr:`StreamDurationOutcome.UNVERIFIABLE`
    diagnostic rather than a silently passed match.

    The primary video stream is compared with the longest reported audio
    stream rather than the first audio stream. A short leading commentary
    track must not stand in for the main audio, and multi-track files
    legitimately contain tracks of different lengths. All reported audio
    track durations are recorded. Different stream durations are a
    diagnostic by default, not proof of corruption.
    """
    video = metadata.primary_video_stream
    if video is None or not metadata.audio_streams:
        return None
    video_duration = video.duration
    audio_durations = tuple(
        stream.duration for stream in metadata.audio_streams if stream.duration is not None
    )
    if video_duration is None or not audio_durations:
        return StreamDurationCheck(
            video_duration=video_duration,
            audio_duration=max(audio_durations) if audio_durations else None,
            audio_stream_count=len(metadata.audio_streams),
            difference=None,
            tolerance=stream_duration_tolerance,
            outcome=StreamDurationOutcome.UNVERIFIABLE,
            audio_durations=audio_durations,
        )
    audio_duration = max(audio_durations)
    difference = abs(video_duration - audio_duration)
    outcome = (
        StreamDurationOutcome.MATCH
        if difference <= stream_duration_tolerance + _COMPARISON_EPSILON
        else StreamDurationOutcome.DIFFERENT
    )
    return StreamDurationCheck(
        video_duration=video_duration,
        audio_duration=audio_duration,
        audio_stream_count=len(metadata.audio_streams),
        difference=difference,
        tolerance=stream_duration_tolerance,
        outcome=outcome,
        audio_durations=audio_durations,
    )


def _validate_container_timeline(metadata: MediaMetadata) -> ContainerTimelineCheck | None:
    """Build a diagnostic for container duration versus stream timeline span.

    This is a duration-representation diagnostic, separate from audio/video
    duration agreement and from external duration references. The container
    duration and the playable span implied by stream timestamps are compared
    when both are available; a discrepancy is recorded, not raised, because a
    duration-only or timestamp-representation difference is not by itself
    proof of corruption. Missing timing metadata returns ``None`` rather than
    guessing a convention.
    """
    if metadata.duration is None:
        return None
    span = _timeline_span(metadata)
    if span is None:
        return None
    tolerance = max(CONTAINER_DURATION_TOLERANCE, 2 * (_frame_interval(metadata) or 0.0))
    difference = metadata.duration - span
    outcome = (
        ContainerTimelineOutcome.MATCH
        if abs(difference) <= tolerance + _COMPARISON_EPSILON
        else ContainerTimelineOutcome.DIFFERENT
    )
    return ContainerTimelineCheck(
        container_duration=metadata.duration,
        timeline_span=span,
        difference=difference,
        tolerance=tolerance,
        outcome=outcome,
    )


def _validate_stream_consistency(
    metadata: MediaMetadata,
    *,
    stream_duration_tolerance: float,
    strict_stream_durations: bool = False,
) -> tuple[StreamDurationCheck | None, ContainerTimelineCheck | None]:
    """Build diagnostics for the file's own stream timeline.

    These checks are independent of any external duration reference. Two
    separate relationships are evaluated when the metadata for them exists:

    * Audio and video duration agreement is a diagnostic. The primary video
      duration is compared with the longest audio track, while all reported
      audio track durations are recorded. A difference beyond
      ``stream_duration_tolerance`` is recorded as
      :attr:`StreamDurationOutcome.DIFFERENT`; it raises only when
      ``strict_stream_durations`` is requested, because legitimate audio
      tails, commentary tracks, and merged sources can differ. When both
      streams exist but per-stream duration evidence is unavailable (for
      example Matroska/WebM), the result is
      :attr:`StreamDurationOutcome.UNVERIFIABLE`; strict stream validation
      rejects it explicitly instead of silently treating it as a match.
    * Container duration versus stream timeline span is a diagnostic of
      duration representation, recorded as
      :class:`ContainerTimelineCheck`. It does not raise by default, because
      a duration-only or timestamp-representation difference is not proof of
      corruption.

    Missing timing metadata is skipped rather than guessed. Genuine
    structural, decoding, stream-presence, and codec failures remain fatal
    in their own validation paths.
    """
    stream_check = _stream_duration_check(
        metadata,
        stream_duration_tolerance=stream_duration_tolerance,
    )
    if strict_stream_durations and stream_check is not None:
        if stream_check.differs:
            raise OutputValidationError(
                f"Output media audio and video durations disagree for {metadata.path}: "
                f"video stream reports {stream_check.video_duration:g} seconds but "
                f"the longest audio stream reports {stream_check.audio_duration:g} "
                f"seconds (tolerance {stream_check.tolerance:g} seconds)"
            )
        if stream_check.unverifiable:
            raise OutputValidationError(
                f"Output media audio and video stream durations could not be verified "
                f"for {metadata.path}: FFprobe did not report per-stream duration "
                f"evidence (strict stream-duration validation requested)"
            )
    container_timeline_check = _validate_container_timeline(metadata)
    return stream_check, container_timeline_check


def _effective_bitrate(metadata: MediaMetadata) -> int | None:
    if metadata.bitrate is not None:
        return metadata.bitrate
    duration = _effective_duration(metadata)
    if (
        duration is not None
        and duration > 0
        and metadata.size_bytes is not None
        and metadata.size_bytes > 0
    ):
        derived = round(metadata.size_bytes * 8 / duration)
        if derived > 0:
            return derived
    stream_bitrates = [
        stream.bit_rate
        for stream in (*metadata.video_streams, *metadata.audio_streams)
        if stream.bit_rate is not None
    ]
    if stream_bitrates:
        return sum(stream_bitrates)
    return None


def _codec_token(codec: str) -> str:
    return codec.strip().lower().split(".", 1)[0].strip()


def _canonical_codec(codec: str) -> str:
    token = _codec_token(codec)
    return _CODEC_ALIASES.get(token, token)


def _codec_is_absent(expected: str) -> bool:
    return expected.strip().lower() == "none"


def _extractor_stream_presence(codec: str) -> bool | None:
    """Classify extractor codec metadata as stream presence evidence.

    ``"none"`` is an explicit expected absence. A recognized codec name is
    evidence that the extractor reported a stream as present. The literal
    ``"unknown"`` and unrecognized codec strings are uncertain evidence:
    they do not prove that a stream exists.
    """
    if _codec_is_absent(codec):
        return False
    token = _codec_token(codec)
    if token not in _CODEC_ALIASES:
        return None
    return True


def _stream_presence_outcome(
    expected_present: bool | None,
    actual_present: bool,
) -> MetadataOutcome:
    if expected_present is None:
        return MetadataOutcome.UNVERIFIABLE
    if expected_present == actual_present:
        return MetadataOutcome.MATCH
    return MetadataOutcome.DIFFERENT


def _codec_expectation_outcome(expected: str, actual: str | None) -> MetadataOutcome:
    """Classify an extractor-derived codec expectation diagnostically.

    Equivalent codec names (including profile-bearing strings and the known
    aliases) match. If either name is outside the recognized codec table and
    the canonical tokens differ, the comparison is reported as unverifiable
    rather than claiming an integrity failure. With both names recognized,
    a remaining difference is a genuine codec-metadata difference.
    """
    if actual is None:
        return MetadataOutcome.UNVERIFIABLE
    if _canonical_codec(expected) == _canonical_codec(actual):
        return MetadataOutcome.MATCH
    if _codec_token(expected) not in _CODEC_ALIASES or _codec_token(actual) not in _CODEC_ALIASES:
        return MetadataOutcome.UNVERIFIABLE
    return MetadataOutcome.DIFFERENT


def _dimensions_label(width: int | None, height: int | None) -> str:
    if width is None and height is None:
        return "unknown resolution"
    width_text = str(width) if width is not None else "?"
    height_text = str(height) if height is not None else "?"
    return f"{width_text}x{height_text}"


def _bitrate_label(value: float) -> str:
    if value.is_integer():
        return str(int(value))
    return f"{value:g}"


def _validate_video_codec(
    metadata: MediaMetadata,
    path: Path | None,
    expected: str,
) -> None:
    if _codec_is_absent(expected):
        if metadata.has_video:
            raise OutputValidationError(
                f"Output media contains an unexpected video stream for codec 'none': {path}"
            )
        return
    if not metadata.has_video:
        raise OutputValidationError(
            f"Output media is missing an expected video stream for codec validation: {path}"
        )
    actual = metadata.video_codec
    if actual is None:
        raise OutputValidationError(
            f"Output media video codec could not be determined for {path}: expected {expected!r}"
        )
    if _canonical_codec(actual) != _canonical_codec(expected):
        raise OutputValidationError(
            f"Output media video codec mismatch for {path}: expected "
            f"{expected!r}, but FFprobe reported {actual!r}"
        )


def _validate_audio_codec(
    metadata: MediaMetadata,
    path: Path | None,
    expected: str,
) -> None:
    if _codec_is_absent(expected):
        if metadata.has_audio:
            raise OutputValidationError(
                f"Output media contains an unexpected audio stream for codec 'none': {path}"
            )
        return
    if not metadata.has_audio:
        raise OutputValidationError(
            f"Output media is missing an expected audio stream for codec validation: {path}"
        )
    actual = metadata.audio_codec
    if actual is None:
        raise OutputValidationError(
            f"Output media audio codec could not be determined for {path}: expected {expected!r}"
        )
    if _canonical_codec(actual) != _canonical_codec(expected):
        raise OutputValidationError(
            f"Output media audio codec mismatch for {path}: expected "
            f"{expected!r}, but FFprobe reported {actual!r}"
        )


def _validate_diagnostic_metadata(
    metadata: MediaMetadata,
    expectations: MetadataExpectations | None,
) -> tuple[tuple[StreamPresenceCheck, ...], ResolutionCheck | None, tuple[CodecCheck, ...]]:
    """Build non-fatal diagnostics for extractor-derived expectations."""
    if expectations is None:
        return (), None, ()
    stream_presence_checks: list[StreamPresenceCheck] = []
    for stream, observed, expected_present in (
        ("video", expectations.video_presence_observed, expectations.video_present),
        ("audio", expectations.audio_presence_observed, expectations.audio_present),
    ):
        if not observed:
            continue
        actual_present = metadata.has_video if stream == "video" else metadata.has_audio
        stream_presence_checks.append(
            StreamPresenceCheck(
                stream=stream,
                expected_present=expected_present,
                actual_present=actual_present,
                source=expectations.source,
                outcome=_stream_presence_outcome(expected_present, actual_present),
            )
        )
    resolution_check: ResolutionCheck | None = None
    expected_width = expectations.width
    expected_height = expectations.height
    if expected_width is not None or expected_height is not None:
        actual_width = metadata.width if metadata.has_video else None
        actual_height = metadata.height if metadata.has_video else None
        if (expected_width is not None and actual_width is None) or (
            expected_height is not None and actual_height is None
        ):
            outcome = MetadataOutcome.UNVERIFIABLE
        elif (expected_width is not None and actual_width != expected_width) or (
            expected_height is not None and actual_height != expected_height
        ):
            outcome = MetadataOutcome.DIFFERENT
        else:
            outcome = MetadataOutcome.MATCH
        resolution_check = ResolutionCheck(
            expected_width=expected_width,
            expected_height=expected_height,
            actual_width=actual_width,
            actual_height=actual_height,
            source=expectations.source,
            outcome=outcome,
        )
    codec_checks: list[CodecCheck] = []
    if expectations.video_codec is not None and not _codec_is_absent(expectations.video_codec):
        actual_video = metadata.video_codec if metadata.has_video else None
        codec_checks.append(
            CodecCheck(
                stream="video",
                expected=expectations.video_codec,
                actual=actual_video,
                source=expectations.source,
                outcome=_codec_expectation_outcome(
                    expectations.video_codec,
                    actual_video,
                ),
            )
        )
    if expectations.audio_codec is not None and not _codec_is_absent(expectations.audio_codec):
        actual_audio = metadata.audio_codec if metadata.has_audio else None
        codec_checks.append(
            CodecCheck(
                stream="audio",
                expected=expectations.audio_codec,
                actual=actual_audio,
                source=expectations.source,
                outcome=_codec_expectation_outcome(
                    expectations.audio_codec,
                    actual_audio,
                ),
            )
        )
    return tuple(stream_presence_checks), resolution_check, tuple(codec_checks)


def _validate_technical_expectations(
    metadata: MediaMetadata,
    *,
    duration_reference: DurationReference | None,
    duration_tolerance: float,
    metadata_drift_limit: float,
    strict_duration_drift: bool,
    expected_width: int | None,
    expected_height: int | None,
    expected_video_codec: str | None,
    expected_audio_codec: str | None,
    min_bitrate: float | None,
    max_bitrate: float | None,
) -> DurationCheck | None:
    path = metadata.path
    duration_check: DurationCheck | None = None
    if duration_reference is not None:
        actual_duration = _effective_duration(metadata)
        duration_check = compare_durations(
            duration_reference,
            actual_duration,
            tolerance=duration_tolerance,
            frame_interval=_frame_interval(metadata),
            metadata_drift_limit=metadata_drift_limit,
            strict_duration_drift=strict_duration_drift,
        )
        if duration_check.outcome is DurationOutcome.UNVERIFIABLE and strict_duration_drift:
            raise MediaCompletenessError(
                f"Output media duration could not be determined for {path}: "
                f"completeness cannot be verified against the expected "
                f"{duration_reference.seconds:g} seconds from the "
                f"{duration_reference.source.value} reference"
            )
        if duration_check.outcome is DurationOutcome.MISMATCH:
            difference = duration_check.difference or 0.0
            if difference < 0:
                detail = f"the media is {abs(difference):g} seconds shorter than the reference"
            else:
                detail = f"the media is {difference:g} seconds longer than the reference"
            raise OutputValidationError(
                f"Output media duration mismatch for {path}: expected "
                f"{duration_check.expected:g} seconds (tolerance "
                f"{duration_check.tolerance:g} seconds) from the "
                f"{duration_reference.source.value} reference, but FFprobe reported "
                f"{duration_check.actual:g} seconds; {detail}"
            )
    if expected_width is not None or expected_height is not None:
        if not metadata.has_video:
            raise OutputValidationError(
                f"Output media is missing an expected video stream for "
                f"resolution validation: {path}"
            )
        width_mismatch = expected_width is not None and metadata.width != expected_width
        height_mismatch = expected_height is not None and metadata.height != expected_height
        if width_mismatch or height_mismatch:
            expected_label = _dimensions_label(expected_width, expected_height)
            actual_label = _dimensions_label(metadata.width, metadata.height)
            raise OutputValidationError(
                f"Output media resolution mismatch for {path}: expected "
                f"{expected_label}, but FFprobe reported {actual_label}"
            )
    if expected_video_codec is not None:
        _validate_video_codec(metadata, path, expected_video_codec)
    if expected_audio_codec is not None:
        _validate_audio_codec(metadata, path, expected_audio_codec)
    if min_bitrate is not None or max_bitrate is not None:
        actual_bitrate = _effective_bitrate(metadata)
        if actual_bitrate is None:
            raise OutputValidationError(f"Output media bitrate could not be determined for {path}")
        if min_bitrate is not None and actual_bitrate < min_bitrate:
            raise OutputValidationError(
                f"Output media bitrate is below the minimum for {path}: "
                f"{actual_bitrate} bps < {_bitrate_label(min_bitrate)} bps"
            )
        if max_bitrate is not None and actual_bitrate > max_bitrate:
            raise OutputValidationError(
                f"Output media bitrate is above the maximum for {path}: "
                f"{actual_bitrate} bps > {_bitrate_label(max_bitrate)} bps"
            )
    return duration_check


def validate_media(
    path: str | os.PathLike[str],
    *,
    expected_container: str | None = None,
    expect_video: bool | None = None,
    expect_audio: bool | None = None,
    expected_duration: float | None = None,
    duration_tolerance: float = DEFAULT_DURATION_TOLERANCE,
    expected_width: int | None = None,
    expected_height: int | None = None,
    expected_resolution: tuple[int, int] | None = None,
    expected_video_codec: str | None = None,
    expected_audio_codec: str | None = None,
    metadata_expectations: MetadataExpectations | None = None,
    min_bitrate: float | None = None,
    max_bitrate: float | None = None,
    expected_metadata: ExpectedMediaMetadata | None = None,
    duration_reference: DurationReference | None = None,
    duration_drift_limit: float = DEFAULT_METADATA_DRIFT_LIMIT,
    strict_duration_drift: bool = False,
    stream_duration_tolerance: float = STREAM_DURATION_TOLERANCE,
    strict_stream_durations: bool = False,
    ffprobe_executable: str | os.PathLike[str] | None = None,
    timeout: float | None = None,
) -> ValidatedMedia:
    """Validate a media output file using FFprobe.

    The file must be a readable, non-empty regular file. FFprobe must report
    a valid format and at least one playable video or audio stream. Optional
    expectations let callers require or forbid video/audio streams, require a
    container compatible with the expected label, and verify technical
    properties of the generated media without re-encoding it.

    Duration is compared against ``duration_reference`` (or, for compatibility,
    a bare ``expected_duration`` number) with a default tolerance of
    :data:`DEFAULT_DURATION_TOLERANCE` (one second), widened to at least two
    video frames when the frame rate is known. MediaForge follows a
    download-first policy: an approximate reference such as a website's
    item-level duration never fails a usable download by default in either
    direction. Differences within tolerance are matches; larger differences
    are accepted metadata drift recorded in :attr:`ValidatedMedia.duration_check`;
    an absolute difference above ``duration_drift_limit`` is recorded as
    :attr:`DurationOutcome.SUSPICIOUS_METADATA_DRIFT` with a prominent
    warning. When ``strict_duration_drift`` is true, approximate differences
    beyond the tolerance raise a duration mismatch symmetrically for both
    shorter and longer media, and a duration that cannot be determined
    raises :class:`MediaCompletenessError` instead of being accepted as
    unverifiable. An exact reference is validated symmetrically
    regardless of ``strict_duration_drift``.

    A duration supplied through ``expected_metadata`` is treated according to
    its provenance: validation metadata (measured technical metadata) is
    exact; extracted source metadata is an approximate webpage reference; any
    other compatible object has unknown provenance and is treated as
    approximate. Pass ``duration_reference`` to state provenance explicitly.

    Independently of any reference, the file's own streams are checked. The
    container duration versus the span implied by stream timestamps is
    recorded as a diagnostic in :attr:`ValidatedMedia.container_timeline_check`
    and does not fail a usable file by default. Audio/video duration
    agreement is a separate diagnostic: the primary video duration is
    compared with the longest audio track, all reported audio track
    durations are recorded, and an error is raised only when
    ``strict_stream_durations`` is true. When both video and audio streams
    exist but FFprobe does not report per-stream duration evidence (for
    example Matroska/WebM), the result is ``UNVERIFIABLE``; strict stream
    validation rejects that case explicitly instead of silently passing.
    Different stream durations alone are not proof of corruption because
    legitimate audio tails, commentary tracks, and intentionally merged
    sources can differ.

    Explicit ``expected_width``/``expected_height`` (or
    ``expected_resolution``) and ``expected_video_codec`` /
    ``expected_audio_codec`` arguments are exact expectations and raise
    :class:`OutputValidationError` on mismatch or missing codec evidence,
    preserving the documented validation contract. Codec expectations accept
    common FFprobe and yt-dlp aliases such as ``"avc1.640028"`` for ``h264``,
    ``"mp4a.40.2"`` for ``aac``, ``"vp09.00.31.08"`` for ``vp9``,
    ``"vp08"`` for ``vp8``, ``"vc-1"`` for ``vc1``, and ``"ac-3"`` for
    ``ac3``; ``"none"`` requires the stream to be absent. ``expect_video`` and
    ``expect_audio`` are explicit structural requirements: ``True`` requires
    the stream, ``False`` forbids it, and ``None`` does not constrain it.

    ``metadata_expectations`` carries extractor-derived dimensions, codec names,
    and stream-presence observations for diagnostic comparison only. A
    difference from FFprobe output or unavailable comparison evidence is
    recorded in :attr:`ValidatedMedia.stream_presence_checks` /
    :attr:`ValidatedMedia.resolution_check` /
    :attr:`ValidatedMedia.codec_checks` and never fails validation by itself.
    Missing extractor codec metadata records no stream-presence requirement;
    ``"none"`` records an expected absence; ``"unknown"`` and unrecognized
    codec names record uncertain evidence as ``UNVERIFIABLE`` rather than
    claiming that a stream exists. Explicit arguments and source-measured remux
    checks remain exact, so an output is still rejected when an independent
    structural or integrity requirement fails.

    Validation ``MediaMetadata`` supplied through ``expected_metadata`` keeps
    its exact contract for duration, dimensions, and codecs. Extracted source
    metadata and other compatible metadata objects are treated as diagnostic
    expectations for dimensions and codecs (duration follows the provenance
    rules above). Bitrate bounds are in bits per second and are optional.
    Expectations derived from ``expected_metadata`` are used only when the
    corresponding explicit argument is omitted.

    Args:
        path: Path to the output media file to validate.
        expected_container: Optional expected container label such as
            ``"mp4"``, ``"mkv"``, or an extension-derived media label.
        expect_video: ``True`` requires at least one playable video stream,
            ``False`` forbids playable video streams, and ``None`` imposes no
            requirement. Embedded cover artwork is not treated as video.
        expect_audio: ``True`` requires at least one audio stream, ``False``
            forbids audio streams, and ``None`` imposes no requirement.
        expected_duration: Optional expected duration in seconds. Kept for
            compatibility and treated as an exact reference with
            :attr:`DurationSource.CALLER` provenance. Conflicts with
            ``duration_reference``.
        duration_tolerance: Non-negative duration tolerance in seconds.
            Defaults to one second and is never narrowed below two video
            frame intervals.
        expected_width: Optional exact expected width of the primary video
            stream in pixels. Explicit expectations remain fatal on mismatch.
        expected_height: Optional exact expected height of the primary video
            stream in pixels. Explicit expectations remain fatal on mismatch.
        expected_resolution: Optional exact ``(width, height)`` pair as an
            alternative to separate dimensions.
        expected_video_codec: Optional exact expected video codec name or
            alias. Equivalent aliases are normalized; other mismatches remain
            fatal.
        expected_audio_codec: Optional exact expected audio codec name or
            alias. Equivalent aliases are normalized; other mismatches remain
            fatal.
        metadata_expectations: Optional extractor-derived dimensions,
            codec names, and stream-presence observations for diagnostic
            comparison. Differences or unverifiable evidence are recorded and
            accepted by default; they never raise on their own. Explicit
            arguments for the same kind of expectation take precedence for
            their exact checks, while the independent extractor presence
            observation remains diagnostic.
        min_bitrate: Optional minimum overall bitrate in bits per second.
        max_bitrate: Optional maximum overall bitrate in bits per second.
        expected_metadata: Optional reference metadata object providing
            expected duration, dimensions, and/or codec values when explicit
            arguments are omitted. Validation metadata, extracted source
            metadata, or any compatible object with those attributes is
            accepted; the public type alias is
            :data:`ExpectedMediaMetadata`. Validation metadata is measured
            technical metadata and keeps exact dimension/codec expectations.
            Extracted source metadata and other objects have approximate
            provenance: duration follows :func:`compare_durations` rules,
            while dimensions and codecs become diagnostic metadata
            expectations, never fatal on their own.
        duration_reference: Optional expected duration with explicit
            provenance and exactness. Preferred over ``expected_duration``
            and over the duration of ``expected_metadata``.
        duration_drift_limit: Non-negative absolute difference limit in
            seconds for approximate references. Defaults to
            :data:`DEFAULT_METADATA_DRIFT_LIMIT`; absolute differences
            above it are recorded as suspicious drift instead of ordinary
            drift. It affects diagnostic severity only under the default
            policy.
        strict_duration_drift: When ``True``, approximate duration
            differences beyond ``duration_tolerance`` raise symmetrically
            for shorter and longer media, and a duration that cannot be
            determined raises :class:`MediaCompletenessError`. Defaults to
            ``False``; exact references retain their symmetric semantics
            regardless.
        stream_duration_tolerance: Non-negative tolerance in seconds for the
            audio/video duration diagnostic. Defaults to one second.
        strict_stream_durations: When ``True``, an audio/video duration
            difference beyond ``stream_duration_tolerance`` raises instead
            of being recorded as a diagnostic, and an unverifiable stream
            comparison (missing per-stream duration evidence) also raises.
        ffprobe_executable: Optional FFprobe name or path.
        timeout: Optional positive FFprobe execution timeout in seconds.

    Returns:
        A :class:`ValidatedMedia` result containing the normalized metadata,
        the resulting :class:`DurationCheck` when a duration reference was
        checked, the diagnostic :class:`StreamDurationCheck` when both video
        and audio durations were reported, the diagnostic
        :class:`ContainerTimelineCheck` when container and stream timing
        were both available, the diagnostic :class:`ResolutionCheck` when
        extractor dimensions were supplied for diagnostic comparison,
        any diagnostic :class:`CodecCheck` values for extractor codec
        names, and any diagnostic :class:`StreamPresenceCheck` values for
        extractor-derived stream presence.

    Raises:
        TypeError: If an argument has an invalid type.
        ValueError: If an argument value is invalid or conflicting.
        MediaNotFoundError: If the file does not exist or is not a regular
            file.
        InvalidMediaFormatError: If the file is empty, FFprobe output is
            malformed or invalid, or no playable audio/video streams exist.
        MediaCompletenessError: If the media is valid but its duration cannot
            be determined and strict duration validation was requested.
        PermissionDeniedError: If the file or executable is not accessible.
        DiskSpaceError: If FFprobe reports insufficient disk space.
        FFmpegNotFoundError: If FFprobe cannot be located or started.
        FFmpegExecutionError: If FFprobe times out or exits unsuccessfully.
        OutputValidationError: If the file fails a container, explicit
            stream, or bitrate expectation, an explicit resolution or codec
            expectation, a source-measured check, strict duration drift is
            requested and approximate duration differs beyond tolerance, or
            strict stream-duration agreement is requested and violated.
            Extractor-derived stream-presence, resolution, and codec
            differences are diagnostics and do not raise by default.
    """
    validated_container = _validate_expected_container(expected_container)
    validated_expect_video = _validate_expectation(expect_video, "expect_video")
    validated_expect_audio = _validate_expectation(expect_audio, "expect_audio")
    validated_metadata = _validate_expected_metadata(expected_metadata)
    validated_metadata_expectations = _validate_metadata_expectations(metadata_expectations)
    exact_metadata = validated_metadata if isinstance(validated_metadata, MediaMetadata) else None
    derived_metadata_expectations = _metadata_expectations_from_metadata(validated_metadata)
    diagnostic_metadata = (
        validated_metadata_expectations
        if validated_metadata_expectations is not None
        else derived_metadata_expectations
    )
    validated_duration = _validate_expected_duration(
        expected_duration
        if expected_duration is not None
        else _metadata_value(validated_metadata, "duration")
    )
    validated_reference = _validate_duration_reference(
        duration_reference,
        expected_duration=validated_duration if expected_duration is not None else None,
    )
    validated_tolerance = _validate_duration_tolerance(duration_tolerance)
    validated_drift_limit = _validate_duration_tolerance(
        duration_drift_limit,
        "duration_drift_limit",
    )
    if not isinstance(strict_duration_drift, bool):
        raise TypeError("strict_duration_drift must be a boolean")
    validated_stream_tolerance = _validate_duration_tolerance(
        stream_duration_tolerance,
        "stream_duration_tolerance",
    )
    if not isinstance(strict_stream_durations, bool):
        raise TypeError("strict_stream_durations must be a boolean")
    validated_resolution = _validate_expected_resolution(expected_resolution)
    validated_width = _validate_expected_dimension(expected_width, "expected_width")
    validated_height = _validate_expected_dimension(expected_height, "expected_height")
    if validated_resolution is not None:
        resolution_width, resolution_height = validated_resolution
        if validated_width is not None and validated_width != resolution_width:
            raise ValueError("expected_width conflicts with expected_resolution")
        if validated_height is not None and validated_height != resolution_height:
            raise ValueError("expected_height conflicts with expected_resolution")
        if validated_width is None:
            validated_width = resolution_width
        if validated_height is None:
            validated_height = resolution_height
    if validated_width is None and exact_metadata is not None:
        validated_width = _validate_expected_dimension(
            _metadata_value(exact_metadata, "width"),
            "expected_width",
        )
    if validated_height is None and exact_metadata is not None:
        validated_height = _validate_expected_dimension(
            _metadata_value(exact_metadata, "height"),
            "expected_height",
        )
    validated_video_codec = _validate_expected_codec(
        expected_video_codec
        if expected_video_codec is not None
        else _metadata_value(exact_metadata, "video_codec"),
        "expected_video_codec",
    )
    validated_audio_codec = _validate_expected_codec(
        expected_audio_codec
        if expected_audio_codec is not None
        else _metadata_value(exact_metadata, "audio_codec"),
        "expected_audio_codec",
    )
    validated_diagnostic_expectations = _filter_metadata_expectations(
        diagnostic_metadata,
        skip_width=validated_width is not None,
        skip_height=validated_height is not None,
        skip_video_codec=validated_video_codec is not None,
        skip_audio_codec=validated_audio_codec is not None,
    )
    validated_min_bitrate = _validate_bitrate_bound(min_bitrate, "min_bitrate")
    validated_max_bitrate = _validate_bitrate_bound(max_bitrate, "max_bitrate")
    if (
        validated_min_bitrate is not None
        and validated_max_bitrate is not None
        and validated_min_bitrate > validated_max_bitrate
    ):
        raise ValueError("min_bitrate must not exceed max_bitrate")

    inspection = inspect_media(
        path,
        ffprobe_executable=ffprobe_executable,
        timeout=timeout,
    )
    _validate_expectations(
        inspection,
        validated_container,
        validated_expect_video,
        validated_expect_audio,
    )
    stream_check, container_timeline_check = _validate_stream_consistency(
        inspection,
        stream_duration_tolerance=validated_stream_tolerance,
        strict_stream_durations=strict_stream_durations,
    )
    reference = validated_reference
    if reference is None and validated_duration is not None:
        if expected_duration is not None:
            reference = DurationReference(
                validated_duration,
                DurationSource.CALLER,
                DurationExactness.EXACT,
            )
        else:
            reference = _metadata_duration_reference(
                validated_metadata,
                validated_duration,
            )
    duration_check = _validate_technical_expectations(
        inspection,
        duration_reference=reference,
        duration_tolerance=validated_tolerance,
        metadata_drift_limit=validated_drift_limit,
        strict_duration_drift=strict_duration_drift,
        expected_width=validated_width,
        expected_height=validated_height,
        expected_video_codec=validated_video_codec,
        expected_audio_codec=validated_audio_codec,
        min_bitrate=validated_min_bitrate,
        max_bitrate=validated_max_bitrate,
    )
    stream_presence_checks, resolution_check, codec_checks = _validate_diagnostic_metadata(
        inspection,
        validated_diagnostic_expectations,
    )
    return ValidatedMedia(
        inspection=inspection,
        duration_check=duration_check,
        stream_check=stream_check,
        container_timeline_check=container_timeline_check,
        resolution_check=resolution_check,
        codec_checks=codec_checks,
        stream_presence_checks=stream_presence_checks,
    )
