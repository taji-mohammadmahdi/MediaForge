"""Deterministic S2 regression tests for SSRF protection.

These tests use a local loopback HTTP fixture between yt-dlp and the code under
test, with controlled DNS resolution. Public-success cases explicitly whitelist
the fixture address in the classifier so the fixture can act as a test-only
public destination; restriction cases use production classification unchanged.
No external network, uncontrolled DNS, or real private networks are used.
"""

from __future__ import annotations

import http.server
import ipaddress
import socket
import threading
from contextlib import contextmanager
from collections.abc import Iterator, Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from yt_dlp.networking import Request

from mediaforge_cli import _network
from mediaforge_cli import downloader as downloader_module
from mediaforge_cli._network import (
    SecureYoutubeDL,
    is_restricted_address,
    parse_ip_literal,
    resolve_and_validate_host,
    validate_public_url,
    validate_transport_url,
)
from mediaforge_cli.cli import main as cli_main
from mediaforge_cli.errors import InvalidURLError, NetworkError
from mediaforge_cli.extraction import (
    ExtractionResult,
    MediaMetadata,
    extract_media,
    validate_media_url,
)
from mediaforge_cli.formats import MediaFormat, select_format

PAGE = (
    b"<html><head><title>SSRF Fixture Page</title></head>"
    b"<body><video src='/video.mp4'></video></body></html>"
)
MEDIA = b"media fixture bytes" * 200


class _FixtureHandler(http.server.BaseHTTPRequestHandler):
    def do_HEAD(self) -> None:
        self._serve(head=True)

    def do_GET(self) -> None:
        self._serve(head=False)

    def _serve(self, *, head: bool) -> None:
        self.server.hits.append((self.command, self.path))
        redirect = self.server.redirects.get(self.path)
        if redirect is not None:
            self.send_response(302)
            self.send_header("Location", redirect)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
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
        if not head:
            self.wfile.write(body)

    def log_message(self, *_args: Any) -> None:
        pass


class _FixtureServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _FixtureHandler)
        self.hits: list[tuple[str, str]] = []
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
        }


@contextmanager
def _running_fixture_server() -> Iterator[tuple[_FixtureServer, int]]:
    server = _FixtureServer()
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


@pytest.fixture
def local_server() -> Iterator[tuple[_FixtureServer, int]]:
    with _running_fixture_server() as fixture:
        yield fixture


