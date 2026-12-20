"""Sensitive URL and credential redaction helpers for mediaforge-cli.

Redaction keeps useful diagnostic context (scheme, host, port, path, and
non-sensitive query parameters) while replacing credentials, sensitive query or
fragment values, and sensitive nested-URL material with an explicit marker.
"""

from __future__ import annotations

import re
import subprocess
import urllib.parse

REDACTED = "***"

_SENSITIVE_CANONICAL = frozenset(
    {
        "token",
        "accesstoken",
        "refreshtoken",
        "idtoken",
        "authtoken",
        "bearertoken",
        "apitoken",
        "apikey",
        "xapikey",
        "accesskey",
        "secretkey",
        "privatekey",
        "clientkey",
        "key",
        "password",
        "passwd",
        "pwd",
        "pass",
        "secret",
        "clientsecret",
        "appsecret",
        "signature",
        "sig",
        "hmac",
        "auth",
        "authorization",
        "proxyauthorization",
        "session",
        "sessionid",
        "sessionkey",
        "phpsessid",
        "jsessionid",
        "jwt",
        "credential",
        "credentials",
        "code",
        "authcode",
        "authorizationcode",
        "accesscode",
    }
)
_SENSITIVE_SUFFIXES = (
    "token",
    "secret",
    "password",
    "passwd",
    "signature",
    "credential",
    "credentials",
    "sessionid",
    "sessionkey",
    "apikey",
    "accesskey",
    "secretkey",
    "privatekey",
    "authkey",
    "authorization",
)
_URL_SCHEMES = (
    r"https?|ftps?|rtmps?e?|rtmp_ffmpeg|wss?|socks(?:4a?|5h?)?|file|data"
)
_GENERIC_SCHEME = r"[A-Za-z][A-Za-z0-9+.-]*"
_URL_RE = re.compile(
    rf"(?i)\b(?:(?:{_URL_SCHEMES}):[^\s<>\"'`]+"
    rf"|{_GENERIC_SCHEME}:/+[^\s<>\"'`]+)"
)
_AUTHORITY_URL_RE = re.compile(rf"(?i){_GENERIC_SCHEME}://")
_ENCODED_URL_TOKEN_RE = re.compile(
    r"(?i)\b"
    + _GENERIC_SCHEME
    + r"(?:(?:%3A)|(?:(?:%25)+3A))"
    r"(?:(?:%2F)|(?:(?:%25)+2F))"
    r"[A-Za-z0-9%._~:/?#\[\]@!$'()*+,;=-]+"
)
_ASSIGNMENT_RE = re.compile(
    r"(?i)(?<![\w%+-])(?P<namequote>[\"']?)"
    r"(?P<name>[A-Za-z0-9_.%+-]+)(?P=namequote)"
    r"(?P<sep>\s*[:=]\s*)"
    r"(?:(?P<quote>[\"'])(?P<quoted>[^\"']*)(?P=quote)"
    r"|(?P<value>[^\s&,;)#\"'<>]+))"
)
_USERINFO_FALLBACK_RE = re.compile(
    r"(?i)(:/*)([^/?#\s]*@)([^/?#\s]*)"
)
_SCHEME_SPACE_USERINFO_RE = re.compile(
    rf"(?i)\b((?:(?:{_URL_SCHEMES}):/+|{_GENERIC_SCHEME}:/+))"
    r"(\s+)([^\s/?#@]+@)"
    r"(?=[A-Za-z0-9\[\]._-])"
)
_TRAILING_PUNCTUATION = ".,;:!?"
_FRAGMENT_CREDENTIAL_RE = re.compile(
    r"(?<![\w/])([^\s/@:#]+):([^\s/@#]+)@(?=[A-Za-z0-9\[\]._-])"
)
_CLOSING_BRACKETS = {")": "(", "]": "[", "}": "{"}
_AUTH_SCHEMES = frozenset(
    {
        "aws4-hmac-sha256",
        "basic",
        "bearer",
        "bot",
        "digest",
        "hmac",
        "negotiate",
        "ntlm",
        "token",
    }
)
_AUTH_MULTI_TOKEN_SCHEMES = frozenset({"aws4-hmac-sha256", "digest"})
_AUTH_HEADER_NAMES = frozenset({"authorization", "proxyauthorization"})
_OPAQUE_USERINFO_RE = re.compile(
    rf"(?i)(?P<prefix>\b{_GENERIC_SCHEME}:)"
    r"(?P<userinfo>[^\s/?#@\\]*:[^\s/?#@\\]*@)"
    r"(?=[A-Za-z0-9\[\]._-])"
)
_TRUNCATION_MARKER_RE = re.compile(
    r"\n\.\.\.\s*\[truncated[^\]]*\]\s*\.\.\.\n"
)


