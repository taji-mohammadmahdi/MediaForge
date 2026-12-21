"""Tests for Rich terminal progress rendering in the mediaforge-cli CLI."""

from __future__ import annotations

import io

import pytest
from rich.console import Console

from ._integration_helpers import plain
from mediaforge_cli.cli._progress import TerminalProgress
from mediaforge_cli.formats import MediaFormat
from mediaforge_cli.progress import DownloadProgress, ProcessingProgress


class BrokenStream:
    """A stream whose writes always fail, simulating a lost terminal."""

    def write(self, text: str) -> int:
        raise OSError("terminal unavailable")

    def flush(self) -> None:
        pass

    def isatty(self) -> bool:
        return True


def make_terminal(
    *,
    width: int = 140,
    force_terminal: bool = True,
    environ: dict[str, str] | None = None,
) -> tuple[Console, io.StringIO]:
    stream = io.StringIO()
    console = Console(
        file=stream,
        width=width,
        force_terminal=force_terminal,
        color_system=None,
        legacy_windows=False,
        _environ=environ,
    )
    return console, stream


def video_format(format_id: str = "137") -> MediaFormat:
    return MediaFormat(
        format_id=format_id,
        ext="mp4",
        width=1920,
        height=1080,
        vcodec="avc1",
        acodec="none",
    )


def audio_format(format_id: str = "140") -> MediaFormat:
    return MediaFormat(
        format_id=format_id,
        ext="m4a",
        vcodec="none",
        acodec="mp4a",
    )


def muxed_format(format_id: str = "18") -> MediaFormat:
    return MediaFormat(
        format_id=format_id,
        ext="mp4",
        width=1280,
        height=720,
        vcodec="avc1",
        acodec="mp4a",
    )


class TestTerminalDetection:
    def test_non_terminal_console_disables_rendering(self) -> None:
        console, stream = make_terminal(force_terminal=False)
        reporter = TerminalProgress(console)

        assert reporter.enabled is False
        with reporter:
            reporter.stage("Fetching media information")
            reporter.download_progress(
                DownloadProgress(
                    status="downloading",
                    format_id="137",
                    downloaded_bytes=100,
                    total_bytes=1000,
                )
            )
            reporter.processing_progress(
                ProcessingProgress(
                    status="started",
                    operation="merge",
                    duration_seconds=10.0,
                )
            )

        assert stream.getvalue() == ""
        assert reporter.enabled is False

    def test_dumb_terminal_disables_rendering(self) -> None:
        console, stream = make_terminal(environ={"TERM": "dumb"})
        reporter = TerminalProgress(console)

        assert reporter.enabled is False
        with reporter:
            reporter.stage("Fetching media information")

        assert stream.getvalue() == ""

    def test_unknown_term_disables_rendering(self) -> None:
        console, stream = make_terminal(environ={"TERM": "unknown"})
        reporter = TerminalProgress(console)

        assert reporter.enabled is False
        with reporter:
            reporter.stage("Fetching media information")

        assert stream.getvalue() == ""

    def test_colorless_terminal_still_renders_text(self) -> None:
        console, stream = make_terminal(environ={"TERM": "xterm-256color"})
        reporter = TerminalProgress(console, transient=False)

        assert reporter.enabled is True
        with reporter:
            reporter.stage("Fetching media information")

        output = plain(stream)
        assert "Fetching media information" in output

    def test_enabled_is_false_after_context_exit(self) -> None:
        console, _ = make_terminal()
        reporter = TerminalProgress(console)

        with reporter:
            assert reporter.enabled is True
        assert reporter.enabled is False

    def test_invalid_events_are_ignored(self) -> None:
        console, stream = make_terminal()
        with TerminalProgress(console, transient=False) as reporter:
            reporter.download_progress("invalid")  # type: ignore[arg-type]
            reporter.processing_progress(None)  # type: ignore[arg-type]
            reporter.download_progress(
                DownloadProgress(
                    status="downloading",
                    format_id="137",
                    downloaded_bytes=1,
                    total_bytes=2,
                )
            )

        assert "Downloading f137" in plain(stream)


