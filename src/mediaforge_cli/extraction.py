"""Media metadata extraction for mediaforge-cli using the yt-dlp Python API.

The extraction component validates a media URL, runs yt-dlp metadata
extraction without downloading, normalizes the returned formats into the
existing :mod:`mediaforge_cli.formats` representation, and translates yt-dlp
failures into mediaforge-cli domain errors.
"""

from __future__ import annotations

import math
import re
import socket
import ssl
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from yt_dlp.networking.exceptions import HTTPError, RequestError, TransportError
from yt_dlp.utils import (
    GeoRestrictedError,
    UnsupportedError,
    UserNotLive,
)

from mediaforge_cli._diagnostics import (
    NETWORK_PATTERNS as _NETWORK_PATTERNS,
    clean_message as _clean_message,
    collect_messages as _collect_messages,
    coerce_optional_text as _optional_text,
    coerce_positive_float as _optional_positive_float,
    iter_exception_chain as _iter_exception_chain,
)
from mediaforge_cli._network import SecureYoutubeDL as YoutubeDL
from mediaforge_cli._network import validate_proxy_url, validate_public_url
from mediaforge_cli._redact import (
    redact_exception_chain_in_place,
    redact_sensitive_text,
)
from mediaforge_cli.errors import (
    AuthenticationRequiredError,
    ExtractionError,
    InvalidFormatError,
    InvalidURLError,
    MediaForgeError,
    MediaUnavailableError,
    NetworkError,
    UnsupportedURLError,
)
from mediaforge_cli.formats import MediaFormat, parse_formats

__all__ = [
    "DEFAULT_SOCKET_TIMEOUT",
    "ExtractionResult",
    "MediaMetadata",
    "extract_media",
    "validate_media_url",
    "validate_socket_timeout",
]

DEFAULT_SOCKET_TIMEOUT = 30.0
"""Default timeout in seconds for yt-dlp network operations."""

_URL_IN_TEXT_RE = re.compile(r"https?://\S+", re.IGNORECASE)

_COLLECTION_TYPES = frozenset({"playlist", "multi_video", "compat_list"})

_INVALID_URL_PATTERNS = (
    "not a valid url",
    "invalid url",
    "unsupported url scheme",
    "invalid scheme",
    "malformed url",
)

_UNSUPPORTED_URL_PATTERNS = (
    "unsupported url",
    "no suitable extractor",
    "no extractor found",
)

_AUTH_PATTERNS = (
    "sign in",
    "log in",
    "login",
    "log-in",
    "authentication",
    "authenticate",
    "requires login",
    "cookies",
    "cookie",
    "private video",
    "video is private",
    "this video is private",
    "private",
    "members-only",
    "members only",
    "membership",
    "members",
    "join this channel",
    "registered users",
    "only available to",
    "subscription",
    "subscriber",
    "age-restricted",
    "age restricted",
    "confirm your age",
    "not a bot",
    "not a robot",
    "captcha",
    "access denied",
    "access is denied",
    "unauthorized",
    "forbidden",
    "http error 401",
    "http error 403",
    "http error 407",
    "password",
    "drm",
)

_UNAVAILABLE_PATTERNS = (
    "video unavailable",
    "video is unavailable",
    "media unavailable",
    "media is unavailable",
    "content unavailable",
    "content is unavailable",
    "is not available",
    "are not available",
    "not available in your country",
    "not available in your region",
    "has not made this video available",
    "no longer available",
    "has been removed",
    "was removed",
    "removed by the uploader",
    "has been deleted",
    "was deleted",
    "does not exist",
    "no longer exists",
    "has been terminated",
    "not found",
    "http error 404",
    "http error 410",
    "geo restricted",
    "not currently live",
    "is not live",
    "live event will begin",
    "premieres in",
)

