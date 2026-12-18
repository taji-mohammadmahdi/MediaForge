# S3 Credential Redaction Report

Scope: continuation of S3 only. No S2 weakening, version change, tag,
GitHub Release, PyPI publication, merge into `main`, or unrelated
refactoring was performed. The report distinguishes verified behavior on
this Mac from unverified platforms/assumptions.

## 1. Initial repository and Git state

- Working directory: `/Users/mehdi/Desktop/python/MediaForge`
- Branch: `release/0.1.0` (tracking `origin/release/0.1.0`)
- Starting HEAD / baseline:
  `37b062b491f3e4abe78de7fde179fd3de29f62d7`
  (`fix(security): harden SSRF execution boundaries`)
- `main` and `origin/main`:
  `8b67e094e5a86b3231ea527c73dcdf1705da4c8a`
- Origin: `git@github.com:taji-mohammadmahdi/MediaForge.git`
- Starting working tree: clean
- No branch switch, reset, rebase, amend, discard, or history rewrite was
  performed.

## 2. Objective and protection requirements

Investigate and prevent sensitive URL credential/authentication data leakage
across every observable channel reachable from MediaForge diagnostics:

- URL validation errors and proxy validation errors
- yt-dlp extraction and download errors
- redirect validation and redirect errors
- HTTP(S) URLs, URL userinfo, sensitive query parameters, and fragments
- nested, percent-encoded, and double-encoded URLs
- explicit proxy credentials and proxy-related network errors
- FFmpeg/FFprobe commands, failures, timeout diagnostics, and stderr
- subprocess stderr and Python chained exceptions/tracebacks
- Rich CLI output, progress displays, info/download/process summaries,
  argument-parser errors, and debug output

Protected material includes URL usernames/passwords, proxy usernames/passwords,
and sensitive parameters such as `token`, `access_token`, `api_key`, `apikey`,
`key`, `password`, `passwd`, `secret`, `signature`, `sig`, `auth`,
`authorization`, `session`, `sessionid`, `jwt`, `credential`, `client_secret`,
and reasonable case/percent-encoding/separator variants.

Diagnostics must remain useful: scheme, host, port, path, non-sensitive query
parameters, error categories, and truncation/context markers are preserved.
A whole URL is never replaced with one opaque placeholder.

Compatibility constraints were preserved: download/extraction behavior,
explicit proxy support, SSRF protections (DNS validation, socket pinning,
redirect validation, protocol/downloader restrictions), FFmpeg/FFprobe
behavior, exception hierarchy, CLI error handling, and public APIs.

## 3. Root causes and leakage paths found

1. **Raw URL values in validation and network errors**
   - `_network.py` included the original URL/proxy string in
     `InvalidURLError`/`ValueError` messages and in redirect/network
     exceptions. Userinfo, query tokens, fragments, and malformed URL
     contents could reach CLI stderr or logged tracebacks.
   - Proxy validation messages included explicit proxy userinfo.

2. **Raw yt-dlp exception chains**
   - yt-dlp exceptions and underlying causes could retain the original URL
     in `msg`, `args`, `__cause__`, `__context__`, `__notes__`, `url`,
     `output`, `stderr`, `doc`, and other attributes.
   - Wrapping only the outer exception message did not clean
     `traceback.format_exception(...)`, which formats each chained exception
     from its own attributes.

3. **Stored metadata and functional URL conflict**
   - `MediaMetadata.source_url` and related string fields are displayed in
     CLI/library output and reprs, but the downloader needs the actual
     credentialed URL to perform an authorized download.

4. **FFmpeg/FFprobe and subprocess diagnostics**
   - FFmpeg commands/stderr, FFprobe stderr/JSON error documents, timeout
     output, and subprocess stderr could contain URLs, credentials, or
     diagnostic paths with sensitive components.
   - FFprobe stdout is functional JSON output and must remain parseable.

5. **Progress events and truncation**
   - `DownloadProgress` fields parsed from yt-dlp (`filename`, `format_id`,
     `title`, `message`) could contain URL credentials or assignments.
   - Rich terminal rendering truncated error text; redaction had to occur
     before truncation so a secret could not be partially retained.

6. **CLI rendering and parser output**
   - Info tables/descriptions, download/process summaries, processed paths,
     parser usage errors, and top-level `Error:` output could surface raw
     secrets, including secrets near truncation limits.

