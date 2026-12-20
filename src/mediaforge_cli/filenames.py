"""Cross-platform filename sanitization and path helpers for mediaforge-cli.

The functions in this module keep generated names to a single, safe path
component: illegal characters for common filesystems are replaced, control
characters are removed or normalized, trailing dots and spaces are stripped,
Windows reserved device names are avoided, and names are limited by UTF-8 byte
length so they fit on major filesystems.
"""

from __future__ import annotations

import os
import re
import unicodedata
from pathlib import Path

from mediaforge_cli.errors import FilenameError

__all__ = [
    "DEFAULT_FILENAME_STEM",
    "MAX_FILENAME_BYTES",
    "build_filename",
    "normalize_extension",
    "sanitize_filename",
    "unique_path",
]

MAX_FILENAME_BYTES = 200
"""Default maximum UTF-8 byte length for a sanitized filename component."""

DEFAULT_FILENAME_STEM = "media"
"""Default stem used when a sanitized filename would otherwise be empty."""

_ILLEGAL_FILENAME_CHARS = frozenset('<>:"/\\|?*')
_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{index}" for index in range(1, 10)),
        *(f"LPT{index}" for index in range(1, 10)),
    }
)
_EXTENSION_PATTERN = re.compile(r"^[A-Za-z0-9]+$")
_SURROGATE_REPLACEMENT = "\ufffd"


def _validate_max_bytes(max_bytes: int) -> None:
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int):
        raise TypeError("max_bytes must be an integer")
    if max_bytes <= 0:
        raise ValueError("max_bytes must be positive")


def _validate_replacement(replacement: str) -> None:
    if not isinstance(replacement, str):
        raise TypeError("replacement must be a string")
    if not replacement:
        raise ValueError("replacement must not be empty")
    for char in replacement:
        if (
            char in _ILLEGAL_FILENAME_CHARS
            or ord(char) < 32
            or ord(char) == 127
        ):
            raise ValueError(
                "replacement must not contain illegal filename characters "
                "or control characters"
            )


def _sanitize_surrogates(text: str) -> str:
    """Replace unpaired surrogates and combine valid surrogate pairs."""
    characters: list[str] = []
    index = 0
    length = len(text)
    while index < length:
        code_point = ord(text[index])
        if 0xD800 <= code_point <= 0xDBFF:
            if index + 1 < length:
                low = ord(text[index + 1])
                if 0xDC00 <= low <= 0xDFFF:
                    combined = 0x10000 + (
                        (code_point - 0xD800) << 10
                    ) + (low - 0xDC00)
                    characters.append(chr(combined))
                    index += 2
                    continue
            characters.append(_SURROGATE_REPLACEMENT)
        elif 0xDC00 <= code_point <= 0xDFFF:
            characters.append(_SURROGATE_REPLACEMENT)
        else:
            characters.append(text[index])
        index += 1
    return "".join(characters)


def _truncate_utf8(text: str, max_bytes: int) -> str:
    """Truncate text to at most ``max_bytes`` UTF-8 bytes without splitting characters."""
    if max_bytes <= 0 or not text:
        return ""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    truncated = encoded[:max_bytes]
    while truncated:
        try:
            return truncated.decode("utf-8")
        except UnicodeDecodeError:
            truncated = truncated[:-1]
    return ""


def _sanitize_candidate(text: str, replacement: str) -> str:
    text = _sanitize_surrogates(text)
    replacement = _sanitize_surrogates(replacement)
    normalized = unicodedata.normalize("NFC", text)
    characters: list[str] = []
    previous_was_space = False
    for char in normalized:
        code_point = ord(char)
        if char.isspace():
            if not previous_was_space:
                characters.append(" ")
                previous_was_space = True
        elif (
            char in _ILLEGAL_FILENAME_CHARS
            or code_point < 32
            or code_point == 127
        ):
            characters.append(replacement)
            previous_was_space = False
        else:
            characters.append(char)
            previous_was_space = False
    return "".join(characters).strip().rstrip(". ")


