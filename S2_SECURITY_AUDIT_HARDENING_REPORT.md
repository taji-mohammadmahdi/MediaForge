# S2 Security Audit and Hardening Report

Scope: continuation of S2 only. No S3 credential-leakage work, general
refactoring, Ruff/CI integration, release/version changes, tags, GitHub
Releases, or PyPI publication were performed.

## 1. Initial repository and Git state

Verified before any audit modification:

- Working directory: `/Users/mehdi/Desktop/python/MediaForge`
- Branch: `release/0.1.0` (tracking `origin/release/0.1.0`)
- Starting HEAD: `2e3e84e6e848ce78b7558fb2f27f17c80bcca877`
  (`fix(security): protect against SSRF and private network access`)
- `main` / `origin/main`: `8b67e094e5a86b3231ea527c73dcdf1705da4c8a`
- Origin: `git@github.com:taji-mohammadmahdi/MediaForge.git`
- Working tree: clean
- Recent history inspected: `2e3e84e`, `6c2934b`, `ae633c0`, `3e9ac82`,
  `7672cc8`, `0106141`
- Read `S2_SSRF_PROTECTION_REPORT.md`, `src/mediaforge/_network.py`, the
  existing integration points, and `tests/test_ssrf.py` completely.
- No branch switch, reset, rebase, amend, or discard was performed.

## 2. Threat model

MediaForge treats the user-supplied HTTP(S) URL and all URLs discovered by
yt-dlp extractors, redirects, manifests, and segments as untrusted. A caller
or malicious response could try to make any network-capable component reach:

- Loopback (`127.0.0.0/8`, `::1`), private LAN/cloud networks (`10/8`,
  `172.16/12`, `192.168/16`, `fc00::/7`), link-local/metadata
  (`169.254/16`, `fe80::/10`), unspecified, reserved, multicast,
  special-use ranges, and IPv4-mapped/6to4/Teredo/NAT64 embedded addresses.
- Localhost/internal hostnames and alternative numeric IP representations.
- Restricted destinations reached through redirects, extractor-generated
  URLs, HLS/DASH manifests, or media segments.
- Restricted addresses reached after client-side validation through DNS
  rebinding, connection retries, or proxy-side resolution.
- Network access made independently by FFmpeg/FFprobe or other external
  processes outside the Python request handler.

Trust boundaries after this audit:

1. **URL policy** (`validate_media_url`/`validate_public_url`): syntactic,
   scheme, literal-address, localhost/internal-name, and special-use checks.
   Pure and DNS-free.
2. **Direct socket boundary**: every direct in-process request goes through
   the guarded urllib handler, resolves at connection time, requires every
   DNS answer to be public, and connects to a vetted sockaddr (pinning).
3. **Redirect boundary**: every redirect target is validated and its next
   hop is resolved/classified/pinned for direct connections.
4. **Downloader boundary**: `SecureYoutubeDL.dl` only permits verified
   in-process native downloaders; unverified external-process/WebSocket/
   FFmpeg fallback downloaders are rejected before spawn.
5. **Explicit proxy boundary**: optional explicit proxy is trusted
   infrastructure. Target hostnames are pre-validated client-side and
   redirect targets are pre-validated, but proxy-side DNS/connection is
   outside client socket pinning.
6. **Local media-tool boundary**: MediaForge invokes FFmpeg/FFprobe on
   validated local regular files with an explicit local protocol whitelist.
7. **Outside enforceable boundary**: optional external extractor helpers
   (for example PhantomJS) and yt-dlp plugins/custom extractor code that
   makes direct network calls; deployment-level egress controls are required
   if those are used.

## 3. Complete network execution-path inventory

