"""Regression and security tests for HLS MPEG-TS container correction.

These tests use synthetic local media, loopback HTTP fixtures, and real
yt-dlp, FFmpeg, and FFprobe. No external network access is used.
"""

from __future__ import annotations

import http.server
import os
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ._integration_helpers import (
    FFMPEG_PATH,
    FFPROBE_PATH,
    available_encoders,
    require_tool,
    run_real_ffmpeg,
)
from mediaforge_cli import _network
from mediaforge_cli import downloader as downloader_module
from mediaforge_cli import ffmpeg as ffmpeg_module
from mediaforge_cli import validation as validation_module
from mediaforge_cli.cli import download as download_command
from mediaforge_cli.cli import main
from mediaforge_cli.downloader import download_media
from mediaforge_cli.errors import (
    FFmpegExecutionError,
    FFmpegNotFoundError,
    InvalidMediaFormatError,
)
from mediaforge_cli.extraction import (
    ExtractionResult,
    MediaMetadata,
    extract_media,
)
from mediaforge_cli.formats import FormatSelection, MediaFormat, select_format
from mediaforge_cli.validation import MetadataOutcome, inspect_media

requires_real_ffmpeg = pytest.mark.skipif(
    FFMPEG_PATH is None or FFPROBE_PATH is None,
    reason="FFmpeg and FFprobe are required for HLS container tests",
)


class _FixtureHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.server.hits.append(self.path)
        route = self.server.routes.get(self.path)
        if route is None:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        status, headers, body = route
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args: Any) -> None:
        pass


class _FixtureServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _FixtureHandler)
        self.routes: dict[str, tuple[int, dict[str, str], bytes]] = {}
        self.hits: list[str] = []


@contextmanager
def _running_server(
    routes: Mapping[str, tuple[int, dict[str, str], bytes]],
) -> Iterator[tuple[_FixtureServer, int]]:
    server = _FixtureServer()
    server.routes.update(routes)
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.05},
        daemon=True,
    )
    thread.start()
    try:
        yield server, server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)


@pytest.fixture(autouse=True)
def clear_proxy_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
    ):
        monkeypatch.delenv(name, raising=False)


def _install_dns(
    monkeypatch: pytest.MonkeyPatch,
    mapping: Mapping[str, Any],
) -> None:
    original = socket.getaddrinfo

    def fake_getaddrinfo(
        host: str,
        port: Any,
        *args: Any,
        **kwargs: Any,
    ) -> list[Any]:
        if host not in mapping:
            return original(host, port, *args, **kwargs)
        resolved = mapping[host]
        addresses = [resolved] if isinstance(resolved, str) else list(resolved)
        results: list[Any] = []
        for address in addresses:
            results.extend(original(address, port, *args, **kwargs))
        return results

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)


def _allow_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    original = _network.is_restricted_address

    def classify(address: Any) -> bool:
        if str(address) == "127.0.0.1":
            return False
        return original(address)

    monkeypatch.setattr(_network, "is_restricted_address", classify)


def _hls_routes(
    *,
    segment: bytes,
    video: bool = True,
) -> dict[str, tuple[int, dict[str, str], bytes]]:
    media_manifest = (
        b"#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:2\n"
        b"#EXTINF:2.0,\nseg.ts\n#EXT-X-ENDLIST\n"
    )
    return {
        "/master.m3u8": (
            200,
            {"Content-Type": "application/vnd.apple.mpegurl"},
            (
                b"#EXTM3U\n"
                b"#EXT-X-STREAM-INF:BANDWIDTH=1000000,"
                b'RESOLUTION=64x48,CODECS="avc1.42c01e,mp4a.40.2"\n'
                b"media.m3u8\n"
            ),
        ),
        "/media.m3u8": (
            200,
            {"Content-Type": "application/vnd.apple.mpegurl"},
            media_manifest,
        ),
        "/audio.m3u8": (
            200,
            {"Content-Type": "application/vnd.apple.mpegurl"},
            media_manifest,
        ),
        "/seg.ts": (
            200,
            {"Content-Type": "video/mp2t" if video else "audio/mp2t"},
            segment,
        ),
    }


