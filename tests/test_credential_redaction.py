"""S3 regression tests for sensitive URL credential redaction."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import traceback
import urllib.parse
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from rich.console import Console

from mediaforge_cli import _network
from mediaforge_cli import _redact
from mediaforge_cli import _subprocess
from mediaforge_cli import downloader as downloader_module
from mediaforge_cli import extraction as extraction_module
from mediaforge_cli import ffmpeg as ffmpeg_module
from mediaforge_cli import validation as validation_module
from mediaforge_cli.cli import info as info_command
from mediaforge_cli.cli import download as download_command
from mediaforge_cli.cli import main
from mediaforge_cli.cli._progress import TerminalProgress
from mediaforge_cli.errors import (
    FFmpegExecutionError,
    InvalidMediaFormatError,
    InvalidURLError,
    NetworkError,
)
from mediaforge_cli.extraction import (
    ExtractionResult,
    MediaMetadata,
)
from mediaforge_cli.formats import MediaFormat, FormatSelection, select_format
from mediaforge_cli.progress import DownloadProgress, parse_ytdlp_progress

USER_SECRET = "S3USER_a91c"
PASS_SECRET = "S3PASS_b72d"
TOKEN_SECRET = "S3TOKEN_c53e"
API_SECRET = "S3API_d44f"
FRAG_SECRET = "S3FRAG_e25a"
PROXY_SECRET = "S3PROXY_f16b"
REDIRECT_PASS = "S3REDIRECT_g07c"
ALL_SECRETS = (
    USER_SECRET,
    PASS_SECRET,
    TOKEN_SECRET,
    API_SECRET,
    FRAG_SECRET,
    PROXY_SECRET,
    REDIRECT_PASS,
)
SECRET_URL = (
    f"https://{USER_SECRET}:{PASS_SECRET}@example.com/watch"
    f"?v=abc123&access_token={TOKEN_SECRET}&api_key={API_SECRET}"
    f"#access_token={FRAG_SECRET}"
)
SECRET_URL_NO_CREDS = (
    f"https://example.com/watch?v=abc123&token={TOKEN_SECRET}"
    f"#access_token={FRAG_SECRET}"
)


def assert_no_secrets(text: str) -> None:
    for secret in ALL_SECRETS:
        assert secret not in text, (secret, text)


class _FakeYoutubeDL:
    instances: list[_FakeYoutubeDL] = []
    result: Any = None
    error: BaseException | None = None

    def __init__(self, options: dict[str, Any]) -> None:
        self.options = options
        self.calls: list[tuple[str, bool]] = []
        type(self).instances.append(self)

    def __enter__(self) -> _FakeYoutubeDL:
        return self

    def __exit__(self, *args: Any) -> bool:
        return False

    def extract_info(self, url: str, download: bool = False) -> Any:
        self.calls.append((url, download))
        if type(self).error is not None:
            raise type(self).error
        return type(self).result


def _install_fake_ytdlp(
    monkeypatch: pytest.MonkeyPatch,
    module: Any,
    *,
    result: Any = None,
    error: BaseException | None = None,
) -> type[_FakeYoutubeDL]:
    _FakeYoutubeDL.instances = []
    _FakeYoutubeDL.result = result
    _FakeYoutubeDL.error = error
    monkeypatch.setattr(module, "YoutubeDL", _FakeYoutubeDL)
    return _FakeYoutubeDL


def _media_file(tmp_path: Path, name: str = "media.mp4") -> Path:
    path = tmp_path / name
    path.write_bytes(b"fixture media")
    return path


class TestURLValidationAndProxyRedaction:
    def test_invalid_url_error_redacts_credentials_and_keeps_context(
        self,
    ) -> None:
        with pytest.raises(InvalidURLError) as excinfo:
            extraction_module.validate_media_url(SECRET_URL + " bad")

        message = str(excinfo.value)
        assert_no_secrets(message)
        assert "Invalid media URL" in message
        assert "example.com" in message
        assert "/watch" in message
        assert "v=abc123" in message
        assert "token=***" in message

    def test_restricted_destination_error_redacts_url_secrets(self) -> None:
        url = (
            f"http://{USER_SECRET}:{PASS_SECRET}@127.0.0.1/watch"
            f"?token={TOKEN_SECRET}#access_token={FRAG_SECRET}"
        )
        with pytest.raises(InvalidURLError) as excinfo:
            extraction_module.validate_media_url(url)

        message = str(excinfo.value)
        assert_no_secrets(message)
        assert "127.0.0.1" in message
        assert "not a public network destination" in message

    def test_malformed_url_error_redacts_credentials(self) -> None:
        url = (
            f"https://{USER_SECRET}:{PASS_SECRET}@[::1/broken"
            f"?token={TOKEN_SECRET}#access_token={FRAG_SECRET}"
        )
        with pytest.raises(InvalidURLError) as excinfo:
            extraction_module.validate_media_url(url)

        message = str(excinfo.value)
        assert_no_secrets(message)
        assert "Invalid media URL" in message

    @pytest.mark.parametrize(
        "url",
        [
            (
                f"https:/{USER_SECRET}:{PASS_SECRET}@example.com/watch"
                f"?token={TOKEN_SECRET}#access_token={FRAG_SECRET}"
            ),
            (
                f"https:{USER_SECRET}:{PASS_SECRET}@example.com/watch"
                f"?token={TOKEN_SECRET}#access_token={FRAG_SECRET}"
            ),
            (
                f"https:/{USER_SECRET}:{PASS_SECRET}@example.com/watch"
                f"?next=https://inner.example/play"
                f"?token={TOKEN_SECRET}#access_token={FRAG_SECRET}"
            ),
            (
                f"https:///{USER_SECRET}:{PASS_SECRET}@example.com/watch"
                f"?token={TOKEN_SECRET}#access_token={FRAG_SECRET}"
            ),
            (
                f"https:// {USER_SECRET}:{PASS_SECRET}@example.com/watch"
                f"?token={TOKEN_SECRET}#access_token={FRAG_SECRET}"
            ),
        ],
    )
    def test_single_slash_and_opaque_url_errors_redact_credentials(
        self,
        url: str,
    ) -> None:
        with pytest.raises(InvalidURLError) as excinfo:
            extraction_module.validate_media_url(url)

        message = str(excinfo.value)
        assert_no_secrets(message)
        assert "Invalid media URL" in message
        assert "example.com" in message
        assert "token=***" in message

    def test_proxy_validation_errors_redact_proxy_credentials(self) -> None:
        for proxy in (
            f"http://{USER_SECRET}:{PROXY_SECRET}@proxy.example:99999",
            f"ftp://{USER_SECRET}:{PROXY_SECRET}@proxy.example:21",
            f"{USER_SECRET}:{PROXY_SECRET}@proxy.example:badport",
        ):
            with pytest.raises(ValueError) as excinfo:
                extraction_module.validate_proxy_url(proxy)
            message = str(excinfo.value)
            assert_no_secrets(message)
            assert "proxy.example" in message or "proxy" in message.lower()

    def test_cli_invalid_proxy_error_redacts_credentials(
        self,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        proxy = (
            f"ftp://{USER_SECRET}:{PROXY_SECRET}@proxy.example:21"
        )
        with pytest.raises(SystemExit) as excinfo:
            main(
                [
                    "info",
                    "https://example.com/watch?v=abc123",
                    "--proxy",
                    proxy,
                ]
            )

        assert excinfo.value.code == 2
        captured = capsys.readouterr()
        assert_no_secrets(captured.err)
        assert "proxy" in captured.err.lower()
        assert "Unsupported proxy scheme" in captured.err

    def test_non_sensitive_url_is_not_obscured(self) -> None:
        url = "https://example.com/watch?v=abc123"
        with pytest.raises(InvalidURLError) as excinfo:
            extraction_module.validate_media_url(url + " extra")
        message = str(excinfo.value)
        assert url in message
        assert "***" not in message

    @pytest.mark.parametrize("scheme", ["rtmpt", "sftp", "rtsp", "mms"])
    def test_unsupported_scheme_validation_redacts_userinfo(
        self,
        scheme: str,
    ) -> None:
        url = (
            f"{scheme}://{USER_SECRET}:{PASS_SECRET}@example.com:8443"
            f"/watch?token={TOKEN_SECRET}#access_token={FRAG_SECRET}"
        )
        with pytest.raises(InvalidURLError) as excinfo:
            extraction_module.validate_media_url(url)

        message = str(excinfo.value)
        assert_no_secrets(message)
        assert scheme in message
        assert "example.com:8443" in message
        assert "***@example.com:8443" in message
        assert "token=***" in message

    def test_unsupported_scheme_malformed_forms_redact_credentials(
        self,
    ) -> None:
        for url in (
            (
                f"rtmpt:/{USER_SECRET}:{PASS_SECRET}@example.com/watch"
                f"?token={TOKEN_SECRET}#access_token={FRAG_SECRET}"
            ),
            (
                f"rtmpt:///{USER_SECRET}:{PASS_SECRET}@example.com/watch"
                f"?token={TOKEN_SECRET}#access_token={FRAG_SECRET}"
            ),
            (
                f"rtmpt:// {USER_SECRET}:{PASS_SECRET}@example.com/watch"
                f"?token={TOKEN_SECRET}#access_token={FRAG_SECRET}"
            ),
            (
                f"rtmpt:{USER_SECRET}:{PASS_SECRET}@example.com/watch"
                f"?token={TOKEN_SECRET}#access_token={FRAG_SECRET}"
            ),
            (
                f"custom:{USER_SECRET}:{PASS_SECRET}@example.com/watch"
                f"?token={TOKEN_SECRET}#access_token={FRAG_SECRET}"
            ),
        ):
            with pytest.raises(InvalidURLError) as excinfo:
                extraction_module.validate_media_url(url)
            message = str(excinfo.value)
            assert_no_secrets(message)
            assert "example.com" in message
            assert "***@example.com" in message
            assert "token=***" in message

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            (
                f"rtsp:{USER_SECRET}:{PASS_SECRET}@example.com:8554/stream"
                f"?token={TOKEN_SECRET}",
                "rtsp:***@example.com:8554/stream?token=***",
            ),
            (
                f"custom:{USER_SECRET}:{PASS_SECRET}@[2001:db8::1]:8443/play"
                f"?token={TOKEN_SECRET}",
                "custom:***@[2001:db8::1]:8443/play?token=***",
            ),
        ],
    )
    def test_unsupported_opaque_scheme_direct_redaction(
        self,
        url: str,
        expected: str,
    ) -> None:
        redacted = _redact.redact_sensitive_text(url)

        assert_no_secrets(redacted)
        assert redacted == expected

    def test_unsupported_scheme_direct_redaction_handles_encodings_and_ipv6(
        self,
    ) -> None:
        encoded_user = urllib.parse.quote(USER_SECRET, safe="")
        encoded_pass = urllib.parse.quote(PASS_SECRET, safe="")
        url = (
            f"rtmpt://{encoded_user}:{encoded_pass}@[2001:db8::1]:8443/play"
            f"?token={TOKEN_SECRET}#access_token={FRAG_SECRET}"
        )
        redacted = _redact.redact_sensitive_text(url)

        assert_no_secrets(redacted)
        assert encoded_user not in redacted
        assert encoded_pass not in redacted
        assert "rtmpt://***@[2001:db8::1]:8443/play" in redacted
        assert "token=***" in redacted
        assert "access_token=***" in redacted

        ipv4_redacted = _redact.redact_sensitive_text(
            f"rtsp://{USER_SECRET}:{PASS_SECRET}@192.0.2.1:8554/stream"
            f"?token={TOKEN_SECRET}"
        )
        assert_no_secrets(ipv4_redacted)
        assert "rtsp://***@192.0.2.1:8554/stream" in ipv4_redacted
        assert "token=***" in ipv4_redacted

    def test_unsupported_scheme_proxy_validation_redacts_credentials(
        self,
    ) -> None:
        proxy = (
            f"rtmpt://{USER_SECRET}:{PROXY_SECRET}@proxy.example:8080"
        )
        with pytest.raises(ValueError) as excinfo:
            extraction_module.validate_proxy_url(proxy)

        message = str(excinfo.value)
        assert_no_secrets(message)
        assert "proxy.example:8080" in message
        assert "***@proxy.example:8080" in message

    def test_mixed_supported_and_unsupported_urls_in_diagnostic(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        mixed = (
            f"failed {SECRET_URL} and "
            f"rtmpt://{USER_SECRET}:{PASS_SECRET}@other.example:8443/play"
            f"?token={TOKEN_SECRET}#access_token={FRAG_SECRET}"
        )
        _install_fake_ytdlp(
            monkeypatch,
            extraction_module,
            error=RuntimeError(mixed),
        )

        with pytest.raises(Exception) as excinfo:
            extraction_module.extract_media("https://example.com/ok")

        text = str(excinfo.value)
        assert_no_secrets(text)
        assert "https://***@example.com" in text
        assert "rtmpt://***@other.example:8443" in text
        assert "token=***" in text

    def test_non_url_text_is_not_corrupted(self) -> None:
        text = (
            "contact user@example.com; file C:/path/file; "
            "note:/plain/value; token=S3TOKEN_c53e"
        )
        redacted = _redact.redact_sensitive_text(text)

        assert "user@example.com" in redacted
        assert "C:/path/file" in redacted
        assert "note:/plain/value" in redacted
        assert "token=***" in redacted
        assert_no_secrets(redacted)

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            (
                f"Authorization: Bearer {TOKEN_SECRET}",
                "Authorization: Bearer ***",
            ),
            (
                f"Proxy-Authorization: Basic {PROXY_SECRET}",
                "Proxy-Authorization: Basic ***",
            ),
            (
                f'Authorization: Digest username="{USER_SECRET}", '
                f'response="{PASS_SECRET}"',
                "Authorization: Digest ***",
            ),
            (
                f"Authorization: AWS4-HMAC-SHA256 "
                f"Credential={USER_SECRET}/scope, Signature={PASS_SECRET}",
                "Authorization: AWS4-HMAC-SHA256 ***",
            ),
        ],
    )
    def test_authorization_header_credentials_are_redacted(
        self,
        text: str,
        expected: str,
    ) -> None:
        redacted = _redact.redact_sensitive_text(text)

        assert_no_secrets(redacted)
        assert redacted == expected


class TestExtractionDownloadRedaction:
    def test_ytdlp_error_chain_and_traceback_are_redacted(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        inner = RuntimeError(f"inner failure at {SECRET_URL}")
        outer = TypeError(f"outer failure at {SECRET_URL_NO_CREDS}")
        outer.__cause__ = inner
        fake = _install_fake_ytdlp(
            monkeypatch, extraction_module, error=outer
        )

        with pytest.raises(Exception) as excinfo:
            extraction_module.extract_media("https://example.com/ok")

        error = excinfo.value
        assert fake.instances[0].options["proxy"] == ""
        assert_no_secrets(str(error))
        assert_no_secrets(str(error.__cause__))
        assert_no_secrets("".join(traceback.format_exception(error)))
        assert "example.com" in str(error)
        assert "watch" in str(error)
        assert "v=abc123" in str(error)
        if hasattr(outer, "__cause__"):
            assert outer.__cause__ is inner or error.__cause__ is outer

    def test_extraction_fallback_uses_redacted_source_url(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _install_fake_ytdlp(
            monkeypatch, extraction_module, error=RuntimeError("")
        )

        with pytest.raises(Exception) as excinfo:
            extraction_module.extract_media(SECRET_URL)

        message = str(excinfo.value)
        assert_no_secrets(message)
        assert "https://***@example.com/watch" in message
        assert "v=abc123" in message

    def test_metadata_and_cli_redact_but_download_uses_raw_url(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        info = {
            "webpage_url": SECRET_URL,
            "id": "abc123",
            "title": f"Title {SECRET_URL}",
            "description": f"Description {SECRET_URL}",
            "uploader": f"Uploader {SECRET_URL}",
            "formats": [
                {
                    "format_id": "18",
                    "ext": "mp4",
                    "vcodec": "avc1",
                    "acodec": "mp4a",
                }
            ],
        }
        fake = _install_fake_ytdlp(
            monkeypatch, extraction_module, result=info
        )

        extraction = extraction_module.extract_media(SECRET_URL)

        assert fake.instances[0].calls[0][0] == SECRET_URL
        assert_no_secrets(extraction.metadata.source_url)
        assert_no_secrets(extraction.metadata.webpage_url or "")
        assert_no_secrets(extraction.metadata.title or "")
        assert_no_secrets(extraction.metadata.description or "")
        assert_no_secrets(extraction.metadata.uploader or "")
        assert_no_secrets(repr(extraction.metadata))
        assert_no_secrets(repr(extraction))
        assert "example.com" in extraction.metadata.source_url
        assert "v=abc123" in extraction.metadata.source_url

        download_calls: list[str] = []

        class FakeDownloadYDL:
            def __init__(self, options: dict[str, Any]) -> None:
                self.options = options

            def __enter__(self) -> FakeDownloadYDL:
                return self

            def __exit__(self, *args: Any) -> bool:
                return False

            def extract_info(self, url: str, download: bool = True) -> Any:
                download_calls.append(url)
                template = self.options["outtmpl"]["default"]
                path = Path(
                    template[: -len("%(ext)s")] + "mp4"
                ) if template.endswith("%(ext)s") else Path(template)
                path.write_bytes(b"downloaded media")
                return {
                    "id": "abc123",
                    "format_id": "18",
                    "filepath": str(path),
                    "requested_downloads": [
                        {"format_id": "18", "filepath": str(path)}
                    ],
                }

        monkeypatch.setattr(
            downloader_module, "YoutubeDL", FakeDownloadYDL
        )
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
        selection = select_format(extraction.formats, "best")
        result = downloader_module.download_media(
            extraction,
            selection,
            output_dir=tmp_path,
        )

        assert download_calls == [SECRET_URL]
        assert_no_secrets(repr(result.metadata))
        assert result.primary_path is not None
        assert result.primary_path.read_bytes() == b"downloaded media"

    def test_download_error_classification_redacts_chain(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        from yt_dlp.networking.exceptions import TransportError

        extraction = ExtractionResult(
            metadata=MediaMetadata(
                source_url=SECRET_URL,
                title="Video",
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
        selection = select_format(extraction.formats, "best")
        inner = RuntimeError(f"inner at {SECRET_URL}")
        transport = TransportError(f"transport failed at {SECRET_URL}")
        transport.__cause__ = inner
        _install_fake_ytdlp(
            monkeypatch, downloader_module, error=transport
        )
        monkeypatch.setattr(
            downloader_module,
            "find_ffprobe",
            lambda executable=None: Path("/fake/ffprobe"),
        )

        with pytest.raises(NetworkError) as excinfo:
            downloader_module.download_media(
                extraction,
                selection,
                output_dir=tmp_path,
            )

        error = excinfo.value
        assert_no_secrets(str(error))
        assert_no_secrets(str(error.__cause__))
        assert_no_secrets("".join(traceback.format_exception(error)))
        assert "example.com" in str(error)
        assert list(tmp_path.iterdir()) == []

    def test_exception_container_args_are_redacted(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        error = RuntimeError(
            {
                "token": TOKEN_SECRET,
                "url": SECRET_URL,
                "items": [SECRET_URL_NO_CREDS],
            }
        )
        _install_fake_ytdlp(
            monkeypatch,
            extraction_module,
            error=error,
        )

        with pytest.raises(Exception) as excinfo:
            extraction_module.extract_media("https://example.com/ok")

        wrapped = excinfo.value
        assert_no_secrets(str(wrapped))
        assert_no_secrets("".join(traceback.format_exception(wrapped)))
        assert_no_secrets(repr(error.args))
        assert "token" in repr(error.args)

    def test_nested_assignment_in_error_message_is_redacted(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        message = (
            f"note: token={TOKEN_SECRET} "
            f"error: password=\"{PASS_SECRET}\""
        )
        _install_fake_ytdlp(
            monkeypatch,
            extraction_module,
            error=RuntimeError(message),
        )

        with pytest.raises(Exception) as excinfo:
            extraction_module.extract_media("https://example.com/ok")

        text = str(excinfo.value)
        assert_no_secrets(text)
        assert "note:" in text
        assert "token=***" in text
        assert 'password="***"' in text

    def test_authorization_header_in_error_message_is_redacted(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        message = f"request failed Authorization: Bearer {TOKEN_SECRET}"
        _install_fake_ytdlp(
            monkeypatch,
            extraction_module,
            error=RuntimeError(message),
        )

        with pytest.raises(Exception) as excinfo:
            extraction_module.extract_media("https://example.com/ok")

        text = str(excinfo.value)
        assert_no_secrets(text)
        assert "Authorization: Bearer ***" in text

    def test_nested_and_encoded_url_secrets_are_redacted(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        decoded_url = (
            f"https://{USER_SECRET}:{PASS_SECRET}@inner.example/play"
            f"?token={TOKEN_SECRET}"
        )
        encoded_url = urllib.parse.quote(decoded_url, safe="")
        double_encoded = urllib.parse.quote(encoded_url, safe="")
        message = (
            f"failed outer https://outer.example/?next={decoded_url} "
            f"encoded https://outer.example/?next={encoded_url} "
            f"double https://outer.example/?next={double_encoded}"
        )
        _install_fake_ytdlp(
            monkeypatch,
            extraction_module,
            error=RuntimeError(message),
        )

        with pytest.raises(Exception) as excinfo:
            extraction_module.extract_media("https://example.com/ok")

        text = str(excinfo.value)
        assert_no_secrets(text)
        assert "outer.example" in text
        assert "inner.example" in text
        assert "token=***" in text


class TestCLIOutputRedaction:
    def test_info_success_output_redacts_metadata_and_long_description(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        description = (
            "x" * 190
            + " token="
            + TOKEN_SECRET
            + " "
            + SECRET_URL
        )
        metadata = MediaMetadata(
            source_url=SECRET_URL,
            webpage_url=SECRET_URL,
            id="abc123",
            title=f"Title {SECRET_URL}",
            description=description,
            uploader=f"Uploader {SECRET_URL}",
        )
        extraction = ExtractionResult(
            metadata=metadata,
            formats=(
                MediaFormat(
                    format_id="18",
                    ext="mp4",
                    vcodec="avc1",
                    acodec="mp4a",
                ),
            ),
        )
        monkeypatch.setattr(
            info_command,
            "extract_media",
            lambda url, **kwargs: extraction,
        )

        assert (
            main(["info", "https://example.com/watch?v=abc123"]) == 0
        )

        captured = capsys.readouterr()
        assert_no_secrets(captured.out)
        assert_no_secrets(captured.err)
        assert "URL:" in captured.out
        assert "example.com" in captured.out
        assert "watch" in captured.out
        assert "v=abc123" in captured.out
        assert "Title:" in captured.out

    def test_info_error_output_redacts_secret_url(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        def fail_extract(url: str, **kwargs: Any) -> ExtractionResult:
            raise NetworkError(f"network failure for {SECRET_URL_NO_CREDS}")

        monkeypatch.setattr(info_command, "extract_media", fail_extract)

        assert main(["info", "https://example.com/video"]) == 1

        captured = capsys.readouterr()
        assert_no_secrets(captured.out)
        assert_no_secrets(captured.err)
        assert "Error:" in captured.err
        assert "example.com" in captured.err
        assert "token=***" in captured.err

    def test_download_render_redacts_title_and_paths(self) -> None:
        secret_path = f"/tmp/{SECRET_URL}/file.mp4"
        extraction = ExtractionResult(
            metadata=MediaMetadata(
                source_url="https://example.com/video",
                title=f"Download {SECRET_URL}",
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
        download = SimpleNamespace(
            selection=FormatSelection(video=extraction.formats[0]),
            files=(
                SimpleNamespace(
                    path=Path(secret_path),
                    size_bytes=123,
                ),
            ),
            needs_merge=False,
        )
        processed = SimpleNamespace(
            path=Path(secret_path),
            operation="merge",
            container="mp4",
            size_bytes=123,
            source_paths=(Path(secret_path),),
        )
        output = io.StringIO()
        console = Console(
            file=output,
            width=200,
            color_system=None,
        )

        download_command.render_download_result(
            console,
            extraction,
            download,
            processed,
            process_skipped=False,
        )

        text = output.getvalue()
        assert_no_secrets(text)
        assert "Downloaded files:" in text
        assert "example.com" in text


class TestProgressAndDebugRedaction:
    def test_parse_progress_redacts_error_message_and_repr(self) -> None:
        event = parse_ytdlp_progress(
            {
                "status": "error",
                "error": f"failed for {SECRET_URL}",
                "filename": f"/downloads/token={TOKEN_SECRET}.mp4",
                "info_dict": {"title": f"Title {SECRET_URL}"},
            }
        )

        assert event is not None
        assert_no_secrets(event.message or "")
        assert_no_secrets(event.filename or "")
        assert_no_secrets(event.title or "")
        assert_no_secrets(repr(event))
        assert "example.com" in (event.message or "")
        assert "token=***" in (event.message or "")

    def test_terminal_progress_redacts_before_truncation(self) -> None:
        message = (
            "x" * 110
            + " token="
            + TOKEN_SECRET
            + " "
            + SECRET_URL_NO_CREDS
        )
        output = io.StringIO()
        console = Console(
            file=output,
            width=180,
            color_system=None,
            force_terminal=True,
            legacy_windows=False,
            _environ={"TERM": "xterm-256color"},
        )
        event = DownloadProgress(
            status="error",
            format_id="137",
            message=message,
        )
        reporter = TerminalProgress(console)
        with reporter:
            reporter.download_progress(event)

        text = output.getvalue()
        assert_no_secrets(text)
        assert "Download failed" in text or "Failed:" in text

    def test_secure_ytdlp_debug_output_redacts_urls(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        class FakeFD:
            FD_NAME = "fake"

            def __init__(self, ydl: Any, params: dict[str, Any]) -> None:
                self.ydl = ydl
                self.params = params
                self.hooks: list[Any] = []

            def add_progress_hook(self, hook: Any) -> None:
                self.hooks.append(hook)

            def download(self, name: str, info: Any, subtitle: bool) -> bool:
                return True

        monkeypatch.setattr(
            _network,
            "get_suitable_downloader",
            lambda info, params, to_stdout=False: FakeFD,
        )
        monkeypatch.setattr(
            _network, "_SAFE_DOWNLOADERS", frozenset({FakeFD})
        )
        options = {
            "quiet": True,
            "no_warnings": True,
            "proxy": "",
            "external_downloader": {"default": "native"},
        }
        with _network.SecureYoutubeDL(options) as ydl:
            messages: list[str] = []
            monkeypatch.setattr(ydl, "write_debug", messages.append)
            ydl.dl(
                str(tmp_path / "out.mp4"),
                {
                    "url": SECRET_URL_NO_CREDS,
                    "protocol": "http",
                    "ext": "mp4",
                    "format_id": "18",
                    "http_headers": {},
                },
            )

        assert messages
        joined = "\n".join(messages)
        assert_no_secrets(joined)
        assert "example.com" in joined
        assert "token=***" in joined


class TestFFmpegFFprobeSubprocessRedaction:
    def test_ffmpeg_execution_error_redacts_command_and_stderr(self) -> None:
        error = FFmpegExecutionError(
            f"command failed for {SECRET_URL}",
            command=[
                "/fake/ffmpeg",
                "-i",
                SECRET_URL,
                "-y",
                "/tmp/out.mp4",
            ],
            returncode=1,
            stderr=f"failed opening {SECRET_URL}",
        )

        assert_no_secrets(str(error))
        assert_no_secrets(error.stderr or "")
        assert_no_secrets(" ".join(error.command or ()))
        assert "example.com" in str(error)
        assert "token=***" in (error.stderr or "")
        assert "example.com" in " ".join(error.command or ())

    def test_inspect_media_ffprobe_stderr_and_traceback_are_redacted(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        path = _media_file(tmp_path)
        monkeypatch.setattr(
            validation_module,
            "find_ffprobe",
            lambda executable=None: Path("/fake/ffprobe"),
        )

        def fake_run(command: list[str], **kwargs: Any) -> Any:
            return subprocess.CompletedProcess(
                command,
                1,
                stdout="",
                stderr=f"probe failure at {SECRET_URL}",
            )

        monkeypatch.setattr(
            validation_module, "run_bounded_subprocess", fake_run
        )

        with pytest.raises(FFmpegExecutionError) as excinfo:
            validation_module.inspect_media(path)

        error = excinfo.value
        assert_no_secrets(str(error))
        assert_no_secrets(error.stderr or "")
        assert_no_secrets("".join(traceback.format_exception(error)))
        assert "example.com" in str(error)
        assert "token=***" in (error.stderr or "")

    def test_inspect_media_ffprobe_timeout_cause_is_redacted(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        path = _media_file(tmp_path)
        monkeypatch.setattr(
            validation_module,
            "find_ffprobe",
            lambda executable=None: Path("/fake/ffprobe"),
        )

        def fake_run(command: list[str], **kwargs: Any) -> Any:
            raise subprocess.TimeoutExpired(
                command,
                0.1,
                output=f"partial output at {SECRET_URL}",
                stderr=f"timeout at {SECRET_URL}",
            )

        monkeypatch.setattr(
            validation_module, "run_bounded_subprocess", fake_run
        )

        with pytest.raises(FFmpegExecutionError) as excinfo:
            validation_module.inspect_media(path)

        error = excinfo.value
        assert_no_secrets(str(error))
        assert_no_secrets(error.stderr or "")
        assert_no_secrets("".join(traceback.format_exception(error)))
        assert isinstance(error.__cause__, subprocess.TimeoutExpired)
        assert_no_secrets(error.__cause__.stderr or "")
        assert_no_secrets(error.__cause__.output or "")
        assert_no_secrets(error.__cause__.stdout or "")
        assert_no_secrets(repr(error.__cause__.args))

    def test_ffprobe_json_error_payload_is_redacted(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        path = _media_file(tmp_path)
        payload = json.dumps(
            {
                "error": {
                    "string": f"probe failure at {SECRET_URL}",
                    "details": f"token={TOKEN_SECRET}",
                }
            }
        )
        monkeypatch.setattr(
            validation_module,
            "find_ffprobe",
            lambda executable=None: Path("/fake/ffprobe"),
        )

        def fake_run(command: list[str], **kwargs: Any) -> Any:
            return subprocess.CompletedProcess(
                command,
                0,
                stdout=payload,
                stderr="",
            )

        monkeypatch.setattr(
            validation_module, "run_bounded_subprocess", fake_run
        )

        with pytest.raises(InvalidMediaFormatError) as excinfo:
            validation_module.inspect_media(path)

        error = excinfo.value
        assert_no_secrets(str(error))
        assert "example.com" in str(error)
        assert "token=***" in str(error)

    def test_malformed_ffprobe_json_doc_redacts_quoted_credentials(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        path = _media_file(tmp_path)
        payload = (
            f'{{"token": "{TOKEN_SECRET}", '
            f'"url": "{SECRET_URL}", "next": true'
        )
        monkeypatch.setattr(
            validation_module,
            "find_ffprobe",
            lambda executable=None: Path("/fake/ffprobe"),
        )

        def fake_run(command: list[str], **kwargs: Any) -> Any:
            return subprocess.CompletedProcess(
                command,
                0,
                stdout=payload,
                stderr="",
            )

        monkeypatch.setattr(
            validation_module, "run_bounded_subprocess", fake_run
        )

        with pytest.raises(InvalidMediaFormatError) as excinfo:
            validation_module.inspect_media(path)

        error = excinfo.value
        assert_no_secrets(str(error))
        doc = getattr(error.__cause__, "doc", "")
        assert_no_secrets(doc)
        assert '"token": "***"' in doc
        assert "example.com" in doc
        assert "true" in doc

    def test_merge_ffmpeg_failure_redacts_diagnostics_and_cleans(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        video = _media_file(tmp_path, "video.mp4")
        audio = _media_file(tmp_path, "audio.m4a")
        output_dir = tmp_path / "out"
        monkeypatch.setattr(
            ffmpeg_module,
            "find_ffmpeg",
            lambda executable=None: Path("/fake/ffmpeg"),
        )

        def fake_run(command: list[str], **kwargs: Any) -> Any:
            return subprocess.CompletedProcess(
                command,
                1,
                stdout="",
                stderr=f"ffmpeg failure at {SECRET_URL}",
            )

        monkeypatch.setattr(
            ffmpeg_module, "run_bounded_subprocess", fake_run
        )

        with pytest.raises(FFmpegExecutionError) as excinfo:
            ffmpeg_module.merge_video_audio(
                video,
                audio,
                output_dir=output_dir,
                container="mp4",
            )

        error = excinfo.value
        assert_no_secrets(str(error))
        assert_no_secrets(error.stderr or "")
        assert_no_secrets(" ".join(error.command or ()))
        assert_no_secrets("".join(traceback.format_exception(error)))
        assert "example.com" in str(error)
        assert "token=***" in (error.stderr or "")
        assert not output_dir.exists() or list(output_dir.iterdir()) == []

    def test_real_subprocess_stderr_is_redacted_and_stdout_kept(self) -> None:
        code = (
            "import sys\n"
            "sys.stdout.write('stdout-ok')\n"
            "sys.stderr.write("
            + repr(f"failure at {SECRET_URL}")
            + ")\n"
            "sys.exit(1)\n"
        )
        completed = _subprocess.run_bounded_subprocess(
            [sys.executable, "-c", code],
            timeout=5.0,
        )

        assert completed.returncode == 1
        assert completed.stdout == "stdout-ok"
        assert completed.stderr is not None
        assert_no_secrets(completed.stderr)
        assert_no_secrets(repr(completed.args))
        assert "example.com" in completed.stderr
        assert "token=***" in completed.stderr

    def test_bounded_stderr_redacts_url_split_across_retention_boundary(
        self,
    ) -> None:
        url = (
            f"https://{USER_SECRET}:{PASS_SECRET}@example.com/play"
            f"?token={TOKEN_SECRET}"
        )
        prefix_len = _subprocess.DEFAULT_DIAGNOSTIC_LIMIT // 2 - 8
        total_len = _subprocess.DEFAULT_DIAGNOSTIC_LIMIT + 1
        suffix_len = total_len - prefix_len - len(url)
        code = (
            "import sys\n"
            f"sys.stderr.write('x' * {prefix_len} + {url!r} "
            f"+ 'y' * {suffix_len})\n"
        )
        completed = _subprocess.run_bounded_subprocess(
            [sys.executable, "-c", code],
            timeout=5.0,
        )

        assert completed.returncode == 0
        assert completed.stderr is not None
        assert "truncated" in completed.stderr
        assert_no_secrets(completed.stderr)
        assert "example.com" in completed.stderr
        assert "token=***" in completed.stderr


class TestProxyRedirectCredentialRedaction:
    def test_redirect_credentials_error_is_redacted(self) -> None:
        handler = _network._RestrictedRedirectHandler({})
        req = _network.urllib.request.Request(
            "https://example.com/start"
        )
        redirect = (
            f"http://{USER_SECRET}:{REDIRECT_PASS}@127.0.0.1/private"
            f"?token={TOKEN_SECRET}#access_token={FRAG_SECRET}"
        )

        with pytest.raises(_network.RestrictedNetworkError) as excinfo:
            handler.redirect_request(
                req, None, 302, "Found", {}, redirect
            )

        message = str(excinfo.value)
        assert_no_secrets(message)
        assert "127.0.0.1" in message
        assert "Invalid or restricted media URL" in message

    def test_explicit_proxy_network_error_redacts_proxy_credentials(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from yt_dlp.networking.exceptions import TransportError

        proxy = (
            f"http://{USER_SECRET}:{PROXY_SECRET}@proxy.example:8080"
        )
        _install_fake_ytdlp(
            monkeypatch,
            extraction_module,
            error=TransportError(f"connection failed via {proxy}"),
        )

        with pytest.raises(NetworkError) as excinfo:
            extraction_module.extract_media(
                "https://example.com/watch?v=abc123",
                proxy=proxy,
            )

        message = str(excinfo.value)
        assert_no_secrets(message)
        assert "proxy.example" in message
        assert "***" in message

    def test_same_secret_in_multiple_formats_is_removed(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        url = (
            f"https://example.com/v?token={TOKEN_SECRET}"
            f"&password={TOKEN_SECRET}#access_token={TOKEN_SECRET}"
        )
        message = (
            f"failure {url} and standalone token={TOKEN_SECRET} "
            f"password=\"{TOKEN_SECRET}\""
        )
        _install_fake_ytdlp(
            monkeypatch,
            extraction_module,
            error=RuntimeError(message),
        )

        with pytest.raises(Exception) as excinfo:
            extraction_module.extract_media("https://example.com/ok")

        text = str(excinfo.value)
        assert TOKEN_SECRET not in text
        assert "token=***" in text
        assert "password=***" in text

    def test_encoded_parameter_names_and_values_are_redacted(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        encoded_value = urllib.parse.quote("s3/encoded secret", safe="")
        url = (
            f"https://example.com/v?%61ccess%5Ftoken={TOKEN_SECRET}"
            f"&api%5Fkey={encoded_value}"
        )
        _install_fake_ytdlp(
            monkeypatch,
            extraction_module,
            error=RuntimeError(f"failed {url}"),
        )

        with pytest.raises(Exception) as excinfo:
            extraction_module.extract_media("https://example.com/ok")

        text = str(excinfo.value)
        assert TOKEN_SECRET not in text
        assert encoded_value not in text
        assert "%61ccess%5Ftoken=***" in text
        assert "api%5Fkey=***" in text
