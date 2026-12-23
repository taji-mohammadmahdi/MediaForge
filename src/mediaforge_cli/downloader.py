"""Media download engine for mediaforge-cli.

The download engine connects the normalized extraction and format-selection
representations to yt-dlp's actual download machinery. Selected formats are
downloaded individually: muxed or audio-only selections produce one file, while
a separate video/audio selection produces two independent files that can be
combined losslessly with :func:`mediaforge_cli.ffmpeg.process_download`.
Native HLS formats with an ``mp4``/``m4a`` extension are container-corrected
after download through MediaForge's own lossless, local-protocol-whitelisted
FFmpeg remux path so downloaded container and extension agree. Downloaded
outputs are validated with FFprobe before success is reported. This module
delegates the local remux to :mod:`mediaforge_cli.ffmpeg` and does not render a
terminal progress UI, but it can forward normalized progress snapshots through
an optional callback.
"""

from __future__ import annotations

import errno
import gc
import os
import re
import shutil
import socket
import ssl
import tempfile
import traceback
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from yt_dlp.networking.exceptions import HTTPError, RequestError, TransportError
from yt_dlp.utils import ContentTooShortError, DownloadCancelled

from mediaforge_cli._codecs import canonical_codec
from mediaforge_cli._diagnostics import (
    NETWORK_PATTERNS as _NETWORK_PATTERNS,
    REDIRECT_DETAIL as _REDIRECT_DETAIL,
    REDIRECT_PATTERNS as _REDIRECT_PATTERNS,
    add_cleanup_notes as _add_cleanup_notes,
    clean_message as _clean_message,
    cleanup_error_text as _cleanup_error_text,
    collect_messages as _collect_messages,
    iter_exception_chain as _iter_exception_chain,
    validate_timeout as _validate_timeout,
)
from mediaforge_cli._fsutil import (
    DISK_PATTERNS as _DISK_PATTERNS,
    PERMISSION_PATTERNS as _PERMISSION_PATTERNS,
    numbered_safe_stem as _numbered_safe_stem,
    os_error_kind as _os_error_kind,
    remove_owned_file as _remove_owned_file,
)
from mediaforge_cli._network import SecureYoutubeDL as YoutubeDL
from mediaforge_cli._network import validate_proxy_url
from mediaforge_cli._redact import (
    redact_exception_chain_in_place,
    redact_sensitive_text,
)
from mediaforge_cli.errors import (
    AuthenticationRequiredError,
    DiskSpaceError,
    DownloadError,
    FilenameError,
    FormatUnavailableError,
    InterruptedDownloadError,
    InvalidURLError,
    MediaForgeError,
    MediaUnavailableError,
    NetworkError,
    PermissionDeniedError,
    UnsupportedURLError,
)
from mediaforge_cli.extraction import (
    DEFAULT_SOCKET_TIMEOUT,
    ExtractionResult,
    MediaMetadata,
    validate_media_url,
    validate_socket_timeout,
)
from mediaforge_cli.duration import (
    DEFAULT_METADATA_DRIFT_LIMIT,
    ContainerTimelineCheck,
    DurationCheck,
    DurationExactness,
    DurationReference,
    DurationSource,
    StreamDurationCheck,
)
from mediaforge_cli.filenames import (
    DEFAULT_FILENAME_STEM,
    MAX_FILENAME_BYTES,
    _filename_suffix,
    _stem_byte_budget,
    normalize_extension,
    sanitize_filename,
)
from mediaforge_cli.formats import FormatSelection, MediaFormat
from mediaforge_cli.progress import DownloadProgressCallback, parse_ytdlp_progress
from mediaforge_cli.validation import (
    STREAM_DURATION_TOLERANCE,
    CodecCheck,
    ContainerCheck,
    ContainerProvenance,
    MetadataSource,
    ResolutionCheck,
    StreamPresenceCheck,
    _container_label_recognized,
    _container_labels_compatible,
    _container_metadata_outcome,
    _format_metadata_expectations,
    _inspection_container_label,
    _validate_duration_tolerance,
    find_ffprobe,
    inspect_media,
    validate_media,
)

__all__ = [
    "DownloadResult",
    "DownloadedFile",
    "download_media",
]

_MAX_FILENAME_ATTEMPTS = 1000
_UNKNOWN_EXTENSION_RESERVE_BYTES = 16
_SEPARATE_STEM_RESERVE_BYTES = 64
_FORMAT_TOKEN_MAX_BYTES = 40
_WORKSPACE_PREFIX = ".mediaforge-cli-download-"

_DETECTED_CONTAINER_EXTENSIONS: dict[str, str] = {
    "mp4": "mp4",
    "m4v": "mp4",
    "m4b": "mp4",
    "mov": "mov",
    "m4a": "m4a",
    "mkv": "mkv",
    "matroska": "mkv",
    "webm": "webm",
    "mpegts": "ts",
    "ts": "ts",
    "m2ts": "m2ts",
    "mts": "mts",
    "mp3": "mp3",
    "aac": "aac",
    "ogg": "ogg",
    "oga": "oga",
    "ogv": "ogv",
    "flac": "flac",
    "wav": "wav",
    "flv": "flv",
    "avi": "avi",
}

_URL_IN_TEXT_RE = re.compile(r"https?://\S+", re.IGNORECASE)

_INTERRUPTED_PATTERNS = (
    "interrupted by user",
    "interrupted by the user",
    "download interrupted",
    "download was interrupted",
    "download cancelled",
    "download canceled",
    "download was cancelled",
    "download was canceled",
    "download aborted",
    "cancelled by user",
    "canceled by user",
    "operation cancelled",
    "operation canceled",
    "aborted by user",
    "content too short",
)

_FORMAT_UNAVAILABLE_PATTERNS = (
    "requested format is not available",
    "requested format not available",
    "requested format is unavailable",
    "format is not available",
    "format not available",
    "format is unavailable",
    "no video formats found",
    "no formats found",
    "no video formats available",
    "no audio formats found",
)

_AUTH_PATTERNS = (
    "sign in",
    "log in",
    "login",
    "authentication",
    "authenticate",
    "requires login",
    "cookies",
    "private video",
    "video is private",
    "this video is private",
    "members-only",
    "members only",
    "membership",
    "join this channel",
    "age-restricted",
    "age restricted",
    "not a bot",
    "not a robot",
    "captcha",
    "access denied",
    "unauthorized",
    "forbidden",
    "http error 401",
    "http error 403",
    "http error 407",
    "drm",
    "password",
)

_MEDIA_UNAVAILABLE_PATTERNS = (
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
)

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

_CONTAINER_IDENTIFIER_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789_-")


def _normalize_downloaded_container(value: str) -> str | None:
    """Normalize a downloaded-file container identifier safely.

    Leading dots and surrounding whitespace are tolerated for compatibility
    with extension-like inputs such as ``".mp4"``. Dot-only, path-like,
    whitespace-containing, and otherwise non-identifier values return
    ``None`` instead of being normalized into empty or ambiguous evidence.
    """
    cleaned = value.strip().lower()
    if not cleaned or "/" in cleaned or "\\" in cleaned:
        return None
    normalized = cleaned.lstrip(".")
    if not normalized or not normalized.isascii() or not normalized[0].isalnum():
        return None
    if any(character not in _CONTAINER_IDENTIFIER_CHARS for character in normalized):
        return None
    return normalized


@dataclass(frozen=True, slots=True)
class DownloadedFile:
    """A verified, completely downloaded media file.

    Attributes:
        format: The selected format that was downloaded into the file.
        path: Absolute path to the verified output file.
        size_bytes: Actual size of the downloaded file in bytes.
        container: Actual container label confirmed by FFprobe, when the
            published output container is confirmed.
        container_provenance: How the published container was established.
            ``None`` preserves the legacy behavior for manually constructed
            results whose provenance is unspecified.
    """

    format: MediaFormat
    path: Path
    size_bytes: int
    container: str | None = None
    container_provenance: ContainerProvenance | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.format, MediaFormat):
            raise DownloadError("Downloaded file format must be a MediaFormat instance")
        if not isinstance(self.path, Path):
            raise DownloadError("Downloaded file path must be a pathlib.Path instance")
        if not self.path.is_absolute():
            raise DownloadError(f"Downloaded file path must be absolute: {self.path}")
        if (
            isinstance(self.size_bytes, bool)
            or not isinstance(self.size_bytes, int)
            or self.size_bytes <= 0
        ):
            raise DownloadError("Downloaded file size_bytes must be a positive integer")
        if self.container is not None:
            if not isinstance(self.container, str):
                raise DownloadError("Downloaded file container must be a string or None")
            normalized_container = _normalize_downloaded_container(self.container)
            if normalized_container is None:
                raise DownloadError(
                    "Downloaded file container must be a valid container identifier or None"
                )
            if normalized_container != self.container:
                object.__setattr__(self, "container", normalized_container)
        if self.container_provenance is not None:
            if not isinstance(self.container_provenance, ContainerProvenance):
                raise DownloadError(
                    "Downloaded file container_provenance must be a ContainerProvenance or None"
                )
            if (
                self.container_provenance is ContainerProvenance.CONFIRMED
                and self.container is None
            ):
                raise DownloadError(
                    "A confirmed downloaded-file container requires a container label"
                )

    @property
    def is_video(self) -> bool:
        """Whether the downloaded format contains video."""
        return self.format.has_video

    @property
    def is_audio(self) -> bool:
        """Whether the downloaded format contains audio."""
        return self.format.has_audio


