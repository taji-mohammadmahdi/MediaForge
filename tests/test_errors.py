"""Tests for the mediaforge-cli domain exception hierarchy."""

from __future__ import annotations

import pytest

from mediaforge_cli import errors

ALL_ERROR_CLASSES = [
    errors.MediaForgeError,
    errors.ConfigurationError,
    errors.ExtractionError,
    errors.InvalidURLError,
    errors.UnsupportedURLError,
    errors.AuthenticationRequiredError,
    errors.MediaUnavailableError,
    errors.FormatSelectionError,
    errors.InvalidQualityError,
    errors.FormatUnavailableError,
    errors.InvalidFormatError,
    errors.FilenameError,
    errors.DownloadError,
    errors.NetworkError,
    errors.InterruptedDownloadError,
    errors.FFmpegError,
    errors.FFmpegNotFoundError,
    errors.FFmpegExecutionError,
    errors.OutputValidationError,
    errors.MediaNotFoundError,
    errors.InvalidMediaFormatError,
    errors.DiskSpaceError,
    errors.PermissionDeniedError,
]

SUBCLASS_RELATIONSHIPS = [
    (errors.ConfigurationError, errors.MediaForgeError),
    (errors.ExtractionError, errors.MediaForgeError),
    (errors.InvalidURLError, errors.ExtractionError),
    (errors.UnsupportedURLError, errors.ExtractionError),
    (errors.AuthenticationRequiredError, errors.ExtractionError),
    (errors.MediaUnavailableError, errors.ExtractionError),
    (errors.FormatSelectionError, errors.MediaForgeError),
    (errors.InvalidQualityError, errors.FormatSelectionError),
    (errors.FormatUnavailableError, errors.FormatSelectionError),
    (errors.InvalidFormatError, errors.FormatSelectionError),
    (errors.FilenameError, errors.MediaForgeError),
    (errors.DownloadError, errors.MediaForgeError),
    (errors.NetworkError, errors.DownloadError),
    (errors.InterruptedDownloadError, errors.DownloadError),
    (errors.FFmpegError, errors.MediaForgeError),
    (errors.FFmpegNotFoundError, errors.FFmpegError),
    (errors.FFmpegExecutionError, errors.FFmpegError),
    (errors.OutputValidationError, errors.MediaForgeError),
    (errors.MediaNotFoundError, errors.OutputValidationError),
    (errors.InvalidMediaFormatError, errors.OutputValidationError),
    (errors.InvalidMediaFormatError, errors.FFmpegExecutionError),
    (errors.InvalidMediaFormatError, errors.FFmpegError),
    (errors.MediaNotFoundError, errors.MediaForgeError),
    (errors.InvalidMediaFormatError, errors.MediaForgeError),
    (errors.DiskSpaceError, errors.MediaForgeError),
    (errors.PermissionDeniedError, errors.MediaForgeError),
]


@pytest.mark.parametrize("error_class", ALL_ERROR_CLASSES)
def test_errors_inherit_from_base_and_preserve_message(
    error_class: type[errors.MediaForgeError],
) -> None:
    error = error_class("something went wrong")

    assert isinstance(error, errors.MediaForgeError)
    assert str(error) == "something went wrong"


@pytest.mark.parametrize(("child", "parent"), SUBCLASS_RELATIONSHIPS)
def test_specific_error_inheritance(
    child: type[errors.MediaForgeError],
    parent: type[errors.MediaForgeError],
) -> None:
    assert issubclass(child, parent)


@pytest.mark.parametrize("error_class", ALL_ERROR_CLASSES)
def test_all_error_classes_are_exposed(error_class: type[errors.MediaForgeError]) -> None:
    assert error_class.__name__ in errors.__all__


def test_base_error_catches_derived_errors() -> None:
    with pytest.raises(errors.MediaForgeError, match="bad quality"):
        raise errors.InvalidQualityError("bad quality")


def test_output_validation_errors_can_be_caught_as_output_validation() -> None:
    with pytest.raises(errors.OutputValidationError, match="missing"):
        raise errors.MediaNotFoundError("missing")
    with pytest.raises(errors.OutputValidationError, match="invalid"):
        raise errors.InvalidMediaFormatError("invalid")


def test_ffmpeg_execution_error_stores_context() -> None:
    error = errors.FFmpegExecutionError(
        "ffmpeg failed",
        command=["ffmpeg", "-i", "input.mp4"],
        returncode=1,
        stderr="invalid data found",
    )

    assert str(error) == "ffmpeg failed"
    assert error.command == ("ffmpeg", "-i", "input.mp4")
    assert error.returncode == 1
    assert error.stderr == "invalid data found"


def test_ffmpeg_execution_error_context_is_optional() -> None:
    error = errors.FFmpegExecutionError("ffmpeg failed")

    assert error.command is None
    assert error.returncode is None
    assert error.stderr is None
