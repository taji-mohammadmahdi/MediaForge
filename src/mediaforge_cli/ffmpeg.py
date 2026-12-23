"""FFmpeg media processing for mediaforge-cli.

This module locates and invokes FFmpeg to combine separately downloaded video
and audio streams and to remux media into a compatible container without
re-encoding. It performs lossless stream copies only, renders no terminal
progress UI, validates every processed output with FFprobe before
publication, and can report normalized processing progress through an
optional callback.
"""

from __future__ import annotations

import math
import os
import shutil
import stat
import subprocess
import tempfile
import threading
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from mediaforge_cli._diagnostics import (
    DEFAULT_MESSAGE_DIAGNOSTIC_LIMIT,
    add_cleanup_notes as _add_cleanup_notes_impl,
    clean_diagnostic as _clean_diagnostic,
    cleanup_error_text as _cleanup_error_text_impl,
    coerce_text as _coerce_text,
    strip_ansi,
    validate_timeout as _validate_timeout,
)
from mediaforge_cli._fsutil import (
    DISK_PATTERNS as _DISK_PATTERNS,
    PERMISSION_PATTERNS as _PERMISSION_PATTERNS,
    numbered_safe_stem as _numbered_safe_stem,
    os_error_kind as _os_error_kind,
    remove_owned_file as _remove_owned_file,
)
from mediaforge_cli._redact import redact_exception_chain_in_place
from mediaforge_cli._subprocess import (
    BoundedTextBuffer,
    DEFAULT_DIAGNOSTIC_LIMIT,
    LOCAL_MEDIA_PROTOCOL_WHITELIST,
    drain_text_stream,
    iter_bounded_lines,
    run_bounded_subprocess,
    terminate_process_tree,
)
from mediaforge_cli.downloader import DownloadedFile, DownloadResult, _duration_reference
from mediaforge_cli.duration import (
    DEFAULT_METADATA_DRIFT_LIMIT,
    ContainerTimelineCheck,
    DurationCheck,
    StreamDurationCheck,
)
from mediaforge_cli.errors import (
    DiskSpaceError,
    FFmpegError,
    FFmpegExecutionError,
    FFmpegNotFoundError,
    FilenameError,
    MediaForgeError,
    OutputValidationError,
    PermissionDeniedError,
)
from mediaforge_cli.filenames import (
    MAX_FILENAME_BYTES,
    _stem_byte_budget,
    sanitize_filename,
)
from mediaforge_cli.formats import FormatSelection, MediaFormat
from mediaforge_cli.progress import (
    FFmpegProgressParser,
    ProcessingProgress,
    ProcessingProgressCallback,
)
from mediaforge_cli.validation import (
    STREAM_DURATION_TOLERANCE,
    CodecCheck,
    ContainerProvenance,
    ResolutionCheck,
    StreamPresenceCheck,
    ValidatedMedia,
    _container_label_recognized,
    _container_labels_compatible,
    _format_metadata_expectations,
    _inspection_container_label,
    _merge_metadata_expectations,
    _validate_duration_tolerance,
    inspect_media,
    validate_media,
)

__all__ = [
    "ProcessedMedia",
    "find_ffmpeg",
    "merge_video_audio",
    "process_download",
    "remux_media",
    "select_container",
]

ProcessingOperation = Literal["merge", "remux", "none"]

_MAX_FILENAME_ATTEMPTS = 1000
_FORMAT_TOKEN_MAX_BYTES = 40
_TRANSIENT_OUTPUT_PREFIX = ".mediaforge-cli-"
_PUBLICATION_STAGING_PREFIX = ".mediaforge-cli-stage-"

_SUPPORTED_CONTAINERS = frozenset({"mp4", "mkv"})
_MP4_VIDEO_CODECS = frozenset(
    {"avc1", "avc3", "h264", "hev1", "hvc1", "hevc", "av01", "av1", "mp4v"}
)
_MP4_AUDIO_CODECS = frozenset({"aac", "mp4a", "mp3"})
_MP4_FILE_EXTENSIONS = frozenset({"mp4", "m4v", "mov", "m4a", "aac", "mp3"})

_FFMPEG_BASE_ARGUMENTS = (
    "-hide_banner",
    "-nostats",
    "-nostdin",
    "-loglevel",
    "error",
    "-y",
)


@dataclass(frozen=True, slots=True)
class ProcessedMedia:
    """Result of a completed FFmpeg processing operation.

    Attributes:
        path: Absolute path to the final processed media file. For a no-op
            result, this is the existing downloaded file.
        container: Container reported for the result. Merge and remux outputs
            report their validated target container. A no-op with
            ``CONFIRMED`` provenance reports the confirmed actual container; a
            no-op with ``FALLBACK`` or ``UNKNOWN`` provenance and an explicit
            container target reports the inspected actual container when
            available. Legacy ``container_provenance=None`` results and
            no-target fallback no-op results may report the source extension
            for compatibility. ``None`` is used only when a no-op source has
            no extension.
        size_bytes: Size of the resulting media file in bytes.
        operation: ``"merge"`` for combined separate streams, ``"remux"`` for
            container conversion, or ``"none"`` when no processing was needed.
        source_paths: Absolute input paths used to produce the result.
        duration_check: Duration comparison recorded for a validated
            result, or ``None`` when no duration reference was applied.
        stream_check: Video/audio duration diagnostic recorded for the
            validated output, or ``None`` when both durations were not
            reported.
        container_timeline_check: Container-duration versus stream-timeline
            diagnostic recorded for the validated output, or ``None`` when
            timing metadata was unavailable.
        resolution_check: Diagnostic comparison of extractor-derived expected
            dimensions with actual dimensions of the processed output, or
            ``None`` when no extractor dimension expectation applied.
        codec_checks: Diagnostic comparisons of extractor-derived codec
            names with actual codec names of the processed output. Equivalent
            aliases are normalized; differences or unverifiable extractor
            codec evidence never fail a default processing step.
        stream_presence_checks: Diagnostic comparisons of extractor-derived
            stream presence with actual FFprobe stream presence in the
            processed output. Differences or uncertain extractor codec
            evidence never fail a default processing step.
    """

    path: Path
    container: str | None
    size_bytes: int
    operation: ProcessingOperation
    source_paths: tuple[Path, ...]
    duration_check: DurationCheck | None = None
    stream_check: StreamDurationCheck | None = None
    container_timeline_check: ContainerTimelineCheck | None = None
    resolution_check: ResolutionCheck | None = None
    codec_checks: tuple[CodecCheck, ...] = ()
    stream_presence_checks: tuple[StreamPresenceCheck, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.path, Path) or not self.path.is_absolute():
            raise FFmpegError("Processed media path must be an absolute pathlib.Path")
        if self.container is not None:
            if not isinstance(self.container, str) or not self.container.strip():
                raise FFmpegError("Processed media container must be a non-empty string or None")
        if (
            isinstance(self.size_bytes, bool)
            or not isinstance(self.size_bytes, int)
            or self.size_bytes <= 0
        ):
            raise FFmpegError("Processed media size_bytes must be a positive integer")
        if self.operation not in ("merge", "remux", "none"):
            raise FFmpegError("Processed media operation must be 'merge', 'remux', or 'none'")
        if not isinstance(self.source_paths, tuple) or not self.source_paths:
            raise FFmpegError("Processed media source_paths must be a non-empty tuple")
        for source in self.source_paths:
            if not isinstance(source, Path) or not source.is_absolute():
                raise FFmpegError(
                    "Processed media source paths must be absolute pathlib.Path instances"
                )
        if self.duration_check is not None and not isinstance(self.duration_check, DurationCheck):
            raise FFmpegError("Processed media duration_check must be a DurationCheck or None")
        if self.stream_check is not None and not isinstance(self.stream_check, StreamDurationCheck):
            raise FFmpegError("Processed media stream_check must be a StreamDurationCheck or None")
        if self.container_timeline_check is not None and not isinstance(
            self.container_timeline_check, ContainerTimelineCheck
        ):
            raise FFmpegError(
                "Processed media container_timeline_check must be a ContainerTimelineCheck or None"
            )
        if self.resolution_check is not None and not isinstance(
            self.resolution_check, ResolutionCheck
        ):
            raise FFmpegError("Processed media resolution_check must be a ResolutionCheck or None")
        if not isinstance(self.codec_checks, tuple):
            raise FFmpegError("Processed media codec_checks must be a tuple")
        for check in self.codec_checks:
            if not isinstance(check, CodecCheck):
                raise FFmpegError("Processed media codec_checks must contain CodecCheck instances")
        if not isinstance(self.stream_presence_checks, tuple):
            raise FFmpegError("Processed media stream_presence_checks must be a tuple")
        for check in self.stream_presence_checks:
            if not isinstance(check, StreamPresenceCheck):
                raise FFmpegError(
                    "Processed media stream_presence_checks must contain "
                    "StreamPresenceCheck instances"
                )


