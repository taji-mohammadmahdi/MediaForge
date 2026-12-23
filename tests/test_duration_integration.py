"""Integration coverage for provenance-aware duration validation.

These tests use real FFmpeg/FFprobe media, real yt-dlp, and a loopback HTTP
fixture. They prove that the reported incident -- a site reporting 569 s for
572.3 s of complete media -- is accepted while genuinely truncated or
structurally inconsistent media is still rejected. No external network access
is used.
"""

from __future__ import annotations

import http.server
import shutil
import socket
import subprocess
import threading
import urllib.parse
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from rich.console import Console

from mediaforge_cli import _network
from mediaforge_cli import ffmpeg as ffmpeg_module
from mediaforge_cli.cli import download as download_command
from mediaforge_cli.cli import process as process_command
from mediaforge_cli.downloader import (
    DownloadedFile,
    DownloadResult,
    download_media,
)
from mediaforge_cli.duration import (
    ContainerTimelineCheck,
    ContainerTimelineOutcome,
    DurationCheck,
    DurationExactness,
    DurationOutcome,
    DurationReference,
    DurationSource,
    StreamDurationCheck,
    StreamDurationOutcome,
)
from mediaforge_cli.errors import MediaCompletenessError, MediaForgeError
from mediaforge_cli.extraction import ExtractionResult, MediaMetadata, extract_media
from mediaforge_cli.ffmpeg import (
    ProcessedMedia,
    merge_video_audio,
    process_download,
    remux_media,
)
from mediaforge_cli.formats import FormatSelection, MediaFormat, select_formats_by_id
from mediaforge_cli.validation import (
    CodecCheck,
    MetadataOutcome,
    MetadataSource,
    ResolutionCheck,
    StreamPresenceCheck,
    inspect_media,
    validate_media,
)

FFMPEG_PATH = shutil.which("ffmpeg")
FFPROBE_PATH = shutil.which("ffprobe")

requires_real_ffmpeg = pytest.mark.skipif(
    FFMPEG_PATH is None or FFPROBE_PATH is None,
    reason="FFmpeg and FFprobe are required for duration integration tests",
)

_SEGMENT_SECONDS = 2
_SEGMENT_COUNT = 4
_MANIFEST_SECONDS = _SEGMENT_SECONDS * _SEGMENT_COUNT
_PLAYLIST_NAME = "media.m3u8"
_TEST_PATH_ROOT = Path(__file__).resolve().parent


def _run_ffmpeg(
    arguments: list[str],
    *,
    timeout: float = 60.0,
    cwd: Path | None = None,
) -> None:
    assert FFMPEG_PATH is not None
    completed = subprocess.run(
        [FFMPEG_PATH, "-hide_banner", "-loglevel", "error", "-nostdin", "-y", *arguments],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=timeout,
        cwd=cwd,
    )
    assert completed.returncode == 0, completed.stderr


@pytest.fixture(scope="module")
def hls_files(tmp_path_factory: pytest.TempPathFactory) -> dict[str, bytes]:
    """A four-segment fMP4 HLS rendition totalling eight seconds."""
    if FFMPEG_PATH is None or FFPROBE_PATH is None:
        pytest.skip("FFmpeg and FFprobe are required")
    root = tmp_path_factory.mktemp("duration-hls")
    _run_ffmpeg(
        [
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=size=64x48:rate=10:duration={_MANIFEST_SECONDS}",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:sample_rate=44100:duration={_MANIFEST_SECONDS}",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-g",
            "20",
            "-keyint_min",
            "20",
            "-sc_threshold",
            "0",
            "-c:a",
            "aac",
            "-b:a",
            "64k",
            "-f",
            "hls",
            "-hls_time",
            str(_SEGMENT_SECONDS),
            "-hls_playlist_type",
            "vod",
            "-hls_segment_type",
            "fmp4",
            "-hls_fmp4_init_filename",
            "init.mp4",
            "-hls_segment_filename",
            "seg%d.m4s",
            "-hls_list_size",
            "0",
            _PLAYLIST_NAME,
        ],
        cwd=root,
    )
    files: dict[str, bytes] = {"init.mp4": (root / "init.mp4").read_bytes()}
    for index in range(_SEGMENT_COUNT):
        files[f"seg{index}.m4s"] = (root / f"seg{index}.m4s").read_bytes()
    files[_PLAYLIST_NAME] = (root / _PLAYLIST_NAME).read_bytes()
    return files


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:
        server: _Server = self.server  # type: ignore[assignment]
        name = urllib.parse.urlsplit(self.path).path.rsplit("/", 1)[-1]
        with server.lock:
            server.hits.append(name)
        if name == _PLAYLIST_NAME and server.missing_playlist_entries:
            self._send(self._playlist(server.missing_playlist_entries))
            return
        body = server.files.get(name)
        if body is None or name in server.unavailable:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self._send(body)

    def _playlist(self, omitted: frozenset[str]) -> bytes:
        lines = [
            "#EXTM3U",
            "#EXT-X-VERSION:7",
            f"#EXT-X-TARGETDURATION:{_SEGMENT_SECONDS}",
            "#EXT-X-PLAYLIST-TYPE:VOD",
            '#EXT-X-MAP:URI="init.mp4"',
        ]
        for index in range(_SEGMENT_COUNT):
            lines.append(f"#EXTINF:{_SEGMENT_SECONDS}.000000,")
            lines.append(f"seg{index}.m4s")
        lines.append("#EXT-X-ENDLIST")
        return ("\n".join(lines) + "\n").encode()

    def _send(self, body: bytes) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, *_args: Any) -> None:
        pass


class _Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        files: Mapping[str, bytes],
        *,
        unavailable: frozenset[str] = frozenset(),
        missing_playlist_entries: bool = False,
    ) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.files = dict(files)
        self.unavailable = unavailable
        self.missing_playlist_entries = missing_playlist_entries
        self.hits: list[str] = []
        self.lock = threading.Lock()


@contextmanager
def _serving(
    files: Mapping[str, bytes],
    *,
    unavailable: frozenset[str] = frozenset(),
) -> Iterator[int]:
    server = _Server(files, unavailable=unavailable)
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.05},
        daemon=True,
    )
    thread.start()
    try:
        yield server.server_address[1]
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


def _allow_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    original = _network.is_restricted_address

    def classify(address: Any) -> bool:
        if str(address) == "127.0.0.1":
            return False
        return original(address)

    monkeypatch.setattr(_network, "is_restricted_address", classify)


def _install_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    original = socket.getaddrinfo

    def fake_getaddrinfo(host: str, port: Any, *args: Any, **kwargs: Any) -> list[Any]:
        if host == "public.test":
            return original("127.0.0.1", port, *args, **kwargs)
        return original(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)


def _extraction_with_claimed_duration(
    monkeypatch: pytest.MonkeyPatch,
    port: int,
    claimed: float | None,
) -> tuple[ExtractionResult, Any]:
    _allow_loopback(monkeypatch)
    _install_dns(monkeypatch)
    extraction = extract_media(f"http://public.test:{port}/{_PLAYLIST_NAME}", socket_timeout=2.0)
    if claimed is not None:
        metadata = replace(extraction.metadata, duration=claimed)
        extraction = ExtractionResult(metadata=metadata, formats=extraction.formats)
    # A bare media playlist exposes a single unlabelled format.
    assert len(extraction.formats) == 1
    selection = select_formats_by_id(extraction.formats, extraction.formats[0].format_id)
    return extraction, selection


