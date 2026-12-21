"""Tests for yt-dlp metadata extraction and domain error classification."""

from __future__ import annotations

import math
import socket
import ssl
from datetime import date, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from yt_dlp.networking.exceptions import HTTPError, RequestError, TransportError
from yt_dlp.utils import (
    DownloadError,
    ExtractorError,
    GeoRestrictedError,
    UnsupportedError,
    UserNotLive,
)

from mediaforge_cli import extraction as extraction_module
from mediaforge_cli.errors import (
    AuthenticationRequiredError,
    ExtractionError,
    InvalidFormatError,
    InvalidURLError,
    MediaForgeError,
    MediaUnavailableError,
    NetworkError,
    UnsupportedURLError,
)
from mediaforge_cli.extraction import (
    DEFAULT_SOCKET_TIMEOUT,
    ExtractionResult,
    MediaMetadata,
    extract_media,
)
from mediaforge_cli.formats import MediaFormat, select_format, select_formats_by_id

VALID_URL = "https://example.com/watch?v=abc123"


def sample_raw_formats() -> list[dict[str, Any]]:
    return [
        {
            "format_id": "137",
            "ext": "mp4",
            "width": 1920,
            "height": 1080,
            "fps": 30,
            "vcodec": "avc1",
            "acodec": "none",
            "filesize": 1000,
            "protocol": "https",
        },
        {
            "format_id": "18",
            "ext": "mp4",
            "width": 1280,
            "height": 720,
            "vcodec": "avc1",
            "acodec": "mp4a",
        },
        {
            "format_id": "140",
            "ext": "m4a",
            "vcodec": "none",
            "acodec": "mp4a",
            "abr": 128,
        },
    ]


def sample_info(**overrides: Any) -> dict[str, Any]:
    info: dict[str, Any] = {
        "webpage_url": "https://example.com/watch?v=abc123",
        "id": "abc123",
        "title": "Example Video",
        "description": "An example description",
        "uploader": "Example Uploader",
        "extractor": "generic",
        "duration": 123.5,
        "width": 1920,
        "height": 1080,
        "fps": 30,
        "view_count": 1234,
        "upload_date": "20260115",
        "formats": sample_raw_formats(),
    }
    info.update(overrides)
    return info


@pytest.fixture
def fake_ytdlp(monkeypatch: pytest.MonkeyPatch):
    class FakeYoutubeDL:
        instances: list[FakeYoutubeDL] = []
        result: Any = None
        error: BaseException | None = None

        def __init__(self, options: dict[str, Any]) -> None:
            self.options = options
            self.calls: list[tuple[str, bool]] = []
            self.entered = False
            self.exited = False
            type(self).instances.append(self)

        def __enter__(self) -> FakeYoutubeDL:
            self.entered = True
            return self

        def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
            self.exited = True
            return False

        def extract_info(self, url: str, download: bool = True) -> Any:
            self.calls.append((url, download))
            if type(self).error is not None:
                raise type(self).error
            return type(self).result

    monkeypatch.setattr(extraction_module, "YoutubeDL", FakeYoutubeDL)

    def configure(*, result: Any = None, error: BaseException | None = None) -> type[FakeYoutubeDL]:
        FakeYoutubeDL.instances = []
        FakeYoutubeDL.result = result
        FakeYoutubeDL.error = error
        return FakeYoutubeDL

    return configure


def make_http_error(status: int, reason: str = "Error") -> HTTPError:
    response = SimpleNamespace(status=status, reason=reason)
    return HTTPError(response)