def _hls_extraction(source_url: str, *, ext: str) -> ExtractionResult:
    video = ext == "mp4"
    fmt = MediaFormat(
        format_id="0",
        ext=ext,
        width=64 if video else None,
        height=48 if video else None,
        vcodec="avc1" if video else "none",
        acodec="mp4a" if video else "aac",
        protocol="m3u8_native",
    )
    return ExtractionResult(
        metadata=MediaMetadata(
            source_url=source_url,
            title="HLS Video",
            id="hls-video",
        ),
        formats=(fmt,),
    )


def _fake_ytdl(monkeypatch: pytest.MonkeyPatch, content: bytes) -> type:
    class FakeYoutubeDL:
        instances: list[FakeYoutubeDL] = []

        def __init__(self, options: dict[str, Any]) -> None:
            self.options = options
            type(self).instances.append(self)

        def __enter__(self) -> FakeYoutubeDL:
            return self

        def __exit__(self, *args: object) -> bool:
            return False

        def extract_info(self, url: str, download: bool = True) -> dict[str, Any]:
            path = Path(self.options["outtmpl"]["default"].replace("%%", "%"))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
            assert self.options["fixup"] == "never"
            format_id = self.options["format"]
            return {
                "format_id": format_id,
                "filepath": str(path),
                "requested_downloads": [{"format_id": format_id, "filepath": str(path)}],
            }

    monkeypatch.setattr(downloader_module, "YoutubeDL", FakeYoutubeDL)
    return FakeYoutubeDL


def _recording_subprocess(
    monkeypatch: pytest.MonkeyPatch,
    option_records: list[dict[str, Any]] | None = None,
) -> list[list[str]]:
    commands: list[list[str]] = []
    original_ffmpeg = ffmpeg_module.run_bounded_subprocess
    original_validation = validation_module.run_bounded_subprocess

    def record_ffmpeg(command: list[str], **kwargs: Any) -> Any:
        commands.append(list(command))
        if option_records is not None:
            option_records.append(dict(kwargs))
        return original_ffmpeg(command, **kwargs)

    def record_validation(command: list[str], **kwargs: Any) -> Any:
        commands.append(list(command))
        if option_records is not None:
            option_records.append(dict(kwargs))
        return original_validation(command, **kwargs)

    monkeypatch.setattr(ffmpeg_module, "run_bounded_subprocess", record_ffmpeg)
    monkeypatch.setattr(validation_module, "run_bounded_subprocess", record_validation)
    return commands


def _make_launcher(directory: Path, name: str, body: str) -> Path:
    script = directory / f"{name}.py"
    script.write_text(body, encoding="utf-8")
    if os.name == "nt":
        launcher = directory / f"{name}.cmd"
        launcher.write_text(
            f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n',
            encoding="ascii",
        )
        return launcher
    launcher = directory / name
    launcher.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n',
        encoding="utf-8",
    )
    launcher.chmod(0o755)
    return launcher


def _assert_local_protocol_whitelist(commands: list[list[str]]) -> None:
    assert commands
    ffmpeg_commands = [cmd for cmd in commands if "ffmpeg" in Path(cmd[0]).name]
    assert ffmpeg_commands
    for command in commands:
        assert "-protocol_whitelist" in command
        index = command.index("-protocol_whitelist")
        assert command[index + 1] == "file,crypto,data"
        assert all("http://" not in arg and "https://" not in arg for arg in command)
    assert any(
        "-c" in command
        and command.index("-c") + 1 < len(command)
        and command[command.index("-c") + 1] == "copy"
        for command in ffmpeg_commands
    )


