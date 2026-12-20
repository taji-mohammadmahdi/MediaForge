# Contributing to mediaforge-cli

mediaforge-cli is a Python 3.11+ CLI and library project. Contributions are
welcome through focused issues and pull requests on the GitHub repository.

## Development setup

Use a virtual environment and install the development extras:

```bash
python -m pip install -e ".[dev]"
```

FFmpeg and FFprobe must be available on `PATH` for the real local-media
integration tests. The deterministic routine suite otherwise uses mocked
yt-dlp transport and generated local media fixtures.

## Checks before submitting a pull request

```bash
python -m ruff check .
python -m pytest -q
python -m pip check
```

Useful targeted checks:

```bash
python -m pytest -q tests/test_credential_redaction.py
python -m pytest -q tests/test_ssrf.py tests/test_ssrf_audit.py
python -m pytest -q tests/test_downloader.py tests/test_ffmpeg.py
python -m pytest -q tests/test_validation.py tests/test_validation_metadata.py
```

Optional verification groups:

```bash
MEDIAFORGE_CLI_PACKAGING_TESTS=1 python -m pytest -q tests/test_packaging.py
MEDIAFORGE_CLI_NETWORK_TESTS=1 python -m pytest -q tests/test_network_optional.py
```

Packaging tests build and install distributions in clean environments and need
package-index access. Live-network tests require an external media URL and
should not be required for routine deterministic changes.

## Guidelines

- Keep changes focused and preserve existing public APIs and exception
  contracts unless a change is explicitly justified and documented.
- Do not weaken SSRF/network protections, credential redaction, bounded
  subprocess capture, concurrent download isolation, or safe output
  publication to simplify code.
- Add regression tests for behavior changes and security fixes.
- Prefer small private helpers over broad generic utilities; keep
  domain-specific exception mapping in its domain module.
- Preserve cross-platform path, permission, encoding, and process behavior
  even when developing on one operating system.
- Do not commit secrets, local environments, generated caches, downloaded
  media, or build artifacts. Check `git status` and review the diff before
  committing.

## Reporting issues

Use GitHub Issues for reproducible bugs and feature requests. For suspected
security vulnerabilities, follow [SECURITY.md](SECURITY.md) and avoid posting
credentials or private URLs in public issues.