def _decode_parameter_name(name: str) -> str:
    decoded = name
    for _ in range(3):
        next_value = urllib.parse.unquote_plus(decoded)
        if next_value == decoded:
            break
        decoded = next_value
    return decoded


def _canonical_parameter_name(name: str) -> str:
    decoded = _decode_parameter_name(name)
    return re.sub(r"[^a-z0-9]+", "", decoded.lower())


def _is_sensitive_parameter_name(name: str) -> bool:
    canonical = _canonical_parameter_name(name)
    if not canonical:
        return False
    if canonical in _SENSITIVE_CANONICAL:
        return True
    return canonical.endswith(_SENSITIVE_SUFFIXES)


def _split_trailing_punctuation(candidate: str) -> tuple[str, str]:
    suffix = ""
    while candidate:
        last = candidate[-1]
        if last in _TRAILING_PUNCTUATION:
            candidate = candidate[:-1]
            suffix = last + suffix
            continue
        opening = _CLOSING_BRACKETS.get(last)
        if opening is not None and candidate.count(last) > candidate.count(
            opening
        ):
            candidate = candidate[:-1]
            suffix = last + suffix
            continue
        break
    return candidate, suffix


def _redact_netloc(netloc: str) -> str:
    if "@" not in netloc:
        return netloc
    _userinfo, _separator, hostport = netloc.rpartition("@")
    return f"{REDACTED}@{hostport}"


def _redact_query(query: str, depth: int) -> str:
    if not query:
        return query
    parts: list[str] = []
    for part in query.split("&"):
        if "=" not in part:
            parts.append(_redact_text(part, depth + 1))
            continue
        key, separator, value = part.partition("=")
        if _is_sensitive_parameter_name(key):
            if value:
                value = REDACTED
        else:
            value = _redact_text(value, depth + 1)
        parts.append(f"{key}{separator}{value}")
    return "&".join(parts)


def _redact_fragment(fragment: str, depth: int) -> str:
    if not fragment:
        return fragment
    redacted = _FRAGMENT_CREDENTIAL_RE.sub(
        f"{REDACTED}@",
        fragment,
    )
    return _redact_text(redacted, depth + 1)


def _redact_url_fallback(url: str, depth: int) -> str:
    redacted = _USERINFO_FALLBACK_RE.sub(
        lambda match: (
            f"{match.group(1)}{REDACTED}@{match.group(3)}"
        ),
        url,
    )
    before_fragment, fragment_separator, fragment = redacted.partition("#")
    if fragment_separator:
        fragment = _redact_fragment(fragment, depth + 1)
    base, query_separator, query = before_fragment.partition("?")
    if query_separator:
        query = _redact_query(query, depth + 1)
    redacted = f"{base}{query_separator}{query}"
    if fragment_separator:
        redacted = f"{redacted}{fragment_separator}{fragment}"
    redacted = _redact_encoded_url_tokens(redacted, depth + 1)
    redacted = _redact_assignments(redacted)
    return redacted


def _redact_url(url: str, depth: int = 0) -> str:
    if not _AUTHORITY_URL_RE.match(url):
        return _redact_url_fallback(url, depth)
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return _redact_url_fallback(url, depth)
    if not parsed.netloc:
        return _redact_url_fallback(url, depth)
    netloc = _redact_netloc(parsed.netloc)
    query = _redact_query(parsed.query, depth + 1)
    fragment = _redact_fragment(parsed.fragment, depth + 1)
    if (
        netloc == parsed.netloc
        and query == parsed.query
        and fragment == parsed.fragment
    ):
        return url
    try:
        return urllib.parse.urlunsplit(
            (parsed.scheme, netloc, parsed.path, query, fragment)
        )
    except ValueError:
        return _redact_url_fallback(url, depth)


def _redact_urls(text: str, depth: int) -> str:
    def replace(match: re.Match[str]) -> str:
        candidate, suffix = _split_trailing_punctuation(match.group(0))
        return _redact_url(candidate, depth + 1) + suffix

    return _URL_RE.sub(replace, text)


def _redact_encoded_url_tokens(text: str, depth: int) -> str:
    def replace(match: re.Match[str]) -> str:
        token = match.group(0)
        decoded = token
        for _ in range(4):
            next_value = urllib.parse.unquote(decoded)
            if next_value == decoded:
                break
            decoded = next_value
            if _URL_RE.search(decoded):
                break
        if not _URL_RE.search(decoded):
            return token
        redacted_decoded = _redact_urls(decoded, depth + 1)
        redacted_decoded = _redact_assignments(redacted_decoded)
        return urllib.parse.quote(
            redacted_decoded,
            safe="*:/?#[]@!$'()+,;=",
        )

    return _ENCODED_URL_TOKEN_RE.sub(replace, text)


