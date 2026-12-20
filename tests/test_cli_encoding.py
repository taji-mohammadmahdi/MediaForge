"""Tests for CLI output under strict non-UTF-8 terminal encodings."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from rich.console import Console

from mediaforge_cli import __version__
from mediaforge_cli.cli import main
from mediaforge_cli.cli import download as download_command
from mediaforge_cli.cli import info as info_command
from mediaforge_cli.cli._output import SafeTextStream, make_console
from mediaforge_cli.cli._progress import TerminalProgress
from mediaforge_cli.downloader import DownloadedFile, DownloadResult
from mediaforge_cli.errors import NetworkError
from mediaforge_cli.extraction import ExtractionResult, MediaMetadata
from mediaforge_cli.formats import FormatSelection, MediaFormat
from mediaforge_cli.progress import DownloadProgress, ProcessingProgress

VALID_URL = "https://example.com/watch?v=abc123"
PERSIAN_TITLE = "سلام دنیا"
PERSIAN_DESCRIPTION = "توضیح فارسی"
PERSIAN_UPLOADER = "کاربر نمونه"
PERSIAN_ERROR = "خطای شبکه"
PERSIAN_FILENAME = "سلام.mp4"


class _TerminalTextIOWrapper(io.TextIOWrapper):
    def isatty(self) -> bool:
        return True


def make_text_stream(
    encoding: str, *, is_tty: bool = False
) -> tuple[io.TextIOWrapper, io.BytesIO]:
    raw = io.BytesIO()
    wrapper_type = _TerminalTextIOWrapper if is_tty else io.TextIOWrapper
    stream = wrapper_type(
        raw,
        encoding=encoding,
        errors="strict",
        write_through=True,
    )
    return stream, raw


def stream_text(stream: io.TextIOWrapper, raw: io.BytesIO) -> str:
    stream.flush()
    return raw.getvalue().decode(stream.encoding, "strict")


def make_extraction(
    *,
    title: str = PERSIAN_TITLE,
    description: str = PERSIAN_DESCRIPTION,
    uploader: str = PERSIAN_UPLOADER,
) -> ExtractionResult:
    return ExtractionResult(
        metadata=MediaMetadata(
            source_url=VALID_URL,
            webpage_url=VALID_URL,
            id="abc123",
            title=title,
            description=description,
            uploader=uploader,
            extractor="generic",
            duration=10.0,
        ),
        formats=(
            MediaFormat(
                format_id="18",
                ext="mp4",
                width=1280,
                height=720,
                vcodec="avc1",
                acodec="mp4a",
            ),
        ),
    )


def make_download_result(
    extraction: ExtractionResult,
    selection: FormatSelection,
    output_dir: Path,
) -> DownloadResult:
    directory = output_dir.resolve()
    path = directory / PERSIAN_FILENAME
    fmt = selection.formats[0]
    return DownloadResult(
        metadata=extraction.metadata,
        selection=selection,
        output_dir=directory,
        files=(
            DownloadedFile(
                format=fmt,
                path=path,
                size_bytes=2048,
            ),
        ),
    )


def install_text_streams(
    monkeypatch: pytest.MonkeyPatch,
    *,
    stdout_encoding: str,
    stderr_encoding: str,
    stdout_tty: bool = False,
    stderr_tty: bool = False,
) -> SimpleNamespace:
    out_stream, out_raw = make_text_stream(
        stdout_encoding, is_tty=stdout_tty
    )
    err_stream, err_raw = make_text_stream(
        stderr_encoding, is_tty=stderr_tty
    )
    monkeypatch.setattr(sys, "stdout", out_stream)
    monkeypatch.setattr(sys, "stderr", err_stream)
    return SimpleNamespace(
        out_stream=out_stream,
        out_raw=out_raw,
        err_stream=err_stream,
        err_raw=err_raw,
    )


class TestStrictNonUTF8Streams:
    def test_cp1252_stdout_info_output_does_not_crash(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        streams = install_text_streams(
            monkeypatch,
            stdout_encoding="cp1252",
            stderr_encoding="cp1252",
        )
        extraction = make_extraction()
        monkeypatch.setattr(
            info_command,
            "extract_media",
            lambda url, socket_timeout: extraction,
        )

        assert main(["info", VALID_URL]) == 0

        output = stream_text(streams.out_stream, streams.out_raw)
        errors = stream_text(streams.err_stream, streams.err_raw)
        assert "Title:" in output
        assert "?" in output
        assert PERSIAN_TITLE not in output
        assert PERSIAN_DESCRIPTION not in output
        assert "URL: https://example.com/watch?v=abc123" in output
        assert errors == ""
        assert "PYTHONIOENCODING" not in output + errors
        assert streams.out_stream.errors == "strict"
        assert streams.err_stream.errors == "strict"

    def test_cp1252_stderr_unicode_error_does_not_crash(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        streams = install_text_streams(
            monkeypatch,
            stdout_encoding="cp1252",
            stderr_encoding="cp1252",
        )

        def fail_extract(url: str, *, socket_timeout: object) -> None:
            raise NetworkError(f"{PERSIAN_ERROR} {PERSIAN_TITLE}")

        monkeypatch.setattr(info_command, "extract_media", fail_extract)

        assert main(["info", VALID_URL]) == 1

        output = stream_text(streams.out_stream, streams.out_raw)
        errors = stream_text(streams.err_stream, streams.err_raw)
        assert output == ""
        assert "Error:" in errors
        assert "?" in errors
        assert PERSIAN_ERROR not in errors
        assert PERSIAN_TITLE not in errors
        assert "PYTHONIOENCODING" not in errors
        assert streams.err_stream.errors == "strict"

    @pytest.mark.parametrize(
        ("stdout_encoding", "stderr_encoding", "unicode_in_stdout"),
        [
            ("cp1252", "utf-8", False),
            ("utf-8", "cp1252", True),
        ],
    )
    def test_stdout_and_stderr_consoles_handle_different_encodings(
        self,
        monkeypatch: pytest.MonkeyPatch,
        stdout_encoding: str,
        stderr_encoding: str,
        unicode_in_stdout: bool,
    ) -> None:
        streams = install_text_streams(
            monkeypatch,
            stdout_encoding=stdout_encoding,
            stderr_encoding=stderr_encoding,
        )
        stdout_console = make_console()
        stderr_console = make_console(stderr=True)

        stdout_console.print(PERSIAN_TITLE)
        stderr_console.print(PERSIAN_ERROR)

        output = stream_text(streams.out_stream, streams.out_raw)
        errors = stream_text(streams.err_stream, streams.err_raw)
        if unicode_in_stdout:
            assert PERSIAN_TITLE in output
            assert PERSIAN_ERROR not in errors
            assert "?" in errors
        else:
            assert PERSIAN_TITLE not in output
            assert "?" in output
            assert PERSIAN_ERROR in errors

    @pytest.mark.parametrize(
        ("stdout_encoding", "stderr_encoding", "unicode_in_stdout"),
        [
            ("cp1252", "utf-8", False),
            ("utf-8", "cp1252", True),
        ],
    )
    def test_download_progress_and_summary_use_independent_encodings(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        stdout_encoding: str,
        stderr_encoding: str,
        unicode_in_stdout: bool,
    ) -> None:
        streams = install_text_streams(
            monkeypatch,
            stdout_encoding=stdout_encoding,
            stderr_encoding=stderr_encoding,
            stderr_tty=True,
        )
        monkeypatch.setenv("TERM", "xterm-256color")
        monkeypatch.setenv("COLUMNS", "120")
        extraction = make_extraction()
        monkeypatch.setattr(
            download_command,
            "extract_media",
            lambda url, socket_timeout: extraction,
        )

        def fake_download(
            extraction_arg: ExtractionResult,
            selection_arg: FormatSelection,
            **kwargs: Any,
        ) -> DownloadResult:
            callback = kwargs.get("progress_callback")
            if callable(callback):
                callback(
                    DownloadProgress(
                        status="downloading",
                        filename=PERSIAN_FILENAME,
                        downloaded_bytes=1,
                        total_bytes=2,
                    )
                )
            output_dir = Path(str(kwargs["output_dir"])).expanduser()
            return make_download_result(
                extraction_arg, selection_arg, output_dir
            )

        monkeypatch.setattr(
            download_command, "download_media", fake_download
        )

        assert (
            main(
                [
                    "download",
                    VALID_URL,
                    "--no-process",
                    "--output",
                    str(tmp_path),
                ]
            )
            == 0
        )

        output = stream_text(streams.out_stream, streams.out_raw)
        errors = stream_text(streams.err_stream, streams.err_raw)
        assert "Format: 18" in output
        assert "Downloading" in errors
        if unicode_in_stdout:
            assert PERSIAN_TITLE in output
            assert ".mp4" in output
            assert PERSIAN_FILENAME not in errors
            assert "?" in errors
        else:
            assert PERSIAN_TITLE not in output
            assert PERSIAN_FILENAME not in output
            assert "?" in output
            assert ".mp4" in output
            assert PERSIAN_FILENAME in errors

    def test_help_version_and_argparse_errors_with_cp1252(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        streams = install_text_streams(
            monkeypatch,
            stdout_encoding="cp1252",
            stderr_encoding="cp1252",
        )

        with pytest.raises(SystemExit) as excinfo:
            main(["--help"])
        assert excinfo.value.code == 0
        help_output = stream_text(
            streams.out_stream, streams.out_raw
        )
        assert "usage: mediaforge-cli" in help_output
        assert "download" in help_output
        assert stream_text(streams.err_stream, streams.err_raw) == ""

        streams = install_text_streams(
            monkeypatch,
            stdout_encoding="cp1252",
            stderr_encoding="cp1252",
        )
        with pytest.raises(SystemExit) as excinfo:
            main(["--version"])
        assert excinfo.value.code == 0
        version_output = stream_text(
            streams.out_stream, streams.out_raw
        )
        assert version_output in (
            f"mediaforge-cli {__version__}\n",
            f"mediaforge-cli {__version__}\r\n",
        )

        streams = install_text_streams(
            monkeypatch,
            stdout_encoding="cp1252",
            stderr_encoding="cp1252",
        )
        with pytest.raises(SystemExit) as excinfo:
            main(
                [
                    "download",
                    VALID_URL,
                    "--quality",
                    PERSIAN_TITLE,
                ]
            )
        assert excinfo.value.code == 2
        error_output = stream_text(
            streams.err_stream, streams.err_raw
        )
        assert stream_text(streams.out_stream, streams.out_raw) == ""
        assert "usage: mediaforge-cli download" in error_output
        assert "Unsupported quality" in error_output
        assert "?" in error_output
        assert PERSIAN_TITLE not in error_output
        assert "PYTHONIOENCODING" not in error_output

    def test_utf8_output_preserves_unicode_and_ascii_exactly(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        streams = install_text_streams(
            monkeypatch,
            stdout_encoding="utf-8",
            stderr_encoding="utf-8",
        )
        extraction = make_extraction()
        monkeypatch.setattr(
            info_command,
            "extract_media",
            lambda url, socket_timeout: extraction,
        )

        assert main(["info", VALID_URL]) == 0

        output = stream_text(streams.out_stream, streams.out_raw)
        errors = stream_text(streams.err_stream, streams.err_raw)
        assert f"Title: {PERSIAN_TITLE}" in output
        assert f"Uploader: {PERSIAN_UPLOADER}" in output
        assert f"Description: {PERSIAN_DESCRIPTION}" in output
        assert "URL: https://example.com/watch?v=abc123" in output
        assert "Available formats (1)" in output
        assert errors == ""
        assert "PYTHONIOENCODING" not in output

    def test_real_cli_process_with_strict_cp1252_streams(
        self,
        tmp_path: Path,
    ) -> None:
        result_path = tmp_path / "result.json"
        title_literal = ascii(PERSIAN_TITLE)
        script = (
            "import io, json, sys\n"
            "from pathlib import Path\n"
            "out_raw = io.BytesIO()\n"
            "err_raw = io.BytesIO()\n"
            "out = io.TextIOWrapper(out_raw, encoding='cp1252', "
            "errors='strict', write_through=True)\n"
            "err = io.TextIOWrapper(err_raw, encoding='cp1252', "
            "errors='strict', write_through=True)\n"
            "sys.stdout = out\n"
            "sys.stderr = err\n"
            "from mediaforge_cli.cli import main\n"
            "from mediaforge_cli.cli import info as info_command\n"
            "from mediaforge_cli.extraction import ExtractionResult, "
            "MediaMetadata\n"
            "from mediaforge_cli.formats import MediaFormat\n"
            "url = 'https://example.com/watch?v=abc123'\n"
            f"title = {title_literal}\n"
            "extraction = ExtractionResult(\n"
            "    metadata=MediaMetadata(\n"
            "        source_url=url, webpage_url=url, id='abc123', title=title\n"
            "    ),\n"
            "    formats=(\n"
            "        MediaFormat(\n"
            "            format_id='18', ext='mp4', width=1280, height=720,\n"
            "            vcodec='avc1', acodec='mp4a',\n"
            "        ),\n"
            "    ),\n"
            ")\n"
            "info_command.extract_media = lambda url, socket_timeout: "
            "extraction\n"
            "code = main(['info', url])\n"
            "out.flush()\n"
            "err.flush()\n"
            "result = {\n"
            "    'code': code,\n"
            "    'out': out_raw.getvalue().decode('cp1252', 'strict'),\n"
            "    'err': err_raw.getvalue().decode('cp1252', 'strict'),\n"
            "}\n"
            "Path(sys.argv[1]).write_text(\n"
            "    json.dumps(result), encoding='utf-8'\n"
            ")\n"
        )
        env = os.environ.copy()
        env["PYTHONUTF8"] = "0"
        completed = subprocess.run(
            [sys.executable, "-c", script, str(result_path)],
            capture_output=True,
            env=env,
            timeout=30,
            check=False,
        )

        assert completed.returncode == 0, completed.stderr.decode(
            "utf-8", "replace"
        )
        result = json.loads(result_path.read_text(encoding="utf-8"))
        assert result["code"] == 0
        assert "Title:" in result["out"]
        assert "?" in result["out"]
        assert PERSIAN_TITLE not in result["out"]
        assert result["err"] == ""
        assert "PYTHONIOENCODING" not in result["out"]


class TestRichAndProgressWithSafeStreams:
    @pytest.mark.parametrize(
        ("encoding", "preserves_unicode"),
        [("utf-8", True), ("cp1252", False)],
    )
    def test_rich_markup_and_colors_survive_safe_stream(
        self,
        encoding: str,
        preserves_unicode: bool,
    ) -> None:
        stream, raw = make_text_stream(encoding, is_tty=True)
        console = Console(
            file=SafeTextStream(stream),
            force_terminal=True,
            color_system="standard",
            legacy_windows=False,
            width=80,
        )

        console.print(f"[bold red]{PERSIAN_TITLE}[/bold red] Hello")

        output = stream_text(stream, raw)
        assert "\x1b[" in output
        assert "Hello" in output
        if preserves_unicode:
            assert PERSIAN_TITLE in output
        else:
            assert PERSIAN_TITLE not in output
            assert "?" in output

    def test_progress_rendering_survives_cp1252_stderr(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        streams = install_text_streams(
            monkeypatch,
            stdout_encoding="cp1252",
            stderr_encoding="cp1252",
            stderr_tty=True,
        )
        monkeypatch.setenv("TERM", "xterm-256color")
        monkeypatch.setenv("COLUMNS", "120")
        console = make_console(stderr=True)
        reporter = TerminalProgress(console, transient=False)

        assert reporter.enabled is True
        with reporter:
            reporter.download_progress(
                DownloadProgress(
                    status="error",
                    filename=PERSIAN_FILENAME,
                    message=PERSIAN_ERROR,
                )
            )
            reporter.processing_progress(
                ProcessingProgress(
                    status="started",
                    operation="merge",
                    duration_seconds=10.0,
                )
            )
            assert reporter.enabled is True

        errors = stream_text(streams.err_stream, streams.err_raw)
        assert "Download failed" in errors
        assert "Failed:" in errors
        assert "Merging video and audio" in errors
        assert "?" in errors
        assert PERSIAN_ERROR not in errors
        assert PERSIAN_FILENAME not in errors
        assert "PYTHONIOENCODING" not in errors


class TestStreamIsolation:
    def test_main_does_not_reconfigure_standard_streams(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        streams = install_text_streams(
            monkeypatch,
            stdout_encoding="cp1252",
            stderr_encoding="cp1252",
        )
        extraction = make_extraction()
        monkeypatch.setattr(
            info_command,
            "extract_media",
            lambda url, socket_timeout: extraction,
        )

        assert main(["info", VALID_URL]) == 0

        assert sys.stdout is streams.out_stream
        assert sys.stderr is streams.err_stream
        assert streams.out_stream.errors == "strict"
        assert streams.err_stream.errors == "strict"
        with pytest.raises(UnicodeEncodeError):
            streams.out_stream.write(PERSIAN_TITLE)

    def test_library_import_does_not_replace_standard_streams(self) -> None:
        script = (
            "import io, sys\n"
            "out_raw = io.BytesIO()\n"
            "err_raw = io.BytesIO()\n"
            "out = io.TextIOWrapper(out_raw, encoding='cp1252', "
            "errors='strict', write_through=True)\n"
            "err = io.TextIOWrapper(err_raw, encoding='cp1252', "
            "errors='strict', write_through=True)\n"
            "sys.stdout = out\n"
            "sys.stderr = err\n"
            "import mediaforge_cli.cli\n"
            "assert sys.stdout is out\n"
            "assert sys.stderr is err\n"
            "assert out.errors == 'strict'\n"
            "assert err.errors == 'strict'\n"
        )
        completed = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            timeout=30,
            check=False,
        )

        assert completed.returncode == 0, completed.stderr.decode(
            "utf-8", "replace"
        )

    def test_safe_stream_handles_stream_without_encoding_attribute(
        self,
    ) -> None:
        class NoEncodingStrictStream:
            def __init__(self) -> None:
                self.parts: list[str] = []

            def write(self, text: str) -> int:
                text.encode("cp1252", "strict")
                self.parts.append(text)
                return len(text)

            def flush(self) -> None:
                pass

        stream = NoEncodingStrictStream()
        SafeTextStream(stream).write(PERSIAN_TITLE)  # type: ignore[arg-type]

        assert "".join(stream.parts) == "???? ????"