def _assert_no_artifacts(directory: Path) -> None:
    assert list(directory.iterdir()) == []
    leftovers = [
        path
        for path in directory.parent.rglob("*")
        if ".part" in path.name or ".mediaforge-cli-download-" in path.name
    ]
    assert leftovers == []


@requires_real_ffmpeg
class TestIncidentRegression:
    def test_site_duration_shorter_than_media_is_accepted(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        hls_files: dict[str, bytes],
    ) -> None:
        reference_dir = tmp_path / "reference"
        with _serving(hls_files) as port:
            extraction, selection = _extraction_with_claimed_duration(monkeypatch, port, None)
            reference = download_media(
                extraction,
                selection,
                output_dir=reference_dir,
                socket_timeout=2.0,
            )

        output_dir = tmp_path / "downloads"
        with _serving(hls_files) as port:
            extraction, selection = _extraction_with_claimed_duration(
                monkeypatch, port, _MANIFEST_SECONDS - 3.0
            )
            assert extraction.metadata.duration == pytest.approx(_MANIFEST_SECONDS - 3.0)
            result = download_media(
                extraction,
                selection,
                output_dir=output_dir,
                socket_timeout=2.0,
            )

        assert result.completed is True
        assert len(result.duration_checks) == 1
        check = result.duration_checks[0]
        assert check.source is DurationSource.WEBPAGE
        assert check.exactness is DurationExactness.APPROXIMATE
        assert check.outcome is DurationOutcome.ACCEPTED_METADATA_DRIFT
        assert check.drifted is True
        assert check.difference is not None and check.difference > 1.0
        assert len(result.container_timeline_checks) == 1
        timeline = result.container_timeline_checks[0]
        assert timeline.container_duration > 0
        assert timeline.timeline_span > 0
        assert timeline.tolerance > 0

        output = result.primary_path
        info = inspect_media(output)
        assert info.has_video is True
        assert info.has_audio is True
        # The published media is exactly what an unmodified download produces.
        assert output.read_bytes() == reference.primary_path.read_bytes()
        assert {entry.name for entry in output_dir.iterdir()} == {output.name}

    def test_site_duration_longer_than_media_is_accepted_with_drift(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        hls_files: dict[str, bytes],
    ) -> None:
        output_dir = tmp_path / "downloads"
        with _serving(hls_files) as port:
            extraction, selection = _extraction_with_claimed_duration(
                monkeypatch, port, _MANIFEST_SECONDS + 5.0
            )
            result = download_media(
                extraction,
                selection,
                output_dir=output_dir,
                socket_timeout=2.0,
            )

        assert result.completed is True
        assert len(result.duration_checks) == 1
        check = result.duration_checks[0]
        assert check.outcome is DurationOutcome.ACCEPTED_METADATA_DRIFT
        assert check.difference == pytest.approx(-5.0, abs=0.2)
        output = result.primary_path
        assert output.is_file()
        assert {entry.name for entry in output_dir.iterdir()} == {output.name}
        info = inspect_media(output)
        assert info.has_video is True
        assert info.has_audio is True


@requires_real_ffmpeg
class TestStrictDurationDriftDownload:
    @pytest.mark.parametrize(
        ("claimed", "expected_detail"),
        [
            (_MANIFEST_SECONDS - 3.0, "longer than the reference"),
            (_MANIFEST_SECONDS + 5.0, "shorter than the reference"),
        ],
        ids=["claimed-shorter", "claimed-longer"],
    )
    def test_strict_duration_drift_fails_hls_download_without_publishing(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        hls_files: dict[str, bytes],
        claimed: float,
        expected_detail: str,
    ) -> None:
        output_dir = tmp_path / "downloads"
        with _serving(hls_files) as port:
            extraction, selection = _extraction_with_claimed_duration(monkeypatch, port, claimed)
            with pytest.raises(MediaForgeError) as excinfo:
                download_media(
                    extraction,
                    selection,
                    output_dir=output_dir,
                    socket_timeout=2.0,
                    strict_duration_drift=True,
                )

        message = str(excinfo.value)
        assert "duration mismatch" in message
        assert expected_detail in message
        assert "webpage reference" in message
        assert "tolerance" in message
        _assert_no_artifacts(output_dir)


@requires_real_ffmpeg
class TestTruncationStillRejected:
    def test_missing_final_segment_is_rejected(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        hls_files: dict[str, bytes],
    ) -> None:
        output_dir = tmp_path / "downloads"
        with _serving(hls_files, unavailable=frozenset({f"seg{_SEGMENT_COUNT - 1}.m4s"})) as port:
            extraction, selection = _extraction_with_claimed_duration(monkeypatch, port, None)
            with pytest.raises(MediaForgeError) as excinfo:
                download_media(
                    extraction,
                    selection,
                    output_dir=output_dir,
                    socket_timeout=2.0,
                )

        message = str(excinfo.value)
        assert "Giving up after 10 retries" in message
        assert "404" in message
        _assert_no_artifacts(output_dir)

    def test_missing_middle_segment_is_rejected(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        hls_files: dict[str, bytes],
    ) -> None:
        output_dir = tmp_path / "downloads"
        with _serving(hls_files, unavailable=frozenset({"seg1.m4s"})) as port:
            extraction, selection = _extraction_with_claimed_duration(monkeypatch, port, None)
            with pytest.raises(MediaForgeError) as excinfo:
                download_media(
                    extraction,
                    selection,
                    output_dir=output_dir,
                    socket_timeout=2.0,
                )

        message = str(excinfo.value)
        assert "Giving up after 10 retries" in message
        assert "404" in message
        _assert_no_artifacts(output_dir)

    def test_short_media_against_approximate_reference_is_accepted_by_default(
        self,
        tmp_path: Path,
        hls_files: dict[str, bytes],
    ) -> None:
        # A shorter file against an approximate webpage reference is accepted
        # and reported as drift by default; strict mode may reject it.
        init = hls_files["init.mp4"]
        segments = [hls_files[f"seg{index}.m4s"] for index in range(_SEGMENT_COUNT)]
        truncated = tmp_path / "truncated.mp4"
        truncated.write_bytes(init + b"".join(segments[:-1]))

        result = validate_media(
            truncated,
            duration_reference=DurationReference(
                _MANIFEST_SECONDS, DurationSource.WEBPAGE, DurationExactness.APPROXIMATE
            ),
        )

        check = result.duration_check
        assert check is not None
        assert check.outcome is DurationOutcome.ACCEPTED_METADATA_DRIFT
        assert check.difference == pytest.approx(-2.0, abs=0.2)
        with pytest.raises(MediaForgeError, match="shorter than the reference"):
            validate_media(
                truncated,
                duration_reference=DurationReference(
                    _MANIFEST_SECONDS, DurationSource.WEBPAGE, DurationExactness.APPROXIMATE
                ),
                strict_duration_drift=True,
            )