@pytest.fixture(scope="module")
def generated_media(tmp_path_factory: pytest.TempPathFactory) -> SimpleNamespace:
    ffmpeg = require_tool(FFMPEG_PATH, "ffmpeg")
    require_tool(FFPROBE_PATH, "ffprobe")
    encoders = available_encoders(ffmpeg)
    if not {"libx264", "aac"} <= encoders:
        pytest.skip("FFmpeg encoders libx264 and aac are required")
    root = tmp_path_factory.mktemp("mediaforge-hls-container")
    video_segment = root / "video.ts"
    audio_segment = root / "audio.ts"
    valid_mp4 = root / "valid.mp4"
    valid_m4a = root / "valid.m4a"
    run_real_ffmpeg(
        [
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=64x48:rate=10:duration=2",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=44100:duration=2",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "64k",
            "-f",
            "mpegts",
            str(video_segment),
        ]
    )
    run_real_ffmpeg(
        [
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=44100:duration=2",
            "-vn",
            "-c:a",
            "aac",
            "-b:a",
            "64k",
            "-f",
            "mpegts",
            str(audio_segment),
        ]
    )
    run_real_ffmpeg(
        [
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=64x48:rate=10:duration=1",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=44100:duration=1",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "64k",
            str(valid_mp4),
        ]
    )
    run_real_ffmpeg(
        [
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=44100:duration=1",
            "-vn",
            "-c:a",
            "aac",
            "-b:a",
            "64k",
            str(valid_m4a),
        ]
    )
    video_bytes = video_segment.read_bytes()
    audio_bytes = audio_segment.read_bytes()
    assert video_bytes.startswith(b"\x47")
    assert audio_bytes.startswith(b"\x47")
    return SimpleNamespace(
        video_segment=video_bytes,
        audio_segment=audio_bytes,
        mp4=valid_mp4.read_bytes(),
        m4a=valid_m4a.read_bytes(),
    )


