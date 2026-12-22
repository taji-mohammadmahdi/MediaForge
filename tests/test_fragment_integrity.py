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
_RETRY_LIMIT = 10

# Modes understood by the fixture server:
#   "ok"              every segment is served completely.
#   "truncated"       the failing segment always advertises its full length and
#                     then breaks the connection midway, ignoring Range so that
#                     a retry restarts from the beginning and never progresses.
#   "truncated_once"  the failing segment is cut short on its first request
#                     only, so the retry resumes it with a Range request.
#   "missing"         the failing segment always answers 404.
#   "missing_once"    the failing segment answers 404 on its first request only.


def _parse_range(value: str, total: int) -> tuple[int, int] | None:
    """Parse a single ``bytes=`` range, or return None when unsatisfiable."""
    if not value.startswith("bytes="):
        return None
    spec = value[len("bytes=") :].split(",", 1)[0]
    start_text, sep, end_text = spec.partition("-")
    if not sep or not start_text.isdigit():
        return None
    start = int(start_text)
    if start >= total:
        return None
    end = int(end_text) if end_text.isdigit() else total - 1
    end = min(end, total - 1)
    if end < start:
        return None
    return start, end


class _SegmentHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:
        server: _SegmentServer = self.server  # type: ignore[assignment]
        name = self.path.rsplit("/", 1)[-1]
        range_header = self.headers.get("Range")
        hit: dict[str, Any] = {"name": name, "range": range_header, "status": None}
        with server.lock:
            server.hits.append(hit)

        if name == "master.m3u8":
            self._send(
                hit,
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
            self._send(hit, 200, {"Content-Type": "application/vnd.apple.mpegurl"}, b"".join(lines))
            return
        if not (name.startswith("seg") and name.endswith(".ts")):
            self._send(hit, 404, {}, b"")
            return

        index = int(name[3:-3])
        body = server.segments[index]
        failing = index == _FAILING_SEGMENT
        mode = server.mode
        with server.lock:
            missing = failing and (
                mode == "missing" or (mode == "missing_once" and not server.missing_served)
            )
            if missing:
                server.missing_served = True
            truncate = failing and (
                mode == "truncated" or (mode == "truncated_once" and not server.truncated_served)
            )
            if truncate:
                server.truncated_served = True
        if missing:
            self._send(hit, 404, {}, b"")
            return

        headers = {"Content-Type": "video/mp2t", "Accept-Ranges": "bytes"}
        status = 200
        payload = body
        # A persistently failing server ignores Range, so a retry cannot make
        # progress; the transient modes honour it and resume correctly.
        if mode != "truncated" and range_header is not None:
            parsed = _parse_range(range_header, len(body))
            if parsed is None:
                self._send(hit, 416, {"Content-Range": f"bytes */{len(body)}"}, b"")
                return
            start, end = parsed
            payload = body[start : end + 1]
            status = 206
            headers["Content-Range"] = f"bytes {start}-{end}/{len(body)}"

        hit["status"] = status
        self.send_response(status)
        for header_name, value in headers.items():
            self.send_header(header_name, value)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if truncate:
            # Advertise the full segment, then break the connection midway, so
            # the fragment transfer fails after writing partial data.
            try:
                self.wfile.write(payload[: len(payload) // 2])
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            self.close_connection = True
            try:
                self.connection.close()
            except OSError:
                pass
            return
        try:
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send(
        self,
        hit: dict[str, Any],
        status: int,
        headers: Mapping[str, str],
        body: bytes,
    ) -> None:
        hit["status"] = status
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, *_args: Any) -> None:
        pass


class _SegmentServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, segments: list[bytes], mode: str) -> None:
        super().__init__(("127.0.0.1", 0), _SegmentHandler)
        self.segments = segments
        self.mode = mode
        self.hits: list[dict[str, Any]] = []
        self.lock = threading.Lock()
        self.truncated_served = False
        self.missing_served = False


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
            assert any(hit["name"] == f"seg{_FAILING_SEGMENT}.ts" for hit in server.hits)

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


@contextmanager
def _plan_from_fixture(
    monkeypatch: pytest.MonkeyPatch,
    segments: list[bytes],
    mode: str,
) -> Iterator[tuple[_SegmentServer, tuple[Any, Any]]]:
    """Serve ``segments`` over loopback and extract the playlist from them."""
    with _running_segment_server(segments, mode) as (server, port):
        _allow_loopback(monkeypatch)
        _install_dns(monkeypatch, {"public.test": "127.0.0.1"})
        extraction = extract_media(
            f"http://public.test:{port}/master.m3u8",
            socket_timeout=2.0,
        )
        assert len(extraction.formats) == 1
        selection = select_format(extraction.formats, "1080p")
        yield server, (extraction, selection)


def _failing_segment_hits(server: _SegmentServer) -> list[dict[str, Any]]:
    return [hit for hit in server.hits if hit["name"] == f"seg{_FAILING_SEGMENT}.ts"]


def _assert_no_partial_artifacts(root: Path) -> None:
    """No published output, partial file, or temporary workspace remains."""
    leftovers = [
        path
        for path in sorted(root.rglob("*"))
        if ".part" in path.name or ".mediaforge-cli-download-" in path.name
    ]
    assert leftovers == []


@requires_real_ffmpeg
class TestFragmentRetryRecovery:
    """yt-dlp's retry counters must be configured for transient failures.

    mediaforge-cli relies on yt-dlp's retry machinery, whose API defaults leave
    both counters at zero while its CLI uses ten. Without them a single
    transiently short fragment body aborts the download even though a Range
    resume would have completed it.
    """

    def _complete_reference(self, segments: list[bytes], output_dir: Path) -> Path:
        """Download the same segments with no injected failure."""
        with pytest.MonkeyPatch.context() as monkeypatch:
            with _plan_from_fixture(monkeypatch, segments, "ok") as (
                _server,
                (extraction, selection),
            ):
                return download_media(
                    extraction,
                    selection,
                    output_dir=output_dir,
                    socket_timeout=2.0,
                ).primary_path

    def test_transiently_truncated_fragment_resumes_with_range(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        segment_stream: bytes,
    ) -> None:
        segments = _packet_aligned_segments(segment_stream)
        reference = self._complete_reference(segments, tmp_path / "reference")
        output_dir = tmp_path / "downloads"

        with _plan_from_fixture(monkeypatch, segments, "truncated_once") as (
            server,
            (extraction, selection),
        ):
            result = download_media(
                extraction,
                selection,
                output_dir=output_dir,
                socket_timeout=2.0,
            )
            hits = _failing_segment_hits(server)

        # The first attempt is short; the retry resumes the rest of the segment
        # with a Range request instead of downloading it again from the start.
        partial = len(segments[_FAILING_SEGMENT]) // 2
        assert len(hits) == 2
        assert hits[0]["range"] is None
        assert hits[0]["status"] == 200
        assert hits[1]["range"] == f"bytes={partial}-"
        assert hits[1]["status"] == 206

        assert result.completed is True
        output = result.primary_path
        info = inspect_media(output)
        assert info.has_video is True
        assert info.has_audio is True
        # The resumed transfer yields exactly the media of an uninterrupted one,
        # and the workspace is gone.
        assert output.read_bytes() == reference.read_bytes()
        assert {entry.name for entry in output_dir.iterdir()} == {output.name}

    def test_transiently_missing_fragment_recovers_after_retry(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        segment_stream: bytes,
    ) -> None:
        segments = _packet_aligned_segments(segment_stream)
        reference = self._complete_reference(segments, tmp_path / "reference")
        output_dir = tmp_path / "downloads"

        with _plan_from_fixture(monkeypatch, segments, "missing_once") as (
            server,
            (extraction, selection),
        ):
            result = download_media(
                extraction,
                selection,
                output_dir=output_dir,
                socket_timeout=2.0,
            )
            hits = _failing_segment_hits(server)

        # A temporary HTTP error on one fragment is retried, not fatal.
        assert [hit["status"] for hit in hits] == [404, 200]
        assert result.completed is True
        output = result.primary_path
        info = inspect_media(output)
        assert info.has_video is True
        assert info.has_audio is True
        assert output.read_bytes() == reference.read_bytes()
        assert {entry.name for entry in output_dir.iterdir()} == {output.name}

    def test_persistent_truncation_fails_after_retry_exhaustion(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        segment_stream: bytes,
    ) -> None:
        segments = _packet_aligned_segments(segment_stream)
        output_dir = tmp_path / "downloads"

        with _plan_from_fixture(monkeypatch, segments, "truncated") as (
            server,
            (extraction, selection),
        ):
            with pytest.raises(MediaForgeError) as excinfo:
                download_media(
                    extraction,
                    selection,
                    output_dir=output_dir,
                    socket_timeout=2.0,
                )
            hits = _failing_segment_hits(server)

        # One attempt plus the configured retries, then yt-dlp gives up.
        assert len(hits) == _RETRY_LIMIT + 1
        message = str(excinfo.value)
        assert f"Giving up after {_RETRY_LIMIT} retries" in message
        assert ".mediaforge-cli-download-" not in message
        # Retry exhaustion must not publish a truncated file, leave a partial
        # file, or leave the temporary workspace behind.
        assert list(output_dir.iterdir()) == []
        _assert_no_partial_artifacts(tmp_path)

    def test_persistent_missing_fragment_fails_after_retry_exhaustion(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        segment_stream: bytes,
    ) -> None:
        segments = _packet_aligned_segments(segment_stream)
        output_dir = tmp_path / "downloads"

        with _plan_from_fixture(monkeypatch, segments, "missing") as (
            server,
            (extraction, selection),
        ):
            with pytest.raises(MediaForgeError) as excinfo:
                download_media(
                    extraction,
                    selection,
                    output_dir=output_dir,
                    socket_timeout=2.0,
                )
            hits = _failing_segment_hits(server)

        assert len(hits) == _RETRY_LIMIT + 1
        assert all(hit["status"] == 404 for hit in hits)
        message = str(excinfo.value)
        assert f"Giving up after {_RETRY_LIMIT} retries" in message
        assert ".mediaforge-cli-download-" not in message
        assert list(output_dir.iterdir()) == []
        _assert_no_partial_artifacts(tmp_path)