def _is_windows_reserved_name(name: str) -> bool:
    stem = name.split(".", 1)[0].rstrip(" ").upper()
    return stem in _WINDOWS_RESERVED_NAMES


def _finalize_component(text: str, *, replacement: str, max_bytes: int) -> str:
    result = _sanitize_candidate(text, replacement)
    result = _truncate_utf8(result, max_bytes).rstrip(". ")
    if result and _is_windows_reserved_name(result):
        result = _truncate_utf8(f"_{result}", max_bytes).rstrip(". ")
    return result


def sanitize_filename(
    name: str,
    *,
    replacement: str = "_",
    fallback: str | None = DEFAULT_FILENAME_STEM,
    max_bytes: int = MAX_FILENAME_BYTES,
) -> str:
    """Sanitize a single filename component for cross-platform use.

    The returned value never contains path separators or characters that are
    illegal on Windows, macOS, or Linux, and does not end with a dot or space.
    Unicode text is normalized to NFC, whitespace runs are collapsed to a
    single space, and Windows reserved device names are prefixed with ``_``.

    Args:
        name: The raw filename or title component to sanitize.
        replacement: String substituted for illegal characters. Must be
            non-empty and contain only safe characters.
        fallback: Name used when ``name`` sanitizes to an empty string. Pass
            ``None`` to raise :class:`FilenameError` instead.
        max_bytes: Maximum UTF-8 byte length of the returned value.

    Returns:
        A safe, non-empty filename component.

    Raises:
        TypeError: If an argument has the wrong type.
        ValueError: If ``replacement`` is invalid or ``max_bytes`` is not
            positive.
        FilenameError: If the name sanitizes to empty and no usable fallback
            is provided.
    """
    if not isinstance(name, str):
        raise TypeError("name must be a string")
    if not isinstance(replacement, str):
        raise TypeError("replacement must be a string")
    if fallback is not None and not isinstance(fallback, str):
        raise TypeError("fallback must be a string or None")
    _validate_max_bytes(max_bytes)
    _validate_replacement(replacement)

    result = _finalize_component(name, replacement=replacement, max_bytes=max_bytes)
    if result:
        return result

    if fallback is None:
        raise FilenameError(
            "Filename is empty after sanitization and no fallback was provided."
        )

    fallback_result = _finalize_component(
        fallback, replacement=replacement, max_bytes=max_bytes
    )
    if not fallback_result:
        raise FilenameError("Fallback filename is empty after sanitization.")
    return fallback_result


def normalize_extension(extension: str) -> str:
    """Normalize a file extension to lowercase without a leading dot.

    Args:
        extension: Extension with or without a leading dot, for example
            ``".MP4"`` or ``"mp4"``. An empty string means no extension.

    Returns:
        The normalized extension, or an empty string when no extension was
        supplied.

    Raises:
        TypeError: If ``extension`` is not a string.
        FilenameError: If the extension contains characters other than ASCII
            letters and digits.
    """
    if not isinstance(extension, str):
        raise TypeError("extension must be a string")
    if any(ord(char) < 32 or ord(char) == 127 for char in extension):
        raise FilenameError(f"Invalid file extension: {extension!r}")
    cleaned = extension.strip()
    if cleaned.startswith("."):
        cleaned = cleaned[1:]
    if not cleaned:
        return ""
    if not _EXTENSION_PATTERN.fullmatch(cleaned):
        raise FilenameError(f"Invalid file extension: {extension!r}")
    return cleaned.lower()


def _filename_suffix(extension: str | None) -> tuple[str, str]:
    """Return a normalized extension and its dot-prefixed suffix."""
    normalized = normalize_extension(extension) if extension is not None else ""
    suffix = f".{normalized}" if normalized else ""
    return normalized, suffix


