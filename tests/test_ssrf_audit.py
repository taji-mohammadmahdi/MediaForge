"""Adversarial S2 security-audit regression tests.

These tests exercise the actual request/download execution boundaries with
controlled local HTTP fixtures, controlled proxy fixtures, and controlled DNS.
No external network or real private network destinations are used.
"""

from __future__ import annotations

import http.server
import ipaddress
import socket
import subprocess
import sys
import threading
from contextlib import contextmanager
from collections.abc import Iterator, Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit

import pytest
import yt_dlp.downloader.external as external_downloader_module
import yt_dlp.downloader.rtmp as rtmp_module
import yt_dlp.postprocessor.ffmpeg as ffmpeg_pp_module

from mediaforge_cli import _network
from mediaforge_cli import downloader as downloader_module
from mediaforge_cli import extraction as extraction_module
from mediaforge_cli import validation as validation_module
from mediaforge_cli._network import (
    RestrictedNetworkError,
    SecureYoutubeDL,
    is_restricted_address,
    validate_proxy_url,
)
from mediaforge_cli.cli import build_parser
from mediaforge_cli.errors import InvalidURLError, NetworkError
from mediaforge_cli.extraction import (
    ExtractionResult,
    MediaMetadata,
    extract_media,
    validate_media_url,
)
from mediaforge_cli.formats import MediaFormat, select_format

PAGE = (
    b"<html><head><title>Proxy Fixture Page</title></head>"
    b"<body><video src='/video.mp4'></video></body></html>"
)
MEDIA = b"audit media fixture bytes" * 150
MANIFEST = (
    b"#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:1\n"
    b"#EXTINF:1,\n/seg.mp4\n#EXT-X-ENDLIST\n"
)
DRM_MANIFEST = (
    b"#EXTM3U\n#EXT-X-VERSION:5\n#EXT-X-TARGETDURATION:1\n"
    b'#EXT-X-KEY:METHOD=SAMPLE-AES,URI="https://example.com/key"\n'
    b"#EXTINF:1,\n/seg.mp4\n#EXT-X-ENDLIST\n"
)


class _AuditHandler(http.server.BaseHTTPRequestHandler):
    def do_CONNECT(self) -> None:
        record = SimpleNamespace(
            method="CONNECT",
            path=self.path,
            route_path=self.path,
            proxy_authorization=self.headers.get("Proxy-Authorization"),
        )
        self.server.hits.append(record)
        self.send_response(200, "Connection Established")
        self.end_headers()
        self.wfile.flush()
        self.close_connection = True

    def do_HEAD(self) -> None:
        self._serve(head=True)

    def do_GET(self) -> None:
        self._serve(head=False)

    def _serve(self, *, head: bool) -> None:
        raw_path = self.path
        route_path = (
            urlsplit(raw_path).path
            if raw_path.startswith(("http://", "https://"))
            else raw_path
        )
        record = SimpleNamespace(
            method=self.command,
            path=raw_path,
            route_path=route_path,
            proxy_authorization=self.headers.get("Proxy-Authorization"),
        )
        self.server.hits.append(record)
        redirect = self.server.redirects.get(route_path)
        if redirect is not None:
            self.send_response(302)
            self.send_header("Location", redirect)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        route = self.server.routes.get(route_path)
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
        if not head:
            self.wfile.write(body)

    def log_message(self, *_args: Any) -> None:
        pass


class _AuditServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _AuditHandler)
        self.hits: list[SimpleNamespace] = []
        self.redirects: dict[str, str] = {}
        self.routes: dict[str, tuple[int, dict[str, str], bytes]] = {
            "/page": (
                200,
                {"Content-Type": "text/html; charset=utf-8"},
                PAGE,
            ),
            "/video.mp4": (
                200,
                {
                    "Content-Type": "video/mp4",
                    "Accept-Ranges": "bytes",
                },
                MEDIA,
            ),
            "/manifest.m3u8": (
                200,
                {"Content-Type": "application/vnd.apple.mpegurl"},
                MANIFEST,
            ),
            "/drm.m3u8": (
                200,
                {"Content-Type": "application/vnd.apple.mpegurl"},
                DRM_MANIFEST,
            ),
            "/seg.mp4": (
                200,
                {
                    "Content-Type": "video/mp4",
                    "Accept-Ranges": "bytes",
                },
                MEDIA,
            ),
        }