class TestSuccessfulExtraction:
    def test_extracts_metadata_and_formats_without_download(self, fake_ytdlp: Any) -> None:
        fake = fake_ytdlp(result=sample_info())

        result = extract_media(VALID_URL)

        assert isinstance(result, ExtractionResult)
        assert result.has_formats is True
        assert result.metadata == MediaMetadata(
            source_url=VALID_URL,
            webpage_url="https://example.com/watch?v=abc123",
            id="abc123",
            title="Example Video",
            description="An example description",
            uploader="Example Uploader",
            extractor="generic",
            duration=123.5,
            width=1920,
            height=1080,
            fps=30.0,
            view_count=1234,
            upload_date=date(2026, 1, 15),
        )
        assert [fmt.format_id for fmt in result.formats] == [
            "137",
            "18",
            "140",
        ]
        assert all(isinstance(fmt, MediaFormat) for fmt in result.formats)
        assert result.formats[0].height == 1080
        assert result.formats[0].filesize == 1000
        assert result.formats[1].has_video is True
        assert result.formats[1].has_audio is True
        assert result.formats[2].has_audio is True

        assert len(fake.instances) == 1
        ydl = fake.instances[0]
        assert ydl.entered is True
        assert ydl.exited is True
        assert ydl.calls == [(VALID_URL, False)]

    def test_uses_safe_ydl_options_and_silent_logger(self, fake_ytdlp: Any) -> None:
        fake = fake_ytdlp(result=sample_info())

        extract_media(VALID_URL)

        options = fake.instances[0].options
        assert options["quiet"] is True
        assert options["no_warnings"] is True
        assert options["noprogress"] is True
        assert options["noplaylist"] is True
        assert options["skip_download"] is True
        assert options["color"] == "no_color"
        assert options["socket_timeout"] == DEFAULT_SOCKET_TIMEOUT
        logger = options["logger"]
        for method_name in ("debug", "info", "warning", "error"):
            assert getattr(logger, method_name)("ignored") is None

    @pytest.mark.parametrize(
        ("timeout", "expected"),
        [
            (None, None),
            (5, 5.0),
            (2.5, 2.5),
            (DEFAULT_SOCKET_TIMEOUT, 30.0),
        ],
    )
    def test_configures_socket_timeout(
        self,
        fake_ytdlp: Any,
        timeout: float | None,
        expected: float | None,
    ) -> None:
        fake = fake_ytdlp(result=sample_info())

        extract_media(VALID_URL, socket_timeout=timeout)

        options = fake.instances[0].options
        if expected is None:
            assert "socket_timeout" not in options
        else:
            assert options["socket_timeout"] == expected

    def test_strips_surrounding_url_whitespace(self, fake_ytdlp: Any) -> None:
        fake = fake_ytdlp(result=sample_info())

        result = extract_media(f"  {VALID_URL}\n")

        assert result.metadata.source_url == VALID_URL
        assert fake.instances[0].calls == [(VALID_URL, False)]

    @pytest.mark.parametrize(
        "url",
        [
            "HTTPS://Example.com/Video",
            "http://example.com/video",
            "https://example.com:8443/watch?v=1&list=2#fragment",
            "https://user:pass@example.com/video",
        ],
    )
    def test_accepts_valid_http_urls(self, fake_ytdlp: Any, url: str) -> None:
        fake = fake_ytdlp(result=sample_info())

        extract_media(url)

        assert fake.instances[0].calls == [(url, False)]

    def test_extracted_formats_integrate_with_selection(self, fake_ytdlp: Any) -> None:
        fake_ytdlp(result=sample_info())

        result = extract_media(VALID_URL)

        assert select_format(result.formats, "1080p").format_spec == "137+140"
        assert select_format(result.formats, "720p").format_spec == "18"
        assert select_formats_by_id(result.formats, "137+140").format_spec == ("137+140")

    def test_accepts_entries_none_as_single_item(self, fake_ytdlp: Any) -> None:
        fake_ytdlp(result=sample_info(entries=None))

        result = extract_media(VALID_URL)

        assert result.has_formats is True


