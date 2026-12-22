"""Regression tests for fragmented (HLS/DASH) download integrity.

yt-dlp's own default is to skip a fragment it cannot download and still report
the download as finished, which leaves a truncated output behind (and, when the
failed fragment had already written data, a leftover fragment temporary file
such as ``<name>.part-Frag3.part``). These tests use synthetic local media, a
loopback HTTP fixture, and real yt-dlp, FFmpeg, and FFprobe to prove that
mediaforge-cli fails such a download instead of publishing an incomplete output
while still publishing a complete one. No external network access is used.
"""

from __future__ import annotations

import http.server
import socket
import threading
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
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
from mediaforge_cli.downloader import download_media
from mediaforge_cli.errors import MediaForgeError
from mediaforge_cli.extraction import extract_media
from mediaforge_cli.formats import select_format
from mediaforge_cli.validation import inspect_media

requires_real_ffmpeg = pytest.mark.skipif(
    FFMPEG_PATH is None or FFPROBE_PATH is None,
    reason="FFmpeg and FFprobe are required for fragmented download tests",
)

_SEGMENT_DURATION = 2
_SEGMENT_COUNT = 4
_FAILING_SEGMENT = 2


class _SegmentHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:
        self.server.hits.append(self.path)
        name = self.path.rsplit("/", 1)[-1]
        if name == "master.m3u8":
            self._send(
                200,
                {"Content-Type": "application/vnd.apple.mpegurl"},
                (
                    b"#EXTM3U\n"
                    b"#EXT-X-STREAM-INF:BANDWIDTH=1000000,"
                    b'RESOLUTION=64x48,CODECS="avc1.42c01e,mp4a.40.2"\n'
                    b"media.m3u8\n"
                ),
            )
            return
        if name == "media.m3u8":
            lines = [
                b"#EXTM3U\n#EXT-X-VERSION:3\n",
                f"#EXT-X-TARGETDURATION:{_SEGMENT_DURATION}\n".encode(),
            ]
            for index in range(_SEGMENT_COUNT):
                lines.append(f"#EXTINF:{_SEGMENT_DURATION}.0,\nseg{index}.ts\n".encode())
            lines.append(b"#EXT-X-ENDLIST\n")
            self._send(200, {"Content-Type": "application/vnd.apple.mpegurl"}, b"".join(lines))
            return
        if name.startswith("seg") and name.endswith(".ts"):
            index = int(name[3:-3])
            body = self.server.segments[index]
            mode = self.server.mode
            if index == _FAILING_SEGMENT and mode == "missing":
                self._send(404, {}, b"")
                return
            self.send_response(200)
            self.send_header("Content-Type", "video/mp2t")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if index == _FAILING_SEGMENT and mode == "truncated":
                # Advertise the full segment, then break the connection midway,
                # so yt-dlp's fragment download fails after writing partial data.
                self.wfile.write(body[: len(body) // 2])
                self.wfile.flush()
                self.close_connection = True
                try:
                    self.connection.close()
                except OSError:
                    pass
                return
            self.wfile.write(body)
            return
        self._send(404, {}, b"")

    def _send(self, status: int, headers: Mapping[str, str], body: bytes) -> None:
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args: Any) -> None:
        pass


class _SegmentServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, segments: list[bytes], mode: str) -> None:
        super().__init__(("127.0.0.1", 0), _SegmentHandler)
        self.segments = segments
        self.mode = mode
        self.hits: list[str] = []


@contextmanager
def _running_segment_server(
    segments: list[bytes],
    mode: str,
) -> Iterator[tuple[_SegmentServer, int]]:
    server = _SegmentServer(segments, mode)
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


def _install_dns(monkeypatch: pytest.MonkeyPatch, mapping: Mapping[str, Any]) -> None:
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


def _packet_aligned_segments(stream: bytes) -> list[bytes]:
    """Split a transport stream into equal, packet-aligned segments."""
    packet_size = 188
    assert stream.startswith(b"\x47")
    packets = len(stream) // packet_size
    per_segment = packets // _SEGMENT_COUNT
    assert per_segment > 0
    return [
        stream[index * per_segment * packet_size : (index + 1) * per_segment * packet_size]
        for index in range(_SEGMENT_COUNT)
    ]


@pytest.fixture(scope="module")
def segment_stream(tmp_path_factory: pytest.TempPathFactory) -> bytes:
    ffmpeg = require_tool(FFMPEG_PATH, "ffmpeg")
    require_tool(FFPROBE_PATH, "ffprobe")
    encoders = available_encoders(ffmpeg)
    if not {"libx264", "aac"} <= encoders:
        pytest.skip("FFmpeg encoders libx264 and aac are required")
    root = tmp_path_factory.mktemp("mediaforge-fragments")
    stream_path = root / "stream.ts"
    run_real_ffmpeg(
        [
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=size=64x48:rate=10:duration={_SEGMENT_COUNT * _SEGMENT_DURATION}",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:sample_rate=44100:duration={_SEGMENT_COUNT * _SEGMENT_DURATION}",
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
            str(stream_path),
        ]
    )
    return stream_path.read_bytes()


@requires_real_ffmpeg
class TestFragmentedDownloadIntegrity:
    @pytest.mark.parametrize("mode", ["truncated", "missing"])
    def test_failed_fragment_fails_the_download_and_publishes_nothing(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        segment_stream: bytes,
        mode: str,
    ) -> None:
        segments = _packet_aligned_segments(segment_stream)
        output_dir = tmp_path / "downloads"
        with _running_segment_server(segments, mode) as (server, port):
            _allow_loopback(monkeypatch)
            _install_dns(monkeypatch, {"public.test": "127.0.0.1"})
            extraction = extract_media(
                f"http://public.test:{port}/master.m3u8",
                socket_timeout=2.0,
            )
            assert len(extraction.formats) == 1
            selection = select_format(extraction.formats, "1080p")

            with pytest.raises(MediaForgeError) as excinfo:
                download_media(
                    extraction,
                    selection,
                    output_dir=output_dir,
                    socket_timeout=2.0,
                )

            # The failure must describe the transfer, not point at the private
            # temporary workspace the way the reported bug did.
            assert ".mediaforge-cli-download-" not in str(excinfo.value)
            assert any(hit.endswith(f"seg{_FAILING_SEGMENT}.ts") for hit in server.hits)

        # Nothing is published and the temporary workspace is gone: neither a
        # truncated output nor a leftover fragment temporary file remains.
        assert list(output_dir.iterdir()) == []

    def test_complete_fragmented_download_still_succeeds(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        segment_stream: bytes,
    ) -> None:
        segments = _packet_aligned_segments(segment_stream)
        output_dir = tmp_path / "downloads"
        with _running_segment_server(segments, "ok") as (_server, port):
            _allow_loopback(monkeypatch)
            _install_dns(monkeypatch, {"public.test": "127.0.0.1"})
            extraction = extract_media(
                f"http://public.test:{port}/master.m3u8",
                socket_timeout=2.0,
            )
            selection = select_format(extraction.formats, "1080p")

            result = download_media(
                extraction,
                selection,
                output_dir=output_dir,
                socket_timeout=2.0,
            )

        assert result.completed is True
        output = result.primary_path
        assert output.suffix == ".mp4"
        info = inspect_media(output)
        assert info.has_video is True
        assert info.has_audio is True
        assert {entry.name for entry in output_dir.iterdir()} == {output.name}
