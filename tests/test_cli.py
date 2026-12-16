"""Initial smoke tests for the MediaForge CLI scaffold."""

from __future__ import annotations

import pytest

from mediaforge import __version__
from mediaforge.cli import main


def test_version_is_nonempty_string() -> None:
    assert isinstance(__version__, str)
    assert __version__


def test_version_flag_exits_zero(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["--version"])

    assert excinfo.value.code == 0
    captured = capsys.readouterr()
    assert "mediaforge" in captured.out.lower()


def test_main_returns_zero_without_arguments() -> None:
    assert main([]) == 0