class TestMetadataNormalization:
    def test_missing_optional_fields_become_none(self, fake_ytdlp: Any) -> None:
        fake_ytdlp(result={"formats": [{"format_id": "18"}]})

        result = extract_media(VALID_URL)

        assert result.metadata == MediaMetadata(source_url=VALID_URL)
        assert result.has_formats is True

    def test_blank_and_invalid_text_fields_become_none(self, fake_ytdlp: Any) -> None:
        fake_ytdlp(
            result={
                "webpage_url": "   ",
                "id": 123,
                "title": "  Trimmed title  ",
                "description": {},
                "uploader": "   ",
                "extractor": None,
                "formats": [{"format_id": "18"}],
            }
        )

        metadata = extract_media(VALID_URL).metadata

        assert metadata.webpage_url is None
        assert metadata.id is None
        assert metadata.title == "Trimmed title"
        assert metadata.description is None
        assert metadata.uploader is None
        assert metadata.extractor is None

    def test_falls_back_to_channel_and_extractor_key(self, fake_ytdlp: Any) -> None:
        fake_ytdlp(
            result={
                "uploader": "  ",
                "channel": "Fallback Channel",
                "extractor_key": "Generic",
                "formats": [{"format_id": "18"}],
            }
        )

        metadata = extract_media(VALID_URL).metadata

        assert metadata.uploader == "Fallback Channel"
        assert metadata.extractor == "Generic"

    @pytest.mark.parametrize(
        "duration",
        [0, -5, "not-a-number", math.inf, math.nan, True, None, {}],
    )
    def test_invalid_duration_becomes_none(self, fake_ytdlp: Any, duration: Any) -> None:
        fake_ytdlp(
            result={
                "duration": duration,
                "formats": [{"format_id": "18"}],
            }
        )

        assert extract_media(VALID_URL).metadata.duration is None

    def test_numeric_duration_is_normalized(self, fake_ytdlp: Any) -> None:
        fake_ytdlp(
            result={
                "duration": " 95.25 ",
                "formats": [{"format_id": "18"}],
            }
        )

        assert extract_media(VALID_URL).metadata.duration == 95.25

    @pytest.mark.parametrize(
        "value",
        [0, -1, "bad", math.inf, math.nan, True, None, []],
    )
    @pytest.mark.parametrize("field", ["width", "height"])
    def test_invalid_dimensions_become_none(self, fake_ytdlp: Any, field: str, value: Any) -> None:
        fake_ytdlp(
            result={
                field: value,
                "formats": [{"format_id": "18"}],
            }
        )

        metadata = extract_media(VALID_URL).metadata
        assert getattr(metadata, field) is None

    def test_dimensions_are_positive_ints(self, fake_ytdlp: Any) -> None:
        fake_ytdlp(
            result={
                "width": 1920,
                "height": 1080.0,
                "formats": [{"format_id": "18"}],
            }
        )

        metadata = extract_media(VALID_URL).metadata
        assert metadata.width == 1920
        assert metadata.height == 1080
        assert isinstance(metadata.width, int)
        assert isinstance(metadata.height, int)

    @pytest.mark.parametrize(
        "fps",
        [0, -24, "bad", math.inf, math.nan, True, None],
    )
    def test_invalid_fps_becomes_none(self, fake_ytdlp: Any, fps: Any) -> None:
        fake_ytdlp(
            result={
                "fps": fps,
                "formats": [{"format_id": "18"}],
            }
        )

        assert extract_media(VALID_URL).metadata.fps is None

    @pytest.mark.parametrize(
        ("view_count", "expected"),
        [
            (0, 0),
            (42, 42),
            ("123", 123),
            (-1, None),
            ("bad", None),
            (math.nan, None),
            (math.inf, None),
            (True, None),
            (None, None),
        ],
    )
    def test_view_count_normalization(
        self,
        fake_ytdlp: Any,
        view_count: Any,
        expected: int | None,
    ) -> None:
        fake_ytdlp(
            result={
                "view_count": view_count,
                "formats": [{"format_id": "18"}],
            }
        )

        assert extract_media(VALID_URL).metadata.view_count == expected

    @pytest.mark.parametrize(
        ("raw_date", "expected"),
        [
            ("20260115", date(2026, 1, 15)),
            (" 20240229 ", date(2024, 2, 29)),
            ("20230229", None),
            ("20261301", None),
            ("2026011", None),
            ("202601150", None),
            ("abcdefgh", None),
            ("", None),
            (20260115, None),
            (None, None),
            (date(2025, 6, 1), date(2025, 6, 1)),
            (datetime(2025, 6, 1, 12, 30), date(2025, 6, 1)),
        ],
    )
    def test_upload_date_parsing(
        self,
        fake_ytdlp: Any,
        raw_date: Any,
        expected: date | None,
    ) -> None:
        fake_ytdlp(
            result={
                "upload_date": raw_date,
                "formats": [{"format_id": "18"}],
            }
        )

        assert extract_media(VALID_URL).metadata.upload_date == expected


