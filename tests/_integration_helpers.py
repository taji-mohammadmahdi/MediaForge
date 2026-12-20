"""Shared helpers for optional real-media and CLI integration tests."""

from __future__ import annotations

import io
import re
import shutil
import subprocess
from pathlib import Path

import pytest

FFMPEG_PATH = shutil.which("ffmpeg")
FFPROBE_PATH = shutil.which("ffprobe")
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def require_tool(path: str | None, name: str) -> str:
    if path is None:
        pytest.skip(f"{name} executable is not available")
    return path


def run_real_ffmpeg(
    arguments: list[str],
    *,
    timeout: float | None = 60.0,
) -> None:
    executable = require_tool(FFMPEG_PATH, "ffmpeg")
    completed = subprocess.run(
        [
            executable,
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-y",
            *arguments,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=timeout,
    )
    assert completed.returncode == 0, completed.stderr


def available_encoders(
    executable: str,
    *,
    timeout: float | None = 60.0,
) -> set[str]:
    completed = subprocess.run(
        [executable, "-hide_banner", "-encoders"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
        timeout=timeout,
    )
    names: set[str] = set()
    for line in completed.stdout.splitlines():
        parts = line.split()
        if (
            len(parts) >= 2
            and len(parts[0]) == 6
            and parts[0][0] in "VAS"
        ):
            names.add(parts[1])
    return names


def copy_fixture(source: Path, destination: Path) -> Path:
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, destination)
    return destination.resolve()


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text)


def plain(stream: io.StringIO) -> str:
    return strip_ansi(stream.getvalue()).replace("\r", "\n")