@dataclass(frozen=True, slots=True)
class DownloadResult:
    """Result of a completed download operation.

    A result is only returned after every selected format has been downloaded
    and verified as a non-empty regular file without remaining partial-download
    sidecars. Failures raise domain errors instead of returning a result.

    Attributes:
        metadata: Metadata from the extraction result used for this download.
        selection: The format selection that was downloaded.
        output_dir: Absolute destination directory containing the outputs.
        files: Verified downloaded files in selection order (video, then audio).
        completed: Whether the download operation completed successfully.
        duration_checks: Duration comparisons performed for the downloaded
            files, in selection order. Under the default policy an
            approximate reference difference is accepted and reported as
            metadata drift; exact references and strict duration mode
            mismatches raise before a result is returned.
        stream_checks: Video/audio duration diagnostics recorded for the
            downloaded files, in selection order. A check whose outcome is
            :attr:`StreamDurationOutcome.DIFFERENT` records that the file's
            streams differ in duration; it is informational unless strict
            stream-duration validation was requested.
        container_timeline_checks: Container-duration versus stream-timeline
            diagnostics recorded for the downloaded files, in selection
            order. Discrepancies are diagnostic by default and do not
            prevent publication.
        duration_references: Exact duration references selected for the
            downloaded files, in selection order. Preserved so no-op
            processing revalidates against the same reference provenance
            instead of reconstructing a different metadata reference.
        resolution_checks: Diagnostic comparisons of extractor-derived
            expected dimensions with actual FFprobe dimensions, in selection
            order. Differences or unavailable evidence never fail a default
            download; explicit and source-measured validation remain fatal
            in their own paths.
        codec_checks: Diagnostic comparisons of extractor-derived codec
            names with actual FFprobe codec names, in selection order.
            Equivalent aliases are normalized; differences or unverifiable
            extractor codec evidence never fail a default download.
        stream_presence_checks: Diagnostic comparisons of extractor-derived
            video/audio stream presence with actual FFprobe stream presence,
            in selection order. Differences or uncertain extractor codec
            evidence never fail a default download.
        container_checks: Diagnostic comparisons of extractor container
            metadata (``format.ext``) with the container detected from each
            downloaded artifact by FFprobe, in selection order. A
            disagreement or unavailable actual container never fails a
            default download; it is reported instead.
    """

    metadata: MediaMetadata
    selection: FormatSelection
    output_dir: Path
    files: tuple[DownloadedFile, ...]
    completed: bool = True
    duration_checks: tuple[DurationCheck, ...] = ()
    stream_checks: tuple[StreamDurationCheck, ...] = ()
    container_timeline_checks: tuple[ContainerTimelineCheck, ...] = ()
    duration_references: tuple[DurationReference, ...] = ()
    resolution_checks: tuple[ResolutionCheck, ...] = ()
    codec_checks: tuple[CodecCheck, ...] = ()
    stream_presence_checks: tuple[StreamPresenceCheck, ...] = ()
    container_checks: tuple[ContainerCheck, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.metadata, MediaMetadata):
            raise DownloadError("Download result metadata must be a MediaMetadata instance")
        if not isinstance(self.selection, FormatSelection):
            raise DownloadError("Download result selection must be a FormatSelection instance")
        if not isinstance(self.output_dir, Path):
            raise DownloadError("Download result output_dir must be a pathlib.Path instance")
        if not self.output_dir.is_absolute():
            raise DownloadError(f"Download result output_dir must be absolute: {self.output_dir}")
        if not isinstance(self.files, tuple):
            raise DownloadError("Download result files must be a tuple of DownloadedFile instances")
        for item in self.files:
            if not isinstance(item, DownloadedFile):
                raise DownloadError("Download result files must contain DownloadedFile instances")
            if item.path.parent != self.output_dir:
                raise DownloadError(
                    f"Downloaded file is outside the result output directory: {item.path}"
                )
        if not isinstance(self.completed, bool):
            raise DownloadError("Download result completed must be a boolean")
        if not isinstance(self.duration_checks, tuple):
            raise DownloadError("Download result duration_checks must be a tuple")
        for check in self.duration_checks:
            if not isinstance(check, DurationCheck):
                raise DownloadError(
                    "Download result duration_checks must contain DurationCheck instances"
                )
        if not isinstance(self.stream_checks, tuple):
            raise DownloadError("Download result stream_checks must be a tuple")
        for check in self.stream_checks:
            if not isinstance(check, StreamDurationCheck):
                raise DownloadError(
                    "Download result stream_checks must contain StreamDurationCheck instances"
                )
        if not isinstance(self.container_timeline_checks, tuple):
            raise DownloadError("Download result container_timeline_checks must be a tuple")
        for check in self.container_timeline_checks:
            if not isinstance(check, ContainerTimelineCheck):
                raise DownloadError(
                    "Download result container_timeline_checks must contain "
                    "ContainerTimelineCheck instances"
                )
        if not isinstance(self.duration_references, tuple):
            raise DownloadError("Download result duration_references must be a tuple")
        for reference in self.duration_references:
            if not isinstance(reference, DurationReference):
                raise DownloadError(
                    "Download result duration_references must contain DurationReference instances"
                )
        if not isinstance(self.resolution_checks, tuple):
            raise DownloadError("Download result resolution_checks must be a tuple")
        for check in self.resolution_checks:
            if not isinstance(check, ResolutionCheck):
                raise DownloadError(
                    "Download result resolution_checks must contain ResolutionCheck instances"
                )
        if not isinstance(self.codec_checks, tuple):
            raise DownloadError("Download result codec_checks must be a tuple")
        for check in self.codec_checks:
            if not isinstance(check, CodecCheck):
                raise DownloadError(
                    "Download result codec_checks must contain CodecCheck instances"
                )
        if not isinstance(self.stream_presence_checks, tuple):
            raise DownloadError("Download result stream_presence_checks must be a tuple")
        for check in self.stream_presence_checks:
            if not isinstance(check, StreamPresenceCheck):
                raise DownloadError(
                    "Download result stream_presence_checks must contain "
                    "StreamPresenceCheck instances"
                )
        if not isinstance(self.container_checks, tuple):
            raise DownloadError("Download result container_checks must be a tuple")
        for check in self.container_checks:
            if not isinstance(check, ContainerCheck):
                raise DownloadError(
                    "Download result container_checks must contain ContainerCheck instances"
                )

    @property
    def paths(self) -> tuple[Path, ...]:
        """Paths of all verified downloaded files."""
        return tuple(item.path for item in self.files)

    @property
    def primary_path(self) -> Path:
        """Path of the first downloaded file."""
        return self.files[0].path

    @property
    def video_path(self) -> Path | None:
        """Path of the downloaded video file, or ``None`` for audio-only."""
        for item in self.files:
            if item.format.has_video:
                return item.path
        return None

    @property
    def audio_path(self) -> Path | None:
        """Path of a standalone or separate audio file, if one was downloaded."""
        for item in self.files:
            if item.format.has_audio and not item.format.has_video:
                return item.path
        return None

    @property
    def needs_merge(self) -> bool:
        """Whether separate video and audio files still need FFmpeg merging."""
        return self.selection.needs_merge

    @property
    def is_audio_only(self) -> bool:
        """Whether the downloaded selection contains only an audio stream."""
        return self.selection.is_audio_only

    @property
    def total_bytes(self) -> int:
        """Total size of all verified downloaded files in bytes."""
        return sum(item.size_bytes for item in self.files)


@dataclass(frozen=True, slots=True)
class _DownloadPlan:
    format: MediaFormat
    workspace: Path
    output_template: str
    expected_path: Path | None
    artifact_prefix: str
    final_stem: str
    extension: str | None


@dataclass(frozen=True, slots=True)
class _PublicationResolution:
    extension: str | None
    container: str | None
    provenance: ContainerProvenance


