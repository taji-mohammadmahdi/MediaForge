"""Packaging, distribution, and clean-install verification for mediaforge-cli.

The configuration tests run in the routine suite. The build and clean-venv
installation tests are opt-in because they invoke isolated builds and install
runtime dependencies from the package index:

    MEDIAFORGE_CLI_PACKAGING_TESTS=1 pytest tests/test_packaging.py
"""

from __future__ import annotations

import http.server
import importlib
import importlib.metadata
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import threading
import tomllib
import urllib.parse
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

import mediaforge_cli
from mediaforge_cli.cli import main

ROOT = Path(__file__).resolve().parents[1]
PYPROJECT_PATH = ROOT / "pyproject.toml"
REQUIREMENTS_PATH = ROOT / "requirements.txt"
GITIGNORE_PATH = ROOT / ".gitignore"
CI_WORKFLOW_PATH = ROOT / ".github" / "workflows" / "ci.yml"
PUBLISH_WORKFLOW_PATH = ROOT / ".github" / "workflows" / "publish.yml"
SOURCE_DATE_EPOCH = "315532800"
PACKAGING_TESTS_ENABLED = (
    os.environ.get("MEDIAFORGE_CLI_PACKAGING_TESTS") == "1"
)

EXPECTED_PACKAGE_MODULES = (
    "src/mediaforge_cli/__init__.py",
    "src/mediaforge_cli/__main__.py",
    "src/mediaforge_cli/_diagnostics.py",
    "src/mediaforge_cli/_fsutil.py",
    "src/mediaforge_cli/_network.py",
    "src/mediaforge_cli/_redact.py",
    "src/mediaforge_cli/_subprocess.py",
    "src/mediaforge_cli/downloader.py",
    "src/mediaforge_cli/errors.py",
    "src/mediaforge_cli/extraction.py",
    "src/mediaforge_cli/ffmpeg.py",
    "src/mediaforge_cli/filenames.py",
    "src/mediaforge_cli/formats.py",
    "src/mediaforge_cli/progress.py",
    "src/mediaforge_cli/validation.py",
    "src/mediaforge_cli/cli/__init__.py",
    "src/mediaforge_cli/cli/_common.py",
    "src/mediaforge_cli/cli/_output.py",
    "src/mediaforge_cli/cli/_progress.py",
    "src/mediaforge_cli/cli/download.py",
    "src/mediaforge_cli/cli/info.py",
    "src/mediaforge_cli/cli/process.py",
)

METADATA_CHECK_SCRIPT = """
import importlib.metadata as md
import importlib.util
import mediaforge_cli
import mediaforge_cli._diagnostics
import mediaforge_cli._fsutil
import mediaforge_cli._network
import mediaforge_cli._redact
import mediaforge_cli._subprocess
import mediaforge_cli.cli
import mediaforge_cli.cli._common
import mediaforge_cli.cli._output
import mediaforge_cli.cli._progress
import mediaforge_cli.cli.download
import mediaforge_cli.cli.info
import mediaforge_cli.cli.process
import mediaforge_cli.downloader
import mediaforge_cli.errors
import mediaforge_cli.extraction
import mediaforge_cli.ffmpeg
import mediaforge_cli.filenames
import mediaforge_cli.formats
import mediaforge_cli.progress
import mediaforge_cli.validation

meta = md.metadata("mediaforge-cli")
assert meta["Name"] == "mediaforge-cli", meta["Name"]
assert mediaforge_cli.__version__ == meta["Version"], (
    mediaforge_cli.__version__, meta["Version"]
)
assert mediaforge_cli.__version__ == "1.0.4", mediaforge_cli.__version__
assert importlib.util.find_spec("mediaforge_cli") is not None
assert importlib.util.find_spec("mediaforge") is None
requirements = md.requires("mediaforge-cli") or []
assert any(item.startswith("yt-dlp") for item in requirements), requirements
assert any(item.startswith("rich") for item in requirements), requirements
console_scripts = list(md.entry_points(group="console_scripts"))
entry_points = [
    ep for ep in console_scripts if ep.name == "mediaforge-cli"
]
assert len(entry_points) == 1, entry_points
assert entry_points[0].value == "mediaforge_cli.cli:main", entry_points[0].value
assert all(ep.name != "mediaforge" for ep in console_scripts), console_scripts
assert all(ep.value != "mediaforge.cli:main" for ep in console_scripts), console_scripts
print(mediaforge_cli.__version__)
"""

DISCOVERY_SCRIPT = """
from mediaforge_cli.ffmpeg import find_ffmpeg
from mediaforge_cli.validation import find_ffprobe

print(find_ffmpeg())
print(find_ffprobe())
"""

INSPECT_SCRIPT = """
import json
import sys
from mediaforge_cli.validation import inspect_media

info = inspect_media(sys.argv[1])
print(json.dumps({
    "container": info.container,
    "has_video": info.has_video,
    "has_audio": info.has_audio,
    "video_codec": info.video_codec,
    "audio_codec": info.audio_codec,
    "width": info.width,
    "height": info.height,
    "duration": info.duration,
}))
"""


def load_pyproject() -> dict[str, object]:
    return tomllib.loads(PYPROJECT_PATH.read_text(encoding="utf-8"))


