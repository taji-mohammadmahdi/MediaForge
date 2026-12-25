"""SSRF protection for mediaforge-cli network access.

Only HTTP and HTTPS destinations on public network addresses are allowed.
The policy rejects loopback, private, link-local, unique-local, unspecified,
reserved, multicast, and IPv4-mapped/6to4/Teredo IPv6 addresses that embed
restricted IPv4 destinations. Hostnames are resolved and validated at the
actual socket connection boundary, then the connection is pinned to a vetted
address to avoid DNS rebinding between validation and connection creation.
Redirect destinations are validated before each redirect is followed.
"""

from __future__ import annotations

import functools
import http.client
import ipaddress
import socket
import urllib.parse
import urllib.request
from collections.abc import Mapping
from typing import Any

from yt_dlp import YoutubeDL
from yt_dlp.downloader import (
    BunnyCdnFD,
    DashSegmentsFD,
    F4mFD,
    HlsFD,
    HttpFD,
    IsmFD,
    MhtmlFD,
    SoopVodFD,
    YoutubeLiveChatFD,
    get_suitable_downloader,
)
from yt_dlp.networking._helper import create_connection as _ytdlp_create_connection
from yt_dlp.networking._urllib import (
    HTTPHandler as _YtDlpHTTPHandler,
    ProxyHandler as _YtDlpProxyHandler,
    RedirectHandler as _YtDlpRedirectHandler,
    UrllibRH as _BaseUrllibRH,
)
from yt_dlp.networking.exceptions import RequestError
from yt_dlp.utils.networking import select_proxy

from mediaforge_cli._redact import (
    redact_exception_chain_in_place,
    redact_proxy_url,
    redact_sensitive_text,
)
from mediaforge_cli.errors import InvalidURLError

_HOSTNAME_MAX_LENGTH = 253
_UNICODE_DOTS = str.maketrans({"\u3002": ".", "\uff0e": ".", "\uff61": "."})
_LOCALHOST_NAMES = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "ip6-localhost",
        "ip6-loopback",
    }
)
_INTERNAL_SUFFIXES = (
    ".localhost",
    ".local",
    ".localdomain",
    ".internal",
    ".lan",
    ".home",
    ".corp",
    ".intranet",
)
_DEFAULT_PORTS = {"http": 80, "https": 443}
_PROXY_SCHEMES = frozenset({"http", "socks4", "socks4a", "socks5", "socks5h"})
_NAT64_NETWORK = ipaddress.IPv6Network("64:ff9b::/96")
_CGNAT_NETWORK = ipaddress.IPv4Network("100.64.0.0/10")
_SPECIAL_RESTRICTED_IPV4 = (
    ipaddress.IPv4Network("192.0.0.0/24"),
    ipaddress.IPv4Network("192.88.99.0/24"),
)
_SPECIAL_RESTRICTED_IPV6 = (
    ipaddress.IPv6Network("fec0::/10"),
    ipaddress.IPv6Network("2001:20::/28"),
    ipaddress.IPv6Network("2001:1::1/128"),
    ipaddress.IPv6Network("2001:1::2/128"),
)
_SAFE_DOWNLOADERS = frozenset(
    {
        HttpFD,
        HlsFD,
        DashSegmentsFD,
        F4mFD,
        IsmFD,
        MhtmlFD,
        BunnyCdnFD,
        SoopVodFD,
        YoutubeLiveChatFD,
    }
)
_HLS_WRAPPERS = frozenset({HlsFD, BunnyCdnFD, SoopVodFD})
_DISABLED_YTDLP_FFMPEG = ""
_NON_PUBLIC_DESTINATION_GUIDANCE = (
    "MediaForge's SSRF protection blocks connections to non-public destinations. "
    "This may be caused by DNS resolver configuration, VPN or proxy settings, "
    "ISP-level filtering, or DNS interception. Check your DNS and network "
    "configuration and retry."
)


class RestrictedNetworkError(RequestError):
    """Raised when yt-dlp attempts to access a restricted network destination."""

    def __init__(
        self,
        msg: str | None = None,
        cause: Exception | str | None = None,
        handler: Any = None,
    ) -> None:
        if isinstance(msg, str):
            msg = redact_sensitive_text(msg)
        if isinstance(cause, BaseException):
            redact_exception_chain_in_place(cause)
        elif isinstance(cause, str):
            cause = redact_sensitive_text(cause)
        super().__init__(msg=msg, cause=cause, handler=handler)


