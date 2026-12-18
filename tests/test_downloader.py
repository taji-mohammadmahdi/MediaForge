"""Tests for the MediaForge yt-dlp download engine."""

from __future__ import annotations

import errno
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from yt_dlp.networking.exceptions import HTTPError, RequestError, TransportError
from yt_dlp.utils import (
    ContentTooShortError,
    DownloadCancelled,
    DownloadError as YtDlpDownloadError,
    UnsupportedError,
)

from mediaforge import downloader as downloader_module
from mediaforge import extraction as extraction_module
from mediaforge.downloader import (
    DownloadedFile,
    DownloadResult,
    download_media,
)
from mediaforge.errors import (
    AuthenticationRequiredError,
    DiskSpaceError,
    DownloadError,
    FilenameError,
    FormatUnavailableError,
    InterruptedDownloadError,
    InvalidURLError,
    MediaForgeError,
    MediaUnavailableError,
    NetworkError,
    PermissionDeniedError,
    UnsupportedURLError,
)
from mediaforge.extraction import (
    ExtractionResult,
    MediaMetadata,
    extract_media,
)
from mediaforge.filenames import MAX_FILENAME_BYTES, build_filename
from mediaforge.formats import (
    FormatSelection,
    MediaFormat,
    select_format,
    select_formats_by_id,
)

VALID_URL = "https://example.com/watch?v=abc123"


def sample_formats() -> tuple[MediaFormat, ...]:
    return (
        MediaFormat(
            format_id="137",
            ext="mp4",
            width=1920,
            height=1080,
            fps=30,
            vcodec="avc1",
            acodec="none",
            protocol="https",
        ),
        MediaFormat(
            format_id="18",
            ext="mp4",
            width=1280,
            height=720,
            vcodec="avc1",
            acodec="mp4a",
        ),
        MediaFormat(
            format_id="140",
            ext="m4a",
            vcodec="none",
            acodec="mp4a",
            abr=128,
        ),
    )


def make_extraction(
    *,
    formats: tuple[MediaFormat, ...] | None = None,
    title: str | None = "Example Video",
    identifier: str | None = "abc123",
    source_url: str = VALID_URL,
) -> ExtractionResult:
    return ExtractionResult(
        metadata=MediaMetadata(
            source_url=source_url,
            title=title,
            id=identifier,
            uploader="Example Uploader",
            duration=123.5,
        ),
        formats=formats if formats is not None else sample_formats(),
    )


def _path_from_template(template: str, extension: str) -> Path:
    if template.endswith("%(ext)s"):
        prefix = template[: -len("%(ext)s")].replace("%%", "%")
        return Path(f"{prefix}{extension}")
    return Path(template.replace("%%", "%"))


def success_info(fake_ydl: Any, path: Path) -> dict[str, Any]:
    selected_id = fake_ydl.options["format"]
    return {
        "id": "abc123",
        "format_id": selected_id,
        "filepath": str(path),
        "requested_downloads": [
            {
                "format_id": selected_id,
                "filepath": str(path),
            }
        ],
    }


def default_output_path(fake_ydl: Any) -> Path:
    return _path_from_template(
        fake_ydl.options["outtmpl"]["default"],
        type(fake_ydl).extension,
    )


def make_http_error(status: int, reason: str = "Error") -> HTTPError:
    response = SimpleNamespace(status=status, reason=reason)
    return HTTPError(response)


@pytest.fixture
def fake_ytdlp(monkeypatch: pytest.MonkeyPatch):
    class FakeYoutubeDL:
        instances: list[FakeYoutubeDL] = []
        handler: Any = None
        extension = "mp4"
        content = b"downloaded media bytes"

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

        def default_extract(self, url: str, download: bool) -> dict[str, Any]:
            path = default_output_path(self)
            path.write_bytes(type(self).content)
            return success_info(self, path)

        def extract_info(self, url: str, download: bool = True) -> Any:
            self.calls.append((url, download))
            return type(self).handler(self, url, download)

    monkeypatch.setattr(downloader_module, "YoutubeDL", FakeYoutubeDL)
    monkeypatch.setattr(
        downloader_module,
        "find_ffprobe",
        lambda executable=None: Path("/fake/tools/ffprobe"),
    )
    monkeypatch.setattr(
        downloader_module,
        "validate_media",
        lambda *args, **kwargs: None,
    )

    def configure(
        *,
        handler: Any = None,
        extension: str = "mp4",
        content: bytes = b"downloaded media bytes",
    ) -> type[FakeYoutubeDL]:
        FakeYoutubeDL.instances = []
        FakeYoutubeDL.extension = extension
        FakeYoutubeDL.content = content
        FakeYoutubeDL.handler = (
            handler if handler is not None else FakeYoutubeDL.default_extract
        )
        return FakeYoutubeDL

    return configure