| Component / path | Initiator | DNS resolver / destination chooser | Validation point | Status |
| --- | --- | --- | --- | --- |
| `extract_media` initial URL | MediaForge + yt-dlp | Local `getaddrinfo` in guarded connection | Syntactic before yt-dlp; DNS/IP immediately before connect; pinned | Protected and verified |
| yt-dlp extractor HTTP(S) requests | yt-dlp `YoutubeDL.urlopen` → `SecureYoutubeDL` UrllibRH | Local guarded `getaddrinfo`; vetted sockaddr chosen by `_guarded_create_connection` | Every request URL and every connection; redirects revalidated | Protected and verified |
| Extractor-generated API/webpage/player URLs | yt-dlp extractor | Same guarded handler | Same request/connection boundary | Protected and verified |
| Native HTTP download (`HttpFD`) | yt-dlp downloader | Same guarded handler | Same request/connection boundary | Protected and verified |
| Native HLS download (`HlsFD`, manifest/variants/segments/keys) | yt-dlp `HlsFD` → `ydl.urlopen` | Same guarded handler | Same request/connection boundary; manifest/segment URLs validated | Protected and verified (local public HLS success + private segment block) |
| HLS fallback to `FFmpegFD` | `HlsFD` on DRM/unsupported/live conditions | FFmpeg would resolve/connect independently | `dl` sends `ffmpeg_location=""` sentinel; fallback fails closed and is mapped to policy error | Protected/fail-closed (local DRM manifest test) |
| Native DASH/F4M/ISM/MHTML/live-chat URL downloaders | yt-dlp native downloaders | Same guarded handler | Downloader allowlist + request URLs prevalidated; all traffic uses `ydl.urlopen` | Protected by architecture; HTTP/HLS fixture-verified, other native classes not individually fixture-tested |
| Native HLS live (`is_live`) | yt-dlp selects `FFmpegFD` | FFmpeg would resolve/connect independently | `SecureYoutubeDL.dl` rejects before object/spawn | Restricted/disabled by policy (tested) |
| RTMP/RTMPE (`RtmpFD`) | yt-dlp `RtmpFD` → external `rtmpdump` | External `rtmpdump` | `SecureYoutubeDL.dl` rejects before spawn | Restricted/disabled by policy (tested) |
| WebSocket/WebSocket fragment downloaders | yt-dlp WebSocket/FFmpegSink/Niconico/FC2 downloaders | Direct `websockets`/FFmpeg or unavailable handlers | `SecureYoutubeDL.dl` rejects before spawn | Restricted/disabled by policy (WebSocket tested; Niconico/FC2 same allowlist) |
| External downloader selection (`curl`/`wget`/etc.) | yt-dlp if configured | External binaries | `external_downloader` defaults to native and downloader allowlist rejects non-native classes | Restricted/disabled by policy |
| Ambient proxy environment (`HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY`/`NO_PROXY`) | yt-dlp previously read from environment | Proxy would resolve/connect | `SecureYoutubeDL` and public APIs set `"proxy": ""` by default; proxy endpoints ignored | Restricted/disabled by policy (tested for extraction and download) |
| Explicit HTTP proxy to HTTP target | yt-dlp/urllib `ProxyHandler` | Client resolves target hostname for preflight; proxy performs actual connection | Request target preflight; redirect target preflight; proxy endpoint explicitly allowed | Protected with documented limitations (trusted proxy; tested public/restricted redirect/auth/private proxy host) |
| Explicit HTTP proxy CONNECT to HTTPS target | yt-dlp/urllib `ProxyHandler` + `HTTPSConnection` | Client preflights target; proxy receives CONNECT host | Preflight target; CONNECT request path tested; TLS end-to-end not locally completed | Protected with documented limitations (proxy-side resolution; full TLS tunnel unverified) |
| Explicit SOCKS proxy (`socks4/5`, `socks5h`) | yt-dlp/urllib SOCKS connection | Proxy can perform remote DNS | Proxy URL validated; target preflight for proxy requests; proxy-side DNS not pinned | Protected with documented limitations; no local SOCKS fixture executed |
| MediaForge FFmpeg merge/remux inputs | MediaForge FFmpeg subprocess | Local files only; OS resolves nothing | `_validate_input_file` requires existing regular local file; commands include `-protocol_whitelist file,crypto,data` before every input | Protected and verified (command assertions, existing integration tests) |
| MediaForge FFprobe inspect/validate inputs | MediaForge FFprobe subprocess | Local file path | `_inspect_output_path` requires local file; command includes `-protocol_whitelist file,crypto,data` | Protected and verified (command assertion) |
| Local FFmpeg/FFprobe playlist-like input | FFmpeg/FFprobe demuxer | Could resolve embedded URLs without whitelist on some builds | Explicit local protocol whitelist excludes HTTP(S) | Protected by explicit command policy; build-independent constraint |
| Optional extractor PhantomJS helper (openload/iqiyi/pornhub/douyutv) | yt-dlp extractor invokes `phantomjs` | PhantomJS/WebKit independently | Outside Python handler; optional executable not installed here | Outside enforceable boundary when executable is present |
| yt-dlp plugins/custom extractor code making direct sockets | Plugins/extractors | Their own resolver | Not intercepted by `SecureYoutubeDL` | Outside enforceable boundary |
| yt-dlp JS runtime subprocesses (node/deno/bun) | yt-dlp JS runtime helpers | Local JS computation; remote components default disabled by MediaForge options | `remote_components` default `set()`; no remote component download enabled by MediaForge | Outside network boundary; remote component downloads disabled |