class TestStageRendering:
    def test_stage_is_rendered(self) -> None:
        console, stream = make_terminal()
        with TerminalProgress(console, transient=False) as reporter:
            reporter.stage("Fetching media information")

        output = plain(stream)
        assert "Fetching media information" in output

    def test_stage_description_can_be_updated(self) -> None:
        console, stream = make_terminal()
        with TerminalProgress(console, transient=False) as reporter:
            reporter.stage("Fetching media information")
            reporter.stage("Downloading media")

        output = plain(stream)
        assert "Downloading media" in output
        assert "Fetching media information" in output

    def test_transient_display_renders_and_stops_cleanly(self) -> None:
        console, stream = make_terminal()
        reporter = TerminalProgress(console, transient=True)
        with reporter:
            reporter.stage("Fetching media information")
            reporter.download_progress(
                DownloadProgress(
                    status="finished",
                    format_id="137",
                    downloaded_bytes=1024,
                    total_bytes=1024,
                )
            )

        output = plain(stream)
        assert "Downloaded f137" in output
        assert "1.0 KiB transferred" in output
        assert "\x1b[?25h" in stream.getvalue()
        assert reporter.enabled is False

    def test_calls_after_exit_are_noops(self) -> None:
        console, stream = make_terminal()
        reporter = TerminalProgress(console, transient=False)
        with reporter:
            reporter.stage("Fetching media information")
        before = stream.getvalue()

        reporter.stage("Downloading media")
        reporter.download_progress(DownloadProgress(status="downloading", format_id="137"))

        assert stream.getvalue() == before

    def test_rendering_failure_does_not_escape(self) -> None:
        console = Console(
            file=BrokenStream(),
            force_terminal=True,
            width=120,
            color_system=None,
            legacy_windows=False,
        )
        reporter = TerminalProgress(console)

        with reporter:
            reporter.stage("Fetching media information")
            reporter.download_progress(
                DownloadProgress(
                    status="downloading",
                    format_id="137",
                    downloaded_bytes=1,
                    total_bytes=2,
                )
            )
            reporter.processing_progress(
                ProcessingProgress(
                    status="started",
                    operation="merge",
                    duration_seconds=5.0,
                )
            )

        assert reporter.enabled is False