7. **Debug output**
   - `SecureYoutubeDL.dl` emitted a debug line containing downloader URLs.
   - `_SilentLogger` suppresses normal yt-dlp console output, but any logger
     or debug capture remains an observable channel.

8. **Unusual URL and assignment forms**
   - Single-slash, triple-slash, opaque, and whitespace-after-scheme forms
     (`https:/user:pass@host/...`, `https:///user:pass@host/...`,
     `https:user:pass@host/...`, `https:// user:pass@host/...`) can arise
     through path normalization or malformed input.
   - Percent-encoded/double-encoded nested URLs, encoded parameter names,
     sensitive fragments, proxy userinfo, standalone assignments, and
     JSON/Python-repr-style quoted assignments required explicit handling.
   - A non-sensitive assignment prefix (for example `note: token=...` or
     `error: password="..."`) previously matched the whole trailing text
     and could hide a nested sensitive assignment from redaction.

## 4. Implementation decisions and files

### Redaction primitives (`src/mediaforge/_redact.py`)

Created a shared private module with the explicit marker `REDACTED = "***"`.

- `redact_sensitive_text(text)` scans arbitrary diagnostic text.
  - URL schemes recognized: `http`, `https`, `ftp`, `ftps`, `rtmp`, `rtmpe`,
    `rtmps`, `rtmp_ffmpeg`, `ws`, `wss`, `socks4`, `socks4a`, `socks5`,
    `socks5h`, `file`, and `data`.
  - URL userinfo is replaced with `***@`, preserving host/port/path.
  - Sensitive query parameter values become `key=***`; non-sensitive
    parameters and values remain visible (unless they contain a nested
    sensitive URL/assignment).
  - Sensitive fragment values and fragment userinfo are redacted.
  - Nested and percent/double-encoded URLs are recursively processed with
    bounded decode/depth loops (`depth > 4` guard; up to 4 decode passes in
    encoded token handling and up to 3 for parameter-name decoding).
  - Standalone `name=value` and `name: value` assignments are redacted for
    sensitive names with quoted, unquoted, single-quoted, and double-quoted
    values; quoted names (JSON/Python repr style) are handled as well.
    Assignment scanning advances through non-sensitive prefixes so nested
    sensitive assignments after text such as `note:` or `error:` are not
    swallowed by a single outer match.
  - Sensitive name matching decodes percent-encoded names repeatedly,
    lowercases, strips non-alphanumerics, and checks exact names plus
    credential/token/password/signature/auth/session/API-key/secret
    suffixes.
  - Malformed URL fallback redacts `scheme://`/`scheme:/`/`scheme:`
    userinfo, query, fragment, encoded nested URLs, and assignments while
    preserving surrounding host/path context. Authority URLs with a missing
    netloc (for example triple-slash URLs) and whitespace-between-scheme
    userinfo are handled by the fallback/helper paths.
  - `redact_proxy_url(proxy)` handles credentialed proxy URLs and
    scheme-less `user:pass@proxy:port` proxy values.
  - `redact_url(url)` is provided for single-URL callers and handles
    malformed, single-slash, triple-slash, opaque, and whitespace forms
    through the same fallback.
- `redact_exception_chain_in_place(exc)` mutates exception objects in place
  while preserving object identity and exception types.
  - Traverses `BaseExceptionGroup` children, `__cause__`, `__context__`,
    `cause` (including string `cause`), and `exc_info` tuples with a seen
    set for cycle safety.
  - Handles `subprocess.TimeoutExpired` (`cmd`, `output`, `stderr`);
    Python's `TimeoutExpired.stdout` is an alias/property of `output` and is
    covered as well.
  - Handles `OSError` (`strerror`, `filename`, `filename2`).
  - Redacts common string attributes: `orig_msg`, `msg`, `message`, `url`,
    `uri`, `request_url`, `reason`, `output`, `stderr`, `proxy`,
    `filename`, `filename2`, `doc`, and `__notes__`.
  - Recursively redacts string, list, tuple, and dictionary entries in
    `args` and known attributes; sensitive dictionary keys cause their
    string values to be replaced with `***`.
  - Redaction is idempotent; `***` was chosen so Rich markup escaping and
    URL reparsing are not disrupted.

### Domain errors

- `src/mediaforge/errors.py`
  - `MediaForgeError.__init__` redacts string positional args for the whole
    domain exception hierarchy.
  - `FFmpegExecutionError.__init__` redacts `message`, each string entry in
    `command`, and `stderr` before storing them.
  - Existing exception inheritance, attributes, and cause contracts remain
    unchanged.