## 4. Proxy security assessment

### Findings

- The previous implementation inherited yt-dlp's ambient proxy discovery from
  `HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`, and system proxy settings. The
  handler validated the target hostname locally and allowed the proxy endpoint,
  but the proxy performed the actual target DNS/connection. The client could
  not guarantee the proxy's final destination was public. A localhost/private
  proxy was intentionally allowed, and proxy-side DNS rebinding or
  split-horizon DNS could reach a private destination not represented by the
  local socket-pinned address.
- Explicit HTTPS-proxy URL schemes (`https://proxy`) are not supported by
  yt-dlp's urllib handler; accepting them in validation would pass validation
  and later fail at runtime with a dependency-specific message.

### Hardening policy

- **Default mode:** MediaForge now configures yt-dlp with `"proxy": ""`, so
  ambient proxy environment variables and system proxy settings are ignored.
  All requests are direct through the guarded handler with local DNS validation
  and IP pinning. This is a predictable, verified policy and a documented
  compatibility change for environments that previously relied on ambient
  proxies.
- **Explicit proxy mode:** `extract_media(..., proxy=...)`,
  `download_media(..., proxy=...)`, and CLI `--proxy URL` accept an explicit
  `http`, `socks4`, `socks4a`, `socks5`, or `socks5h` proxy URL. Proxy
  credentials are supported (tested with a `Proxy-Authorization: Basic ...`
  header). Proxy hostnames may resolve to loopback/private addresses because
  the proxy is explicitly trusted infrastructure.
- For explicit proxy requests, target hostnames are pre-resolved and must be
  public **before** the proxy connection; redirect targets are validated and
  preflight-resolved when routed through a proxy. HTTP proxy CONNECT requests
  for HTTPS targets were observed reaching the proxy after target preflight.
- Proxy-side DNS, proxy forwarding decisions, and proxy response content are
  outside the client's enforceable boundary. This is documented as protected
  with limitations, not as a guarantee of the proxy's final destination.

## 5. FFmpeg and external-process security assessment

- MediaForge's own FFmpeg/FFprobe calls take validated local regular file
  paths; URL strings are not accepted as inputs.
- FFmpeg/FFprobe now explicitly receive
  `-protocol_whitelist file,crypto,data` before each input for inspect,
  validate, merge, and remux operations. This removes reliance on
  build-specific default local whitelists and prevents local HLS/container
  inputs from opening remote HTTP(S) resources. This is a compatibility
  tightening: local formats requiring other protocols are not supported by
  this policy.
- yt-dlp's external-process downloaders are controlled at
  `SecureYoutubeDL.dl`: only verified in-process native downloader classes
  (`HttpFD`, `HlsFD`, `DashSegmentsFD`, `F4mFD`, `IsmFD`, `MhtmlFD`,
  `BunnyCdnFD`, `SoopVodFD`, `YoutubeLiveChatFD`) are allowed.
  - `FFmpegFD` (`live HLS`, `rtmp_ffmpeg`, section ranges, merge) is
    rejected before downloader creation.
  - `RtmpFD` (`rtmp`/`rtmpe`) is rejected before `rtmpdump` spawn.
  - `WebSocketFragmentFD`, `NiconicoLiveFD`, and `FC2LiveFD` are rejected
    before their direct WebSocket/FFmpeg paths can run.
  - `HlsFD`/`BunnyCdnFD`/`SoopVodFD` receive a `params` copy with
    `ffmpeg_location=""`, so any internal HLS fallback to `FFmpegFD` fails
    closed instead of spawning FFmpeg; the resulting failure is mapped to a
    clear `RestrictedNetworkError`/`NetworkError` message.