class _SilentLogger:
    """yt-dlp logger that suppresses direct console output."""

    def debug(self, message: str) -> None:
        """Ignore debug messages."""

    def info(self, message: str) -> None:
        """Ignore informational messages."""

    def warning(self, message: str) -> None:
        """Ignore warnings."""

    def error(self, message: str) -> None:
        """Ignore direct error output; failures are raised as exceptions."""


def _escape_outtmpl(value: str) -> str:
    return value.replace("%", "%%")


def _entry_prefix_occupied(directory: Path, name: str) -> bool:
    folded_name = unicodedata.normalize("NFC", name).casefold()
    folded_prefix = f"{folded_name}."
    try:
        for entry in directory.iterdir():
            if (
                entry.name.startswith(_WORKSPACE_PREFIX)
                and entry.is_dir()
                and not entry.is_symlink()
            ):
                continue
            folded_entry = unicodedata.normalize("NFC", entry.name).casefold()
            if folded_entry == folded_name or folded_entry.startswith(folded_prefix):
                return True
    except PermissionError as exc:
        raise PermissionDeniedError(
            f"Unable to inspect output directory {directory}: {exc}"
        ) from exc
    except OSError as exc:
        raise _filesystem_error(exc, f"Unable to inspect output directory {directory}") from exc
    return False


def _create_download_workspace(directory: Path) -> Path:
    try:
        raw_path = tempfile.mkdtemp(
            prefix=_WORKSPACE_PREFIX,
            dir=str(directory),
        )
    except OSError as exc:
        raise _filesystem_error(
            exc, f"Unable to create temporary download workspace in {directory}"
        ) from exc
    return Path(raw_path)


def _create_plan_workspace(workspace: Path, index: int) -> Path:
    plan_workspace = workspace / f"format-{index}"
    try:
        plan_workspace.mkdir()
    except OSError as exc:
        raise _filesystem_error(
            exc,
            f"Unable to prepare temporary download workspace {plan_workspace}",
        ) from exc
    return plan_workspace


def _base_stem(extraction: ExtractionResult, filename_stem: str | None) -> str:
    if filename_stem is not None:
        candidate = filename_stem
    else:
        title = extraction.metadata.title
        identifier = extraction.metadata.id
        if isinstance(title, str) and title.strip():
            candidate = title
        elif isinstance(identifier, str) and identifier.strip():
            candidate = identifier
        else:
            candidate = DEFAULT_FILENAME_STEM
    if not candidate.strip():
        return DEFAULT_FILENAME_STEM
    return candidate


def _stream_stem(base_stem: str, fmt: MediaFormat, *, separate: bool) -> str:
    if not separate:
        return base_stem
    format_token = sanitize_filename(
        f"f{fmt.format_id}",
        fallback="format",
        max_bytes=_FORMAT_TOKEN_MAX_BYTES,
    )
    max_base_bytes = MAX_FILENAME_BYTES - _SEPARATE_STEM_RESERVE_BYTES
    safe_base = sanitize_filename(
        base_stem,
        fallback=DEFAULT_FILENAME_STEM,
        max_bytes=max_base_bytes,
    )
    return f"{safe_base}.{format_token}"


def _build_download_plans(
    extraction: ExtractionResult,
    selection: FormatSelection,
    workspace: Path,
    filename_stem: str | None,
) -> tuple[_DownloadPlan, ...]:
    selected_formats = selection.formats
    separate = len(selected_formats) > 1
    base_stem = _base_stem(extraction, filename_stem)
    plans: list[_DownloadPlan] = []

    for index, fmt in enumerate(selected_formats):
        plan_workspace = _create_plan_workspace(workspace, index)
        stem = _stream_stem(base_stem, fmt, separate=separate)
        normalized_extension, suffix = _filename_suffix(fmt.ext)
        if normalized_extension:
            max_stem_bytes = _stem_byte_budget(suffix, MAX_FILENAME_BYTES)
            if max_stem_bytes <= 0:
                raise FilenameError(
                    f"Extension {suffix!r} leaves no room for a filename "
                    f"within {MAX_FILENAME_BYTES} bytes."
                )
            safe_stem = _numbered_safe_stem(stem, 0, max_stem_bytes)
            if safe_stem is None:
                raise FilenameError(f"Could not generate a safe filename for {stem!r}.")
            expected_path = plan_workspace / f"{safe_stem}{suffix}"
            plans.append(
                _DownloadPlan(
                    format=fmt,
                    workspace=plan_workspace,
                    output_template=_escape_outtmpl(str(expected_path)),
                    expected_path=expected_path,
                    artifact_prefix=expected_path.name,
                    final_stem=stem,
                    extension=normalized_extension,
                )
            )
        else:
            max_stem_bytes = MAX_FILENAME_BYTES - _UNKNOWN_EXTENSION_RESERVE_BYTES
            safe_stem = _numbered_safe_stem(stem, 0, max_stem_bytes)
            if safe_stem is None:
                raise FilenameError(f"Could not generate a safe filename for {stem!r}.")
            escaped_prefix = _escape_outtmpl(str(plan_workspace / safe_stem))
            plans.append(
                _DownloadPlan(
                    format=fmt,
                    workspace=plan_workspace,
                    output_template=f"{escaped_prefix}.%(ext)s",
                    expected_path=None,
                    artifact_prefix=f"{safe_stem}.",
                    final_stem=stem,
                    extension=None,
                )
            )
    return tuple(plans)


def _filesystem_error(exc: OSError, context: str) -> MediaForgeError:
    redact_exception_chain_in_place(exc)
    detail = _clean_message(str(exc)) or type(exc).__name__
    message = f"{context}: {detail}"
    kind = _os_error_kind(exc)
    if kind is DiskSpaceError:
        return DiskSpaceError(message)
    if kind is PermissionDeniedError:
        return PermissionDeniedError(message)
    return DownloadError(message)


def _prepare_output_directory(directory: Path) -> None:
    try:
        if directory.exists():
            if not directory.is_dir():
                raise DownloadError(f"Output path is not a directory: {directory}")
        else:
            directory.mkdir(parents=True, exist_ok=True)
    except MediaForgeError:
        raise
    except OSError as exc:
        raise _filesystem_error(exc, f"Unable to prepare output directory {directory}") from exc

    if not os.access(directory, os.W_OK | os.X_OK):
        raise PermissionDeniedError(f"Output directory is not writable: {directory}")


def _check_disk_space(directory: Path, selection: FormatSelection) -> None:
    """Reject only when known exact selected sizes exceed free space.

    ``MediaFormat.filesize`` is a known exact byte count and remains a hard
    preflight requirement. ``filesize_approx`` is an extractor estimate, so
    an approximate-only selection is not treated as proof that a download
    cannot fit; filesystem out-of-space errors during the transfer are still
    classified as ``DiskSpaceError``.
    """
    required = 0
    for fmt in selection.formats:
        if fmt.filesize is not None:
            required += fmt.filesize
    if required <= 0:
        return

    try:
        usage = shutil.disk_usage(directory)
    except OSError as exc:
        raise _filesystem_error(exc, f"Unable to check free disk space in {directory}") from exc
    if required > usage.free:
        raise DiskSpaceError(
            f"Insufficient disk space in {directory}: selected formats require "
            f"at least {required} bytes but only {usage.free} bytes are free"
        )


def _validate_selection_against_extraction(
    extraction: ExtractionResult, selection: FormatSelection
) -> None:
    available: dict[str, MediaFormat] = {}
    for fmt in extraction.formats:
        available.setdefault(fmt.format_id, fmt)

    for selected in selection.formats:
        canonical = available.get(selected.format_id)
        if canonical is None or canonical != selected:
            raise FormatUnavailableError(
                f"Selected format {selected.format_id!r} is not available in the extraction result"
            )


def _resolve_path(path: Path, context: str) -> Path:
    try:
        try:
            return path.resolve(strict=True)
        except FileNotFoundError:
            return path.resolve()
    except OSError as exc:
        if getattr(exc, "errno", None) == getattr(errno, "ELOOP", -1):
            detail = _clean_message(str(exc)) or "symbolic link loop"
            raise DownloadError(f"{context}: symbolic link loop: {detail}") from exc
        raise _filesystem_error(exc, context) from exc
    except RuntimeError as exc:
        detail = _clean_message(str(exc)) or "symbolic link loop"
        raise DownloadError(f"{context}: symbolic link loop: {detail}") from exc


def _validate_path_arg(output_dir: object) -> Path:
    if not isinstance(output_dir, (str, os.PathLike)):
        raise TypeError("output_dir must be a string or path-like object")
    try:
        path = Path(output_dir).expanduser()
    except TypeError as exc:
        raise TypeError("output_dir must be a string or path-like object") from exc
    return _resolve_path(path, f"Unable to resolve output directory {path}")