def find_ffmpeg(
    executable: str | os.PathLike[str] | None = None,
) -> Path:
    """Locate a usable FFmpeg executable.

    Args:
        executable: Optional executable name or path. When omitted,
            ``"ffmpeg"`` is searched on ``PATH``.

    Returns:
        Absolute path to the located executable.

    Raises:
        TypeError: If ``executable`` is not a string or path-like object.
        FFmpegNotFoundError: If the executable cannot be found.
    """
    if executable is None:
        requested = "ffmpeg"
    elif isinstance(executable, (str, os.PathLike)):
        requested = os.fspath(executable)
    else:
        raise TypeError("ffmpeg executable must be a string, path-like object, or None")

    if not requested.strip():
        raise FFmpegNotFoundError(
            "FFmpeg executable not found: an empty executable name was supplied"
        )

    located = shutil.which(requested)
    if located is None:
        raise FFmpegNotFoundError(
            f"FFmpeg executable not found: {requested!r}. Install FFmpeg and "
            "ensure it is available on PATH, or supply an explicit executable "
            "path."
        )

    path = Path(located)
    if not path.is_file():
        raise FFmpegNotFoundError(f"FFmpeg executable not found: {located!r} is not a file")
    return path.resolve()


def _codec_base(codec: str | None) -> str | None:
    if codec is None:
        return None
    normalized = codec.strip().lower()
    if not normalized or normalized == "none":
        return None
    base = normalized.split(".", 1)[0]
    return base or None


def _video_is_mp4_compatible(codec: str | None) -> bool:
    base = _codec_base(codec)
    return base is not None and base in _MP4_VIDEO_CODECS


def _audio_is_mp4_compatible(codec: str | None) -> bool:
    base = _codec_base(codec)
    return base is not None and base in _MP4_AUDIO_CODECS


def select_container(selection: FormatSelection) -> str:
    """Choose a lossless output container for separate video/audio formats.

    MP4 is selected only when both stream codecs are known to be compatible
    with MP4. Matroska (MKV) is selected in every other case so that FFmpeg can
    copy the streams without re-encoding.

    Args:
        selection: A format selection containing both a video-only format and
            a separate audio-only format.

    Returns:
        ``"mp4"`` or ``"mkv"``.

    Raises:
        TypeError: If ``selection`` is not a :class:`FormatSelection`.
        FFmpegError: If the selection does not contain both separate streams.
    """
    if not isinstance(selection, FormatSelection):
        raise TypeError("selection must be a FormatSelection")
    if not selection.needs_merge:
        raise FFmpegError(
            "select_container requires a selection with separate video and audio streams"
        )
    video = selection.video
    audio = selection.audio
    if video is None or audio is None:
        raise FFmpegError("select_container requires both a video format and an audio format")
    if _video_is_mp4_compatible(video.vcodec) and _audio_is_mp4_compatible(audio.acodec):
        return "mp4"
    return "mkv"


def _infer_container_from_paths(video_path: Path, audio_path: Path) -> str:
    video_ext = video_path.suffix.lstrip(".").lower()
    audio_ext = audio_path.suffix.lstrip(".").lower()
    if video_ext in _MP4_FILE_EXTENSIONS and audio_ext in _MP4_FILE_EXTENSIONS:
        return "mp4"
    return "mkv"


def _validate_container(container: object) -> str:
    if not isinstance(container, str):
        raise TypeError("container must be a string")
    normalized = container.strip().lower().lstrip(".")
    if normalized not in _SUPPORTED_CONTAINERS:
        supported = ", ".join(sorted(_SUPPORTED_CONTAINERS))
        raise FFmpegError(
            f"Unsupported output container {container!r}. Supported containers: {supported}."
        )
    return normalized


def _validate_output_stem(output_stem: object) -> str | None:
    if output_stem is not None and not isinstance(output_stem, str):
        raise TypeError("output_stem must be a string or None")
    return output_stem


def _filesystem_error(exc: OSError, context: str) -> MediaForgeError:
    redact_exception_chain_in_place(exc)
    detail = " ".join(_clean_diagnostic(str(exc)).split()) or type(exc).__name__
    message = f"{context}: {detail}"
    kind = _os_error_kind(exc)
    if kind is DiskSpaceError:
        return DiskSpaceError(message)
    if kind is PermissionDeniedError:
        return PermissionDeniedError(message)
    return FFmpegError(message)


def _validate_input_file(raw_path: object, label: str) -> Path:
    if not isinstance(raw_path, (str, os.PathLike)):
        raise TypeError(f"{label} must be a string or path-like object")
    try:
        path = Path(raw_path).expanduser().resolve()
    except (OSError, RuntimeError, TypeError) as exc:
        if isinstance(exc, TypeError):
            raise TypeError(f"{label} must be a string or path-like object") from exc
        raise FFmpegError(f"Unable to resolve input media path {raw_path!r}: {exc}") from exc

    if not path.exists():
        raise FFmpegError(f"Input media file does not exist: {path}")
    if not path.is_file():
        raise FFmpegError(f"Input media path is not a regular file: {path}")
    if not os.access(path, os.R_OK):
        raise PermissionDeniedError(f"Input media file is not readable: {path}")
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise _filesystem_error(exc, f"Unable to inspect input media file {path}") from exc
    if size <= 0:
        raise FFmpegError(f"Input media file is empty: {path}")
    return path


def _resolve_output_directory(output_dir: object, default_directory: Path) -> Path:
    if output_dir is None:
        return default_directory
    if not isinstance(output_dir, (str, os.PathLike)):
        raise TypeError("output_dir must be a string or path-like object")
    try:
        return Path(output_dir).expanduser().resolve()
    except (OSError, RuntimeError, TypeError) as exc:
        if isinstance(exc, TypeError):
            raise TypeError("output_dir must be a string or path-like object") from exc
        raise FFmpegError(f"Unable to resolve output directory {output_dir!r}: {exc}") from exc


def _prepare_output_directory(directory: Path) -> None:
    try:
        if directory.exists():
            if not directory.is_dir():
                raise FFmpegError(f"Output path is not a directory: {directory}")
        else:
            directory.mkdir(parents=True, exist_ok=True)
    except MediaForgeError:
        raise
    except OSError as exc:
        raise _filesystem_error(exc, f"Unable to prepare output directory {directory}") from exc

    if not os.access(directory, os.W_OK | os.X_OK):
        raise PermissionDeniedError(f"Output directory is not writable: {directory}")


def _entry_name_occupied(directory: Path, name: str) -> bool:
    folded_name = unicodedata.normalize("NFC", name).casefold()
    folded_prefix = f"{folded_name}."
    try:
        for entry in directory.iterdir():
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


def _unlink_best_effort(path: Path) -> None:
    try:
        if path.is_file() or path.is_symlink():
            path.unlink(missing_ok=True)
    except OSError:
        pass


def _remove_owned_tree(path: Path) -> list[OSError]:
    errors: list[OSError] = []
    try:
        if path.is_symlink():
            path.unlink()
        elif path.exists():
            shutil.rmtree(path)
    except FileNotFoundError:
        pass
    except OSError as exc:
        errors.append(exc)
    return errors


@dataclass(frozen=True, slots=True)
class _TempWorkspace:
    root: Path
    workspace: Path


def _cleanup_temp_workspace(workspace: _TempWorkspace) -> list[OSError]:
    return _remove_owned_tree(workspace.root)


def _cleanup_error_text(error: BaseException) -> str:
    return _cleanup_error_text_impl(
        error,
        diagnostic_limit=DEFAULT_MESSAGE_DIAGNOSTIC_LIMIT,
    )


def _add_cleanup_notes(exc: BaseException, cleanup_errors: list[OSError]) -> None:
    _add_cleanup_notes_impl(
        exc,
        cleanup_errors,
        diagnostic_limit=DEFAULT_MESSAGE_DIAGNOSTIC_LIMIT,
    )