class TestDownloadRendering:
    def test_renders_exact_total_progress_with_speed_and_eta(self) -> None:
        console, stream = make_terminal()
        with TerminalProgress(console, transient=False) as reporter:
            reporter.set_formats([video_format(), audio_format()])
            reporter.stage("Downloading media")
            reporter.download_progress(
                DownloadProgress(
                    status="downloading",
                    format_id="137",
                    downloaded_bytes=1024 * 1024,
                    total_bytes=4 * 1024 * 1024,
                    speed=512 * 1024,
                    eta=6,
                )
            )

        output = plain(stream)
        assert "Downloading video f137" in output
        assert "1.0 MiB / 4.0 MiB (25.0%)" in output
        assert "512.0 KiB/s" in output
        assert "ETA 0:06" in output

    def test_renders_estimated_total_with_marker(self) -> None:
        console, stream = make_terminal()
        with TerminalProgress(console, transient=False) as reporter:
            reporter.set_formats([video_format(), audio_format()])
            reporter.download_progress(
                DownloadProgress(
                    status="downloading",
                    format_id="140",
                    downloaded_bytes=500,
                    total_bytes_estimate=2000,
                    speed=100,
                    eta=15,
                )
            )

        output = plain(stream)
        assert "Downloading audio f140" in output
        assert "500 B / ~2.0 KiB" in output
        assert "100 B/s" in output
        assert "ETA 0:15" in output
        # An estimate can be revised by the downloader, so no percentage is
        # derived from it and no bar is drawn from it.
        assert "%" not in output
        assert "\u2501" not in output

    def test_unknown_total_omits_percentage_and_bar(self) -> None:
        console, stream = make_terminal()
        with TerminalProgress(console, transient=False) as reporter:
            reporter.set_formats([video_format()])
            reporter.download_progress(
                DownloadProgress(
                    status="downloading",
                    format_id="137",
                    downloaded_bytes=3 * 1024 * 1024,
                    speed=1024 * 1024,
                )
            )

        output = plain(stream)
        assert "Downloading video f137" in output
        assert "3.0 MiB downloaded" in output
        assert "1.0 MiB/s" in output
        assert "%" not in output
        assert "ETA" not in output
        assert "\u2501" not in output

    def test_missing_progress_values_are_not_fabricated(self) -> None:
        console, stream = make_terminal()
        with TerminalProgress(console, transient=False) as reporter:
            reporter.download_progress(DownloadProgress(status="downloading", format_id="137"))

        output = plain(stream)
        assert "Downloading f137" in output
        assert "%" not in output
        assert "ETA" not in output
        assert "MiB" not in output
        assert "KiB" not in output

    def test_elapsed_is_shown_when_nothing_else_is_known(self) -> None:
        console, stream = make_terminal()
        with TerminalProgress(console, transient=False) as reporter:
            reporter.download_progress(
                DownloadProgress(
                    status="downloading",
                    format_id="137",
                    elapsed=5.0,
                )
            )

        output = plain(stream)
        assert "elapsed 0:05" in output
        assert "%" not in output

    def test_renders_fragment_progress(self) -> None:
        console, stream = make_terminal()
        with TerminalProgress(console, transient=False) as reporter:
            reporter.download_progress(
                DownloadProgress(
                    status="downloading",
                    format_id="137",
                    fragment_index=3,
                    fragment_count=10,
                )
            )

        output = plain(stream)
        assert "fragment 3/10 (30.0%)" in output
        # The exact fragment count drives the bar, not a byte estimate.
        assert "\u2501" in output

    def test_unknown_format_id_uses_generic_label(self) -> None:
        console, stream = make_terminal()
        with TerminalProgress(console, transient=False) as reporter:
            reporter.download_progress(
                DownloadProgress(
                    status="downloading",
                    format_id="999",
                    downloaded_bytes=10,
                    total_bytes=100,
                )
            )

        output = plain(stream)
        assert "Downloading f999" in output
        assert "video" not in output

    def test_muxed_format_uses_generic_label(self) -> None:
        console, stream = make_terminal()
        with TerminalProgress(console, transient=False) as reporter:
            reporter.set_formats([muxed_format()])
            reporter.download_progress(
                DownloadProgress(
                    status="downloading",
                    format_id="18",
                    downloaded_bytes=10,
                    total_bytes=100,
                )
            )

        output = plain(stream)
        assert "Downloading f18" in output

    def test_filename_is_used_when_format_is_missing(self) -> None:
        console, stream = make_terminal()
        with TerminalProgress(console, transient=False) as reporter:
            reporter.download_progress(
                DownloadProgress(
                    status="downloading",
                    filename="/downloads/My Clip.mp4",
                    downloaded_bytes=10,
                    total_bytes=100,
                )
            )

        output = plain(stream)
        assert "Downloading My Clip.mp4" in output
        assert "/downloads/" not in output

    def test_missing_format_and_filename_uses_generic_label(self) -> None:
        console, stream = make_terminal()
        with TerminalProgress(console, transient=False) as reporter:
            reporter.download_progress(
                DownloadProgress(
                    status="downloading",
                    downloaded_bytes=10,
                    total_bytes=100,
                )
            )

        output = plain(stream)
        assert "Downloading media" in output

    def test_finished_download_renders_completion(self) -> None:
        console, stream = make_terminal()
        with TerminalProgress(console, transient=False) as reporter:
            reporter.set_formats([video_format()])
            reporter.download_progress(
                DownloadProgress(
                    status="finished",
                    format_id="137",
                    downloaded_bytes=4 * 1024 * 1024,
                    total_bytes=4 * 1024 * 1024,
                )
            )

        output = plain(stream)
        assert "Downloaded video f137" in output
        assert "4.0 MiB transferred" in output

    def test_finished_download_without_sizes_renders_completion(self) -> None:
        console, stream = make_terminal()
        with TerminalProgress(console, transient=False) as reporter:
            reporter.download_progress(DownloadProgress(status="finished", format_id="137"))

        output = plain(stream)
        assert "Downloaded f137" in output
        assert "Transfer complete" in output
        assert "\u2501" not in output

    def test_error_download_renders_failure_message(self) -> None:
        console, stream = make_terminal()
        with TerminalProgress(console, transient=False) as reporter:
            reporter.set_formats([video_format()])
            reporter.download_progress(
                DownloadProgress(
                    status="error",
                    format_id="137",
                    message="connection reset by peer",
                )
            )

        output = plain(stream)
        assert "Download failed (video f137)" in output
        assert "Failed: connection reset by peer" in output

    def test_error_download_without_message_renders_failed(self) -> None:
        console, stream = make_terminal()
        with TerminalProgress(console, transient=False) as reporter:
            reporter.download_progress(DownloadProgress(status="error", format_id="137"))

        output = plain(stream)
        assert "Download failed (f137)" in output
        assert "Failed" in output

    def test_long_error_message_is_truncated(self) -> None:
        console, stream = make_terminal(width=240)
        message = "x" * 500
        with TerminalProgress(console, transient=False) as reporter:
            reporter.download_progress(
                DownloadProgress(
                    status="error",
                    format_id="137",
                    message=message,
                )
            )

        output = plain(stream)
        assert "Failed: " + "x" * 100 in output
        assert "..." in output
        assert "x" * 300 not in output

    def test_repeated_updates_reuse_one_task_per_format(self) -> None:
        console, _ = make_terminal()
        reporter = TerminalProgress(console, transient=False)
        with reporter:
            reporter.download_progress(
                DownloadProgress(
                    status="downloading",
                    format_id="137",
                    downloaded_bytes=10,
                    total_bytes=100,
                )
            )
            reporter.download_progress(
                DownloadProgress(
                    status="downloading",
                    format_id="137",
                    downloaded_bytes=50,
                    total_bytes=100,
                )
            )
            reporter.download_progress(
                DownloadProgress(
                    status="downloading",
                    format_id="140",
                    downloaded_bytes=5,
                    total_bytes=10,
                )
            )
            assert len(reporter._download_tasks) == 2  # type: ignore[attr-defined]

    def test_update_switches_from_known_to_unknown_total(self) -> None:
        console, stream = make_terminal()
        with TerminalProgress(console, transient=False) as reporter:
            reporter.download_progress(
                DownloadProgress(
                    status="downloading",
                    format_id="137",
                    downloaded_bytes=10,
                    total_bytes=100,
                )
            )
            reporter.download_progress(
                DownloadProgress(
                    status="downloading",
                    format_id="137",
                    downloaded_bytes=50,
                )
            )

        output = plain(stream)
        assert "50 B downloaded" in output

    def test_update_switches_from_estimate_to_exact_total(self) -> None:
        console, stream = make_terminal()
        with TerminalProgress(console, transient=False) as reporter:
            reporter.download_progress(
                DownloadProgress(
                    status="downloading",
                    format_id="137",
                    downloaded_bytes=500,
                    total_bytes_estimate=2000,
                )
            )
            reporter.download_progress(
                DownloadProgress(
                    status="downloading",
                    format_id="137",
                    downloaded_bytes=1024,
                    total_bytes=4096,
                )
            )

        output = plain(stream)
        assert "500 B / ~2.0 KiB" in output
        assert "1.0 KiB / 4.0 KiB (25.0%)" in output

    def test_download_rows_hide_stage(self) -> None:
        console, _ = make_terminal()
        reporter = TerminalProgress(console, transient=False)
        with reporter:
            reporter.stage("Downloading media")
            reporter.download_progress(
                DownloadProgress(
                    status="downloading",
                    format_id="137",
                    downloaded_bytes=10,
                    total_bytes=100,
                )
            )
            progress = reporter._progress  # type: ignore[attr-defined]
            assert progress is not None
            visible = [task for task in progress.tasks if task.visible]
            assert len(visible) == 1
            assert visible[0].description == "Downloading f137"


