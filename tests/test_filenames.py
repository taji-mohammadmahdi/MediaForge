"""Tests for cross-platform filename sanitization and path helpers."""

from __future__ import annotations

import unicodedata
from pathlib import Path

import pytest

from mediaforge_cli import filenames
from mediaforge_cli.errors import FilenameError
from mediaforge_cli.filenames import (
    DEFAULT_FILENAME_STEM,
    build_filename,
    normalize_extension,
    sanitize_filename,
    unique_path,
)


class TestSanitizeFilename:
    def test_preserves_safe_name(self) -> None:
        assert sanitize_filename("My Video - Episode 1") == "My Video - Episode 1"

    def test_replaces_all_illegal_characters(self) -> None:
        assert sanitize_filename('a<b>c:d"e/f\\g|h?i*j') == "a_b_c_d_e_f_g_h_i_j"

    def test_uses_custom_replacement(self) -> None:
        assert sanitize_filename("a:b?c", replacement="-") == "a-b-c"
        assert sanitize_filename("a:b", replacement=" - ") == "a - b"

    def test_collapses_whitespace_and_replaces_newlines_with_space(self) -> None:
        assert sanitize_filename("  A \t\n  B  ") == "A B"

    def test_replaces_non_whitespace_control_characters(self) -> None:
        assert sanitize_filename("a\x00b") == "a_b"
        assert sanitize_filename("a\x7fb") == "a_b"

    def test_strips_trailing_dots_and_spaces(self) -> None:
        assert sanitize_filename("Title...   ") == "Title"
        assert sanitize_filename("Title . .") == "Title"

    def test_normalizes_unicode_to_nfc(self) -> None:
        decomposed = "Cafe\u0301"
        result = sanitize_filename(decomposed)

        assert result == unicodedata.normalize("NFC", decomposed)
        assert result == "Caf\u00e9"

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("CON", "_CON"),
            ("con", "_con"),
            ("NUL", "_NUL"),
            ("com1", "_com1"),
            ("LPT9", "_LPT9"),
            ("CON.txt", "_CON.txt"),
            ("aux.tar.gz", "_aux.tar.gz"),
        ],
    )
    def test_prefixes_windows_reserved_names(self, raw: str, expected: str) -> None:
        assert sanitize_filename(raw) == expected

    @pytest.mark.parametrize("name", ["CONSOLE", "COM10", "LPT0", "NULL"])
    def test_does_not_prefix_non_reserved_similar_names(self, name: str) -> None:
        assert sanitize_filename(name) == name

    def test_removes_path_separators(self) -> None:
        result = sanitize_filename("../../etc/passwd")

        assert "/" not in result
        assert "\\" not in result
        assert result == ".._.._etc_passwd"

    @pytest.mark.parametrize("empty_value", ["", "   ", "\t\n", "...", " . . "])
    def test_uses_default_fallback_for_empty_result(self, empty_value: str) -> None:
        assert sanitize_filename(empty_value) == DEFAULT_FILENAME_STEM

    def test_uses_custom_fallback(self) -> None:
        assert sanitize_filename("", fallback="untitled") == "untitled"

    def test_sanitizes_fallback(self) -> None:
        assert sanitize_filename("", fallback="my:video") == "my_video"

    @pytest.mark.parametrize("empty_value", ["", "   ", "..."])
    def test_raises_when_empty_and_no_fallback(self, empty_value: str) -> None:
        with pytest.raises(FilenameError):
            sanitize_filename(empty_value, fallback=None)

    def test_raises_when_fallback_sanitizes_to_empty(self) -> None:
        with pytest.raises(FilenameError):
            sanitize_filename("", fallback="...")

    def test_truncates_ascii_to_max_bytes(self) -> None:
        assert sanitize_filename("abcdefghij", max_bytes=5) == "abcde"

    def test_truncates_multibyte_text_without_splitting_characters(self) -> None:
        result = sanitize_filename("\u00e9\u00e9\u00e9\u00e9\u00e9", max_bytes=5)

        assert result == "\u00e9\u00e9"
        assert len(result.encode("utf-8")) <= 5

        emoji_result = sanitize_filename("\U0001f600\U0001f600", max_bytes=5)
        assert emoji_result == "\U0001f600"
        assert len(emoji_result.encode("utf-8")) <= 5

    def test_truncation_strips_exposed_trailing_space(self) -> None:
        assert sanitize_filename("abc .def", max_bytes=4) == "abc"

    def test_truncation_rechecked_for_reserved_names(self) -> None:
        result = sanitize_filename("CONSOLE", max_bytes=3)

        assert result == "_CO"
        assert len(result.encode("utf-8")) <= 3

    def test_rejects_invalid_replacement(self) -> None:
        with pytest.raises(ValueError):
            sanitize_filename("name", replacement="")
        with pytest.raises(ValueError):
            sanitize_filename("name", replacement=":")
        with pytest.raises(ValueError):
            sanitize_filename("name", replacement="\n")

    def test_rejects_wrong_argument_types(self) -> None:
        with pytest.raises(TypeError):
            sanitize_filename(123)  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            sanitize_filename("name", replacement=123)  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            sanitize_filename("name", fallback=123)  # type: ignore[arg-type]

    @pytest.mark.parametrize("max_bytes", [0, -1, -100])
    def test_rejects_non_positive_max_bytes(self, max_bytes: int) -> None:
        with pytest.raises(ValueError):
            sanitize_filename("name", max_bytes=max_bytes)

    @pytest.mark.parametrize("max_bytes", [True, "10", 1.5, None])
    def test_rejects_non_integer_max_bytes(self, max_bytes: object) -> None:
        with pytest.raises(TypeError):
            sanitize_filename("name", max_bytes=max_bytes)  # type: ignore[arg-type]