- All selected format/fragment URLs are validated before downloader execution.
- **Outside enforceable boundary:** optional `phantomjs` used by legacy
  extractors (openload, iqiyi, pornhub, douyutv) can independently load page
  resources/follow network behavior when installed; yt-dlp plugins/custom
  extractor code making direct network calls are also outside the handler.
  Neither was installed/exercised in this environment. JS runtime subprocesses
  (node/deno/bun) run local solver code; remote component downloads are
  disabled by default (`remote_components` empty) by MediaForge options.

## 6. yt-dlp handler coverage assessment

- `SecureYoutubeDL` continues to override `build_request_director` with a
  single guarded `UrllibRH` named `Urllib`, so optional `requests`,
  `curl_cffi`, or `websockets` request handlers cannot silently change which
  request implementation runs for HTTP(S).
- `SecureYoutubeDL.__init__` also supplies secure defaults (`proxy=""`,
  `external_downloader={"default": "native"}`) for direct instantiation.
- A subprocess test blocks importing `requests` and confirms the handler set
  remains `['Urllib']`, proving handler selection is independent of that
  optional dependency's availability. WebSocket fragment downloads are
  explicitly rejected even when optional `websockets` might be installed.
- yt-dlp `YoutubeDL.urlopen` remains the common request entry point for
  extractors and native downloaders. Handler fallback is restricted by
  `SecureYoutubeDL.dl` for downloader paths; any unsupported downloader fails
  closed with a clear protocol/downloader error rather than bypassing.
- Direct usage of yt-dlp outside `SecureYoutubeDL` or custom extractor/plugin
  socket code remains outside the enforced boundary.

## 7. DNS and connection-pinning assessment

- `resolve_and_validate_host` calls `socket.getaddrinfo` at connection time,
  rejects empty results/resolution errors, rejects any non-public answer in a
  multi-address response, and returns all vetted records.
- `_guarded_create_connection` creates a socket to the vetted `sockaddr`
  directly; it does not resolve the hostname again. Connection retries only
  try other vetted public addresses, and failed sockets are closed.
- `HTTPSConnection` wraps the pinned socket with the original hostname for
  SNI/certificate verification; DNS is not re-resolved during TLS setup.
- Redirect targets form a new request/connection and are revalidated and
  re-pinned. Multiple fragment threads independently resolve/validate/pin
  their own connections. No connection pooling bypass was found in the
  urllib handler path.
- Python 3.11's `ipaddress` classified `fec0::/10`, `192.88.99.0/24`,
  `192.0.0.9`, `2001:20::/28`, and `2001:1::1/2` as globally reachable.
  Explicit special-use networks and `is_site_local` checks were added.
- Added tests verify mixed DNS answers reject before socket creation,
  connection retry uses only vetted public addresses, and public IPv6
  connections use the vetted sockaddr.

## 8. Identified bypasses and reproduction steps

### Bypass 1: Ambient proxy bypass of direct IP pinning

- **Issue:** yt-dlp read `HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY`/system proxy
  settings. MediaForge prevalidated the target hostname locally, then connected
  to the proxy endpoint (localhost/private proxy endpoints were allowed).
  The proxy resolved and reached the final destination without client socket
  pinning; proxy-side DNS rebinding or split-horizon DNS could reach a private
  destination.
- **Reproduction:** Configure a local proxy fixture, set `HTTP_PROXY`/
  `HTTPS_PROXY` to it, and call `extract_media`/`download_media` without an
  explicit proxy. The request was routed through the proxy rather than direct.
- **Fix:** Default direct connections ignore ambient proxies (`proxy=""`);
  explicit `proxy=`/`--proxy` selects trusted proxy mode with target preflight
  and documented proxy-side limitations. Tests verify env proxies are ignored
  for both extraction and download, and explicit proxy public/restricted/auth/
  redirect/private-proxy-host/HTTPS-CONNECT scenarios.

### Bypass 2: External-process downloaders outside the Python handler

- **Issue:** `external_downloader={"default": "native"}` did not prevent
  `FFmpegFD` for live HLS/rtmp_ffmpeg/section ranges or HLS fallback, and did
  not prevent `RtmpFD` (external `rtmpdump`) or WebSocket/Niconico/FC2 special
  downloaders (direct websockets and FFmpegSink). Those processes could resolve
  and connect independently of guarded Python handlers.
