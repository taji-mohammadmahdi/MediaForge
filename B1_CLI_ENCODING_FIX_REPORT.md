# B1 — CLI Output Encoding Fix Report

## 1. Confirmed root cause

The CLI wrote user-visible text through two paths that did not tolerate strict
non-UTF-8 stream encodings:

- Rich `Console` instances created by `main()` (`Console()` and
  `Console(stderr=True)`) and by command defaults (`Console(stderr=True)`)
  write rendered text to their `file` via `file.write(text)`. Rich catches and
  re-raises `UnicodeEncodeError` with a `PYTHONIOENCODING=utf-8` hint; it does
  not replace unrepresentable characters. Under a strict CP1252 stream,
  Persian or other non-CP1252 metadata, paths, or error messages raised
  `UnicodeEncodeError` out of `main()` before the CLI could return an exit
  code.
- `argparse.ArgumentParser._print_message()` writes help, version, usage, and
  error text directly to the supplied stream and catches only `AttributeError`
  and `OSError`; a Unicode argument/value in an argparse usage error could
  raise `UnicodeEncodeError`.

This was a combination of Rich console file handling, argparse direct stream
writes, and the absence of a CLI-boundary encoding-safe adapter. The
underlying `sys.stdout`/`sys.stderr` encodings are chosen by Python/the
platform/environment and cannot be assumed to be UTF-8. Rich's own
`ascii_only` box/progress decisions already respect the stream encoding, but
they do not make user-visible text encodable.

CI sets `PYTHONUTF8=1`, which can mask the failure. The fix does not rely on
that setting; the new tests explicitly construct strict CP1252 streams and
also exercise a subprocess with explicit strict CP1252 wrappers independent of
the CI environment.

## 2. Affected CLI output paths

- Normal CLI informational output: `info` metadata fields and format tables,
  download file/result summaries, and processing summaries.
- Help and version output from `argparse` (`--help`, subcommand help,
  `--version`, no-command top-level help).
- Usage/argument errors from `argparse` (including Unicode argument values).
- Download progress and processing progress rendered by Rich on stderr.
- Warnings, expected MediaForge domain error messages, and `Interrupted.`
  messages rendered by the CLI error console.
- Rich markup, color styles, terminal-width detection, and live progress
  rendering.
- Direct writes to `sys.stdout`/`sys.stderr` performed by `argparse` for help,
  version, usage, and errors.
- No CLI code directly forwards subprocess stdout/stderr to the terminal;
  yt-dlp, FFmpeg, and FFprobe output is captured/parsed and rendered through
  Rich consoles or converted into CLI messages. Those rendered messages now
  pass through the same safe stream adapter.

## 3. Previous failure behavior

With strict CP1252 `sys.stdout` and an `info` result containing Persian
metadata, `render_media_info()` -> Rich `Console.print()` wrote Unicode text
through `TextIOWrapper` and raised `UnicodeEncodeError`; `main()` did not
catch it, so the CLI crashed instead of printing the metadata and returning
`0`.

With strict CP1252 `sys.stderr` and a domain error containing Persian text,
the error console's `Console.print()` raised `UnicodeEncodeError` instead of
printing `Error: ...` and returning `1`.

With strict CP1252 `sys.stdout`/`sys.stderr` and a Unicode argparse argument
causing a usage error, argparse's direct write raised `UnicodeEncodeError`
instead of exiting with code `2`.

## 4. New encoding-handling strategy

Added `src/mediaforge/cli/_output.py` with a narrowly scoped CLI output layer:

- `SafeTextStream` wraps one text stream without mutating or reconfiguring it:
  - `write(text)` first delegates the original string unchanged.
  - Only if that write raises `UnicodeEncodeError`, it retries with text
    encoded using the stream's own encoding and `errors="replace"` and decoded
    back for that encoding; if the encoding is unavailable or still cannot
    encode, it falls back to ASCII `errors="replace"`.
  - It preserves the underlying stream's `encoding` property so Rich continues
    to make the same `ascii_only` table/progress-box choices as before.
  - It delegates `isatty`, `fileno`, `flush`, and other attributes to the
    wrapped stream; `rich_proxied_file` returns the adapter itself so Rich
    does not bypass it; `flush()` delegates to the underlying stream.
