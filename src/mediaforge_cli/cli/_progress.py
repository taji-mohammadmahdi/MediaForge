"""Rich terminal progress rendering for the mediaforge-cli CLI.

The CLI renders normalized progress events as a transient Rich display on a
dedicated console (standard error by default). Rendering is enabled only
when that console is an interactive, non-dumb terminal; redirected,
piped, non-interactive, and dumb terminal executions stay static and
receive no live display or control codes. Rendering failures never
interrupt the underlying media operation.
"""

from __future__ import annotations

import os
import threading
from collections.abc import Callable, Iterable
from typing import Any

from rich.console import Console
from rich.progress import (
    BarColumn,
    Progress,
    SpinnerColumn,
    Task,
    TaskID,
    TextColumn,
)
from rich.table import Column
from rich.text import Text

from mediaforge_cli._redact import redact_sensitive_text
from mediaforge_cli.formats import MediaFormat
from mediaforge_cli.progress import (
    DownloadProgress,
    ProcessingProgress,
    format_bytes,
    format_duration,
    format_eta,
    format_percentage,
    format_rate,
    format_speed_multiplier,
)

__all__ = ["TerminalProgress"]

_DESCRIPTION_WIDTH = 24
_ERROR_LIMIT = 160


def _progress_float_or_none(value: int | float) -> float | None:
    try:
        return float(value)
    except OverflowError:
        return None


def _progress_float(value: int | float, default: float = 0.0) -> float:
    number = _progress_float_or_none(value)
    return default if number is None else number


def _progress_fraction_total(
    event: DownloadProgress,
    expected: int,
    downloaded: int | None,
) -> tuple[float, float]:
    try:
        total = float(expected)
    except OverflowError:
        fraction = event.fraction
        return 1.0, fraction if fraction is not None else 0.0
    if downloaded is None:
        return total, 0.0
    try:
        downloaded_value = float(downloaded)
    except OverflowError:
        fraction = event.fraction
        return total, total * (fraction if fraction is not None else 0.0)
    return total, min(max(downloaded_value, 0.0), total)


def _unit_fraction_task(fraction: float | None) -> tuple[float, float]:
    """Return a ``(total, completed)`` pair in unit space for a fraction."""
    if fraction is None:
        return 1.0, 0.0
    return 1.0, min(max(fraction, 0.0), 1.0)


class _OptionalBarColumn(BarColumn):
    """A bar column that renders an empty cell for hidden-bar tasks."""

    def __init__(self) -> None:
        super().__init__(bar_width=None, table_column=Column(ratio=1))

    def render(self, task: Task) -> Any:
        if not task.fields.get("bar", True):
            return Text("")
        return super().render(task)


def _build_columns() -> tuple[Any, ...]:
    return (
        SpinnerColumn(finished_text=" "),
        TextColumn(
            "{task.description}",
            table_column=Column(
                min_width=_DESCRIPTION_WIDTH,
                no_wrap=True,
                overflow="ellipsis",
            ),
            markup=False,
        ),
        _OptionalBarColumn(),
        TextColumn(
            "{task.fields[info]}",
            table_column=Column(no_wrap=True, overflow="ellipsis"),
            markup=False,
        ),
    )