class _SilentLogger:
    """yt-dlp logger that suppresses direct console output."""

    def debug(self, message: str) -> None:
        """Ignore debug messages."""

    def info(self, message: str) -> None:
        """Ignore informational messages."""

    def warning(self, message: str) -> None:
        """Ignore warnings."""

    def error(self, message: str) -> None:
        """Ignore direct error output; errors are raised as exceptions."""


@dataclass(frozen=True, slots=True)
class MediaMetadata:
    """Descriptive metadata for a single extracted media item.

    This is source/extraction metadata describing the item returned by
    yt-dlp. It is deliberately distinct from
    :class:`mediaforge_cli.validation.MediaMetadata`, which represents technical
    FFprobe inspection results for a local media file; the two models share
    some field names but are not interchangeable.

    Optional fields are ``None`` when the source does not provide them or
    provides a value that cannot be interpreted safely. No values are
    fabricated for missing metadata.

    Attributes:
        source_url: The validated URL passed to the extractor.
        webpage_url: Canonical webpage URL reported by the extractor, if any.
        id: Media identifier reported by the extractor, if any.
        title: Media title, if any.
        description: Media description, if any.
        uploader: Uploader or channel name, if available.
        extractor: Extractor name or key that handled the URL.
        duration: Duration in seconds, if reported.
        width: Video width in pixels, if reported.
        height: Video height in pixels, if reported.
        fps: Frames per second, if reported.
        view_count: Reported view count, if available (zero is preserved).
        upload_date: Parsed upload date, if available and valid.
    """

    source_url: str
    webpage_url: str | None = None
    id: str | None = None
    title: str | None = None
    description: str | None = None
    uploader: str | None = None
    extractor: str | None = None
    duration: float | None = None
    width: int | None = None
    height: int | None = None
    fps: float | None = None
    view_count: int | None = None
    upload_date: date | None = None
    _raw_source_url: str = field(
        init=False,
        repr=False,
        compare=False,
        default="",
    )

    def __post_init__(self) -> None:
        if not isinstance(self.source_url, str):
            raise InvalidURLError(
                "Media URL must be a string"
            )
        object.__setattr__(self, "_raw_source_url", self.source_url)
        redacted_source_url = redact_sensitive_text(self.source_url)
        if redacted_source_url != self.source_url:
            object.__setattr__(self, "source_url", redacted_source_url)

        for field_name in (
            "webpage_url",
            "id",
            "title",
            "description",
            "uploader",
            "extractor",
        ):
            value = getattr(self, field_name)
            if value is None:
                continue
            if not isinstance(value, str):
                raise ExtractionError(
                    f"{field_name} must be a string or None"
                )
            cleaned = value.strip()
            normalized = cleaned or None
            if normalized != value:
                object.__setattr__(self, field_name, normalized)
            if normalized is not None:
                redacted = redact_sensitive_text(normalized)
                if redacted != normalized:
                    object.__setattr__(self, field_name, redacted)

        duration = _validate_optional_field_float(
            self.duration, "duration"
        )
        if duration != self.duration:
            object.__setattr__(self, "duration", duration)

        for field_name in ("width", "height"):
            normalized_int = _validate_optional_field_int(
                getattr(self, field_name), field_name
            )
            if normalized_int != getattr(self, field_name):
                object.__setattr__(self, field_name, normalized_int)

        fps = _validate_optional_field_float(self.fps, "fps")
        if fps != self.fps:
            object.__setattr__(self, "fps", fps)

        view_count = _validate_optional_field_nonnegative_int(
            self.view_count, "view_count"
        )
        if view_count != self.view_count:
            object.__setattr__(self, "view_count", view_count)

        upload_date = self.upload_date
        if upload_date is not None:
            if not isinstance(upload_date, date):
                raise ExtractionError(
                    "upload_date must be a date or None"
                )
            if isinstance(upload_date, datetime):
                object.__setattr__(
                    self, "upload_date", upload_date.date()
                )