class TestProcessingRendering:
    def test_started_with_duration_renders_total(self) -> None:
        console, stream = make_terminal()
        with TerminalProgress(console, transient=False) as reporter:
            reporter.processing_progress(
                ProcessingProgress(
                    status="started",
                    operation="merge",
                    duration_seconds=10.0,
                )
            )

        output = plain(stream)
        assert "Merging video and audio" in output
        assert "0:00 / 0:10" in output

    def test_started_without_duration_renders_starting_state(self) -> None:
        console, stream = make_terminal()
        with TerminalProgress(console, transient=False) as reporter:
            reporter.processing_progress(ProcessingProgress(status="started", operation="remux"))

        output = plain(stream)
        assert "Remuxing media" in output
        assert "Starting..." in output
        assert "%" not in output
        assert "\u2501" not in output

    def test_progress_renders_media_time_percentage_and_speed(self) -> None:
        console, stream = make_terminal()
        with TerminalProgress(console, transient=False) as reporter:
            reporter.processing_progress(
                ProcessingProgress(
                    status="progress",
                    operation="merge",
                    out_time_seconds=3.0,
                    duration_seconds=10.0,
                    speed=12.5,
                )
            )

        output = plain(stream)
        assert "Merging video and audio" in output
        assert "0:03 / 0:10 (30.0%)" in output
        assert "12.5x" in output

    def test_progress_without_duration_shows_processed_time_only(self) -> None:
        console, stream = make_terminal()
        with TerminalProgress(console, transient=False) as reporter:
            reporter.processing_progress(
                ProcessingProgress(
                    status="progress",
                    operation="remux",
                    out_time_seconds=5.0,
                )
            )

        output = plain(stream)
        assert "Remuxing media" in output
        assert "0:05 processed" in output
        assert "%" not in output
        assert "\u2501" not in output

    def test_progress_without_information_is_not_fabricated(self) -> None:
        console, stream = make_terminal()
        with TerminalProgress(console, transient=False) as reporter:
            reporter.processing_progress(ProcessingProgress(status="progress", operation="merge"))

        output = plain(stream)
        assert "Merging video and audio" in output
        assert "Processing..." in output
        assert "%" not in output
        assert "0:00" not in output

    def test_finished_renders_completion_duration_and_size(self) -> None:
        console, stream = make_terminal()
        with TerminalProgress(console, transient=False) as reporter:
            reporter.processing_progress(
                ProcessingProgress(
                    status="finished",
                    operation="merge",
                    out_time_seconds=10.0,
                    duration_seconds=10.0,
                    total_size_bytes=4096,
                )
            )

        output = plain(stream)
        assert "Merged video and audio" in output
        assert "Completed (0:10, 4.0 KiB)" in output

    def test_finished_without_duration_uses_processed_time(self) -> None:
        console, stream = make_terminal()
        with TerminalProgress(console, transient=False) as reporter:
            reporter.processing_progress(
                ProcessingProgress(
                    status="finished",
                    operation="remux",
                    out_time_seconds=5.0,
                )
            )

        output = plain(stream)
        assert "Remuxed media" in output
        assert "Completed (0:05 processed)" in output
        assert "%" not in output

    def test_finished_without_any_information(self) -> None:
        console, stream = make_terminal()
        with TerminalProgress(console, transient=False) as reporter:
            reporter.processing_progress(ProcessingProgress(status="finished", operation="merge"))

        output = plain(stream)
        assert "Merged video and audio" in output
        assert "Completed" in output

    def test_unknown_operation_uses_generic_descriptions(self) -> None:
        console, stream = make_terminal()
        with TerminalProgress(console, transient=False) as reporter:
            reporter.processing_progress(ProcessingProgress(status="started", operation="other"))
            reporter.processing_progress(ProcessingProgress(status="finished", operation="other"))

        output = plain(stream)
        assert "Processing media" in output
        assert "Processed media" in output

    def test_missing_operation_uses_generic_descriptions(self) -> None:
        console, stream = make_terminal()
        with TerminalProgress(console, transient=False) as reporter:
            reporter.processing_progress(
                ProcessingProgress(status="progress", out_time_seconds=1.0)
            )

        output = plain(stream)
        assert "Processing media" in output

    def test_repeated_processing_events_reuse_one_task(self) -> None:
        console, _ = make_terminal()
        reporter = TerminalProgress(console, transient=False)
        with reporter:
            reporter.processing_progress(
                ProcessingProgress(
                    status="started",
                    operation="merge",
                    duration_seconds=10.0,
                )
            )
            reporter.processing_progress(
                ProcessingProgress(
                    status="progress",
                    operation="merge",
                    out_time_seconds=3.0,
                    duration_seconds=10.0,
                )
            )
            reporter.processing_progress(
                ProcessingProgress(
                    status="finished",
                    operation="merge",
                    duration_seconds=10.0,
                )
            )
            progress = reporter._progress  # type: ignore[attr-defined]
            assert progress is not None
            processing_tasks = [
                task
                for task in progress.tasks
                if task.description
                in (
                    "Merging video and audio",
                    "Merged video and audio",
                )
            ]
            assert len(processing_tasks) == 1
            assert processing_tasks[0].finished is True

    def test_processing_hides_stage_and_completed_downloads(self) -> None:
        console, _ = make_terminal()
        reporter = TerminalProgress(console, transient=False)
        with reporter:
            reporter.stage("Downloading media")
            reporter.download_progress(
                DownloadProgress(
                    status="finished",
                    format_id="137",
                    downloaded_bytes=10,
                    total_bytes=10,
                )
            )
            reporter.processing_progress(
                ProcessingProgress(
                    status="started",
                    operation="merge",
                    duration_seconds=5.0,
                )
            )
            progress = reporter._progress  # type: ignore[attr-defined]
            assert progress is not None
            visible = [task for task in progress.tasks if task.visible]
            assert len(visible) == 1
            assert visible[0].description == "Merging video and audio"