def _cleanup_details(cleanup_errors: list[OSError]) -> str:
    return "; ".join(_cleanup_error_text(error) for error in cleanup_errors)


def _remove_sources(paths: Sequence[Path], protected: Path) -> None:
    for path in paths:
        if path != protected:
            _unlink_best_effort(path)


def _trusted_temp_base() -> Path:
    try:
        base = Path(tempfile.gettempdir()).resolve()
    except OSError as exc:
        raise _filesystem_error(exc, "Unable to resolve temporary output base directory") from exc
    if os.name == "nt":
        return base
    try:
        info = base.stat()
    except OSError as exc:
        raise _filesystem_error(
            exc, f"Unable to inspect temporary output base directory {base}"
        ) from exc
    if not stat.S_ISDIR(info.st_mode):
        raise PermissionDeniedError(f"Temporary output base is not a directory: {base}")
    if not os.access(base, os.W_OK | os.X_OK):
        raise PermissionDeniedError(f"Temporary output base directory is not writable: {base}")
    euid_getter = getattr(os, "geteuid", None)
    if euid_getter is not None:
        euid = euid_getter()
        mode = stat.S_IMODE(info.st_mode)
        sticky = bool(mode & stat.S_ISVTX)
        if info.st_uid == euid:
            protected = (mode & 0o022) == 0 or sticky
        else:
            protected = info.st_uid == 0 and sticky
        if not protected:
            raise PermissionDeniedError(
                f"Temporary output base directory {base} is not protected "
                "from other users by ownership, permissions, or sticky bit"
            )
    return base


def _verify_private_directory(path: Path) -> None:
    try:
        info = os.lstat(path)
    except OSError as exc:
        raise _filesystem_error(
            exc, f"Unable to inspect temporary output directory {path}"
        ) from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise FFmpegError(f"Temporary output path is not a private directory: {path}")
    euid_getter = getattr(os, "geteuid", None)
    if os.name != "nt" and euid_getter is not None:
        if info.st_uid != euid_getter():
            raise PermissionDeniedError(
                f"Temporary output directory is not owned by the current user: {path}"
            )
        if stat.S_IMODE(info.st_mode) & 0o077:
            raise PermissionDeniedError(
                f"Temporary output directory is accessible to other users: {path}"
            )


def _create_private_directory(parent: Path, context: str) -> Path:
    try:
        raw_path = tempfile.mkdtemp(
            prefix=_TRANSIENT_OUTPUT_PREFIX,
            dir=str(parent),
        )
    except OSError as exc:
        raise _filesystem_error(exc, context) from exc

    directory = Path(raw_path)
    try:
        if os.name != "nt":
            try:
                os.chmod(directory, 0o700)
            except OSError as exc:
                raise _filesystem_error(
                    exc,
                    f"Unable to secure temporary output directory {directory}",
                ) from exc
        _verify_private_directory(directory)
    except BaseException as exc:
        cleanup_errors = _remove_owned_tree(directory)
        _add_cleanup_notes(exc, cleanup_errors)
        raise
    return directory


def _create_temp_workspace() -> _TempWorkspace:
    base = _trusted_temp_base()
    root = _create_private_directory(
        base,
        f"Unable to create temporary output directory in {base}",
    )
    try:
        workspace = _create_private_directory(
            root,
            f"Unable to create temporary output workspace in {root}",
        )
    except BaseException as exc:
        cleanup_errors = _remove_owned_tree(root)
        _add_cleanup_notes(exc, cleanup_errors)
        raise
    return _TempWorkspace(root=root, workspace=workspace)


def _create_temp_output(workspace: Path, container: str) -> Path:
    try:
        file_descriptor, raw_path = tempfile.mkstemp(
            prefix=_TRANSIENT_OUTPUT_PREFIX,
            suffix=f".{container}",
            dir=str(workspace),
        )
    except OSError as exc:
        raise _filesystem_error(exc, f"Unable to create temporary output in {workspace}") from exc

    temp_path = Path(raw_path)
    try:
        os.close(file_descriptor)
    except OSError as exc:
        _unlink_best_effort(temp_path)
        raise _filesystem_error(exc, f"Unable to prepare temporary output {temp_path}") from exc
    return temp_path


def _verify_temp_output(temp_path: Path, workspace: Path) -> int:
    if temp_path.parent != workspace:
        raise FFmpegError(
            f"FFmpeg temporary output escaped the operation temporary directory: {temp_path}"
        )
    if temp_path.is_symlink():
        raise FFmpegError(f"FFmpeg produced a symbolic link instead of an output file: {temp_path}")
    try:
        exists = temp_path.exists()
        is_file = temp_path.is_file() if exists else False
    except OSError as exc:
        raise _filesystem_error(exc, f"Unable to inspect FFmpeg output {temp_path}") from exc
    if not exists or not is_file:
        raise FFmpegError(f"FFmpeg completed without producing a regular output file: {temp_path}")
    try:
        size = temp_path.stat().st_size
    except OSError as exc:
        raise _filesystem_error(exc, f"Unable to inspect FFmpeg output {temp_path}") from exc
    if size <= 0:
        raise FFmpegError(
            f"FFmpeg completed without producing a non-empty output file: {temp_path}"
        )
    return size


def _same_filesystem(source: Path, destination: Path) -> bool:
    if os.name == "nt":
        source_drive = os.path.splitdrive(str(source))[0].casefold()
        destination_drive = os.path.splitdrive(str(destination))[0].casefold()
        if source_drive and destination_drive and source_drive != destination_drive:
            return False
    try:
        source_device = os.stat(source).st_dev
        destination_device = os.stat(destination).st_dev
    except OSError as exc:
        raise _filesystem_error(exc, f"Unable to compare filesystems for {destination}") from exc
    return source_device == destination_device


def _verify_staged_file(path: Path, expected_identity: tuple[int, int, int]) -> None:
    try:
        info = os.lstat(path)
    except OSError as exc:
        raise _filesystem_error(exc, f"Unable to inspect publication staging file {path}") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise FFmpegError(f"Publication staging file is not a regular file: {path}")
    identity = (info.st_dev, info.st_ino, info.st_size)
    if identity != expected_identity:
        raise FFmpegError(f"Publication staging file was replaced before publication: {path}")


def _stage_output_for_publication(
    temp_path: Path,
    directory: Path,
    container: str,
    expected_size: int,
) -> tuple[Path, tuple[int, int, int]]:
    try:
        file_descriptor, raw_path = tempfile.mkstemp(
            prefix=_PUBLICATION_STAGING_PREFIX,
            suffix=f".{container}",
            dir=str(directory),
        )
    except OSError as exc:
        raise _filesystem_error(
            exc,
            f"Unable to create publication staging file in {directory}",
        ) from exc

    staging_path = Path(raw_path)
    try:
        destination_file = os.fdopen(file_descriptor, "wb")
    except OSError as exc:
        cleanup_errors: list[OSError] = []
        try:
            os.close(file_descriptor)
        except OSError as close_error:
            cleanup_errors.append(close_error)
        cleanup_errors.extend(_remove_owned_file(staging_path))
        mapped = _filesystem_error(
            exc,
            f"Unable to prepare publication staging file {staging_path}",
        )
        _add_cleanup_notes(mapped, cleanup_errors)
        raise mapped from exc

    try:
        with destination_file:
            with open(temp_path, "rb") as source_file:
                shutil.copyfileobj(
                    source_file,
                    destination_file,
                    length=1024 * 1024,
                )
            destination_file.flush()
            info = os.fstat(destination_file.fileno())
        if info.st_size != expected_size:
            raise FFmpegError(
                f"Publication staging file size mismatch: expected "
                f"{expected_size} bytes, got {info.st_size} bytes"
            )
        identity = (info.st_dev, info.st_ino, info.st_size)
        _verify_staged_file(staging_path, identity)
    except OSError as exc:
        cleanup_errors = _remove_owned_file(staging_path)
        mapped = _filesystem_error(
            exc,
            f"Unable to stage processed output in {directory}",
        )
        _add_cleanup_notes(mapped, cleanup_errors)
        raise mapped from exc
    except BaseException as exc:
        cleanup_errors = _remove_owned_file(staging_path)
        _add_cleanup_notes(exc, cleanup_errors)
        raise
    return staging_path, identity