class TestNormalizeExtension:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("mp4", "mp4"),
            (".MP4", "mp4"),
            ("  .Mkv  ", "mkv"),
            ("WEBM", "webm"),
            ("3gp", "3gp"),
            ("", ""),
            ("   ", ""),
            (".", ""),
        ],
    )
    def test_normalizes_valid_extensions(self, raw: str, expected: str) -> None:
        assert normalize_extension(raw) == expected

    @pytest.mark.parametrize(
        "raw",
        ["mp/4", "mp.4", "m p4", "..mp4", "mp4?", "m-p4", "mp4\n", "mp4\t"],
    )
    def test_rejects_invalid_extensions(self, raw: str) -> None:
        with pytest.raises(FilenameError):
            normalize_extension(raw)

    def test_rejects_non_string(self) -> None:
        with pytest.raises(TypeError):
            normalize_extension(123)  # type: ignore[arg-type]


class TestBuildFilename:
    def test_builds_sanitized_filename(self) -> None:
        assert build_filename("bad:title", ".MP4") == "bad_title.mp4"

    def test_supports_missing_or_empty_extension(self) -> None:
        assert build_filename("My Video") == "My Video"
        assert build_filename("My Video", "") == "My Video"
        assert build_filename("My Video", ".") == "My Video"

    def test_uses_fallback_for_empty_stem(self) -> None:
        assert build_filename("   ", "mp4") == "media.mp4"

    def test_uses_and_sanitizes_custom_fallback(self) -> None:
        assert build_filename("", "mp4", fallback_stem="my:video") == "my_video.mp4"

    def test_accounts_for_extension_in_byte_limit(self) -> None:
        result = build_filename("abcdefghijkl", "mp4", max_bytes=10)

        assert result == "abcdef.mp4"
        assert len(result.encode("utf-8")) == 10

    def test_truncates_multibyte_stem_with_extension(self) -> None:
        result = build_filename("\u00e9" * 10, "mp4", max_bytes=10)

        assert result == "\u00e9\u00e9\u00e9.mp4"
        assert len(result.encode("utf-8")) == 10

    def test_removes_path_separators_from_result(self) -> None:
        result = build_filename("../../evil", "mp4")

        assert "/" not in result
        assert "\\" not in result
        assert result == ".._.._evil.mp4"

    def test_raises_when_extension_exceeds_limit(self) -> None:
        with pytest.raises(FilenameError):
            build_filename("name", "mp4", max_bytes=4)
        with pytest.raises(FilenameError):
            build_filename("name", "verylong", max_bytes=4)

    def test_propagates_extension_and_argument_errors(self) -> None:
        with pytest.raises(FilenameError):
            build_filename("name", "mp/4")
        with pytest.raises(ValueError):
            build_filename("name", "mp4", replacement="")
        with pytest.raises(TypeError):
            build_filename(123, "mp4")  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            build_filename("name", 123)  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            build_filename("name", "mp4", fallback_stem=123)  # type: ignore[arg-type]


