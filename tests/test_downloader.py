"""Tests for the mediaforge-cli yt-dlp download engine."""

from __future__ import annotations

import errno
import json
import os
import subprocess
import sys
import threading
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

from mediaforge_cli import downloader as downloader_module
from mediaforge_cli import extraction as extraction_module
from mediaforge_cli import ffmpeg as ffmpeg_module
from mediaforge_cli.downloader import (
    DownloadedFile,
    DownloadResult,
    download_media,
)
from mediaforge_cli.duration import (
    DurationExactness,
    DurationReference,
    DurationSource,
)
from mediaforge_cli.errors import (
    AuthenticationRequiredError,
    DiskSpaceError,
    DownloadError,
    FormatUnavailableError,
    InterruptedDownloadError,
    InvalidURLError,
    MediaForgeError,
    MediaUnavailableError,
    NetworkError,
    OutputValidationError,
    PermissionDeniedError,
    UnsupportedURLError,
)
from mediaforge_cli.extraction import (
    ExtractionResult,
    MediaMetadata,
    extract_media,
)
from mediaforge_cli.filenames import MAX_FILENAME_BYTES, build_filename
from mediaforge_cli.formats import (
    FormatSelection,
    MediaFormat,
    select_format,
    select_formats_by_id,
)
from mediaforge_cli.validation import (
    ContainerCheck,
    ContainerProvenance,
    MediaMetadata as ValidationMediaMetadata,
    MediaStream,
    MetadataOutcome,
    MetadataSource,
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


def webm_inspection(streams: tuple[MediaStream, ...]) -> ValidationMediaMetadata:
    return ValidationMediaMetadata(
        path=Path("/tmp/phase712-webm-inspection.mkv"),
        format_name="matroska,webm",
        container="mkv",
        streams=streams,
    )


def media_stream(
    index: int,
    codec_type: str,
    codec_name: str | None,
    *,
    attached_pic: bool = False,
) -> MediaStream:
    return MediaStream(
        index=index,
        codec_type=codec_type,
        codec_name=codec_name,
        attached_pic=attached_pic,
    )


@pytest.fixture
def fake_ytdlp(monkeypatch: pytest.MonkeyPatch):
    auto = object()
    state: dict[str, Any] = {
        "container": "mp4",
        "format_name": auto,
        "layout": None,
        "streams": None,
    }

    def auto_layout(path_suffix: str) -> tuple[bool, bool, str | None, str | None]:
        if path_suffix in ("m4a", "m4b"):
            return (False, True, None, "aac")
        if path_suffix == "webm":
            return (True, True, "vp9", "opus")
        return (True, True, "h264", "aac")

    def make_inspection(path: Path) -> SimpleNamespace:
        container = state["container"]
        if container is None:
            normalized = None
        else:
            normalized = container.strip().lower()
        format_name = state["format_name"]
        if format_name is auto:
            if normalized is None:
                format_name = None
            else:
                format_name = {
                    "mp4": "mov,mp4,m4a,3gp,3g2,mj2",
                    "mkv": "matroska,webm",
                    "webm": "matroska,webm",
                    "mpegts": "mpegts",
                    "ts": "mpegts",
                }.get(normalized, normalized)
        streams = state["streams"]
        if streams is not None:
            video_streams = tuple(item for item in streams if getattr(item, "is_video", False))
            audio_streams = tuple(item for item in streams if getattr(item, "is_audio", False))
            return SimpleNamespace(
                container=normalized,
                format_name=format_name,
                has_video=bool(video_streams),
                has_audio=bool(audio_streams),
                video_codec=video_streams[0].codec_name if video_streams else None,
                audio_codec=audio_streams[0].codec_name if audio_streams else None,
                video_streams=video_streams,
                audio_streams=audio_streams,
                streams=streams,
            )
        layout = state["layout"]
        if layout is None:
            layout = auto_layout(path.suffix.lstrip(".").lower())
        has_video, has_audio, video_codec, audio_codec = layout
        return SimpleNamespace(
            container=normalized,
            format_name=format_name,
            has_video=has_video,
            has_audio=has_audio,
            video_codec=video_codec,
            audio_codec=audio_codec,
        )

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

    def fake_validate(path: Any, *args: Any, **kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(
            duration_check=None,
            stream_check=None,
            container_timeline_check=None,
            inspection=make_inspection(Path(path)),
        )

    def fake_inspect(path: Any, *args: Any, **kwargs: Any) -> SimpleNamespace:
        return make_inspection(Path(path))

    monkeypatch.setattr(downloader_module, "YoutubeDL", FakeYoutubeDL)
    monkeypatch.setattr(
        downloader_module,
        "find_ffprobe",
        lambda executable=None: Path("/fake/tools/ffprobe"),
    )
    monkeypatch.setattr(downloader_module, "validate_media", fake_validate)
    monkeypatch.setattr(downloader_module, "inspect_media", fake_inspect)

    def configure(
        *,
        handler: Any = None,
        extension: str = "mp4",
        content: bytes = b"downloaded media bytes",
        container: str | None = "auto",
        format_name: object = auto,
        layout: tuple[bool, bool, str | None, str | None] | None = None,
        streams: tuple[MediaStream, ...] | None = None,
    ) -> type[FakeYoutubeDL]:
        FakeYoutubeDL.instances = []
        FakeYoutubeDL.extension = extension
        FakeYoutubeDL.content = content
        FakeYoutubeDL.handler = handler if handler is not None else FakeYoutubeDL.default_extract
        if container == "auto":
            normalized_extension = extension.strip().lower().lstrip(".")
            if normalized_extension in ("mp4", "m4a", "mov"):
                detected_container: str | None = "mp4"
            elif normalized_extension in ("mkv", "webm", "matroska"):
                detected_container = "mkv"
            elif normalized_extension in ("ts", "mpegts", "m2ts", "mts"):
                detected_container = "mpegts"
            else:
                detected_container = extension or None
        else:
            detected_container = container
        state["container"] = detected_container
        state["format_name"] = format_name
        state["layout"] = layout
        state["streams"] = streams
        return FakeYoutubeDL

    return configure


class TestSuccessfulDownloads:
    def test_downloads_muxed_format_and_returns_verified_result(
        self, fake_ytdlp: Any, tmp_path: Path
    ) -> None:
        fake = fake_ytdlp(content=b"muxed-content")
        extraction = make_extraction()
        selection = select_format(extraction.formats, "720p")

        result = download_media(extraction, selection, output_dir=tmp_path)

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
        assert (
            fake.instances[0].options["outtmpl"]["default"]
            != (fake.instances[1].options["outtmpl"]["default"])
        )

    def test_downloads_audio_only_format(self, fake_ytdlp: Any, tmp_path: Path) -> None:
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

    def test_configures_safe_download_options(self, fake_ytdlp: Any, tmp_path: Path) -> None:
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
        assert options["skip_unavailable_fragments"] is False
        assert options["retries"] == 10
        assert options["fragment_retries"] == 10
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
        ("extension", "protocol"),
        [
            ("mp4", "m3u8_native"),
            ("m4a", "m3u8"),
        ],
    )
    def test_keeps_yt_dlp_hls_fixup_disabled_for_mediaforge_remux(
        self,
        fake_ytdlp: Any,
        tmp_path: Path,
        extension: str,
        protocol: str,
    ) -> None:
        fake = fake_ytdlp()
        formats = (
            MediaFormat(
                format_id="hls-18",
                ext=extension,
                width=1920,
                height=1080,
                vcodec="avc1",
                acodec="mp4a",
                protocol=protocol,
            ),
        )
        extraction = make_extraction(formats=formats)
        selection = select_formats_by_id(extraction.formats, "hls-18")

        result = download_media(extraction, selection, output_dir=tmp_path)

        assert result.primary_path.suffix == f".{extension}"
        options = fake.instances[0].options
        assert options["fixup"] == "never"
        assert "ffmpeg_location" not in options

    def test_keeps_yt_dlp_fixup_disabled_for_other_extensions(
        self,
        fake_ytdlp: Any,
        tmp_path: Path,
    ) -> None:
        fake = fake_ytdlp()
        formats = (
            MediaFormat(
                format_id="hls-18",
                ext="ts",
                width=1920,
                height=1080,
                vcodec="avc1",
                acodec="mp4a",
                protocol="m3u8_native",
            ),
        )
        extraction = make_extraction(formats=formats)
        selection = select_formats_by_id(extraction.formats, "hls-18")

        download_media(extraction, selection, output_dir=tmp_path)

        assert fake.instances[0].options["fixup"] == "never"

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

    def test_omits_progress_hooks_when_not_supplied(self, fake_ytdlp: Any, tmp_path: Path) -> None:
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
    def test_creates_nested_destination_directory(self, fake_ytdlp: Any, tmp_path: Path) -> None:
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

        result = download_media(extraction, selection, output_dir=Path("downloads"))

        assert result.output_dir == (tmp_path / "downloads").resolve()
        assert result.primary_path == (tmp_path.resolve() / "downloads" / "Example Video.mp4")

    def test_uses_custom_filename_stem_safely(self, fake_ytdlp: Any, tmp_path: Path) -> None:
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

    def test_limits_long_filename_length(self, fake_ytdlp: Any, tmp_path: Path) -> None:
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
        assert len(result.primary_path.name.encode("utf-8")) <= MAX_FILENAME_BYTES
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
        assert len(second.primary_path.name.encode("utf-8")) <= MAX_FILENAME_BYTES
        assert first.primary_path.read_bytes() == b"webm-content"
        assert second.primary_path.read_bytes() == b"webm-content"

    def test_separate_stream_names_include_format_id(self, fake_ytdlp: Any, tmp_path: Path) -> None:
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

        assert result.primary_path == (tmp_path.resolve() / "Example Video.webm")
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

    def test_existing_output_file_is_not_overwritten(self, fake_ytdlp: Any, tmp_path: Path) -> None:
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


class TestWebMCompatibility:
    def test_primary_streams_only_are_webm_compatible(self) -> None:
        inspection = webm_inspection(
            (
                media_stream(0, "video", "vp9"),
                media_stream(1, "audio", "opus"),
            )
        )

        assert downloader_module._inspection_webm_compatible(inspection) is True

    @pytest.mark.parametrize(
        ("streams", "expected"),
        [
            (
                (
                    media_stream(0, "video", "vp9"),
                    media_stream(1, "audio", "opus"),
                    media_stream(2, "video", "h264"),
                ),
                False,
            ),
            (
                (
                    media_stream(0, "video", "vp9"),
                    media_stream(1, "audio", "opus"),
                    media_stream(2, "audio", "aac"),
                ),
                False,
            ),
            (
                (
                    media_stream(0, "video", "vp9"),
                    media_stream(1, "video", "vp8"),
                    media_stream(2, "audio", "opus"),
                    media_stream(3, "audio", "vorbis"),
                ),
                True,
            ),
            (
                (
                    media_stream(0, "video", "vp9"),
                    media_stream(1, "audio", "opus"),
                    media_stream(2, "video", "unknown"),
                ),
                False,
            ),
            (
                (
                    media_stream(0, "video", "vp9"),
                    media_stream(1, "audio", "opus"),
                    media_stream(2, "video", None),
                ),
                False,
            ),
            (
                (
                    media_stream(0, "video", "vp9"),
                    media_stream(1, "audio", "opus"),
                    media_stream(2, "subtitle", "subrip"),
                ),
                True,
            ),
            (
                (
                    media_stream(0, "video", "vp9"),
                    media_stream(1, "audio", "opus"),
                    media_stream(2, "video", "mjpeg", attached_pic=True),
                ),
                True,
            ),
            (
                (
                    media_stream(0, "video", "h264"),
                    media_stream(1, "audio", "aac"),
                ),
                False,
            ),
        ],
        ids=[
            "secondary-h264-video",
            "secondary-aac-audio",
            "multiple-compatible-streams",
            "unknown-secondary-video-codec",
            "missing-secondary-video-codec",
            "non-playable-subtitle-ignored",
            "attached-artwork-ignored",
            "matroska-non-webm-codecs",
        ],
    )
    def test_every_relevant_stream_must_be_webm_compatible(
        self,
        streams: tuple[MediaStream, ...],
        expected: bool,
    ) -> None:
        inspection = webm_inspection(streams)

        assert downloader_module._inspection_webm_compatible(inspection) is expected

    @pytest.mark.parametrize(
        ("streams", "expected"),
        [
            ((media_stream(0, "audio", "opus"),), True),
            ((media_stream(0, "audio", "vorbis"),), True),
            ((media_stream(0, "audio", "aac"),), False),
            ((media_stream(0, "video", "vp8"),), True),
        ],
        ids=["audio-only-opus", "audio-only-vorbis", "audio-only-aac", "video-only-vp8"],
    )
    def test_audio_and_video_only_webm_layouts(
        self,
        streams: tuple[MediaStream, ...],
        expected: bool,
    ) -> None:
        inspection = webm_inspection(streams)

        assert downloader_module._inspection_webm_compatible(inspection) is expected

    def test_incomplete_or_empty_stream_information_is_conservative(self) -> None:
        assert downloader_module._inspection_webm_compatible(webm_inspection(())) is False
        assert downloader_module._inspection_webm_compatible(SimpleNamespace()) is False
        assert (
            downloader_module._inspection_webm_compatible(
                SimpleNamespace(has_video=True, has_audio=True)
            )
            is False
        )
        assert (
            downloader_module._inspection_webm_compatible(
                SimpleNamespace(
                    has_video=True,
                    has_audio=True,
                    video_codec="vp9",
                    audio_codec=None,
                )
            )
            is False
        )
        assert (
            downloader_module._inspection_webm_compatible(
                SimpleNamespace(
                    has_video=None,
                    has_audio=True,
                    audio_codec="opus",
                )
            )
            is False
        )
        assert (
            downloader_module._inspection_webm_compatible(
                SimpleNamespace(
                    has_video=True,
                    has_audio=True,
                    video_streams=(),
                    audio_streams=(media_stream(0, "audio", "opus"),),
                )
            )
            is False
        )
        assert (
            downloader_module._inspection_webm_compatible(
                SimpleNamespace(
                    has_video=True,
                    has_audio=True,
                    video_codec="vp9",
                    audio_codec="unknown",
                )
            )
            is False
        )

    def test_single_codec_inspection_shape_preserves_compatible_behavior(self) -> None:
        compatible = SimpleNamespace(
            has_video=True,
            has_audio=True,
            video_codec="vp9",
            audio_codec="opus",
        )
        incompatible = SimpleNamespace(
            has_video=True,
            has_audio=True,
            video_codec="h264",
            audio_codec="opus",
        )
        video_only = SimpleNamespace(
            has_video=True,
            has_audio=False,
            video_codec="vp9",
        )

        assert downloader_module._inspection_webm_compatible(compatible) is True
        assert downloader_module._inspection_webm_compatible(incompatible) is False
        assert downloader_module._inspection_webm_compatible(video_only) is True

    def test_multi_stream_secondary_video_changes_published_suffix_to_mkv(
        self,
        fake_ytdlp: Any,
        tmp_path: Path,
    ) -> None:
        fake_ytdlp(
            extension="webm",
            content=b"multi-stream-content",
            container="mkv",
            streams=(
                media_stream(0, "video", "vp9"),
                media_stream(1, "audio", "opus"),
                media_stream(2, "video", "h264"),
            ),
        )
        fmt = MediaFormat(
            format_id="18",
            ext="webm",
            width=64,
            height=48,
            vcodec="vp9",
            acodec="opus",
        )
        extraction = make_extraction(formats=(fmt,))
        selection = select_formats_by_id(extraction.formats, "18")

        result = download_media(extraction, selection, output_dir=tmp_path)

        assert result.primary_path == tmp_path.resolve() / "Example Video.mkv"
        assert result.files[0].container == "mkv"
        assert result.files[0].container_provenance is ContainerProvenance.CONFIRMED

    def test_multi_stream_all_compatible_retains_published_webm_suffix(
        self,
        fake_ytdlp: Any,
        tmp_path: Path,
    ) -> None:
        fake_ytdlp(
            extension="webm",
            content=b"webm-content",
            container="mkv",
            streams=(
                media_stream(0, "video", "vp9"),
                media_stream(1, "video", "vp8"),
                media_stream(2, "audio", "opus"),
                media_stream(3, "audio", "vorbis"),
            ),
        )
        fmt = MediaFormat(
            format_id="18",
            ext="webm",
            width=64,
            height=48,
            vcodec="vp9",
            acodec="opus",
        )
        extraction = make_extraction(formats=(fmt,))
        selection = select_formats_by_id(extraction.formats, "18")

        result = download_media(extraction, selection, output_dir=tmp_path)

        assert result.primary_path == tmp_path.resolve() / "Example Video.webm"
        assert result.files[0].container == "mkv"
        assert result.files[0].container_provenance is ContainerProvenance.CONFIRMED


class TestDownloadedFileContainerNormalization:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("mp4", "mp4"),
            (" MP4 ", "mp4"),
            (".mp4", "mp4"),
            ("..mkv", "mkv"),
            ("mpegts", "mpegts"),
            ("3gp", "3gp"),
            ("matroska", "matroska"),
        ],
    )
    def test_normalizes_valid_container_identifiers(
        self,
        tmp_path: Path,
        value: str,
        expected: str,
    ) -> None:
        downloaded = DownloadedFile(
            format=MediaFormat(format_id="18"),
            path=tmp_path / "media.mp4",
            size_bytes=1,
            container=value,
            container_provenance=ContainerProvenance.CONFIRMED,
        )

        assert downloaded.container == expected
        assert downloaded.container_provenance is ContainerProvenance.CONFIRMED

    @pytest.mark.parametrize(
        "value",
        [
            "",
            "   ",
            ".",
            "..",
            "...",
            "mp4.",
            "foo/bar",
            "foo\\bar",
            "../mp4",
            "mp4 mkv",
            "C:mp4",
        ],
    )
    def test_rejects_invalid_container_identifiers(
        self,
        tmp_path: Path,
        value: str,
    ) -> None:
        with pytest.raises(DownloadError, match="container"):
            DownloadedFile(
                format=MediaFormat(format_id="18"),
                path=tmp_path / "media.mp4",
                size_bytes=1,
                container=value,
                container_provenance=ContainerProvenance.CONFIRMED,
            )

    def test_invalid_container_is_rejected_for_non_confirmed_provenance(
        self,
        tmp_path: Path,
    ) -> None:
        with pytest.raises(DownloadError, match="container"):
            DownloadedFile(
                format=MediaFormat(format_id="18"),
                path=tmp_path / "media.mp4",
                size_bytes=1,
                container=".",
                container_provenance=ContainerProvenance.FALLBACK,
            )

    def test_confirmed_provenance_requires_container_label(self, tmp_path: Path) -> None:
        with pytest.raises(DownloadError, match="confirmed"):
            DownloadedFile(
                format=MediaFormat(format_id="18"),
                path=tmp_path / "media.mp4",
                size_bytes=1,
                container_provenance=ContainerProvenance.CONFIRMED,
            )