def _apply_publication_mode(
    path: Path,
    mode: int,
    expected_identity: tuple[int, int, int] | None = None,
) -> None:
    if os.name == "nt":
        return
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        file_descriptor = os.open(path, flags)
    except OSError as exc:
        raise _filesystem_error(exc, f"Unable to open output for permission update {path}") from exc
    try:
        try:
            info = os.fstat(file_descriptor)
            if expected_identity is not None:
                identity = (info.st_dev, info.st_ino, info.st_size)
                if identity != expected_identity:
                    raise FFmpegError(
                        f"Publication staging file was replaced before publication: {path}"
                    )
            if not stat.S_ISREG(info.st_mode):
                raise FFmpegError(f"Publication source is not a regular file: {path}")
            os.fchmod(file_descriptor, mode)
        except OSError as exc:
            raise _filesystem_error(exc, f"Unable to set output permissions {path}") from exc
    finally:
        try:
            os.close(file_descriptor)
        except OSError:
            pass


def _publish_output(
    temp_path: Path,
    directory: Path,
    stem: str,
    container: str,
    *,
    expected_identity: tuple[int, int, int] | None = None,
) -> Path:
    suffix = f".{container}"
    max_stem_bytes = _stem_byte_budget(suffix, MAX_FILENAME_BYTES)
    for index in range(_MAX_FILENAME_ATTEMPTS + 1):
        safe_stem = _numbered_safe_stem(stem, index, max_stem_bytes)
        if safe_stem is None:
            continue
        filename = f"{safe_stem}{suffix}"
        candidate = directory / filename
        if os.path.lexists(candidate) or _entry_name_occupied(directory, filename):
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
            raise _filesystem_error(exc, f"Unable to create output file {candidate}") from exc
        try:
            placeholder_mode = stat.S_IMODE(os.fstat(file_descriptor).st_mode)
        except OSError as exc:
            cleanup_errors = _remove_owned_file(candidate)
            try:
                os.close(file_descriptor)
            except OSError as close_error:
                cleanup_errors.append(close_error)
            mapped = _filesystem_error(exc, f"Unable to prepare output file {candidate}")
            _add_cleanup_notes(mapped, cleanup_errors)
            raise mapped from exc
        try:
            os.close(file_descriptor)
        except OSError as exc:
            cleanup_errors = _remove_owned_file(candidate)
            mapped = _filesystem_error(exc, f"Unable to prepare output file {candidate}")
            _add_cleanup_notes(mapped, cleanup_errors)
            raise mapped from exc
        try:
            _apply_publication_mode(
                temp_path,
                placeholder_mode,
                expected_identity=expected_identity,
            )
            if expected_identity is not None:
                _verify_staged_file(temp_path, expected_identity)
            os.replace(temp_path, candidate)
        except OSError as exc:
            cleanup_errors = _remove_owned_file(candidate)
            mapped = _filesystem_error(exc, f"Unable to finalize processed output {candidate}")
            _add_cleanup_notes(mapped, cleanup_errors)
            raise mapped from exc
        except BaseException as exc:
            cleanup_errors = _remove_owned_file(candidate)
            _add_cleanup_notes(exc, cleanup_errors)
            raise
        return candidate

    raise FilenameError(
        f"Could not find a unique output filename for {stem!r} after "
        f"{_MAX_FILENAME_ATTEMPTS} attempts."
    )


def _raise_classified_ffmpeg_failure(diagnostic: str, error: FFmpegExecutionError) -> None:
    cleaned = strip_ansi(diagnostic)
    analysis = " ".join(cleaned.lower().split())
    detail = _clean_diagnostic(diagnostic)
    if any(pattern in analysis for pattern in _DISK_PATTERNS):
        message = "FFmpeg could not complete because disk space is insufficient"
        if detail:
            message = f"{message}: {detail}"
        raise DiskSpaceError(message) from error
    if any(pattern in analysis for pattern in _PERMISSION_PATTERNS):
        message = "FFmpeg could not complete because of a permission error"
        if detail:
            message = f"{message}: {detail}"
        raise PermissionDeniedError(message) from error
    raise error


def _validate_progress_callback(
    progress_callback: ProcessingProgressCallback | None,
) -> ProcessingProgressCallback | None:
    if progress_callback is not None and not callable(progress_callback):
        raise TypeError("progress_callback must be callable or None")
    return progress_callback


def _validate_stream_duration_options(
    stream_duration_tolerance: object,
    strict_stream_durations: object,
) -> tuple[float, bool]:
    validated_tolerance = _validate_duration_tolerance(
        stream_duration_tolerance,
        "stream_duration_tolerance",
    )
    if not isinstance(strict_stream_durations, bool):
        raise TypeError("strict_stream_durations must be a boolean")
    return validated_tolerance, strict_stream_durations


def _notify_processing_progress(
    callback: ProcessingProgressCallback,
    event: ProcessingProgress,
) -> None:
    try:
        callback(event)
    except Exception:
        # Progress reporting must never interfere with media processing.
        pass


def _probe_processing_duration(
    source_paths: Sequence[Path],
    ffprobe_executable: str | os.PathLike[str] | None,
    timeout: float | None,
) -> float | None:
    """Best-effort source duration probe used only for progress reporting."""
    for source in source_paths:
        try:
            inspection = inspect_media(
                source,
                ffprobe_executable=ffprobe_executable,
                timeout=timeout,
            )
        except Exception:
            continue
        duration = getattr(inspection, "duration", None)
        if isinstance(duration, bool) or not isinstance(duration, (int, float)):
            continue
        try:
            value = float(duration)
        except OverflowError:
            continue
        if math.isfinite(value) and value > 0:
            return value
    return None


def _translate_launch_error(exc: OSError, executable: Path, command: list[str]) -> MediaForgeError:
    redact_exception_chain_in_place(exc)
    if isinstance(exc, FileNotFoundError):
        return FFmpegNotFoundError(f"FFmpeg executable could not be started: {executable}")
    if isinstance(exc, PermissionError):
        return PermissionDeniedError(f"Unable to execute FFmpeg executable: {executable}")
    mapped = _filesystem_error(exc, f"Unable to execute FFmpeg executable {executable}")
    if isinstance(mapped, (DiskSpaceError, PermissionDeniedError)):
        return mapped
    return FFmpegExecutionError(str(mapped), command=command)


def _kill_process_quietly(process: subprocess.Popen[str]) -> None:
    terminate_process_tree(process)


def _run_ffmpeg_with_progress(
    executable: Path,
    arguments: Sequence[str],
    timeout: float | None,
    *,
    progress_callback: ProcessingProgressCallback,
    duration_seconds: float | None,
    operation: str | None,
) -> None:
    command = [str(executable), *arguments]
    try:
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
    except OSError as exc:
        raise _translate_launch_error(exc, executable, command) from exc

    stderr_buffer = BoundedTextBuffer(DEFAULT_DIAGNOSTIC_LIMIT)
    stdout_parts: list[str] = []
    stderr_thread = threading.Thread(
        target=drain_text_stream,
        args=(process.stderr, stderr_buffer),
        name="mediaforge-cli-ffmpeg-stderr",
        daemon=True,
    )
    stderr_thread.start()
    parser = FFmpegProgressParser(
        operation=operation,
        duration_seconds=duration_seconds,
    )
    timed_out = threading.Event()
    timer: threading.Timer | None = None
    if timeout is not None:

        def kill_on_timeout() -> None:
            timed_out.set()
            _kill_process_quietly(process)

        timer = threading.Timer(timeout, kill_on_timeout)
        timer.daemon = True
        timer.start()

    returncode: int | None = None
    try:
        try:
            stdout_stream = process.stdout
            if stdout_stream is not None:
                for line in iter_bounded_lines(stdout_stream):
                    event = parser.feed_line(line)
                    if event is not None:
                        _notify_processing_progress(progress_callback, event)
                    elif "=" not in line and line.strip():
                        if len(stdout_parts) < 50:
                            stdout_parts.append(line)
            returncode = process.wait()
        except BaseException:
            _kill_process_quietly(process)
            try:
                process.wait(timeout=5.0)
            except Exception:
                pass
            raise
    finally:
        if timer is not None:
            timer.cancel()
        stdout_stream = getattr(process, "stdout", None)
        if stdout_stream is not None:
            try:
                stdout_stream.close()
            except (OSError, ValueError):
                pass
        stderr_thread.join(timeout=5.0)

    stderr = stderr_buffer.get_text()
    stdout_text = "".join(stdout_parts)
    if timed_out.is_set() and returncode != 0:
        diagnostic = _clean_diagnostic(stderr or stdout_text)
        if timeout is None:
            message = "FFmpeg timed out"
        else:
            message = f"FFmpeg timed out after {timeout:g} seconds"
        if diagnostic:
            message = f"{message}: {diagnostic}"
        timeout_error = subprocess.TimeoutExpired(
            command,
            timeout if timeout is not None else 0.0,
            output=stdout_text or None,
            stderr=stderr or None,
        )
        redact_exception_chain_in_place(timeout_error)
        raise FFmpegExecutionError(
            message,
            command=command,
            returncode=None,
            stderr=stderr or None,
        ) from timeout_error
    if returncode != 0:
        diagnostic_source = stderr or stdout_text
        diagnostic = _clean_diagnostic(diagnostic_source)
        suffix = f": {diagnostic}" if diagnostic else ""
        error = FFmpegExecutionError(
            f"FFmpeg failed with exit code {returncode}{suffix}",
            command=command,
            returncode=returncode,
            stderr=stderr or None,
        )
        _raise_classified_ffmpeg_failure(diagnostic_source, error)