def _auth_credential_end(text: str, start: int, scheme: str) -> int | None:
    pos = start
    while pos < len(text) and text[pos] in " \t":
        pos += 1
    if pos >= len(text) or text[pos] in "\r\n":
        return None
    if scheme in _AUTH_MULTI_TOKEN_SCHEMES:
        end = pos
        while end < len(text) and text[end] not in "\r\n":
            end += 1
        return end if text[pos:end].strip() else None
    if text[pos] in "\"'":
        quote = text[pos]
        end = pos + 1
        while end < len(text) and text[end] not in (quote, "\r", "\n"):
            end += 1
        if end < len(text) and text[end] == quote:
            return end + 1
        return end if end > pos + 1 else None
    match = re.match(r"[^\s&,;)#\"'<>]+", text[pos:])
    if match is None:
        return None
    return pos + match.end()


def _redact_assignments(text: str) -> str:
    parts: list[str] = []
    last_end = 0
    search_pos = 0
    while True:
        match = _ASSIGNMENT_RE.search(text, search_pos)
        if match is None:
            break
        name = match.group("name")
        quote = match.group("quote")
        value = (
            match.group("quoted")
            if quote is not None
            else match.group("value")
        ) or ""
        assignment = (
            f"{match.group('namequote')}{name}"
            f"{match.group('namequote')}{match.group('sep')}"
        )
        if not _is_sensitive_parameter_name(name):
            next_pos = match.end("sep")
            parts.append(text[last_end:next_pos])
            last_end = next_pos
            search_pos = next_pos
            continue
        parts.append(text[last_end : match.start()])
        replacement_end = match.end()
        if not value:
            parts.append(match.group(0))
        elif quote is not None:
            parts.append(f"{assignment}{quote}{REDACTED}{quote}")
        else:
            canonical = _canonical_parameter_name(name)
            scheme = value.lower()
            if canonical in _AUTH_HEADER_NAMES and scheme in _AUTH_SCHEMES:
                credential_end = _auth_credential_end(
                    text,
                    match.end(),
                    scheme,
                )
                if credential_end is not None:
                    parts.append(f"{assignment}{value} {REDACTED}")
                    replacement_end = credential_end
                else:
                    parts.append(f"{assignment}{REDACTED}")
            else:
                parts.append(f"{assignment}{REDACTED}")
        last_end = replacement_end
        search_pos = replacement_end
    parts.append(text[last_end:])
    return "".join(parts)


def _redact_scheme_space_userinfo(text: str) -> str:
    return _SCHEME_SPACE_USERINFO_RE.sub(
        lambda match: (
            f"{match.group(1)}{match.group(2)}{REDACTED}@"
        ),
        text,
    )


def _redact_opaque_url_credentials(text: str) -> str:
    return _OPAQUE_USERINFO_RE.sub(
        lambda match: f"{match.group('prefix')}{REDACTED}@",
        text,
    )


def _repair_truncated_url_boundaries(text: str) -> str:
    matches = list(_TRUNCATION_MARKER_RE.finditer(text))
    if not matches:
        return text
    parts: list[str] = []
    last = 0
    for match in matches:
        if match.start() < last:
            continue
        head_chunk = text[last : match.start()]
        token_start = len(head_chunk)
        while token_start > 0 and not head_chunk[token_start - 1].isspace():
            token_start -= 1
        head_token = head_chunk[token_start:]
        tail_start = match.end()
        tail_end = tail_start
        while tail_end < len(text) and not text[tail_end].isspace():
            tail_end += 1
        tail_token = text[tail_start:tail_end]
        replacement = head_chunk
        next_last = match.end()
        if head_token and tail_token:
            combined = head_token + tail_token
            if any(
                url_match.start()
                < len(head_token)
                < url_match.end()
                for url_match in _URL_RE.finditer(combined)
            ):
                replacement = head_chunk[:token_start] + combined
                next_last = tail_end
        parts.append(replacement)
        parts.append(match.group(0))
        last = next_last
    parts.append(text[last:])
    return "".join(parts)


def _redact_text(text: str, depth: int = 0) -> str:
    if not isinstance(text, str) or not text:
        return text
    if depth > 4:
        return _redact_assignments(text)
    redacted = _redact_urls(text, depth)
    redacted = _redact_opaque_url_credentials(redacted)
    redacted = _redact_scheme_space_userinfo(redacted)
    redacted = _redact_encoded_url_tokens(redacted, depth)
    return _redact_assignments(redacted)


