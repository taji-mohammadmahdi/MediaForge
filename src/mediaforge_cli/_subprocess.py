"""Bounded subprocess output capture helpers for mediaforge-cli.

Subprocess diagnostic streams are drained continuously so a verbose child
cannot block on a full pipe, while only bounded head/tail slices are retained
in memory. All pipe handles and reader threads are cleaned up on success,
failure, timeout, and launch errors.
"""

from __future__ import annotations

import os
import subprocess
import threading
from collections import deque
from collections.abc import Iterator, Sequence
from typing import Any

from mediaforge_cli._diagnostics import coerce_text
from mediaforge_cli._redact import (
    redact_exception_chain_in_place,
    redact_sensitive_text,
)

DEFAULT_DIAGNOSTIC_LIMIT = 64 * 1024
"""Maximum retained characters for diagnostics (head plus tail)."""

PROBE_STDOUT_LIMIT = 8 * 1024 * 1024
"""Maximum retained characters for FFprobe JSON stdout."""

MAX_LINE_CHARS = 64 * 1024
"""Maximum retained characters for one streamed stdout line."""

LOCAL_MEDIA_PROTOCOL_WHITELIST = "file,crypto,data"
"""Allowed local protocols for FFmpeg/FFprobe media-tool commands."""

_READ_CHUNK_CHARS = 4096
_READER_JOIN_TIMEOUT = 5.0
_ORIGINAL_SUBPROCESS_RUN = subprocess.run


class BoundedTextBuffer:
    """Retain bounded head and tail slices of an arbitrarily large text stream."""

    def __init__(self, limit: int) -> None:
        if limit <= 0:
            raise ValueError("limit must be positive")
        self._limit = limit
        self._head_limit = limit // 2
        self._tail_limit = limit - self._head_limit
        self._head: list[str] = []
        self._head_length = 0
        self._tail: deque[str] = deque()
        self._tail_length = 0
        self._total_length = 0

    @property
    def truncated(self) -> bool:
        """Whether characters were omitted from the retained output."""
        return self._omitted_length > 0

    @property
    def omitted_length(self) -> int:
        """Number of omitted characters."""
        return self._omitted_length

    @property
    def _omitted_length(self) -> int:
        retained = self._head_length + self._tail_length
        return max(self._total_length - retained, 0)

    def append(self, text: str) -> None:
        """Append a chunk while keeping memory bounded."""
        if not text:
            return
        self._total_length += len(text)
        remaining = text
        if self._head_length < self._head_limit:
            take = self._head_limit - self._head_length
            piece = remaining[:take]
            self._head.append(piece)
            self._head_length += len(piece)
            remaining = remaining[take:]
        if not remaining:
            return
        self._tail.append(remaining)
        self._tail_length += len(remaining)
        while self._tail_length > self._tail_limit:
            excess = self._tail_length - self._tail_limit
            first = self._tail[0]
            if len(first) <= excess:
                self._tail.popleft()
                self._tail_length -= len(first)
            else:
                self._tail[0] = first[excess:]
                self._tail_length -= excess

    def get_text(self) -> str:
        """Return retained head/tail text with an explicit truncation marker."""
        head = "".join(self._head)
        tail = "".join(self._tail)
        omitted = self._omitted_length
        if omitted == 0:
            return head + tail
        return (
            head
            + f"\n...[truncated {omitted} characters]...\n"
            + tail
        )


def drain_text_stream(stream: Any, buffer: BoundedTextBuffer) -> None:
    """Continuously drain a text stream into a bounded buffer."""
    if stream is None:
        return
    try:
        while True:
            chunk = stream.read(_READ_CHUNK_CHARS)
            if not chunk:
                break
            buffer.append(coerce_text(chunk))
    except (OSError, ValueError):
        pass
    finally:
        close_quietly(stream)