def _allow_fixture_loopback(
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
        if callable(resolved):
            resolved = resolved(host)
        if isinstance(resolved, BaseException):
            raise resolved
        addresses = [resolved] if isinstance(resolved, str) else list(resolved)
        results: list[Any] = []
        for address in addresses:
            results.extend(original(address, port, *args, **kwargs))
        return results

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    return calls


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


class TestRestrictedAddressClassification:
    @pytest.mark.parametrize(
        ("address", "expected"),
        [
            ("8.8.8.8", False),
            ("1.1.1.1", False),
            ("93.184.216.34", False),
            ("2606:4700:4700::1111", False),
            ("127.0.0.1", True),
            ("127.255.255.254", True),
            ("10.0.0.1", True),
            ("172.16.0.1", True),
            ("192.168.1.1", True),
            ("169.254.169.254", True),
            ("0.0.0.0", True),
            ("100.64.0.1", True),
            ("192.0.2.1", True),
            ("224.0.0.1", True),
            ("255.255.255.255", True),
            ("::1", True),
            ("::", True),
            ("fc00::1", True),
            ("fd12:3456::1", True),
            ("fe80::1", True),
            ("ff02::1", True),
            ("2001:db8::1", True),
            ("::ffff:127.0.0.1", True),
            ("::ffff:10.0.0.1", True),
            ("::ffff:8.8.8.8", False),
            ("64:ff9b::7f00:1", True),
            ("64:ff9b::808:808", True),
            ("2002:7f00:1::1", True),
            ("2002:0808:0808::1", True),
            (
                "2001:0000:4136:e378:8000:63bf:3fff:fdd2",
                True,
            ),
        ],
    )
    def test_address_classification(self, address: str, expected: bool) -> None:
        assert is_restricted_address(ipaddress.ip_address(address)) is expected

    @pytest.mark.parametrize(
        ("literal", "expected"),
        [
            ("127.0.0.1", "127.0.0.1"),
            ("127.1", "127.0.0.1"),
            ("2130706433", "127.0.0.1"),
            ("0x7f000001", "127.0.0.1"),
            ("0177.0.0.1", "127.0.0.1"),
            ("127.0.0.1.", "127.0.0.1"),
            ("[::1]", "::1"),
            ("example.com", None),
        ],
    )
    def test_legacy_numeric_ip_parsing(self, literal: str, expected: str | None) -> None:
        parsed = parse_ip_literal(literal)
        assert (str(parsed) if parsed is not None else None) == expected


class TestPublicURLValidation:
    @pytest.mark.parametrize(
        "url",
        [
            "http://8.8.8.8/video",
            "https://1.1.1.1:443/video",
            "https://[2606:4700:4700::1111]/video",
            "https://[::ffff:8.8.8.8]/video",
            "https://example.com/watch?v=abc123",
            "HTTPS://Example.com/Video",
            "https://example.com:8443/watch?v=1#fragment",
            "https://user:pass@example.com/video",
            "https://127.0.0.1@example.com/video",
            "https://example.com./video",
        ],
    )
    def test_accepts_public_destinations(self, url: str) -> None:
        assert validate_media_url(url) == url

    @pytest.mark.parametrize(
        "url",
        [
            "http://127.0.0.1/video",
            "http://127.255.255.254/video",
            "http://10.0.0.1/video",
            "http://172.16.0.1/video",
            "http://192.168.1.1/video",
            "http://169.254.169.254/latest/meta-data/",
            "http://0.0.0.0/video",
            "http://100.64.0.1/video",
            "http://192.0.2.1/video",
            "http://224.0.0.1/video",
            "http://255.255.255.255/video",
            "http://[::1]/video",
            "http://[::]/video",
            "http://[fc00::1]/video",
            "http://[fd12:3456::1]/video",
            "http://[fe80::1]/video",
            "http://[ff02::1]/video",
            "http://[2001:db8::1]/video",
            "http://[::ffff:127.0.0.1]/video",
            "http://[::ffff:10.0.0.1]/video",
            "http://[::ffff:7f00:1]/video",
            "http://[2002:7f00:1::1]/video",
            "http://localhost/video",
            "http://LOCALHOST/video",
            "http://localhost./video",
            "http://app.localhost/video",
            "http://printer.local/video",
            "http://host.localdomain/video",
            "http://metadata.google.internal/video",
            "http://router.lan/video",
            "http://nas.home/video",
            "http://server.corp/video",
            "http://portal.intranet/video",
            "http://localhost。/video",
            "http://127。0。0。1/video",
            "http://ip6-localhost/video",
            "http://2130706433/video",
            "http://0x7f000001/video",
            "http://127.1/video",
            "http://0177.0.0.1/video",
            "http://[fe80::1%25en0]/video",
            "http://%31%32%37.0.0.1/video",
            "http://example.com@127.0.0.1/video",
            "http://example.com\\\\@127.0.0.1/video",
            "http://127.0.0.1:0/video",
            "http://example.com:65536/video",
            "http://example..com/video",
            "http://example.com../video",
        ],
    )
    def test_rejects_restricted_or_ambiguous_destinations(self, url: str) -> None:
        with pytest.raises(InvalidURLError):
            validate_media_url(url)

    @pytest.mark.parametrize(
        "url",
        [
            "ftp://example.com/video",
            "file:///tmp/video.mp4",
            "gopher://example.com/video",
            "data:text/plain,hello",
            "javascript:alert(1)",
        ],
    )
    def test_rejects_unsupported_initial_schemes(self, url: str) -> None:
        with pytest.raises(InvalidURLError):
            validate_media_url(url)

    def test_transport_allows_data_only_when_requested(self) -> None:
        data_url = "data:text/plain,hello"
        with pytest.raises(_network.RestrictedNetworkError):
            validate_transport_url(data_url)
        assert validate_transport_url(data_url, allow_data=True) == data_url

    def test_public_validator_returns_stripped_url(self) -> None:
        assert validate_public_url("  https://example.com/video\n") == "https://example.com/video"

    def test_restricted_url_is_rejected_before_ytdlp_construction(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from mediaforge_cli import extraction as extraction_module

        class FakeYoutubeDL:
            instances: list[Any] = []

            def __init__(self, options: dict[str, Any]) -> None:
                self.options = options
                type(self).instances.append(self)

            def __enter__(self) -> Any:
                return self

            def __exit__(self, *args: Any) -> bool:
                return False

            def extract_info(self, url: str, download: bool = False) -> Any:
                raise AssertionError("restricted URL reached yt-dlp")

        monkeypatch.setattr(extraction_module, "YoutubeDL", FakeYoutubeDL)

        with pytest.raises(InvalidURLError):
            extract_media("http://127.0.0.1/video")

        assert FakeYoutubeDL.instances == []


class TestHostnameResolutionBoundary:
    def test_private_dns_answer_is_blocked_before_connect(
        self,
        local_server: tuple[_FixtureServer, int],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        server, port = local_server
        calls = _install_dns(monkeypatch, {"private.test": "127.0.0.1"})

        with pytest.raises(NetworkError, match="non-public|Blocked"):
            extract_media(f"http://private.test:{port}/page", socket_timeout=2.0)

        assert any(host == "private.test" for host, _ in calls)
        assert server.hits == []

    def test_mixed_public_and_private_dns_answers_are_rejected(
        self,
        local_server: tuple[_FixtureServer, int],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        server, port = local_server
        _install_dns(
            monkeypatch,
            {"mixed.test": ["8.8.8.8", "127.0.0.1"]},
        )

        with pytest.raises(NetworkError, match="127.0.0.1|non-public"):
            extract_media(f"http://mixed.test:{port}/page", socket_timeout=2.0)

        assert server.hits == []

    def test_dns_resolution_failure_is_a_network_error(
        self,
        local_server: tuple[_FixtureServer, int],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        server, port = local_server
        _install_dns(
            monkeypatch,
            {"unresolvable.test": socket.gaierror("controlled DNS failure")},
        )

        with pytest.raises(NetworkError, match="Could not resolve"):
            extract_media(
                f"http://unresolvable.test:{port}/page",
                socket_timeout=2.0,
            )

        assert server.hits == []

    def test_public_hostname_succeeds_through_secure_handler(
        self,
        local_server: tuple[_FixtureServer, int],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        server, port = local_server
        _allow_fixture_loopback(monkeypatch)
        _install_dns(monkeypatch, {"public.test": "127.0.0.1"})

        result = extract_media(f"http://public.test:{port}/page", socket_timeout=2.0)

        assert "SSRF Fixture Page" in (result.metadata.title or "")
        assert result.formats
        assert ("GET", "/page") in server.hits

    def test_dns_rebinding_resolution_is_pinned_and_used_once(
        self,
        local_server: tuple[_FixtureServer, int],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        server, port = local_server
        _allow_fixture_loopback(monkeypatch)
        resolutions: list[str] = []

        def resolve(host: str) -> str:
            resolutions.append(host)
            if len(resolutions) == 1:
                return "127.0.0.1"
            return "127.0.0.2"

        _install_dns(monkeypatch, {"rebind.test": resolve})
        options = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "socket_timeout": 2.0,
        }
        with SecureYoutubeDL(options) as ydl:
            response = ydl.urlopen(Request(f"http://rebind.test:{port}/page"))
            try:
                body = response.read()
            finally:
                response.close()

        assert b"SSRF Fixture Page" in body
        assert resolutions.count("rebind.test") == 1
        assert ("GET", "/page") in server.hits

    def test_guarded_connection_connects_to_public_ipv6_address(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        gai_calls: list[tuple[str, Any]] = []
        connected: list[Any] = []
        families: list[Any] = []

        def fake_gai(host: str, port: Any, *args: Any, **kwargs: Any) -> list[Any]:
            gai_calls.append((host, port))
            return [
                (
                    socket.AF_INET6,
                    socket.SOCK_STREAM,
                    6,
                    "",
                    ("2606:4700:4700::1111", 443, 0, 0),
                )
            ]

        class FakeSocket:
            def __init__(self, family: Any, *args: Any, **kwargs: Any) -> None:
                families.append(family)

            def settimeout(self, value: Any) -> None:
                pass

            def bind(self, address: Any) -> None:
                pass

            def connect(self, address: Any) -> None:
                connected.append(address)

            def close(self) -> None:
                pass

        monkeypatch.setattr(socket, "getaddrinfo", fake_gai)
        monkeypatch.setattr(_network.socket, "socket", FakeSocket)

        sock = _network._guarded_create_connection(("public.example", 443), 1.0)

        assert isinstance(sock, FakeSocket)
        assert gai_calls == [("public.example", 443)]
        assert families == [socket.AF_INET6]
        assert connected == [("2606:4700:4700::1111", 443, 0, 0)]

    def test_resolve_and_validate_host_rejects_private_ipv6_answers(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(
            socket,
            "getaddrinfo",
            lambda *args, **kwargs: [
                (
                    socket.AF_INET6,
                    socket.SOCK_STREAM,
                    6,
                    "",
                    ("fd00::1", 443, 0, 0),
                )
            ],
        )

        with pytest.raises(_network.RestrictedNetworkError, match="non-public"):
            resolve_and_validate_host("ipv6.example", 443)


class TestBlockedDestinationDiagnostics:
    @pytest.mark.parametrize(
        ("address", "expected"),
        [
            ("100.63.255.255", False),
            ("100.64.0.0", True),
            ("100.64.0.181", True),
            ("100.127.255.255", True),
            ("100.128.0.0", False),
        ],
    )
    def test_cgnat_boundaries_remain_restricted(self, address: str, expected: bool) -> None:
        assert is_restricted_address(ipaddress.ip_address(address)) is expected

    def test_reported_cgnat_literal_url_remains_rejected(self) -> None:
        with pytest.raises(InvalidURLError) as excinfo:
            validate_media_url("http://100.64.0.181/video")

        message = str(excinfo.value)
        assert "100.64.0.181" in message
        assert "not a public network destination" in message

    def test_literal_cgnat_resolution_explains_shared_address_space(self) -> None:
        with pytest.raises(_network.RestrictedNetworkError) as excinfo:
            resolve_and_validate_host("100.64.0.181", 443)

        message = str(excinfo.value)
        assert "Blocked network destination" in message
        assert "100.64.0.181" in message
        assert "RFC 6598" in message
        assert "shared address space" in message
        assert "Carrier-Grade NAT (CGNAT)" in message
        assert "not a publicly routable destination" in message

    def test_cgnat_dns_resolution_message_explains_shared_address_space(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        calls = _install_dns(monkeypatch, {"www.youtube.com": "100.64.0.181"})

        with pytest.raises(_network.RestrictedNetworkError) as excinfo:
            resolve_and_validate_host("www.youtube.com", 443)

        message = str(excinfo.value)
        assert "Blocked network destination" in message
        assert "host 'www.youtube.com' resolved to non-public address 100.64.0.181" in message
        assert "RFC 6598" in message
        assert "shared address space" in message
        assert "Carrier-Grade NAT (CGNAT)" in message
        assert "not a publicly routable destination" in message
        assert "SSRF protection" in message
        assert "may be caused by" in message
        assert "DNS resolver configuration" in message
        assert "VPN or proxy settings" in message
        assert "ISP-level filtering" in message
        assert "DNS interception" in message
        assert "Check your DNS and network configuration and retry" in message
        assert any(host == "www.youtube.com" for host, _ in calls)

    @pytest.mark.parametrize(
        "address",
        [
            "100.64.0.181",
            "10.0.0.1",
            "127.0.0.1",
            "169.254.169.254",
            "fd00::1",
        ],
    )
    def test_resolved_non_public_answers_remain_blocked_with_diagnostic(
        self,
        address: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _install_dns(monkeypatch, {"blocked.example": address})

        with pytest.raises(_network.RestrictedNetworkError) as excinfo:
            resolve_and_validate_host("blocked.example", 443)

        message = str(excinfo.value)
        assert "Blocked network destination" in message
        assert f"non-public address {address}" in message
        assert "not a publicly routable destination" in message
        assert "SSRF protection" in message
        assert "Check your DNS and network configuration and retry" in message

    def test_private_dns_diagnostic_does_not_claim_cgnat(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _install_dns(monkeypatch, {"private.example": "10.0.0.1"})

        with pytest.raises(_network.RestrictedNetworkError) as excinfo:
            resolve_and_validate_host("private.example", 443)

        message = str(excinfo.value)
        assert "non-public address 10.0.0.1" in message
        assert "not a publicly routable destination" in message
        assert "SSRF protection" in message
        assert "may be caused by" in message
        assert "RFC 6598" not in message
        assert "CGNAT" not in message

    def test_mixed_public_and_cgnat_answers_remain_rejected(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _install_dns(monkeypatch, {"mixed.example": ["8.8.8.8", "100.64.0.181"]})

        with pytest.raises(_network.RestrictedNetworkError) as excinfo:
            resolve_and_validate_host("mixed.example", 443)

        message = str(excinfo.value)
        assert "mixed.example" in message
        assert "100.64.0.181" in message
        assert "RFC 6598" in message

    def test_cgnat_resolution_through_extract_media_is_network_error(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _install_dns(monkeypatch, {"example.com": "100.64.0.181"})

        with pytest.raises(NetworkError) as excinfo:
            extract_media("https://example.com/video", socket_timeout=2.0)

        error = excinfo.value
        assert not isinstance(error, InvalidURLError)
        message = str(error)
        assert "Blocked network destination" in message
        assert "host 'example.com' resolved to non-public address 100.64.0.181" in message
        assert "RFC 6598" in message
        assert "CGNAT" in message
        assert "SSRF protection" in message
        assert "Check your DNS and network configuration and retry" in message

    def test_cli_info_reports_cgnat_diagnostic_and_exit_code(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _install_dns(monkeypatch, {"example.com": "100.64.0.181"})

        assert cli_main(["info", "https://example.com/video", "--socket-timeout", "2"]) == 1

        captured = capsys.readouterr()
        assert captured.out == ""
        error_text = " ".join(captured.err.split())
        assert "Error:" in error_text
        assert "Blocked network destination" in error_text
        assert "example.com" in error_text
        assert "100.64.0.181" in error_text
        assert "RFC 6598" in error_text
        assert "CGNAT" in error_text
        assert "SSRF protection" in error_text
        assert "Check your DNS and network configuration and retry" in error_text

    def test_cgnat_target_through_proxy_remains_blocked_before_connection(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _install_dns(monkeypatch, {"www.youtube.com": "100.64.0.181"})

        def fail_socket(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("socket created despite blocked target")

        monkeypatch.setattr(_network.socket, "socket", fail_socket)
        options = {
            "quiet": True,
            "no_warnings": True,
            "proxy": "http://127.0.0.1:3128",
        }

        with SecureYoutubeDL(options) as ydl:
            with pytest.raises(_network.RestrictedNetworkError) as excinfo:
                ydl.urlopen(Request("https://www.youtube.com/watch?v=abc"))

        message = str(excinfo.value)
        assert "host 'www.youtube.com' resolved to non-public address 100.64.0.181" in message
        assert "for 'https://www.youtube.com/watch?v=abc'" in message
        assert "RFC 6598" in message
        assert "CGNAT" in message


class TestRedirectBoundary:
    def test_public_to_public_redirect_succeeds(
        self,
        local_server: tuple[_FixtureServer, int],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        server, port = local_server
        server.redirects["/redirect"] = "/page"
        _allow_fixture_loopback(monkeypatch)
        _install_dns(monkeypatch, {"public.test": "127.0.0.1"})

        result = extract_media(f"http://public.test:{port}/redirect", socket_timeout=2.0)

        assert "SSRF Fixture Page" in (result.metadata.title or "")
        assert ("GET", "/redirect") in server.hits
        assert ("GET", "/page") in server.hits

    def test_redirect_to_private_literal_is_blocked(
        self,
        local_server: tuple[_FixtureServer, int],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        server, port = local_server
        server.redirects["/redirect-private"] = f"http://127.0.0.2:{port}/private"
        _allow_fixture_loopback(monkeypatch, "127.0.0.1")
        _install_dns(monkeypatch, {"public.test": "127.0.0.1"})

        with pytest.raises(NetworkError, match="restricted|non-public"):
            extract_media(
                f"http://public.test:{port}/redirect-private",
                socket_timeout=2.0,
            )

        assert server.hits == [("GET", "/redirect-private")]

    def test_redirect_to_private_hostname_is_blocked(
        self,
        local_server: tuple[_FixtureServer, int],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        server, port = local_server
        server.redirects["/redirect-private-host"] = f"http://private.test:{port}/private"
        _allow_fixture_loopback(monkeypatch, "127.0.0.1")
        _install_dns(
            monkeypatch,
            {
                "public.test": "127.0.0.1",
                "private.test": "127.0.0.2",
            },
        )

        with pytest.raises(NetworkError, match="restricted|non-public"):
            extract_media(
                f"http://public.test:{port}/redirect-private-host",
                socket_timeout=2.0,
            )

        assert server.hits == [("GET", "/redirect-private-host")]

    def test_redirect_to_malformed_or_encoded_host_is_blocked(
        self,
        local_server: tuple[_FixtureServer, int],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        server, port = local_server
        server.redirects["/redirect-encoded"] = "http://%31%32%37.0.0.1/x"
        _allow_fixture_loopback(monkeypatch)
        _install_dns(monkeypatch, {"public.test": "127.0.0.1"})

        with pytest.raises(NetworkError, match="restricted|Invalid|Blocked"):
            extract_media(
                f"http://public.test:{port}/redirect-encoded",
                socket_timeout=2.0,
            )

        assert server.hits == [("GET", "/redirect-encoded")]

    def test_redirect_loop_is_bounded_and_reported(
        self,
        local_server: tuple[_FixtureServer, int],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        server, port = local_server
        server.redirects["/loop"] = "/loop"
        _allow_fixture_loopback(monkeypatch)
        _install_dns(monkeypatch, {"public.test": "127.0.0.1"})

        with pytest.raises(NetworkError, match="redirect loop|HTTP Error"):
            extract_media(f"http://public.test:{port}/loop", socket_timeout=2.0)

        assert 1 <= len(server.hits) <= 10

    def test_redirect_to_unsupported_scheme_is_blocked(
        self,
        local_server: tuple[_FixtureServer, int],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        server, port = local_server
        server.redirects["/redirect-ftp"] = "ftp://example.com/file"
        _allow_fixture_loopback(monkeypatch)
        _install_dns(monkeypatch, {"public.test": "127.0.0.1"})

        with pytest.raises(NetworkError, match="scheme|restricted|Blocked"):
            extract_media(
                f"http://public.test:{port}/redirect-ftp",
                socket_timeout=2.0,
            )

        assert server.hits == [("GET", "/redirect-ftp")]


class TestDownloadBoundary:
    def test_download_media_public_destination_succeeds(
        self,
        local_server: tuple[_FixtureServer, int],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        server, port = local_server
        _allow_fixture_loopback(monkeypatch)
        _install_dns(monkeypatch, {"public.test": "127.0.0.1"})
        monkeypatch.setattr(
            downloader_module,
            "find_ffprobe",
            lambda executable=None: Path("/fake/ffprobe"),
        )
        monkeypatch.setattr(
            downloader_module,
            "validate_media",
            lambda *args, **kwargs: SimpleNamespace(
                duration_check=None, stream_check=None, container_timeline_check=None
            ),
        )
        extraction = _make_download_extraction(f"http://public.test:{port}/video.mp4")
        selection = select_format(extraction.formats, "best")

        result = downloader_module.download_media(
            extraction,
            selection,
            output_dir=tmp_path,
            socket_timeout=2.0,
        )

        assert result.paths
        assert result.primary_path is not None
        assert result.primary_path.read_bytes() == MEDIA
        assert list(tmp_path.iterdir()) == [result.primary_path]
        assert any(path == "/video.mp4" for _, path in server.hits)

    def test_download_media_blocks_private_hostname(
        self,
        local_server: tuple[_FixtureServer, int],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        server, port = local_server
        _install_dns(monkeypatch, {"public.test": "127.0.0.1"})
        monkeypatch.setattr(
            downloader_module,
            "find_ffprobe",
            lambda executable=None: Path("/fake/ffprobe"),
        )
        monkeypatch.setattr(
            downloader_module,
            "validate_media",
            lambda *args, **kwargs: SimpleNamespace(
                duration_check=None, stream_check=None, container_timeline_check=None
            ),
        )
        extraction = _make_download_extraction(f"http://public.test:{port}/video.mp4")
        selection = select_format(extraction.formats, "best")

        with pytest.raises(NetworkError, match="non-public|Blocked"):
            downloader_module.download_media(
                extraction,
                selection,
                output_dir=tmp_path,
                socket_timeout=2.0,
            )

        assert server.hits == []
        assert list(tmp_path.iterdir()) == []

    def test_download_media_blocks_redirect_to_private_destination(
        self,
        local_server: tuple[_FixtureServer, int],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        server, port = local_server
        server.redirects["/video-redirect"] = f"http://127.0.0.2:{port}/video.mp4"
        _allow_fixture_loopback(monkeypatch, "127.0.0.1")
        _install_dns(monkeypatch, {"public.test": "127.0.0.1"})
        monkeypatch.setattr(
            downloader_module,
            "find_ffprobe",
            lambda executable=None: Path("/fake/ffprobe"),
        )
        monkeypatch.setattr(
            downloader_module,
            "validate_media",
            lambda *args, **kwargs: SimpleNamespace(
                duration_check=None, stream_check=None, container_timeline_check=None
            ),
        )
        extraction = _make_download_extraction(f"http://public.test:{port}/video-redirect")
        selection = select_format(extraction.formats, "best")

        with pytest.raises(NetworkError, match="restricted|non-public"):
            downloader_module.download_media(
                extraction,
                selection,
                output_dir=tmp_path,
                socket_timeout=2.0,
            )

        assert ("GET", "/video-redirect") in server.hits
        assert ("GET", "/video.mp4") not in server.hits
        assert list(tmp_path.iterdir()) == []

    def test_hls_manifest_segment_private_destination_is_blocked(
        self,
        local_server: tuple[_FixtureServer, int],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        server, port = local_server
        manifest = (
            "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:1\n"
            f"#EXTINF:1,\nhttp://127.0.0.2:{port}/video.mp4\n"
            "#EXT-X-ENDLIST\n"
        ).encode("ascii")
        server.routes["/manifest.m3u8"] = (
            200,
            {"Content-Type": "application/vnd.apple.mpegurl"},
            manifest,
        )
        _allow_fixture_loopback(monkeypatch, "127.0.0.1")
        _install_dns(monkeypatch, {"public.test": "127.0.0.1"})
        monkeypatch.setattr(
            downloader_module,
            "find_ffprobe",
            lambda executable=None: Path("/fake/ffprobe"),
        )
        monkeypatch.setattr(
            downloader_module,
            "validate_media",
            lambda *args, **kwargs: SimpleNamespace(
                duration_check=None, stream_check=None, container_timeline_check=None
            ),
        )
        extraction = extract_media(
            f"http://public.test:{port}/manifest.m3u8",
            socket_timeout=2.0,
        )
        selection = select_format(extraction.formats, "best")

        with pytest.raises(NetworkError, match="restricted|non-public"):
            downloader_module.download_media(
                extraction,
                selection,
                output_dir=tmp_path,
                socket_timeout=2.0,
            )

        assert ("GET", "/manifest.m3u8") in server.hits
        assert ("GET", "/video.mp4") not in server.hits
        assert list(tmp_path.iterdir()) == []


class TestYtDlpSurface:
    def test_secure_handler_replaces_default_http_handlers(self) -> None:
        options = {"quiet": True, "no_warnings": True}
        with SecureYoutubeDL(options) as ydl:
            handlers = ydl._request_director.handlers
            assert list(handlers) == ["Urllib"]
            handler = handlers["Urllib"]
            assert isinstance(handler, _network.UrllibRH)
            assert handler.RH_KEY == "Urllib"

    def test_download_options_force_native_downloader(self) -> None:
        plan = SimpleNamespace(
            format=SimpleNamespace(format_id="mp4"),
            output_template=str(Path("/tmp/out.%(ext)s")),
        )
        options = downloader_module._build_download_options(plan, 2.0, None, None)
        assert options["external_downloader"] == {"default": "native"}