- `make_console(stderr=False)` creates a Rich `Console` bound to a
  `SafeTextStream` wrapping current `sys.stdout` or `sys.stderr`. It is used
  for the main output console, the main error console, and default command
  progress consoles (`info`, `download`, `process merge`, `process remux`).
- `SafeArgumentParser` subclasses `argparse.ArgumentParser` and overrides
  `_print_message()` to write help, version, usage, and error text through
  `write_safe()` for the specific stream passed by argparse, while preserving
  argparse's `AttributeError`/`OSError` suppression behavior.

No global stream replacement, reconfiguration, or encoding/error mutation is
performed. Library imports have no side effects. Existing public functions and
command signatures are unchanged; `build_parser()` still returns an
`argparse.ArgumentParser` subclass. Exit codes, exception hierarchy, and CLI
command behavior are unchanged.

Unrepresentable characters are replaced for the target stream (for example
`?` under CP1252) rather than dropping all Unicode or crashing; representable
characters and all formatting/control sequences remain intact.

## 5. Why UTF-8 behavior remains unchanged

For UTF-8 streams, normal Persian, other Unicode text, ASCII text, Rich markup
and colors, and ANSI/progress control sequences are all representable, so the
first `SafeTextStream.write()` call delegates the exact string unchanged and
no fallback is used. The wrapper preserves the stream's encoding property
(`utf-8`), so Rich's width, box-character, color, and progress decisions are
unchanged. Existing UTF-8 tests and the new UTF-8 preservation tests pass; the
`test_utf8_output_preserves_unicode_and_ascii_exactly` test verifies exact
Persian title/uploader/description and ASCII output.

## 6. Independent stdout and stderr handling

`sys.stdout` and `sys.stderr` are wrapped independently by separate
`SafeTextStream` instances. Each wrapper calculates replacements using its
own wrapped stream's encoding, so stdout and stderr can use different
encodings (for example CP1252 stdout and UTF-8 stderr, or vice versa), and an
unencodable character on one stream does not change behavior on the other.
The main error/message console uses the stderr wrapper; command output and
summaries use the stdout wrapper; progress consoles use the stderr wrapper;
argparse writes each message to the stream it selected (stdout for
help/version, stderr for usage errors). Tests cover both mixed-encoding
directions through `make_console` and through `main` download summary/progress
output.

## 7. Files created and modified

Created:

- `src/mediaforge/cli/_output.py` — encoding-safe stream adapter, Rich console
  factory, and argparse message override.
- `tests/test_cli_encoding.py` — 15 deterministic strict-encoding, mixed
  stream, Rich markup/color, progress, isolation, and subprocess tests.
- `B1_CLI_ENCODING_FIX_REPORT.md` — this report.

Modified:

- `src/mediaforge/cli/__init__.py` — use `SafeArgumentParser` and
  `make_console` for main/error consoles.
- `src/mediaforge/cli/info.py` — use `make_console(stderr=True)` for default
  progress console.
- `src/mediaforge/cli/download.py` — use `make_console(stderr=True)` for
  default progress console.
- `src/mediaforge/cli/process.py` — use `make_console(stderr=True)` for
  default progress consoles.
- `README.md` — documented encoding-safe CLI output behavior.

No changes were made to downloader/FFmpeg/validation engine behavior, CLI
command signatures, dependencies, `pyproject.toml`, or CI configuration.

## 8. Regression tests and exact results

`tests/test_cli_encoding.py` covers:

- CP1252 stdout receiving Persian `info` metadata (unencodable characters
  produce `?` without crashing; representable ASCII remains; stderr empty; no
  `PYTHONIOENCODING` crash hint).
- CP1252 stderr receiving a Persian domain error (`Error:` retained, `?`
  replacement, stdout empty, exit code `1`).