### URL/network and SSRF boundaries

- `src/mediaforge/_network.py`
  - `RestrictedNetworkError` redacts its message, string cause, and mutates
    an exception cause chain before storing it.
  - URL validation failure messages use redacted display strings; underlying
    parse exceptions are mutated.
  - Proxy validation returns the raw functional proxy URL while all error
    messages use `redact_proxy_url(...)`.
  - Redirect/network/download URL parse failures redact their URLs and
    mutate parse exceptions.
  - `_url_suffix` redacts original URLs in destination-blocking errors.
  - `SecureYoutubeDL.dl` redacts the debug downloader URL line and mutates
    caught downloader-selection/HLS-fallback exceptions before raising.
  - S2 scheme/address/DNS/pinning/redirect/downloader/FFmpeg-protocol
    protections were left intact.

### Extraction, metadata, and downloader

- `src/mediaforge/extraction.py`
  - `MediaMetadata` keeps the raw source URL in private
    `_raw_source_url` (`init=False`, `repr=False`, `compare=False`) and
    redacts displayed `source_url`, `webpage_url`, `id`, `title`,
    `description`, `uploader`, and `extractor`.
  - `_clean_message` redacts messages.
  - `_classify_extraction_error` mutates the full exception chain in place
    and uses redacted URL fallbacks while preserving category and host/path
    context.
- `src/mediaforge/downloader.py`
  - `_validate_download_call` validates/downloads with the raw source URL
    (`_raw_source_url` fallback) while displayed metadata remains
    redacted.
  - Download error classification mutates the chain in place and uses
    redacted URL fallbacks.
  - Filesystem/cleanup error helpers mutate `OSError`/exception chains.
  - `_clean_message` redacts.
- `src/mediaforge/formats.py`
  - `MediaFormat.__post_init__` redacts `format_note` only. Selection and
    download identity fields (`format_id`, `protocol`, `ext`, codec fields)
    are preserved for compatibility; CLI rendering redacts displayed
    values, and domain error construction redacts interpolated values.
- `src/mediaforge/progress.py`
  - `DownloadProgress.__post_init__` redacts `filename`, `format_id`,
    `title`, and `message` after type validation.
- `src/mediaforge/ffmpeg.py`
  - `_clean_diagnostic` redacts before truncation.
  - Filesystem/cleanup errors and timeout/launch exceptions mutate chains.
  - `FFmpegExecutionError` construction receives redacted diagnostics and
    redacts again in its constructor.
- `src/mediaforge/validation.py`
  - `_clean_diagnostic` redacts before truncation.
  - Filesystem/output/path resolution/FFprobe timeout/missing/permission/
    malformed-JSON branches mutate their exception chains.
- `src/mediaforge/_subprocess.py`
  - Timeout `output`/`stderr` are redacted and all subprocess error chains
    are mutated before re-raising (including timeout, launch, and other
    `BaseException` paths).
  - Returned `CompletedProcess.stderr` and `.args` are redacted; `stdout` is
    intentionally preserved for FFprobe JSON parsing.

### CLI output

- `src/mediaforge/cli/__init__.py`
  - Top-level `Error:` messages redact `str(exc)` before Rich escaping.
- `src/mediaforge/cli/_output.py`
  - `SafeArgumentParser._print_message` redacts usage/parser messages
    before writing through the encoding-safe stream.
- `src/mediaforge/cli/_progress.py`
  - Download labels and error messages are redacted; error messages are
    redacted before truncation.
- `src/mediaforge/cli/info.py`
  - All metadata fields, descriptions (before truncation), and format table
    values are redacted before Rich markup escaping/display.
- `src/mediaforge/cli/download.py`
  - Titles, format specs, displayed file paths, processed paths, and
    containers are redacted before Rich escaping/display.
- `src/mediaforge/cli/process.py`
  - Processed path, operation, container, and source paths are redacted
    before Rich escaping/display.

### Documentation

- `README.md`
  - Documents diagnostic redaction behavior, preserved context, `***`
    marker, ignore/silent limitations, and the unredacted compatibility
    surfaces (`progress_hook`, FFprobe JSON stdout, functional paths, and
    private `_raw_source_url`).
  - Adds `_redact.py` and `test_credential_redaction.py` to the project
    structure listing.

### All created and modified files

Created:

- `src/mediaforge/_redact.py`
- `tests/test_credential_redaction.py`
- `S3_CREDENTIAL_REDACTION_REPORT.md`