class TestSuccessfulDownloads:
    def test_downloads_muxed_format_and_returns_verified_result(
        self, fake_ytdlp: Any, tmp_path: Path
    ) -> None:
        fake = fake_ytdlp(content=b"muxed-content")
        extraction = make_extraction()
        selection = select_format(extraction.formats, "720p")

        result = download_media(
            extraction, selection, output_dir=tmp_path
        )

        assert selection.format_spec == "18"
        expected_path = tmp_path.resolve() / "Example Video.mp4"
        assert isinstance(result, DownloadResult)
        assert result.completed is True
        assert result.metadata == extraction.metadata
        assert result.selection == selection
        assert result.output_dir == tmp_path.resolve()
        assert result.needs_merge is False
        assert result.is_audio_only is False
        assert result.paths == (expected_path,)
        assert result.primary_path == expected_path
        assert result.video_path == expected_path
        assert result.audio_path is None
        assert result.total_bytes == len(b"muxed-content")
        assert len(result.files) == 1
        output = result.files[0]
        assert isinstance(output, DownloadedFile)
        assert output.format == selection.video
        assert output.path == expected_path
        assert output.size_bytes == len(b"muxed-content")
        assert output.is_video is True
        assert output.is_audio is True
        assert expected_path.read_bytes() == b"muxed-content"

        assert len(fake.instances) == 1
        ydl = fake.instances[0]
        assert ydl.entered is True
        assert ydl.exited is True
        assert ydl.calls == [(VALID_URL, True)]

    def test_downloads_separate_video_and_audio_streams(
        self, fake_ytdlp: Any, tmp_path: Path
    ) -> None:
        fake = fake_ytdlp()
        extraction = make_extraction()
        selection = select_format(extraction.formats, "1080p")

        result = download_media(extraction, selection, output_dir=tmp_path)

        assert selection.format_spec == "137+140"
        video_path = tmp_path.resolve() / "Example Video.f137.mp4"
        audio_path = tmp_path.resolve() / "Example Video.f140.m4a"
        assert result.needs_merge is True
        assert result.paths == (video_path, audio_path)
        assert result.primary_path == video_path
        assert result.video_path == video_path
        assert result.audio_path == audio_path
        assert [item.format.format_id for item in result.files] == [
            "137",
            "140",
        ]
        assert result.total_bytes == 2 * len(b"downloaded media bytes")
        assert video_path.read_bytes() == b"downloaded media bytes"
        assert audio_path.read_bytes() == b"downloaded media bytes"

        assert len(fake.instances) == 2
        assert [ydl.options["format"] for ydl in fake.instances] == [
            "137",
            "140",
        ]
        assert all(ydl.calls == [(VALID_URL, True)] for ydl in fake.instances)
        assert all(ydl.exited is True for ydl in fake.instances)
        assert fake.instances[0].options["outtmpl"]["default"] != (
            fake.instances[1].options["outtmpl"]["default"]
        )

    def test_downloads_audio_only_format(
        self, fake_ytdlp: Any, tmp_path: Path
    ) -> None:
        fake = fake_ytdlp(content=b"audio-bytes")
        extraction = make_extraction()
        selection = select_formats_by_id(extraction.formats, "140")

        result = download_media(extraction, selection, output_dir=tmp_path)

        expected_path = tmp_path.resolve() / "Example Video.m4a"
        assert result.is_audio_only is True
        assert result.needs_merge is False
        assert result.video_path is None
        assert result.audio_path == expected_path
        assert result.paths == (expected_path,)
        assert result.files[0].size_bytes == len(b"audio-bytes")
        assert expected_path.read_bytes() == b"audio-bytes"
        assert fake.instances[0].options["format"] == "140"
        assert fake.instances[0].calls == [(VALID_URL, True)]

    def test_configures_safe_download_options(
        self, fake_ytdlp: Any, tmp_path: Path
    ) -> None:
        fake = fake_ytdlp()
        extraction = make_extraction()
        selection = select_format(extraction.formats, "720p")
        hook_calls: list[dict[str, Any]] = []

        def hook(data: dict[str, Any]) -> None:
            hook_calls.append(data)

        download_media(
            extraction,
            selection,
            output_dir=tmp_path,
            socket_timeout=12.5,
            progress_hook=hook,
        )

        ydl = fake.instances[0]
        options = ydl.options
        assert options["quiet"] is True
        assert options["no_warnings"] is True
        assert options["noprogress"] is True
        assert options["noplaylist"] is True
        assert options["skip_download"] is False
        assert options["color"] == "no_color"
        assert options["format"] == "18"
        assert options["overwrites"] is True
        assert options["ignoreerrors"] is False
        assert options["nopart"] is False
        assert options["continuedl"] is True
        assert options["fixup"] == "never"
        assert options["writesubtitles"] is False
        assert options["writeautomaticsub"] is False
        assert options["writeinfojson"] is False
        assert options["writethumbnail"] is False
        assert options["writedescription"] is False
        assert options["writelink"] is False
        assert options["socket_timeout"] == 12.5
        assert options["progress_hooks"] == [hook]
        for method_name in ("debug", "info", "warning", "error"):
            assert getattr(options["logger"], method_name)("ignored") is None

    @pytest.mark.parametrize(
        ("timeout", "expected"),
        [
            (None, None),
            (5, 5.0),
            (0.25, 0.25),
        ],
    )
    def test_configures_socket_timeout(
        self,
        fake_ytdlp: Any,
        tmp_path: Path,
        timeout: float | None,
        expected: float | None,
    ) -> None:
        fake = fake_ytdlp()
        extraction = make_extraction()
        selection = select_format(extraction.formats, "720p")

        download_media(
            extraction,
            selection,
            output_dir=tmp_path,
            socket_timeout=timeout,
        )

        options = fake.instances[0].options
        if expected is None:
            assert "socket_timeout" not in options
        else:
            assert options["socket_timeout"] == expected

    def test_omits_progress_hooks_when_not_supplied(
        self, fake_ytdlp: Any, tmp_path: Path
    ) -> None:
        fake = fake_ytdlp()
        extraction = make_extraction()
        selection = select_format(extraction.formats, "720p")

        download_media(extraction, selection, output_dir=tmp_path)

        assert "progress_hooks" not in fake.instances[0].options

    def test_integrates_with_actual_extraction_and_selection(
        self,
        fake_ytdlp: Any,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        raw_info = {
            "title": "Integrated Video",
            "id": "int1",
            "formats": [
                {
                    "format_id": "137",
                    "ext": "mp4",
                    "width": 1920,
                    "height": 1080,
                    "vcodec": "avc1",
                    "acodec": "none",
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
            ],
        }

        class FakeExtractionYDL:
            def __init__(self, options: dict[str, Any]) -> None:
                self.options = options

            def __enter__(self) -> FakeExtractionYDL:
                return self

            def __exit__(self, *args: Any) -> bool:
                return False

            def extract_info(self, url: str, download: bool = True) -> Any:
                assert download is False
                return raw_info

        monkeypatch.setattr(extraction_module, "YoutubeDL", FakeExtractionYDL)
        fake_ytdlp()
        extracted = extract_media("https://example.com/integrated")
        selection = select_format(extracted.formats, "1080p")

        result = download_media(extracted, selection, output_dir=tmp_path)

        assert result.metadata.title == "Integrated Video"
        assert result.selection.format_spec == "137+140"
        assert [path.name for path in result.paths] == [
            "Integrated Video.f137.mp4",
            "Integrated Video.f140.m4a",
        ]
        assert all(path.is_file() for path in result.paths)


class TestDestinationAndFilenames:
    def test_creates_nested_destination_directory(
        self, fake_ytdlp: Any, tmp_path: Path
    ) -> None:
        fake_ytdlp()
        extraction = make_extraction()
        selection = select_format(extraction.formats, "720p")
        output_dir = tmp_path / "nested" / "downloads"

        result = download_media(extraction, selection, output_dir=output_dir)

        assert output_dir.is_dir()
        assert result.output_dir == output_dir.resolve()
        assert result.primary_path.parent == output_dir.resolve()
        assert result.primary_path.is_file()

    def test_resolves_relative_output_directory(
        self,
        fake_ytdlp: Any,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        fake_ytdlp()
        monkeypatch.chdir(tmp_path)
        extraction = make_extraction()
        selection = select_format(extraction.formats, "720p")

        result = download_media(
            extraction, selection, output_dir=Path("downloads")
        )

        assert result.output_dir == (tmp_path / "downloads").resolve()
        assert result.primary_path == (
            tmp_path.resolve() / "downloads" / "Example Video.mp4"
        )

    def test_uses_custom_filename_stem_safely(
        self, fake_ytdlp: Any, tmp_path: Path
    ) -> None:
        fake_ytdlp()
        extraction = make_extraction()
        selection = select_format(extraction.formats, "720p")

        result = download_media(
            extraction,
            selection,
            output_dir=tmp_path,
            filename_stem="../My: Custom? Name",
        )

        assert result.primary_path.parent == tmp_path.resolve()
        assert result.primary_path.name == ".._My_ Custom_ Name.mp4"
        assert result.primary_path.is_file()

    @pytest.mark.parametrize(
        ("title", "identifier", "expected_name"),
        [
            (None, "fallback123", "fallback123.mp4"),
            (None, None, "media.mp4"),
            ("   ", None, "media.mp4"),
            ("   ", "id42", "id42.mp4"),
        ],
    )
    def test_falls_back_to_id_then_media_stem(
        self,
        fake_ytdlp: Any,
        tmp_path: Path,
        title: str | None,
        identifier: str | None,
        expected_name: str,
    ) -> None:
        fake_ytdlp()
        extraction = make_extraction(title=title, identifier=identifier)
        selection = select_format(extraction.formats, "720p")

        result = download_media(extraction, selection, output_dir=tmp_path)

        assert result.primary_path.name == expected_name
        assert result.primary_path.is_file()

    def test_escapes_percent_characters_in_output_template(
        self, fake_ytdlp: Any, tmp_path: Path
    ) -> None:
        fake = fake_ytdlp()
        extraction = make_extraction(title="100% Fun")
        selection = select_format(extraction.formats, "720p")

        result = download_media(extraction, selection, output_dir=tmp_path)

        assert result.primary_path.name == "100% Fun.mp4"
        assert result.primary_path.is_file()
        template = fake.instances[0].options["outtmpl"]["default"]
        assert "100%% Fun.mp4" in template

    def test_limits_long_filename_length(
        self, fake_ytdlp: Any, tmp_path: Path
    ) -> None:
        fake_ytdlp()
        extraction = make_extraction(title="Long Title " * 60)
        selection = select_format(extraction.formats, "720p")

        result = download_media(extraction, selection, output_dir=tmp_path)

        assert len(result.primary_path.name.encode("utf-8")) <= 200
        assert result.primary_path.name.endswith(".mp4")
        assert result.primary_path.is_file()

    def test_long_filename_with_partial_sidecar_gets_unique_name(
        self, fake_ytdlp: Any, tmp_path: Path
    ) -> None:
        fake_ytdlp(content=b"new-content")
        title = "Long Title " * 60
        initial_name = build_filename(title, "mp4")
        part = tmp_path / f"{initial_name}.part"
        part.write_bytes(b"stale-part")
        extraction = make_extraction(title=title)
        selection = select_format(extraction.formats, "720p")

        result = download_media(extraction, selection, output_dir=tmp_path)

        assert result.primary_path.name != initial_name
        assert result.primary_path.name.endswith(" (1).mp4")
        assert (
            len(result.primary_path.name.encode("utf-8"))
            <= MAX_FILENAME_BYTES
        )
        assert result.primary_path.read_bytes() == b"new-content"
        assert part.read_bytes() == b"stale-part"

    def test_long_unknown_extension_collision_gets_unique_name(
        self, fake_ytdlp: Any, tmp_path: Path
    ) -> None:
        fake_ytdlp(extension="webm", content=b"webm-content")
        formats = (
            MediaFormat(
                format_id="999",
                ext=None,
                height=480,
                vcodec="avc1",
                acodec="mp4a",
            ),
        )
        extraction = make_extraction(
            formats=formats,
            title="Long Title " * 60,
        )
        selection = select_formats_by_id(extraction.formats, "999")

        first = download_media(extraction, selection, output_dir=tmp_path)
        second = download_media(extraction, selection, output_dir=tmp_path)

        assert second.primary_path.name != first.primary_path.name
        assert second.primary_path.name.endswith(" (1).webm")
        assert (
            len(second.primary_path.name.encode("utf-8"))
            <= MAX_FILENAME_BYTES
        )
        assert first.primary_path.read_bytes() == b"webm-content"
        assert second.primary_path.read_bytes() == b"webm-content"

    def test_separate_stream_names_include_format_id(
        self, fake_ytdlp: Any, tmp_path: Path
    ) -> None:
        fake_ytdlp()
        extraction = make_extraction(title="My Video")
        selection = select_format(extraction.formats, "1080p")

        result = download_media(extraction, selection, output_dir=tmp_path)

        assert [path.name for path in result.paths] == [
            "My Video.f137.mp4",
            "My Video.f140.m4a",
        ]

    def test_unknown_extension_uses_downloader_extension(
        self, fake_ytdlp: Any, tmp_path: Path
    ) -> None:
        fake = fake_ytdlp(extension="webm")
        formats = (
            MediaFormat(
                format_id="999",
                ext=None,
                height=480,
                vcodec="avc1",
                acodec="mp4a",
            ),
        )
        extraction = make_extraction(formats=formats)
        selection = select_formats_by_id(extraction.formats, "999")

        result = download_media(extraction, selection, output_dir=tmp_path)

        assert result.primary_path == (
            tmp_path.resolve() / "Example Video.webm"
        )
        assert result.primary_path.is_file()
        template = fake.instances[0].options["outtmpl"]["default"]
        assert template.endswith("%(ext)s")

    def test_unknown_extension_avoids_existing_prefixed_files(
        self, fake_ytdlp: Any, tmp_path: Path
    ) -> None:
        fake_ytdlp(extension="webm")
        existing = tmp_path / "Example Video.mp4"
        existing.write_bytes(b"existing")
        formats = (
            MediaFormat(
                format_id="999",
                ext=None,
                height=480,
                vcodec="avc1",
                acodec="mp4a",
            ),
        )
        extraction = make_extraction(formats=formats)
        selection = select_formats_by_id(extraction.formats, "999")

        result = download_media(extraction, selection, output_dir=tmp_path)

        assert result.primary_path.name == "Example Video (1).webm"
        assert existing.read_bytes() == b"existing"

    def test_existing_output_file_is_not_overwritten(
        self, fake_ytdlp: Any, tmp_path: Path
    ) -> None:
        fake_ytdlp(content=b"new-content")
        existing = tmp_path / "Example Video.mp4"
        existing.write_bytes(b"old-content")
        extraction = make_extraction()
        selection = select_format(extraction.formats, "720p")

        result = download_media(extraction, selection, output_dir=tmp_path)

        assert result.primary_path.name == "Example Video (1).mp4"
        assert result.primary_path.read_bytes() == b"new-content"
        assert existing.read_bytes() == b"old-content"

    def test_case_variant_existing_output_is_not_overwritten(
        self, fake_ytdlp: Any, tmp_path: Path
    ) -> None:
        fake_ytdlp(content=b"new-content")
        existing = tmp_path / "example video.mp4"
        existing.write_bytes(b"old-content")
        extraction = make_extraction()
        selection = select_format(extraction.formats, "720p")

        result = download_media(extraction, selection, output_dir=tmp_path)

        assert result.primary_path.name == "Example Video (1).mp4"
        assert existing.read_bytes() == b"old-content"
        assert result.primary_path.read_bytes() == b"new-content"

    def test_case_variant_unknown_extension_prefix_is_avoided(
        self, fake_ytdlp: Any, tmp_path: Path
    ) -> None:
        fake_ytdlp(extension="webm", content=b"new-content")
        existing = tmp_path / "example video.webm"
        existing.write_bytes(b"old-content")
        formats = (
            MediaFormat(
                format_id="999",
                ext=None,
                height=480,
                vcodec="avc1",
                acodec="mp4a",
            ),
        )
        extraction = make_extraction(formats=formats)
        selection = select_formats_by_id(extraction.formats, "999")

        result = download_media(extraction, selection, output_dir=tmp_path)

        assert result.primary_path.name == "Example Video (1).webm"
        assert existing.read_bytes() == b"old-content"
        assert result.primary_path.read_bytes() == b"new-content"

    def test_existing_partial_sidecar_forces_new_path(
        self, fake_ytdlp: Any, tmp_path: Path
    ) -> None:
        fake_ytdlp(content=b"new-content")
        existing = tmp_path / "Example Video.mp4"
        part = tmp_path / "Example Video.mp4.part"
        part.write_bytes(b"stale-part")
        extraction = make_extraction()
        selection = select_format(extraction.formats, "720p")

        result = download_media(extraction, selection, output_dir=tmp_path)

        assert result.primary_path.name == "Example Video (1).mp4"
        assert existing.exists() is False
        assert result.primary_path.read_bytes() == b"new-content"
        assert part.read_bytes() == b"stale-part"

    def test_separate_stream_collision_only_renames_conflicting_stream(
        self, fake_ytdlp: Any, tmp_path: Path
    ) -> None:
        fake_ytdlp()
        existing = tmp_path / "Example Video.f137.mp4"
        existing.write_bytes(b"old-video")
        extraction = make_extraction()
        selection = select_format(extraction.formats, "1080p")

        result = download_media(extraction, selection, output_dir=tmp_path)

        assert result.video_path is not None
        assert result.audio_path is not None
        assert result.video_path.name == "Example Video.f137 (1).mp4"
        assert result.audio_path.name == "Example Video.f140.m4a"
        assert existing.read_bytes() == b"old-video"


class TestInputValidation:
    def test_rejects_invalid_argument_types(
        self,
        fake_ytdlp: Any,
        tmp_path: Path,
    ) -> None:
        fake = fake_ytdlp()
        extraction = make_extraction()
        selection = select_format(extraction.formats, "720p")

        with pytest.raises(TypeError, match="extraction"):
            download_media("not-extraction", selection, output_dir=tmp_path)
        with pytest.raises(TypeError, match="selection"):
            download_media(extraction, "not-selection", output_dir=tmp_path)
        with pytest.raises(TypeError, match="output_dir"):
            download_media(extraction, selection, output_dir=123)
        with pytest.raises(TypeError, match="filename_stem"):
            download_media(
                extraction,
                selection,
                output_dir=tmp_path,
                filename_stem=123,
            )
        with pytest.raises(TypeError, match="progress_hook"):
            download_media(
                extraction,
                selection,
                output_dir=tmp_path,
                progress_hook="not-callable",
            )
        assert fake.instances == []

    @pytest.mark.parametrize("timeout", ["5", True, object()])
    def test_rejects_wrong_socket_timeout_type(
        self, fake_ytdlp: Any, tmp_path: Path, timeout: Any
    ) -> None:
        fake = fake_ytdlp()
        extraction = make_extraction()
        selection = select_format(extraction.formats, "720p")

        with pytest.raises(TypeError):
            download_media(
                extraction,
                selection,
                output_dir=tmp_path,
                socket_timeout=timeout,
            )
        assert fake.instances == []

    @pytest.mark.parametrize(
        "timeout", [0, -1, float("nan"), float("inf"), 10**400]
    )
    def test_rejects_invalid_socket_timeout_value(
        self, fake_ytdlp: Any, tmp_path: Path, timeout: Any
    ) -> None:
        fake = fake_ytdlp()
        extraction = make_extraction()
        selection = select_format(extraction.formats, "720p")

        with pytest.raises(ValueError):
            download_media(
                extraction,
                selection,
                output_dir=tmp_path,
                socket_timeout=timeout,
            )
        assert fake.instances == []

    @pytest.mark.parametrize(
        "source_url",
        ["", "ftp://example.com/video", "not-a-url", "https://"],
    )
    def test_rejects_invalid_extraction_source_url(
        self, fake_ytdlp: Any, tmp_path: Path, source_url: str
    ) -> None:
        fake = fake_ytdlp()
        extraction = make_extraction(source_url=source_url)
        selection = select_format(extraction.formats, "720p")

        with pytest.raises(InvalidURLError):
            download_media(extraction, selection, output_dir=tmp_path)
        assert fake.instances == []

    def test_rejects_selected_format_missing_from_extraction(
        self, fake_ytdlp: Any, tmp_path: Path
    ) -> None:
        fake = fake_ytdlp()
        extraction = make_extraction()
        missing_format = MediaFormat(
            format_id="999",
            ext="mp4",
            height=1080,
            vcodec="avc1",
            acodec="none",
        )
        selection = FormatSelection(video=missing_format)

        with pytest.raises(FormatUnavailableError, match="999"):
            download_media(extraction, selection, output_dir=tmp_path)
        assert fake.instances == []

    def test_rejects_selected_format_with_mismatched_details(
        self, fake_ytdlp: Any, tmp_path: Path
    ) -> None:
        fake = fake_ytdlp()
        extraction = make_extraction()
        altered_format = MediaFormat(
            format_id="18",
            ext="webm",
            height=720,
            vcodec="avc1",
            acodec="mp4a",
        )
        selection = FormatSelection(video=altered_format)

        with pytest.raises(FormatUnavailableError, match="18"):
            download_media(extraction, selection, output_dir=tmp_path)
        assert fake.instances == []

    def test_rejects_existing_output_path_that_is_a_file(
        self, fake_ytdlp: Any, tmp_path: Path
    ) -> None:
        fake = fake_ytdlp()
        output_file = tmp_path / "not-a-directory"
        output_file.write_text("file")
        extraction = make_extraction()
        selection = select_format(extraction.formats, "720p")

        with pytest.raises(DownloadError, match="not a directory"):
            download_media(extraction, selection, output_dir=output_file)
        assert fake.instances == []


class TestFilesystemAndDiskFailures:
    def test_rejects_unwritable_output_directory(
        self,
        fake_ytdlp: Any,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        fake = fake_ytdlp()
        monkeypatch.setattr(downloader_module.os, "access", lambda *args: False)
        extraction = make_extraction()
        selection = select_format(extraction.formats, "720p")

        with pytest.raises(PermissionDeniedError, match="not writable"):
            download_media(extraction, selection, output_dir=tmp_path)
        assert fake.instances == []

    def test_maps_permission_error_while_creating_directory(
        self,
        fake_ytdlp: Any,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        fake = fake_ytdlp()
        output_dir = tmp_path / "missing"

        def deny_mkdir(self: Path, *args: Any, **kwargs: Any) -> None:
            raise PermissionError(errno.EACCES, "Permission denied", str(self))

        monkeypatch.setattr(Path, "mkdir", deny_mkdir)
        extraction = make_extraction()
        selection = select_format(extraction.formats, "720p")

        with pytest.raises(PermissionDeniedError, match="prepare output"):
            download_media(extraction, selection, output_dir=output_dir)
        assert fake.instances == []

    def test_maps_disk_space_error_while_creating_directory(
        self,
        fake_ytdlp: Any,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        fake = fake_ytdlp()
        output_dir = tmp_path / "missing"

        def full_mkdir(self: Path, *args: Any, **kwargs: Any) -> None:
            raise OSError(errno.ENOSPC, "No space left on device", str(self))

        monkeypatch.setattr(Path, "mkdir", full_mkdir)
        extraction = make_extraction()
        selection = select_format(extraction.formats, "720p")

        with pytest.raises(DiskSpaceError, match="prepare output"):
            download_media(extraction, selection, output_dir=output_dir)
        assert fake.instances == []

    def test_checks_known_estimated_size_against_free_space(
        self,
        fake_ytdlp: Any,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        fake = fake_ytdlp()
        formats = (
            MediaFormat(
                format_id="18",
                ext="mp4",
                height=720,
                vcodec="avc1",
                acodec="mp4a",
                filesize=1000,
            ),
        )
        extraction = make_extraction(formats=formats)
        selection = select_format(extraction.formats, "720p")
        monkeypatch.setattr(
            downloader_module.shutil,
            "disk_usage",
            lambda path: SimpleNamespace(free=999),
        )

        with pytest.raises(DiskSpaceError, match="1000 bytes"):
            download_media(extraction, selection, output_dir=tmp_path)
        assert fake.instances == []

    def test_uses_approximate_size_and_sums_separate_streams(
        self,
        fake_ytdlp: Any,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        fake = fake_ytdlp()
        formats = (
            MediaFormat(
                format_id="137",
                ext="mp4",
                height=1080,
                vcodec="avc1",
                acodec="none",
                filesize_approx=600,
            ),
            MediaFormat(
                format_id="140",
                ext="m4a",
                vcodec="none",
                acodec="mp4a",
                abr=128,
                filesize=500,
            ),
        )
        extraction = make_extraction(formats=formats)
        selection = select_format(extraction.formats, "best")
        monkeypatch.setattr(
            downloader_module.shutil,
            "disk_usage",
            lambda path: SimpleNamespace(free=1099),
        )

        with pytest.raises(DiskSpaceError, match="1100 bytes"):
            download_media(extraction, selection, output_dir=tmp_path)
        assert fake.instances == []

    def test_allows_download_when_free_space_satisfies_estimate(
        self,
        fake_ytdlp: Any,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        fake_ytdlp()
        formats = (
            MediaFormat(
                format_id="18",
                ext="mp4",
                height=720,
                vcodec="avc1",
                acodec="mp4a",
                filesize=1000,
            ),
        )
        extraction = make_extraction(formats=formats)
        selection = select_format(extraction.formats, "best")
        monkeypatch.setattr(
            downloader_module.shutil,
            "disk_usage",
            lambda path: SimpleNamespace(free=1000),
        )

        result = download_media(extraction, selection, output_dir=tmp_path)

        assert result.primary_path.is_file()

    def test_skips_disk_check_when_sizes_are_unknown(
        self,
        fake_ytdlp: Any,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        fake_ytdlp()
        extraction = make_extraction()

        def fail_disk_usage(path: Path) -> Any:
            raise AssertionError("disk_usage should not be called")

        monkeypatch.setattr(
            downloader_module.shutil, "disk_usage", fail_disk_usage
        )
        selection = select_format(extraction.formats, "720p")

        result = download_media(extraction, selection, output_dir=tmp_path)

        assert result.primary_path.is_file()

    def test_maps_disk_usage_permission_error(
        self,
        fake_ytdlp: Any,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        fake = fake_ytdlp()
        formats = (
            MediaFormat(
                format_id="18",
                ext="mp4",
                height=720,
                vcodec="avc1",
                acodec="mp4a",
                filesize=1000,
            ),
        )
        extraction = make_extraction(formats=formats)
        selection = select_format(extraction.formats, "best")

        def deny_disk_usage(path: Path) -> Any:
            raise PermissionError(errno.EACCES, "Permission denied", str(path))

        monkeypatch.setattr(
            downloader_module.shutil, "disk_usage", deny_disk_usage
        )

        with pytest.raises(PermissionDeniedError, match="check free disk"):
            download_media(extraction, selection, output_dir=tmp_path)
        assert fake.instances == []


class TestIntegrityVerificationAndCleanup:
    def test_rejects_missing_output_file(
        self, fake_ytdlp: Any, tmp_path: Path
    ) -> None:
        def handler(fake: Any, url: str, download: bool) -> dict[str, Any]:
            path = default_output_path(fake)
            return success_info(fake, path)

        fake_ytdlp(handler=handler)
        extraction = make_extraction()
        selection = select_format(extraction.formats, "720p")

        with pytest.raises(InterruptedDownloadError, match="output file"):
            download_media(extraction, selection, output_dir=tmp_path)

    def test_rejects_empty_output_file_and_cleans_it_up(
        self, fake_ytdlp: Any, tmp_path: Path
    ) -> None:
        def handler(fake: Any, url: str, download: bool) -> dict[str, Any]:
            path = default_output_path(fake)
            path.write_bytes(b"")
            return success_info(fake, path)

        fake_ytdlp(handler=handler)
        extraction = make_extraction()
        selection = select_format(extraction.formats, "720p")

        with pytest.raises(InterruptedDownloadError, match="empty"):
            download_media(extraction, selection, output_dir=tmp_path)

        assert list(tmp_path.iterdir()) == []

    def test_rejects_output_with_partial_sidecar_and_cleans_up(
        self, fake_ytdlp: Any, tmp_path: Path
    ) -> None:
        def handler(fake: Any, url: str, download: bool) -> dict[str, Any]:
            path = default_output_path(fake)
            path.write_bytes(b"partial-data")
            Path(f"{path}.part").write_bytes(b"leftover")
            Path(f"{path}.ytdl").write_text("state")
            return success_info(fake, path)

        fake_ytdlp(handler=handler)
        extraction = make_extraction()
        selection = select_format(extraction.formats, "720p")

        with pytest.raises(InterruptedDownloadError, match="partial"):
            download_media(extraction, selection, output_dir=tmp_path)

        assert list(tmp_path.iterdir()) == []

    def test_does_not_trust_existing_file_when_downloader_returns_none(
        self, fake_ytdlp: Any, tmp_path: Path
    ) -> None:
        def handler(fake: Any, url: str, download: bool) -> None:
            path = default_output_path(fake)
            path.write_bytes(b"data")
            return None

        fake_ytdlp(handler=handler)
        extraction = make_extraction()
        selection = select_format(extraction.formats, "720p")

        with pytest.raises(DownloadError, match="no information"):
            download_media(extraction, selection, output_dir=tmp_path)

        assert list(tmp_path.iterdir()) == []

    @pytest.mark.parametrize("result", [[], "text", 42])
    def test_rejects_unexpected_downloader_result_type(
        self, fake_ytdlp: Any, tmp_path: Path, result: Any
    ) -> None:
        def handler(fake: Any, url: str, download: bool) -> Any:
            path = default_output_path(fake)
            path.write_bytes(b"data")
            return result

        fake_ytdlp(handler=handler)
        extraction = make_extraction()
        selection = select_format(extraction.formats, "720p")

        with pytest.raises(DownloadError, match="unexpected result type"):
            download_media(extraction, selection, output_dir=tmp_path)
        assert list(tmp_path.iterdir()) == []

    def test_rejects_unknown_requested_format_and_cleans_output(
        self, fake_ytdlp: Any, tmp_path: Path
    ) -> None:
        def handler(fake: Any, url: str, download: bool) -> dict[str, Any]:
            path = default_output_path(fake)
            path.write_bytes(b"data")
            info = success_info(fake, path)
            info["requested_downloads"] = [
                {"format_id": "999", "filepath": str(path)}
            ]
            return info

        fake_ytdlp(handler=handler)
        extraction = make_extraction()
        selection = select_format(extraction.formats, "720p")

        with pytest.raises(DownloadError, match="instead of selected"):
            download_media(extraction, selection, output_dir=tmp_path)
        assert list(tmp_path.iterdir()) == []

    @pytest.mark.parametrize("requested", [[], "18", [{}], [None]])
    def test_rejects_invalid_requested_downloads_details(
        self,
        fake_ytdlp: Any,
        tmp_path: Path,
        requested: Any,
    ) -> None:
        def handler(fake: Any, url: str, download: bool) -> dict[str, Any]:
            path = default_output_path(fake)
            path.write_bytes(b"data")
            return {
                "format_id": fake.options["format"],
                "filepath": str(path),
                "requested_downloads": requested,
            }

        fake_ytdlp(handler=handler)
        extraction = make_extraction()
        selection = select_format(extraction.formats, "720p")

        with pytest.raises(DownloadError):
            download_media(extraction, selection, output_dir=tmp_path)
        assert list(tmp_path.iterdir()) == []

    def test_accepts_minimal_requested_download_and_uses_expected_path(
        self, fake_ytdlp: Any, tmp_path: Path
    ) -> None:
        def handler(fake: Any, url: str, download: bool) -> dict[str, Any]:
            path = default_output_path(fake)
            path.write_bytes(b"data")
            return {
                "format_id": fake.options["format"],
                "requested_downloads": [
                    {"format_id": fake.options["format"]}
                ],
            }

        fake_ytdlp(handler=handler)
        extraction = make_extraction()
        selection = select_format(extraction.formats, "720p")

        result = download_media(extraction, selection, output_dir=tmp_path)

        assert result.primary_path.name == "Example Video.mp4"
        assert result.primary_path.read_bytes() == b"data"

    def test_rejects_result_without_format_identity(
        self, fake_ytdlp: Any, tmp_path: Path
    ) -> None:
        def handler(fake: Any, url: str, download: bool) -> dict[str, Any]:
            path = default_output_path(fake)
            path.write_bytes(b"data")
            return {"filepath": str(path)}

        fake_ytdlp(handler=handler)
        extraction = make_extraction()
        selection = select_format(extraction.formats, "720p")

        with pytest.raises(DownloadError, match="did not identify"):
            download_media(extraction, selection, output_dir=tmp_path)
        assert list(tmp_path.iterdir()) == []

    def test_rejects_downloader_output_outside_destination(
        self, fake_ytdlp: Any, tmp_path: Path
    ) -> None:
        output_dir = tmp_path / "outputs"
        outside = tmp_path / "outside.mp4"

        def handler(fake: Any, url: str, download: bool) -> dict[str, Any]:
            outside.write_bytes(b"outside-data")
            return {
                "format_id": fake.options["format"],
                "filepath": str(outside),
                "requested_downloads": [
                    {"format_id": fake.options["format"], "filepath": str(outside)}
                ],
            }

        fake_ytdlp(handler=handler)
        extraction = make_extraction()
        selection = select_format(extraction.formats, "720p")

        with pytest.raises(DownloadError, match="outside"):
            download_media(extraction, selection, output_dir=output_dir)

        assert outside.read_bytes() == b"outside-data"
        assert list(output_dir.iterdir()) == []

    def test_cleans_up_downloads_after_unexpected_downloader_failure(
        self, fake_ytdlp: Any, tmp_path: Path
    ) -> None:
        error = RuntimeError("unexpected failure")

        def handler(fake: Any, url: str, download: bool) -> Any:
            path = default_output_path(fake)
            path.write_bytes(b"partial")
            Path(f"{path}.part").write_bytes(b"partial")
            raise error

        fake = fake_ytdlp(handler=handler)
        extraction = make_extraction()
        selection = select_format(extraction.formats, "720p")

        with pytest.raises(DownloadError, match="unexpected failure") as exc:
            download_media(extraction, selection, output_dir=tmp_path)

        assert exc.value.__cause__ is error
        assert list(tmp_path.iterdir()) == []
        assert fake.instances[0].exited is True

    def test_cleans_first_stream_when_second_stream_fails(
        self, fake_ytdlp: Any, tmp_path: Path
    ) -> None:
        def handler(fake: Any, url: str, download: bool) -> dict[str, Any]:
            path = default_output_path(fake)
            if fake.options["format"] == "137":
                path.write_bytes(b"video")
                return success_info(fake, path)
            path.write_bytes(b"partial-audio")
            Path(f"{path}.part").write_bytes(b"partial")
            raise YtDlpDownloadError("ERROR: Interrupted by user")

        fake = fake_ytdlp(handler=handler)
        extraction = make_extraction()
        selection = select_format(extraction.formats, "1080p")

        with pytest.raises(InterruptedDownloadError, match="Interrupted"):
            download_media(extraction, selection, output_dir=tmp_path)

        assert list(tmp_path.iterdir()) == []
        assert len(fake.instances) == 2
        assert all(instance.exited is True for instance in fake.instances)

    def test_cleans_up_on_keyboard_interrupt_and_propagates(
        self, fake_ytdlp: Any, tmp_path: Path
    ) -> None:
        def handler(fake: Any, url: str, download: bool) -> Any:
            path = default_output_path(fake)
            path.write_bytes(b"partial")
            Path(f"{path}.part").write_bytes(b"partial")
            raise KeyboardInterrupt

        fake_ytdlp(handler=handler)
        extraction = make_extraction()
        selection = select_format(extraction.formats, "720p")

        with pytest.raises(KeyboardInterrupt):
            download_media(extraction, selection, output_dir=tmp_path)

        assert list(tmp_path.iterdir()) == []


class TestDownloadErrorClassification:
    @pytest.mark.parametrize(
        ("error", "expected"),
        [
            (DownloadCancelled("download cancelled"), InterruptedDownloadError),
            (ContentTooShortError(5, 10), InterruptedDownloadError),
            (
                YtDlpDownloadError("ERROR: Interrupted by user"),
                InterruptedDownloadError,
            ),
            (
                YtDlpDownloadError("ERROR: The download was cancelled"),
                InterruptedDownloadError,
            ),
            (
                OSError(errno.ENOSPC, "No space left on device"),
                DiskSpaceError,
            ),
            (
                YtDlpDownloadError("ERROR: [Errno 28] No space left on device"),
                DiskSpaceError,
            ),
            (
                PermissionError(errno.EACCES, "Permission denied"),
                PermissionDeniedError,
            ),
            (
                YtDlpDownloadError("ERROR: Permission denied: '/path'"),
                PermissionDeniedError,
            ),
            (
                YtDlpDownloadError("ERROR: Requested format is not available"),
                FormatUnavailableError,
            ),
            (
                YtDlpDownloadError(
                    "ERROR: unable to download video data: HTTP Error 503"
                ),
                NetworkError,
            ),
            (
                YtDlpDownloadError("ERROR: Unable to download webpage: timed out"),
                NetworkError,
            ),
            (TimeoutError("timed out"), NetworkError),
            (ConnectionError("connection reset"), NetworkError),
            (RequestError("request failed"), NetworkError),
            (TransportError("network failure"), NetworkError),
            (make_http_error(500, "Server Error"), NetworkError),
            (make_http_error(503, "Service Unavailable"), NetworkError),
            (make_http_error(429, "Too Many Requests"), NetworkError),
            (make_http_error(401, "Unauthorized"), AuthenticationRequiredError),
            (make_http_error(403, "Forbidden"), AuthenticationRequiredError),
            (make_http_error(404, "Not Found"), MediaUnavailableError),
            (make_http_error(410, "Gone"), MediaUnavailableError),
            (
                YtDlpDownloadError("ERROR: HTTP Error 403: Forbidden"),
                AuthenticationRequiredError,
            ),
            (
                YtDlpDownloadError("ERROR: Sign in to confirm you're not a bot"),
                AuthenticationRequiredError,
            ),
            (
                YtDlpDownloadError("ERROR: Video unavailable"),
                MediaUnavailableError,
            ),
            (
                YtDlpDownloadError("ERROR: This video has been removed"),
                MediaUnavailableError,
            ),
            (
                UnsupportedError("https://example.com/unsupported"),
                UnsupportedURLError,
            ),
            (
                YtDlpDownloadError("ERROR: 'https://example.com/x' is not a valid URL"),
                InvalidURLError,
            ),
        ],
    )
    def test_classifies_downloader_failures(
        self,
        fake_ytdlp: Any,
        tmp_path: Path,
        error: BaseException,
        expected: type[MediaForgeError],
    ) -> None:
        def handler(fake: Any, url: str, download: bool) -> Any:
            raise error

        fake_ytdlp(handler=handler)
        extraction = make_extraction()
        selection = select_format(extraction.formats, "720p")

        with pytest.raises(expected) as exc:
            download_media(extraction, selection, output_dir=tmp_path)

        assert exc.value.__cause__ is error

    def test_wraps_generic_message_in_download_error(
        self, fake_ytdlp: Any, tmp_path: Path
    ) -> None:
        error = YtDlpDownloadError("ERROR: something unusual happened")

        def handler(fake: Any, url: str, download: bool) -> Any:
            raise error

        fake_ytdlp(handler=handler)
        extraction = make_extraction()
        selection = select_format(extraction.formats, "720p")

        with pytest.raises(
            DownloadError,
            match="Media download failed: something unusual happened",
        ) as exc:
            download_media(extraction, selection, output_dir=tmp_path)

        assert type(exc.value) is DownloadError
        assert exc.value.__cause__ is error

    def test_classifies_errors_in_exception_chain(
        self, fake_ytdlp: Any, tmp_path: Path
    ) -> None:
        error = YtDlpDownloadError("ERROR: wrapper failed")
        error.__cause__ = TimeoutError("socket timed out")

        def handler(fake: Any, url: str, download: bool) -> Any:
            raise error

        fake_ytdlp(handler=handler)
        extraction = make_extraction()
        selection = select_format(extraction.formats, "720p")

        with pytest.raises(NetworkError, match="socket timed out") as exc:
            download_media(extraction, selection, output_dir=tmp_path)

        assert exc.value.__cause__ is error

    def test_classifies_unsupported_error_from_exc_info_chain(
        self, fake_ytdlp: Any, tmp_path: Path
    ) -> None:
        inner = UnsupportedError("https://example.com/unsupported")
        error = YtDlpDownloadError(
            "ERROR: wrapper failed",
            exc_info=(UnsupportedError, inner, None),
        )

        def handler(fake: Any, url: str, download: bool) -> Any:
            raise error

        fake_ytdlp(handler=handler)
        extraction = make_extraction()
        selection = select_format(extraction.formats, "720p")

        with pytest.raises(UnsupportedURLError) as exc:
            download_media(extraction, selection, output_dir=tmp_path)

        assert exc.value.__cause__ is error

    def test_propagates_domain_errors_without_wrapping(
        self, fake_ytdlp: Any, tmp_path: Path
    ) -> None:
        error = MediaForgeError("already classified")

        def handler(fake: Any, url: str, download: bool) -> Any:
            raise error

        fake_ytdlp(handler=handler)
        extraction = make_extraction()
        selection = select_format(extraction.formats, "720p")

        with pytest.raises(MediaForgeError) as exc:
            download_media(extraction, selection, output_dir=tmp_path)

        assert exc.value is error


def test_failures_do_not_leave_partial_files_or_sidecars(
    fake_ytdlp: Any, tmp_path: Path
) -> None:
    def handler(fake: Any, url: str, download: bool) -> Any:
        path = default_output_path(fake)
        path.write_bytes(b"incomplete")
        Path(f"{path}.part").write_bytes(b"incomplete")
        raise YtDlpDownloadError("ERROR: network connection reset")

    fake_ytdlp(handler=handler)
    extraction = make_extraction()
    selection = select_format(extraction.formats, "720p")

    with pytest.raises(NetworkError):
        download_media(extraction, selection, output_dir=tmp_path)

    assert list(tmp_path.iterdir()) == []