def close_quietly(stream: Any) -> None:
    """Close a stream or file object, ignoring cleanup failures."""
    close = getattr(stream, "close", None)
    if callable(close):
        try:
            close()
        except (OSError, ValueError):
            pass


def _bound_line(line: str, limit: int) -> str:
    if len(line) <= limit:
        return line
    suffix = "\n" if line.endswith("\n") else ""
    available = max(limit - 3 - len(suffix), 0)
    bounded = line[:available] + "..." + suffix
    if len(bounded) > limit:
        bounded = bounded[:limit]
    return bounded


def iter_bounded_lines(
    stream: Any,
    *,
    max_line_chars: int = MAX_LINE_CHARS,
) -> Iterator[str]:
    """Yield bounded lines from a text stream or iterable stream."""
    if stream is None:
        return
    read = getattr(stream, "read", None)
    if callable(read):
        pending = ""
        while True:
            chunk = read(_READ_CHUNK_CHARS)
            if not chunk:
                break
            pending += coerce_text(chunk)
            while "\n" in pending:
                line, pending = pending.split("\n", 1)
                yield _bound_line(line + "\n", max_line_chars)
            if len(pending) >= max_line_chars:
                yield _bound_line(pending, max_line_chars)
                pending = ""
        if pending:
            yield _bound_line(pending, max_line_chars)
        return
    for line in stream:
        yield _bound_line(coerce_text(line), max_line_chars)


def _append_stream_output(
    buffer: BoundedTextBuffer, value: Any
) -> None:
    text = coerce_text(value)
    if text:
        buffer.append(text)


def terminate_process_tree(process: subprocess.Popen[Any]) -> None:
    """Force-terminate a process and its descendants best-effort."""
    pid = getattr(process, "pid", None)
    if os.name == "nt" and isinstance(pid, int):
        try:
            completed = _ORIGINAL_SUBPROCESS_RUN(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5.0,
                check=False,
            )
            if completed.returncode == 0:
                return
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        process.kill()
    except OSError:
        pass