def _run_ffmpeg(
    executable: Path,
    arguments: Sequence[str],
    timeout: float | None,
    *,
    progress_callback: ProcessingProgressCallback | None = None,
    duration_seconds: float | None = None,
    operation: str | None = None,
) -> None:
    if progress_callback is not None:
        _run_ffmpeg_with_progress(
            executable,
            arguments,
            timeout,
            progress_callback=progress_callback,
            duration_seconds=duration_seconds,
            operation=operation,
        )
        return
    command = [str(executable), *arguments]
    try:
        completed = run_bounded_subprocess(
            command,
            timeout=timeout,
            stdout_limit=DEFAULT_DIAGNOSTIC_LIMIT,
            stderr_limit=DEFAULT_DIAGNOSTIC_LIMIT,
        )
    except subprocess.TimeoutExpired as exc:
        redact_exception_chain_in_place(exc)
        stderr = _coerce_text(exc.stderr)
        stdout = _coerce_text(exc.stdout)
        diagnostic = _clean_diagnostic(stderr or stdout)
        if timeout is None:
            message = "FFmpeg timed out"
        else:
            message = f"FFmpeg timed out after {timeout:g} seconds"
        if diagnostic:
            message = f"{message}: {diagnostic}"
        raise FFmpegExecutionError(
            message,
            command=command,
            returncode=None,
            stderr=stderr or None,
        ) from exc
    except OSError as exc:
        raise _translate_launch_error(exc, executable, command) from exc

    stderr = _coerce_text(getattr(completed, "stderr", None))
    stdout = _coerce_text(getattr(completed, "stdout", None))
    returncode = getattr(completed, "returncode", None)
    if returncode != 0:
        diagnostic_source = stderr or stdout
        diagnostic = _clean_diagnostic(diagnostic_source)
        suffix = f": {diagnostic}" if diagnostic else ""
        error = FFmpegExecutionError(
            f"FFmpeg failed with exit code {returncode}{suffix}",
            command=command,
            returncode=returncode,
            stderr=stderr or None,
        )
        _raise_classified_ffmpeg_failure(diagnostic_source, error)


def _validate_temp_output(
    *,
    temp_path: Path,
    container: str,
    operation: Literal["merge", "remux"],
    source_paths: tuple[Path, ...],
    ffprobe_executable: str | os.PathLike[str] | None,
    timeout: float | None,
    stream_duration_tolerance: float = STREAM_DURATION_TOLERANCE,
    strict_stream_durations: bool = False,
    selection: FormatSelection | None = None,
) -> ValidatedMedia:
    if operation == "merge":
        # Merge intentionally combines separate video-only and audio-only inputs,
        # which can legitimately have different durations. By default a
        # video/audio duration difference is recorded as a diagnostic;
        # strict_stream_durations=True explicitly opts into rejecting it.
        return validate_media(
            temp_path,
            expected_container=container,
            expect_video=True,
            expect_audio=True,
            ffprobe_executable=ffprobe_executable,
            timeout=timeout,
            stream_duration_tolerance=stream_duration_tolerance,
            strict_stream_durations=strict_stream_durations,
            **_merge_technical_expectations(selection),
        )

    source_inspection = inspect_media(
        source_paths[0],
        ffprobe_executable=ffprobe_executable,
        timeout=timeout,
    )
    validated = validate_media(
        temp_path,
        expected_container=container,
        expect_video=source_inspection.has_video,
        expect_audio=source_inspection.has_audio,
        ffprobe_executable=ffprobe_executable,
        timeout=timeout,
        stream_duration_tolerance=stream_duration_tolerance,
        strict_stream_durations=strict_stream_durations,
        **_source_technical_expectations(source_inspection),
    )
    if len(validated.video_streams) != len(source_inspection.video_streams) or len(
        validated.audio_streams
    ) != len(source_inspection.audio_streams):
        raise OutputValidationError(
            f"Remuxed output stream layout does not match source "
            f"{source_paths[0]}: expected "
            f"{len(source_inspection.video_streams)} video and "
            f"{len(source_inspection.audio_streams)} audio streams, got "
            f"{len(validated.video_streams)} video and "
            f"{len(validated.audio_streams)} audio streams in {temp_path}"
        )
    return validated


def _process_to_output(
    *,
    ffmpeg_path: Path,
    directory: Path,
    stem: str,
    container: str,
    input_arguments: Sequence[str],
    timeout: float | None,
    operation: Literal["merge", "remux"],
    source_paths: tuple[Path, ...],
    ffprobe_executable: str | os.PathLike[str] | None,
    selection: FormatSelection | None = None,
    progress_callback: ProcessingProgressCallback | None = None,
    stream_duration_tolerance: float = STREAM_DURATION_TOLERANCE,
    strict_stream_durations: bool = False,
) -> ProcessedMedia:
    duration_seconds: float | None = None
    if progress_callback is not None:
        duration_seconds = _probe_processing_duration(source_paths, ffprobe_executable, timeout)
        _notify_processing_progress(
            progress_callback,
            ProcessingProgress(
                status="started",
                operation=operation,
                duration_seconds=duration_seconds,
            ),
        )
    workspace = _create_temp_workspace()
    staged_path: Path | None = None
    try:
        temp_path = _create_temp_output(workspace.workspace, container)
    except BaseException as exc:
        cleanup_errors = _cleanup_temp_workspace(workspace)
        _add_cleanup_notes(exc, cleanup_errors)
        raise
    try:
        arguments = [*_FFMPEG_BASE_ARGUMENTS]
        if progress_callback is not None:
            arguments.extend(("-progress", "pipe:1"))
        arguments.extend(input_arguments)
        arguments.append(str(temp_path))
        _run_ffmpeg(
            ffmpeg_path,
            arguments,
            timeout,
            progress_callback=progress_callback,
            duration_seconds=duration_seconds,
            operation=operation,
        )
        size = _verify_temp_output(temp_path, workspace.workspace)
        validated = _validate_temp_output(
            temp_path=temp_path,
            container=container,
            operation=operation,
            source_paths=source_paths,
            ffprobe_executable=ffprobe_executable,
            timeout=timeout,
            stream_duration_tolerance=stream_duration_tolerance,
            strict_stream_durations=strict_stream_durations,
            selection=selection,
        )
        publish_source = temp_path
        staged_identity: tuple[int, int, int] | None = None
        if not _same_filesystem(workspace.workspace, directory):
            staged_path, staged_identity = _stage_output_for_publication(
                temp_path,
                directory,
                container,
                size,
            )
            publish_source = staged_path
        final_path = _publish_output(
            publish_source,
            directory,
            stem,
            container,
            expected_identity=staged_identity,
        )
    except BaseException as exc:
        cleanup_errors = _cleanup_temp_workspace(workspace)
        if staged_path is not None:
            cleanup_errors.extend(_remove_owned_file(staged_path))
        _add_cleanup_notes(exc, cleanup_errors)
        raise

    cleanup_errors = _cleanup_temp_workspace(workspace)
    if cleanup_errors:
        message = (
            "Processed output was published, but temporary output "
            "directory cleanup failed: "
            f"{_cleanup_details(cleanup_errors)}"
        )
        raise FFmpegError(message) from cleanup_errors[0]

    return ProcessedMedia(
        path=final_path,
        container=container,
        size_bytes=size,
        operation=operation,
        source_paths=source_paths,
        duration_check=validated.duration_check,
        stream_check=validated.stream_check,
        container_timeline_check=validated.container_timeline_check,
        resolution_check=getattr(validated, "resolution_check", None),
        codec_checks=getattr(validated, "codec_checks", ()),
        stream_presence_checks=getattr(validated, "stream_presence_checks", ()),
    )