@dataclass(frozen=True, slots=True)
class ExtractionResult:
    """Metadata and available formats extracted for a media URL.

    Attributes:
        metadata: Descriptive metadata for the media item.
        formats: Normalized available formats compatible with
            :mod:`mediaforge_cli.formats` selection functions.
    """

    metadata: MediaMetadata
    formats: tuple[MediaFormat, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.metadata, MediaMetadata):
            raise ExtractionError(
                "metadata must be a MediaMetadata instance"
            )
        if not isinstance(self.formats, tuple):
            raise ExtractionError(
                "formats must be a tuple of MediaFormat instances"
            )
        for fmt in self.formats:
            if not isinstance(fmt, MediaFormat):
                raise ExtractionError(
                    "formats must contain MediaFormat instances"
                )

    @property
    def has_formats(self) -> bool:
        """Whether at least one format was extracted."""
        return bool(self.formats)


def validate_media_url(url: object) -> str:
    """Validate and normalize a media URL for extraction or downloading."""
    return validate_public_url(url)


def validate_socket_timeout(socket_timeout: object) -> float | None:
    """Validate an optional positive finite socket timeout in seconds."""
    if socket_timeout is None:
        return None
    if isinstance(socket_timeout, bool) or not isinstance(
        socket_timeout, (int, float)
    ):
        raise TypeError("socket_timeout must be a positive number or None")
    try:
        timeout = float(socket_timeout)
    except OverflowError as exc:
        raise ValueError(
            "socket_timeout must be a positive finite number or None"
        ) from exc
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError(
            "socket_timeout must be a positive finite number or None"
        )
    return timeout


def _build_ydl_options(
    socket_timeout: float | None,
    proxy: str | None = None,
) -> dict[str, Any]:
    options: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": True,
        "skip_download": True,
        "color": "no_color",
        "logger": _SilentLogger(),
        "proxy": proxy if proxy is not None else "",
    }
    if socket_timeout is not None:
        options["socket_timeout"] = socket_timeout
    return options


def _first_text(info: Mapping[str, Any], *keys: str) -> str | None:
    for key in keys:
        text = _optional_text(info.get(key))
        if text is not None:
            return text
    return None


def _validate_optional_field_float(
    value: object, name: str
) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ExtractionError(
            f"{name} must be a positive finite number or None"
        )
    try:
        number = float(value)
    except OverflowError:
        raise ExtractionError(
            f"{name} must be a positive finite number or None"
        ) from None
    if not math.isfinite(number) or number <= 0:
        raise ExtractionError(
            f"{name} must be a positive finite number or None"
        )
    return number


def _validate_optional_field_int(
    value: object, name: str
) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ExtractionError(
            f"{name} must be a positive integer or None"
        )
    if isinstance(value, float):
        if (
            not math.isfinite(value)
            or value <= 0
            or not value.is_integer()
        ):
            raise ExtractionError(
                f"{name} must be a positive integer or None"
            )
        return int(value)
    if value <= 0:
        raise ExtractionError(
            f"{name} must be a positive integer or None"
        )
    return value


def _validate_optional_field_nonnegative_int(
    value: object, name: str
) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ExtractionError(
            f"{name} must be a non-negative integer or None"
        )
    if isinstance(value, float):
        if (
            not math.isfinite(value)
            or value < 0
            or not value.is_integer()
        ):
            raise ExtractionError(
                f"{name} must be a non-negative integer or None"
            )
        return int(value)
    if value < 0:
        raise ExtractionError(
            f"{name} must be a non-negative integer or None"
        )
    return value


def _optional_positive_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    number = _optional_positive_float(value)
    if number is None:
        return None
    result = int(number)
    return result if result > 0 else None


def _optional_nonnegative_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number) or number < 0:
        return None
    return int(number)


def _parse_upload_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if len(cleaned) != 8 or not cleaned.isdigit():
        return None
    try:
        return date(int(cleaned[:4]), int(cleaned[4:6]), int(cleaned[6:]))
    except ValueError:
        return None