def _normalize_hostname(hostname: str) -> str:
    return hostname.strip().translate(_UNICODE_DOTS).lower().rstrip(".")


def _is_localhost_name(hostname: str) -> bool:
    normalized = _normalize_hostname(hostname)
    return normalized in _LOCALHOST_NAMES or normalized.endswith(_INTERNAL_SUFFIXES)


def parse_ip_literal(hostname: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Parse standard or legacy numeric IPv4/IPv6 host representations."""
    candidate = hostname.strip()
    if candidate.startswith("[") and candidate.endswith("]"):
        candidate = candidate[1:-1]
    if "%" in candidate:
        candidate = candidate.split("%", 1)[0]
    try:
        return ipaddress.ip_address(candidate)
    except ValueError:
        pass
    if ":" in candidate:
        return None
    trimmed = candidate.rstrip(".")
    if not trimmed:
        return None
    try:
        packed = socket.inet_aton(trimmed)
    except OSError:
        return None
    return ipaddress.IPv4Address(packed)


def _is_restricted_address(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> bool:
    if isinstance(address, ipaddress.IPv6Address):
        mapped = address.ipv4_mapped
        if mapped is not None:
            return _is_restricted_address(mapped)
        if address.sixtofour is not None:
            return True
        if address.teredo is not None:
            return True
        if address in _NAT64_NETWORK:
            return True
    return (
        address.is_multicast
        or address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_unspecified
        or address.is_reserved
        or bool(getattr(address, "is_site_local", False))
        or not address.is_global
        or (
            isinstance(address, ipaddress.IPv4Address)
            and any(address in network for network in _SPECIAL_RESTRICTED_IPV4)
        )
        or (
            isinstance(address, ipaddress.IPv6Address)
            and any(address in network for network in _SPECIAL_RESTRICTED_IPV6)
        )
    )


def is_restricted_address(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> bool:
    """Return True when an address is not a suitable public web destination."""
    return _is_restricted_address(address)


def _describe_non_public_address(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> str:
    """Return a diagnostic explanation for a restricted address."""
    if isinstance(address, ipaddress.IPv4Address) and address in _CGNAT_NETWORK:
        return (
            "this address is in the RFC 6598 shared address space used for "
            "Carrier-Grade NAT (CGNAT), which is not a publicly routable destination"
        )
    return "this address is not a publicly routable destination"


def _validate_public_hostname(
    hostname: str,
    url: str,
    *,
    error_type: type[Exception] = InvalidURLError,
) -> str:
    def fail(detail: str) -> Exception:
        safe_url = redact_sensitive_text(str(url))
        return error_type(f"Invalid or restricted media URL ({detail}): {safe_url!r}")

    if not hostname:
        raise fail("missing host")
    if "%" in hostname:
        raise fail("encoded or scoped hostnames are not supported")
    normalized = _normalize_hostname(hostname)
    if (
        hostname.endswith("..")
        or not normalized
        or normalized.startswith(".")
        or ".." in normalized
        or len(normalized) > _HOSTNAME_MAX_LENGTH
    ):
        raise fail("malformed hostname")
    if _is_localhost_name(normalized):
        raise fail("localhost destinations are not public")
    address = parse_ip_literal(normalized)
    if address is not None and is_restricted_address(address):
        raise fail(f"address {address} is not a public network destination")
    return normalized


def _validate_http_url(url: object) -> str:
    if not isinstance(url, str):
        raise InvalidURLError("Media URL must be a string")
    safe_url = redact_sensitive_text(url)
    candidate = url.strip()
    if not candidate:
        raise InvalidURLError("Media URL must not be empty")
    if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in candidate):
        raise InvalidURLError(f"Invalid media URL: {safe_url!r}")
    if "\\" in candidate:
        raise InvalidURLError(f"Invalid media URL: {safe_url!r}")

    try:
        parsed = urllib.parse.urlsplit(candidate)
        port = parsed.port
        hostname = parsed.hostname
    except ValueError as exc:
        redact_exception_chain_in_place(exc)
        raise InvalidURLError(f"Invalid media URL: {safe_url!r}") from exc

    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise InvalidURLError(
            f"Unsupported URL scheme in {safe_url!r}; only http and https are supported"
        )
    if not hostname:
        raise InvalidURLError(f"Invalid media URL (missing host): {safe_url!r}")
    if port == 0:
        raise InvalidURLError(f"Invalid media URL (port 0): {safe_url!r}")
    _validate_public_hostname(hostname, candidate)
    return candidate


def validate_public_url(url: object) -> str:
    """Validate and normalize a user-supplied HTTP(S) URL for public access."""
    return _validate_http_url(url)


def validate_transport_url(url: str, *, allow_data: bool = False) -> str:
    """Validate a URL used by yt-dlp's network layer or a redirect."""
    if allow_data and isinstance(url, str):
        try:
            if urllib.parse.urlsplit(url).scheme.lower() == "data":
                return url
        except ValueError:
            pass
    try:
        return _validate_http_url(url)
    except InvalidURLError as exc:
        raise RestrictedNetworkError(str(exc)) from exc


def validate_proxy_url(proxy: object) -> str | None:
    """Validate an explicitly configured proxy URL.

    Proxies are trusted, user-selected infrastructure. Their host may be
    localhost or private, and proxy-side resolution is outside the direct
    socket-pinning guarantee.
    """
    if proxy is None:
        return None
    if not isinstance(proxy, str):
        raise TypeError("proxy must be a string or None")
    safe_proxy = redact_proxy_url(proxy)
    candidate = proxy.strip()
    if not candidate:
        raise ValueError("proxy must be a non-empty string or None")
    if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in candidate):
        raise ValueError(f"Invalid proxy URL: {safe_proxy!r}")
    if "\\" in candidate:
        raise ValueError(f"Invalid proxy URL: {safe_proxy!r}")
    parse_candidate = candidate if "://" in candidate else f"http://{candidate}"
    try:
        parsed = urllib.parse.urlsplit(parse_candidate)
        port = parsed.port
        hostname = parsed.hostname
    except ValueError as exc:
        redact_exception_chain_in_place(exc)
        raise ValueError(f"Invalid proxy URL: {safe_proxy!r}") from exc
    scheme = parsed.scheme.lower()
    if scheme not in _PROXY_SCHEMES:
        supported = ", ".join(sorted(_PROXY_SCHEMES))
        raise ValueError(
            f"Unsupported proxy scheme in {safe_proxy!r}; expected one of: {supported}"
        )
    if not hostname:
        raise ValueError(f"Invalid proxy URL (missing host): {safe_proxy!r}")
    if port == 0:
        raise ValueError(f"Invalid proxy URL (port 0): {safe_proxy!r}")
    return candidate


