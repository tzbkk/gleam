# Security boundaries

## Public HTTP fetching

- **HTTP(S) only.** URLs with embedded credentials and malformed URLs are rejected; every redirect hop is fully re-validated.
- **SSRF defenses.** DNS must resolve to a public unicast address: loopback, private, link-local, reserved, multicast, and unwrapped IPv4-mapped IPv6 ranges are refused. The connection is pinned to the validated address while TLS still checks the original hostname, defeating DNS rebinding. A TCP-connect or TLS-handshake timeout may try another validated address of the same host, still pinned and verified; there is never a switch after response headers or to an unvalidated address. Proxy environment variables are ignored.
- **Configurable caps.** Defaults are 300000 response bytes, a 15-second per-fetch timeout, 5 redirect hops, a shared budget of 52 HTTP requests, and a 1-second same-host minimum interval. A robots.txt `Crawl-delay` is also honored between requests, capped at 30 seconds and never below the minimum interval.
- **Robots.txt is checked per hop before every GET**, including redirect targets. Disallow rules, 401/403/5xx answers, truncated bodies, and fetch failures cause abstention; the outcome stays unknown rather than becoming "no results" or "project dead". 404/410 means unrestricted. Host-level failures such as DNS errors, refused connections, and unsafe addresses are transport errors, not robots abstentions.

## Robots exemptions

There are exactly two exemption mechanisms:

1. The operator-owned `--robots-exempt-file` (default `robots-exempt.txt` in the working directory) lists bare hostnames. Invalid lines are usage errors (exit 2) before any run is created. Listed hosts skip the robots pre-fetch, while SSRF guards, DNS pinning, byte caps, rate limits, and timeouts still apply. This is justified only where a site's own API terms authorize programmatic access despite a blanket disallow. Each exempted fetch is marked `robots: "exempt"`, and the active exemption set is disclosed in every fetch policy record.
2. The Repology client has a tool-intrinsic exemption for the host of its configured API base, because Repology's API terms authorize programmatic access. It never enters the investigation's main fetcher: manual `fetch_url` keeps only the operator-file exemptions. Every Repology fetch discloses its effective `robots_exempt` list.

## Request initiation and trusted endpoints

- There is no autonomous crawling. Within `investigate`, explicit model tool calls initiate evidence fetches; robots checks and redirects can make additional requests within those calls. Standalone CLI modules perform only their explicitly requested operations. Each tool and module applies its own documented transport boundary rather than treating every endpoint as public web content.
- `search_web` uses a separate code path for a trusted local SearXNG instance and never follows redirects. Third-party crawling happens inside SearXNG, not in gleam's public fetcher.
- Trusted endpoints are operator-configured, never derived from fetched data: `--model-base`, `--search-base`, and `--github-api-base`. GitHub API requests still traverse the public-fetcher safety layer. The model cannot point public-URL tools at local or internal addresses.

## UDD and the model endpoint

- The UDD connection uses the pure-Python pg8000 driver and inherits zero environment: no `PG*` variables, libpq configuration files, or shell. Every query runs in a read-only transaction under a server-side statement timeout and per-statement deadline. The driver prefers TLS and falls back to plaintext only when the server refuses TLS.
- `gleam udd --sql` accepts one operator-authored query statement per flag, checked before connecting, inside the same read-only transaction and bounded by row and character caps. The model-facing `fetch_udd` tool keeps fixed templates; a tool call cannot submit SQL.
- `gleam metadata` and the `fetch_metadata` tool use the public-URL stack for the fixed Debian archive metadata host (`metadata.ftp-master.debian.org`). No robots exemption is added (its `robots.txt` answers 404, which means unrestricted); the source name, Debian version, and component are validated and percent-encoded into the path, and a 404 means the version is not in the archive metadata tree (unknown), never absence.
- The model client connects directly to the operator-configured base URL with no proxy setting. An optional `GLEAM_MODEL_API_KEY` travels only as an `Authorization: Bearer` header to that endpoint and is never written to audit records, run directories, or Results.