def _stem_byte_budget(suffix: str, max_bytes: int) -> int:
    """Return bytes available for a stem after reserving the suffix."""
    return max_bytes - len(suffix.encode("utf-8"))


def build_filename(
    stem: str,
    extension: str | None = None,
    *,
    fallback_stem: str = DEFAULT_FILENAME_STEM,
    replacement: str = "_",
    max_bytes: int = MAX_FILENAME_BYTES,
) -> str:
    """Build a safe filename from a stem and an optional extension.

    The sanitized stem is truncated as needed so the complete ``stem.ext``
    name respects ``max_bytes``. The extension is validated and normalized.

    Args:
        stem: Raw title or filename stem.
        extension: Optional extension with or without a leading dot.
        fallback_stem: Sanitized stem used when ``stem`` is empty.
        replacement: Replacement string for illegal characters.
        max_bytes: Maximum UTF-8 byte length of the complete filename.

    Returns:
        A safe filename, for example ``"My Video.mp4"``.

    Raises:
        TypeError: If an argument has the wrong type.
        ValueError: If ``replacement`` is invalid or ``max_bytes`` is not
            positive.
        FilenameError: If the extension is invalid, too long to fit, or the
            stem cannot be sanitized to a non-empty value.
    """
    if not isinstance(stem, str):
        raise TypeError("stem must be a string")
    if extension is not None and not isinstance(extension, str):
        raise TypeError("extension must be a string or None")
    if not isinstance(fallback_stem, str):
        raise TypeError("fallback_stem must be a string")
    _validate_max_bytes(max_bytes)
    _validate_replacement(replacement)

    normalized_extension, suffix = _filename_suffix(extension)
    available_stem_bytes = _stem_byte_budget(suffix, max_bytes)
    if available_stem_bytes <= 0:
        raise FilenameError(
            f"Extension {suffix!r} leaves no room for a filename within {max_bytes} bytes."
        )

    safe_stem = sanitize_filename(
        stem,
        replacement=replacement,
        fallback=fallback_stem,
        max_bytes=available_stem_bytes,
    )
    return f"{safe_stem}{suffix}"


def _path_is_taken(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def unique_path(
    path: str | os.PathLike[str],
    *,
    max_attempts: int = 1000,
) -> Path:
    """Return a path that does not currently exist.

    If ``path`` is free, it is returned unchanged. Otherwise, `` (1)``,
    `` (2)``, and so on are inserted before the file extension until a free
    name is found. Broken symbolic links are treated as occupied paths.

    This is a non-atomic check-then-return helper: it does not create or
    reserve the returned path. Another process or thread may create the path
    between this call and the caller's subsequent write. Callers requiring
    atomic collision protection must create/reserve the path exclusively.

    Args:
        path: Desired output path.
        max_attempts: Maximum number of numbered alternatives to try.

    Returns:
        A non-existing path in the same directory at the time of the call.

    Raises:
        TypeError: If ``path`` is not path-like or ``max_attempts`` is not an
            integer.
        ValueError: If ``max_attempts`` is not positive.
        FilenameError: If ``path`` has no filename component or no free name
            is found within ``max_attempts``.
    """
    if not isinstance(path, (str, os.PathLike)):
        raise TypeError("path must be a string or path-like object")
    if isinstance(max_attempts, bool) or not isinstance(max_attempts, int):
        raise TypeError("max_attempts must be an integer")
    if max_attempts <= 0:
        raise ValueError("max_attempts must be positive")

    candidate = Path(path)
    if not candidate.name:
        raise FilenameError("Path must include a filename component.")
    if not _path_is_taken(candidate):
        return candidate

    parent = candidate.parent
    stem = candidate.stem
    suffix = candidate.suffix
    for index in range(1, max_attempts + 1):
        option = parent / f"{stem} ({index}){suffix}"
        if not _path_is_taken(option):
            return option

    raise FilenameError(
        f"Could not find a unique filename for {candidate.name!r} "
        f"after {max_attempts} attempts."
    )