@requires_real_ffmpeg
class TestHlsDownloadContainerFixup:
    def test_native_hls_mp4_publishes_actual_mp4_with_local_whitelist(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        generated_media: SimpleNamespace,
    ) -> None:
        routes = _hls_routes(segment=generated_media.video_segment)
        commands: list[list[str]] = []
        with _running_server(routes) as (server, port):
            _allow_loopback(monkeypatch)
            _install_dns(monkeypatch, {"public.test": "127.0.0.1"})
            commands = _recording_subprocess(monkeypatch)
            extraction = extract_media(
                f"http://public.test:{port}/master.m3u8",
                socket_timeout=2.0,
            )
            assert len(extraction.formats) == 1
            fmt = extraction.formats[0]
            assert fmt.ext == "mp4"
            assert fmt.height == 48
            assert fmt.protocol is not None
            assert fmt.protocol.startswith("m3u8")
            selection = select_format(extraction.formats, "1080p")
            output_dir = tmp_path / "downloads"

            result = download_media(
                extraction,
                selection,
                output_dir=output_dir,
                socket_timeout=2.0,
            )

            assert result.completed is True
            output = result.primary_path
            assert output.name == "master.mp4"
            assert output.suffix == ".mp4"
            assert output.read_bytes() != generated_media.video_segment
            info = inspect_media(output)
            assert info.container == "mp4"
            assert info.format_name is not None
            assert "mp4" in info.format_name.lower()
            assert info.has_video is True
            assert info.has_audio is True
            assert info.video_codec == "h264"
            assert info.audio_codec == "aac"
            assert {entry.name for entry in output_dir.iterdir()} == {output.name}
            assert any(hit == "/master.m3u8" for hit in server.hits)
            assert any(hit == "/seg.ts" for hit in server.hits)
        _assert_local_protocol_whitelist(commands)

    def test_native_hls_m4a_publishes_mp4_container_with_m4a_name(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        generated_media: SimpleNamespace,
    ) -> None:
        routes = _hls_routes(
            segment=generated_media.audio_segment,
            video=False,
        )
        with _running_server(routes) as (_server, port):
            _allow_loopback(monkeypatch)
            _install_dns(monkeypatch, {"public.test": "127.0.0.1"})
            url = f"http://public.test:{port}/audio.m3u8"
            extraction = _hls_extraction(url, ext="m4a")
            output_dir = tmp_path / "downloads"

            result = download_media(
                extraction,
                FormatSelection(audio=extraction.formats[0]),
                output_dir=output_dir,
                socket_timeout=2.0,
            )

            output = result.primary_path
            assert output.name == "HLS Video.m4a"
            assert output.suffix == ".m4a"
            info = inspect_media(output)
            assert info.container == "mp4"
            assert info.format_name is not None
            assert "mp4" in info.format_name.lower()
            assert info.has_video is False
            assert info.has_audio is True
            assert info.audio_codec == "aac"
            assert {entry.name for entry in output_dir.iterdir()} == {output.name}

    def test_hls_fixup_uses_configured_executable_paths(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        generated_media: SimpleNamespace,
    ) -> None:
        _fake_ytdl(monkeypatch, generated_media.video_segment)
        fmt = MediaFormat(
            format_id="hls-1080",
            ext="mp4",
            width=64,
            height=48,
            vcodec="avc1",
            acodec="mp4a",
            protocol="m3u8_native",
        )
        extraction = ExtractionResult(
            metadata=MediaMetadata(
                source_url="https://example.com/watch?v=abc123",
                title="Configured Tools",
                id="abc123",
            ),
            formats=(fmt,),
        )
        source_fmt = str(Path(FFMPEG_PATH).resolve())
        probe_fmt = str(Path(FFPROBE_PATH).resolve())
        recorded: list[tuple[object, object]] = []
        original_remux = ffmpeg_module._remux_media_impl

        def record(source_path: object, **kwargs: object) -> object:
            recorded.append(
                (
                    kwargs.get("ffmpeg_executable"),
                    kwargs.get("ffprobe_executable"),
                )
            )
            return original_remux(source_path, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(ffmpeg_module, "_remux_media_impl", record)
        output_dir = tmp_path / "downloads"

        result = download_media(
            extraction,
            FormatSelection(video=fmt),
            output_dir=output_dir,
            ffmpeg_executable=source_fmt,
            ffprobe_executable=probe_fmt,
        )

        assert result.primary_path.is_file()
        assert recorded
        assert recorded[0][0] == source_fmt
        assert isinstance(recorded[0][1], Path)
        assert str(recorded[0][1]) == probe_fmt

    def test_hls_fixup_fails_closed_when_ffmpeg_is_missing(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        generated_media: SimpleNamespace,
    ) -> None:
        _fake_ytdl(monkeypatch, generated_media.video_segment)

        def missing_ffmpeg(executable: object = None) -> Path:
            raise FFmpegNotFoundError("FFmpeg executable not found: simulated")

        monkeypatch.setattr(ffmpeg_module, "find_ffmpeg", missing_ffmpeg)
        fmt = MediaFormat(
            format_id="hls-1080",
            ext="mp4",
            width=64,
            height=48,
            vcodec="avc1",
            acodec="mp4a",
            protocol="m3u8_native",
        )
        extraction = ExtractionResult(
            metadata=MediaMetadata(
                source_url="https://example.com/watch?v=abc123",
                title="Missing FFmpeg",
                id="abc123",
            ),
            formats=(fmt,),
        )
        output_dir = tmp_path / "downloads"

        with pytest.raises(FFmpegNotFoundError, match="simulated"):
            download_media(
                extraction,
                FormatSelection(video=fmt),
                output_dir=output_dir,
            )

        assert output_dir.exists()
        assert list(output_dir.iterdir()) == []

    def test_hls_fixup_fails_closed_with_invalid_custom_ffmpeg(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        generated_media: SimpleNamespace,
    ) -> None:
        _fake_ytdl(monkeypatch, generated_media.video_segment)
        fmt = MediaFormat(
            format_id="hls-1080",
            ext="mp4",
            width=64,
            height=48,
            vcodec="avc1",
            acodec="mp4a",
            protocol="m3u8_native",
        )
        extraction = ExtractionResult(
            metadata=MediaMetadata(
                source_url="https://example.com/watch?v=abc123",
                title="Invalid FFmpeg",
                id="abc123",
            ),
            formats=(fmt,),
        )
        output_dir = tmp_path / "downloads"

        with pytest.raises(FFmpegNotFoundError):
            download_media(
                extraction,
                FormatSelection(video=fmt),
                output_dir=output_dir,
                ffmpeg_executable=tmp_path / "missing-ffmpeg",
            )

        assert output_dir.exists()
        assert list(output_dir.iterdir()) == []

    def test_hls_fixup_ffmpeg_failure_preserves_error_and_cleans_up(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        generated_media: SimpleNamespace,
    ) -> None:
        _fake_ytdl(monkeypatch, generated_media.video_segment)

        def failing_ffmpeg(*args: object, **kwargs: object) -> None:
            raise FFmpegExecutionError(
                "FFmpeg failed with exit code 1: simulated",
                command=["ffmpeg"],
                returncode=1,
                stderr="simulated",
            )

        monkeypatch.setattr(ffmpeg_module, "_run_ffmpeg", failing_ffmpeg)
        fmt = MediaFormat(
            format_id="hls-1080",
            ext="mp4",
            width=64,
            height=48,
            vcodec="avc1",
            acodec="mp4a",
            protocol="m3u8_native",
        )
        extraction = ExtractionResult(
            metadata=MediaMetadata(
                source_url="https://example.com/watch?v=abc123",
                title="FFmpeg Failure",
                id="abc123",
            ),
            formats=(fmt,),
        )
        output_dir = tmp_path / "downloads"

        with pytest.raises(FFmpegExecutionError, match="simulated"):
            download_media(
                extraction,
                FormatSelection(video=fmt),
                output_dir=output_dir,
            )

        assert output_dir.exists()
        assert list(output_dir.iterdir()) == []

    def test_hls_fixup_accepts_detected_result_container_and_reports_diagnostic(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        generated_media: SimpleNamespace,
    ) -> None:
        _fake_ytdl(monkeypatch, generated_media.video_segment)
        original_remux = ffmpeg_module._remux_media_impl

        def wrong_container(source_path: object, **kwargs: object) -> object:
            kwargs["container"] = "mkv"
            return original_remux(source_path, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(ffmpeg_module, "_remux_media_impl", wrong_container)
        fmt = MediaFormat(
            format_id="hls-1080",
            ext="mp4",
            width=64,
            height=48,
            vcodec="avc1",
            acodec="mp4a",
            protocol="m3u8_native",
        )
        extraction = ExtractionResult(
            metadata=MediaMetadata(
                source_url="https://example.com/watch?v=abc123",
                title="Wrong Container",
                id="abc123",
            ),
            formats=(fmt,),
        )
        output_dir = tmp_path / "downloads"

        result = download_media(
            extraction,
            FormatSelection(video=fmt),
            output_dir=output_dir,
        )

        output = result.primary_path
        assert output == output_dir.resolve() / "Wrong Container.mkv"
        assert output.is_file()
        info = inspect_media(output)
        assert info.container == "mkv"
        assert len(result.container_checks) == 1
        check = result.container_checks[0]
        assert check.expected == "mp4"
        assert check.actual == "mkv"
        assert check.outcome is MetadataOutcome.DIFFERENT
        assert {entry.name for entry in output_dir.iterdir()} == {output.name}

    def test_non_hls_downloads_do_not_invoke_hls_fixup(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        generated_media: SimpleNamespace,
    ) -> None:
        for extension, content, vcodec, acodec in (
            ("mp4", generated_media.mp4, "avc1", "mp4a"),
            ("m4a", generated_media.m4a, "none", "aac"),
        ):
            _fake_ytdl(monkeypatch, content)

            def should_not_run(*args: object, **kwargs: object) -> object:
                raise AssertionError("HLS fixup should not run for non-HLS")

            monkeypatch.setattr(ffmpeg_module, "_remux_media_impl", should_not_run)
            video = extension == "mp4"
            fmt = MediaFormat(
                format_id=f"non-hls-{extension}",
                ext=extension,
                width=64 if video else None,
                height=48 if video else None,
                vcodec=vcodec,
                acodec=acodec,
                protocol="https",
            )
            extraction = ExtractionResult(
                metadata=MediaMetadata(
                    source_url="https://example.com/watch?v=abc123",
                    title=f"Non HLS {extension}",
                    id="abc123",
                ),
                formats=(fmt,),
            )
            output_dir = tmp_path / f"non-hls-{extension}"

            result = download_media(
                extraction,
                FormatSelection(video=fmt) if video else FormatSelection(audio=fmt),
                output_dir=output_dir,
            )

            assert result.primary_path.suffix == f".{extension}"
            assert result.primary_path.read_bytes() == content

    def test_cli_no_process_still_corrects_hls_container(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        generated_media: SimpleNamespace,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        routes = _hls_routes(segment=generated_media.video_segment)
        with _running_server(routes) as (server, port):
            _allow_loopback(monkeypatch)
            _install_dns(monkeypatch, {"public.test": "127.0.0.1"})
            url = f"http://public.test:{port}/master.m3u8"
            extraction = extract_media(url, socket_timeout=2.0)
            monkeypatch.setattr(download_command, "extract_media", lambda *a, **k: extraction)
            output_dir = tmp_path / "downloads"

            assert (
                main(
                    [
                        "download",
                        url,
                        "--quality",
                        "best",
                        "--filename",
                        "NoProcess",
                        "--process-timeout",
                        "5",
                        "--no-process",
                        "--output",
                        str(output_dir),
                    ]
                )
                == 0
            )

            output = output_dir / "NoProcess.mp4"
            assert output.is_file()
            info = inspect_media(output)
            assert info.container == "mp4"
            assert "Downloaded files:" in capsys.readouterr().out
            assert any(hit == "/seg.ts" for hit in server.hits)

    def test_hls_fixup_propagates_process_timeout_to_media_tools(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        generated_media: SimpleNamespace,
    ) -> None:
        routes = _hls_routes(segment=generated_media.video_segment)
        commands: list[list[str]] = []
        option_records: list[dict[str, Any]] = []
        with _running_server(routes) as (_server, port):
            _allow_loopback(monkeypatch)
            _install_dns(monkeypatch, {"public.test": "127.0.0.1"})
            commands = _recording_subprocess(monkeypatch, option_records)
            extraction = extract_media(
                f"http://public.test:{port}/master.m3u8",
                socket_timeout=2.0,
            )
            selection = select_format(extraction.formats, "best")
            output_dir = tmp_path / "downloads"

            result = download_media(
                extraction,
                selection,
                output_dir=output_dir,
                socket_timeout=2.0,
                process_timeout=7.5,
            )

            assert result.primary_path.is_file()
        assert commands
        assert option_records
        assert all(record.get("timeout") == 7.5 for record in option_records)

    def test_hls_fixup_timeout_terminates_ffmpeg_and_cleans_up(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        generated_media: SimpleNamespace,
    ) -> None:
        _fake_ytdl(monkeypatch, generated_media.video_segment)
        launcher = _make_launcher(
            tmp_path,
            "slow-ffmpeg",
            """\
import sys
import time
from pathlib import Path

Path(sys.argv[-1]).write_bytes(b"partial")
time.sleep(30)
""",
        )
        monkeypatch.setattr(ffmpeg_module, "find_ffmpeg", lambda executable=None: launcher)
        # Capture the real spawned process id instead of asking the child to
        # write a file within a scheduling window. The launcher execs the
        # interpreter, so this pid is the slow FFmpeg stand-in itself.
        original_popen = subprocess.Popen
        launched_pids: list[int] = []

        def recording_popen(*args: Any, **kwargs: Any) -> Any:
            process = original_popen(*args, **kwargs)
            launched_pids.append(process.pid)
            return process

        monkeypatch.setattr(subprocess, "Popen", recording_popen)
        fmt = MediaFormat(
            format_id="hls-1080",
            ext="mp4",
            width=64,
            height=48,
            vcodec="avc1",
            acodec="mp4a",
            protocol="m3u8_native",
        )
        extraction = ExtractionResult(
            metadata=MediaMetadata(
                source_url="https://example.com/watch?v=abc123",
                title="Timeout HLS",
                id="abc123",
            ),
            formats=(fmt,),
        )
        output_dir = tmp_path / "downloads"
        process_timeout = 2.0
        started_at = time.monotonic()

        with pytest.raises(FFmpegExecutionError, match="timed out") as excinfo:
            download_media(
                extraction,
                FormatSelection(video=fmt),
                output_dir=output_dir,
                ffmpeg_executable=launcher,
                process_timeout=process_timeout,
            )

        elapsed = time.monotonic() - started_at
        # The exception type and its cause prove the timeout fired; the lower
        # bound confirms it waited for the configured interval instead of
        # failing early. No fragile wall-clock ceiling is asserted.
        assert elapsed >= process_timeout - 0.05
        assert excinfo.value.returncode is None
        assert isinstance(excinfo.value.__cause__, subprocess.TimeoutExpired)
        assert output_dir.exists()
        assert list(output_dir.iterdir()) == []
        assert not any(
            path.name.startswith(".mediaforge-cli-download-") for path in tmp_path.rglob("*")
        )
        assert launched_pids
        if os.name == "posix":
            for pid in launched_pids:
                with pytest.raises(ProcessLookupError):
                    os.kill(pid, 0)

    @pytest.mark.parametrize(
        ("process_timeout", "expected_error"),
        [
            (0, ValueError),
            (-1, ValueError),
            (float("nan"), ValueError),
            (float("inf"), ValueError),
            (True, TypeError),
            ("5", TypeError),
        ],
    )
    def test_hls_fixup_rejects_invalid_process_timeout(
        self,
        tmp_path: Path,
        generated_media: SimpleNamespace,
        process_timeout: object,
        expected_error: type[Exception],
    ) -> None:
        fmt = MediaFormat(
            format_id="hls-1080",
            ext="mp4",
            width=64,
            height=48,
            vcodec="avc1",
            acodec="mp4a",
            protocol="m3u8_native",
        )
        extraction = ExtractionResult(
            metadata=MediaMetadata(
                source_url="https://example.com/watch?v=abc123",
                title="Invalid Timeout",
                id="abc123",
            ),
            formats=(fmt,),
        )
        output_dir = tmp_path / "downloads"

        with pytest.raises(expected_error):
            download_media(
                extraction,
                FormatSelection(video=fmt),
                output_dir=output_dir,
                process_timeout=process_timeout,  # type: ignore[arg-type]
            )

        assert not output_dir.exists()

    def test_hls_fixup_protocol_whitelist_blocks_embedded_http_playlist(
        self,
        tmp_path: Path,
    ) -> None:
        local_server = _FixtureServer()
        local_server.routes["/segment.ts"] = (
            200,
            {"Content-Type": "video/mp2t"},
            b"fixture",
        )
        thread = threading.Thread(
            target=local_server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )
        thread.start()
        playlist = tmp_path / "embedded.m3u8"
        port = local_server.server_address[1]
        playlist.write_text(
            "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:10\n"
            f"#EXTINF:10,\nhttp://127.0.0.1:{port}/segment.ts\n"
            "#EXT-X-ENDLIST\n",
            encoding="utf-8",
        )
        try:
            with pytest.raises(
                (InvalidMediaFormatError, FFmpegExecutionError),
                match="whitelist|Invalid data",
            ):
                inspect_media(playlist)
            assert local_server.hits == []
        finally:
            local_server.shutdown()
            local_server.server_close()
            thread.join(timeout=5.0)