def _make_progress_callback_hook(
    callback: DownloadProgressCallback,
) -> Callable[[Mapping[str, Any]], None]:
    def hook(data: Mapping[str, Any]) -> None:
        try:
            event = parse_ytdlp_progress(data)
            if event is not None:
                callback(event)
        except Exception:
            # Progress reporting must never interfere with a download.
            pass

    return hook


def _needs_hls_container_fixup(fmt: object) -> bool:
    """Whether native HLS output needs MediaForge container correction.

    Native HLS downloads concatenate segments into the format's output
    extension. MPEG-TS segments therefore leave an MPEG-TS stream inside an
    ``.mp4``/``.m4a`` file unless MediaForge losslessly remuxes it into the
    selected target container before validation and publication.
    """
    protocol = getattr(fmt, "protocol", None)
    extension = getattr(fmt, "ext", None)
    if not isinstance(protocol, str) or not isinstance(extension, str):
        return False
    normalized_protocol = protocol.strip().lower()
    normalized_extension = extension.strip().lower().lstrip(".")
    return normalized_protocol.startswith("m3u8") and normalized_extension in ("mp4", "m4a")


def _build_download_options(
    plan: _DownloadPlan,
    socket_timeout: float | None,
    progress_hook: Callable[[Mapping[str, Any]], Any] | None,
    progress_callback: DownloadProgressCallback | None = None,
    proxy: str | None = None,
) -> dict[str, Any]:
    options: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": True,
        "skip_download": False,
        "color": "no_color",
        "logger": _SilentLogger(),
        "format": plan.format.format_id,
        "outtmpl": {"default": plan.output_template},
        "overwrites": True,
        "ignoreerrors": False,
        "nopart": False,
        "continuedl": True,
        # yt-dlp's default for skip_unavailable_fragments is True, which turns a
        # permanently failed segment into a "successful" download of a truncated
        # file (and can leave a leftover fragment temporary file behind). Fail
        # the download instead, so an incomplete output is never reported as a
        # complete one.
        "skip_unavailable_fragments": False,
        # yt-dlp's API defaults leave both retry counters at 0 (its CLI uses 10),
        # so a single transient failure fails the whole download. ``retries``
        # covers HTTP transfer failures, including a body shorter than its
        # Content-Length, which is resumed with a Range request where the server
        # supports it; ``fragment_retries`` covers per-fragment errors such as a
        # temporary HTTP error. Both match yt-dlp's own CLI defaults, and a
        # fragment that keeps failing still fails the download once the retries
        # are exhausted.
        "retries": 10,
        "fragment_retries": 10,
        # Keep yt-dlp post-download fixups disabled: MediaForge performs the
        # HLS MPEG-TS container correction itself with explicit local protocol
        # restrictions and configured executable paths.
        "fixup": "never",
        "external_downloader": {"default": "native"},
        "proxy": proxy if proxy is not None else "",
        "writesubtitles": False,
        "writeautomaticsub": False,
        "writeinfojson": False,
        "writethumbnail": False,
        "writedescription": False,
        "writelink": False,
    }
    if socket_timeout is not None:
        options["socket_timeout"] = socket_timeout
    hooks: list[Callable[[Mapping[str, Any]], Any]] = []
    if progress_hook is not None:
        hooks.append(progress_hook)
    if progress_callback is not None:
        hooks.append(_make_progress_callback_hook(progress_callback))
    if hooks:
        options["progress_hooks"] = hooks
    return options


def _analysis_text(message: str) -> str:
    without_urls = _URL_IN_TEXT_RE.sub(" ", message)
    return " ".join(without_urls.split()).lower()


def _pattern_message(
    messages: list[str],
    patterns: tuple[str, ...],
    fallback: str,
) -> str | None:
    for message in messages:
        analysis = _analysis_text(message)
        if any(pattern in analysis for pattern in patterns):
            return message
    return fallback or None


def _classify_download_error(exc: BaseException, url: str) -> MediaForgeError:
    chain = list(_iter_exception_chain(exc))
    redact_exception_chain_in_place(exc)
    messages = _collect_messages(chain)
    primary = messages[0] if messages else ""
    combined_analysis = _analysis_text(" ".join(messages))
    safe_url = redact_sensitive_text(url)

    def item_message(item: BaseException, fallback: str) -> str:
        return _clean_message(str(item)) or fallback

    for item in chain:
        if isinstance(item, DownloadCancelled):
            return InterruptedDownloadError(
                item_message(item, f"Download of {safe_url} was interrupted")
            )
        if isinstance(item, ContentTooShortError):
            return InterruptedDownloadError(
                item_message(item, f"Download of {safe_url} was incomplete")
            )
        if isinstance(item, OSError):
            kind = _os_error_kind(item)
            if kind is DiskSpaceError:
                return DiskSpaceError(item_message(item, f"Insufficient disk space for {safe_url}"))
            if kind is PermissionDeniedError:
                return PermissionDeniedError(
                    item_message(item, f"Permission denied while downloading {safe_url}")
                )
        if isinstance(item, HTTPError):
            status = getattr(item, "status", None)
            if status in (401, 403, 407):
                return AuthenticationRequiredError(
                    item_message(
                        item,
                        f"Authentication required to download media (HTTP {status})",
                    )
                )
            if status in (404, 410):
                return MediaUnavailableError(
                    item_message(item, f"Media is not available (HTTP {status})")
                )
            return NetworkError(
                item_message(item, f"Network error while downloading media (HTTP {status})")
            )
        if isinstance(item, TransportError):
            return NetworkError(item_message(item, f"Network error while downloading {safe_url}"))
        if isinstance(item, RequestError):
            return NetworkError(item_message(item, f"Network error while downloading {safe_url}"))
        if isinstance(
            item,
            (TimeoutError, ConnectionError, socket.gaierror, ssl.SSLError),
        ):
            return NetworkError(item_message(item, f"Network error while downloading {safe_url}"))

    if any(pattern in combined_analysis for pattern in _REDIRECT_PATTERNS):
        reported = _pattern_message(messages, _REDIRECT_PATTERNS, primary) or (
            f"Media is unavailable at {safe_url}"
        )
        return MediaUnavailableError(f"{reported} ({_REDIRECT_DETAIL})")

    category_checks: tuple[tuple[tuple[str, ...], type[MediaForgeError], str], ...] = (
        (
            _INTERRUPTED_PATTERNS,
            InterruptedDownloadError,
            f"Download of {safe_url} was interrupted",
        ),
        (_DISK_PATTERNS, DiskSpaceError, f"Insufficient disk space for {safe_url}"),
        (
            _PERMISSION_PATTERNS,
            PermissionDeniedError,
            f"Permission denied while downloading {safe_url}",
        ),
        (
            _FORMAT_UNAVAILABLE_PATTERNS,
            FormatUnavailableError,
            f"Selected format is unavailable for {safe_url}",
        ),
        (
            _INVALID_URL_PATTERNS,
            InvalidURLError,
            f"Invalid media URL: {safe_url}",
        ),
        (
            _UNSUPPORTED_URL_PATTERNS,
            UnsupportedURLError,
            f"Unsupported media URL: {safe_url}",
        ),
        (
            _AUTH_PATTERNS,
            AuthenticationRequiredError,
            f"Authentication required to download {safe_url}",
        ),
        (
            _MEDIA_UNAVAILABLE_PATTERNS,
            MediaUnavailableError,
            f"Media is unavailable at {safe_url}",
        ),
        (
            _NETWORK_PATTERNS,
            NetworkError,
            f"Network error while downloading {safe_url}",
        ),
    )
    for patterns, error_type, default in category_checks:
        if any(pattern in combined_analysis for pattern in patterns):
            message = _pattern_message(messages, patterns, primary) or default
            return error_type(message)

    if primary:
        return DownloadError(f"Media download failed: {primary}")
    return DownloadError(f"Media download failed for {safe_url}")


def _execute_download(
    url: str,
    plan: _DownloadPlan,
    socket_timeout: float | None,
    progress_hook: Callable[[Mapping[str, Any]], Any] | None,
    progress_callback: DownloadProgressCallback | None,
    proxy: str | None,
) -> Any:
    options = _build_download_options(plan, socket_timeout, progress_hook, progress_callback, proxy)
    try:
        with YoutubeDL(options) as ydl:
            return ydl.extract_info(url, download=True)
    except MediaForgeError:
        raise
    except Exception as exc:
        raise _classify_download_error(exc, url) from exc