- **Reproduction:** Select an RTMP/live-HLS/WebSocket format or an HLS manifest
  that triggers the internal FFmpeg fallback; the relevant external path was
  selected and could connect outside `SecureYoutubeDL`. Tests now exercise
  synthetic RTMP/live-HLS/WebSocket infos and a local DRM-HLS fixture.
- **Fix:** Downloader allowlist plus fail-closed HLS FFmpeg sentinel and
  explicit protocol rejection before spawn; cleanup after rejection verified.

### Bypass 3: Local FFmpeg/FFprobe commands relied on implicit build whitelist

- **Issue:** Local FFmpeg/FFprobe commands did not pass an explicit
  `-protocol_whitelist`; a local playlist/container input could depend on
  build-specific default protocol handling.
- **Reproduction:** Pass a local `.m3u8` referencing an HTTP segment to the
  installed tools; default local whitelist observation motivated explicit
  flags. The commands now include `-protocol_whitelist file,crypto,data`
  before every input, and tests assert the exact command lists.

### Bypass 4: Special-use address ranges accepted

- **Issue:** `ipaddress.is_global` is true for IPv6 site-local `fec0::/10`,
  IPv4 6to4 relay `192.88.99.0/24`, some `192.0.0.0/24` addresses,
  ORCHIDv2 `2001:20::/28`, and PCP/TURN anycast `2001:1::1/2`.
- **Reproduction:** `validate_media_url("http://[fec0::1]/")` and equivalent
  URLs were accepted by the previous classifier. New tests reject these URLs
  and classify the addresses restricted.

### Bypass 5: Unsupported HTTPS proxy URL scheme accepted by validation

- **Issue:** A `https://proxy...` URL can be a valid proxy URL syntactically
  but yt-dlp's urllib handler rejects HTTPS proxy schemes at request time
  (it requires requests/curl_cffi for HTTPS proxies).
- **Reproduction:** Passing an `https://` proxy URL previously passed
  validation and then raised `RequestError: To use an HTTPS proxy ...`.
- **Fix:** `validate_proxy_url` now accepts only the implemented
  `http`/`socks4`/`socks4a`/`socks5`/`socks5h` schemes and rejects invalid
  values before request construction. This is a documented compatibility
  constraint.

### Bypass 6: Optional-dependency behavior

- **Issue:** Optional request handlers and direct WebSocket downloaders could
  alter behavior depending on installed packages.
- **Fix/evidence:** Handler replacement is independent of `requests`
  availability (subprocess test with requests blocked), and WebSocket
  downloader paths are rejected by policy regardless of optional package
  installation. No optional package bypass remains for HTTP(S) requests.

## 9. Root causes

- Ambient proxy inheritance was implicit and not modeled as a security
  boundary; preflight validation did not control the proxy's actual connection.
- yt-dlp downloader selection is separate from its request handler; setting a
  native preference did not disable every external/special downloader or HLS
  fallback.
- Local FFmpeg/FFprobe protocol handling was left to tool defaults instead of
  explicit application arguments.
- Python's `is_global` classification includes some special-use ranges that
  are not suitable public web destinations.

## 10. Implementation decisions and technical justification

- **Explicit proxy API with secure default:** Adding optional `proxy` keyword
  arguments to `extract_media`/`download_media` and `--proxy` to CLI info/
  download preserves proxy capability while making default behavior direct,
  deterministic, and locally pinned. Existing callers remain compatible
  because the parameter is optional and `None` preserves their previous
  no-proxy interface. Ambient env proxy suppression is documented as a
  compatibility change.
- **Trusted proxy policy:** Proxy endpoints are allowed even when localhost/
  private because a user-selected proxy must be reachable; target hostnames
  are still prevalidated locally and redirect targets prevalidated. The
  residual proxy-side DNS limitation is explicitly documented rather than
  overclaimed.
- **Downloader allowlist in `SecureYoutubeDL.dl`:** Copying yt-dlp's short
  `dl` method (with progress hooks/headers behavior preserved) lets MediaForge
  validate downloader selection before spawning anything. Unverified classes
  fail closed with a clear `RestrictedNetworkError`, and HLS wrappers use a
  `params` copy with `ffmpeg_location=""` to disable fallback without changing
  MediaForge's own FFmpeg paths.