class TestFailureAndInterruption:
    def test_exception_marks_unfinished_tasks_failed(self) -> None:
        console, stream = make_terminal()
        reporter = TerminalProgress(console, transient=False)

        with pytest.raises(RuntimeError):
            with reporter:
                reporter.stage("Downloading media")
                reporter.download_progress(
                    DownloadProgress(
                        status="downloading",
                        format_id="137",
                        downloaded_bytes=10,
                        total_bytes=100,
                    )
                )
                raise RuntimeError("boom")

        output = plain(stream)
        assert "Failed" in output
        assert reporter.enabled is False

    def test_keyboard_interrupt_marks_unfinished_tasks_interrupted(self) -> None:
        console, stream = make_terminal()
        reporter = TerminalProgress(console, transient=False)

        with pytest.raises(KeyboardInterrupt):
            with reporter:
                reporter.stage("Fetching media information")
                raise KeyboardInterrupt

        output = plain(stream)
        assert "Interrupted" in output
        assert reporter.enabled is False

    def test_finished_tasks_are_not_marked_failed(self) -> None:
        console, stream = make_terminal()
        reporter = TerminalProgress(console, transient=False)

        with pytest.raises(RuntimeError):
            with reporter:
                reporter.processing_progress(
                    ProcessingProgress(
                        status="finished",
                        operation="merge",
                        duration_seconds=5.0,
                    )
                )
                raise RuntimeError("late failure")

        output = plain(stream)
        assert "Completed (0:05)" in output
        assert "Failed" not in output