def resolve_and_validate_host(
    hostname: str,
    port: int | None,
    *,
    original_url: str | None = None,
) -> list[tuple[Any, ...]]:
    """Resolve a hostname and require every result to be a public address."""
    host = hostname.strip()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if not host:
        raise RestrictedNetworkError(
            f"Blocked network destination (missing host){_url_suffix(original_url)}"
        )
    if "%" in host:
        raise RestrictedNetworkError(
            f"Blocked network destination: scoped or encoded host {hostname!r}"
            f"{_url_suffix(original_url)}"
        )
    normalized_host = _normalize_hostname(host)
    if _is_localhost_name(normalized_host):
        raise RestrictedNetworkError(
            f"Blocked network destination: localhost host {hostname!r}{_url_suffix(original_url)}"
        )
    literal = parse_ip_literal(normalized_host)
    if literal is not None:
        if is_restricted_address(literal):
            raise RestrictedNetworkError(
                f"Blocked network destination: host {hostname!r} uses non-public "
                f"address {literal}{_url_suffix(original_url)}: "
                f"{_describe_non_public_address(literal)}"
            )
        host = str(literal)
    else:
        host = normalized_host
    try:
        results = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
    except (OSError, UnicodeError) as exc:
        raise RestrictedNetworkError(
            f"Could not resolve network destination {hostname!r}{_url_suffix(original_url)}: {exc}"
        ) from exc
    if not results:
        raise RestrictedNetworkError(
            f"Could not resolve network destination {hostname!r}"
            f"{_url_suffix(original_url)}: no addresses returned"
        )

    validated: list[tuple[Any, ...]] = []
    for info in results:
        sockaddr = info[4] if len(info) > 4 else ()
        if not sockaddr:
            raise RestrictedNetworkError(
                f"Could not resolve network destination {hostname!r}"
                f"{_url_suffix(original_url)}: invalid address information"
            )
        raw_address = str(sockaddr[0])
        if "%" in raw_address:
            raw_address = raw_address.split("%", 1)[0]
        try:
            address = ipaddress.ip_address(raw_address)
        except ValueError as exc:
            raise RestrictedNetworkError(
                f"Could not resolve network destination {hostname!r}"
                f"{_url_suffix(original_url)}: invalid address {sockaddr[0]!r}"
            ) from exc
        if is_restricted_address(address):
            raise RestrictedNetworkError(
                f"Blocked network destination: host {hostname!r} resolved to "
                f"non-public address {address}{_url_suffix(original_url)}: "
                f"{_describe_non_public_address(address)}. "
                f"{_NON_PUBLIC_DESTINATION_GUIDANCE}"
            )
        validated.append(info)
    return validated