- **Explicit local protocol whitelist:** Finding every `-i` input and the
  FFprobe input and inserting `-protocol_whitelist file,crypto,data` is a
  minimal, explicit execution-boundary constraint; existing tests were
  updated to assert the exact new commands rather than weakened.
- **Address policy expansion:** Explicit special-use networks and site-local
  property checks close Python-version-dependent gaps; existing conservative
  mixed-DNS, 6to4, mapped, and NAT64 protections remain.
- **Proxy URL validation:** Rejecting unsupported proxy schemes early turns a
  late dependency-specific failure into a predictable validation error. Proxy
  authentication remains delegated to yt-dlp/urllib; the audit test verifies a
  basic `Proxy-Authorization` header reaches the proxy.

## 11. Created, modified, and deleted files

Created:

- `tests/test_ssrf_audit.py` — 58 adversarial S2 audit regression tests.
- `S2_SECURITY_AUDIT_HARDENING_REPORT.md` — this report.

Modified:

- `src/mediaforge/_network.py` — explicit proxy validation/API support,
  special-use ranges, secure `SecureYoutubeDL` defaults, downloader allowlist
  and URL validation in `dl`, HLS fallback fail-closed handling, and shared
  local media protocol whitelist constant.
- `src/mediaforge/extraction.py` — optional `proxy`, secure yt-dlp options
  with ambient proxy disabled, updated docs/validation.
- `src/mediaforge/downloader.py` — optional `proxy`, secure yt-dlp options
  with ambient proxy disabled, updated validation/docs.
- `src/mediaforge/validation.py` — explicit local FFprobe protocol whitelist.
- `src/mediaforge/ffmpeg.py` — explicit local FFmpeg protocol whitelist before
  every merge/remux input.
- `src/mediaforge/cli/_common.py` — proxy argument validator.
- `src/mediaforge/cli/info.py` — `--proxy` option and forwarding.
- `src/mediaforge/cli/download.py` — `--proxy` option and forwarding.
- `tests/test_ffmpeg.py` — expected command lists updated to include the
  explicit protocol whitelist before each input (two merge/remux expectations;
  assertions remain exact and stronger).
- `tests/test_validation.py` — expected FFprobe command updated to include
  the explicit protocol whitelist.
- `README.md` — proxy/default-direct policy, protocol restrictions, local
  protocol whitelist documentation, troubleshooting, and test listing.

Deleted: none.

## 12. Tests added and exact results

Added `tests/test_ssrf_audit.py` (58 collected tests):

- `TestSpecialRangesAndProxyValidation` (31 cases): special-use address/URL
  rejection, valid/invalid proxy URL validation, proxy type validation,
  secure default options for extraction/download, CLI proxy option parsing.
- `TestProxyBoundaries` (10 tests): explicit proxy public destination success,
  proxy authentication header forwarding, private proxy hostname allowance,
  restricted destination blocked before proxy connect, ambient proxy env
  ignored (extraction and download), public/private redirects through proxy,
  explicit proxy download success, HTTP CONNECT path for HTTPS target.
- `TestExternalProcessBoundaries` (6 tests): RTMP rejected before external
  spawn, WebSocket fragment downloader rejection, live HLS rejection before
  FFmpeg, DRM HLS fallback fail-closed without FFmpeg, native public HLS
  success, FFprobe local protocol whitelist command.
- `TestDnsAndPinningAudit` (7 tests): connection retry over vetted addresses,
  mixed DNS rejection before socket creation, redirect restricted IPv6/mapped/
  scheme-relative literal blocking.
- `TestOptionalDependencyIndependence` (1 test): subprocess with requests
  import blocked still exposes only the `Urllib` handler.
- `TestCliProxyForwarding` (3 tests): info/download CLI proxy forwarding and
  invalid proxy argument rejection.

Existing test expectations updated only to assert the new explicit FFmpeg/
FFprobe protocol-whitelist arguments; no assertions were weakened or skipped.

## 13. Complete test-suite results

Environment: macOS arm64, Python 3.11.18 from `.venv`, yt-dlp `2026.12.12`.