class TestURLValidation:
    @pytest.mark.parametrize(
        "url",
        [
            None,
            123,
            b"https://example.com/video",
            ["https://example.com/video"],
            "",
            "   ",
            "https://example.com/a b",
            "https://example.com/a\tb",
            "https://example.com/a\nb",
            "https://example.com/\x00",
            "example.com/video",
            "ftp://example.com/video",
            "file:///tmp/video.mp4",
            "https://",
            "https:///path",
            "https://example.com:notaport/video",
            "https://example.com:99999/video",
            "http://[::1/video",
        ],
    )
    def test_rejects_invalid_urls_before_calling_ytdlp(self, fake_ytdlp: Any, url: Any) -> None:
        fake = fake_ytdlp(result=sample_info())

        with pytest.raises(InvalidURLError):
            extract_media(url)

        assert fake.instances == []


class TestSocketTimeoutValidation:
    @pytest.mark.parametrize("timeout", ["5", True, False, object(), []])
    def test_rejects_wrong_timeout_type(self, fake_ytdlp: Any, timeout: Any) -> None:
        fake = fake_ytdlp(result=sample_info())

        with pytest.raises(TypeError):
            extract_media(VALID_URL, socket_timeout=timeout)

        assert fake.instances == []

    @pytest.mark.parametrize(
        "timeout",
        [0, -1, -0.5, math.nan, math.inf, -math.inf, 10**400],
    )
    def test_rejects_invalid_timeout_value(self, fake_ytdlp: Any, timeout: Any) -> None:
        fake = fake_ytdlp(result=sample_info())

        with pytest.raises(ValueError):
            extract_media(VALID_URL, socket_timeout=timeout)

        assert fake.instances == []


class TestResultValidation:
    def test_rejects_none_info(self, fake_ytdlp: Any) -> None:
        fake_ytdlp(result=None)

        with pytest.raises(ExtractionError, match="no information"):
            extract_media(VALID_URL)

    @pytest.mark.parametrize("info", [[], "text", 42])
    def test_rejects_non_mapping_info(self, fake_ytdlp: Any, info: Any) -> None:
        fake_ytdlp(result=info)

        with pytest.raises(ExtractionError, match="unexpected result type"):
            extract_media(VALID_URL)

    @pytest.mark.parametrize("result_type", ["playlist", "multi_video", "compat_list"])
    def test_rejects_collection_result_types(self, fake_ytdlp: Any, result_type: str) -> None:
        fake_ytdlp(result=sample_info(_type=result_type))

        with pytest.raises(UnsupportedURLError, match="Playlist"):
            extract_media(VALID_URL)

    @pytest.mark.parametrize("entries", [[], [{"id": "1"}], ()])
    def test_rejects_results_with_entries(self, fake_ytdlp: Any, entries: Any) -> None:
        fake_ytdlp(result=sample_info(entries=entries))

        with pytest.raises(UnsupportedURLError):
            extract_media(VALID_URL)

    @pytest.mark.parametrize(
        "formats",
        [None, "not-a-list", [], (), {}, {"format_id": "18"}],
    )
    def test_rejects_missing_or_empty_formats(self, fake_ytdlp: Any, formats: Any) -> None:
        fake_ytdlp(result=sample_info(formats=formats))

        with pytest.raises(ExtractionError, match="no available formats"):
            extract_media(VALID_URL)

    @pytest.mark.parametrize(
        "formats",
        [
            [{"format_id": ""}],
            [{"height": 720}],
            ["not-a-mapping"],
            [{"format_id": "18"}, None],
        ],
    )
    def test_wraps_invalid_format_data(self, fake_ytdlp: Any, formats: list[Any]) -> None:
        fake_ytdlp(result=sample_info(formats=formats))

        with pytest.raises(ExtractionError, match="invalid format data") as exc:
            extract_media(VALID_URL)

        assert isinstance(exc.value.__cause__, InvalidFormatError)

    def test_accepts_tuple_of_formats(self, fake_ytdlp: Any) -> None:
        fake_ytdlp(result=sample_info(formats=({"format_id": "18", "height": 720},)))

        result = extract_media(VALID_URL)

        assert isinstance(result.formats, tuple)
        assert result.formats[0].format_id == "18"