def _merge_output_stem(video_path: Path, video_format: MediaFormat | None) -> str:
    stem = video_path.stem
    if video_format is None:
        return stem
    token = sanitize_filename(
        f"f{video_format.format_id}",
        fallback="format",
        max_bytes=_FORMAT_TOKEN_MAX_BYTES,
    )
    suffix = f".{token}"
    if stem.endswith(suffix) and len(stem) > len(suffix):
        candidate = stem[: -len(suffix)]
        if candidate:
            return candidate
    return stem


def merge_video_audio(
    video_path: str | os.PathLike[str],
    audio_path: str | os.PathLike[str],
    *,
    selection: FormatSelection | None = None,
    container: str | None = None,
    output_dir: str | os.PathLike[str] | None = None,
    output_stem: str | None = None,
    ffmpeg_executable: str | os.PathLike[str] | None = None,
    timeout: float | None = None,
    ffprobe_executable: str | os.PathLike[str] | None = None,
    progress_callback: ProcessingProgressCallback | None = None,
    stream_duration_tolerance: float = STREAM_DURATION_TOLERANCE,
    strict_stream_durations: bool = False,
) -> ProcessedMedia:
    """Combine separate video and audio files without re-encoding.

    Streams are copied with FFmpeg (``-c copy``), preserving the original
    encoded quality. When ``container`` is omitted, MP4 is chosen only when
    the supplied selection identifies MP4-compatible codecs; otherwise MKV is
    used. If no selection is supplied, file extensions are used as a
    conservative fallback.

    The output is written inside an operation-private temporary workspace
    under a trusted private temporary directory outside the destination
    directory, verified as a non-empty regular file, and validated with
    FFprobe as media in the target container containing both video and audio
    before it is published under a new, collision-free name. Extractor-derived
    stream presence, resolution, and codec values from the selection are
    compared diagnostically and never fail a default merge; explicit and
    source-measured checks remain exact. Pre-existing files are never
    overwritten, and temporary, unvalidated, or failed output artifacts are
    removed.

    Merging intentionally combines separate video-only and audio-only inputs,
    which can legitimately have different durations. By default a resulting
    video/audio duration difference is recorded as a stream-duration
    diagnostic and the merged output is still published;
    ``strict_stream_durations=True`` explicitly opts into rejecting it.

    Args:
        video_path: Path to the video input file.
        audio_path: Path to the audio input file.
        selection: Optional separate video/audio format selection used to
            choose the output container and derive the default output name.
        container: Optional explicit output container (``"mp4"`` or
            ``"mkv"``).
        output_dir: Destination directory. Defaults to the video file's
            directory.
        output_stem: Optional raw output filename stem. When omitted, the stem
            is derived from the video path, removing a mediaforge-cli stream token
            when a selection is available.
        ffmpeg_executable: Optional FFmpeg name or path. Defaults to searching
            for ``"ffmpeg"`` on ``PATH``.
        timeout: Optional positive FFmpeg and FFprobe validation timeout in
            seconds.
        ffprobe_executable: Optional FFprobe name or path. Defaults to
            searching for ``"ffprobe"`` on ``PATH``.
        progress_callback: Optional callback receiving normalized
            :class:`mediaforge_cli.progress.ProcessingProgress` snapshots while
            FFmpeg runs. Total media duration is probed from the inputs on a
            best-effort basis for progress percentage; missing durations are
            reported as ``None``. Callback exceptions are ignored so progress
            reporting cannot interrupt processing.
        stream_duration_tolerance: Non-negative tolerance in seconds for the
            video/audio duration diagnostic. Defaults to one second.
        strict_stream_durations: When ``True``, an audio/video duration
            difference beyond ``stream_duration_tolerance`` rejects the
            merged output. Defaults to ``False`` so unequal-length inputs
            still publish with a diagnostic.

    Returns:
        A :class:`ProcessedMedia` result describing the merged file.

    Raises:
        TypeError: If an argument has an invalid type.
        ValueError: If ``timeout`` or ``stream_duration_tolerance`` is invalid.
        FFmpegNotFoundError: If FFmpeg or FFprobe cannot be located or started.
        FFmpegExecutionError: If FFmpeg or FFprobe exits unsuccessfully or
            times out.
        OutputValidationError: If the produced output is not valid media in
            the requested container with both video and audio streams.
        FFmpegError: If inputs, selection, containers, outputs, or FFmpeg
            results are invalid.
        PermissionDeniedError: If a required file or directory is not
            accessible.
        DiskSpaceError: If the filesystem reports insufficient space.
        FilenameError: If no unique output filename can be allocated.
    """
    validated_stem = _validate_output_stem(output_stem)
    validated_timeout = _validate_timeout(timeout)
    validated_progress = _validate_progress_callback(progress_callback)
    validated_stream_tolerance, validated_strict_streams = _validate_stream_duration_options(
        stream_duration_tolerance,
        strict_stream_durations,
    )
    if selection is not None:
        if not isinstance(selection, FormatSelection):
            raise TypeError("selection must be a FormatSelection or None")
        if not selection.needs_merge:
            raise FFmpegError("selection must contain separate video and audio streams")

    video = _validate_input_file(video_path, "video_path")
    audio = _validate_input_file(audio_path, "audio_path")
    if video == audio:
        raise FFmpegError("Video and audio input paths must be different files")

    if container is None:
        if selection is not None:
            target_container = select_container(selection)
        else:
            target_container = _infer_container_from_paths(video, audio)
    else:
        target_container = _validate_container(container)

    directory = _resolve_output_directory(output_dir, video.parent)
    ffmpeg_path = find_ffmpeg(ffmpeg_executable)
    _prepare_output_directory(directory)

    if validated_stem is None:
        stem = _merge_output_stem(video, selection.video if selection is not None else None)
    else:
        stem = validated_stem

    input_arguments = [
        "-protocol_whitelist",
        LOCAL_MEDIA_PROTOCOL_WHITELIST,
        "-i",
        str(video),
        "-protocol_whitelist",
        LOCAL_MEDIA_PROTOCOL_WHITELIST,
        "-i",
        str(audio),
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        "-c",
        "copy",
    ]
    return _process_to_output(
        ffmpeg_path=ffmpeg_path,
        directory=directory,
        stem=stem,
        container=target_container,
        input_arguments=input_arguments,
        timeout=validated_timeout,
        operation="merge",
        source_paths=(video, audio),
        ffprobe_executable=ffprobe_executable,
        selection=selection,
        progress_callback=validated_progress,
        stream_duration_tolerance=validated_stream_tolerance,
        strict_stream_durations=validated_strict_streams,
    )