class TestContainerMetadataDrift:
    @staticmethod
    def muxed_extraction(ext: str | None, *, title: str = "Example Video") -> ExtractionResult:
        fmt = MediaFormat(
            format_id="18",
            ext=ext,
            height=720,
            vcodec="avc1",
            acodec="mp4a",
        )
        return make_extraction(formats=(fmt,), title=title)

    @staticmethod
    def record_validation_calls(
        monkeypatch: pytest.MonkeyPatch,
    ) -> list[dict[str, Any]]:
        fake_validate = downloader_module.validate_media
        calls: list[dict[str, Any]] = []

        def recording_validate(path: object, **kwargs: Any) -> Any:
            calls.append(dict(kwargs))
            return fake_validate(path, **kwargs)

        monkeypatch.setattr(downloader_module, "validate_media", recording_validate)
        return calls

    @pytest.mark.parametrize(
        ("extractor_ext", "actual_container", "expected_name"),
        [
            ("webm", "mp4", "Example Video.mp4"),
            ("mp4", "mkv", "Example Video.mkv"),
        ],
    )
    def test_extractor_container_disagreement_is_accepted_and_named_from_actual(
        self,
        fake_ytdlp: Any,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        extractor_ext: str,
        actual_container: str,
        expected_name: str,
    ) -> None:
        fake_ytdlp(
            extension=extractor_ext,
            content=b"actual-container-content",
            container=actual_container,
        )
        extraction = self.muxed_extraction(extractor_ext)
        selection = select_formats_by_id(extraction.formats, "18")
        validation_calls = self.record_validation_calls(monkeypatch)

        result = download_media(extraction, selection, output_dir=tmp_path)

        assert result.primary_path == (tmp_path.resolve() / expected_name)
        assert result.primary_path.read_bytes() == b"actual-container-content"
        assert result.files[0].container == actual_container
        assert result.files[0].container_provenance is ContainerProvenance.CONFIRMED
        assert len(validation_calls) == 1
        assert "expected_container" not in validation_calls[0]
        assert result.container_checks == (
            ContainerCheck(
                expected=extractor_ext,
                actual=actual_container,
                source=MetadataSource.FORMAT,
                outcome=MetadataOutcome.DIFFERENT,
            ),
        )
        assert set(tmp_path.resolve().iterdir()) == {result.primary_path}
        assert_no_temporary_artifacts(tmp_path.resolve())

    def test_matching_extractor_and_actual_container_remains_unchanged(
        self,
        fake_ytdlp: Any,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        fake_ytdlp(extension="mp4", container="mp4", content=b"matching-content")
        extraction = self.muxed_extraction("mp4")
        selection = select_formats_by_id(extraction.formats, "18")
        validation_calls = self.record_validation_calls(monkeypatch)

        result = download_media(extraction, selection, output_dir=tmp_path)

        assert result.primary_path == tmp_path.resolve() / "Example Video.mp4"
        assert result.primary_path.read_bytes() == b"matching-content"
        assert result.files[0].container == "mp4"
        assert result.files[0].container_provenance is ContainerProvenance.CONFIRMED
        assert "expected_container" not in validation_calls[0]
        check = result.container_checks[0]
        assert check.expected == "mp4"
        assert check.actual == "mp4"
        assert check.outcome is MetadataOutcome.MATCH
        assert check.differs is False
        assert check.unverifiable is False

    def test_mp4_video_with_extractor_m4a_is_published_as_mp4(
        self,
        fake_ytdlp: Any,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        fake_ytdlp(
            extension="m4a",
            content=b"video-content",
            container="mp4",
            layout=(True, True, "h264", "aac"),
        )
        extraction = self.muxed_extraction("m4a")
        selection = select_formats_by_id(extraction.formats, "18")
        validation_calls = self.record_validation_calls(monkeypatch)

        result = download_media(extraction, selection, output_dir=tmp_path)

        assert result.primary_path == tmp_path.resolve() / "Example Video.mp4"
        assert result.files[0].container == "mp4"
        assert result.files[0].container_provenance is ContainerProvenance.CONFIRMED
        assert "expected_container" not in validation_calls[0]

    def test_mp4_audio_only_with_extractor_m4a_retains_m4a(
        self,
        fake_ytdlp: Any,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        fake_ytdlp(
            extension="m4a",
            content=b"audio-content",
            container="mp4",
            layout=(False, True, None, "aac"),
        )
        fmt = MediaFormat(
            format_id="140",
            ext="m4a",
            vcodec="none",
            acodec="mp4a",
            abr=128,
        )
        extraction = make_extraction(formats=(fmt,))
        selection = select_formats_by_id(extraction.formats, "140")
        validation_calls = self.record_validation_calls(monkeypatch)

        result = download_media(extraction, selection, output_dir=tmp_path)

        assert result.primary_path == tmp_path.resolve() / "Example Video.m4a"
        assert result.files[0].container == "mp4"
        assert result.files[0].container_provenance is ContainerProvenance.CONFIRMED
        assert "expected_container" not in validation_calls[0]

    def test_matroska_non_webm_layout_with_extractor_webm_publishes_mkv(
        self,
        fake_ytdlp: Any,
        tmp_path: Path,
    ) -> None:
        fake_ytdlp(
            extension="webm",
            content=b"matroska-content",
            container="mkv",
            layout=(True, True, "h264", "aac"),
        )
        extraction = self.muxed_extraction("webm")
        selection = select_formats_by_id(extraction.formats, "18")

        result = download_media(extraction, selection, output_dir=tmp_path)

        assert result.primary_path == tmp_path.resolve() / "Example Video.mkv"
        assert result.files[0].container == "mkv"
        assert result.files[0].container_provenance is ContainerProvenance.CONFIRMED

    def test_webm_compatible_layout_with_extractor_webm_retains_webm(
        self,
        fake_ytdlp: Any,
        tmp_path: Path,
    ) -> None:
        fake_ytdlp(
            extension="webm",
            content=b"webm-content",
            container="mkv",
            layout=(True, True, "vp9", "opus"),
        )
        extraction = self.muxed_extraction("webm")
        selection = select_formats_by_id(extraction.formats, "18")

        result = download_media(extraction, selection, output_dir=tmp_path)

        assert result.primary_path == tmp_path.resolve() / "Example Video.webm"
        assert result.files[0].container == "mkv"
        assert result.files[0].container_provenance is ContainerProvenance.CONFIRMED

    def test_unknown_actual_container_uses_fallback_with_provenance(
        self,
        fake_ytdlp: Any,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        fake_ytdlp(
            extension="mp4",
            content=b"fallback-content",
            container="unrecognized-container",
            format_name="unrecognized-container",
        )
        extraction = self.muxed_extraction("mp4")
        selection = select_formats_by_id(extraction.formats, "18")
        validation_calls = self.record_validation_calls(monkeypatch)

        result = download_media(extraction, selection, output_dir=tmp_path)

        assert result.primary_path == tmp_path.resolve() / "Example Video.mp4"
        assert result.files[0].container is None
        assert result.files[0].container_provenance is ContainerProvenance.FALLBACK
        assert "expected_container" not in validation_calls[0]
        check = result.container_checks[0]
        assert check.expected == "mp4"
        assert check.actual == "unrecognized-container"
        assert check.outcome is MetadataOutcome.UNVERIFIABLE

    @pytest.mark.parametrize(
        ("extractor_ext", "artifact_extension", "expected_name", "has_check"),
        [
            ("mp4", "mp4", "Example Video.mp4", True),
            (None, "webm", "Example Video.webm", False),
        ],
        ids=["known-extractor-extension", "artifact-extension-fallback"],
    )
    def test_unverifiable_actual_container_keeps_safe_extension_without_fatal(
        self,
        fake_ytdlp: Any,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        extractor_ext: str | None,
        artifact_extension: str,
        expected_name: str,
        has_check: bool,
    ) -> None:
        fake_ytdlp(
            extension=artifact_extension,
            container=None,
            content=b"unverifiable-container-content",
        )
        extraction = self.muxed_extraction(extractor_ext)
        selection = select_formats_by_id(extraction.formats, "18")
        validation_calls = self.record_validation_calls(monkeypatch)

        result = download_media(extraction, selection, output_dir=tmp_path)

        assert result.primary_path == tmp_path.resolve() / expected_name
        assert result.primary_path.read_bytes() == b"unverifiable-container-content"
        assert result.files[0].container is None
        assert result.files[0].container_provenance is ContainerProvenance.FALLBACK
        assert "expected_container" not in validation_calls[0]
        if has_check:
            check = result.container_checks[0]
            assert check.expected == "mp4"
            assert check.actual is None
            assert check.outcome is MetadataOutcome.UNVERIFIABLE
            assert check.unverifiable is True
        else:
            assert result.container_checks == ()
        assert_no_temporary_artifacts(tmp_path.resolve())

    def test_validation_failure_prevents_corrected_container_publication(
        self,
        fake_ytdlp: Any,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        fake_ytdlp(extension="mp4", container="mkv")
        extraction = self.muxed_extraction("mp4")
        selection = select_formats_by_id(extraction.formats, "18")
        error = OutputValidationError("downloaded media is malformed")

        def failing_validate(path: object, **kwargs: Any) -> Any:
            raise error

        monkeypatch.setattr(downloader_module, "validate_media", failing_validate)

        with pytest.raises(OutputValidationError) as excinfo:
            download_media(extraction, selection, output_dir=tmp_path)

        assert excinfo.value is error
        assert list(tmp_path.resolve().iterdir()) == []
        assert not any(
            entry.name.startswith(".mediaforge-cli-download-") for entry in tmp_path.iterdir()
        )

    def test_publication_failure_with_corrected_suffix_cleans_up(
        self,
        fake_ytdlp: Any,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        fake_ytdlp(extension="mp4", container="mkv", content=b"corrected-content")
        extraction = self.muxed_extraction("mp4")
        selection = select_formats_by_id(extraction.formats, "18")
        calls: list[tuple[Path, Path]] = []

        def failing_replace(source: Any, destination: Any) -> None:
            calls.append((Path(source), Path(destination)))
            raise OSError(errno.EIO, "replace failed", str(destination))

        monkeypatch.setattr(downloader_module.os, "replace", failing_replace)

        with pytest.raises(DownloadError, match="publish") as excinfo:
            download_media(extraction, selection, output_dir=tmp_path)

        assert isinstance(excinfo.value.__cause__, OSError)
        assert len(calls) == 1
        assert list(tmp_path.resolve().iterdir()) == []
        assert not any(
            entry.name.startswith(".mediaforge-cli-download-") for entry in tmp_path.iterdir()
        )

    def test_corrected_suffix_preserves_collision_handling(
        self,
        fake_ytdlp: Any,
        tmp_path: Path,
    ) -> None:
        fake_ytdlp(extension="mp4", content=b"new-content", container="mkv")
        existing = tmp_path / "Example Video.mkv"
        existing.write_bytes(b"existing-content")
        extraction = self.muxed_extraction("mp4")
        selection = select_formats_by_id(extraction.formats, "18")

        result = download_media(extraction, selection, output_dir=tmp_path)

        assert result.primary_path == tmp_path.resolve() / "Example Video (1).mkv"
        assert existing.read_bytes() == b"existing-content"
        assert result.primary_path.read_bytes() == b"new-content"
        assert set(tmp_path.resolve().iterdir()) == {
            existing,
            result.primary_path,
        }
        assert_no_temporary_artifacts(tmp_path.resolve())

    def test_noop_processing_uses_corrected_container_suffix(
        self,
        fake_ytdlp: Any,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        fake_ytdlp(extension="mp4", content=b"muxed-content", container="mkv")
        extraction = self.muxed_extraction("mp4")
        selection = select_formats_by_id(extraction.formats, "18")

        result = download_media(extraction, selection, output_dir=tmp_path)
        assert result.primary_path.name == "Example Video.mkv"

        validate_calls: list[dict[str, Any]] = []

        def fake_validate(path: object, **kwargs: Any) -> SimpleNamespace:
            validate_calls.append({"path": Path(path), **kwargs})
            return SimpleNamespace(
                duration_check=None,
                stream_check=None,
                container_timeline_check=None,
                resolution_check=None,
                codec_checks=(),
                stream_presence_checks=(),
                inspection=SimpleNamespace(
                    container="mkv",
                    format_name="matroska,webm",
                ),
            )

        monkeypatch.setattr(ffmpeg_module, "validate_media", fake_validate)

        processed = ffmpeg_module.process_download(result)

        assert processed.operation == "none"
        assert processed.container == "mkv"
        assert processed.path == result.primary_path
        assert validate_calls[0]["expected_container"] == "mkv"
        assert processed.path.read_bytes() == b"muxed-content"

    def test_corrected_container_keeps_workspace_isolation_and_cleanup(
        self,
        fake_ytdlp: Any,
        tmp_path: Path,
    ) -> None:
        fake_ytdlp(extension="mp4", content=b"drifted-content", container="mkv")
        orphan_workspace = tmp_path / ".mediaforge-cli-download-orphan"
        orphan_workspace.mkdir()
        stale_file = orphan_workspace / "partial.bin"
        stale_file.write_bytes(b"stale-content")
        unrelated = tmp_path / "keep.txt"
        unrelated.write_bytes(b"keep-me")
        extraction = self.muxed_extraction("mp4")
        selection = select_formats_by_id(extraction.formats, "18")

        result = download_media(extraction, selection, output_dir=tmp_path)

        assert result.primary_path == tmp_path.resolve() / "Example Video.mkv"
        assert result.primary_path.read_bytes() == b"drifted-content"
        assert stale_file.read_bytes() == b"stale-content"
        assert unrelated.read_bytes() == b"keep-me"
        assert set(tmp_path.resolve().iterdir()) == {
            result.primary_path,
            orphan_workspace,
            unrelated,
        }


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

    @pytest.mark.parametrize("timeout", [0, -1, float("nan"), float("inf"), 10**400])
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

    def test_approximate_size_is_advisory_for_disk_preflight(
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

        result = download_media(extraction, selection, output_dir=tmp_path)

        assert result.primary_path.is_file()
        assert len(fake.instances) == 2

    def test_exact_size_remains_enforced_with_approximate_size_present(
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
            lambda path: SimpleNamespace(free=499),
        )

        with pytest.raises(DiskSpaceError, match="500 bytes") as excinfo:
            download_media(extraction, selection, output_dir=tmp_path)

        assert "1100 bytes" not in str(excinfo.value)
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

        monkeypatch.setattr(downloader_module.shutil, "disk_usage", fail_disk_usage)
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

        monkeypatch.setattr(downloader_module.shutil, "disk_usage", deny_disk_usage)

        with pytest.raises(PermissionDeniedError, match="check free disk"):
            download_media(extraction, selection, output_dir=tmp_path)
        assert fake.instances == []


class TestIntegrityVerificationAndCleanup:
    def test_rejects_missing_output_file(self, fake_ytdlp: Any, tmp_path: Path) -> None:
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

    def test_rejects_output_with_leftover_fragment_temporary_file(
        self, fake_ytdlp: Any, tmp_path: Path
    ) -> None:
        # yt-dlp leaves "<name>.part-Frag<N>.part" behind when a fragment
        # download fails after writing partial data.
        def handler(fake: Any, url: str, download: bool) -> dict[str, Any]:
            path = default_output_path(fake)
            path.write_bytes(b"truncated-data")
            Path(f"{path}.part-Frag3.part").write_bytes(b"incomplete fragment")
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
            info["requested_downloads"] = [{"format_id": "999", "filepath": str(path)}]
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
                "requested_downloads": [{"format_id": fake.options["format"]}],
            }

        fake_ytdlp(handler=handler)
        extraction = make_extraction()
        selection = select_format(extraction.formats, "720p")

        result = download_media(extraction, selection, output_dir=tmp_path)

        assert result.primary_path.name == "Example Video.mp4"
        assert result.primary_path.read_bytes() == b"data"

    def test_rejects_result_without_format_identity(self, fake_ytdlp: Any, tmp_path: Path) -> None:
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
                YtDlpDownloadError("ERROR: unable to download video data: HTTP Error 503"),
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
                YtDlpDownloadError(
                    "ERROR: [PornHub] 68d49a91dbd31: Redirection detected; "
                    "the video may be deleted or require login"
                ),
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

    def test_wraps_generic_message_in_download_error(self, fake_ytdlp: Any, tmp_path: Path) -> None:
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

    def test_redirected_source_explains_unavailable_media(
        self, fake_ytdlp: Any, tmp_path: Path
    ) -> None:
        message = (
            "[PornHub] 68d49a91dbd31: Redirection detected; "
            "the video may be deleted or require login"
        )
        error = YtDlpDownloadError(f"ERROR: {message}")

        def handler(fake: Any, url: str, download: bool) -> Any:
            raise error

        fake_ytdlp(handler=handler)
        extraction = make_extraction()
        selection = select_format(extraction.formats, "720p")

        with pytest.raises(MediaUnavailableError) as exc:
            download_media(extraction, selection, output_dir=tmp_path)

        assert message in str(exc.value)
        assert "redirected the request" in str(exc.value)
        assert not isinstance(exc.value, AuthenticationRequiredError)
        assert exc.value.__cause__ is error

    def test_classifies_errors_in_exception_chain(self, fake_ytdlp: Any, tmp_path: Path) -> None:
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


def test_failures_do_not_leave_partial_files_or_sidecars(fake_ytdlp: Any, tmp_path: Path) -> None:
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


def install_concurrent_ytdlp(
    monkeypatch: pytest.MonkeyPatch,
    handler: Any,
) -> type:
    class FakeYoutubeDL:
        instances: list[FakeYoutubeDL] = []
        lock = threading.Lock()
        extension = "mp4"

        def __init__(self, options: dict[str, Any]) -> None:
            self.options = options
            self.calls: list[tuple[str, bool]] = []
            self.entered = False
            self.exited = False
            with type(self).lock:
                type(self).instances.append(self)

        def __enter__(self) -> FakeYoutubeDL:
            self.entered = True
            return self

        def __exit__(self, *args: object) -> bool:
            self.exited = True
            return False

        def extract_info(self, url: str, download: bool = True) -> Any:
            self.calls.append((url, download))
            return handler(self, url, download)

    monkeypatch.setattr(downloader_module, "YoutubeDL", FakeYoutubeDL)
    monkeypatch.setattr(
        downloader_module,
        "find_ffprobe",
        lambda executable=None: Path("/fake/tools/ffprobe"),
    )
    monkeypatch.setattr(
        downloader_module,
        "validate_media",
        lambda *args, **kwargs: SimpleNamespace(
            duration_check=None, stream_check=None, container_timeline_check=None
        ),
    )
    return FakeYoutubeDL


def start_download_thread(
    key: str,
    function: Any,
    outcomes: dict[str, tuple[str, Any]],
    lock: threading.Lock,
) -> threading.Thread:
    def target() -> None:
        try:
            value = function()
        except BaseException as exc:
            with lock:
                outcomes[key] = ("error", exc)
        else:
            with lock:
                outcomes[key] = ("ok", value)

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    return thread


def read_child_line(
    process: subprocess.Popen[str],
    timeout: float = 30.0,
) -> str:
    stream = process.stdout
    assert stream is not None
    lines: list[str] = []

    def read() -> None:
        lines.append(stream.readline())

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    reader.join(timeout)
    assert not reader.is_alive(), "timed out waiting for child process"
    assert lines and lines[0], "child process exited before signalling"
    return lines[0].rstrip("\r\n")


def assert_no_temporary_artifacts(directory: Path) -> None:
    for entry in directory.iterdir():
        assert not entry.name.startswith(".mediaforge-cli-download-"), entry.name
        assert not entry.name.endswith((".part", ".ytdl")), entry.name


_PROCESS_DOWNLOAD_CHILD = r"""
import json
import sys
from pathlib import Path
from types import SimpleNamespace

from mediaforge_cli import downloader as downloader_module
from mediaforge_cli.extraction import ExtractionResult, MediaMetadata
from mediaforge_cli.formats import FormatSelection, MediaFormat

output_dir = Path(sys.argv[1])
content = sys.argv[2].encode("utf-8")


class FakeYoutubeDL:
    def __init__(self, options):
        self.options = options

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def extract_info(self, url, download=True):
        template = self.options["outtmpl"]["default"]
        path = Path(template.replace("%%", "%"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        print("READY", flush=True)
        sys.stdin.readline()
        format_id = self.options["format"]
        return {
            "format_id": format_id,
            "filepath": str(path),
            "requested_downloads": [
                {"format_id": format_id, "filepath": str(path)}
            ],
        }


downloader_module.YoutubeDL = FakeYoutubeDL
downloader_module.find_ffprobe = (
    lambda executable=None: Path("/fake/tools/ffprobe")
)
downloader_module.validate_media = lambda *args, **kwargs: SimpleNamespace(duration_check=None, stream_check=None, container_timeline_check=None)

fmt = MediaFormat(
    format_id="18",
    ext="mp4",
    height=720,
    vcodec="avc1",
    acodec="mp4a",
)
extraction = ExtractionResult(
    metadata=MediaMetadata(
        source_url="https://example.com/watch?v=process",
        title="Process Shared",
    ),
    formats=(fmt,),
)
result = downloader_module.download_media(
    extraction,
    FormatSelection(video=fmt),
    output_dir=output_dir,
    filename_stem="Shared",
)
print(
    json.dumps(
        {"path": str(result.primary_path), "content": content.decode("utf-8")}
    ),
    flush=True,
)
"""


class TestConcurrentDownloads:
    def test_concurrent_same_filename_allocates_distinct_outputs(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        output_dir = tmp_path / "downloads"
        output_dir.mkdir()
        extraction = make_extraction(title="Shared")
        selection = select_format(extraction.formats, "720p")
        barrier = threading.Barrier(2)
        local = threading.local()
        workspaces: dict[str, Path] = {}
        outcomes: dict[str, tuple[str, Any]] = {}
        lock = threading.Lock()

        def handler(fake: Any, url: str, download: bool) -> dict[str, Any]:
            key = local.key
            path = default_output_path(fake)
            workspaces[key] = path.parent
            path.write_bytes(local.content)
            barrier.wait(timeout=5)
            return success_info(fake, path)

        install_concurrent_ytdlp(monkeypatch, handler)
        contents = {"a": b"content-a", "b": b"content-b"}

        def run(key: str) -> DownloadResult:
            local.key = key
            local.content = contents[key]
            return download_media(
                extraction,
                selection,
                output_dir=output_dir,
                filename_stem="Shared",
            )

        threads = [
            start_download_thread(key, lambda key=key: run(key), outcomes, lock) for key in contents
        ]
        for thread in threads:
            thread.join(timeout=10)
            assert not thread.is_alive()

        assert set(outcomes) == set(contents)
        results = {}
        for key, (status, value) in outcomes.items():
            assert status == "ok", value
            results[key] = value
        paths = {key: result.primary_path for key, result in results.items()}
        assert len(set(paths.values())) == 2
        assert {path.name for path in paths.values()} == {
            "Shared.mp4",
            "Shared (1).mp4",
        }
        assert len(set(workspaces.values())) == 2
        for key, path in paths.items():
            assert path.parent == output_dir.resolve()
            assert path.read_bytes() == contents[key]
        assert set(output_dir.resolve().iterdir()) == set(paths.values())
        assert_no_temporary_artifacts(output_dir.resolve())

    def test_multiple_concurrent_auto_named_downloads(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        output_dir = tmp_path / "downloads"
        output_dir.mkdir()
        extraction = make_extraction()
        selection = select_format(extraction.formats, "720p")
        keys = ("first", "second", "third", "fourth")
        barrier = threading.Barrier(len(keys))
        local = threading.local()
        outcomes: dict[str, tuple[str, Any]] = {}
        lock = threading.Lock()
        contents = {key: f"auto-content-{index}".encode() for index, key in enumerate(keys)}

        def handler(fake: Any, url: str, download: bool) -> dict[str, Any]:
            path = default_output_path(fake)
            path.write_bytes(local.content)
            barrier.wait(timeout=5)
            return success_info(fake, path)

        install_concurrent_ytdlp(monkeypatch, handler)

        def run(key: str) -> DownloadResult:
            local.content = contents[key]
            return download_media(
                extraction,
                selection,
                output_dir=output_dir,
            )

        threads = [
            start_download_thread(key, lambda key=key: run(key), outcomes, lock) for key in keys
        ]
        for thread in threads:
            thread.join(timeout=10)
            assert not thread.is_alive()

        assert set(outcomes) == set(keys)
        paths = {}
        for key, (status, value) in outcomes.items():
            assert status == "ok", value
            paths[key] = value.primary_path
        assert len(set(paths.values())) == len(keys)
        assert all(path.name.startswith("Example Video") for path in paths.values())
        for key, path in paths.items():
            assert path.read_bytes() == contents[key]
        assert set(output_dir.resolve().iterdir()) == set(paths.values())
        assert_no_temporary_artifacts(output_dir.resolve())

    def test_concurrent_different_filenames_same_directory(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        output_dir = tmp_path / "downloads"
        output_dir.mkdir()
        extraction = make_extraction(title="Different")
        selection = select_format(extraction.formats, "720p")
        stems = {"a": "Alpha", "b": "Beta"}
        contents = {"a": b"alpha-bytes", "b": b"beta-bytes"}
        barrier = threading.Barrier(2)
        local = threading.local()
        outcomes: dict[str, tuple[str, Any]] = {}
        lock = threading.Lock()

        def handler(fake: Any, url: str, download: bool) -> dict[str, Any]:
            path = default_output_path(fake)
            path.write_bytes(local.content)
            barrier.wait(timeout=5)
            return success_info(fake, path)

        install_concurrent_ytdlp(monkeypatch, handler)

        def run(key: str) -> DownloadResult:
            local.content = contents[key]
            return download_media(
                extraction,
                selection,
                output_dir=output_dir,
                filename_stem=stems[key],
            )

        threads = [
            start_download_thread(key, lambda key=key: run(key), outcomes, lock) for key in stems
        ]
        for thread in threads:
            thread.join(timeout=10)
            assert not thread.is_alive()

        paths = {}
        for key, (status, value) in outcomes.items():
            assert status == "ok", value
            paths[key] = value.primary_path
        assert {path.name for path in paths.values()} == {
            "Alpha.mp4",
            "Beta.mp4",
        }
        for key, path in paths.items():
            assert path.read_bytes() == contents[key]
        assert set(output_dir.resolve().iterdir()) == set(paths.values())
        assert_no_temporary_artifacts(output_dir.resolve())

    def test_concurrent_downloads_preserve_existing_destination_files(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        output_dir = tmp_path / "downloads"
        output_dir.mkdir()
        existing = output_dir / "Shared.mp4"
        existing.write_bytes(b"existing-content")
        extraction = make_extraction(title="Shared")
        selection = select_format(extraction.formats, "720p")
        barrier = threading.Barrier(2)
        local = threading.local()
        outcomes: dict[str, tuple[str, Any]] = {}
        lock = threading.Lock()
        contents = {"a": b"new-a", "b": b"new-b"}

        def handler(fake: Any, url: str, download: bool) -> dict[str, Any]:
            path = default_output_path(fake)
            path.write_bytes(local.content)
            barrier.wait(timeout=5)
            return success_info(fake, path)

        install_concurrent_ytdlp(monkeypatch, handler)

        def run(key: str) -> DownloadResult:
            local.content = contents[key]
            return download_media(
                extraction,
                selection,
                output_dir=output_dir,
                filename_stem="Shared",
            )

        threads = [
            start_download_thread(key, lambda key=key: run(key), outcomes, lock) for key in contents
        ]
        for thread in threads:
            thread.join(timeout=10)
            assert not thread.is_alive()

        paths = {}
        for key, (status, value) in outcomes.items():
            assert status == "ok", value
            paths[key] = value.primary_path
        assert {path.name for path in paths.values()} == {
            "Shared (1).mp4",
            "Shared (2).mp4",
        }
        assert existing.read_bytes() == b"existing-content"
        for key, path in paths.items():
            assert path.read_bytes() == contents[key]
        assert set(output_dir.resolve().iterdir()) == {
            existing,
            *paths.values(),
        }
        assert_no_temporary_artifacts(output_dir.resolve())

    def test_failed_cleanup_preserves_active_operation_workspace(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        output_dir = tmp_path / "downloads"
        output_dir.mkdir()
        extraction = make_extraction(title="Shared")
        selection = select_format(extraction.formats, "720p")
        failure_ready = threading.Event()
        success_ready = threading.Event()
        continue_success = threading.Event()
        local = threading.local()
        workspaces: dict[str, Path] = {}
        outcomes: dict[str, tuple[str, Any]] = {}
        lock = threading.Lock()
        failure_error = YtDlpDownloadError("ERROR: network connection reset")

        def handler(fake: Any, url: str, download: bool) -> dict[str, Any]:
            key = local.key
            path = default_output_path(fake)
            workspaces[key] = path.parent
            path.write_bytes(local.content)
            if key == "failure":
                failure_ready.set()
                assert success_ready.wait(timeout=5)
                raise failure_error
            success_ready.set()
            assert failure_ready.wait(timeout=5)
            assert continue_success.wait(timeout=5)
            return success_info(fake, path)

        install_concurrent_ytdlp(monkeypatch, handler)

        def run(key: str, content: bytes) -> DownloadResult:
            local.key = key
            local.content = content
            return download_media(
                extraction,
                selection,
                output_dir=output_dir,
                filename_stem="Shared",
            )

        failure_thread = start_download_thread(
            "failure",
            lambda: run("failure", b"failure-content"),
            outcomes,
            lock,
        )
        success_thread = start_download_thread(
            "success",
            lambda: run("success", b"success-content"),
            outcomes,
            lock,
        )
        assert failure_ready.wait(timeout=5)
        assert success_ready.wait(timeout=5)
        failure_thread.join(timeout=10)
        assert not failure_thread.is_alive()

        status, error = outcomes["failure"]
        assert status == "error"
        assert isinstance(error, NetworkError)
        assert not workspaces["failure"].exists()
        assert workspaces["success"].exists()
        assert list(output_dir.resolve().iterdir()) == [workspaces["success"].parent]

        continue_success.set()
        success_thread.join(timeout=10)
        assert not success_thread.is_alive()
        status, result = outcomes["success"]
        assert status == "ok", result
        assert result.primary_path.name == "Shared.mp4"
        assert result.primary_path.read_bytes() == b"success-content"
        assert set(output_dir.resolve().iterdir()) == {result.primary_path}
        assert_no_temporary_artifacts(output_dir.resolve())

    def test_final_output_is_not_visible_until_download_completes(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        output_dir = tmp_path / "downloads"
        output_dir.mkdir()
        extraction = make_extraction(title="Shared")
        selection = select_format(extraction.formats, "720p")
        started = threading.Event()
        release = threading.Event()
        workspaces: dict[str, Path] = {}
        outcomes: dict[str, tuple[str, Any]] = {}
        lock = threading.Lock()

        def handler(fake: Any, url: str, download: bool) -> dict[str, Any]:
            path = default_output_path(fake)
            workspaces["only"] = path.parent
            path.write_bytes(b"final-content")
            started.set()
            assert release.wait(timeout=5)
            return success_info(fake, path)

        install_concurrent_ytdlp(monkeypatch, handler)

        def run() -> DownloadResult:
            return download_media(
                extraction,
                selection,
                output_dir=output_dir,
                filename_stem="Shared",
            )

        thread = start_download_thread("only", run, outcomes, lock)
        assert started.wait(timeout=5)
        root_workspace = workspaces["only"].parent
        assert list(output_dir.resolve().iterdir()) == [root_workspace]
        assert not (output_dir.resolve() / "Shared.mp4").exists()

        release.set()
        thread.join(timeout=10)
        assert not thread.is_alive()
        status, result = outcomes["only"]
        assert status == "ok", result
        assert result.primary_path.read_bytes() == b"final-content"
        assert set(output_dir.resolve().iterdir()) == {result.primary_path}
        assert_no_temporary_artifacts(output_dir.resolve())

    def test_failed_download_can_be_retried_with_same_filename(
        self,
        fake_ytdlp: Any,
        tmp_path: Path,
    ) -> None:
        calls: list[int] = []

        def handler(fake: Any, url: str, download: bool) -> dict[str, Any]:
            path = default_output_path(fake)
            path.write_bytes(b"partial" if not calls else b"retry-success")
            calls.append(1)
            if len(calls) == 1:
                raise YtDlpDownloadError("ERROR: network connection reset")
            return success_info(fake, path)

        fake_ytdlp(handler=handler)
        extraction = make_extraction()
        selection = select_format(extraction.formats, "720p")

        with pytest.raises(NetworkError):
            download_media(
                extraction,
                selection,
                output_dir=tmp_path,
                filename_stem="Retry",
            )
        assert list(tmp_path.iterdir()) == []

        result = download_media(
            extraction,
            selection,
            output_dir=tmp_path,
            filename_stem="Retry",
        )

        assert result.primary_path.name == "Retry.mp4"
        assert result.primary_path.read_bytes() == b"retry-success"
        assert set(tmp_path.resolve().iterdir()) == {result.primary_path}
        assert_no_temporary_artifacts(tmp_path.resolve())

    def test_preexisting_orphan_workspace_is_not_deleted(
        self,
        fake_ytdlp: Any,
        tmp_path: Path,
    ) -> None:
        stale_workspace = tmp_path / ".mediaforge-cli-download-orphan"
        stale_workspace.mkdir()
        stale_file = stale_workspace / "partial.bin"
        stale_file.write_bytes(b"stale-workspace-content")
        fake_ytdlp()
        extraction = make_extraction()
        selection = select_format(extraction.formats, "720p")

        result = download_media(extraction, selection, output_dir=tmp_path)

        assert result.primary_path.name == "Example Video.mp4"
        assert result.primary_path.read_bytes() == b"downloaded media bytes"
        assert stale_file.read_bytes() == b"stale-workspace-content"
        assert set(tmp_path.resolve().iterdir()) == {
            result.primary_path,
            stale_workspace,
        }


class TestDownloadConcurrencyFailureHandling:
    def test_publication_failure_rolls_back_only_owned_outputs(
        self,
        fake_ytdlp: Any,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        fake_ytdlp()
        extraction = make_extraction()
        selection = select_format(extraction.formats, "1080p")
        real_replace = downloader_module.os.replace
        calls: list[tuple[Path, Path]] = []

        def failing_replace(source: Any, destination: Any) -> None:
            calls.append((Path(source), Path(destination)))
            if len(calls) == 2:
                raise OSError(errno.EIO, "replace failed", str(destination))
            real_replace(source, destination)

        monkeypatch.setattr(downloader_module.os, "replace", failing_replace)

        with pytest.raises(DownloadError, match="publish") as excinfo:
            download_media(extraction, selection, output_dir=tmp_path)

        assert isinstance(excinfo.value.__cause__, OSError)
        assert list(tmp_path.iterdir()) == []
        assert len(calls) == 2

    def test_cleanup_failure_preserves_original_failure_with_note(
        self,
        fake_ytdlp: Any,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        original = YtDlpDownloadError("ERROR: network connection reset")

        def handler(fake: Any, url: str, download: bool) -> Any:
            path = default_output_path(fake)
            path.write_bytes(b"partial")
            raise original

        fake_ytdlp(handler=handler)
        cleanup_error = PermissionError(errno.EACCES, "cleanup denied")

        def failing_rmtree(path: Any, *args: Any, **kwargs: Any) -> None:
            raise cleanup_error

        monkeypatch.setattr(downloader_module.shutil, "rmtree", failing_rmtree)
        extraction = make_extraction()
        selection = select_format(extraction.formats, "720p")

        with pytest.raises(NetworkError) as excinfo:
            download_media(extraction, selection, output_dir=tmp_path)

        assert excinfo.value.__cause__ is original
        notes = getattr(excinfo.value, "__notes__", ())
        assert any("cleanup" in note.lower() for note in notes)
        entries = list(tmp_path.iterdir())
        assert len(entries) == 1
        assert entries[0].is_dir()
        assert entries[0].name.startswith(".mediaforge-cli-download-")

    def test_success_cleanup_failure_is_reported_without_losing_output(
        self,
        fake_ytdlp: Any,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        fake_ytdlp(content=b"published-content")
        cleanup_error = PermissionError(errno.EACCES, "workspace cleanup denied")

        def failing_rmtree(path: Any, *args: Any, **kwargs: Any) -> None:
            raise cleanup_error

        monkeypatch.setattr(downloader_module.shutil, "rmtree", failing_rmtree)
        extraction = make_extraction()
        selection = select_format(extraction.formats, "720p")

        with pytest.raises(DownloadError, match="workspace cleanup failed") as excinfo:
            download_media(extraction, selection, output_dir=tmp_path)

        assert excinfo.value.__cause__ is cleanup_error
        final = tmp_path.resolve() / "Example Video.mp4"
        assert final.read_bytes() == b"published-content"
        entries = list(tmp_path.resolve().iterdir())
        assert final in entries
        assert len(entries) == 2
        workspace = next(entry for entry in entries if entry != final)
        assert workspace.is_dir()
        assert workspace.name.startswith(".mediaforge-cli-download-")

    def test_system_exit_cleans_workspace_and_propagates(
        self,
        fake_ytdlp: Any,
        tmp_path: Path,
    ) -> None:
        def handler(fake: Any, url: str, download: bool) -> Any:
            path = default_output_path(fake)
            path.write_bytes(b"partial")
            raise SystemExit(7)

        fake_ytdlp(handler=handler)
        extraction = make_extraction()
        selection = select_format(extraction.formats, "720p")

        with pytest.raises(SystemExit) as excinfo:
            download_media(extraction, selection, output_dir=tmp_path)

        assert excinfo.value.code == 7
        assert list(tmp_path.iterdir()) == []


def test_concurrent_download_processes_publish_distinct_outputs(
    tmp_path: Path,
) -> None:
    output_dir = tmp_path / "downloads"
    output_dir.mkdir()
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    processes: list[tuple[subprocess.Popen[str], str]] = []
    try:
        for content in ("process-a", "process-b"):
            process = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    _PROCESS_DOWNLOAD_CHILD,
                    str(output_dir),
                    content,
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
            )
            processes.append((process, content))
        for process, _ in processes:
            assert read_child_line(process) == "READY"
        entries = list(output_dir.resolve().iterdir())
        assert len(entries) == 2
        assert all(
            entry.is_dir() and entry.name.startswith(".mediaforge-cli-download-")
            for entry in entries
        )
        assert not any(entry.name.startswith("Shared") for entry in entries)
        for process, _ in processes:
            assert process.stdin is not None
            process.stdin.write("go\n")
            process.stdin.flush()
        published: list[tuple[Path, bytes]] = []
        for process, content in processes:
            line = read_child_line(process)
            payload = json.loads(line)
            path = Path(payload["path"])
            assert payload["content"] == content
            assert process.stdin is not None
            process.stdin.close()
            returncode = process.wait(timeout=30)
            stderr = process.stderr.read() if process.stderr is not None else ""
            assert returncode == 0, stderr
            assert stderr == ""
            published.append((path, content.encode("utf-8")))
    finally:
        for process, _ in processes:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=10)

    assert {path.name for path, _ in published} == {
        "Shared.mp4",
        "Shared (1).mp4",
    }
    assert len({path for path, _ in published}) == 2
    for path, content in published:
        assert path.parent == output_dir.resolve()
        assert path.read_bytes() == content
    assert set(output_dir.resolve().iterdir()) == {path for path, _ in published}
    assert_no_temporary_artifacts(output_dir.resolve())


class TestDurationReferenceProvenance:
    def test_format_duration_is_approximate_even_when_present(self) -> None:
        fmt = MediaFormat(format_id="hls-365", ext="mp4", duration=42.0)
        extraction = make_extraction(formats=(fmt,))

        expectations = downloader_module._format_validation_expectations(
            extraction.metadata,
            fmt,
        )

        reference = expectations["duration_reference"]
        assert isinstance(reference, DurationReference)
        assert reference.seconds == 42.0
        assert reference.source is DurationSource.FORMAT
        assert reference.exactness is DurationExactness.APPROXIMATE

    def test_webpage_duration_is_approximate_when_format_has_none(self) -> None:
        fmt = MediaFormat(format_id="18", ext="mp4")
        extraction = make_extraction(formats=(fmt,))

        expectations = downloader_module._format_validation_expectations(
            extraction.metadata,
            fmt,
        )

        reference = expectations["duration_reference"]
        assert isinstance(reference, DurationReference)
        assert reference.seconds == 123.5
        assert reference.source is DurationSource.WEBPAGE
        assert reference.exactness is DurationExactness.APPROXIMATE

    def test_no_duration_produces_no_reference(self) -> None:
        fmt = MediaFormat(format_id="18", ext="mp4")
        metadata = MediaMetadata(source_url=VALID_URL, title="No duration")

        expectations = downloader_module._format_validation_expectations(metadata, fmt)

        assert "duration_reference" not in expectations