def _url_suffix(url: str | None) -> str:
    if not url:
        return ""
    return f" for {redact_sensitive_text(url)!r}"


def _proxy_endpoints(proxies: Mapping[str, str]) -> frozenset[tuple[str, int]]:
    endpoints: set[tuple[str, int]] = set()
    for key, value in proxies.items():
        if key == "no" or not isinstance(value, str) or not value:
            continue
        try:
            parsed = urllib.parse.urlsplit(value)
            hostname = parsed.hostname
            port = parsed.port or _DEFAULT_PORTS.get(parsed.scheme.lower())
        except ValueError:
            continue
        if hostname and port is not None:
            endpoints.add((_normalize_hostname(hostname), int(port)))
    return frozenset(endpoints)


def _guarded_create_connection(
    address: tuple[str, int | None],
    timeout: float | object = socket._GLOBAL_DEFAULT_TIMEOUT,
    source_address: tuple[str, int] | None = None,
    *,
    proxy_endpoints: frozenset[tuple[str, int]] = frozenset(),
) -> socket.socket:
    host, port = address
    normalized_host = _normalize_hostname(str(host).strip("[]"))
    try:
        port_value = int(port) if port is not None else None
    except (TypeError, ValueError):
        port_value = None
    if (
        proxy_endpoints
        and port_value is not None
        and (normalized_host, port_value) in proxy_endpoints
    ):
        return _ytdlp_create_connection(address, timeout, source_address)

    infos = resolve_and_validate_host(str(host), port)
    if source_address is not None:
        source_host = str(source_address[0])
        family = socket.AF_INET6 if ":" in source_host else socket.AF_INET
        infos = [info for info in infos if info[0] == family]
        if not infos:
            raise OSError(
                f"No remote IPv{6 if family == socket.AF_INET6 else 4} "
                f"addresses available for connect"
            )

    last_error: OSError | None = None
    for family, socktype, proto, _canonname, sockaddr in infos:
        sock: socket.socket | None = None
        try:
            sock = socket.socket(family, socktype, proto)
            try:
                if timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                    sock.settimeout(timeout)  # type: ignore[arg-type]
                if source_address:
                    sock.bind(source_address)
                sock.connect(sockaddr)
                return sock
            except BaseException:
                sock.close()
                raise
        except OSError as exc:
            last_error = exc
    if last_error is not None:
        raise last_error
    raise OSError("Unable to connect to network destination")


def _create_guarded_http_connection(
    http_class: type[http.client.HTTPConnection],
    source_address: str | None,
    proxy_endpoints: frozenset[tuple[str, int]],
    *args: Any,
    **kwargs: Any,
) -> http.client.HTTPConnection:
    connection = http_class(*args, **kwargs)
    connection._create_connection = functools.partial(  # type: ignore[method-assign]
        _guarded_create_connection,
        proxy_endpoints=proxy_endpoints,
    )
    if source_address is not None:
        connection.source_address = (source_address, 0)
    return connection


