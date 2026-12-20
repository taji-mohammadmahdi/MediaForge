# Security Policy

mediaforge-cli takes a defense-in-depth approach to URL handling, media-tool
execution, and diagnostic output. Security reports are welcome through the
repository's GitHub issue and security-advisory facilities.

## Reporting a vulnerability

- Prefer GitHub's private vulnerability reporting / Security Advisory feature
  for this repository when available.
- If private reporting is not available, open a concise GitHub issue using the
  repository issue tracker and avoid including credentials, private URLs, or
  other sensitive material.
- Include the affected mediaforge-cli version/commit, operating system and Python
  version, a minimal reproduction, and the observed impact.
- Redact URL userinfo, tokens, API keys, proxy credentials, and sensitive
  query/fragment values from reports and logs.

There is no separate security email address; the GitHub repository is the
canonical reporting channel.

## Security-relevant areas

- Public-destination validation, DNS resolution/IP pinning, redirects, explicit
  proxy handling, and downloader/protocol restrictions.
- Credential redaction in exception messages, chained exceptions, CLI output,
  FFmpeg/FFprobe diagnostics, progress events, and subprocess diagnostics.
- Bounded subprocess output capture and timeout cleanup.
- Concurrent download workspace isolation, exclusive path reservation, and
  atomic output publication.
- Safe FFmpeg/FFprobe temporary workspaces, output validation, and output
  permissions.

## Scope and expectations

- mediaforge-cli validates public HTTP(S) destinations for in-process requests and
  pins direct connections to validated addresses. Explicit proxies are trusted
  infrastructure; proxy-side DNS/connection and deployment-level egress policy
  remain outside mediaforge-cli's direct control.
- Optional yt-dlp plugins/custom extractors, live external services, and
  user-supplied logging of compatibility surfaces (such as raw `progress_hook`
  payloads or FFprobe JSON stdout) are outside the redaction boundary.
- Reports should distinguish verified behavior from platform-specific or
  unverified assumptions; no software can guarantee universal security.

## Disclosure

Please allow time for investigation and a coordinated fix before public
disclosure of a sensitive vulnerability. Do not include real credentials in
public issue reports, pull requests, or test fixtures.
