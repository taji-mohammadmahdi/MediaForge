"""Domain-specific exception hierarchy for mediaforge-cli.

All errors raised deliberately by mediaforge-cli application code derive from
:class:`MediaForgeError`, so callers such as the CLI can catch one base type
when only a user-facing error message is needed, while still allowing more
specific handling where appropriate.
"""

from __future__ import annotations

from collections.abc import Sequence

from mediaforge_cli._redact import redact_sensitive_text

__all__ = [
    "AuthenticationRequiredError",
    "ConfigurationError",
    "DiskSpaceError",
    "DownloadError",
    "ExtractionError",
    "FFmpegError",
    "FFmpegExecutionError",
    "FFmpegNotFoundError",
    "FilenameError",
    "FormatSelectionError",
    "FormatUnavailableError",
    "InterruptedDownloadError",
    "InvalidFormatError",
    "InvalidMediaFormatError",
    "InvalidQualityError",
    "InvalidURLError",
    "MediaCompletenessError",
    "MediaForgeError",
    "MediaNotFoundError",
    "MediaUnavailableError",
    "NetworkError",
    "OutputValidationError",
    "PermissionDeniedError",
    "UnsupportedURLError",
]


class MediaForgeError(Exception):
    """Base class for all mediaforge-cli domain errors."""

    def __init__(self, *args: object) -> None:
        redacted = tuple(
            redact_sensitive_text(argument) if isinstance(argument, str) else argument
            for argument in args
        )
        super().__init__(*redacted)


class ConfigurationError(MediaForgeError):
    """Raised when application configuration is missing or invalid."""


class ExtractionError(MediaForgeError):
    """Base class for errors raised while extracting media metadata."""


class InvalidURLError(ExtractionError):
    """Raised when a supplied URL is invalid or unusable."""


class UnsupportedURLError(ExtractionError):
    """Raised when no yt-dlp extractor supports a URL."""


class AuthenticationRequiredError(ExtractionError):
    """Raised when a source requires authentication or access permission."""


class MediaUnavailableError(ExtractionError):
    """Raised when media is unavailable, removed, restricted, or not live."""


class FormatSelectionError(MediaForgeError):
    """Base class for errors raised while parsing or selecting media formats."""


class InvalidQualityError(FormatSelectionError):
    """Raised when a requested quality value is not recognized."""


class FormatUnavailableError(FormatSelectionError):
    """Raised when no available format satisfies a selection request."""


class InvalidFormatError(FormatSelectionError):
    """Raised when format data or an explicit format specification is invalid."""


class FilenameError(MediaForgeError):
    """Raised when a filename cannot be sanitized or generated safely."""


class DownloadError(MediaForgeError):
    """Base class for errors raised while downloading media."""


class NetworkError(DownloadError):
    """Raised for transient or unrecoverable network failures."""


class InterruptedDownloadError(DownloadError):
    """Raised when a download is interrupted before completion."""


class FFmpegError(MediaForgeError):
    """Base class for FFmpeg and FFprobe related failures."""


class FFmpegNotFoundError(FFmpegError):
    """Raised when a required FFmpeg or FFprobe binary cannot be located."""


class FFmpegExecutionError(FFmpegError):
    """Raised when FFmpeg or FFprobe exits with an error.

    Attributes:
        command: The command that failed, if available.
        returncode: The process exit code, if available.
        stderr: Captured standard error output, if available.
    """

    def __init__(
        self,
        message: str,
        *,
        command: Sequence[str] | None = None,
        returncode: int | None = None,
        stderr: str | None = None,
    ) -> None:
        redacted_message = redact_sensitive_text(message)
        redacted_command = (
            tuple(
                redact_sensitive_text(argument) if isinstance(argument, str) else argument
                for argument in command
            )
            if command is not None
            else None
        )
        redacted_stderr = redact_sensitive_text(stderr) if isinstance(stderr, str) else stderr
        super().__init__(redacted_message)
        self.command: tuple[str, ...] | None = redacted_command
        self.returncode = returncode
        self.stderr = redacted_stderr


class OutputValidationError(MediaForgeError):
    """Raised when a downloaded or processed output fails validation."""


class MediaNotFoundError(OutputValidationError):
    """Raised when an expected media output file is missing or unusable.

    This is a more specific :class:`OutputValidationError` for paths that do
    not exist or are not regular files, so existing callers that catch
    :class:`OutputValidationError` continue to work.
    """


class InvalidMediaFormatError(OutputValidationError, FFmpegExecutionError):
    """Raised when media is empty, corrupt, malformed, or not valid media.

    This is a more specific :class:`OutputValidationError` for empty files,
    malformed FFprobe JSON, structurally invalid FFprobe responses, and media
    that contains no playable audio or video streams. It also remains a
    :class:`FFmpegExecutionError` so FFprobe process failures caused by
    corrupt or invalid media keep the existing command, returncode, and
    stderr context and remain catchable as :class:`FFmpegExecutionError`.
    """


class MediaCompletenessError(OutputValidationError):
    """Raised when a valid output's completeness cannot be verified.

    A decodable file whose duration FFprobe cannot report is not a bad media
    format and not a duration mismatch: the file may be perfectly playable,
    but duration-based completeness cannot be established. This error type
    keeps that outcome distinct from :class:`InvalidMediaFormatError` (the
    media itself is invalid) and from an ordinary duration mismatch (the
    media was measured and disagreed with the reference).
    """


class DiskSpaceError(MediaForgeError):
    """Raised when there is insufficient disk space for an operation."""


class PermissionDeniedError(MediaForgeError):
    """Raised when filesystem or network permissions prevent an operation."""