@contextmanager
def _running_server() -> Iterator[tuple[_AuditServer, int]]:
    server = _AuditServer()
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
) -> list[tuple[str, Any]]:
    original = socket.getaddrinfo
    calls: list[tuple[str, Any]] = []

    def fake_getaddrinfo(
        host: str,
        port: Any,
        *args: Any,
        **kwargs: Any,
    ) -> list[Any]:
        calls.append((host, port))
        if host not in mapping:
            return original(host, port, *args, **kwargs)
        resolved = mapping[host]
        if isinstance(resolved, BaseException):
            raise resolved
        addresses = [resolved] if isinstance(resolved, str) else list(resolved)
        results: list[Any] = []
        for address in addresses:
            results.extend(original(address, port, *args, **kwargs))
        return results

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    return calls


def _allow_loopback(
    monkeypatch: pytest.MonkeyPatch,
    *allowed: str,
) -> None:
    allowed_set = set(allowed) or {"127.0.0.1"}
    original = is_restricted_address

    def classify(address: Any) -> bool:
        if str(address) in allowed_set:
            return False
        return original(address)

    monkeypatch.setattr(_network, "is_restricted_address", classify)


def _install_ffprobe_stub(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        downloader_module,
        "find_ffprobe",
        lambda executable=None: Path("/fake/ffprobe"),
    )
    monkeypatch.setattr(
        downloader_module,
        "validate_media",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        downloader_module,
        "inspect_media",
        lambda *args, **kwargs: SimpleNamespace(
            container="mp4",
            audio_codec=None,
        ),
    )


def _make_download_extraction(source_url: str) -> ExtractionResult:
    fmt = MediaFormat(
        format_id="mp4",
        ext="mp4",
        width=64,
        height=48,
        vcodec="avc1",
        acodec="mp4a",
    )
    return ExtractionResult(
        metadata=MediaMetadata(source_url=source_url, title="Video"),
        formats=(fmt,),
    )


class TestSpecialRangesAndProxyValidation:
    @pytest.mark.parametrize(
        "address",
        [
            "192.0.0.9",
            "192.0.0.192",
            "192.88.99.1",
            "fec0::1",
            "2001:20::1",
            "2001:1::1",
            "2001:1::2",
        ],
    )
    def test_special_use_addresses_are_restricted(self, address: str) -> None:
        assert is_restricted_address(ipaddress.ip_address(address)) is True

    @pytest.mark.parametrize(
        "url",
        [
            "http://192.0.0.192/",
            "http://192.88.99.1/",
            "http://[fec0::1]/",
            "http://[2001:20::1]/",
            "http://[2001:1::1]/",
            "http://[2001:1::2]/",
        ],
    )
    def test_special_use_urls_are_rejected(self, url: str) -> None:
        with pytest.raises(InvalidURLError):
            validate_media_url(url)

    @pytest.mark.parametrize(
        ("proxy", "expected"),
        [
            ("http://127.0.0.1:8080", "http://127.0.0.1:8080"),
            ("http://proxy.example:443", "http://proxy.example:443"),
            ("socks5://proxy.example:1080", "socks5://proxy.example:1080"),
            (
                "socks5h://user:pass@proxy.example:1080",
                "socks5h://user:pass@proxy.example:1080",
            ),
            ("proxy.example:8080", "proxy.example:8080"),
            ("  http://proxy.example:8080  ", "http://proxy.example:8080"),
        ],
    )
    def test_valid_proxy_urls(self, proxy: str, expected: str) -> None:
        assert validate_proxy_url(proxy) == expected

    @pytest.mark.parametrize(
        "proxy",
        [
            "",
            "   ",
            "ftp://proxy.example:21",
            "https://proxy.example:443",
            "http://",
            "http://proxy.example:99999",
            "http://proxy.example:0",
            "http://proxy.example/a b",
            "http://proxy.example\\\\@evil",
        ],
    )
    def test_invalid_proxy_values(self, proxy: str) -> None:
        with pytest.raises(ValueError):
            validate_proxy_url(proxy)

    def test_proxy_type_validation(self) -> None:
        assert validate_proxy_url(None) is None
        with pytest.raises(TypeError):
            validate_proxy_url(123)

    def test_default_options_disable_ambient_proxy(self) -> None:
        extraction_options = extraction_module._build_ydl_options(None)
        assert extraction_options["proxy"] == ""
        explicit = extraction_module._build_ydl_options(
            None, "http://proxy.example:8080"
        )
        assert explicit["proxy"] == "http://proxy.example:8080"
        plan = SimpleNamespace(
            format=SimpleNamespace(format_id="mp4"),
            output_template="/tmp/out.%(ext)s",
        )
        download_options = downloader_module._build_download_options(
            plan, None, None, None
        )
        assert download_options["proxy"] == ""
        assert download_options["external_downloader"] == {"default": "native"}
        explicit_download = downloader_module._build_download_options(
            plan,
            None,
            None,
            None,
            "http://proxy.example:8080",
        )
        assert explicit_download["proxy"] == "http://proxy.example:8080"

    def test_cli_accepts_proxy_option(self) -> None:
        info_args = build_parser().parse_args(
            [
                "info",
                "https://example.com/video",
                "--proxy",
                "http://proxy.example:8080",
            ]
        )
        assert info_args.proxy == "http://proxy.example:8080"
        download_args = build_parser().parse_args(
            [
                "download",
                "https://example.com/video",
                "--proxy",
                "socks5://proxy.example:1080",
            ]
        )
        assert download_args.proxy == "socks5://proxy.example:1080"