def _make_unequal_merge_inputs(root: Path) -> tuple[Path, Path]:
    video = root / "video.mp4"
    audio = root / "audio.m4a"
    _run_ffmpeg(
        [
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=64x48:rate=10:duration=4",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-an",
            str(video),
        ]
    )
    _run_ffmpeg(
        [
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=44100:duration=6",
            "-c:a",
            "aac",
            "-b:a",
            "64k",
            str(audio),
        ]
    )
    return video, audio


def _make_muxed_mp4(path: Path, *, seconds: float = 4.0) -> Path:
    _run_ffmpeg(
        [
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=size=64x48:rate=10:duration={seconds:g}",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:sample_rate=44100:duration={seconds:g}",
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
            "-movflags",
            "+faststart",
            str(path),
        ]
    )
    return path


def _make_noop_download(
    root: Path,
    *,
    claimed_duration: float | None,
    format_duration: float | None,
    duration_references: tuple[DurationReference, ...] = (),
    media: Path | None = None,
) -> tuple[DownloadResult, Path, float]:
    if media is None:
        media = _make_muxed_mp4(root / "movie.mp4")
    info = inspect_media(media)
    assert info.duration is not None
    fmt = MediaFormat(format_id="18", ext="mp4", duration=format_duration)
    metadata = MediaMetadata(
        source_url="https://example.com/watch?v=abc123",
        title="Example Video",
        id="abc123",
        duration=claimed_duration,
    )
    result = DownloadResult(
        metadata=metadata,
        selection=FormatSelection(video=fmt),
        output_dir=root.resolve(),
        files=(
            DownloadedFile(
                format=fmt,
                path=media,
                size_bytes=media.stat().st_size,
            ),
        ),
        duration_references=duration_references,
    )
    return result, media, info.duration


@requires_real_ffmpeg
class TestRealMediaConsistency:
    def test_complete_hls_concatenation_passes_every_check(
        self, tmp_path: Path, hls_files: dict[str, bytes]
    ) -> None:
        init = hls_files["init.mp4"]
        segments = [hls_files[f"seg{index}.m4s"] for index in range(_SEGMENT_COUNT)]
        media = tmp_path / "complete.mp4"
        media.write_bytes(init + b"".join(segments))

        info = inspect_media(media)
        assert info.duration is not None
        video = info.video_streams[0]
        audio = info.audio_streams[0]
        assert video.duration is not None and audio.duration is not None
        assert video.duration == pytest.approx(_MANIFEST_SECONDS, abs=0.5)
        assert audio.duration > 0
        assert video.start_time is not None
        assert info.duration == pytest.approx(video.start_time + video.duration, abs=0.5)

        result = validate_media(
            media,
            duration_reference=DurationReference(
                _MANIFEST_SECONDS, DurationSource.WEBPAGE, DurationExactness.APPROXIMATE
            ),
        )
        assert result.duration_check is not None
        assert result.duration_check.outcome is DurationOutcome.MATCH

    def test_audio_video_mismatch_is_diagnostic_by_default(self, tmp_path: Path) -> None:
        mismatched = tmp_path / "mismatch.mp4"
        _run_ffmpeg(
            [
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=64x48:rate=10:duration=3",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:sample_rate=44100:duration=8",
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
                str(mismatched),
            ]
        )

        result = validate_media(mismatched)
        assert result.stream_check is not None
        assert result.stream_check.outcome is StreamDurationOutcome.DIFFERENT
        with pytest.raises(MediaForgeError, match="audio and video durations disagree"):
            validate_media(mismatched, strict_stream_durations=True)

    def test_legitimate_audio_tail_is_accepted(self, tmp_path: Path) -> None:
        tail = tmp_path / "tail.mp4"
        _run_ffmpeg(
            [
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=64x48:rate=10:duration=5",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:sample_rate=44100:duration=9",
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
                str(tail),
            ]
        )

        result = validate_media(tail)

        assert result.stream_check is not None
        assert result.stream_check.outcome is StreamDurationOutcome.DIFFERENT
        assert result.stream_check.video_duration == pytest.approx(5.0, abs=0.1)
        assert result.stream_check.audio_duration == pytest.approx(9.0, abs=0.1)
        with pytest.raises(MediaForgeError, match="audio and video durations disagree"):
            validate_media(tail, strict_stream_durations=True)

    def test_short_commentary_track_does_not_stand_in_for_main_audio(self, tmp_path: Path) -> None:
        multi = tmp_path / "multi.mp4"
        _run_ffmpeg(
            [
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=64x48:rate=10:duration=10",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:sample_rate=44100:duration=3",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=880:sample_rate=44100:duration=10",
                "-map",
                "0:v",
                "-map",
                "1:a",
                "-map",
                "2:a",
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
                str(multi),
            ]
        )

        result = validate_media(multi)

        assert result.stream_check is not None
        assert result.stream_check.outcome is StreamDurationOutcome.MATCH
        assert result.stream_check.audio_stream_count == 2
        assert result.stream_check.audio_duration == pytest.approx(10.0, abs=0.1)

    def test_unequal_length_merge_inputs_publish_by_default(self, tmp_path: Path) -> None:
        video, audio = _make_unequal_merge_inputs(tmp_path)
        output_dir = tmp_path / "output"

        processed = merge_video_audio(video, audio, output_dir=output_dir)

        assert processed.operation == "merge"
        assert processed.path.is_file()
        assert processed.stream_check is not None
        assert processed.stream_check.outcome is StreamDurationOutcome.DIFFERENT
        assert processed.container_timeline_check is not None
        assert processed.stream_check.audio_duration == pytest.approx(6.0, abs=0.1)
        info = inspect_media(processed.path)
        assert info.has_video is True
        assert info.has_audio is True
        assert {entry.name for entry in output_dir.iterdir()} == {processed.path.name}

    def test_unequal_length_merge_inputs_rejected_only_in_strict_mode(self, tmp_path: Path) -> None:
        video, audio = _make_unequal_merge_inputs(tmp_path)
        output_dir = tmp_path / "output"

        with pytest.raises(MediaForgeError, match="audio and video durations disagree"):
            merge_video_audio(
                video,
                audio,
                output_dir=output_dir,
                strict_stream_durations=True,
            )

        assert not output_dir.exists() or list(output_dir.iterdir()) == []
        assert video.is_file()
        assert audio.is_file()

    def test_valid_container_offset_is_accepted(self, tmp_path: Path) -> None:
        media = tmp_path / "offset.mp4"
        _run_ffmpeg(
            [
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=64x48:rate=10:duration=4",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:sample_rate=44100:duration=4",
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
                "-movflags",
                "+faststart",
                str(media),
            ]
        )

        info = inspect_media(media)
        assert info.duration is not None
        validate_media(media)

    def test_raw_video_without_duration_is_accepted_as_unverifiable_by_default(
        self, tmp_path: Path
    ) -> None:
        raw = tmp_path / "video.h264"
        _run_ffmpeg(
            [
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=64x48:rate=10:duration=4",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-pix_fmt",
                "yuv420p",
                "-f",
                "h264",
                str(raw),
            ]
        )

        info = inspect_media(raw)
        assert info.duration is None

        result = validate_media(
            raw,
            duration_reference=DurationReference(
                4.0, DurationSource.WEBPAGE, DurationExactness.APPROXIMATE
            ),
        )

        check = result.duration_check
        assert check is not None
        assert check.outcome is DurationOutcome.UNVERIFIABLE
        assert check.accepted is True
        assert result.container_timeline_check is None
        with pytest.raises(MediaCompletenessError) as excinfo:
            validate_media(
                raw,
                duration_reference=DurationReference(
                    4.0, DurationSource.WEBPAGE, DurationExactness.APPROXIMATE
                ),
                strict_duration_drift=True,
            )

        message = str(excinfo.value)
        assert "completeness cannot be verified" in message
        assert "duration mismatch" not in message

    def test_remuxed_output_matches_its_source_duration(self, tmp_path: Path) -> None:
        source = tmp_path / "source.ts"
        _run_ffmpeg(
            [
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=64x48:rate=10:duration=4",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:sample_rate=44100:duration=4",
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
                str(source),
            ]
        )
        remuxed = tmp_path / "remuxed.mp4"
        _run_ffmpeg(["-i", str(source), "-c", "copy", str(remuxed)])

        source_info = inspect_media(source)
        result = validate_media(
            remuxed,
            duration_reference=DurationReference(
                source_info.duration,
                DurationSource.CONTAINER,
                DurationExactness.EXACT,
            ),
        )

        assert result.duration_check is not None
        assert result.duration_check.outcome is DurationOutcome.MATCH