def _close_nested_streams(
    value: object,
    seen: set[int],
    depth: int = 0,
) -> None:
    if depth > 3 or id(value) in seen:
        return
    seen.add(id(value))
    if isinstance(value, Mapping):
        stream = value.get("dest_stream")
        close = getattr(stream, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass
        children = value.values()
    elif isinstance(value, (list, tuple)):
        children = value
    else:
        return
    for child in children:
        if isinstance(child, (Mapping, list, tuple)):
            _close_nested_streams(child, seen, depth + 1)


def _release_exception_frames(exc: BaseException) -> None:
    seen_streams: set[int] = set()
    for item in _iter_exception_chain(exc):
        trace = item.__traceback__
        while trace is not None:
            try:
                values = list(trace.tb_frame.f_locals.values())
            except Exception:
                values = []
            for value in values:
                if isinstance(value, (Mapping, list, tuple)):
                    _close_nested_streams(value, seen_streams)
            trace = trace.tb_next
        if item.__traceback__ is not None:
            try:
                traceback.clear_frames(item.__traceback__)
            except Exception:
                pass
    gc.collect()


def _validate_download_info(info: Any, plan: _DownloadPlan) -> None:
    if info is None:
        raise DownloadError("Media downloader returned no information")
    if not isinstance(info, Mapping):
        raise DownloadError("Media downloader returned an unexpected result type")

    selected_id = plan.format.format_id
    requested = info.get("requested_downloads")
    if requested is not None:
        if not isinstance(requested, (list, tuple)) or len(requested) != 1:
            raise DownloadError("Media downloader returned unexpected requested downloads")
        entry = requested[0]
        if not isinstance(entry, Mapping):
            raise DownloadError("Media downloader returned invalid download details")
        actual_id = entry.get("format_id")
    else:
        actual_id = info.get("format_id")

    if actual_id is None:
        raise DownloadError(
            "Media downloader did not identify the downloaded format; "
            f"expected selected format {selected_id!r}"
        )
    if actual_id != selected_id:
        raise DownloadError(
            f"Downloader used format {actual_id!r} instead of selected format {selected_id!r}"
        )


def _candidate_path_from_value(value: Any, directory: Path) -> Path | None:
    if not isinstance(value, (str, os.PathLike)):
        return None
    text = os.fspath(value)
    if not text:
        return None
    candidate = Path(text)
    if not candidate.is_absolute():
        candidate = directory / candidate
    return candidate


def _resolve_downloaded_path(
    info: Mapping[str, Any],
    plan: _DownloadPlan,
) -> Path | None:
    workspace = plan.workspace
    candidates: list[Path | None] = []
    requested = info.get("requested_downloads")
    if isinstance(requested, (list, tuple)):
        for entry in requested:
            if not isinstance(entry, Mapping):
                continue
            for key in ("filepath", "_filename"):
                candidates.append(_candidate_path_from_value(entry.get(key), workspace))
    for key in ("filepath", "_filename"):
        candidates.append(_candidate_path_from_value(info.get(key), workspace))
    if plan.expected_path is not None:
        candidates.append(plan.expected_path)

    for candidate in candidates:
        if candidate is None:
            continue
        if candidate.exists():
            return candidate
        if candidate.is_symlink():
            _resolve_path(
                candidate,
                f"Unable to resolve downloaded file {candidate}",
            )

    if plan.expected_path is None:
        try:
            matches = [
                entry
                for entry in workspace.iterdir()
                if entry.name.startswith(plan.artifact_prefix)
                and entry.is_file()
                and not _is_partial_artifact_name(entry.name)
            ]
        except OSError as exc:
            raise _filesystem_error(
                exc, f"Unable to inspect downloaded files in {workspace}"
            ) from exc
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise DownloadError(
                "Downloader produced multiple ambiguous output files for "
                f"format {plan.format.format_id!r}"
            )
    return None


def _is_partial_artifact_name(name: str) -> bool:
    return name.endswith((".part", ".ytdl", ".temp")) or ".part-" in name


def _has_partial_sidecars(path: Path) -> bool:
    name = path.name
    try:
        for entry in path.parent.iterdir():
            if entry.name.startswith((f"{name}.part", f"{name}.ytdl")):
                return True
    except OSError:
        return False
    return False


def _verify_downloaded_file(
    path: Path | None,
    plan: _DownloadPlan,
) -> DownloadedFile:
    workspace = plan.workspace
    if path is None:
        raise InterruptedDownloadError(
            f"Download did not produce an output file for format {plan.format.format_id!r}"
        )
    if _is_partial_artifact_name(path.name):
        raise InterruptedDownloadError(f"Download produced an incomplete temporary file: {path}")

    resolved = _resolve_path(path, f"Unable to resolve downloaded file {path}")

    if resolved.parent != workspace:
        raise DownloadError(f"Downloader wrote output outside the operation workspace: {path}")
    if path.is_symlink() or not resolved.exists() or not resolved.is_file():
        raise InterruptedDownloadError(f"Download did not produce a complete regular file: {path}")
    if _has_partial_sidecars(resolved):
        raise InterruptedDownloadError(f"Download left partial-download files for: {path}")

    try:
        size = resolved.stat().st_size
    except OSError as exc:
        raise _filesystem_error(exc, f"Unable to inspect downloaded file {resolved}") from exc
    if size <= 0:
        raise InterruptedDownloadError(f"Downloaded file is empty: {resolved}")

    return DownloadedFile(
        format=plan.format,
        path=resolved,
        size_bytes=size,
    )


def _remove_owned_placeholder(path: Path) -> list[OSError]:
    return _remove_owned_file(path)


def _cleanup_workspace(workspace: Path) -> list[OSError]:
    errors: list[OSError] = []
    try:
        if workspace.is_symlink():
            workspace.unlink()
        elif workspace.exists():
            shutil.rmtree(workspace)
    except FileNotFoundError:
        pass
    except OSError as exc:
        errors.append(exc)
    return errors


def _cleanup_error_message(cleanup_errors: list[OSError]) -> str:
    details = "; ".join(_cleanup_error_text(error) for error in cleanup_errors)
    return f"temporary workspace cleanup failed ({details})"


def _rollback_published(published: list[Path]) -> list[OSError]:
    errors: list[OSError] = []
    for path in reversed(published):
        errors.extend(_remove_owned_file(path))
    return errors


def _reserve_destination_path(
    directory: Path,
    stem: str,
    extension: str,
    *,
    unknown_extension: bool,
) -> Path:
    suffix = f".{extension}" if extension else ""
    if unknown_extension:
        reserve_bytes = max(
            len(suffix.encode("utf-8")),
            _UNKNOWN_EXTENSION_RESERVE_BYTES,
        )
    else:
        reserve_bytes = len(suffix.encode("utf-8"))
    max_stem_bytes = MAX_FILENAME_BYTES - reserve_bytes
    if max_stem_bytes <= 0:
        raise FilenameError(
            f"Extension {suffix!r} leaves no room for a filename within {MAX_FILENAME_BYTES} bytes."
        )
    for index in range(_MAX_FILENAME_ATTEMPTS + 1):
        safe_stem = _numbered_safe_stem(stem, index, max_stem_bytes)
        if safe_stem is None:
            continue
        filename = f"{safe_stem}{suffix}"
        candidate = directory / filename
        if unknown_extension:
            if _entry_prefix_occupied(directory, safe_stem):
                continue
        elif os.path.lexists(candidate) or _entry_prefix_occupied(directory, filename):
            continue
        try:
            file_descriptor = os.open(
                candidate,
                os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                0o666,
            )
        except FileExistsError:
            continue
        except OSError as exc:
            raise _filesystem_error(exc, f"Unable to reserve output file {candidate}") from exc
        try:
            os.close(file_descriptor)
        except OSError as exc:
            cleanup_errors = _remove_owned_placeholder(candidate)
            mapped = _filesystem_error(exc, f"Unable to prepare output file {candidate}")
            _add_cleanup_notes(mapped, cleanup_errors)
            raise mapped from exc
        return candidate
    raise FilenameError(
        f"Could not find a unique output filename for {stem!r} after "
        f"{_MAX_FILENAME_ATTEMPTS} attempts."
    )


def _source_file_extension(path: Path) -> str | None:
    raw_extension = path.suffix.lstrip(".")
    if not raw_extension:
        return None
    try:
        return normalize_extension(raw_extension)
    except FilenameError:
        return None


_WEBM_VIDEO_CODECS = frozenset({"vp8", "vp9", "av1"})
_WEBM_AUDIO_CODECS = frozenset({"vorbis", "opus"})


def _inspection_stream_presence(inspection: object, stream: str) -> bool | None:
    direct = getattr(inspection, f"has_{stream}", None)
    if isinstance(direct, bool):
        return direct
    typed = getattr(inspection, f"{stream}_streams", None)
    if isinstance(typed, tuple):
        return bool(typed)
    streams = getattr(inspection, "streams", None)
    if isinstance(streams, tuple):
        for item in streams:
            if stream == "video":
                is_stream = getattr(item, "is_video", None)
                if isinstance(is_stream, bool):
                    if is_stream:
                        return True
                elif getattr(item, "codec_type", None) == "video":
                    return True
            else:
                is_stream = getattr(item, "is_audio", None)
                if isinstance(is_stream, bool):
                    if is_stream:
                        return True
                elif getattr(item, "codec_type", None) == "audio":
                    return True
        return False
    return None


def _stream_codec_name(item: object) -> str | None:
    codec = getattr(item, "codec_name", None)
    if isinstance(codec, str) and codec.strip():
        return codec
    return None


def _inspection_stream_is_relevant(
    item: object,
    stream: str,
    *,
    typed: bool,
) -> bool:
    if stream == "video":
        if getattr(item, "attached_pic", False) is True:
            return False
        is_stream = getattr(item, "is_video", None)
        if isinstance(is_stream, bool):
            return is_stream
    else:
        is_stream = getattr(item, "is_audio", None)
        if isinstance(is_stream, bool):
            return is_stream
    codec_type = getattr(item, "codec_type", None)
    if isinstance(codec_type, str) and codec_type.strip():
        return codec_type.strip().lower() == stream
    return typed


def _inspection_stream_codecs(
    inspection: object,
    stream: str,
) -> tuple[str | None, ...] | None:
    """Return all relevant stream codecs, or ``None`` when not represented.

    Per-stream collections take precedence over raw stream lists so every
    playable stream is checked. Raw collections are filtered to the requested
    media type and exclude non-playable attached artwork.
    """
    typed_streams = getattr(inspection, f"{stream}_streams", None)
    if isinstance(typed_streams, tuple):
        return tuple(
            _stream_codec_name(item)
            for item in typed_streams
            if _inspection_stream_is_relevant(item, stream, typed=True)
        )
    streams = getattr(inspection, "streams", None)
    if isinstance(streams, tuple):
        return tuple(
            _stream_codec_name(item)
            for item in streams
            if _inspection_stream_is_relevant(item, stream, typed=False)
        )
    return None


def _inspection_primary_codec(inspection: object, stream: str) -> str | None:
    value = getattr(inspection, f"{stream}_codec", None)
    if isinstance(value, str) and value.strip():
        return value
    primary = getattr(inspection, f"primary_{stream}_stream", None)
    if primary is not None:
        codec = getattr(primary, "codec_name", None)
        if isinstance(codec, str) and codec.strip():
            return codec
    return None


def _inspection_audio_only(inspection: object) -> bool:
    return (
        _inspection_stream_presence(inspection, "video") is False
        and _inspection_stream_presence(inspection, "audio") is True
    )


def _inspection_webm_compatible(inspection: object) -> bool:
    """Whether every relevant stream uses a WebM-compatible codec.

    Missing, unknown, or unverifiable stream information is treated
    conservatively so an unconfirmed layout is never published as WebM.
    """
    has_video = _inspection_stream_presence(inspection, "video")
    has_audio = _inspection_stream_presence(inspection, "audio")
    if has_video is None or has_audio is None or (not has_video and not has_audio):
        return False
    for stream, present, allowed in (
        ("video", has_video, _WEBM_VIDEO_CODECS),
        ("audio", has_audio, _WEBM_AUDIO_CODECS),
    ):
        codecs = _inspection_stream_codecs(inspection, stream)
        if codecs is None:
            if not present:
                continue
            primary = _inspection_primary_codec(inspection, stream)
            if primary is None or canonical_codec(primary) not in allowed:
                return False
            continue
        if not codecs:
            if present:
                return False
            continue
        for codec in codecs:
            if codec is None or canonical_codec(codec) not in allowed:
                return False
    return True


def _download_publication_resolution(
    plan: _DownloadPlan,
    inspection: object | None,
    source: Path,
) -> _PublicationResolution:
    """Choose a safe destination suffix and record container provenance.

    Extractor ``format.ext`` is metadata, not proof of the downloaded
    container. When FFprobe reliably identifies a recognized actual container,
    that container and the inspected stream layout determine the published
    suffix. A fallback extractor or artifact suffix is used only when the
    actual container cannot be reliably established, and the returned
    provenance prevents that fallback from becoming a fatal no-op container
    expectation.
    """
    expected = plan.extension
    source_extension = _source_file_extension(source)
    fallback_extension = expected if expected is not None else source_extension
    actual = _inspection_container_label(inspection)

    if actual is None or not _container_label_recognized(actual):
        if fallback_extension is not None:
            return _PublicationResolution(
                extension=fallback_extension,
                container=None,
                provenance=ContainerProvenance.FALLBACK,
            )
        return _PublicationResolution(
            extension=None,
            container=None,
            provenance=ContainerProvenance.UNKNOWN,
        )

    canonical_extension = _DETECTED_CONTAINER_EXTENSIONS.get(actual)
    if canonical_extension is None:
        if fallback_extension is not None and _container_labels_compatible(
            fallback_extension, actual
        ):
            return _PublicationResolution(
                extension=fallback_extension,
                container=actual,
                provenance=ContainerProvenance.CONFIRMED,
            )
        return _PublicationResolution(
            extension=None,
            container=actual,
            provenance=ContainerProvenance.CONFIRMED,
        )

    if _container_labels_compatible(actual, "mp4"):
        # Actual MP4-family media containing video must not be published as
        # .m4a. Audio-only MP4 media may keep the specialized .m4a suffix
        # when the extractor or artifact indicated it.
        if _inspection_audio_only(inspection):
            if (
                expected == "m4a"
                or (expected is None and source_extension == "m4a")
                or actual == "m4a"
            ):
                return _PublicationResolution(
                    extension="m4a",
                    container=actual,
                    provenance=ContainerProvenance.CONFIRMED,
                )
        return _PublicationResolution(
            extension="mp4",
            container=actual,
            provenance=ContainerProvenance.CONFIRMED,
        )

    if _container_labels_compatible(actual, "mkv"):
        desired = expected if expected is not None else source_extension
        if actual == "webm":
            video_presence = _inspection_stream_presence(inspection, "video")
            audio_presence = _inspection_stream_presence(inspection, "audio")
            if (video_presence is None and audio_presence is None) or (
                _inspection_webm_compatible(inspection)
            ):
                return _PublicationResolution(
                    extension="webm",
                    container=actual,
                    provenance=ContainerProvenance.CONFIRMED,
                )
            return _PublicationResolution(
                extension="mkv",
                container=actual,
                provenance=ContainerProvenance.CONFIRMED,
            )
        if desired == "webm" and _inspection_webm_compatible(inspection):
            return _PublicationResolution(
                extension="webm",
                container=actual,
                provenance=ContainerProvenance.CONFIRMED,
            )
        return _PublicationResolution(
            extension="mkv",
            container=actual,
            provenance=ContainerProvenance.CONFIRMED,
        )

    return _PublicationResolution(
        extension=canonical_extension,
        container=actual,
        provenance=ContainerProvenance.CONFIRMED,
    )


def _publish_one_download(
    downloaded: DownloadedFile,
    plan: _DownloadPlan,
    directory: Path,
    published: list[Path],
    *,
    resolution: _PublicationResolution,
    unknown_extension: bool,
) -> DownloadedFile:
    source = downloaded.path
    extension = resolution.extension
    candidate = _reserve_destination_path(
        directory,
        plan.final_stem,
        extension or "",
        unknown_extension=unknown_extension or not extension,
    )
    try:
        os.replace(source, candidate)
    except OSError as exc:
        cleanup_errors = _remove_owned_placeholder(candidate)
        mapped = _filesystem_error(exc, f"Unable to publish downloaded output {candidate}")
        _add_cleanup_notes(mapped, cleanup_errors)
        raise mapped from exc
    published.append(candidate)
    return DownloadedFile(
        format=downloaded.format,
        path=candidate,
        size_bytes=downloaded.size_bytes,
        container=resolution.container,
        container_provenance=resolution.provenance,
    )


def _publish_downloads(
    downloaded_files: list[DownloadedFile],
    plans: tuple[_DownloadPlan, ...],
    directory: Path,
    published: list[Path],
    *,
    resolutions: tuple[_PublicationResolution, ...],
    unknown_extensions: tuple[bool, ...],
) -> list[DownloadedFile]:
    return [
        _publish_one_download(
            item,
            plan,
            directory,
            published,
            resolution=resolution,
            unknown_extension=unknown_extension,
        )
        for item, plan, resolution, unknown_extension in zip(
            downloaded_files,
            plans,
            resolutions,
            unknown_extensions,
            strict=True,
        )
    ]


def _duration_reference(
    metadata: MediaMetadata,
    fmt: MediaFormat,
) -> DurationReference | None:
    """Choose the duration reference available for a format.

    A duration reported on the selected format is treated as approximate.
    yt-dlp does not define ``duration`` as a standard format field, and the
    extractors that populate it copy item-level webpage or API metadata onto
    the format rather than measuring the rendition, so it cannot be assumed
    exact. The extractor's item-level duration is also approximate. When
    neither is available no duration expectation is applied at all. Callers
    with a verified exact rendition duration can pass
    :class:`~mediaforge_cli.duration.DurationReference` directly to
    :func:`~mediaforge_cli.validation.validate_media`.
    """
    if fmt.duration is not None:
        return DurationReference(
            fmt.duration,
            source=DurationSource.FORMAT,
            exactness=DurationExactness.APPROXIMATE,
        )
    if metadata.duration is not None:
        return DurationReference(
            metadata.duration,
            source=DurationSource.WEBPAGE,
            exactness=DurationExactness.APPROXIMATE,
        )
    return None


def _format_validation_expectations(metadata: MediaMetadata, fmt: MediaFormat) -> dict[str, Any]:
    expectations: dict[str, Any] = {}
    reference = _duration_reference(metadata, fmt)
    if reference is not None:
        expectations["duration_reference"] = reference
    metadata_expectations = _format_metadata_expectations(fmt)
    if metadata_expectations is not None:
        expectations["metadata_expectations"] = metadata_expectations
    return expectations


def _validate_download_call(
    extraction: object,
    selection: object,
    output_dir: object,
    filename_stem: object,
    socket_timeout: object,
    progress_hook: object,
    progress_callback: object,
    proxy: object,
) -> tuple[
    str,
    float | None,
    Path,
    str | None,
    Callable[[Mapping[str, Any]], Any] | None,
    DownloadProgressCallback | None,
    str | None,
]:
    if not isinstance(extraction, ExtractionResult):
        raise TypeError("extraction must be an ExtractionResult")
    if not isinstance(selection, FormatSelection):
        raise TypeError("selection must be a FormatSelection")
    if filename_stem is not None and not isinstance(filename_stem, str):
        raise TypeError("filename_stem must be a string or None")
    if progress_hook is not None and not callable(progress_hook):
        raise TypeError("progress_hook must be callable or None")
    if progress_callback is not None and not callable(progress_callback):
        raise TypeError("progress_callback must be callable or None")

    directory = _validate_path_arg(output_dir)
    timeout = validate_socket_timeout(socket_timeout)
    validated_proxy = validate_proxy_url(proxy)
    source_url = getattr(
        extraction.metadata,
        "_raw_source_url",
        extraction.metadata.source_url,
    )
    url = validate_media_url(source_url)
    _validate_selection_against_extraction(extraction, selection)
    return (
        url,
        timeout,
        directory,
        filename_stem,
        progress_hook,
        progress_callback,
        validated_proxy,
    )


def download_media(
    extraction: ExtractionResult,
    selection: FormatSelection,
    *,
    output_dir: str | os.PathLike[str] = ".",
    filename_stem: str | None = None,
    socket_timeout: float | None = DEFAULT_SOCKET_TIMEOUT,
    progress_hook: Callable[[Mapping[str, Any]], Any] | None = None,
    progress_callback: DownloadProgressCallback | None = None,
    ffprobe_executable: str | os.PathLike[str] | None = None,
    ffmpeg_executable: str | os.PathLike[str] | None = None,
    process_timeout: float | None = None,
    proxy: str | None = None,
    duration_drift_limit: float = DEFAULT_METADATA_DRIFT_LIMIT,
    strict_duration_drift: bool = False,
    stream_duration_tolerance: float = STREAM_DURATION_TOLERANCE,
    strict_stream_durations: bool = False,
) -> DownloadResult:
    """Download the selected formats using yt-dlp and validate the outputs.

    The selection must have been produced from ``extraction.formats`` (using
    :func:`mediaforge_cli.formats.select_format` or
    :func:`mediaforge_cli.formats.select_formats_by_id`). A single muxed or
    audio-only format is downloaded to one file. A selection containing a
    video-only format and a separate audio-only format is downloaded as two
    independent files; pass the returned :class:`DownloadResult` to
    :func:`mediaforge_cli.ffmpeg.process_download` or use
    :func:`mediaforge_cli.ffmpeg.merge_video_audio` to combine them losslessly.

    Downloads are performed by yt-dlp with the exact selected format IDs in
    a private temporary workspace inside ``output_dir``. Each operation's
    workspace and per-format subworkspaces are unique, so concurrent
    downloads in the same directory have isolated intermediate artifacts.
    Segmented (for example HLS/DASH) downloads never skip a failed fragment:
    a segment that cannot be retrieved fails the download instead of leaving a
    truncated output that would otherwise pass as complete.
    Selected formats are verified in that workspace and then published under
    collision-free names using exclusive destination creation and atomic
    replacement; pre-existing files and stale partial-download sidecars are
    never overwritten, and final output paths are not created until all
    selected formats have been downloaded and validated. Cleanup is scoped to
    the operation's own workspace and published outputs, so one operation
    cannot remove another operation's artifacts. Workspace cleanup failures
    are reported without discarding already-published outputs, or attached as
    exception notes when another failure is already being raised. yt-dlp
    progress callbacks report temporary workspace paths; the returned
    :class:`DownloadResult` paths are final published paths.

    Every output is verified both as a filesystem artifact and with FFprobe
    before the result is returned. At least one playable audio/video stream
    and structural media integrity remain mandatory. The selected format's
    extractor-derived codec names, dimensions, and stream presence are
    compared with final FFprobe output as non-fatal diagnostics; a
    mismatching extractor description does not reject a usable output.
    Likewise, extractor ``format.ext`` is metadata rather than proof of the
    downloaded container: the actual container detected by FFprobe determines
    the safe published suffix whenever possible, and extractor/actual
    container differences are recorded in ``container_checks``. If the
    actual container cannot be verified, the extractor or downloaded-file
    extension is retained conservatively without inventing a container, and
    the check is recorded as unverifiable. Explicit container requirements
    in :func:`validate_media`, merge/remux validation, and source-measured
    remux checks remain strict and fatal. If any structural validation fails
    or an output is missing, empty, partial, or unusable, the operation
    raises a domain error and removes artifacts created by this call.

    Args:
        extraction: Extraction result containing metadata and formats.
        selection: Format selection whose formats are present in ``extraction``.
        output_dir: Destination directory. It is created when necessary and
            resolved to an absolute path.
        filename_stem: Optional raw filename stem. It is sanitized and used
            with the format extension(s); when omitted, metadata title, ID, or
            ``"media"`` is used.
        socket_timeout: Optional positive network timeout in seconds. ``None``
            disables yt-dlp's socket timeout.
        progress_hook: Optional callback passed through unchanged to yt-dlp's
            ``progress_hooks``. No terminal progress display is implemented
            here.
        progress_callback: Optional callback receiving normalized
            :class:`mediaforge_cli.progress.DownloadProgress` snapshots for every
            yt-dlp progress update. Exceptions raised by the callback are
            ignored so progress reporting cannot interfere with the download.
            It may be supplied together with ``progress_hook``.
        ffprobe_executable: Optional FFprobe name or path used to validate all
            downloaded outputs. Defaults to searching for ``"ffprobe"`` on
            ``PATH``.
        ffmpeg_executable: Optional FFmpeg name or path used for the lossless
            local container correction of native HLS MPEG-TS downloads.
            Defaults to searching for ``"ffmpeg"`` on ``PATH``.
        process_timeout: Optional positive finite timeout in seconds applied
            to FFprobe inspection and FFmpeg execution for native HLS
            container correction. ``None`` disables the correction timeout.
        proxy: Optional explicit proxy URL. By default mediaforge-cli connects
            directly and ignores ambient proxy environment variables so DNS
            resolution and destination IP validation stay under its control.
            An explicit proxy is trusted infrastructure; target hostnames are
            still pre-validated, but proxy-side DNS/connection is outside
            socket pinning.
        duration_drift_limit: Non-negative absolute difference limit in
            seconds for approximate duration references such as webpage
            metadata. Defaults to
            :data:`~mediaforge_cli.duration.DEFAULT_METADATA_DRIFT_LIMIT`;
            absolute differences above it are recorded as suspicious drift
            with a warning instead of ordinary drift. It affects diagnostic
            severity only under default settings.
        strict_duration_drift: When ``True``, approximate duration
            differences beyond the configured tolerance raise symmetrically
            for shorter and longer media. Defaults to ``False`` because
            duration differences alone are not proof of corruption.
        stream_duration_tolerance: Non-negative tolerance in seconds for the
            video/audio duration diagnostic. Defaults to one second.
        strict_stream_durations: When ``True``, an audio/video duration
            difference beyond ``stream_duration_tolerance`` raises instead of
            being recorded as a diagnostic. Defaults to ``False`` because
            legitimate audio tails and multi-track media can differ.

    Returns:
        A :class:`DownloadResult` describing verified downloaded files.
        Accepted metadata drift, stream-duration diagnostics,
        container-timeline diagnostics, extractor-derived stream-presence,
        resolution, and codec comparisons, and extractor/actual container
        comparisons are recorded in ``duration_checks``, ``stream_checks``,
        ``container_timeline_checks``, ``stream_presence_checks``,
        ``resolution_checks``, ``codec_checks``, and ``container_checks``.

    Raises:
        TypeError: If an argument has an invalid type.
        ValueError: If ``socket_timeout``, ``process_timeout``, or ``proxy``
            is invalid.
        InvalidURLError: If the extraction source URL is invalid.
        FormatUnavailableError: If the selected formats are not part of the
            extraction result or the downloader reports a missing format.
        PermissionDeniedError: If the destination, output files, or FFprobe
            cannot be accessed or executed.
        DiskSpaceError: If the known exact selected size exceeds free space or
            the filesystem reports an out-of-space error. Approximate
            extractor size estimates do not block a download by themselves.
        FFmpegNotFoundError: If FFprobe cannot be located or started, or if
            FFmpeg cannot be located or started for required HLS container
            correction.
        FFmpegExecutionError: If FFprobe validation or the HLS container
            correction exits unsuccessfully or times out.
        OutputValidationError: If a downloaded file is not valid media or
            fails an explicit duration, resolution, or source-measured
            expectation. Extractor-derived stream-presence, resolution,
            codec, and container differences are recorded as diagnostics
            and do not raise by default.
        InterruptedDownloadError: If a download is cancelled, incomplete,
            empty, or leaves partial sidecars.
        AuthenticationRequiredError: If the source requires authentication.
        MediaUnavailableError: If the media is unavailable or removed.
        NetworkError: If a network or HTTP failure occurs.
        DownloadError: For other download or filesystem failures.
        MediaForgeError: Domain errors raised by the downloader are propagated.
    """
    (
        url,
        timeout,
        directory,
        validated_stem,
        validated_hook,
        validated_callback,
        validated_proxy,
    ) = _validate_download_call(
        extraction,
        selection,
        output_dir,
        filename_stem,
        socket_timeout,
        progress_hook,
        progress_callback,
        proxy,
    )
    if ffmpeg_executable is not None and not isinstance(ffmpeg_executable, (str, os.PathLike)):
        raise TypeError("ffmpeg_executable must be a string, path-like object, or None")
    validated_process_timeout = _validate_timeout(process_timeout)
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
    ffprobe_path = find_ffprobe(ffprobe_executable)

    _prepare_output_directory(directory)
    _check_disk_space(directory, selection)
    workspace = _create_download_workspace(directory)
    published: list[Path] = []
    try:
        plans = _build_download_plans(
            extraction,
            selection,
            workspace,
            validated_stem,
        )
        downloaded: list[DownloadedFile] = []
        duration_checks: list[DurationCheck] = []
        stream_checks: list[StreamDurationCheck] = []
        container_timeline_checks: list[ContainerTimelineCheck] = []
        duration_references: list[DurationReference] = []
        resolution_checks: list[ResolutionCheck] = []
        codec_checks: list[CodecCheck] = []
        stream_presence_checks: list[StreamPresenceCheck] = []
        container_checks: list[ContainerCheck] = []
        publication_resolutions: list[_PublicationResolution] = []
        unknown_extensions: list[bool] = []
        for plan in plans:
            info = _execute_download(
                url,
                plan,
                timeout,
                validated_hook,
                validated_callback,
                validated_proxy,
            )
            _validate_download_info(info, plan)
            output_path = _resolve_downloaded_path(info, plan)
            downloaded_file = _verify_downloaded_file(output_path, plan)
            if _needs_hls_container_fixup(plan.format):
                source_inspection = inspect_media(
                    downloaded_file.path,
                    ffprobe_executable=ffprobe_path,
                    timeout=validated_process_timeout,
                )
                if source_inspection.container == "mpegts":
                    from mediaforge_cli.ffmpeg import _remux_media_impl

                    audio_codec = (source_inspection.audio_codec or "").strip().lower()
                    extra_input_arguments = (
                        ("-bsf:a", "aac_adtstoasc") if audio_codec == "aac" else ()
                    )
                    corrected = _remux_media_impl(
                        downloaded_file.path,
                        container="mp4",
                        output_dir=plan.workspace,
                        output_stem=plan.expected_path.stem,
                        ffmpeg_executable=ffmpeg_executable,
                        timeout=validated_process_timeout,
                        ffprobe_executable=ffprobe_path,
                        extra_input_arguments=extra_input_arguments,
                    )
                    downloaded_file = _verify_downloaded_file(corrected.path, plan)
            downloaded.append(downloaded_file)
            validation_kwargs: dict[str, Any] = {
                "ffprobe_executable": ffprobe_path,
                "duration_drift_limit": validated_drift_limit,
                "strict_duration_drift": strict_duration_drift,
                "stream_duration_tolerance": validated_stream_tolerance,
                "strict_stream_durations": strict_stream_durations,
                **_format_validation_expectations(extraction.metadata, plan.format),
            }
            if validated_process_timeout is not None:
                validation_kwargs["timeout"] = validated_process_timeout
            validated = validate_media(downloaded_file.path, **validation_kwargs)
            if validated.duration_check is not None:
                duration_checks.append(validated.duration_check)
            reference = validation_kwargs.get("duration_reference")
            if isinstance(reference, DurationReference):
                duration_references.append(reference)
            if validated.stream_check is not None:
                stream_checks.append(validated.stream_check)
            if validated.container_timeline_check is not None:
                container_timeline_checks.append(validated.container_timeline_check)
            resolution_check = getattr(validated, "resolution_check", None)
            if isinstance(resolution_check, ResolutionCheck):
                resolution_checks.append(resolution_check)
            for codec_check in getattr(validated, "codec_checks", ()):
                if isinstance(codec_check, CodecCheck):
                    codec_checks.append(codec_check)
            for presence_check in getattr(validated, "stream_presence_checks", ()):
                if isinstance(presence_check, StreamPresenceCheck):
                    stream_presence_checks.append(presence_check)

            inspection = getattr(validated, "inspection", None)
            if _inspection_container_label(inspection) is None:
                try:
                    inspected = inspect_media(
                        downloaded_file.path,
                        ffprobe_executable=ffprobe_path,
                        timeout=validated_process_timeout,
                    )
                except MediaForgeError:
                    inspected = None
                if inspected is not None:
                    inspection = inspected

            expected_container = (plan.format.ext or "").strip().lower().lstrip(".") or None
            if expected_container is not None:
                container_checks.append(
                    ContainerCheck(
                        expected=expected_container,
                        actual=_inspection_container_label(inspection),
                        source=MetadataSource.FORMAT,
                        outcome=_container_metadata_outcome(
                            expected_container,
                            inspection,
                        ),
                    )
                )
            resolution = _download_publication_resolution(
                plan,
                inspection,
                downloaded_file.path,
            )
            publication_resolutions.append(resolution)
            unknown_extensions.append(plan.extension is None or resolution.extension is None)
        final_files = _publish_downloads(
            downloaded,
            plans,
            directory,
            published,
            resolutions=tuple(publication_resolutions),
            unknown_extensions=tuple(unknown_extensions),
        )
    except BaseException as exc:
        if os.name == "nt":
            _release_exception_frames(exc)
        cleanup_errors = _rollback_published(published)
        cleanup_errors.extend(_cleanup_workspace(workspace))
        _add_cleanup_notes(exc, cleanup_errors)
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        if isinstance(exc, MediaForgeError):
            raise
        if isinstance(exc, Exception):
            classified = _classify_download_error(exc, url)
            _add_cleanup_notes(classified, cleanup_errors)
            raise classified from exc
        raise

    cleanup_errors = _cleanup_workspace(workspace)
    if cleanup_errors:
        message = f"Downloaded outputs were published, but {_cleanup_error_message(cleanup_errors)}"
        raise DownloadError(message) from cleanup_errors[0]

    return DownloadResult(
        metadata=extraction.metadata,
        selection=selection,
        output_dir=directory,
        files=tuple(final_files),
        completed=True,
        duration_checks=tuple(duration_checks),
        stream_checks=tuple(stream_checks),
        container_timeline_checks=tuple(container_timeline_checks),
        duration_references=tuple(duration_references),
        resolution_checks=tuple(resolution_checks),
        codec_checks=tuple(codec_checks),
        stream_presence_checks=tuple(stream_presence_checks),
        container_checks=tuple(container_checks),
    )