def _build_metadata(
    info: Mapping[str, Any], source_url: str
) -> MediaMetadata:
    return MediaMetadata(
        source_url=source_url,
        webpage_url=_optional_text(info.get("webpage_url")),
        id=_optional_text(info.get("id")),
        title=_optional_text(info.get("title")),
        description=_optional_text(info.get("description")),
        uploader=_first_text(info, "uploader", "channel"),
        extractor=_first_text(info, "extractor", "extractor_key"),
        duration=_optional_positive_float(info.get("duration")),
        width=_optional_positive_int(info.get("width")),
        height=_optional_positive_int(info.get("height")),
        fps=_optional_positive_float(info.get("fps")),
        view_count=_optional_nonnegative_int(info.get("view_count")),
        upload_date=_parse_upload_date(info.get("upload_date")),
    )


def _is_collection(info: Mapping[str, Any]) -> bool:
    result_type = info.get("_type")
    if isinstance(result_type, str) and result_type in _COLLECTION_TYPES:
        return True
    return info.get("entries") is not None


def _build_result(info: Any, source_url: str) -> ExtractionResult:
    if info is None:
        raise ExtractionError("Media extraction returned no information")
    if not isinstance(info, Mapping):
        raise ExtractionError(
            "Media extraction returned an unexpected result type"
        )
    if _is_collection(info):
        raise UnsupportedURLError(
            "Playlist and multi-item media extraction is not supported"
        )

    raw_formats = info.get("formats")
    if not isinstance(raw_formats, (list, tuple)) or not raw_formats:
        raise ExtractionError(
            "Media extraction returned no available formats"
        )

    try:
        parsed_formats = parse_formats(raw_formats)
    except InvalidFormatError as exc:
        raise ExtractionError(
            f"Media extraction returned invalid format data: {exc}"
        ) from exc

    return ExtractionResult(
        metadata=_build_metadata(info, source_url),
        formats=parsed_formats,
    )


def _analysis_text(messages: list[str]) -> str:
    joined = " ".join(messages)
    without_urls = _URL_IN_TEXT_RE.sub(" ", joined)
    return without_urls.lower()


def _classify_extraction_error(
    exc: BaseException, url: str
) -> MediaForgeError:
    chain = list(_iter_exception_chain(exc))
    redact_exception_chain_in_place(exc)
    messages = _collect_messages(chain)
    primary = messages[0] if messages else ""
    analysis = _analysis_text(messages)
    safe_url = redact_sensitive_text(url)

    def item_message(item: BaseException, default: str) -> str:
        cleaned = _clean_message(str(item))
        return cleaned or default

    for item in chain:
        if isinstance(item, UnsupportedError):
            return UnsupportedURLError(
                item_message(item, f"Unsupported media URL: {safe_url}")
            )
        if isinstance(item, GeoRestrictedError):
            return MediaUnavailableError(
                item_message(
                    item, f"Media is not available in this region: {safe_url}"
                )
            )
        if isinstance(item, UserNotLive):
            return MediaUnavailableError(
                item_message(item, f"Media is not currently live: {safe_url}")
            )
        if isinstance(item, HTTPError):
            status = getattr(item, "status", None)
            if status in (401, 403, 407):
                return AuthenticationRequiredError(
                    item_message(
                        item,
                        "Authentication required to access media "
                        f"(HTTP {status})",
                    )
                )
            if status in (404, 410):
                return MediaUnavailableError(
                    item_message(item, f"Media is not available (HTTP {status})")
                )
            return NetworkError(
                item_message(
                    item, f"Network error while extracting media (HTTP {status})"
                )
            )
        if isinstance(item, TransportError):
            return NetworkError(
                item_message(
                    item, f"Network error while extracting media from {safe_url}"
                )
            )
        if isinstance(item, RequestError):
            return NetworkError(
                item_message(
                    item, f"Network error while extracting media from {safe_url}"
                )
            )
        if isinstance(
            item,
            (TimeoutError, ConnectionError, socket.gaierror, ssl.SSLError),
        ):
            return NetworkError(
                item_message(
                    item, f"Network error while extracting media from {safe_url}"
                )
            )

    if any(pattern in analysis for pattern in _INVALID_URL_PATTERNS):
        return InvalidURLError(primary or f"Invalid media URL: {safe_url}")

    if any(pattern in analysis for pattern in _UNSUPPORTED_URL_PATTERNS):
        return UnsupportedURLError(
            primary or f"Unsupported media URL: {safe_url}"
        )

    if any(pattern in analysis for pattern in _AUTH_PATTERNS):
        return AuthenticationRequiredError(
            primary
            or f"Authentication or access permission is required for {safe_url}"
        )

    if any(pattern in analysis for pattern in _UNAVAILABLE_PATTERNS):
        return MediaUnavailableError(
            primary or f"Media is unavailable at {safe_url}"
        )

    if any(pattern in analysis for pattern in _NETWORK_PATTERNS):
        return NetworkError(
            primary or f"Network error while extracting media from {safe_url}"
        )

    if primary:
        return ExtractionError(f"Media extraction failed: {primary}")
    return ExtractionError(f"Media extraction failed for {safe_url}")