def _run_windows_bounded_process(
    command: Sequence[str],
    stdout_write: Any,
    stderr_write: Any,
    timeout: float | None,
) -> subprocess.CompletedProcess[str]:
    process = subprocess.Popen(
        list(command),
        stdout=stdout_write,
        stderr=stderr_write,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    try:
        returncode = process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        terminate_process_tree(process)
        try:
            process.wait(timeout=5.0)
        except (subprocess.TimeoutExpired, OSError):
            pass
        raise subprocess.TimeoutExpired(list(command), timeout)
    except BaseException:
        terminate_process_tree(process)
        try:
            process.wait(timeout=5.0)
        except Exception:
            pass
        raise
    return subprocess.CompletedProcess(list(command), returncode)


def run_bounded_subprocess(
    command: Sequence[str],
    *,
    timeout: float | None,
    stdout_limit: int = DEFAULT_DIAGNOSTIC_LIMIT,
    stderr_limit: int = DEFAULT_DIAGNOSTIC_LIMIT,
) -> subprocess.CompletedProcess[str]:
    """Run a subprocess while draining both output pipes with bounded retention.

    The helper preserves ``subprocess.run``-style kwargs for callers/tests that
    substitute ``subprocess.run``, while redirecting real child stdout/stderr
    through concurrently drained OS pipes.
    """
    stdout_buffer = BoundedTextBuffer(stdout_limit)
    stderr_buffer = BoundedTextBuffer(stderr_limit)
    stdout_read_fd = stdout_write_fd = None
    stderr_read_fd = stderr_write_fd = None
    try:
        stdout_read_fd, stdout_write_fd = os.pipe()
        stderr_read_fd, stderr_write_fd = os.pipe()
    except OSError:
        for fd in (stdout_read_fd, stdout_write_fd):
            if fd is not None:
                os.close(fd)
        raise

    open_fds = {
        stdout_read_fd,
        stdout_write_fd,
        stderr_read_fd,
        stderr_write_fd,
    }
    handles: list[Any] = []
    try:
        stdout_write = os.fdopen(stdout_write_fd, "wb")
        open_fds.discard(stdout_write_fd)
        handles.append(stdout_write)
        stderr_write = os.fdopen(stderr_write_fd, "wb")
        open_fds.discard(stderr_write_fd)
        handles.append(stderr_write)
        stdout_read = os.fdopen(
            stdout_read_fd, "r", encoding="utf-8", errors="replace"
        )
        open_fds.discard(stdout_read_fd)
        handles.append(stdout_read)
        stderr_read = os.fdopen(
            stderr_read_fd, "r", encoding="utf-8", errors="replace"
        )
        open_fds.discard(stderr_read_fd)
        handles.append(stderr_read)
    except Exception:
        for fd in open_fds:
            try:
                os.close(fd)
            except OSError:
                pass
        for handle in handles:
            close_quietly(handle)
        raise

    stdout_thread = threading.Thread(
        target=drain_text_stream,
        args=(stdout_read, stdout_buffer),
        name="mediaforge-cli-stdout",
        daemon=True,
    )
    stderr_thread = threading.Thread(
        target=drain_text_stream,
        args=(stderr_read, stderr_buffer),
        name="mediaforge-cli-stderr",
        daemon=True,
    )

    started: list[threading.Thread] = []
    completed: subprocess.CompletedProcess[str] | None = None
    error: BaseException | None = None
    try:
        stdout_thread.start()
        started.append(stdout_thread)
        stderr_thread.start()
        started.append(stderr_thread)
        if os.name == "nt" and subprocess.run is _ORIGINAL_SUBPROCESS_RUN:
            completed = _run_windows_bounded_process(
                command,
                stdout_write,
                stderr_write,
                timeout,
            )
        else:
            completed = subprocess.run(
                list(command),
                stdout=stdout_write,
                stderr=stderr_write,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=False,
            )
    except BaseException as exc:
        error = exc
    finally:
        close_quietly(stdout_write)
        close_quietly(stderr_write)
        if stdout_thread in started:
            stdout_thread.join(timeout=_READER_JOIN_TIMEOUT)
        else:
            close_quietly(stdout_read)
        if stderr_thread in started:
            stderr_thread.join(timeout=_READER_JOIN_TIMEOUT)
        else:
            close_quietly(stderr_read)

    if error is not None:
        if isinstance(error, subprocess.TimeoutExpired):
            _append_stream_output(stdout_buffer, error.stdout)
            _append_stream_output(stderr_buffer, error.stderr)
            bounded_stdout = stdout_buffer.get_text()
            bounded_stderr = stderr_buffer.get_text()
            error.output = (
                redact_sensitive_text(bounded_stdout)
                if bounded_stdout
                else None
            )
            error.stderr = (
                redact_sensitive_text(bounded_stderr)
                if bounded_stderr
                else None
            )
        redact_exception_chain_in_place(error)
        raise error

    assert completed is not None
    _append_stream_output(stdout_buffer, getattr(completed, "stdout", None))
    _append_stream_output(stderr_buffer, getattr(completed, "stderr", None))
    redacted_command = [
        redact_sensitive_text(argument)
        if isinstance(argument, str)
        else argument
        for argument in command
    ]
    result = subprocess.CompletedProcess(
        redacted_command,
        getattr(completed, "returncode", None),
        stdout=stdout_buffer.get_text(),
        stderr=redact_sensitive_text(stderr_buffer.get_text()),
    )
    result.stdout_truncated = stdout_buffer.truncated  # type: ignore[attr-defined]
    result.stderr_truncated = stderr_buffer.truncated  # type: ignore[attr-defined]
    result.stdout_omitted_length = stdout_buffer.omitted_length  # type: ignore[attr-defined]
    result.stderr_omitted_length = stderr_buffer.omitted_length  # type: ignore[attr-defined]
    return result