class TestProxyBoundaries:
    def test_public_destination_through_explicit_proxy_succeeds(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        with (
            _running_server() as (target, target_port),
            _running_server() as (proxy, proxy_port),
        ):
            _install_dns(monkeypatch, {"public.test": "8.8.8.8"})

            result = extract_media(
                f"http://public.test:{target_port}/page",
                socket_timeout=2.0,
                proxy=f"http://127.0.0.1:{proxy_port}",
            )

            assert "Proxy Fixture Page" in (result.metadata.title or "")
            assert proxy.hits
            assert any(
                hit.route_path == "/page" for hit in proxy.hits
            )
            assert target.hits == []

    def test_proxy_authentication_is_forwarded(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        with _running_server() as (proxy, proxy_port):
            _install_dns(monkeypatch, {"public.test": "8.8.8.8"})

            result = extract_media(
                "http://public.test:9999/page",
                socket_timeout=2.0,
                proxy=f"http://user:pass@127.0.0.1:{proxy_port}",
            )

            assert "Proxy Fixture Page" in (result.metadata.title or "")
            assert any(
                hit.proxy_authorization == "Basic dXNlcjpwYXNz"
                for hit in proxy.hits
            )

    def test_proxy_hostname_resolving_to_restricted_ip_is_permitted(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        with _running_server() as (proxy, proxy_port):
            _install_dns(
                monkeypatch,
                {
                    "public.test": "8.8.8.8",
                    "proxy.test": "127.0.0.1",
                },
            )

            result = extract_media(
                "http://public.test:9999/page",
                socket_timeout=2.0,
                proxy=f"http://proxy.test:{proxy_port}",
            )

            assert "Proxy Fixture Page" in (result.metadata.title or "")
            assert proxy.hits

    def test_https_connect_through_http_proxy_uses_connect(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        with _running_server() as (proxy, proxy_port):
            _install_dns(monkeypatch, {"public.test": "8.8.8.8"})

            with pytest.raises(NetworkError):
                extract_media(
                    "https://public.test:9999/page",
                    socket_timeout=2.0,
                    proxy=f"http://127.0.0.1:{proxy_port}",
                )

            assert any(
                hit.method == "CONNECT"
                and hit.path == "public.test:9999"
                for hit in proxy.hits
            )

    def test_restricted_destination_through_proxy_is_blocked(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        with _running_server() as (proxy, proxy_port):
            _install_dns(
                monkeypatch,
                {
                    "private.test": "127.0.0.1",
                    "public.test": "8.8.8.8",
                },
            )

            with pytest.raises(NetworkError, match="non-public|Blocked"):
                extract_media(
                    "http://private.test:9999/page",
                    socket_timeout=2.0,
                    proxy=f"http://127.0.0.1:{proxy_port}",
                )

            assert proxy.hits == []

    def test_environment_proxy_is_ignored_without_explicit_proxy(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        with (
            _running_server() as (target, target_port),
            _running_server() as (proxy, proxy_port),
        ):
            _allow_loopback(monkeypatch)
            _install_dns(monkeypatch, {"public.test": "127.0.0.1"})
            proxy_url = f"http://127.0.0.1:{proxy_port}"
            monkeypatch.setenv("HTTP_PROXY", proxy_url)
            monkeypatch.setenv("HTTPS_PROXY", proxy_url)
            monkeypatch.setenv("ALL_PROXY", proxy_url)

            result = extract_media(
                f"http://public.test:{target_port}/page",
                socket_timeout=2.0,
            )

            assert "Proxy Fixture Page" in (result.metadata.title or "")
            assert any(hit.route_path == "/page" for hit in target.hits)
            assert proxy.hits == []

    def test_public_redirect_through_explicit_proxy_succeeds(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        with _running_server() as (proxy, proxy_port):
            proxy.redirects["/redirect"] = (
                "http://public.test:9999/page"
            )
            _install_dns(monkeypatch, {"public.test": "8.8.8.8"})

            result = extract_media(
                "http://public.test:9999/redirect",
                socket_timeout=2.0,
                proxy=f"http://127.0.0.1:{proxy_port}",
            )

            assert "Proxy Fixture Page" in (result.metadata.title or "")
            paths = [hit.route_path for hit in proxy.hits]
            assert paths[0] == "/redirect"
            assert "/page" in paths
            assert set(paths) <= {"/redirect", "/page"}

    def test_private_redirect_through_proxy_is_blocked(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        with _running_server() as (proxy, proxy_port):
            proxy.redirects["/redirect-private"] = (
                "http://private.test:9999/page"
            )
            _install_dns(
                monkeypatch,
                {
                    "public.test": "8.8.8.8",
                    "private.test": "127.0.0.1",
                },
            )

            with pytest.raises(NetworkError, match="non-public|Blocked"):
                extract_media(
                    "http://public.test:9999/redirect-private",
                    socket_timeout=2.0,
                    proxy=f"http://127.0.0.1:{proxy_port}",
                )

            assert [hit.route_path for hit in proxy.hits] == [
                "/redirect-private"
            ]

    def test_download_media_through_explicit_proxy_succeeds(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        with _running_server() as (proxy, proxy_port):
            _install_dns(monkeypatch, {"public.test": "8.8.8.8"})
            _install_ffprobe_stub(monkeypatch)
            extraction = _make_download_extraction(
                "http://public.test:9999/video.mp4"
            )
            selection = select_format(extraction.formats, "best")

            result = downloader_module.download_media(
                extraction,
                selection,
                output_dir=tmp_path,
                socket_timeout=2.0,
                proxy=f"http://127.0.0.1:{proxy_port}",
            )

            assert result.primary_path is not None
            assert result.primary_path.read_bytes() == MEDIA
            assert proxy.hits
            assert all(
                hit.route_path == "/video.mp4" for hit in proxy.hits
            )

    def test_download_media_ignores_environment_proxy(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        with (
            _running_server() as (target, target_port),
            _running_server() as (proxy, proxy_port),
        ):
            _allow_loopback(monkeypatch)
            _install_dns(monkeypatch, {"public.test": "127.0.0.1"})
            _install_ffprobe_stub(monkeypatch)
            proxy_url = f"http://127.0.0.1:{proxy_port}"
            monkeypatch.setenv("HTTP_PROXY", proxy_url)
            monkeypatch.setenv("HTTPS_PROXY", proxy_url)
            extraction = _make_download_extraction(
                f"http://public.test:{target_port}/video.mp4"
            )
            selection = select_format(extraction.formats, "best")

            result = downloader_module.download_media(
                extraction,
                selection,
                output_dir=tmp_path,
                socket_timeout=2.0,
            )

            assert result.primary_path is not None
            assert result.primary_path.read_bytes() == MEDIA
            assert any(
                hit.route_path == "/video.mp4" for hit in target.hits
            )
            assert proxy.hits == []


class TestExternalProcessBoundaries:
    def test_rtmp_is_rejected_before_external_process_spawn(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        spawned: list[Any] = []

        def fail_popen(*args: Any, **kwargs: Any) -> Any:
            spawned.append(args)
            raise AssertionError("rtmp external process was spawned")

        monkeypatch.setattr(rtmp_module, "Popen", fail_popen)
        options = {
            "quiet": True,
            "no_warnings": True,
            "ignoreerrors": False,
            "external_downloader": {"default": "native"},
            "proxy": "",
        }
        with SecureYoutubeDL(options) as ydl:
            with pytest.raises(
                RestrictedNetworkError,
                match="Blocked download protocol 'rtmp'",
            ):
                ydl.dl(
                    str(tmp_path / "out.flv"),
                    {
                        "url": "rtmp://public.example/app/stream",
                        "protocol": "rtmp",
                        "ext": "flv",
                        "format_id": "rtmp",
                        "http_headers": {},
                    },
                )

        assert spawned == []
        assert list(tmp_path.iterdir()) == []

    def test_websocket_fragment_downloader_is_rejected(
        self,
        tmp_path: Path,
    ) -> None:
        options = {
            "quiet": True,
            "no_warnings": True,
            "ignoreerrors": False,
            "external_downloader": {"default": "native"},
            "proxy": "",
        }
        with SecureYoutubeDL(options) as ydl:
            with pytest.raises(
                RestrictedNetworkError,
                match="Blocked download protocol 'websocket_frag'",
            ):
                ydl.dl(
                    str(tmp_path / "out.mp4"),
                    {
                        "url": "wss://public.example/ws",
                        "protocol": "websocket_frag",
                        "ext": "mp4",
                        "format_id": "0",
                        "http_headers": {},
                    },
                )

        assert list(tmp_path.iterdir()) == []

    def test_live_hls_is_rejected_before_ffmpeg_fallback(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        spawned: list[Any] = []

        def fail_popen(*args: Any, **kwargs: Any) -> Any:
            spawned.append(args)
            raise AssertionError("ffmpeg external process was spawned")

        monkeypatch.setattr(
            external_downloader_module, "Popen", fail_popen
        )
        options = {
            "quiet": True,
            "no_warnings": True,
            "ignoreerrors": False,
            "external_downloader": {"default": "native"},
            "proxy": "",
        }
        with SecureYoutubeDL(options) as ydl:
            with pytest.raises(
                RestrictedNetworkError,
                match="Blocked download protocol 'm3u8' live",
            ):
                ydl.dl(
                    str(tmp_path / "out.mp4"),
                    {
                        "url": "http://public.example/live.m3u8",
                        "protocol": "m3u8",
                        "ext": "mp4",
                        "format_id": "0",
                        "is_live": True,
                        "http_headers": {},
                    },
                )

        assert spawned == []
        assert list(tmp_path.iterdir()) == []

    def test_hls_drm_fallback_fails_closed_without_ffmpeg(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        spawned: list[Any] = []

        def fail_popen(*args: Any, **kwargs: Any) -> Any:
            spawned.append(args)
            raise AssertionError("ffmpeg external process was spawned")

        monkeypatch.setattr(
            external_downloader_module, "Popen", fail_popen
        )
        monkeypatch.setattr(
            ffmpeg_pp_module, "Popen", fail_popen
        )
        with _running_server() as (server, port):
            _allow_loopback(monkeypatch)
            _install_dns(monkeypatch, {"public.test": "127.0.0.1"})
            _install_ffprobe_stub(monkeypatch)
            extraction = extract_media(
                f"http://public.test:{port}/drm.m3u8",
                socket_timeout=2.0,
            )
            selection = select_format(extraction.formats, "best")

            with pytest.raises(
                NetworkError, match="HLS fallback|SSRF"
            ):
                downloader_module.download_media(
                    extraction,
                    selection,
                    output_dir=tmp_path,
                    socket_timeout=2.0,
                )

            assert spawned == []
            assert list(tmp_path.iterdir()) == []
            assert any(
                hit.route_path == "/drm.m3u8" for hit in server.hits
            )

    def test_native_hls_public_download_succeeds(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        with _running_server() as (server, port):
            _allow_loopback(monkeypatch)
            _install_dns(monkeypatch, {"public.test": "127.0.0.1"})
            _install_ffprobe_stub(monkeypatch)
            extraction = extract_media(
                f"http://public.test:{port}/manifest.m3u8",
                socket_timeout=2.0,
            )
            selection = select_format(extraction.formats, "best")

            result = downloader_module.download_media(
                extraction,
                selection,
                output_dir=tmp_path,
                socket_timeout=2.0,
            )

            assert result.primary_path is not None
            assert result.primary_path.read_bytes() == MEDIA
            assert any(
                hit.route_path == "/manifest.m3u8" for hit in server.hits
            )
            assert any(
                hit.route_path == "/seg.mp4" for hit in server.hits
            )

    def test_local_ffprobe_command_uses_protocol_whitelist(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        media_path = tmp_path / "media.mp4"
        media_path.write_bytes(b"fixture")
        captured: dict[str, Any] = {}

        def fake_run(command: list[str], **kwargs: Any) -> Any:
            captured["command"] = list(command)
            return SimpleNamespace(
                returncode=0, stdout="{}", stderr=""
            )

        monkeypatch.setattr(
            validation_module, "run_bounded_subprocess", fake_run
        )
        validation_module._run_ffprobe(
            Path("/fake/ffprobe"), media_path, None
        )

        command = captured["command"]
        index = command.index("-protocol_whitelist")
        assert command[index + 1] == "file,crypto,data"
        assert command[-1] == str(media_path)


class TestDnsAndPinningAudit:
    def test_connection_retries_only_vetted_public_addresses(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        gai_calls: list[tuple[str, Any]] = []
        connected: list[Any] = []
        created: list[Any] = []

        def fake_gai(
            host: str, port: Any, *args: Any, **kwargs: Any
        ) -> list[Any]:
            gai_calls.append((host, port))
            return [
                (
                    socket.AF_INET,
                    socket.SOCK_STREAM,
                    6,
                    "",
                    ("8.8.8.8", port),
                ),
                (
                    socket.AF_INET,
                    socket.SOCK_STREAM,
                    6,
                    "",
                    ("1.1.1.1", port),
                ),
            ]

        class FakeSocket:
            def __init__(self, family: Any, *args: Any, **kwargs: Any) -> None:
                self.family = family
                self.closed = False
                created.append(self)

            def settimeout(self, value: Any) -> None:
                pass

            def bind(self, address: Any) -> None:
                pass

            def connect(self, address: Any) -> None:
                connected.append(address)
                if len(connected) == 1:
                    raise OSError("first public address failed")

            def close(self) -> None:
                self.closed = True

        monkeypatch.setattr(socket, "getaddrinfo", fake_gai)
        monkeypatch.setattr(_network.socket, "socket", FakeSocket)

        sock = _network._guarded_create_connection(
            ("public.example", 443), 1.0
        )

        assert isinstance(sock, FakeSocket)
        assert gai_calls == [("public.example", 443)]
        assert connected == [
            ("8.8.8.8", 443),
            ("1.1.1.1", 443),
        ]
        assert len(created) == 2
        assert created[0].closed is True
        assert sock is created[1]

    def test_mixed_dns_answers_rejected_before_socket_creation(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(
            socket,
            "getaddrinfo",
            lambda host, port, *args, **kwargs: [
                (
                    socket.AF_INET,
                    socket.SOCK_STREAM,
                    6,
                    "",
                    ("8.8.8.8", port),
                ),
                (
                    socket.AF_INET,
                    socket.SOCK_STREAM,
                    6,
                    "",
                    ("127.0.0.1", port),
                ),
            ],
        )

        def fail_socket(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("socket created despite mixed DNS answer")

        monkeypatch.setattr(_network.socket, "socket", fail_socket)

        with pytest.raises(
            RestrictedNetworkError, match="127.0.0.1|non-public"
        ):
            _network._guarded_create_connection(
                ("mixed.example", 443), 1.0
            )

    @pytest.mark.parametrize(
        "redirect",
        [
            "http://[::ffff:127.0.0.1]/private",
            "http://[fd00::1]/private",
            "http://[::1]/private",
            "http://192.0.0.192/private",
            "//127.0.0.2/private",
        ],
    )
    def test_redirect_to_restricted_ip_literals_is_blocked(
        self,
        monkeypatch: pytest.MonkeyPatch,
        redirect: str,
    ) -> None:
        with _running_server() as (server, port):
            server.redirects["/redirect"] = redirect
            _allow_loopback(monkeypatch, "127.0.0.1")
            _install_dns(monkeypatch, {"public.test": "127.0.0.1"})

            with pytest.raises(NetworkError, match="restricted|non-public"):
                extract_media(
                    f"http://public.test:{port}/redirect",
                    socket_timeout=2.0,
                )

            assert [hit.route_path for hit in server.hits] == [
                "/redirect"
            ]


class TestOptionalDependencyIndependence:
    def test_handler_is_identical_when_requests_is_unavailable(self) -> None:
        code = r"""
import builtins
original = builtins.__import__

def blocked(name, *args, **kwargs):
    if name == "requests" or name.startswith("requests."):
        raise ImportError("requests blocked for optional dependency test")
    return original(name, *args, **kwargs)

builtins.__import__ = blocked
from mediaforge_cli._network import SecureYoutubeDL

with SecureYoutubeDL({"quiet": True, "no_warnings": True}) as ydl:
    handlers = ydl._request_director.handlers
    print(list(handlers), handlers["Urllib"].RH_KEY)
"""
        completed = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )

        assert completed.returncode == 0, completed.stderr
        assert completed.stdout.strip() == "['Urllib'] Urllib"


class TestCliProxyForwarding:
    def test_info_cli_forwards_explicit_proxy(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        from mediaforge_cli.cli import info as info_command
        from mediaforge_cli.cli import main

        captured: dict[str, Any] = {}
        extraction = ExtractionResult(
            metadata=MediaMetadata(
                source_url="https://example.com/video",
                title="CLI Proxy Fixture",
            ),
            formats=(
                MediaFormat(
                    format_id="18",
                    ext="mp4",
                    vcodec="avc1",
                    acodec="mp4a",
                ),
            ),
        )

        def fake_extract(url: str, **kwargs: Any) -> ExtractionResult:
            captured.update(kwargs)
            return extraction

        monkeypatch.setattr(info_command, "extract_media", fake_extract)

        assert (
            main(
                [
                    "info",
                    "https://example.com/video",
                    "--proxy",
                    "http://proxy.example:8080",
                ]
            )
            == 0
        )

        assert captured["proxy"] == "http://proxy.example:8080"
        capsys.readouterr()

    def test_download_cli_forwards_explicit_proxy(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        from mediaforge_cli.cli import download as download_command
        from mediaforge_cli.cli import main

        captured: dict[str, Any] = {}
        extraction = ExtractionResult(
            metadata=MediaMetadata(
                source_url="https://example.com/video",
                title="CLI Proxy Fixture",
            ),
            formats=(
                MediaFormat(
                    format_id="18",
                    ext="mp4",
                    vcodec="avc1",
                    acodec="mp4a",
                ),
            ),
        )

        def fake_extract(url: str, **kwargs: Any) -> ExtractionResult:
            captured["extract"] = kwargs
            return extraction

        def fake_download(
            ext: ExtractionResult,
            selection: Any,
            **kwargs: Any,
        ) -> Any:
            captured["download"] = kwargs
            return SimpleNamespace(
                selection=selection,
                files=(),
                needs_merge=False,
            )

        monkeypatch.setattr(download_command, "extract_media", fake_extract)
        monkeypatch.setattr(
            download_command, "download_media", fake_download
        )

        assert (
            main(
                [
                    "download",
                    "https://example.com/video",
                    "--proxy",
                    "http://proxy.example:8080",
                    "--no-process",
                ]
            )
            == 0
        )

        assert captured["extract"]["proxy"] == (
            "http://proxy.example:8080"
        )
        assert captured["download"]["proxy"] == (
            "http://proxy.example:8080"
        )
        capsys.readouterr()

    def test_invalid_cli_proxy_is_rejected(
        self,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        from mediaforge_cli.cli import main

        with pytest.raises(SystemExit) as excinfo:
            main(
                [
                    "info",
                    "https://example.com/video",
                    "--proxy",
                    "ftp://proxy.example:21",
                ]
            )

        assert excinfo.value.code == 2
        assert "proxy" in capsys.readouterr().err.lower()