def remux_media(
    source_path: str | os.PathLike[str],
    *,
    container: str,
    output_dir: str | os.PathLike[str] | None = None,
    output_stem: str | None = None,
    ffmpeg_executable: str | os.PathLike[str] | None = None,
    timeout: float | None = None,
    ffprobe_executable: str | os.PathLike[str] | None = None,
    progress_callback: ProcessingProgressCallback | None = None,
    stream_duration_tolerance: float = STREAM_DURATION_TOLERANCE,
    strict_stream_durations: bool = False,
) -> ProcessedMedia:
    """Remux a media file into another container without re-encoding.

    All streams from the source are copied with FFmpeg (``-c copy``). The
    output is written inside an operation-private temporary workspace under a
    trusted private temporary directory outside the destination directory and
    validated with FFprobe to confirm that it is valid media in the requested
    container and preserves the source video and audio stream layout,
    duration, resolution, and codecs when reported, before it is published
    under a collision-free name. Existing files are never overwritten.

    The remuxed output is compared with the source file's own duration, which
    is an exact reference. Audio/video duration agreement is a diagnostic
    recorded on the validated output and raises only when
    ``strict_stream_durations`` is true.

    Args:
        source_path: Path to the input media file.
        container: Target output container (``"mp4"`` or ``"mkv"``).
        output_dir: Destination directory. Defaults to the source file's
            directory.
        output_stem: Optional raw output filename stem. Defaults to the source
            filename stem.
        ffmpeg_executable: Optional FFmpeg name or path. Defaults to searching
            for ``"ffmpeg"`` on ``PATH``.
        timeout: Optional positive FFmpeg and FFprobe validation timeout in
            seconds.
        ffprobe_executable: Optional FFprobe name or path. Defaults to
            searching for ``"ffprobe"`` on ``PATH``.
        progress_callback: Optional callback receiving normalized
            :class:`mediaforge_cli.progress.ProcessingProgress` snapshots while
            FFmpeg runs. Total media duration is probed from the source on a
            best-effort basis for progress percentage; missing durations are
            reported as ``None``. Callback exceptions are ignored so progress
            reporting cannot interrupt processing.
        stream_duration_tolerance: Non-negative tolerance in seconds for the
            video/audio duration diagnostic. Defaults to one second.
        strict_stream_durations: When ``True``, an audio/video duration
            difference beyond ``stream_duration_tolerance`` raises instead of
            being recorded as a diagnostic.

    Returns:
        A :class:`ProcessedMedia` result describing the remuxed file.

    Raises:
        TypeError: If an argument has an invalid type.
        ValueError: If ``timeout`` or ``stream_duration_tolerance`` is invalid.
        FFmpegNotFoundError: If FFmpeg or FFprobe cannot be located or started.
        FFmpegExecutionError: If FFmpeg or FFprobe exits unsuccessfully or
            times out.
        OutputValidationError: If the produced output is not valid media in
            the requested container, does not preserve the source stream
            layout, or strict stream-duration agreement is violated.
        FFmpegError: If inputs, containers, outputs, or FFmpeg results are
            invalid.
        PermissionDeniedError: If a required file or directory is not
            accessible.
        DiskSpaceError: If the filesystem reports insufficient space.
        FilenameError: If no unique output filename can be allocated.
    """
    return _remux_media_impl(
        source_path,
        container=container,
        output_dir=output_dir,
        output_stem=output_stem,
        ffmpeg_executable=ffmpeg_executable,
        timeout=timeout,
        ffprobe_executable=ffprobe_executable,
        progress_callback=progress_callback,
        stream_duration_tolerance=stream_duration_tolerance,
        strict_stream_durations=strict_stream_durations,
    )


def _remux_media_impl(
    source_path: str | os.PathLike[str],
    *,
    container: str,
    output_dir: str | os.PathLike[str] | None = None,
    output_stem: str | None = None,
    ffmpeg_executable: str | os.PathLike[str] | None = None,
    timeout: float | None = None,
    ffprobe_executable: str | os.PathLike[str] | None = None,
    progress_callback: ProcessingProgressCallback | None = None,
    extra_input_arguments: Sequence[str] = (),
    stream_duration_tolerance: float = STREAM_DURATION_TOLERANCE,
    strict_stream_durations: bool = False,
) -> ProcessedMedia:
    validated_stem = _validate_output_stem(output_stem)
    validated_timeout = _validate_timeout(timeout)
    validated_progress = _validate_progress_callback(progress_callback)
    validated_stream_tolerance, validated_strict_streams = _validate_stream_duration_options(
        stream_duration_tolerance,
        strict_stream_durations,
    )
    target_container = _validate_container(container)
    source = _validate_input_file(source_path, "source_path")
    directory = _resolve_output_directory(output_dir, source.parent)
    ffmpeg_path = find_ffmpeg(ffmpeg_executable)
    _prepare_output_directory(directory)

    stem = validated_stem if validated_stem is not None else source.stem
    input_arguments = [
        "-protocol_whitelist",
        LOCAL_MEDIA_PROTOCOL_WHITELIST,
        "-i",
        str(source),
        "-map",
        "0",
        "-c",
        "copy",
        *extra_input_arguments,
    ]
    return _process_to_output(
        ffmpeg_path=ffmpeg_path,
        directory=directory,
        stem=stem,
        container=target_container,
        input_arguments=input_arguments,
        timeout=validated_timeout,
        operation="remux",
        source_paths=(source,),
        ffprobe_executable=ffprobe_executable,
        progress_callback=validated_progress,
        stream_duration_tolerance=validated_stream_tolerance,
        strict_stream_durations=validated_strict_streams,
    )


def _source_container(path: Path) -> str | None:
    extension = path.suffix.lstrip(".").lower()
    return extension or None


def _file_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError as exc:
        raise _filesystem_error(exc, f"Unable to inspect media file {path}") from exc


def _format_technical_expectations(
    fmt: MediaFormat | None,
) -> dict[str, Any]:
    metadata_expectations = _format_metadata_expectations(fmt)
    if metadata_expectations is None:
        return {}
    return {"metadata_expectations": metadata_expectations}


def _merge_technical_expectations(
    selection: FormatSelection | None,
) -> dict[str, Any]:
    if selection is None:
        return {}
    metadata_expectations = _merge_metadata_expectations(selection.video, selection.audio)
    if metadata_expectations is None:
        return {}
    return {"metadata_expectations": metadata_expectations}


def _source_technical_expectations(
    inspection: object,
) -> dict[str, Any]:
    expectations: dict[str, Any] = {}
    fields = (
        ("duration", "expected_duration"),
        ("width", "expected_width"),
        ("height", "expected_height"),
        ("video_codec", "expected_video_codec"),
        ("audio_codec", "expected_audio_codec"),
    )
    for attribute, key in fields:
        value = getattr(inspection, attribute, None)
        if value is not None:
            expectations[key] = value
    return expectations


def _plan_single_file_container(
    primary_file: DownloadedFile,
    source: Path,
    *,
    target_container: str | None,
    ffprobe_executable: str | os.PathLike[str] | None,
    timeout: float | None,
) -> tuple[bool, str | None, str | None]:
    """Resolve no-op versus remux semantics for one downloaded file.

    Returns ``(noop, validation_container, reported_container)``. The
    provenance-aware decision is shared by ``process_download`` and the CLI
    stage planner so both agree on whether conversion is required.
    """
    current_container = _source_container(source)
    container_provenance = primary_file.container_provenance
    confirmed_container = primary_file.container

    noop = target_container is None
    reported_container = current_container
    validation_container: str | None
    if target_container is None:
        if (
            container_provenance is ContainerProvenance.CONFIRMED
            and confirmed_container is not None
        ):
            validation_container = confirmed_container
            reported_container = confirmed_container
        elif container_provenance is None:
            validation_container = current_container
        else:
            validation_container = None
    elif container_provenance is ContainerProvenance.CONFIRMED and confirmed_container is not None:
        validation_container = confirmed_container
        reported_container = confirmed_container
        noop = _container_labels_compatible(confirmed_container, target_container)
    elif container_provenance is None:
        # Legacy results without provenance retain suffix-based validation;
        # validate_media remains strict and rejects a confirmed mismatch.
        validation_container = current_container
        noop = target_container == current_container
    else:
        # FALLBACK and UNKNOWN provenance are not actual-container evidence.
        # Inspect the artifact before deciding that an explicit target is
        # already satisfied; otherwise remux to the requested container.
        inspection = inspect_media(
            source,
            ffprobe_executable=ffprobe_executable,
            timeout=timeout,
        )
        inspected_container = _inspection_container_label(inspection)
        if inspected_container is not None and _container_label_recognized(inspected_container):
            validation_container = inspected_container
            reported_container = inspected_container
            noop = _container_labels_compatible(inspected_container, target_container)
        else:
            validation_container = None
            noop = False
    return noop, validation_container, reported_container


def _planned_download_operation(
    result: DownloadResult,
    *,
    container: str | None = None,
    ffprobe_executable: str | os.PathLike[str] | None = None,
    timeout: float | None = None,
) -> ProcessingOperation:
    """Return the operation :func:`process_download` will perform.

    The CLI uses this before selecting its progress stage. Single-file
    explicit-container requests follow the same provenance-aware no-op versus
    remux decision as ``process_download`` without validating or publishing
    output media.
    """
    if not isinstance(result, DownloadResult):
        raise TypeError("result must be a DownloadResult")
    if not result.files:
        raise FFmpegError("Download result contains no downloaded files")
    if result.selection.needs_merge:
        return "merge"
    if container is None:
        return "none"
    target_container = _validate_container(container)
    validated_timeout = _validate_timeout(timeout)
    source = result.primary_path.expanduser().resolve()
    noop, _, _ = _plan_single_file_container(
        result.files[0],
        source,
        target_container=target_container,
        ffprobe_executable=ffprobe_executable,
        timeout=validated_timeout,
    )
    return "none" if noop else "remux"