class _RestrictedHTTPHandler(_YtDlpHTTPHandler):
    def __init__(
        self,
        *args: Any,
        proxy_endpoints: frozenset[tuple[str, int]] = frozenset(),
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._proxy_endpoints = proxy_endpoints

    def http_open(self, req: Any) -> Any:
        conn_class = self._make_conn_class(http.client.HTTPConnection, req)
        return self.do_open(
            functools.partial(
                _create_guarded_http_connection,
                conn_class,
                self._source_address,
                self._proxy_endpoints,
            ),
            req,
        )

    def https_open(self, req: Any) -> Any:
        conn_class = self._make_conn_class(http.client.HTTPSConnection, req)
        return self.do_open(
            functools.partial(
                _create_guarded_http_connection,
                conn_class,
                self._source_address,
                self._proxy_endpoints,
            ),
            req,
            context=self._context,
        )


class _RestrictedRedirectHandler(_YtDlpRedirectHandler):
    def __init__(self, proxies: Mapping[str, str]) -> None:
        super().__init__()
        self._proxies = dict(proxies)

    def redirect_request(
        self,
        req: Any,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> Any:
        resolved = urllib.parse.urljoin(req.get_full_url(), newurl)
        validate_transport_url(resolved)
        if select_proxy(resolved, self._proxies) is not None:
            try:
                parsed = urllib.parse.urlsplit(resolved)
                hostname = parsed.hostname
                port = parsed.port or _DEFAULT_PORTS.get(parsed.scheme.lower())
            except ValueError as exc:
                redact_exception_chain_in_place(exc)
                raise RestrictedNetworkError(
                    f"Invalid redirect URL {redact_sensitive_text(resolved)!r}: {exc}"
                ) from exc
            if hostname:
                resolve_and_validate_host(hostname, port, original_url=resolved)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class UrllibRH(_BaseUrllibRH):
    """yt-dlp HTTP handler enforcing public destinations and safe redirects."""

    _SUPPORTED_URL_SCHEMES = ("http", "https", "data")
    RH_NAME = "urllib"

    def _create_instance(
        self,
        proxies: Mapping[str, str],
        cookiejar: Any,
        legacy_ssl_support: bool | None = None,
    ) -> Any:
        proxy_endpoints = _proxy_endpoints(proxies)
        opener = urllib.request.OpenerDirector()
        handlers = [
            _YtDlpProxyHandler(proxies),
            _RestrictedHTTPHandler(
                debuglevel=int(bool(self.verbose)),
                context=self._make_sslcontext(legacy_ssl_support=legacy_ssl_support),
                source_address=self.source_address,
                proxy_endpoints=proxy_endpoints,
            ),
            urllib.request.HTTPCookieProcessor(cookiejar),
            urllib.request.DataHandler(),
            urllib.request.UnknownHandler(),
            urllib.request.HTTPDefaultErrorHandler(),
            urllib.request.HTTPErrorProcessor(),
            _RestrictedRedirectHandler(proxies),
        ]
        for handler in handlers:
            opener.add_handler(handler)
        opener.addheaders = []
        return opener

    def _send(self, request: Any) -> Any:
        validate_transport_url(request.url, allow_data=True)
        proxies = self._get_proxies(request)
        if select_proxy(request.url, proxies) is not None:
            try:
                parsed = urllib.parse.urlsplit(request.url)
                hostname = parsed.hostname
                port = parsed.port or _DEFAULT_PORTS.get(parsed.scheme.lower())
            except ValueError as exc:
                redact_exception_chain_in_place(exc)
                raise RestrictedNetworkError(
                    f"Invalid network URL {redact_sensitive_text(request.url)!r}: {exc}"
                ) from exc
            if hostname:
                resolve_and_validate_host(hostname, port, original_url=request.url)
        return super()._send(request)


def _validate_download_url(url: Any) -> None:
    if not isinstance(url, str) or not url.strip():
        return
    candidate = url.strip()
    try:
        scheme = urllib.parse.urlsplit(candidate).scheme.lower()
    except ValueError as exc:
        redact_exception_chain_in_place(exc)
        raise RestrictedNetworkError(
            f"Invalid download URL {redact_sensitive_text(candidate)!r}: {exc}"
        ) from exc
    if scheme:
        validate_transport_url(candidate, allow_data=True)
    elif candidate.startswith("//"):
        validate_transport_url("http:" + candidate, allow_data=True)


def _validate_download_info_urls(info: Mapping[str, Any]) -> None:
    requested = info.get("requested_formats")
    if isinstance(requested, (list, tuple)) and requested:
        formats: list[Mapping[str, Any]] = [item for item in requested if isinstance(item, Mapping)]
    else:
        formats = [info]
    for fmt in formats:
        _validate_download_url(fmt.get("url"))
        _validate_download_url(fmt.get("fragment_base_url"))
        fragments = fmt.get("fragments")
        if not isinstance(fragments, (list, tuple)):
            continue
        for fragment in fragments:
            if not isinstance(fragment, Mapping):
                continue
            _validate_download_url(fragment.get("url"))
            _validate_download_url(fragment.get("path"))


class SecureYoutubeDL(YoutubeDL):
    """YoutubeDL subclass using the public-destination-only request handler."""

    def __init__(
        self,
        params: Mapping[str, Any] | None = None,
        auto_init: bool = True,
    ) -> None:
        merged = dict(params or {})
        merged.setdefault("proxy", "")
        merged.setdefault("external_downloader", {"default": "native"})
        super().__init__(merged, auto_init)

    def build_request_director(self, handlers: Any, preferences: Any = None) -> Any:
        return super().build_request_director([UrllibRH], preferences)

    def dl(
        self,
        name: str,
        info: Mapping[str, Any],
        subtitle: bool = False,
        test: bool = False,
    ) -> Any:
        if not info.get("url"):
            self.raise_no_formats(info, True)
        if test:
            verbose = self.params.get("verbose")
            quiet = self.params.get("quiet") or not verbose
            params = {
                "test": True,
                "quiet": quiet,
                "verbose": verbose,
                "noprogress": quiet,
                "nopart": True,
                "skip_unavailable_fragments": False,
                "keep_fragments": False,
                "overwrites": True,
                "_no_ytdl_file": True,
            }
        else:
            params = self.params
        try:
            fd_cls = get_suitable_downloader(info, params, to_stdout=(name == "-"))
        except Exception as exc:
            redact_exception_chain_in_place(exc)
            raise RestrictedNetworkError(
                f"Unable to select a verified downloader for {info.get('protocol')!r}: {exc}"
            ) from exc
        if fd_cls not in _SAFE_DOWNLOADERS:
            display = (
                getattr(fd_cls, "FD_NAME", None)
                or getattr(fd_cls, "__name__", None)
                or "unavailable"
            )
            live = " live" if info.get("is_live") else ""
            raise RestrictedNetworkError(
                f"Blocked download protocol {info.get('protocol')!r}{live}: "
                f"downloader {display!r} runs outside mediaforge-cli's verified "
                f"SSRF boundary"
            )
        _validate_download_info_urls(info)
        if fd_cls in _HLS_WRAPPERS:
            params = {
                **params,
                "ffmpeg_location": _DISABLED_YTDLP_FFMPEG,
            }
        fd = fd_cls(self, params)
        if not test:
            for hook in self._progress_hooks:
                fd.add_progress_hook(hook)
            urls = '", "'.join(
                (
                    f["url"].split(",", 1)[0] + ",<data>"
                    if f["url"].startswith("data:")
                    else f["url"]
                )
                for f in info.get("requested_formats", []) or [info]
            )
            self.write_debug(f'Invoking {fd.FD_NAME} downloader on "{redact_sensitive_text(urls)}"')
        new_info = self._copy_infodict(info)
        if new_info.get("http_headers") is None:
            new_info["http_headers"] = self._calc_headers(new_info)
        try:
            return fd.download(name, new_info, subtitle)
        except Exception as exc:
            redact_exception_chain_in_place(exc)
            if (
                fd_cls in _HLS_WRAPPERS
                and "m3u8 download detected but ffmpeg could not be found" in str(exc)
            ):
                raise RestrictedNetworkError(
                    "Blocked HLS fallback to external FFmpeg: fallback "
                    "is disabled by mediaforge-cli's SSRF policy"
                ) from exc
            raise