Modified:

- `README.md`
- `src/mediaforge/_network.py`
- `src/mediaforge/_subprocess.py`
- `src/mediaforge/cli/__init__.py`
- `src/mediaforge/cli/_output.py`
- `src/mediaforge/cli/_progress.py`
- `src/mediaforge/cli/download.py`
- `src/mediaforge/cli/info.py`
- `src/mediaforge/cli/process.py`
- `src/mediaforge/downloader.py`
- `src/mediaforge/errors.py`
- `src/mediaforge/extraction.py`
- `src/mediaforge/ffmpeg.py`
- `src/mediaforge/formats.py`
- `src/mediaforge/progress.py`
- `src/mediaforge/validation.py`

No dependency files, packaging metadata, version files, tags, or generated
artifacts were intentionally changed.

## 5. Redaction behavior and limitations

### Behavior

- Userinfo: `https://user:pass@example.com/path` becomes
  `https://***@example.com/path`.
- Sensitive query parameters:
  `...?v=abc123&access_token=secret&api_key=secret` becomes
  `...?v=abc123&access_token=***&api_key=***`.
- Sensitive fragments: `#access_token=secret` becomes `#access_token=***`.
- Proxy credentials: `http://user:pass@proxy:8080` becomes
  `http://***@proxy:8080`; scheme-less `user:pass@proxy:8080` becomes
  `***@proxy:8080`.
- Nested/encoded URLs are decoded/redacted and re-encoded without leaving
  the original synthetic secrets in captured output.
- Malformed single-slash/opaque URLs retain host/path context where it is
  available, e.g. `https:/***@example.com/watch?token=***`.
- Assignments: standalone, URL-query, quoted-value, quoted-name/JSON-style,
  and percent-encoded-name forms are supported.
- Redaction is idempotent: applying it repeatedly does not introduce
  additional markers or corrupt non-sensitive parameters.

### Limitations and compatibility notes

- **Contextual matching, not arbitrary word redaction:** bare secret-looking
  words with no URL or credential/assignment context are not detected
  (for example, `Downloaded: SECRET.mp4`). Tests use URL or assignment
  context for progress filenames.
- **Raw compatibility surfaces:**
  - `progress_hook` receives the original yt-dlp payload unchanged.
  - `MediaMetadata._raw_source_url` and actual functional filesystem paths
    remain raw so validation/download/open operations still work.
  - `run_bounded_subprocess` returns raw `stdout` for FFprobe JSON parsing;
    `stderr` and `.args` are redacted.
  - `MediaFormat.format_id`/protocol/ext remain functional selection fields
    and are not redacted at the model layer.
- **Bounded recursive handling:** nested/encoded URL processing has bounded
  recursion/depth and decode passes to avoid unbounded work; pathological
  nesting deeper than the bounds may not be fully examined.
- **Bounded subprocess capture:** the D2 bounded stderr buffer truncates
  during capture and redacts retained text afterward. A secret split across
  the omitted head/tail boundary may appear only as a retained fragment.
  FFmpeg/FFprobe/CLI diagnostic helpers redact before their final
  truncation, but the subprocess capture boundary occurs earlier.
- **Bytes/non-string attributes:** string attributes, string list/tuple/dict
  values, and standard attrs are handled. Raw `bytes` attributes are not
  decoded/redacted; arbitrary custom objects inside exception args/attrs are
  not introspected.
- **Custom exception types:** in-place mutation covers the known standard
  and MediaForge/yt-dlp attributes listed above. A custom exception whose
  `__str__` derives text from an unlisted private attribute, or custom
  traceback formatters that print frame locals, could still surface raw
  content.
- **Conservative over-redaction:** exact sensitive names such as `key` and
  `code` can redact benign assignments/prose (for example `exit code: 1`
  becomes `exit code: ***`). Error categories and URL structure are
  preserved, but some numeric metadata in prose may be hidden.
- **`format_id` edge case:** a malicious extractor-provided `format_id`
  containing secret material is redacted when displayed/interpolated into
  domain errors, but raw `MediaFormat` attribute access/repr can still show
  the functional format ID.
- **Output filenames:** download output names use redacted metadata
  title/ID, so secrets in source URLs are not copied into generated names;
  user-provided output directories are functional paths and may contain
  environment-specific sensitive names if the caller chose them.

## 6. Threat model and remaining risks

### Assets and untrusted inputs