def redact_sensitive_text(text: str) -> str:
    """Redact sensitive credentials in arbitrary diagnostic text."""
    return _redact_text(_repair_truncated_url_boundaries(text))


def redact_url(url: str) -> str:
    """Redact sensitive components of a single URL."""
    if not isinstance(url, str) or not url:
        return url
    return _redact_url(url, 0)


def redact_proxy_url(proxy: object) -> str:
    """Redact credentials or sensitive values in a proxy URL."""
    if not isinstance(proxy, str):
        return str(proxy)
    if "://" in proxy:
        return _redact_text(proxy, 0)
    if "@" in proxy:
        _userinfo, separator, hostport = proxy.rpartition("@")
        return f"{REDACTED}{separator}{_redact_text(hostport, 0)}"
    return _redact_text(proxy, 0)


def _redact_value(value: object) -> object:
    if isinstance(value, str):
        return redact_sensitive_text(value)
    if isinstance(value, list):
        return [
            _redact_value(item)
            for item in value
        ]
    if isinstance(value, tuple):
        return tuple(
            _redact_value(item)
            for item in value
        )
    if isinstance(value, dict):
        redacted: dict[object, object] = {}
        for key, item in value.items():
            redacted_key = (
                redact_sensitive_text(key)
                if isinstance(key, str)
                else key
            )
            if (
                isinstance(key, str)
                and _is_sensitive_parameter_name(key)
                and isinstance(item, str)
                and item
            ):
                redacted[redacted_key] = REDACTED
            else:
                redacted[redacted_key] = _redact_value(item)
        return redacted
    return value


def _set_redacted_attribute(item: object, name: str) -> None:
    try:
        value = object.__getattribute__(item, name)
    except Exception:
        return
    redacted = _redact_value(value)
    if redacted == value:
        return
    try:
        setattr(item, name, redacted)
    except Exception:
        try:
            object.__setattr__(item, name, redacted)
        except Exception:
            pass


def _redact_exception_object(
    exc: BaseException,
    seen: set[int],
) -> None:
    if id(exc) in seen:
        return
    seen.add(id(exc))

    if isinstance(exc, BaseExceptionGroup):  # type: ignore[attr-defined]
        for child in exc.exceptions:  # type: ignore[attr-defined]
            if isinstance(child, BaseException):
                _redact_exception_object(child, seen)

    for link_name in ("__cause__", "__context__"):
        linked = getattr(exc, link_name, None)
        if isinstance(linked, BaseException):
            _redact_exception_object(linked, seen)

    cause_attr = getattr(exc, "cause", None)
    if isinstance(cause_attr, BaseException):
        _redact_exception_object(cause_attr, seen)
    elif isinstance(cause_attr, str):
        _set_redacted_attribute(exc, "cause")

    exc_info = getattr(exc, "exc_info", None)
    if (
        isinstance(exc_info, tuple)
        and len(exc_info) >= 2
        and isinstance(exc_info[1], BaseException)
    ):
        _redact_exception_object(exc_info[1], seen)

    if isinstance(exc, subprocess.TimeoutExpired):
        for attr in ("cmd", "output", "stderr"):
            _set_redacted_attribute(exc, attr)
    elif isinstance(exc, OSError):
        for attr in (
            "strerror",
            "filename",
            "filename2",
        ):
            _set_redacted_attribute(exc, attr)

    for attr in (
        "orig_msg",
        "msg",
        "message",
        "url",
        "uri",
        "request_url",
        "reason",
        "output",
        "stderr",
        "proxy",
        "filename",
        "filename2",
        "doc",
    ):
        _set_redacted_attribute(exc, attr)

    notes = getattr(exc, "__notes__", None)
    if isinstance(notes, list):
        redacted_notes = [
            redact_sensitive_text(note) if isinstance(note, str) else note
            for note in notes
        ]
        if redacted_notes != notes:
            try:
                exc.__notes__ = redacted_notes  # type: ignore[attr-defined]
            except Exception:
                pass

    args = getattr(exc, "args", None)
    if isinstance(args, tuple):
        redacted_args = tuple(
            _redact_value(arg)
            for arg in args
        )
        if redacted_args != args:
            try:
                exc.args = redacted_args
            except Exception:
                pass


def redact_exception_chain_in_place(exc: BaseException) -> None:
    """Redact sensitive material across an exception chain in place.

    Exception types and object identities are preserved so existing cause
    contracts and exception handling remain compatible.
    """
    if not isinstance(exc, BaseException):
        return
    _redact_exception_object(exc, set())