def requirements_lines() -> list[str]:
    lines: list[str] = []
    for raw_line in REQUIREMENTS_PATH.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if line and not line.startswith("#"):
            lines.append(line)
    return lines


class TestPackagingConfiguration:
    def test_pyproject_metadata_dependencies_and_entry_point(self) -> None:
        data = load_pyproject()
        project = data["project"]
        assert isinstance(project, dict)
        assert project["name"] == "mediaforge-cli"
        assert project["requires-python"] == ">=3.11"
        assert project["readme"] == "README.md"
        assert project["license"] == "MIT"
        assert project["license-files"] == ["LICENSE"]
        assert project["dynamic"] == ["version"]
        assert "version" not in project
        assert project["scripts"] == {"mediaforge-cli": "mediaforge_cli.cli:main"}
        assert project["dependencies"] == [
            "yt-dlp>=2026.1.31",
            "rich>=13.7.0",
        ]
        optional = project["optional-dependencies"]
        assert "pytest>=8.0.0" in optional["dev"]
        assert "build>=1.0.0" in optional["dev"]
        assert any(dep.startswith("ruff") for dep in optional["dev"])
        assert "build>=1.0.0" in optional["release"]
        assert "twine>=5.0.0" in optional["release"]
        urls = project["urls"]
        assert urls["Homepage"] == (
            "https://github.com/taji-mohammadmahdi/mediaforge-cli"
        )
        assert urls["Documentation"] == (
            "https://github.com/taji-mohammadmahdi/mediaforge-cli"
            "/blob/main/README.md"
        )
        assert urls["Repository"] == (
            "https://github.com/taji-mohammadmahdi/mediaforge-cli"
        )
        assert urls["Issues"] == (
            "https://github.com/taji-mohammadmahdi/mediaforge-cli/issues"
        )
        assert urls["Changelog"] == (
            "https://github.com/taji-mohammadmahdi/mediaforge-cli"
            "/blob/main/CHANGELOG.md"
        )
        classifiers = project["classifiers"]
        for version in ("3.11", "3.12", "3.13", "3.14"):
            assert f"Programming Language :: Python :: {version}" in classifiers
        assert "Operating System :: OS Independent" not in classifiers

        build_system = data["build-system"]
        assert isinstance(build_system, dict)
        assert build_system["build-backend"] == "setuptools.build_meta"
        assert any(
            requirement.startswith("setuptools")
            for requirement in build_system["requires"]
        )
        tool = data["tool"]
        dynamic = tool["setuptools"]["dynamic"]
        assert dynamic["version"] == {"attr": "mediaforge_cli.__version__"}
        packages = tool["setuptools"]["packages"]["find"]
        assert packages["where"] == ["src"]
        assert packages["include"] == ["mediaforge_cli*"]

    def test_canonical_distribution_import_and_console_names(self) -> None:
        data = load_pyproject()
        project = data["project"]
        assert project["name"] == "mediaforge-cli"
        assert project["scripts"] == {"mediaforge-cli": "mediaforge_cli.cli:main"}
        assert "mediaforge" not in project["scripts"]
        packages = data["tool"]["setuptools"]["packages"]["find"]
        assert packages == {"where": ["src"], "include": ["mediaforge_cli*"]}
        assert mediaforge_cli.__name__ == "mediaforge_cli"
        assert main.__module__ == "mediaforge_cli.cli"

    def test_version_is_single_source_and_cli_reports_it(
        self,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        assert mediaforge_cli.__version__ == "1.0.4"
        assert (
            importlib.metadata.version("mediaforge-cli")
            == mediaforge_cli.__version__
        )
        metadata = importlib.metadata.metadata("mediaforge-cli")
        assert metadata["Name"] == "mediaforge-cli"
        with pytest.raises(SystemExit) as excinfo:
            main(["--version"])
        assert excinfo.value.code == 0
        captured = capsys.readouterr()
        assert captured.out.strip() == f"mediaforge-cli {mediaforge_cli.__version__}"

    def test_requirements_txt_matches_runtime_dependencies(self) -> None:
        data = load_pyproject()
        project = data["project"]
        assert isinstance(project, dict)
        assert requirements_lines() == project["dependencies"]

    def test_package_modules_exist_and_import_cleanly(self) -> None:
        for relative in EXPECTED_PACKAGE_MODULES:
            assert (ROOT / relative).is_file(), relative
        importable: list[str] = []
        for relative in EXPECTED_PACKAGE_MODULES:
            module_name = (
                relative[len("src/") : -len(".py")].replace("/", ".")
            )
            if module_name.endswith(".__init__"):
                module_name = module_name[: -len(".__init__")]
            importable.append(module_name)
        for name in importable:
            module = importlib.import_module(name)
            assert module.__name__ == name
        for relative in EXPECTED_PACKAGE_MODULES:
            assert relative.startswith("src/mediaforge_cli/")

    def test_expected_package_modules_match_source_tree(self) -> None:
        source_root = ROOT / "src" / "mediaforge_cli"
        assert source_root.is_dir()
        assert not (ROOT / "src" / "mediaforge").exists()
        actual = {
            path.relative_to(ROOT).as_posix()
            for path in source_root.rglob("*.py")
            if "__pycache__" not in path.parts
        }
        assert actual == set(EXPECTED_PACKAGE_MODULES)

    def test_no_stale_python_namespace_imports_remain(self) -> None:
        stale_import = re.compile(
            r"(?m)^[ \t]*(?:from|import)[ \t]+mediaforge\b"
        )
        stale_module = re.compile(r"(?<![\w./-])mediaforge\.[A-Za-z_]")
        offenders: list[str] = []
        for base in (ROOT / "src", ROOT / "tests"):
            for path in base.rglob("*.py"):
                if "__pycache__" in path.parts:
                    continue
                text = path.read_text(encoding="utf-8")
                if stale_import.search(text):
                    offenders.append(path.relative_to(ROOT).as_posix())
                if base == ROOT / "src" and stale_module.search(text):
                    offenders.append(path.relative_to(ROOT).as_posix())
        assert offenders == []

    def test_old_import_namespace_is_absent_from_runtime(self) -> None:
        importlib.invalidate_caches()
        assert importlib.util.find_spec("mediaforge_cli") is not None
        assert importlib.util.find_spec("mediaforge") is None

    def test_gitignore_covers_local_artifacts_without_hiding_sources(self) -> None:
        lines = {
            line.strip()
            for line in GITIGNORE_PATH.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        }
        required = {
            ".venv/",
            "venv/",
            "env/",
            "__pycache__/",
            "*.py[cod]",
            ".pytest_cache/",
            "build/",
            "dist/",
            "*.egg-info/",
            "*.whl",
            ".coverage",
            ".coverage.*",
            "htmlcov/",
            ".tox/",
            ".nox/",
            ".DS_Store",
            ".idea/",
            ".vscode/",
            "*.log",
            "*.tmp",
            ".env",
            ".env.*",
            "*.pem",
            "*.key",
            "*.p12",
            "secrets/",
            ".secrets/",
            "*.mp4",
            "*.mkv",
            "*.m4a",
        }
        assert required <= lines
        for required_project_path in (
            "pyproject.toml",
            "README.md",
            "CHANGELOG.md",
            "MANIFEST.in",
            "requirements.txt",
            "src/",
            "tests/",
            ".github/",
        ):
            assert required_project_path not in lines
        assert CI_WORKFLOW_PATH.is_file()
        assert PUBLISH_WORKFLOW_PATH.is_file()

    @pytest.mark.skipif(
        not (ROOT / ".git").exists() or shutil.which("git") is None,
        reason="Git metadata is not available",
    )
    def test_no_tracked_file_is_ignored_by_gitignore(self) -> None:
        completed = subprocess.run(
            [
                "git",
                "ls-files",
                "--cached",
                "--ignored",
                "--exclude-standard",
            ],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=60,
        )
        assert completed.returncode == 0, completed.stderr
        assert completed.stdout.strip() == ""

    def test_ci_workflow_declares_tests_build_and_optional_network_jobs(
        self,
    ) -> None:
        text = CI_WORKFLOW_PATH.read_text(encoding="utf-8")
        assert "\t" not in text
        for required in (
            "pull_request:",
            "workflow_dispatch:",
            "ubuntu-latest",
            "macos-latest",
            "windows-latest",
            '"3.11"',
            '"3.12"',
            '"3.13"',
            '"3.14"',
            "apt-get install",
            "brew install ffmpeg",
            "choco install ffmpeg",
            'python -m pip install -e ".[dev]"',
            "python -m pip check",
            "python -m ruff check .",
            "python -m pytest -q",
            "python -m build",
            "python -m twine check dist/*",
            "MEDIAFORGE_CLI_PACKAGING_TESTS",
            "MEDIAFORGE_CLI_NETWORK_TESTS",
            "tests/test_packaging.py",
            "tests/test_network_optional.py",
            "actions/checkout@v7",
            "actions/setup-python@v7",
            "actions/upload-artifact@v7",
            "fail-fast: false",
        ):
            assert required in text, required
        assert "continue-on-error: true" not in text

    def test_publish_workflow_uses_tag_triggered_trusted_publishing(
        self,
    ) -> None:
        text = PUBLISH_WORKFLOW_PATH.read_text(encoding="utf-8")
        assert "\t" not in text
        for required in (
            "name: Publish to PyPI",
            "  push:",
            "    tags:",
            '- "v*"',
            "permissions:",
            "  contents: read",
            "concurrency:",
            "cancel-in-progress: false",
            "environment:",
            "      name: pypi",
            "      url: https://pypi.org/p/mediaforge-cli",
            "      id-token: write",
            "needs: build",
            "actions/checkout@v7",
            "actions/setup-python@v7",
            "actions/upload-artifact@v7",
            "actions/download-artifact@v7",
            "persist-credentials: false",
            "readme-renderer[md]",
            "python -m build",
            "python -m twine check dist/*",
            "pypa/gh-action-pypi-publish@release/v1",
            "packages-dir: dist/",
            "print-hash: true",
            "mediaforge-cli",
            "mediaforge_cli-",
            "mediaforge-cli = mediaforge_cli.cli:main",
            'if version in {"1.0.0", "1.0.1"}:',
            "Refusing to publish a historical tag",
            "src/mediaforge_cli/__init__.py",
            "Legacy src/mediaforge package directory",
            "find_spec('mediaforge') is None",
            "mediaforge-cli-dist",
            "RELEASE_TAG",
            "startsWith(github.ref, 'refs/tags/v')",
        ):
            assert required in text, required
        for forbidden in (
            "pull_request:",
            "workflow_dispatch:",
            "branches:",
            "password:",
            "secrets.",
            "PYPI_API_TOKEN",
            "continue-on-error: true",
            "twine upload",
            "skip-existing",
            "repository-url:",
        ):
            assert forbidden not in text, forbidden
        assert text.count("id-token: write") == 1
        assert text.count("environment:") == 1
        assert text.count("pypa/gh-action-pypi-publish@release/v1") == 1
        assert text.index("id-token: write") > text.index("  publish:")
        assert text.index("pypa/gh-action-pypi-publish@release/v1") > (
            text.index("  publish:")
        )

    def test_readme_documents_canonical_identity_and_packaging(self) -> None:
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        for required in (
            "# mediaforge-cli",
            "Namespace migration (v1.0.2)",
            "Supported platforms and Python versions",
            "Installation",
            "Install from PyPI",
            "Building distributions",
            "Continuous integration",
            "Publishing to PyPI",
            "Release preparation",
            "Trusted Publisher",
            "mediaforge-cli",
            "mediaforge_cli",
            "mediaforge-cli --version",
            "mediaforge-cli --help",
            "python -m mediaforge_cli",
            "import mediaforge_cli",
            "python -m pip install mediaforge-cli",
            "python -m pip uninstall mediaforge-cli",
            "mediaforge-cli==1.0.4",
            "| Repository name | `mediaforge-cli` |",
            "https://github.com/taji-mohammadmahdi/mediaforge-cli",
            "https://pypi.org/project/mediaforge-cli/",
            "ffmpeg -version",
            "ffprobe -version",
            "python -m build",
            "python -m twine check dist/*",
            "python -m ruff check .",
            "MEDIAFORGE_CLI_PACKAGING_TESTS=1",
            "MEDIAFORGE_CLI_NETWORK_TESTS=1",
            "v1.0.0",
            "v1.0.1",
            "src/mediaforge_cli/",
            "src/mediaforge/",
        ):
            assert required in readme, required
        assert "MIT License" in readme
        license_url = (
            "https://github.com/taji-mohammadmahdi/mediaforge-cli/blob/main/LICENSE"
        )
        assert f"[MIT License]({license_url})" in readme
        assert f"[LICENSE]({license_url})" in readme
        assert "No license has been selected" not in readme
        assert "all rights reserved" not in readme.lower()
        assert "https://github.com/taji-mohammadmahdi/MediaForge" not in readme
        assert (ROOT / "LICENSE").is_file()
        link_targets = re.findall(r"\[[^\]]*\]\(([^)]+)\)", readme)
        assert link_targets
        assert all(
            target.startswith("https://") for target in link_targets
        ), link_targets


def packaging_integration_test(function):
    return pytest.mark.skipif(
        not PACKAGING_TESTS_ENABLED,
        reason=(
            "Set MEDIAFORGE_CLI_PACKAGING_TESTS=1 to run build and "
            "clean-environment installation tests"
        ),
    )(function)


def copy_project(destination: Path) -> Path:
    ignore = shutil.ignore_patterns(
        ".git",
        ".venv",
        "venv",
        ".pytest_cache",
        "__pycache__",
        "build",
        "dist",
        "*.egg-info",
        ".DS_Store",
        ".mypy_cache",
        ".ruff_cache",
    )
    shutil.copytree(ROOT, destination, ignore=ignore)
    return destination


def build_project(
    source: Path,
    outdir: Path,
    *,
    wheel_only: bool = False,
    pip_cache: Path,
) -> subprocess.CompletedProcess[str]:
    command = [
        sys.executable,
        "-m",
        "build",
        "--outdir",
        str(outdir),
    ]
    if wheel_only:
        command.append("--wheel")
    env = clean_env(pip_cache)
    env["SOURCE_DATE_EPOCH"] = SOURCE_DATE_EPOCH
    return subprocess.run(
        command,
        cwd=str(source),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        check=False,
        timeout=300,
    )


def clean_env(pip_cache: Path | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env["PYTHONUTF8"] = "1"
    env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    env["PIP_NO_INPUT"] = "1"
    env["NO_PROXY"] = "127.0.0.1,localhost"
    env["no_proxy"] = env["NO_PROXY"]
    if pip_cache is not None:
        env["PIP_CACHE_DIR"] = str(pip_cache)
    return env


def run_checked(
    command: list[str],
    *,
    env: dict[str, str],
    cwd: Path | None = None,
    timeout: float = 300,
) -> subprocess.CompletedProcess[str]:
    completed = subprocess.run(
        command,
        cwd=str(cwd) if cwd is not None else None,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        check=False,
        timeout=timeout,
    )
    assert completed.returncode == 0, (
        f"Command failed ({completed.returncode}): {command}\n"
        f"stdout:\n{completed.stdout}\nstderr:\n{completed.stderr}"
    )
    return completed


def create_clean_venv(path: Path) -> SimpleNamespace:
    completed = subprocess.run(
        [sys.executable, "-m", "venv", str(path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=120,
    )
    assert completed.returncode == 0, completed.stderr
    if os.name == "nt":
        python = path / "Scripts" / "python.exe"
        script = path / "Scripts" / "mediaforge-cli.exe"
    else:
        python = path / "bin" / "python"
        script = path / "bin" / "mediaforge-cli"
    assert python.is_file()
    old_script = (
        path / "Scripts" / "mediaforge.exe"
        if os.name == "nt"
        else path / "bin" / "mediaforge"
    )
    return SimpleNamespace(
        root=path,
        python=python,
        script=script,
        old_script=old_script,
        env=clean_env(),
    )


def install_distribution(
    environment: SimpleNamespace,
    distribution: Path,
    pip_cache: Path,
) -> None:
    env = clean_env(pip_cache)
    run_checked(
        [
            str(environment.python),
            "-m",
            "pip",
            "install",
            "--disable-pip-version-check",
            "--no-input",
            str(distribution),
        ],
        env=env,
        cwd=environment.root,
        timeout=300,
    )
    assert environment.script.is_file(), environment.script
    environment.env = env


def run_venv_python(
    environment: SimpleNamespace,
    script: str,
    *args: str,
    cwd: Path,
    timeout: float = 120,
) -> subprocess.CompletedProcess[str]:
    return run_checked(
        [
            str(environment.python),
            "-c",
            script,
            *args,
        ],
        env=environment.env,
        cwd=cwd,
        timeout=timeout,
    )


def run_installed_cli(
    environment: SimpleNamespace,
    args: list[str],
    *,
    cwd: Path,
    timeout: float = 120,
) -> subprocess.CompletedProcess[str]:
    completed = subprocess.run(
        [str(environment.script), *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=environment.env,
        check=False,
        timeout=timeout,
    )
    return completed


def inspect_installed_media(
    environment: SimpleNamespace,
    path: Path,
    *,
    cwd: Path,
) -> dict[str, object]:
    completed = run_venv_python(
        environment,
        INSPECT_SCRIPT,
        str(path),
        cwd=cwd,
    )
    return json.loads(completed.stdout)


@pytest.fixture(scope="module")
def pip_cache(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("mediaforge-pip-cache")


@pytest.fixture(scope="module")
def built_distributions(
    tmp_path_factory: pytest.TempPathFactory,
    pip_cache: Path,
) -> SimpleNamespace:
    if not PACKAGING_TESTS_ENABLED:
        pytest.skip("Packaging integration tests are not enabled")
    root = tmp_path_factory.mktemp("mediaforge-distributions")
    source = copy_project(root / "source")
    dist = root / "dist"
    completed = build_project(source, dist, pip_cache=pip_cache)
    assert completed.returncode == 0, (
        f"Build failed:\nstdout:\n{completed.stdout}\n"
        f"stderr:\n{completed.stderr}"
    )
    wheels = sorted(dist.glob("*.whl"))
    sdists = sorted(dist.glob("*.tar.gz"))
    assert len(wheels) == 1, wheels
    assert len(sdists) == 1, sdists
    return SimpleNamespace(
        root=root,
        source=source,
        dist=dist,
        wheel=wheels[0],
        sdist=sdists[0],
    )


@pytest.fixture(scope="module")
def packaging_media(tmp_path_factory: pytest.TempPathFactory) -> SimpleNamespace:
    if not PACKAGING_TESTS_ENABLED:
        pytest.skip("Packaging integration tests are not enabled")
    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        pytest.skip("FFmpeg and FFprobe are required")
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg is not None
    encoders = subprocess.run(
        [ffmpeg, "-hide_banner", "-encoders"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
        timeout=60,
    )
    if "libx264" not in encoders.stdout or "aac" not in encoders.stdout:
        pytest.skip("FFmpeg encoders libx264 and aac are required")
    root = tmp_path_factory.mktemp("mediaforge-packaging-media")

    def run_ffmpeg(arguments: list[str]) -> None:
        completed = subprocess.run(
            [
                ffmpeg,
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
            timeout=60,
        )
        assert completed.returncode == 0, completed.stderr

    video = root / "clip.f137.mp4"
    run_ffmpeg(
        [
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=64x48:rate=10:duration=0.5",
            "-an",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            str(video),
        ]
    )
    audio = root / "clip.f140.m4a"
    run_ffmpeg(
        [
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=44100:duration=0.5",
            "-vn",
            "-c:a",
            "aac",
            "-b:a",
            "64k",
            str(audio),
        ]
    )
    muxed = root / "muxed.mp4"
    run_ffmpeg(
        [
            "-i",
            str(video),
            "-i",
            str(audio),
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c",
            "copy",
            str(muxed),
        ]
    )
    return SimpleNamespace(
        root=root,
        video=video,
        audio=audio,
        muxed=muxed,
    )


@pytest.fixture(scope="module")
def local_media_source(
    packaging_media: SimpleNamespace,
    tmp_path_factory: pytest.TempPathFactory,
) -> SimpleNamespace:
    public_dir = tmp_path_factory.mktemp("mediaforge-public-media")
    media_path = public_dir / "sample.mp4"
    shutil.copy2(packaging_media.muxed, media_path)

    class QuietProxyHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def _serve(self, send_body: bool) -> None:
            path = urllib.parse.urlsplit(self.path).path
            if path != "/sample.mp4":
                self.send_error(404)
                return
            data = media_path.read_bytes()
            start = 0
            end = len(data) - 1
            status = 200
            range_header = self.headers.get("Range")
            if range_header and range_header.startswith("bytes="):
                try:
                    spec = range_header[len("bytes=") :].split(",", 1)[0]
                    start_text, separator, end_text = spec.partition("-")
                    if not separator:
                        raise ValueError
                    if start_text:
                        start = int(start_text)
                        end = int(end_text) if end_text else len(data) - 1
                    elif end_text:
                        start = max(len(data) - int(end_text), 0)
                    else:
                        raise ValueError
                except ValueError:
                    self.send_error(416)
                    return
                if start < 0 or start > end or start >= len(data):
                    self.send_response(416)
                    self.send_header(
                        "Content-Range", f"bytes */{len(data)}"
                    )
                    self.end_headers()
                    return
                end = min(end, len(data) - 1)
                status = 206
            payload = data[start : end + 1]
            self.send_response(status)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(len(payload)))
            if status == 206:
                self.send_header(
                    "Content-Range",
                    f"bytes {start}-{end}/{len(data)}",
                )
            self.end_headers()
            if send_body:
                self.wfile.write(payload)

        def do_GET(self) -> None:
            self._serve(True)

        def do_HEAD(self) -> None:
            self._serve(False)

    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), QuietProxyHandler
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        yield SimpleNamespace(
            url="http://example.com/sample.mp4",
            proxy=f"http://127.0.0.1:{port}",
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture(scope="module")
def installed_wheel_env(
    built_distributions: SimpleNamespace,
    pip_cache: Path,
    tmp_path_factory: pytest.TempPathFactory,
) -> SimpleNamespace:
    environment = create_clean_venv(
        tmp_path_factory.mktemp("mediaforge-wheel-venv")
    )
    install_distribution(environment, built_distributions.wheel, pip_cache)
    return environment


@pytest.fixture(scope="module")
def installed_sdist_env(
    built_distributions: SimpleNamespace,
    pip_cache: Path,
    tmp_path_factory: pytest.TempPathFactory,
) -> SimpleNamespace:
    environment = create_clean_venv(
        tmp_path_factory.mktemp("mediaforge-sdist-venv")
    )
    install_distribution(environment, built_distributions.sdist, pip_cache)
    return environment


class TestDistributionBuildAndInstall:
    @packaging_integration_test
    def test_distribution_names_and_twine_metadata_check(
        self,
        built_distributions: SimpleNamespace,
    ) -> None:
        version = mediaforge_cli.__version__
        assert built_distributions.wheel.name == (
            f"mediaforge_cli-{version}-py3-none-any.whl"
        )
        assert built_distributions.sdist.name == (
            f"mediaforge_cli-{version}.tar.gz"
        )
        assert built_distributions.wheel.stat().st_size > 0
        assert built_distributions.sdist.stat().st_size > 0
        if importlib.util.find_spec("twine") is None:
            pytest.skip("twine is not installed; install release extras")
        completed = run_checked(
            [
                sys.executable,
                "-m",
                "twine",
                "check",
                str(built_distributions.wheel),
                str(built_distributions.sdist),
            ],
            env=clean_env(),
            cwd=built_distributions.root,
            timeout=120,
        )
        assert "PASSED" in completed.stdout

    @packaging_integration_test
    def test_wheel_contents_and_metadata(
        self,
        built_distributions: SimpleNamespace,
    ) -> None:
        version = mediaforge_cli.__version__
        with zipfile.ZipFile(built_distributions.wheel) as archive:
            names = archive.namelist()
            expected_modules = {
                relative[len("src/") :]
                for relative in EXPECTED_PACKAGE_MODULES
            }
            assert expected_modules <= set(names)
            assert "mediaforge_cli/__init__.py" in names
            assert "mediaforge_cli/__main__.py" in names
            assert "mediaforge_cli/cli/download.py" in names
            assert "mediaforge_cli/progress.py" in names
            assert "mediaforge_cli/validation.py" in names
            assert all(not name.startswith("tests/") for name in names)
            assert all("__pycache__" not in name for name in names)
            assert all(not name.endswith(".pyc") for name in names)
            assert all(".egg-info" not in name for name in names)
            assert all(not name.endswith(".mp4") for name in names)
            assert all(not name.startswith("mediaforge/") for name in names)
            dist_info = f"mediaforge_cli-{version}.dist-info"
            assert all(
                name.startswith(("mediaforge_cli/", f"{dist_info}/"))
                for name in names
            ), names
            metadata_name = f"{dist_info}/METADATA"
            wheel_name = f"{dist_info}/WHEEL"
            entry_points_name = f"{dist_info}/entry_points.txt"
            record_name = f"{dist_info}/RECORD"
            license_name = f"{dist_info}/licenses/LICENSE"
            assert metadata_name in names
            assert wheel_name in names
            assert entry_points_name in names
            assert record_name in names
            assert license_name in names
            metadata = archive.read(metadata_name).decode("utf-8")
            assert "Name: mediaforge-cli" in metadata
            assert f"Version: {version}" in metadata
            assert "License-Expression: MIT" in metadata
            assert "License-File: LICENSE" in metadata
            assert (
                "Project-URL: Documentation, "
                "https://github.com/taji-mohammadmahdi/mediaforge-cli"
                "/blob/main/README.md"
            ) in metadata
            assert "Requires-Python: >=3.11" in metadata
            assert "Requires-Dist: yt-dlp>=2026.1.31" in metadata
            assert "Requires-Dist: rich>=13.7.0" in metadata
            assert 'Provides-Extra: dev' in metadata
            assert 'Provides-Extra: release' in metadata
            assert "Description-Content-Type: text/markdown" in metadata
            assert "# mediaforge-cli" in metadata
            wheel_metadata = archive.read(wheel_name).decode("utf-8")
            assert "Root-Is-Purelib: true" in wheel_metadata
            assert "Tag: py3-none-any" in wheel_metadata
            entry_points = archive.read(entry_points_name).decode("utf-8")
            assert "[console_scripts]" in entry_points
            assert "mediaforge-cli = mediaforge_cli.cli:main" in entry_points
            assert "mediaforge = mediaforge.cli:main" not in entry_points
            assert "mediaforge = mediaforge_cli.cli:main" not in entry_points

    @packaging_integration_test
    def test_sdist_contents_exclude_local_and_generated_artifacts(
        self,
        built_distributions: SimpleNamespace,
    ) -> None:
        version = mediaforge_cli.__version__
        prefix = f"mediaforge_cli-{version}"
        with tarfile.open(built_distributions.sdist) as archive:
            names = archive.getnames()
        assert f"{prefix}/pyproject.toml" in names
        assert f"{prefix}/README.md" in names
        assert f"{prefix}/CHANGELOG.md" in names
        assert f"{prefix}/CONTRIBUTING.md" in names
        assert f"{prefix}/SECURITY.md" in names
        assert f"{prefix}/LICENSE" in names
        assert f"{prefix}/requirements.txt" in names
        assert f"{prefix}/MANIFEST.in" in names
        for relative in EXPECTED_PACKAGE_MODULES:
            assert f"{prefix}/{relative}" in names
        assert f"{prefix}/src/mediaforge_cli/cli/download.py" in names
        assert not any(
            name.startswith(f"{prefix}/src/mediaforge/") for name in names
        )
        assert f"{prefix}/tests/test_cli.py" in names
        assert f"{prefix}/tests/test_packaging.py" in names
        forbidden_fragments = (
            "/.git/",
            "/.venv/",
            "/.pytest_cache/",
            "/__pycache__/",
            "/build/",
            "/dist/",
            "/.DS_Store",
            "/.env",
            "/downloads/",
        )
        for name in names:
            assert not name.endswith(".pyc"), name
            assert not name.endswith(".mp4"), name
            assert not name.endswith(".whl"), name
            for fragment in forbidden_fragments:
                assert fragment not in name, name

    @packaging_integration_test
    def test_wheel_build_is_reproducible_with_source_date_epoch(
        self,
        built_distributions: SimpleNamespace,
        pip_cache: Path,
        tmp_path: Path,
    ) -> None:
        second_source = copy_project(tmp_path / "source")
        second_dist = tmp_path / "dist"
        completed = build_project(
            second_source,
            second_dist,
            wheel_only=True,
            pip_cache=pip_cache,
        )
        assert completed.returncode == 0, (
            f"Build failed:\nstdout:\n{completed.stdout}\n"
            f"stderr:\n{completed.stderr}"
        )
        wheels = list(second_dist.glob("*.whl"))
        assert len(wheels) == 1
        assert wheels[0].read_bytes() == built_distributions.wheel.read_bytes()

    @packaging_integration_test
    def test_clean_wheel_install_metadata_entry_point_and_tools(
        self,
        installed_wheel_env: SimpleNamespace,
        tmp_path: Path,
    ) -> None:
        environment = installed_wheel_env
        run_checked(
            [str(environment.python), "-m", "pip", "check"],
            env=environment.env,
            cwd=environment.root,
            timeout=120,
        )
        completed = run_venv_python(
            environment,
            METADATA_CHECK_SCRIPT,
            cwd=tmp_path,
        )
        assert completed.stdout.strip() == mediaforge_cli.__version__
        assert not environment.old_script.exists(), environment.old_script
        version_result = run_installed_cli(
            environment,
            ["--version"],
            cwd=tmp_path,
        )
        assert version_result.returncode == 0, version_result.stderr
        assert version_result.stdout.strip() == (
            f"mediaforge-cli {mediaforge_cli.__version__}"
        )
        module_result = run_checked(
            [
                str(environment.python),
                "-m",
                "mediaforge_cli",
                "--version",
            ],
            env=environment.env,
            cwd=tmp_path,
        )
        assert module_result.stdout.strip() == (
            f"mediaforge-cli {mediaforge_cli.__version__}"
        )
        help_result = run_installed_cli(
            environment,
            ["--help"],
            cwd=tmp_path,
        )
        assert help_result.returncode == 0, help_result.stderr
        for command in ("info", "download", "process"):
            assert command in help_result.stdout
        discovery = run_venv_python(
            environment,
            DISCOVERY_SCRIPT,
            cwd=tmp_path,
        )
        paths = [line.strip() for line in discovery.stdout.splitlines()]
        assert len(paths) == 2
        for path in paths:
            assert Path(path).is_file()

    @packaging_integration_test
    def test_installed_cli_info_and_download_local_http(
        self,
        installed_wheel_env: SimpleNamespace,
        local_media_source: SimpleNamespace,
        tmp_path: Path,
    ) -> None:
        environment = installed_wheel_env
        info_result = run_installed_cli(
            environment,
            [
                "info",
                local_media_source.url,
                "--proxy",
                local_media_source.proxy,
            ],
            cwd=tmp_path,
        )
        assert info_result.returncode == 0, info_result.stderr
        assert "Title:" in info_result.stdout
        assert "Available formats" in info_result.stdout
        assert info_result.stderr == ""

        output_dir = tmp_path / "downloads"
        download_result = run_installed_cli(
            environment,
            [
                "download",
                local_media_source.url,
                "--proxy",
                local_media_source.proxy,
                "--filename",
                "Downloaded",
                "--output",
                str(output_dir),
            ],
            cwd=tmp_path,
            timeout=180,
        )
        assert download_result.returncode == 0, download_result.stderr
        assert "Downloaded files:" in download_result.stdout
        assert download_result.stderr == ""
        downloaded = output_dir / "Downloaded.mp4"
        assert [path.name for path in output_dir.iterdir()] == [
            downloaded.name
        ]
        assert downloaded.is_file()
        assert downloaded.stat().st_size > 0
        info = inspect_installed_media(environment, downloaded, cwd=tmp_path)
        assert info["container"] == "mp4"
        assert info["has_video"] is True
        assert info["has_audio"] is True
        assert info["video_codec"] == "h264"
        assert info["audio_codec"] == "aac"

    @packaging_integration_test
    def test_installed_cli_process_merge_and_remux(
        self,
        installed_wheel_env: SimpleNamespace,
        packaging_media: SimpleNamespace,
        tmp_path: Path,
    ) -> None:
        environment = installed_wheel_env
        merge_dir = tmp_path / "merged"
        merge_result = run_installed_cli(
            environment,
            [
                "process",
                "merge",
                str(packaging_media.video),
                str(packaging_media.audio),
                "--output-stem",
                "Merged",
                "--output",
                str(merge_dir),
            ],
            cwd=tmp_path,
        )
        assert merge_result.returncode == 0, merge_result.stderr
        assert "Merged:" in merge_result.stdout
        assert merge_result.stderr == ""
        merged = merge_dir / "Merged.mp4"
        assert [path.name for path in merge_dir.iterdir()] == [merged.name]
        info = inspect_installed_media(environment, merged, cwd=tmp_path)
        assert info["container"] == "mp4"
        assert info["has_video"] is True
        assert info["has_audio"] is True
        assert info["video_codec"] == "h264"
        assert info["audio_codec"] == "aac"
        assert packaging_media.video.is_file()
        assert packaging_media.audio.is_file()

        remux_dir = tmp_path / "remuxed"
        remux_result = run_installed_cli(
            environment,
            [
                "process",
                "remux",
                str(packaging_media.muxed),
                "--container",
                "mkv",
                "--output-stem",
                "Remuxed",
                "--output",
                str(remux_dir),
            ],
            cwd=tmp_path,
        )
        assert remux_result.returncode == 0, remux_result.stderr
        assert "Remuxed:" in remux_result.stdout
        assert remux_result.stderr == ""
        remuxed = remux_dir / "Remuxed.mkv"
        assert [path.name for path in remux_dir.iterdir()] == [
            remuxed.name
        ]
        info = inspect_installed_media(environment, remuxed, cwd=tmp_path)
        assert info["container"] == "mkv"
        assert info["has_video"] is True
        assert info["has_audio"] is True
        assert packaging_media.muxed.is_file()

    @packaging_integration_test
    def test_clean_sdist_install_metadata_and_entry_point(
        self,
        installed_sdist_env: SimpleNamespace,
        tmp_path: Path,
    ) -> None:
        environment = installed_sdist_env
        run_checked(
            [str(environment.python), "-m", "pip", "check"],
            env=environment.env,
            cwd=environment.root,
            timeout=120,
        )
        completed = run_venv_python(
            environment,
            METADATA_CHECK_SCRIPT,
            cwd=tmp_path,
        )
        assert completed.stdout.strip() == mediaforge_cli.__version__
        assert not environment.old_script.exists(), environment.old_script
        version_result = run_installed_cli(
            environment,
            ["--version"],
            cwd=tmp_path,
        )
        assert version_result.returncode == 0, version_result.stderr
        assert version_result.stdout.strip() == (
            f"mediaforge-cli {mediaforge_cli.__version__}"
        )
        help_result = run_installed_cli(
            environment,
            ["--help"],
            cwd=tmp_path,
        )
        assert help_result.returncode == 0, help_result.stderr
        assert "usage: mediaforge-cli" in help_result.stdout