class TerminalProgress:
    """Render transient Rich progress output for one CLI operation.

    Args:
        console: Console that receives the live display. The CLI passes a
            console writing to standard error.
        transient: Whether the live display is cleared when the context
            exits. Defaults to ``True`` so only the static completion
            summary remains in the terminal.
        refresh_per_second: Rich live-display refresh rate.
    """

    def __init__(
        self,
        console: Console,
        *,
        transient: bool = True,
        refresh_per_second: float = 10.0,
    ) -> None:
        self._console = console
        self._transient = transient
        self._refresh_per_second = refresh_per_second
        self._enabled = bool(console.is_terminal and not console.is_dumb_terminal)
        self._lock = threading.RLock()
        self._progress: Progress | None = None
        self._closed = False
        self._failed = False
        self._format_roles: dict[str, str] = {}
        self._stage_task: TaskID | None = None
        self._stage_visible = False
        self._download_tasks: dict[str, TaskID] = {}
        self._processing_task: TaskID | None = None

    @property
    def enabled(self) -> bool:
        """Whether live terminal progress rendering is active."""
        return self._enabled and not self._closed and not self._failed

    def __enter__(self) -> TerminalProgress:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: object,
    ) -> bool:
        self._closed = True
        with self._lock:
            progress = self._progress
            if progress is None:
                return False
            if exc_type is not None:
                label = "Interrupted" if issubclass(exc_type, KeyboardInterrupt) else "Failed"
                for task in progress.tasks:
                    if task.visible and task.finished_time is None:
                        try:
                            progress.update(task.id, info=label)
                        except Exception:
                            pass
            try:
                progress.stop()
            except Exception:
                pass
            self._progress = None
            self._stage_task = None
            self._stage_visible = False
            self._download_tasks.clear()
            self._processing_task = None
        return False

    def set_formats(self, formats: Iterable[MediaFormat]) -> None:
        """Record the selected formats so downloads can be labelled."""
        roles: dict[str, str] = {}
        for fmt in formats:
            if fmt.has_video and not fmt.has_audio:
                roles[fmt.format_id] = "video"
            elif fmt.has_audio and not fmt.has_video:
                roles[fmt.format_id] = "audio"
            else:
                roles[fmt.format_id] = ""
        with self._lock:
            self._format_roles = roles

    def stage(self, description: str) -> None:
        """Display an indeterminate status message for the current stage."""

        def action() -> None:
            progress = self._ensure_progress()
            if self._stage_task is None:
                self._stage_task = progress.add_task(
                    description,
                    total=None,
                    bar=False,
                    info="",
                )
            else:
                progress.update(
                    self._stage_task,
                    description=description,
                    visible=True,
                )
            self._stage_visible = True
            progress.refresh()

        self._run_ui(action)

    def download_progress(self, event: DownloadProgress) -> None:
        """Update the display from a normalized download snapshot."""
        if not isinstance(event, DownloadProgress):
            return

        def action() -> None:
            progress = self._ensure_progress()
            self._update_download(progress, event)

        self._run_ui(action)

    def processing_progress(self, event: ProcessingProgress) -> None:
        """Update the display from a normalized processing snapshot."""
        if not isinstance(event, ProcessingProgress):
            return

        def action() -> None:
            progress = self._ensure_progress()
            self._update_processing(progress, event)

        self._run_ui(action)

    def _run_ui(self, action: Callable[[], None]) -> None:
        if not self.enabled:
            return
        try:
            with self._lock:
                action()
        except Exception:
            self._failed = True
            progress = self._progress
            self._progress = None
            if progress is not None:
                try:
                    progress.stop()
                except Exception:
                    pass

    def _add_task(
        self,
        progress: Progress,
        description: str,
        *,
        total: float,
        completed: float,
        show_bar: bool,
        info: str,
    ) -> TaskID:
        task_id = progress.add_task(
            description,
            total=total,
            completed=completed,
            bar=show_bar,
            info=info,
        )
        if completed >= total:
            progress.update(task_id, completed=completed)
        return task_id

    def _ensure_progress(self) -> Progress:
        if self._progress is None:
            progress = Progress(
                *_build_columns(),
                console=self._console,
                transient=self._transient,
                refresh_per_second=self._refresh_per_second,
                redirect_stdout=False,
                redirect_stderr=False,
            )
            progress.start()
            self._progress = progress
        return self._progress

    def _hide_stage(self, progress: Progress) -> None:
        if self._stage_task is not None and self._stage_visible:
            progress.update(self._stage_task, visible=False)
            self._stage_visible = False

    def _hide_download_tasks(self, progress: Progress) -> None:
        for task_id in self._download_tasks.values():
            progress.update(task_id, visible=False)

    def _download_label(self, event: DownloadProgress) -> str:
        if event.format_id is not None:
            role = self._format_roles.get(event.format_id, "")
            if role == "video":
                return f"video f{event.format_id}"
            if role == "audio":
                return f"audio f{event.format_id}"
            return f"f{event.format_id}"
        if event.filename:
            name = os.path.basename(event.filename)
            if name:
                return redact_sensitive_text(name)
        return "media"

    def _download_view(
        self, event: DownloadProgress, label: str
    ) -> tuple[str, str, float, float, bool]:
        if event.status == "error":
            message = redact_sensitive_text(event.message or "")
            if message:
                if len(message) > _ERROR_LIMIT:
                    message = message[: _ERROR_LIMIT - 3].rstrip() + "..."
                info = f"Failed: {message}"
            else:
                info = "Failed"
            return f"Download failed ({label})", info, 1.0, 1.0, False

        expected = event.expected_total_bytes
        downloaded = event.downloaded_bytes
        if event.status == "finished":
            size = downloaded if downloaded is not None else expected
            transferred = format_bytes(size) if size is not None else None
            info = f"{transferred} transferred" if transferred else "Transfer complete"
            if expected is not None:
                total = _progress_float(expected, 1.0)
                return f"Downloaded {label}", info, total, total, True
            return f"Downloaded {label}", info, 1.0, 1.0, False

        basis = event.progress_basis
        parts: list[str] = []
        if basis == "fragments":
            fraction = event.fragment_fraction
            total_value, completed = _unit_fraction_task(fraction)
            show_bar = True
        elif basis == "exact-bytes" and expected is not None:
            total_value, completed = _progress_fraction_total(event, expected, downloaded)
            show_bar = True
        else:
            total_value = 1.0
            completed = 0.0
            show_bar = False

        if expected is not None:
            total_text = format_bytes(expected)
            if event.is_estimated_total:
                total_text = f"~{total_text}"
            if downloaded is not None:
                size_text = f"{format_bytes(downloaded)} / {total_text}"
                if basis == "exact-bytes":
                    percent = format_percentage(event.fraction)
                    if percent is not None:
                        size_text = f"{size_text} ({percent})"
                parts.append(size_text)
            else:
                parts.append(f"total {total_text}")
        elif downloaded is not None and not show_bar:
            parts.append(f"{format_bytes(downloaded)} downloaded")

        if event.speed is not None and basis != "fragments":
            rate = format_rate(event.speed)
            if rate is not None:
                parts.append(rate)

        if basis == "fragments":
            index = event.fragment_index
            count = event.fragment_count
            percent = format_percentage(event.fragment_fraction)
            fragment_text = f"fragment {index}/{count}"
            if percent is not None:
                fragment_text = f"{fragment_text} ({percent})"
            parts.append(fragment_text)
            eta = event.fragment_eta
            if eta is not None:
                eta_text = format_eta(eta)
                if eta_text is not None:
                    parts.append(f"ETA {eta_text}")
            if event.speed is not None:
                rate = format_rate(event.speed)
                if rate is not None:
                    parts.append(rate)
        elif event.eta is not None:
            eta = format_eta(event.eta)
            if eta is not None:
                parts.append(f"ETA {eta}")
        elif event.fragment_index is not None and event.fragment_count is not None:
            parts.append(f"fragment {event.fragment_index}/{event.fragment_count}")

        if not parts and event.elapsed is not None:
            elapsed = format_duration(event.elapsed)
            if elapsed is not None:
                parts.append(f"elapsed {elapsed}")

        return (
            f"Downloading {label}",
            " | ".join(parts),
            total_value,
            completed,
            show_bar,
        )

    def _update_download(self, progress: Progress, event: DownloadProgress) -> None:
        key = event.format_id or event.filename or "__download__"
        label = self._download_label(event)
        description, info, total, completed, show_bar = self._download_view(event, label)
        task_id = self._download_tasks.get(key)
        if task_id is None:
            task_id = self._add_task(
                progress,
                description,
                total=total,
                completed=completed,
                show_bar=show_bar,
                info=info,
            )
            self._download_tasks[key] = task_id
        else:
            progress.update(
                task_id,
                total=total,
                completed=completed,
                description=description,
                bar=show_bar,
                info=info,
                visible=True,
            )
        self._hide_stage(progress)

    def _processing_description(self, event: ProcessingProgress, *, finished: bool) -> str:
        operation = event.operation
        if finished:
            if operation == "merge":
                return "Merged video and audio"
            if operation == "remux":
                return "Remuxed media"
            return "Processed media"
        if operation == "merge":
            return "Merging video and audio"
        if operation == "remux":
            return "Remuxing media"
        return "Processing media"

    def _processing_view(self, event: ProcessingProgress) -> tuple[str, str, float, float, bool]:
        if event.status == "finished":
            description = self._processing_description(event, finished=True)
            details: list[str] = []
            if event.duration_seconds is not None:
                duration_text = format_duration(event.duration_seconds)
                if duration_text is not None:
                    details.append(duration_text)
            if event.total_size_bytes is not None:
                details.append(format_bytes(event.total_size_bytes))
            if details:
                info = f"Completed ({', '.join(details)})"
            elif event.out_time_seconds is not None:
                out_text = format_duration(event.out_time_seconds)
                if out_text is not None:
                    info = f"Completed ({out_text} processed)"
                else:
                    info = "Completed"
            else:
                info = "Completed"
            duration_seconds = event.duration_seconds
            if duration_seconds is not None and duration_seconds > 0:
                total = _progress_float(duration_seconds, 1.0)
                return description, info, total, total, True
            return description, info, 1.0, 1.0, False

        description = self._processing_description(event, finished=False)
        duration_seconds = event.duration_seconds
        out_time = event.out_time_seconds
        if event.status == "started":
            if duration_seconds is not None and duration_seconds > 0:
                duration_text = format_duration(duration_seconds)
                info = f"0:00 / {duration_text}" if duration_text else ""
                return (
                    description,
                    info,
                    _progress_float(duration_seconds, 1.0),
                    0.0,
                    True,
                )
            return description, "Starting...", 1.0, 0.0, False

        parts: list[str] = []
        if duration_seconds is not None and out_time is not None:
            out_text = format_duration(out_time)
            duration_text = format_duration(duration_seconds)
            if out_text is not None and duration_text is not None:
                text = f"{out_text} / {duration_text}"
                percent = format_percentage(event.fraction)
                if percent is not None:
                    text = f"{text} ({percent})"
                parts.append(text)
        elif out_time is not None:
            out_text = format_duration(out_time)
            if out_text is not None:
                parts.append(f"{out_text} processed")
        if event.speed is not None:
            speed_text = format_speed_multiplier(event.speed)
            if speed_text is not None:
                parts.append(speed_text)
        info = " | ".join(parts)
        if duration_seconds is not None and duration_seconds > 0:
            total = _progress_float_or_none(duration_seconds)
            if total is None:
                fraction = event.fraction
                return (
                    description,
                    info,
                    1.0,
                    fraction if fraction is not None else 0.0,
                    True,
                )
            if out_time is None:
                completed = 0.0
            else:
                out_value = _progress_float_or_none(out_time)
                if out_value is None:
                    fraction = event.fraction
                    completed = total * (fraction if fraction is not None else 0.0)
                else:
                    completed = out_value
            completed = min(max(completed, 0.0), total)
            return description, info, total, completed, True
        if not parts:
            info = "Processing..."
        return description, info, 1.0, 0.0, False

    def _update_processing(self, progress: Progress, event: ProcessingProgress) -> None:
        description, info, total, completed, show_bar = self._processing_view(event)
        if self._processing_task is None:
            self._hide_stage(progress)
            self._hide_download_tasks(progress)
            self._processing_task = self._add_task(
                progress,
                description,
                total=total,
                completed=completed,
                show_bar=show_bar,
                info=info,
            )
        else:
            progress.update(
                self._processing_task,
                total=total,
                completed=completed,
                description=description,
                bar=show_bar,
                info=info,
                visible=True,
            )