class TestTypedYtdlpErrors:
    @pytest.mark.parametrize(
        ("error", "expected"),
        [
            (
                UnsupportedError("https://example.com/unsupported"),
                UnsupportedURLError,
            ),
            (GeoRestrictedError("blocked in region"), MediaUnavailableError),
            (UserNotLive("not currently live"), MediaUnavailableError),
            (make_http_error(401, "Unauthorized"), AuthenticationRequiredError),
            (make_http_error(403, "Forbidden"), AuthenticationRequiredError),
            (
                make_http_error(407, "Proxy Authentication Required"),
                AuthenticationRequiredError,
            ),
            (make_http_error(404, "Not Found"), MediaUnavailableError),
            (make_http_error(410, "Gone"), MediaUnavailableError),
            (make_http_error(429, "Too Many Requests"), NetworkError),
            (make_http_error(500, "Server Error"), NetworkError),
            (make_http_error(503, "Service Unavailable"), NetworkError),
            (make_http_error(302, "Redirect"), NetworkError),
            (TransportError("connection reset"), NetworkError),
            (RequestError("request failed"), NetworkError),
            (TimeoutError("timed out"), NetworkError),
            (ConnectionError("connection refused"), NetworkError),
            (socket.gaierror("name resolution failed"), NetworkError),
            (ssl.SSLError("certificate verify failed"), NetworkError),
        ],
    )
    def test_classifies_typed_ytdlp_errors(
        self,
        fake_ytdlp: Any,
        error: BaseException,
        expected: type[ExtractionError],
    ) -> None:
        fake = fake_ytdlp(error=error)

        with pytest.raises(expected) as exc:
            extract_media(VALID_URL)

        assert exc.value.__cause__ is error
        assert fake.instances[0].exited is True

    def test_geo_restriction_message_is_used(self, fake_ytdlp: Any) -> None:
        fake_ytdlp(error=GeoRestrictedError("not available in your country"))

        with pytest.raises(MediaUnavailableError, match="not available in your country"):
            extract_media(VALID_URL)

    def test_unsupported_error_message_is_used(self, fake_ytdlp: Any) -> None:
        fake_ytdlp(error=UnsupportedError("https://example.com/unsupported"))

        with pytest.raises(UnsupportedURLError, match="Unsupported URL"):
            extract_media(VALID_URL)