@requires_real_ffmpeg
class TestNoopProcessReferencePreservation:
    def test_noop_process_preserves_selected_format_reference(self, tmp_path: Path) -> None:
        media = _make_muxed_mp4(tmp_path / "movie.mp4")
        info = inspect_media(media)
        assert info.duration is not None
        reference = DurationReference(
            info.duration,
            source=DurationSource.FORMAT,
            exactness=DurationExactness.APPROXIMATE,
        )
        result, _, actual = _make_noop_download(
            tmp_path,
            claimed_duration=100.0,
            format_duration=None,
            duration_references=(reference,),
            media=media,
        )

        processed = process_download(result, strict_duration_drift=True)

        assert processed.operation == "none"
        assert processed.path == media
        check = processed.duration_check
        assert check is not None
        assert check.source is DurationSource.FORMAT
        assert check.exactness is DurationExactness.APPROXIMATE
        assert check.expected == pytest.approx(actual)
        assert check.outcome is DurationOutcome.MATCH

    def test_noop_process_uses_selected_reference_not_format_fallback(self, tmp_path: Path) -> None:
        media = _make_muxed_mp4(tmp_path / "movie.mp4")
        info = inspect_media(media)
        assert info.duration is not None
        reference = DurationReference(
            100.0,
            source=DurationSource.WEBPAGE,
            exactness=DurationExactness.APPROXIMATE,
        )
        result, _, _ = _make_noop_download(
            tmp_path,
            claimed_duration=None,
            format_duration=info.duration,
            duration_references=(reference,),
            media=media,
        )

        with pytest.raises(MediaForgeError, match="shorter than the reference"):
            process_download(result, strict_duration_drift=True)

    def test_noop_process_reconstructs_format_reference_for_legacy_result(
        self, tmp_path: Path
    ) -> None:
        media = _make_muxed_mp4(tmp_path / "movie.mp4")
        info = inspect_media(media)
        assert info.duration is not None
        result, _, actual = _make_noop_download(
            tmp_path,
            claimed_duration=100.0,
            format_duration=info.duration,
            media=media,
        )

        processed = process_download(result, strict_duration_drift=True)

        check = processed.duration_check
        assert check is not None
        assert check.source is DurationSource.FORMAT
        assert check.exactness is DurationExactness.APPROXIMATE
        assert check.expected == pytest.approx(actual)
        assert check.outcome is DurationOutcome.MATCH

    def test_noop_process_keeps_format_reference_without_webpage_duration(
        self, tmp_path: Path
    ) -> None:
        media = _make_muxed_mp4(tmp_path / "movie.mp4")
        info = inspect_media(media)
        assert info.duration is not None
        result, _, actual = _make_noop_download(
            tmp_path,
            claimed_duration=None,
            format_duration=info.duration,
            media=media,
        )

        processed = process_download(result, strict_duration_drift=True)

        check = processed.duration_check
        assert check is not None
        assert check.source is DurationSource.FORMAT
        assert check.expected == pytest.approx(actual)
        assert check.outcome is DurationOutcome.MATCH


@requires_real_ffmpeg
class TestUnverifiableStreamOutputs:
    def test_mkv_merge_publishes_unverifiable_stream_check_by_default(self, tmp_path: Path) -> None:
        video, audio = _make_unequal_merge_inputs(tmp_path)
        output_dir = tmp_path / "output"

        processed = merge_video_audio(video, audio, container="mkv", output_dir=output_dir)

        assert processed.operation == "merge"
        assert processed.container == "mkv"
        assert processed.path.is_file()
        check = processed.stream_check
        assert check is not None
        assert check.outcome is StreamDurationOutcome.UNVERIFIABLE
        assert check.unverifiable is True
        assert check.differs is False
        assert check.video_duration is None
        assert check.audio_duration is None
        assert check.audio_stream_count == 1
        assert check.difference is None
        info = inspect_media(processed.path)
        assert info.has_video is True
        assert info.has_audio is True
        assert {entry.name for entry in output_dir.iterdir()} == {processed.path.name}

    def test_mkv_merge_rejected_in_strict_stream_mode(self, tmp_path: Path) -> None:
        video, audio = _make_unequal_merge_inputs(tmp_path)
        output_dir = tmp_path / "output"

        with pytest.raises(MediaForgeError, match="could not be verified") as excinfo:
            merge_video_audio(
                video,
                audio,
                container="mkv",
                output_dir=output_dir,
                strict_stream_durations=True,
            )

        assert "per-stream duration evidence" in str(excinfo.value)
        assert not output_dir.exists() or list(output_dir.iterdir()) == []
        assert video.is_file()
        assert audio.is_file()

    def test_mkv_remux_publishes_unverifiable_stream_check_by_default(self, tmp_path: Path) -> None:
        source = _make_muxed_mp4(tmp_path / "source.mp4")
        output_dir = tmp_path / "output"

        processed = remux_media(source, container="mkv", output_dir=output_dir)

        assert processed.operation == "remux"
        assert processed.path.is_file()
        check = processed.stream_check
        assert check is not None
        assert check.outcome is StreamDurationOutcome.UNVERIFIABLE
        assert check.unverifiable is True
        assert check.video_duration is None
        assert check.audio_duration is None
        assert check.difference is None
        info = inspect_media(processed.path)
        assert info.has_video is True
        assert info.has_audio is True
        assert source.is_file()

    def test_mkv_remux_rejected_in_strict_stream_mode(self, tmp_path: Path) -> None:
        source = _make_muxed_mp4(tmp_path / "source.mp4")
        output_dir = tmp_path / "output"

        with pytest.raises(MediaForgeError, match="could not be verified") as excinfo:
            remux_media(
                source,
                container="mkv",
                output_dir=output_dir,
                strict_stream_durations=True,
            )

        assert "per-stream duration evidence" in str(excinfo.value)
        assert not output_dir.exists() or list(output_dir.iterdir()) == []
        assert source.is_file()