def process_download(
    result: DownloadResult,
    *,
    container: str | None = None,
    output_dir: str | os.PathLike[str] | None = None,
    output_stem: str | None = None,
    remove_sources: bool = False,
    ffmpeg_executable: str | os.PathLike[str] | None = None,
    timeout: float | None = None,
    ffprobe_executable: str | os.PathLike[str] | None = None,
    progress_callback: ProcessingProgressCallback | None = None,
    duration_drift_limit: float = DEFAULT_METADATA_DRIFT_LIMIT,
    strict_duration_drift: bool = False,
    stream_duration_tolerance: float = STREAM_DURATION_TOLERANCE,
    strict_stream_durations: bool = False,
) -> ProcessedMedia:
    """Process and validate the media files from a download result.

    Separate video/audio downloads are merged into one file using the
    selection metadata to choose the output container. Single muxed or
    audio-only downloads are validated and returned unchanged as a ``"none"``
    operation unless an explicit different ``container`` requests a remux.

    Every returned file is validated with FFprobe. Merged outputs must be
    valid media in the chosen container with both video and audio. Remuxed
    outputs must preserve the source's video/audio stream layout. Unchanged
    single-file outputs must be valid media in their extension container with
    at least one playable stream; selection-derived stream presence,
    resolution, and codecs are recorded as non-fatal diagnostics.

    Original downloaded files are preserved by default, including on failure.
    When ``remove_sources`` is true, source files are removed only after a new
    processed output has been successfully published and validated.

    Args:
        result: Download result returned by :func:`mediaforge_cli.downloader.download_media`.
        container: Optional explicit output container (``"mp4"`` or
            ``"mkv"``). For single-file downloads, omitting it avoids any
            FFmpeg processing but still validates the file.
        output_dir: Optional destination directory. Defaults to the download
            result's output directory.
        output_stem: Optional raw output filename stem.
        remove_sources: Whether to remove source files after successful
            processing that produced a new output. Defaults to ``False``.
        ffmpeg_executable: Optional FFmpeg name or path.
        timeout: Optional positive FFmpeg and FFprobe validation timeout in
            seconds.
        ffprobe_executable: Optional FFprobe name or path. Defaults to
            searching for ``"ffprobe"`` on ``PATH``.
        progress_callback: Optional callback receiving normalized
            :class:`mediaforge_cli.progress.ProcessingProgress` snapshots while
            FFmpeg merges or remuxes media. Validation-only ``"none"``
            results do not invoke FFmpeg and therefore emit no processing
            progress. Callback exceptions are ignored.
        duration_drift_limit: Non-negative absolute difference limit in
            seconds for approximate duration references on the
            validation-only path. Defaults to
            :data:`~mediaforge_cli.duration.DEFAULT_METADATA_DRIFT_LIMIT`.
        strict_duration_drift: When ``True``, approximate duration
            differences on the validation-only path raise symmetrically for
            shorter and longer media. Defaults to ``False``.
        stream_duration_tolerance: Non-negative tolerance in seconds for the
            video/audio duration diagnostic. Defaults to one second.
        strict_stream_durations: When ``True``, an audio/video duration
            difference beyond ``stream_duration_tolerance`` raises for
            validation-only, merged, and remuxed outputs. Defaults to
            ``False``; merged outputs otherwise record the difference as a
            diagnostic and still publish.

    Returns:
        A :class:`ProcessedMedia` result describing the validated final output,
        including duration, stream/timeline, and extractor-derived
        stream-presence, resolution, and codec diagnostics.

    Raises:
        TypeError: If an argument has an invalid type.
        ValueError: If ``timeout``, ``duration_drift_limit``, or
            ``stream_duration_tolerance`` is invalid.
        FFmpegNotFoundError: If FFmpeg or FFprobe cannot be located or started.
        FFmpegExecutionError: If FFmpeg or FFprobe exits unsuccessfully or
            times out.
        OutputValidationError: If an output is not valid media or fails its
            required container, stream layout, or strict stream-duration
            agreement. Extractor-derived stream-presence, resolution, and codec
            differences are diagnostics and do not fail a default processing
            step.
        FFmpegError: If inputs, containers, outputs, or FFmpeg results are
            invalid.
        PermissionDeniedError: If a required file or directory is not
            accessible.
        DiskSpaceError: If the filesystem reports insufficient space.
        FilenameError: If no unique output filename can be allocated.
    """
    if not isinstance(result, DownloadResult):
        raise TypeError("result must be a DownloadResult")
    if not isinstance(remove_sources, bool):
        raise TypeError("remove_sources must be a boolean")
    validated_stem = _validate_output_stem(output_stem)
    validated_timeout = _validate_timeout(timeout)
    validated_progress = _validate_progress_callback(progress_callback)
    validated_drift_limit = _validate_duration_tolerance(
        duration_drift_limit,
        "duration_drift_limit",
    )
    if not isinstance(strict_duration_drift, bool):
        raise TypeError("strict_duration_drift must be a boolean")
    validated_stream_tolerance, validated_strict_streams = _validate_stream_duration_options(
        stream_duration_tolerance,
        strict_stream_durations,
    )
    if output_dir is not None and not isinstance(output_dir, (str, os.PathLike)):
        raise TypeError("output_dir must be a string or path-like object")
    target_container = None if container is None else _validate_container(container)

    if not result.files:
        raise FFmpegError("Download result contains no downloaded files")

    if result.selection.needs_merge:
        video = result.video_path
        audio = result.audio_path
        if video is None or audio is None:
            raise FFmpegError(
                "Download result does not contain both separate video and audio files"
            )
        processed = merge_video_audio(
            video,
            audio,
            selection=result.selection,
            container=target_container,
            output_dir=(output_dir if output_dir is not None else result.output_dir),
            output_stem=validated_stem,
            ffmpeg_executable=ffmpeg_executable,
            timeout=validated_timeout,
            ffprobe_executable=ffprobe_executable,
            progress_callback=validated_progress,
            stream_duration_tolerance=validated_stream_tolerance,
            strict_stream_durations=validated_strict_streams,
        )
        if remove_sources:
            _remove_sources(processed.source_paths, processed.path)
        return processed

    source = _validate_input_file(result.primary_path, "downloaded media")
    noop, validation_container, reported_container = _plan_single_file_container(
        result.files[0],
        source,
        target_container=target_container,
        ffprobe_executable=ffprobe_executable,
        timeout=validated_timeout,
    )

    if noop:
        selected = (
            result.selection.audio if result.selection.is_audio_only else result.selection.video
        )
        technical_expectations = _format_technical_expectations(selected)
        if len(result.duration_references) == 1:
            technical_expectations["duration_reference"] = result.duration_references[0]
        elif not result.duration_references:
            reference = _duration_reference(result.metadata, selected)
            if reference is not None:
                technical_expectations["duration_reference"] = reference
        validated = validate_media(
            source,
            expected_container=validation_container,
            ffprobe_executable=ffprobe_executable,
            timeout=validated_timeout,
            duration_drift_limit=validated_drift_limit,
            strict_duration_drift=strict_duration_drift,
            stream_duration_tolerance=validated_stream_tolerance,
            strict_stream_durations=validated_strict_streams,
            **technical_expectations,
        )
        return ProcessedMedia(
            path=source,
            container=reported_container,
            size_bytes=_file_size(source),
            operation="none",
            source_paths=(source,),
            duration_check=validated.duration_check,
            stream_check=validated.stream_check,
            container_timeline_check=validated.container_timeline_check,
            resolution_check=getattr(validated, "resolution_check", None),
            codec_checks=getattr(validated, "codec_checks", ()),
            stream_presence_checks=getattr(validated, "stream_presence_checks", ()),
        )

    processed = remux_media(
        source,
        container=target_container,
        output_dir=output_dir if output_dir is not None else result.output_dir,
        output_stem=validated_stem,
        ffmpeg_executable=ffmpeg_executable,
        timeout=validated_timeout,
        ffprobe_executable=ffprobe_executable,
        progress_callback=validated_progress,
        stream_duration_tolerance=validated_stream_tolerance,
        strict_stream_durations=validated_strict_streams,
    )
    if remove_sources:
        _remove_sources(processed.source_paths, processed.path)
    return processed