- Repeated combined S2/audit suite (5 consecutive runs):
  - Command: `for i in 1 2 3 4 5; do .venv/bin/python -m pytest -q
    -p no:cacheprovider tests/test_ssrf.py tests/test_ssrf_audit.py; done`
  - Result: **`181 passed` each run** (durations: 3.18s, 3.18s, 3.01s,
    3.02s, 3.12s). Existing S2 tests: 123; new audit tests: 58.
- Focused existing suites:
  - Command: `.venv/bin/python -m pytest -q -p no:cacheprovider
    tests/test_extraction.py tests/test_downloader.py
    tests/test_validation.py tests/test_validation_metadata.py
    tests/test_ffmpeg.py tests/test_cli.py tests/test_cli_integration.py
    tests/test_cli_encoding.py tests/test_end_to_end.py
    tests/test_progress_integration.py tests/test_real_progress_integration.py
    tests/test_ffmpeg_integration.py tests/test_platform_compat.py
    tests/test_edge_case_hardening.py`
  - Result: **`1135 passed in 4.30s`**.
- Full default suite:
  - Command: `.venv/bin/python -m pytest -q -p no:cacheprovider -rs`
  - Result: **`1883 passed, 11 skipped in 16.11s`**.
  - The 11 skips are existing opt-in tests: 3 in `tests/test_network_optional.py`
    (`MEDIAFORGE_NETWORK_TESTS=1`) and 8 in `tests/test_packaging.py`
    (`MEDIAFORGE_PACKAGING_TESTS=1`).
  - Baseline before audit hardening: 1825 passed, 11 skipped; increase is
    exactly the 58 new audit tests. No existing test failures.
- `py_compile`:
  - Command: `.venv/bin/python -m py_compile
    src/mediaforge/_network.py src/mediaforge/extraction.py
    src/mediaforge/downloader.py src/mediaforge/validation.py
    src/mediaforge/ffmpeg.py src/mediaforge/cli/_common.py
    src/mediaforge/cli/info.py src/mediaforge/cli/download.py
    tests/test_ssrf.py tests/test_ssrf_audit.py tests/test_ffmpeg.py
    tests/test_validation.py`
  - Result: success (`PY_COMPILE_OK`).
- `python -m pip check`: `No broken requirements found.` (pip cache ownership
  warning only).
- `git diff --check`: clean (`DIFF_CHECK_OK`).
- Line-length check: no changed source/test line exceeded 100 characters.
- Ruff: unavailable (`No module named ruff`), not run.

## 14. Compatibility changes

- **Ambient proxies disabled by default:** `HTTP_PROXY`/`HTTPS_PROXY`/
  `ALL_PROXY`/`NO_PROXY` and system proxy settings are ignored by MediaForge's
  yt-dlp operations unless an explicit `proxy=` or CLI `--proxy URL` is
  provided. This is required for predictable direct IP pinning.
- **Explicit proxy schemes:** `http`, `socks4`, `socks4a`, `socks5`, and
  `socks5h` are accepted. `https://` proxy URLs are rejected at validation
  because yt-dlp's urllib handler does not support HTTPS proxies; HTTP proxy
  URLs are used for HTTP targets and for HTTPS CONNECT tunneling.
- **Downloader policy:** RTMP/RTMPE, live HLS, WebSocket fragment, Niconico/FC2
  live, external-downloader selections, and HLS fallback to FFmpeg are rejected
  by policy before external-process spawn. Native HTTP/HLS/DASH/F4M/ISM/MHTML/
  live-chat paths remain allowlisted; HTTP/HLS are fixture-verified, while the
  other native classes rely on the same guarded `ydl.urlopen` path.
- **Local media protocol tightening:** MediaForge FFmpeg/FFprobe commands now
  explicitly allow only `file,crypto,data` protocols for local inputs; local
  formats requiring another protocol are rejected by the tools.
- **Public API:** new optional `proxy` keyword arguments (default `None`) and
  CLI `--proxy` option are backward compatible; existing calls without proxy
  retain their signature and return/error contracts, except that ambient proxy
  environment variables are no longer used.

## 15. Remaining attack surfaces

- Proxy-side final destination/DNS/content cannot be verified by the client;
  an explicit proxy is trusted infrastructure. A deployment that needs a
  guarantee through a proxy must enforce egress policy at the proxy/firewall.
- Optional PhantomJS external extractor helper can make its own network
  requests if installed; yt-dlp plugins/custom extractor code doing direct
  sockets are outside the handler boundary. Network-level egress controls are
  required if these are enabled.