class TestMessageBasedClassification:
    @pytest.mark.parametrize(
        ("message", "expected"),
        [
            (
                "ERROR: 'https://example.com/x' is not a valid URL",
                InvalidURLError,
            ),
            (
                "ERROR: Unsupported URL: https://example.com/x",
                UnsupportedURLError,
            ),
            ("ERROR: no suitable extractor found", UnsupportedURLError),
            (
                "ERROR: Sign in to confirm you're not a bot",
                AuthenticationRequiredError,
            ),
            ("ERROR: This video is private", AuthenticationRequiredError),
            (
                "ERROR: HTTP Error 403: Forbidden",
                AuthenticationRequiredError,
            ),
            (
                "ERROR: DRM protected content",
                AuthenticationRequiredError,
            ),
            ("ERROR: Video unavailable", MediaUnavailableError),
            (
                "ERROR: This video has been removed by the uploader",
                MediaUnavailableError,
            ),
            (
                "ERROR: The uploader has not made this video available in your country",
                MediaUnavailableError,
            ),
            (
                "ERROR: This media is not currently live",
                MediaUnavailableError,
            ),
            (
                "ERROR: HTTP Error 404: Not Found",
                MediaUnavailableError,
            ),
            (
                "ERROR: [PornHub] 68d49a91dbd31: Redirection detected; "
                "the video may be deleted or require login",
                MediaUnavailableError,
            ),
            (
                "ERROR: Unable to download webpage: connection reset by peer",
                NetworkError,
            ),
            ("ERROR: The read operation timed out", NetworkError),
            (
                "ERROR: HTTP Error 503: Service Unavailable",
                NetworkError,
            ),
            ("ERROR: Too Many Requests", NetworkError),
            ("ERROR: transfer throttled by server", NetworkError),
        ],
    )
    def test_classifies_download_error_messages(
        self,
        fake_ytdlp: Any,
        message: str,
        expected: type[ExtractionError],
    ) -> None:
        error = ExtractorError(message)
        fake_ytdlp(error=error)

        with pytest.raises(expected) as exc:
            extract_media(VALID_URL)

        assert exc.value.__cause__ is error

    def test_strips_ansi_sequences_before_classification(self, fake_ytdlp: Any) -> None:
        fake_ytdlp(error=DownloadError("ERROR: \x1b[0;31mVideo unavailable\x1b[0m"))

        with pytest.raises(MediaUnavailableError, match="Video unavailable"):
            extract_media(VALID_URL)

    def test_ignores_url_content_when_matching_messages(self, fake_ytdlp: Any) -> None:
        fake_ytdlp(
            error=DownloadError("ERROR: Failed processing https://example.com/private-video")
        )

        with pytest.raises(ExtractionError) as exc:
            extract_media(VALID_URL)

        assert type(exc.value) is ExtractionError
        assert str(exc.value) == (
            "Media extraction failed: Failed processing https://example.com/private-video"
        )

    @pytest.mark.parametrize(
        "message",
        [
            "ERROR: An unexpected parser failure",
            "ERROR: Something completely unknown happened",
        ],
    )
    def test_unknown_messages_fall_back_to_extraction_error(
        self, fake_ytdlp: Any, message: str
    ) -> None:
        fake_ytdlp(error=DownloadError(message))

        with pytest.raises(ExtractionError) as exc:
            extract_media(VALID_URL)

        assert type(exc.value) is ExtractionError
        assert str(exc.value).startswith("Media extraction failed:")

    def test_unexpected_exception_preserves_cause(self, fake_ytdlp: Any) -> None:
        error = RuntimeError("boom")
        fake_ytdlp(error=error)

        with pytest.raises(ExtractionError, match="boom") as exc:
            extract_media(VALID_URL)

        assert exc.value.__cause__ is error


