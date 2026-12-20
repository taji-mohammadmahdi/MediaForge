"""Encoding-safe terminal output helpers for the mediaforge-cli CLI.

The CLI may run with standard streams whose encoding can represent fewer
Unicode characters than user-visible media metadata, error messages, or file
paths contain. These helpers adapt CLI output streams without changing process
or stream encodings: representable text is written unchanged, while a write
that raises ``UnicodeEncodeError`` is retried with unencodable characters
replaced for that stream's encoding. UTF-8 streams are unchanged because all
normal Unicode text is representable there.
"""

from __future__ import annotations

import argparse
import locale
import sys
from collections.abc import Iterable
from typing import IO, Any

from rich.console import Console

from mediaforge_cli._redact import redact_sensitive_text

__all__ = ["SafeArgumentParser", "SafeTextStream", "make_console", "write_safe"]


def _stream_encoding(stream: IO[str]) -> str:
    encoding = getattr(stream, "encoding", None)
    if isinstance(encoding, str) and encoding:
        return encoding
    try:
        preferred = locale.getpreferredencoding(False)
    except Exception:
        preferred = ""
    return preferred or "utf-8"


def _replacement_text(text: str, encoding: str) -> str:
    try:
        return text.encode(encoding, errors="replace").decode(
            encoding, errors="replace"
        )
    except (LookupError, UnicodeError):
        return text.encode("ascii", errors="replace").decode("ascii")


class SafeTextStream:
    """Text stream adapter that replaces unencodable characters on write."""

    def __init__(self, stream: IO[str]) -> None:
        self._stream = stream

    @property
    def encoding(self) -> str | None:
        encoding = getattr(self._stream, "encoding", None)
        return encoding if isinstance(encoding, str) else None

    @property
    def errors(self) -> str | None:
        errors = getattr(self._stream, "errors", None)
        return errors if isinstance(errors, str) else None

    @property
    def rich_proxied_file(self) -> SafeTextStream:
        return self

    def write(self, text: str) -> int:
        if not isinstance(text, str):
            raise TypeError(
                f"write() argument must be str, not {type(text).__name__}"
            )
        try:
            self._stream.write(text)
            return len(text)
        except UnicodeEncodeError:
            pass
        fallback = _replacement_text(text, _stream_encoding(self._stream))
        try:
            self._stream.write(fallback)
        except UnicodeEncodeError:
            self._stream.write(
                text.encode("ascii", errors="replace").decode("ascii")
            )
        return len(text)

    def writelines(self, lines: Iterable[str]) -> None:
        for line in lines:
            self.write(line)

    def flush(self) -> None:
        flush = getattr(self._stream, "flush", None)
        if callable(flush):
            flush()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


def write_safe(stream: IO[str], text: str) -> None:
    """Write text to a stream, replacing characters it cannot encode."""
    SafeTextStream(stream).write(text)


def make_console(*, stderr: bool = False) -> Console:
    """Create a Rich console bound to an encoding-safe standard stream."""
    stream = sys.stderr if stderr else sys.stdout
    if stream is None:
        return Console(stderr=stderr)
    return Console(file=SafeTextStream(stream), stderr=stderr)


class SafeArgumentParser(argparse.ArgumentParser):
    """ArgumentParser whose help, version, and error output is encoding-safe."""

    def _print_message(
        self,
        message: str,
        file: IO[str] | None = None,
    ) -> None:
        if message:
            target = file if file is not None else sys.stderr
            if target is None:
                return
            try:
                write_safe(target, redact_sensitive_text(message))
            except (AttributeError, OSError):
                pass