def extract_media(
    url: str,
    *,
    socket_timeout: float | None = DEFAULT_SOCKET_TIMEOUT,
    proxy: str | None = None,
) -> ExtractionResult:
    """Extract metadata and available formats for a media URL using yt-dlp.

    Extraction is metadata-only: yt-dlp is never asked to download media.
    The returned formats are normalized :class:`~mediaforge_cli.formats.MediaFormat`
    instances and can be passed directly to the format selection functions.

    Playlists and other multi-item results are rejected with
    :class:`UnsupportedURLError` because mediaforge-cli currently handles single
    media items. Missing or malformed format information raises
    :class:`ExtractionError`.

    Args:
        url: An HTTP or HTTPS media URL supported by yt-dlp.
        socket_timeout: Positive network timeout in seconds, or ``None`` to
            disable the timeout.
        proxy: Optional explicit proxy URL. By default mediaforge-cli connects
            directly and ignores ambient proxy environment variables so DNS
            resolution and destination IP validation stay under its control.
            An explicit proxy is trusted infrastructure; target hostnames are
            still pre-validated, but proxy-side DNS/connection is outside
            socket pinning.

    Returns:
        An :class:`ExtractionResult` with metadata and available formats.

    Raises:
        InvalidURLError: If the URL is missing, malformed, not HTTP(S), or
            targets a restricted network destination.
        UnsupportedURLError: If the URL is unsupported or resolves to a
            playlist/multi-item result.
        AuthenticationRequiredError: If the source requires authentication,
            cookies, membership, or other access permission.
        MediaUnavailableError: If the media is unavailable, removed,
            geo-restricted, or not currently live.
        NetworkError: If extraction fails due to a network or HTTP error.
        ExtractionError: For incomplete results, invalid extracted format
            data, or other extraction failures.
        MediaForgeError: Other domain errors propagated without wrapping.
        TypeError: If ``socket_timeout`` or ``proxy`` has an invalid type.
        ValueError: If ``socket_timeout`` or ``proxy`` is invalid.
    """
    clean_url = validate_media_url(url)
    timeout = validate_socket_timeout(socket_timeout)
    validated_proxy = validate_proxy_url(proxy)
    options = _build_ydl_options(timeout, validated_proxy)

    try:
        with YoutubeDL(options) as ydl:
            info = ydl.extract_info(clean_url, download=False)
    except MediaForgeError:
        raise
    except Exception as exc:
        raise _classify_extraction_error(exc, clean_url) from exc

    return _build_result(info, clean_url)