- Sensitive URL userinfo, query/fragment tokens, API keys, passwords,
  signatures, session/JWT values, authorization codes, and proxy
  credentials.
- Observable diagnostics: exception messages/attributes/chains, tracebacks,
  CLI stdout/stderr, Rich progress displays, FFmpeg/FFprobe diagnostics,
  subprocess stderr, and debug output.
- Inputs treated as untrusted: user-supplied media URLs, explicit proxy
  URLs, redirects, extractor-provided strings, yt-dlp/FFmpeg/FFprobe error
  text, and error documents.

### Remaining risks outside the enforceable boundary

- Users who directly log raw `progress_hook` data, `run_bounded_subprocess`
  `stdout`, raw result paths, private `_raw_source_url`, or raw `MediaFormat`/
  `DownloadResult` attributes can expose secrets intentionally exposed by
  those compatibility surfaces.
- Third-party yt-dlp plugins/custom extractors, external helper processes,
  and caller-supplied custom loggers/formatters that emit their own raw
  output are outside MediaForge's redaction boundary.
- Actual HTTP requests, proxy `Proxy-Authorization` traffic, local process
  command lines, filesystem paths, core dumps, and debugger frame locals
  necessarily contain functional data (including credentials when present)
  and are not redacted at the OS/wire level.
- Secrets that do not match recognized URL/assignment forms or exceed the
  bounded nested-encoding/decode limits may remain.
- Redaction does not replace access controls, credential rotation, log
  retention policy, or network egress controls.

## 7. New tests and coverage

Created `tests/test_credential_redaction.py` using unique synthetic
credentials (`S3USER_a91c`, `S3PASS_b72d`, `S3TOKEN_c53e`, `S3API_d44f`,
`S3FRAG_e25a`, `S3PROXY_f16b`, `S3REDIRECT_g07c`), never real secrets.
All tests assert on actual observable output/exceptions/CLI captures, not
only helper return values.

35 collected tests cover:

- **URL validation and proxy redaction:** credential-bearing invalid URLs,
  restricted-destination errors, malformed bracket URLs, single-slash,
  triple-slash, opaque, nested-query, and whitespace-after-scheme forms,
  proxy validation errors across HTTP/FTP/scheme-less forms, CLI invalid
  proxy usage errors, and preservation of a non-sensitive URL without `***`.
- **Extraction/download isolation:** yt-dlp error chain plus
  `traceback.format_exception`, fallback error messages, redacted metadata
  versus raw URL presented to the downloader, download error classification
  and cleanup, nested/double-encoded URLs, nested assignments after a
  non-sensitive prefix, exception container/dictionary arguments, and
  preserved host/path/query context.
- **CLI output:** successful info output including long description
  truncation, info error output, and download render title/path redaction.
- **Progress and debug:** progress parser error message/filename/title/repr,
  Rich terminal progress redaction before truncation, and
  `SecureYoutubeDL.dl` debug URL redaction.
- **FFmpeg/FFprobe/subprocess:** `FFmpegExecutionError` command/message/
  stderr, `inspect_media` FFprobe stderr/traceback, FFprobe timeout cause
  output/stderr/stdout aliases and `args`, FFprobe JSON error payloads,
  malformed FFprobe JSON `doc` with quoted-name JSON credentials, merge
  failure diagnostics and cleanup, and a real bounded subprocess stderr/args
  redaction with stdout preserved.
- **Proxy/redirect and repeated formats:** redirect credential errors,
  explicit proxy network error redaction preserving proxy host, the same
  secret in multiple URL/assignment formats, and percent-encoded parameter
  names/values.

Coverage percentage was not measured in this environment; the test suite
provides scenario-based coverage of all requested channels.

## 8. Verification commands and exact results

Environment:

- macOS: `Darwin 27.2.0 arm64`
- Python: `Python 3.11.18`
- pytest: `9.2.0`

Commands and results (final code state):

1. New S3 regression tests repeated five times:

```text
for i in 1 2 3 4 5; do
  .venv/bin/python -m pytest -q -p no:cacheprovider \
    tests/test_credential_redaction.py || exit 1
done
```

Result:

```text
35 passed in 0.14s
35 passed in 0.13s
35 passed in 0.13s
35 passed in 0.13s
35 passed in 0.14s
```

2. Relevant existing logging/exception/CLI/FFmpeg/FFprobe/downloader/
   extraction/progress/SSRF tests:

```text
.venv/bin/python -m pytest -q -p no:cacheprovider \
  tests/test_errors.py tests/test_cli.py tests/test_cli_encoding.py \
  tests/test_cli_progress.py tests/test_ffmpeg.py \
  tests/test_ffmpeg_integration.py tests/test_validation.py \
  tests/test_validation_metadata.py tests/test_downloader.py \
  tests/test_extraction.py tests/test_progress.py \
  tests/test_terminal_progress.py tests/test_progress_integration.py \
  tests/test_ssrf.py tests/test_ssrf_audit.py \
  tests/test_subprocess_stderr.py
```

Result:

```text
1583 passed in 15.94s
```

3. Full test suite:

```text
.venv/bin/python -m pytest -q -p no:cacheprovider
```

Result:

```text
1918 passed, 11 skipped in 16.46s
```

Skipped tests are the existing opt-in live network tests (3, require
`MEDIAFORGE_NETWORK_TESTS=1`) and packaging installation tests (8, require
`MEDIAFORGE_PACKAGING_TESTS=1`).

4. Byte-compilation check:

```text
.venv/bin/python -m compileall -q src tests
```

Result: exit code `0`.

5. Dependency check:

```text
.venv/bin/python -m pip check
```

Result:

```text
No broken requirements found.
```

Exit code `0`; pip emitted a non-fatal cache-directory ownership/permission
warning (`/Users/mehdi/Library/Caches/pip`), and the cache was disabled.

6. Whitespace/conflict-marker hygiene:

```text
git diff --check
```

Result: exit code `0` with no output.

7. Ruff availability:

```text
.venv/bin/python -m ruff --version
```

Result:

```text
/Users/mehdi/Desktop/python/MediaForge/.venv/bin/python: No module named ruff
```

Ruff was not installed in `.venv`; lint/format was not run and no claim of
Ruff compliance is made. A manual line-length check over all changed/new
Python files found no lines over the configured `line-length = 100`.

## 9. Compatibility observations

- Explicit proxy validation still returns the raw functional proxy URL to
  yt-dlp; redaction applies only to diagnostics/display.
- Downloader validation still receives the original raw source URL through
  the private `_raw_source_url` field, so credentialed downloads continue
  to use real authentication.
- yt-dlp `progress_hook` behavior remains unchanged (raw payload passed
  through), preserving the public contract while redacting the normalized
  `DownloadProgress` and CLI renderer.
- FFprobe JSON `stdout` remains raw for parsing; only stderr/diagnostic
  surfaces and exception chains are redacted.
- Existing exception classes, inheritance, and `__cause__` exception object
  identities are preserved; mutation occurs on the original objects.
- S2 SSRF protections and tests remain in place and passed unchanged in the
  relevant and full suites.
- No version, packaging, dependency, or public signature changes were made.

## 10. Unresolved findings and unverified assumptions

- Verified only on macOS arm64 with Python 3.11.18/pytest 9.2.0. Windows,
  Linux, other Python versions, and other terminal/encoding configurations
  were not run; cross-platform compatibility is inferred from existing
  cross-platform tests, not directly verified here.
- Ruff is unavailable; lint/format compliance is unverified by tooling.
- Coverage percentage is unmeasured; coverage is scenario-based.
- Live network and packaging-installation test groups were skipped by their
  existing opt-in environment gates.
- Raw `progress_hook` payloads, FFprobe stdout, functional paths, private
  `_raw_source_url`, and raw `MediaFormat` attributes remain documented
  compatibility surfaces.
- Bounded subprocess stderr capture can partially retain a secret that
  straddles the head/tail truncation boundary; the retained fragment is
  still redacted where pattern-recognizable, but a split token may not be
  fully removable.
- No unresolved test failures remain at the time of this report.

## 11. Git workflow and commit

- Only explicitly reviewed S3 files are staged; `git add .` and
  `git add -A` were not used.
- The staged diff is reviewed with `git diff --cached --stat` and
  `git diff --cached`; `git diff --cached --check` is run before commit.
- One focused commit is created on `release/0.1.0` with the exact subject:

```text
fix(security): prevent credential leakage in diagnostics
```

- The branch is pushed to `origin/release/0.1.0`; local/remote hashes,
  clean-tree confirmation, unchanged `main`, and available tags/releases are
  verified in the task completion summary and can be checked with
  `git rev-parse HEAD` and
  `git ls-remote origin refs/heads/release/0.1.0`.
- This report is part of the commit, so its own final commit SHA cannot be
  embedded without self-reference.