- JS runtime subprocesses (node/deno/bun) run local solver code; remote
  components are disabled by default in MediaForge options, but a caller could
  alter yt-dlp parameters only if using internal APIs outside the public
  MediaForge API.
- Native DASH/F4M/ISM/MHTML/live-chat downloaders are allowlisted and use the
  guarded request handler by design, but only HTTP and HLS were exercised
  against local fixtures; individual protocol edge cases remain unverified.
- DNS resolver and TLS behavior are platform-dependent; only macOS/Python
  3.11.18 was executed.
- Application-level policy does not sandbox arbitrary local extractor/plugin
  code or OS-level proxies; deployment-level egress firewall/container policy
  remains the defense-in-depth recommendation.

## 16. Deployment-level security requirements

- For strict SSRF isolation in hostile multi-tenant or server-side deployments,
  run MediaForge in a network namespace/container/firewall with egress rules
  denying loopback, private, link-local, metadata, and special-use destinations
  at the OS/host network layer. Application validation is defense in depth,
  not a substitute for network egress policy if untrusted plugins, PhantomJS,
  proxies, or future subprocesses are introduced.
- If an explicit proxy is deployed, configure the proxy itself with equivalent
  public-destination egress rules or require the proxy to be trusted; MediaForge
  does not control proxy-side resolution or forwarding.
- Disable or audit optional yt-dlp plugins/PhantomJS in environments where
  untrusted external helper processes can access the network.

## 17. Explicit limitations and unverified assumptions

- Verified only on macOS arm64 with Python 3.11.18 and yt-dlp `2026.12.12`.
  Windows, Linux, and Python 3.12–3.14 were not run.
- Live public network tests (3 in `tests/test_network_optional.py`) and
  packaging installation tests (8) were skipped. Real public HTTPS/TLS,
  live-site extractors, real DASH/F4M/ISM/MHTML downloads, and proxy TLS
  certificate validation through a real CONNECT tunnel were not executed.
- Proxy authentication was verified for HTTP basic proxy authorization with
  a local proxy fixture; HTTPS proxy URL scheme is intentionally unsupported.
  SOCKS proxy runtime behavior was validated syntactically but not executed
  end-to-end against a SOCKS fixture.
- The `ffmpeg_location=""` fallback disable relies on yt-dlp internal
  downloader behavior; tested with `2026.12.12`, not the declared minimum
  `yt-dlp>=2024.1.1`.
- Local FFmpeg/FFprobe protocol whitelist behavior on unusual media formats
  outside normal media/container processing was not exhaustively tested; it is
  an explicit restriction, so unsupported local protocols fail closed.
- Optional external helpers/plugins and JS runtime network behavior are
  outside the application's enforceable security boundary and were not
  exercised in this environment.
- This audit does not claim complete SSRF immunity; it documents verified
  in-process protections and the remaining deployment/optional-helper
  boundaries above.

## 18. Final commit hash and Git state

- The audit hardening change is a single focused commit on `release/0.1.0`
  with parent `2e3e84e6e848ce78b7558fb2f27f17c80bcca877`, subject:
  `fix(security): harden SSRF execution boundaries`
  and the required four-line body.
- Files included: `src/mediaforge/_network.py`,
  `src/mediaforge/extraction.py`, `src/mediaforge/downloader.py`,
  `src/mediaforge/validation.py`, `src/mediaforge/ffmpeg.py`,
  `src/mediaforge/cli/_common.py`, `src/mediaforge/cli/info.py`,
  `src/mediaforge/cli/download.py`, `tests/test_ssrf_audit.py`,
  `tests/test_ffmpeg.py`, `tests/test_validation.py`, `README.md`, and this
  report. Only explicitly reviewed files are staged (never `git add .` or
  `-A`).
- This report is part of that commit, so its own SHA cannot be embedded
  without self-reference. The exact final SHA, push result, local/remote hash
  equality, clean-tree confirmation, and unchanged `main`
  (`8b67e094e5a86b3231ea527c73dcdf1705da4c8a`) are reported in the task
  completion summary and can be verified with `git rev-parse HEAD` and
  `git ls-remote origin refs/heads/release/0.1.0`.
- No tags, GitHub Releases, PyPI publication, or `main` changes were made.