- Mixed stdout/stderr encodings in both directions through independent
  consoles and through `main` download summary + interactive stderr progress.
- CP1252 help, exact ASCII version output, and argparse usage errors with a
  Unicode argument (exit code `2`, no crash).
- UTF-8 preservation of Persian title/uploader/description and ASCII labels.
- Real subprocess CLI invocation with explicit strict CP1252 stdout/stderr
  wrappers and `PYTHONUTF8=0`, verifying exit code `0` and decoded output.
- Rich markup/color output through the safe stream adapter for UTF-8 and
  CP1252 (ANSI color sequences preserved; Unicode preserved on UTF-8 and
  replaced on CP1252).
- Interactive CP1252 stderr progress rendering for download failure and
  processing progress; rendering remains enabled and contains ASCII labels and
  replacements without raising.
- Standard stream isolation: `main()` and importing `mediaforge.cli` do not
  replace or reconfigure `sys.stdout`/`sys.stderr`; strict error handlers
  remain strict after CLI execution.
- Safe stream fallback for a strict stream that has no `encoding` attribute.

Exact local command results (macOS, current environment):

- Focused encoding tests repeated five times:
  `tests/test_cli_encoding.py` — **15 passed** on each of five runs.
- Focused encoding tests under `PYTHONUTF8=1`: **15 passed**.
- Complete CLI test module: `tests/test_cli.py` — **142 passed**.
- Relevant CLI progress / error / integration modules:
  `tests/test_cli_progress.py`, `tests/test_terminal_progress.py`,
  `tests/test_cli_integration.py`, `tests/test_end_to_end.py`,
  `tests/test_real_progress_integration.py` — **88 passed**.
- Complete default suite: **1635 passed, 11 skipped, 0 failed** (3 existing
  opt-in network skips, 8 existing opt-in packaging skips).
- `git diff --check` — clean.
- `python -m pip check` — `No broken requirements found.`
- `py_compile` for modified CLI modules and new test module — success.
- Ruff is configured in `pyproject.toml` but not installed in `.venv` or on
  `PATH`; no ruff run was possible locally.

Synchronization is deterministic: tests use controlled `TextIOWrapper`
streams with `errors="strict"`, explicit temporary directories, and direct
mock API functions; no arbitrary sleeps or timing-dependent assertions are
used.

## 9. Platform-specific behavior and limitations

- Local verification was macOS-only; Linux runtime behavior is delegated to
  CI. The adapter uses standard Python text-stream and Rich interfaces and
  does not depend on a specific terminal encoding.
- Windows console and redirected-stream behavior is delegated to CI. The
  adapter preserves `fileno()` delegation and `rich_proxied_file` so Rich's
  existing Windows legacy-console detection remains enabled (fileno matches
  standard output/error); explicit Windows console verification was not
  possible locally.
- CP1252 replacement behavior uses the stream codec's `errors="replace"`
  character (typically `?`), with an ASCII fallback for unknown encodings.
  Representable text is never converted or dropped.
- Non-text/binary streams are outside the adapter's scope; CLI streams are
  expected to be text streams.

## 10. Remaining risks

- Characters not representable in the stream encoding are replaced (for
  example Persian becomes `?` on CP1252); this is intentional graceful
  degradation, not lossless transcoding, and depends on the stream's codec.
- Python interpreter-level tracebacks for unexpected uncaught exceptions are
  printed by the interpreter directly to its standard streams and are not
  routed through the CLI adapter; expected CLI errors, usage errors, help,
  version, progress, and normal output are routed through it.
- Streams with unusual codecs whose replacement output still cannot be encoded
  after the ASCII fallback could still raise; common terminal encodings
  (CP1252, ASCII, Latin-1, UTF-8, and other single/multibyte codecs) are
  covered.
- Rich live rendering remains subject to the existing terminal/dumb-terminal
  detection and failure-isolation behavior; this change does not alter
  progress semantics or terminal width logic.