class TestRedirectedSourceDiagnosis:
    """A redirect away from the requested media must not read as an auth failure.

    Extractors that treat a redirect as fatal report "the video may be deleted or
    require login", which is accurate but ambiguous. MediaForge classifies that
    condition as unavailable media and appends the mechanism, so a removed video
    is not mistaken for a tool defect or for a credentials problem.
    """

    REDIRECT_MESSAGE = (
        "[PornHub] 68d49a91dbd31: Redirection detected; the video may be deleted or require login"
    )

    def test_redirected_source_is_media_unavailable(self, fake_ytdlp: Any) -> None:
        error = ExtractorError(self.REDIRECT_MESSAGE, expected=True)
        fake_ytdlp(error=error)

        with pytest.raises(MediaUnavailableError) as exc:
            extract_media(VALID_URL)

        assert not isinstance(exc.value, AuthenticationRequiredError)
        assert exc.value.__cause__ is error

    def test_redirected_source_preserves_extractor_wording(self, fake_ytdlp: Any) -> None:
        fake_ytdlp(error=DownloadError(f"ERROR: {self.REDIRECT_MESSAGE}"))

        with pytest.raises(MediaUnavailableError) as exc:
            extract_media(VALID_URL)

        message = str(exc.value)
        assert self.REDIRECT_MESSAGE in message
        assert "removed, made private, or is only available to signed-in viewers" in message

    def test_redirected_source_message_explains_the_mechanism(self, fake_ytdlp: Any) -> None:
        fake_ytdlp(error=DownloadError(f"ERROR: {self.REDIRECT_MESSAGE}"))

        with pytest.raises(MediaUnavailableError, match="redirected the request") as exc:
            extract_media(VALID_URL)

        assert str(exc.value).startswith(self.REDIRECT_MESSAGE)

    def test_redirect_message_without_extractor_text_still_explains(self, fake_ytdlp: Any) -> None:
        fake_ytdlp(error=DownloadError("ERROR: Redirection detected"))

        with pytest.raises(MediaUnavailableError, match="redirected the request"):
            extract_media(VALID_URL)

    def test_login_required_messages_still_classify_as_authentication(
        self, fake_ytdlp: Any
    ) -> None:
        fake_ytdlp(error=ExtractorError("This video is private, please log in"))

        with pytest.raises(AuthenticationRequiredError):
            extract_media(VALID_URL)


class TestExceptionChainsAndPropagation:
    def test_classifies_unsupported_error_in_exc_info_chain(self, fake_ytdlp: Any) -> None:
        inner = UnsupportedError("https://example.com/unsupported")
        outer = DownloadError(
            "ERROR: an error occurred",
            exc_info=(UnsupportedError, inner, None),
        )
        fake_ytdlp(error=outer)

        with pytest.raises(UnsupportedURLError, match="Unsupported URL") as exc:
            extract_media(VALID_URL)

        assert exc.value.__cause__ is outer

    def test_classifies_network_error_in_cause_chain(self, fake_ytdlp: Any) -> None:
        inner = TimeoutError("socket timed out")
        outer = DownloadError("ERROR: wrapper failure")
        outer.__cause__ = inner
        fake_ytdlp(error=outer)

        with pytest.raises(NetworkError, match="socket timed out") as exc:
            extract_media(VALID_URL)

        assert exc.value.__cause__ is outer

    def test_classifies_context_chain(self, fake_ytdlp: Any) -> None:
        inner = GeoRestrictedError("geo blocked")
        outer = DownloadError("ERROR: wrapper failure")
        outer.__context__ = inner
        fake_ytdlp(error=outer)

        with pytest.raises(MediaUnavailableError, match="geo blocked"):
            extract_media(VALID_URL)

    def test_exception_cycle_does_not_loop(self, fake_ytdlp: Any) -> None:
        first = DownloadError("ERROR: first")
        second = DownloadError("ERROR: second")
        first.__cause__ = second
        second.__cause__ = first
        first.__context__ = second
        second.__context__ = first
        fake_ytdlp(error=first)

        with pytest.raises(ExtractionError, match="first"):
            extract_media(VALID_URL)

    def test_propagates_domain_errors_without_wrapping(self, fake_ytdlp: Any) -> None:
        error = MediaForgeError("already classified")
        fake_ytdlp(error=error)

        with pytest.raises(MediaForgeError) as exc:
            extract_media(VALID_URL)

        assert exc.value is error

    def test_does_not_catch_keyboard_interrupt(self, fake_ytdlp: Any) -> None:
        fake_ytdlp(error=KeyboardInterrupt())

        with pytest.raises(KeyboardInterrupt):
            extract_media(VALID_URL)

    def test_context_manager_exits_when_extraction_raises(self, fake_ytdlp: Any) -> None:
        fake = fake_ytdlp(error=DownloadError("ERROR: Video unavailable"))

        with pytest.raises(MediaUnavailableError):
            extract_media(VALID_URL)

        ydl = fake.instances[0]
        assert ydl.entered is True
        assert ydl.exited is True


def test_default_socket_timeout_value() -> None:
    assert DEFAULT_SOCKET_TIMEOUT == 30.0