class TestProgressTrustworthiness:
    """The rendered progress must be derivable from the numbers it shows.

    A revised byte estimate previously moved the drawn bar backwards and the
    percentage with it. For segmented downloads the exact fragment counters now
    drive the bar and the percentage, and an estimate on its own never produces
    a percentage or a bar.
    """

    # Real numbers from an 8-segment yt-dlp run (fragment sizes uneven).
    SEQUENCE = (
        (200000, 3200000, 1, 8),
        (201024, 1600000, 1, 8),
        (400000, 2400000, 2, 8),
        (401024, 9455274, 2, 8),
    )

    def _render(self, events: list[DownloadProgress]) -> tuple[str, list[float]]:
        console, stream = make_terminal()
        bars: list[float] = []
        with TerminalProgress(console, transient=False) as reporter:
            for event in events:
                reporter.download_progress(event)
                progress = reporter._progress  # type: ignore[attr-defined]
                task = progress.tasks[0]
                assert task.total is not None
                bars.append(task.completed / task.total)
        return plain(stream), bars

    def test_bar_never_moves_backwards_in_fragment_mode(self) -> None:
        events = [
            DownloadProgress(
                status="downloading",
                format_id="hls-412",
                downloaded_bytes=downloaded,
                total_bytes_estimate=estimate,
                fragment_index=index,
                fragment_count=count,
                elapsed=float(index) * 5.0,
            )
            for downloaded, estimate, index, count in self.SEQUENCE
        ]

        output, bars = self._render(events)

        assert bars == sorted(bars)
        # 2/8 fragments is the last event's authoritative position.
        assert bars[-1] == 0.25
        assert "fragment 2/8 (25.0%)" in output

    def test_byte_ratio_is_not_rendered_as_a_percentage_when_it_would_invert(self) -> None:
        events = [
            DownloadProgress(
                status="downloading",
                format_id="hls-412",
                downloaded_bytes=downloaded,
                total_bytes_estimate=estimate,
                fragment_index=index,
                fragment_count=count,
            )
            for downloaded, estimate, index, count in self.SEQUENCE
        ]

        output, _ = self._render(events)

        # The final event's byte ratio is 4.2%, but the fragment position is
        # 25.0%; only the authoritative number is shown as a percentage.
        assert "4.2%" not in output
        assert "25.0%" in output

    def test_estimate_only_download_renders_no_percentage_and_no_bar(self) -> None:
        console, stream = make_terminal()
        with TerminalProgress(console, transient=False) as reporter:
            reporter.download_progress(
                DownloadProgress(
                    status="downloading",
                    format_id="137",
                    downloaded_bytes=500,
                    total_bytes_estimate=2000,
                )
            )

        output = plain(stream)
        assert "500 B / ~2.0 KiB" in output
        assert "%" not in output
        assert "\u2501" not in output

    def test_exact_total_still_renders_a_percentage_and_bar(self) -> None:
        console, stream = make_terminal()
        with TerminalProgress(console, transient=False) as reporter:
            reporter.download_progress(
                DownloadProgress(
                    status="downloading",
                    format_id="137",
                    downloaded_bytes=1024,
                    total_bytes=4096,
                )
            )

        output = plain(stream)
        assert "1.0 KiB / 4.0 KiB (25.0%)" in output
        assert "\u2501" in output

    def test_fragment_mode_shows_fragment_based_eta(self) -> None:
        console, stream = make_terminal()
        with TerminalProgress(console, transient=False) as reporter:
            reporter.download_progress(
                DownloadProgress(
                    status="downloading",
                    format_id="hls-412",
                    downloaded_bytes=1000,
                    total_bytes_estimate=9000,
                    fragment_index=5,
                    fragment_count=10,
                    elapsed=50.0,
                    eta=3.0,
                )
            )

        output = plain(stream)
        # 50s for 5 of 10 fragments -> 50s remaining, not the byte-estimate ETA.
        assert "ETA 0:50" in output
        assert "ETA 0:03" not in output

    def test_finished_download_does_not_claim_the_operation_is_complete(self) -> None:
        console, stream = make_terminal()
        with TerminalProgress(console, transient=False) as reporter:
            reporter.set_formats([video_format(), audio_format()])
            reporter.download_progress(
                DownloadProgress(
                    status="finished",
                    format_id="137",
                    downloaded_bytes=4 * 1024 * 1024,
                    total_bytes=4 * 1024 * 1024,
                )
            )

        output = plain(stream)
        assert "Downloaded video f137" in output
        assert "4.0 MiB transferred" in output
        # "Completed" is reserved for the operation's post-processing stage.
        assert "Completed" not in output