class TestUniquePath:
    def test_returns_original_when_path_is_free(self, tmp_path: Path) -> None:
        desired = tmp_path / "video.mp4"

        assert unique_path(desired) == desired
        assert unique_path(str(desired)) == desired

    def test_appends_incrementing_counter(self, tmp_path: Path) -> None:
        desired = tmp_path / "video.mp4"
        desired.write_text("existing", encoding="utf-8")

        first = unique_path(desired)
        assert first == tmp_path / "video (1).mp4"

        first.write_text("existing", encoding="utf-8")
        second = unique_path(desired)
        assert second == tmp_path / "video (2).mp4"

    def test_handles_filename_without_extension(self, tmp_path: Path) -> None:
        desired = tmp_path / "video"
        desired.write_text("existing", encoding="utf-8")

        assert unique_path(desired) == tmp_path / "video (1)"

    def test_handles_multiple_suffixes(self, tmp_path: Path) -> None:
        desired = tmp_path / "archive.tar.gz"
        desired.write_text("existing", encoding="utf-8")

        assert unique_path(desired) == tmp_path / "archive.tar (1).gz"

    def test_treats_existing_directory_as_taken(self, tmp_path: Path) -> None:
        desired = tmp_path / "output"
        desired.mkdir()

        assert unique_path(desired) == tmp_path / "output (1)"

    def test_treats_broken_symlink_as_taken(self, tmp_path: Path) -> None:
        desired = tmp_path / "link.mp4"
        try:
            desired.symlink_to(tmp_path / "missing.mp4")
        except (OSError, NotImplementedError):
            pytest.skip("Symbolic links are not supported")

        assert unique_path(desired) == tmp_path / "link (1).mp4"

    def test_respects_max_attempts(self, tmp_path: Path) -> None:
        desired = tmp_path / "video.mp4"
        desired.write_text("existing", encoding="utf-8")

        assert unique_path(desired, max_attempts=1) == tmp_path / "video (1).mp4"

        (tmp_path / "video (1).mp4").write_text("existing", encoding="utf-8")
        with pytest.raises(FilenameError):
            unique_path(desired, max_attempts=1)

    @pytest.mark.parametrize("max_attempts", [0, -1])
    def test_rejects_non_positive_max_attempts(
        self, tmp_path: Path, max_attempts: int
    ) -> None:
        with pytest.raises(ValueError):
            unique_path(tmp_path / "video.mp4", max_attempts=max_attempts)

    @pytest.mark.parametrize("max_attempts", [True, 1.5, "5"])
    def test_rejects_non_integer_max_attempts(
        self, tmp_path: Path, max_attempts: object
    ) -> None:
        with pytest.raises(TypeError):
            unique_path(
                tmp_path / "video.mp4",
                max_attempts=max_attempts,  # type: ignore[arg-type]
            )

    def test_rejects_non_path_values(self) -> None:
        with pytest.raises(TypeError):
            unique_path(123)  # type: ignore[arg-type]

    def test_rejects_path_without_filename_component(self) -> None:
        with pytest.raises(FilenameError):
            unique_path("/")


def test_public_api_is_exposed() -> None:
    for name in filenames.__all__:
        assert hasattr(filenames, name)