@requires_real_ffmpeg
class TestSourceMeasuredRemuxValidation:
    def test_remux_rejects_resolution_mismatch_against_measured_source(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        source = _make_muxed_mp4(tmp_path / "source.mp4", seconds=2.0)
        info = inspect_media(source)
        assert info.width is not None
        assert info.height is not None
        measured_source = SimpleNamespace(
            has_video=info.has_video,
            has_audio=info.has_audio,
            video_streams=info.video_streams,
            audio_streams=info.audio_streams,
            duration=info.duration,
            width=info.width + 100,
            height=info.height,
            video_codec=info.video_codec,
            audio_codec=info.audio_codec,
        )
        monkeypatch.setattr(
            ffmpeg_module,
            "inspect_media",
            lambda *args, **kwargs: measured_source,
        )
        output_dir = tmp_path / "output"

        with pytest.raises(MediaForgeError, match="resolution mismatch") as excinfo:
            remux_media(source, container="mkv", output_dir=output_dir)

        assert f"expected {info.width + 100}x{info.height}" in str(excinfo.value)
        assert f"reported {info.width}x{info.height}" in str(excinfo.value)
        assert not output_dir.exists() or list(output_dir.iterdir()) == []
        assert source.is_file()


class TestCliDurationNote:
    def _download_with_check(
        self,
        check: DurationCheck | None = None,
        *,
        stream_checks: tuple[StreamDurationCheck, ...] = (),
        container_timeline_checks: tuple[ContainerTimelineCheck, ...] = (),
        resolution_checks: tuple[ResolutionCheck, ...] = (),
        codec_checks: tuple[CodecCheck, ...] = (),
        stream_presence_checks: tuple[StreamPresenceCheck, ...] = (),
    ) -> Any:
        return SimpleNamespace(
            selection=SimpleNamespace(format_spec="hls-2856"),
            files=(SimpleNamespace(path=_TEST_PATH_ROOT / "example.mp4", size_bytes=1024),),
            needs_merge=False,
            duration_checks=(check,) if check is not None else (),
            stream_checks=stream_checks,
            container_timeline_checks=container_timeline_checks,
            resolution_checks=resolution_checks,
            codec_checks=codec_checks,
            stream_presence_checks=stream_presence_checks,
        )

    def _render(self, download: Any) -> str:
        lines: list[str] = []
        console = Console(
            file=SimpleNamespace(write=lines.append, flush=lambda: None),
            width=200,
            color_system=None,
        )
        download_command.render_download_result(
            console,
            SimpleNamespace(metadata=SimpleNamespace(title="Example", id="abc")),
            download,
            None,
            process_skipped=False,
        )
        return "".join(lines)

    def test_accepted_drift_prints_an_informational_note(self) -> None:
        check = DurationCheck(
            expected=569.0,
            actual=572.325733,
            source=DurationSource.WEBPAGE,
            exactness=DurationExactness.APPROXIMATE,
            difference=3.325733,
            tolerance=1.0,
            outcome=DurationOutcome.ACCEPTED_METADATA_DRIFT,
        )

        output = self._render(self._download_with_check(check))

        assert "Note:" in output
        assert "9:29" in output
        assert "9:32" in output
        assert "approximate" in output
        assert "error" not in output.lower()
        assert "failed" not in output.lower()

    def test_matching_duration_prints_no_note(self) -> None:
        check = DurationCheck(
            expected=572.325733,
            actual=572.325733,
            source=DurationSource.WEBPAGE,
            exactness=DurationExactness.APPROXIMATE,
            difference=0.0,
            tolerance=1.0,
            outcome=DurationOutcome.MATCH,
        )

        output = self._render(self._download_with_check(check))

        assert "Note:" not in output

    def test_suspicious_drift_prints_a_warning(self) -> None:
        check = DurationCheck(
            expected=10.0,
            actual=60.0,
            source=DurationSource.WEBPAGE,
            exactness=DurationExactness.APPROXIMATE,
            difference=50.0,
            tolerance=1.0,
            outcome=DurationOutcome.SUSPICIOUS_METADATA_DRIFT,
            drift_limit=30.0,
        )

        output = self._render(self._download_with_check(check))

        assert "Warning:" in output
        assert "rendition" in output
        assert "Error:" not in output
        assert "failed" not in output.lower()

    def test_stream_difference_prints_an_informational_note(self) -> None:
        check = StreamDurationCheck(
            video_duration=5.0,
            audio_duration=9.0,
            audio_stream_count=1,
            difference=4.0,
            tolerance=1.0,
            outcome=StreamDurationOutcome.DIFFERENT,
        )

        output = self._render(self._download_with_check(stream_checks=(check,)))

        assert "Note:" in output
        assert "video duration" in output
        assert "audio track" in output
        assert "Error:" not in output
        assert "failed" not in output.lower()

    def test_multi_track_stream_difference_names_longest_audio_track(self) -> None:
        check = StreamDurationCheck(
            video_duration=10.0,
            audio_duration=12.0,
            audio_stream_count=2,
            difference=2.0,
            tolerance=1.0,
            outcome=StreamDurationOutcome.DIFFERENT,
        )

        output = self._render(self._download_with_check(stream_checks=(check,)))

        assert "longest audio track" in output
        assert "Error:" not in output

    def test_shortfall_drift_prints_informational_note(self) -> None:
        check = DurationCheck(
            expected=10.0,
            actual=5.0,
            source=DurationSource.WEBPAGE,
            exactness=DurationExactness.APPROXIMATE,
            difference=-5.0,
            tolerance=1.0,
            outcome=DurationOutcome.ACCEPTED_METADATA_DRIFT,
        )

        output = self._render(self._download_with_check(check))

        assert "Note:" in output
        assert "shorter than" in output
        assert "media was kept" in output
        assert "Error:" not in output
        assert "failed" not in output.lower()

    def test_extreme_shortfall_prints_warning_without_failing(self) -> None:
        check = DurationCheck(
            expected=60.0,
            actual=10.0,
            source=DurationSource.WEBPAGE,
            exactness=DurationExactness.APPROXIMATE,
            difference=-50.0,
            tolerance=1.0,
            outcome=DurationOutcome.SUSPICIOUS_METADATA_DRIFT,
            drift_limit=30.0,
        )

        output = self._render(self._download_with_check(check))

        assert "Warning:" in output
        assert "shorter than" in output
        assert "media was kept" in output
        assert "Error:" not in output
        assert "failed" not in output.lower()

    def test_unknown_duration_prints_unverifiable_note(self) -> None:
        check = DurationCheck(
            expected=569.0,
            actual=None,
            source=DurationSource.WEBPAGE,
            exactness=DurationExactness.APPROXIMATE,
            difference=None,
            tolerance=1.0,
            outcome=DurationOutcome.UNVERIFIABLE,
            drift_limit=30.0,
        )

        output = self._render(self._download_with_check(check))

        assert "Note:" in output
        assert "could not be determined" in output
        assert "could not be verified" in output
        assert "approximate webpage duration" in output
        assert "media was kept" in output
        assert "Error:" not in output
        assert "failed" not in output.lower()

    def test_unknown_exact_caller_duration_does_not_claim_approximate(self) -> None:
        check = DurationCheck(
            expected=10.0,
            actual=None,
            source=DurationSource.CALLER,
            exactness=DurationExactness.EXACT,
            difference=None,
            tolerance=1.0,
            outcome=DurationOutcome.UNVERIFIABLE,
        )

        output = self._render(self._download_with_check(check))

        assert "Note:" in output
        assert "could not be determined" in output
        assert "could not be verified" in output
        assert "expected caller duration" in output
        assert "approximate" not in output
        assert "media was kept" in output
        assert "Error:" not in output
        assert "failed" not in output.lower()

    def test_unknown_exact_format_duration_does_not_claim_approximate(self) -> None:
        check = DurationCheck(
            expected=10.0,
            actual=None,
            source=DurationSource.FORMAT,
            exactness=DurationExactness.EXACT,
            difference=None,
            tolerance=1.0,
            outcome=DurationOutcome.UNVERIFIABLE,
        )

        output = self._render(self._download_with_check(check))

        assert "expected format duration" in output
        assert "approximate" not in output
        assert "media was kept" in output
        assert "Error:" not in output

    def _render_with_processed(
        self,
        *,
        processed: ProcessedMedia | None,
        duration_checks: tuple[DurationCheck, ...] = (),
        stream_checks: tuple[StreamDurationCheck, ...] = (),
        container_timeline_checks: tuple[ContainerTimelineCheck, ...] = (),
        resolution_checks: tuple[ResolutionCheck, ...] = (),
        codec_checks: tuple[CodecCheck, ...] = (),
        stream_presence_checks: tuple[StreamPresenceCheck, ...] = (),
    ) -> str:
        download = SimpleNamespace(
            selection=SimpleNamespace(format_spec="hls-2856"),
            files=(SimpleNamespace(path=_TEST_PATH_ROOT / "example.mp4", size_bytes=1024),),
            needs_merge=False,
            duration_checks=duration_checks,
            stream_checks=stream_checks,
            container_timeline_checks=container_timeline_checks,
            resolution_checks=resolution_checks,
            codec_checks=codec_checks,
            stream_presence_checks=stream_presence_checks,
        )
        lines: list[str] = []
        console = Console(
            file=SimpleNamespace(write=lines.append, flush=lambda: None),
            width=400,
            color_system=None,
        )
        download_command.render_download_result(
            console,
            SimpleNamespace(metadata=SimpleNamespace(title="Example", id="abc")),
            download,
            processed,
            process_skipped=False,
        )
        return "".join(lines)

    def _render_processed(self, processed: ProcessedMedia) -> str:
        lines: list[str] = []
        console = Console(
            file=SimpleNamespace(write=lines.append, flush=lambda: None),
            width=400,
            color_system=None,
        )
        process_command.render_processed_media(console, processed)
        return "".join(lines)

    def test_stream_unverifiable_prints_diagnostic_note(self) -> None:
        check = StreamDurationCheck(
            video_duration=None,
            audio_duration=None,
            audio_stream_count=1,
            difference=None,
            tolerance=1.0,
            outcome=StreamDurationOutcome.UNVERIFIABLE,
        )

        output = self._render(self._download_with_check(stream_checks=(check,)))

        assert "Note:" in output
        assert "could not be compared" in output
        assert "per-stream duration evidence" in output
        assert "media was kept" in output
        assert "Error:" not in output
        assert "failed" not in output.lower()

    def test_processed_stream_unverifiable_prints_diagnostic_note(self) -> None:
        check = StreamDurationCheck(
            video_duration=None,
            audio_duration=None,
            audio_stream_count=1,
            difference=None,
            tolerance=1.0,
            outcome=StreamDurationOutcome.UNVERIFIABLE,
        )
        processed = ProcessedMedia(
            path=_TEST_PATH_ROOT / "example.mkv",
            container="mkv",
            size_bytes=2048,
            operation="merge",
            source_paths=(_TEST_PATH_ROOT / "video.mp4", _TEST_PATH_ROOT / "audio.m4a"),
            stream_check=check,
        )

        output = self._render_with_processed(processed=processed)

        assert "Note:" in output
        assert "processed output" in output
        assert "per-stream duration evidence" in output
        assert "was kept" in output
        assert "Error:" not in output
        assert "failed" not in output.lower()

    def test_processed_duration_drift_warning_is_rendered(self) -> None:
        download_check = DurationCheck(
            expected=10.0,
            actual=10.0,
            source=DurationSource.WEBPAGE,
            exactness=DurationExactness.APPROXIMATE,
            difference=0.0,
            tolerance=1.0,
            outcome=DurationOutcome.MATCH,
        )
        processed_check = DurationCheck(
            expected=60.0,
            actual=10.0,
            source=DurationSource.WEBPAGE,
            exactness=DurationExactness.APPROXIMATE,
            difference=-50.0,
            tolerance=1.0,
            outcome=DurationOutcome.SUSPICIOUS_METADATA_DRIFT,
            drift_limit=30.0,
        )
        processed = ProcessedMedia(
            path=_TEST_PATH_ROOT / "example.mp4",
            container="mp4",
            size_bytes=1024,
            operation="merge",
            source_paths=(_TEST_PATH_ROOT / "video.mp4", _TEST_PATH_ROOT / "audio.m4a"),
            duration_check=processed_check,
        )

        output = self._render_with_processed(
            processed=processed,
            duration_checks=(download_check,),
        )

        assert "Warning:" in output
        assert "processed output duration" in output
        assert "shorter than" in output
        assert "rendition" in output
        assert "Error:" not in output
        assert "failed" not in output.lower()

    def test_processed_container_timeline_difference_is_rendered(self) -> None:
        timeline_check = ContainerTimelineCheck(
            container_duration=10.0,
            timeline_span=6.0,
            difference=4.0,
            tolerance=0.5,
            outcome=ContainerTimelineOutcome.DIFFERENT,
        )
        processed = ProcessedMedia(
            path=_TEST_PATH_ROOT / "example.mkv",
            container="mkv",
            size_bytes=2048,
            operation="remux",
            source_paths=(_TEST_PATH_ROOT / "source.mp4",),
            container_timeline_check=timeline_check,
        )

        output = self._render_with_processed(processed=processed)

        assert "Note:" in output
        assert "container duration of the processed output" in output
        assert "stream timeline span" in output
        assert "was kept" in output
        assert "Error:" not in output
        assert "failed" not in output.lower()

    def test_processed_noop_checks_do_not_repeat_download_diagnostics(self) -> None:
        duration_check = DurationCheck(
            expected=10.0,
            actual=5.0,
            source=DurationSource.WEBPAGE,
            exactness=DurationExactness.APPROXIMATE,
            difference=-5.0,
            tolerance=1.0,
            outcome=DurationOutcome.ACCEPTED_METADATA_DRIFT,
        )
        stream_check = StreamDurationCheck(
            video_duration=5.0,
            audio_duration=9.0,
            audio_stream_count=1,
            difference=4.0,
            tolerance=1.0,
            outcome=StreamDurationOutcome.DIFFERENT,
        )
        timeline_check = ContainerTimelineCheck(
            container_duration=10.0,
            timeline_span=6.0,
            difference=4.0,
            tolerance=0.5,
            outcome=ContainerTimelineOutcome.DIFFERENT,
        )
        presence_check = StreamPresenceCheck(
            stream="audio",
            expected_present=True,
            actual_present=False,
            source=MetadataSource.FORMAT,
            outcome=MetadataOutcome.DIFFERENT,
        )
        processed = ProcessedMedia(
            path=_TEST_PATH_ROOT / "example.mp4",
            container="mp4",
            size_bytes=1024,
            operation="none",
            source_paths=(_TEST_PATH_ROOT / "example.mp4",),
            duration_check=duration_check,
            stream_check=stream_check,
            container_timeline_check=timeline_check,
            stream_presence_checks=(presence_check,),
        )

        output = self._render_with_processed(
            processed=processed,
            duration_checks=(duration_check,),
            stream_checks=(stream_check,),
            container_timeline_checks=(timeline_check,),
            stream_presence_checks=(presence_check,),
        )

        assert output.count("media duration (") == 1
        assert output.count("video duration (") == 1
        assert output.count("container duration (") == 1
        assert output.count("audio stream is absent (FFprobe)") == 1
        assert "processed output duration" not in output
        assert "processed output video duration" not in output
        assert "container duration of the processed output" not in output
        assert "processed output audio stream" not in output
        assert "Error:" not in output
        assert "failed" not in output.lower()

    def test_distinct_processed_duration_drift_is_rendered_after_download_note(
        self,
    ) -> None:
        download_check = DurationCheck(
            expected=10.0,
            actual=5.0,
            source=DurationSource.WEBPAGE,
            exactness=DurationExactness.APPROXIMATE,
            difference=-5.0,
            tolerance=1.0,
            outcome=DurationOutcome.ACCEPTED_METADATA_DRIFT,
        )
        processed_check = DurationCheck(
            expected=10.0,
            actual=6.0,
            source=DurationSource.WEBPAGE,
            exactness=DurationExactness.APPROXIMATE,
            difference=-4.0,
            tolerance=1.0,
            outcome=DurationOutcome.ACCEPTED_METADATA_DRIFT,
        )
        processed = ProcessedMedia(
            path=_TEST_PATH_ROOT / "example.mp4",
            container="mp4",
            size_bytes=1024,
            operation="remux",
            source_paths=(_TEST_PATH_ROOT / "source.mp4",),
            duration_check=processed_check,
        )

        output = self._render_with_processed(
            processed=processed,
            duration_checks=(download_check,),
        )

        assert output.count("processed output duration (") == 1
        assert "media duration (0:05)" in output
        assert "processed output duration (0:06)" in output
        assert "Error:" not in output
        assert "failed" not in output.lower()

    def test_process_render_prints_processed_stream_diagnostic(self) -> None:
        check = StreamDurationCheck(
            video_duration=5.0,
            audio_duration=9.0,
            audio_stream_count=1,
            difference=4.0,
            tolerance=1.0,
            outcome=StreamDurationOutcome.DIFFERENT,
        )
        processed = ProcessedMedia(
            path=_TEST_PATH_ROOT / "example.mp4",
            container="mp4",
            size_bytes=2048,
            operation="merge",
            source_paths=(_TEST_PATH_ROOT / "video.mp4", _TEST_PATH_ROOT / "audio.m4a"),
            stream_check=check,
        )

        output = self._render_processed(processed)

        assert "Merged:" in output
        assert "Note:" in output
        assert "processed output video duration" in output
        assert "audio track" in output
        assert "Error:" not in output
        assert "failed" not in output.lower()

    def test_process_render_omits_notes_for_matching_processed_output(self) -> None:
        check = StreamDurationCheck(
            video_duration=5.0,
            audio_duration=5.0,
            audio_stream_count=1,
            difference=0.0,
            tolerance=1.0,
            outcome=StreamDurationOutcome.MATCH,
        )
        processed = ProcessedMedia(
            path=_TEST_PATH_ROOT / "example.mp4",
            container="mp4",
            size_bytes=2048,
            operation="merge",
            source_paths=(_TEST_PATH_ROOT / "video.mp4", _TEST_PATH_ROOT / "audio.m4a"),
            stream_check=check,
        )

        output = self._render_processed(processed)

        assert "Merged:" in output
        assert "Note:" not in output
        assert "Warning:" not in output
        assert "Error:" not in output

    def test_container_timeline_difference_prints_informational_note(self) -> None:
        check = ContainerTimelineCheck(
            container_duration=10.0,
            timeline_span=6.0,
            difference=4.0,
            tolerance=0.5,
            outcome=ContainerTimelineOutcome.DIFFERENT,
        )

        output = self._render(self._download_with_check(container_timeline_checks=(check,)))

        assert "Note:" in output
        assert "container duration" in output
        assert "stream timeline span" in output
        assert "media was kept" in output
        assert "Error:" not in output
        assert "failed" not in output.lower()

    def test_resolution_difference_prints_diagnostic_with_source(self) -> None:
        check = ResolutionCheck(
            expected_width=427,
            expected_height=240,
            actual_width=426,
            actual_height=240,
            source=MetadataSource.FORMAT,
            outcome=MetadataOutcome.DIFFERENT,
        )

        output = self._render(self._download_with_check(resolution_checks=(check,)))

        assert "Note:" in output
        assert "media resolution (426x240) differs from format metadata (427x240)" in output
        assert "not proof of media corruption" in output
        assert "Error:" not in output
        assert "failed" not in output.lower()

    def test_resolution_unverifiable_prints_diagnostic(self) -> None:
        check = ResolutionCheck(
            expected_width=427,
            expected_height=240,
            actual_width=None,
            actual_height=None,
            source=MetadataSource.WEBPAGE,
            outcome=MetadataOutcome.UNVERIFIABLE,
        )

        output = self._render(self._download_with_check(resolution_checks=(check,)))

        assert "could not be verified against webpage metadata (427x240)" in output
        assert "FFprobe did not report" in output
        assert "media was kept" in output

    def test_matching_resolution_prints_no_note(self) -> None:
        check = ResolutionCheck(
            expected_width=426,
            expected_height=240,
            actual_width=426,
            actual_height=240,
            source=MetadataSource.FORMAT,
            outcome=MetadataOutcome.MATCH,
        )

        output = self._render(self._download_with_check(resolution_checks=(check,)))

        assert "Note:" not in output

    def test_codec_difference_prints_diagnostic_with_source(self) -> None:
        check = CodecCheck(
            stream="video",
            expected="hevc",
            actual="h264",
            source=MetadataSource.FORMAT,
            outcome=MetadataOutcome.DIFFERENT,
        )

        output = self._render(self._download_with_check(codec_checks=(check,)))

        assert "video codec ('h264') differs from format metadata codec 'hevc'" in output
        assert "not proof of media corruption" in output
        assert "Error:" not in output
        assert "failed" not in output.lower()

    def test_codec_unverifiable_prints_diagnostic(self) -> None:
        check = CodecCheck(
            stream="audio",
            expected="custom",
            actual=None,
            source=MetadataSource.WEBPAGE,
            outcome=MetadataOutcome.UNVERIFIABLE,
        )

        output = self._render(self._download_with_check(codec_checks=(check,)))

        assert "audio codec could not be verified against webpage metadata codec 'custom'" in output
        assert "FFprobe reported no codec name" in output
        assert "media was kept" in output

    def test_codec_alias_match_prints_no_note(self) -> None:
        check = CodecCheck(
            stream="video",
            expected="vp09.00.31.08",
            actual="vp9",
            source=MetadataSource.FORMAT,
            outcome=MetadataOutcome.MATCH,
        )

        output = self._render(self._download_with_check(codec_checks=(check,)))

        assert "Note:" not in output

    def test_stream_presence_difference_prints_diagnostic_with_source(self) -> None:
        check = StreamPresenceCheck(
            stream="video",
            expected_present=True,
            actual_present=False,
            source=MetadataSource.FORMAT,
            outcome=MetadataOutcome.DIFFERENT,
        )

        output = self._render(self._download_with_check(stream_presence_checks=(check,)))

        assert "Note:" in output
        assert "video stream is absent (FFprobe)" in output
        assert "format metadata indicated it was present" in output
        assert "not proof of media corruption" in output
        assert "Error:" not in output
        assert "failed" not in output.lower()

    def test_stream_presence_expected_absence_difference_prints_diagnostic(self) -> None:
        check = StreamPresenceCheck(
            stream="audio",
            expected_present=False,
            actual_present=True,
            source=MetadataSource.WEBPAGE,
            outcome=MetadataOutcome.DIFFERENT,
        )

        output = self._render(self._download_with_check(stream_presence_checks=(check,)))

        assert "audio stream is present (FFprobe)" in output
        assert "webpage metadata indicated it was absent" in output
        assert "not proof of media corruption" in output

    def test_stream_presence_unverifiable_prints_diagnostic(self) -> None:
        check = StreamPresenceCheck(
            stream="video",
            expected_present=None,
            actual_present=True,
            source=MetadataSource.WEBPAGE,
            outcome=MetadataOutcome.UNVERIFIABLE,
        )

        output = self._render(self._download_with_check(stream_presence_checks=(check,)))

        assert "video stream presence could not be verified" in output
        assert "webpage metadata" in output
        assert "extractor codec metadata was uncertain" in output
        assert "FFprobe reported a video stream" in output
        assert "media was kept" in output

    def test_matching_stream_presence_prints_no_note(self) -> None:
        check = StreamPresenceCheck(
            stream="video",
            expected_present=True,
            actual_present=True,
            source=MetadataSource.FORMAT,
            outcome=MetadataOutcome.MATCH,
        )

        output = self._render(self._download_with_check(stream_presence_checks=(check,)))

        assert "Note:" not in output

    def test_processed_resolution_and_codec_diagnostics_render_without_duplicates(
        self,
    ) -> None:
        resolution_check = ResolutionCheck(
            expected_width=427,
            expected_height=240,
            actual_width=426,
            actual_height=240,
            source=MetadataSource.FORMAT,
            outcome=MetadataOutcome.DIFFERENT,
        )
        codec_check = CodecCheck(
            stream="video",
            expected="vp09.00.31.08",
            actual="vp9",
            source=MetadataSource.FORMAT,
            outcome=MetadataOutcome.MATCH,
        )
        processed = ProcessedMedia(
            path=_TEST_PATH_ROOT / "example.mp4",
            container="mp4",
            size_bytes=2048,
            operation="remux",
            source_paths=(_TEST_PATH_ROOT / "source.mp4",),
            resolution_check=resolution_check,
            codec_checks=(codec_check,),
        )

        output = self._render_with_processed(
            processed=processed,
            resolution_checks=(resolution_check,),
            codec_checks=(codec_check,),
        )

        assert output.count("media resolution (") == 1
        assert "processed output resolution" not in output
        assert "processed output video codec" not in output
        assert "Error:" not in output
        assert "failed" not in output.lower()

    def test_processed_distinct_resolution_and_codec_diagnostics_render(self) -> None:
        download_resolution = ResolutionCheck(
            expected_width=427,
            expected_height=240,
            actual_width=426,
            actual_height=240,
            source=MetadataSource.FORMAT,
            outcome=MetadataOutcome.DIFFERENT,
        )
        processed_resolution = ResolutionCheck(
            expected_width=853,
            expected_height=480,
            actual_width=852,
            actual_height=480,
            source=MetadataSource.FORMAT,
            outcome=MetadataOutcome.DIFFERENT,
        )
        processed_codec = CodecCheck(
            stream="video",
            expected="hevc",
            actual="h264",
            source=MetadataSource.FORMAT,
            outcome=MetadataOutcome.DIFFERENT,
        )
        download_presence = StreamPresenceCheck(
            stream="audio",
            expected_present=True,
            actual_present=False,
            source=MetadataSource.FORMAT,
            outcome=MetadataOutcome.DIFFERENT,
        )
        processed_presence = StreamPresenceCheck(
            stream="audio",
            expected_present=False,
            actual_present=True,
            source=MetadataSource.FORMAT,
            outcome=MetadataOutcome.DIFFERENT,
        )
        processed = ProcessedMedia(
            path=_TEST_PATH_ROOT / "example.mkv",
            container="mkv",
            size_bytes=2048,
            operation="merge",
            source_paths=(_TEST_PATH_ROOT / "video.mp4", _TEST_PATH_ROOT / "audio.m4a"),
            resolution_check=processed_resolution,
            codec_checks=(processed_codec,),
            stream_presence_checks=(processed_presence,),
        )

        output = self._render_with_processed(
            processed=processed,
            resolution_checks=(download_resolution,),
            stream_presence_checks=(download_presence,),
        )

        assert "media resolution (426x240)" in output
        assert "processed output resolution (852x480)" in output
        assert (
            "processed output video codec ('h264') differs from format metadata codec 'hevc'"
            in output
        )
        assert "audio stream is absent (FFprobe)" in output
        assert (
            "processed output audio stream is present (FFprobe) while format metadata "
            "indicated it was absent" in output
        )
        assert "Error:" not in output

    def test_process_render_prints_resolution_and_codec_diagnostics(self) -> None:
        resolution_check = ResolutionCheck(
            expected_width=853,
            expected_height=480,
            actual_width=852,
            actual_height=480,
            source=MetadataSource.FORMAT,
            outcome=MetadataOutcome.DIFFERENT,
        )
        codec_check = CodecCheck(
            stream="video",
            expected="hevc",
            actual="h264",
            source=MetadataSource.FORMAT,
            outcome=MetadataOutcome.DIFFERENT,
        )
        presence_check = StreamPresenceCheck(
            stream="video",
            expected_present=True,
            actual_present=False,
            source=MetadataSource.FORMAT,
            outcome=MetadataOutcome.DIFFERENT,
        )
        processed = ProcessedMedia(
            path=_TEST_PATH_ROOT / "example.mkv",
            container="mkv",
            size_bytes=2048,
            operation="remux",
            source_paths=(_TEST_PATH_ROOT / "source.mp4",),
            resolution_check=resolution_check,
            codec_checks=(codec_check,),
            stream_presence_checks=(presence_check,),
        )

        output = self._render_processed(processed)

        assert "Remuxed:" in output
        assert "processed output resolution (852x480)" in output
        assert (
            "processed output video codec ('h264') differs from format metadata codec 'hevc'"
            in output
        )
        assert "processed output video stream is absent (FFprobe)" in output
        assert "format metadata indicated it was present" in output
        assert "Error:" not in output
        assert "failed" not in output.lower()
