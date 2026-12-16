# Gleam

[![PyPI](https://img.shields.io/pypi/v/debian-gleam.svg)](https://pypi.org/project/debian-gleam/)

Gleam is Debian QA evidence-investigation infrastructure. It collects verifiable facts about Debian packages, keeps every observation in an append-only evidence store, and runs bounded, tool-calling investigations driven by a local model on top of that store. Upstream archaeology, tracing where an orphaned Debian package's development went, is the first built-in workflow. The report it produces is a proposal for human review: nothing is confirmed automatically and no action is ever executed.

## Quick start

The CLI has nine modules: `udd`, `bts`, `repology`, `check`, `investigate`, `searxng`, `serve`, `help`, and `version`. Install the Python dependencies (trafilatura for HTML body text, markdown-it-py for README markdown, pg8000 for the UDD database connection, and PyYAML, pytimeparse and Starlark for serve), then try the offline commands:

```bash
cd /path/to/gleam
uv venv .venv && uv pip install -r requirements.txt    # or: uv sync

python -m gleam help                    # one-page overview of all nine modules
python -m gleam help investigate        # one module's self-contained help
python -m gleam version                 # print the gleam version
python -m gleam udd --list-datasets     # the 18-dataset catalog, no database contact
python -m gleam check --store runs      # validate an evidence store (read-only)
```

Examples that need a live backend (documented here, but they will not run offline):

```bash
# Requires network (queries the public UDD mirror)
python -m gleam udd --source wizznic --dataset sources --json
# Requires network (fetches a bug's discussion from bugs.debian.org)
python -m gleam bts --bug-id 1000000 --json
# Requires network (queries the Repology cross-distro version tracker)
python -m gleam repology --project ncdu --json
# Requires a local model endpoint and network (see docs/configuration.md)
python -m gleam investigate --package wizznic --store runs \
    --model my-model --model-base http://127.0.0.1:8000/v1
```

`investigate` rejects startup without a model name and endpoint (exit 2) before it creates any run directory.

## The nine modules

### udd

Query live package facts from the public read-only UDD mirror (`postgresql://udd-mirror.debian.net/udd`) through the pg8000 driver, running a fixed read-only template set per dataset. The built-in default DSN carries the mirror's published read-only account, so `udd` and `investigate` reach it without any configuration; set `GLEAM_UDD_DSN` (or pass `--dsn`) only to point at a different server. Runs are read-only and write nothing to disk.

Flags: `--source NAME`, `--dataset NAME` (repeatable), `--release NAME`, `--limit N` (1..50 per dataset), `--sql STATEMENT` (repeatable, at most 10), `--max-rows N` (1..5000 rows kept per `--sql` statement, default 1000), `--dsn URL`, `--timeout SECONDS` (query deadline: socket deadline plus a per-statement budget), `--list-datasets`, `--json`, `--verbose`, `--env-file PATH`.

Three modes. `--list-datasets` prints the 18-dataset catalog without touching the database. Query mode requires `--source` and at least one `--dataset`; the UDD data appears only then. An honest empty result (zero rows) is a success, truncation is reported as partial, and failures are reported as failures, never masked. `--sql STATEMENT` is the general mode for anything the fixed templates cannot express, discovery by condition included: each value must be exactly one query statement (it starts with `SELECT`, `WITH`, `TABLE` or `VALUES`, checked before any connection is made), it runs inside the same `READ ONLY` transaction, and it is wrapped in the `--max-rows` cap with the database rendering each row as JSON; every query-input flag is refused alongside it instead of being ignored.

### bts

Fetch one Debian BTS bug's complete public discussion. Flags: `--bug-id ID` (1..9999999, no leading zeros), `--source auto|soap|mbox` (default `auto`), `--bts-control-mode summary|full` (default `summary`), `--json`, `--verbose`, `--env-file PATH`. The default path uses the documented SOAP machine interface first and falls back to the official mbox view only on transport-class errors and only when robots.txt explicitly allows it. Rate limits, unknown bugs, and budget exhaustion never fall back, and there is no bypass switch. A message addressed to `control@bugs.debian.org` is a batch of debbugs commands, not prose: in the human output `summary` prints a message of up to three commands verbatim under a `[BTS control]` marker line and folds a larger batch into a compact command summary (the same rendering investigate's `fetch_bug` tool applies), `full` prints every body verbatim, and `--json` always carries the verbatim bodies whatever the mode (`.env` key `GLEAM_BTS_CONTROL_MODE`).

### repology

Query the Repology cross-distro version tracker (default base `https://repology.org`) through the public fetcher safety layer (SSRF guards, DNS pinning, byte caps, timeouts, request budget). Flags: `--project SLUG` (version ladder for one project) or `--search QUERY` (resolve a name to project slugs; exactly one of the two is required, otherwise exit 2), `--json`, `--verbose`, `--env-file PATH`, plus the policy flags `--repology-base`, `--repology-max-requests` (default 6), `--repology-min-interval` (default 1.1s; the API terms require <=1 req/s), `--repology-timeout` (default 40s), `--repology-max-bytes` (default 2000000, range 262144..4194304; a larger answer is a failure, never parsed). HTTP 200 with an empty entry list is the honest "no such project" answer; failures are failures (unknown), never "no results". The client carries a tool-intrinsic robots.txt exemption for the host of its configured base: Repology's own API terms authorize programmatic access on that surface, so the tool is the specific permission; manual `fetch_url` visits of the same host stay governed by the operator exemption file. Read-only: never writes to disk.

### check

Validate an evidence store for structural integrity. Flags: `--store DIR` (default `runs`), `--run DIR`, `--json`, `--verbose`, `--env-file PATH`. `--store` takes the store root, the directory whose children are run directories: a single run's own directory, or a directory that holds no runs, is rejected as a usage error (exit 2) instead of being misread as a store full of broken runs. `--run DIR` validates exactly one run directory instead (it must carry `run.json` or the run's evidence directories; an explicit `--store` flag, even with its default value, or a `.env` store other than the default cannot be combined with it). The scan is strictly read-only: nothing under the store is created, modified, or removed, and there is no repair function. An empty or missing store is a valid store with zero counts.

### investigate

Run a bounded, tool-calling investigation of one package with a local model over an OpenAI-compatible endpoint. The model sees the investigation tools (`fetch_url`, `search_web`, `github`, `fetch_bug`, `fetch_udd`, `read_evidence`, `repology`, `inspect_report_state`, `validate_report_draft`, and `finish_investigation`), results come back by `tool_call_id`, and every tool executes serially through the same safety layer. There is zero prefetch: no UDD query runs before the loop starts, and the package name is only policy-validated. The final report is anti-forgery checked against the evidence actually exposed to the model: candidate URLs must come from cited observations, quotes must be verbatim substrings of returned text, GitHub repositories observed in search results or fetched-page links must be covered by a `github` call or a repository-page fetch before the report is accepted. The model can inspect that ledger and repeatedly validate revised drafts before final submission.

Flags, grouped:

- Inherited query fields (same meaning as udd): `--package` (udd names the same field `--source`), `--dataset`, `--release`, `--limit`, `--dsn`, `--timeout`.
- Endpoints: `--model NAME` (required), `--model-base URL` (required), `--model-api-key KEY` (optional bearer token; unset = unauthenticated), `--search-base URL` (default `http://127.0.0.1:8888`), `--github-api-base URL` (default `https://api.github.com`), `--repology-base URL` (default `https://repology.org`), `--store DIR` (default `runs`).
- Model policy: `--model-max-tokens` (default 8192, cap 65536), `--model-timeout` (default 120s, cap 600s), `--model-retries` (default 2, cap 10; every failed model request is retried inside its round, backing off 5, 10, 20, 40 then 60 seconds), `--search-timeout` (default 10s, cap 60s).
- Budgets: `--max-rounds` (default 48, cap 64), `--max-tool-calls` (default 48, cap 512; `finish_investigation` is never counted), `--max-http-requests` (default 52, one shared budget for fetch, robots, search reservations, BTS requests, GitHub client usage, and Repology requests), `--max-body-chars` (default 40000), `--max-links` (default 120), `--max-context-chars` (default 320000; overflow halves the longest tool results inside a legal JSON envelope with double disclosure), `--udd-max-calls` (default 6, cap 50), `--udd-max-rows` (default 200, cap 2000), `--repology-max-requests` (default 6, per-run cap), `--repology-min-interval` (default 1.1s; API terms require <=1 req/s), `--repology-timeout` (default 40s), `--repology-max-bytes` (default 2000000, range 262144..4194304; recorded in `run.json`, not yet applied by the run's repology tool), `--max-report-repairs` (default 4).
- Fetch policy: `--fetch-max-bytes` (default 300000), `--fetch-timeout` (default 15s), `--fetch-max-redirects` (default 5), `--fetch-min-interval` (default 1s per host), `--robots-exempt-file` (default `robots-exempt.txt` relative to the working directory; the operator-owned robots.txt exemption hostname list, `GLEAM_ROBOTS_EXEMPT_FILE`).
- BTS rendering: `--bts-control-mode summary|full` (default `summary`, `.env` key `GLEAM_BTS_CONTROL_MODE`; how `fetch_bug` shows a message addressed to `control@bugs.debian.org`: `summary` prints a message of up to three commands verbatim under a `[BTS control]` marker line and folds a larger command batch into a compact summary, `full` prints every body verbatim; control messages count toward the 40 shown messages either way).
- Tool toggles: `--no-search-web`, `--no-github`, `--no-bts`, `--no-udd` (fetching stays disabled, the dataset catalog stays available), `--no-repology`.
- Provenance: `--origin TEXT` (free text recorded verbatim as the top-level `origin` key in run.json; absent flag = no origin key).
- Output: `--json`, `--verbose`, `--env-file PATH`.

### searxng

Manage the self-hosted SearXNG instance behind the `search_web` tool: one guarded, loopback-bound Docker deployment, addressed by exactly one action per invocation (`--start`, `--stop`, or `--validate`; any other combination is a usage error, exit 2). The only requirement is a working Docker CLI with daemon access, and only when `search_web` is used.

Flags: `--image REF` (default `searxng/searxng:latest`), `--name NAME` (default `gleam-searxng`), `--port N` (default 8888, 1..65535), `--bind ADDRESS` (default `127.0.0.1`), `--pull` (force an image update before bring-up), `--search-base URL` (default `http://127.0.0.1:8888`; the same trusted base investigate uses, `GLEAM_SEARCH_BASE`), `--json`, `--verbose`, `--env-file PATH`. The module adds no `.env` key of its own and never writes a file anywhere.

| Action | Semantics |
|---|---|
| `--validate` | Side-effect-free end-to-end probe: docker availability, the gleam-named container, its healthz endpoint, and one real search query through the same client investigate uses. PASS exits 0; FAIL and BLOCKER exit 1. It never starts anything. |
| `--start` | Pre-validates first: an already-valid deployment is reused as-is (exit 0, no bring-up at all). Otherwise it brings the configured image up, pulling only when the image is missing (`--pull` forces an update) and refusing any image or same-named container that does not verify as SearXNG, then must pass the same probe before it reports success. |
| `--stop` | Stops and removes only the gleam-named container: an absent container is a success no-op, an unreachable docker daemon is a failure (never a silent no-op), and a present container is stopped gracefully then removed together with its anonymous volumes, never force-removed. Unrelated containers are untouched. |

Deployment shape: the official `docker.io/searxng/searxng` image, bound to `127.0.0.1:8888` by default, no host networking, no privileged mode, no docker socket mounted. The shipped `searxng-settings.yml` (package data under `src/gleam/data/`, mounted read-only at bring-up) enables the JSON format and disables the limiter for local-only use; its loopback-only `secret_key` is a deliberate public constant, replaced only if you ever expose the service beyond loopback.

### serve

Run scheduled tasks from operator-authored YAML task files (each passed with `--task` and named by its file name; see [docs/serve.md](docs/serve.md)) and serve `gleam sigma`, a read-only live HTML panel of the evidence store at `http://127.0.0.1:8090` (GET only; one inline stylesheet and one inline SSE client script, no external asset, one light color scheme). It has two pages. The runs page at `/` lists every run newest first, one solid status band per run (running, completed, failed or interrupted) with a one-line note, under five filter boxes (Task, Package, Status, Search summary, Time period) that filter and search on the server through a plain GET URL with native dropdown suggestions, so filtering works without JavaScript; at most 200 rows are shown. The run page at `/runs/{run_id}` shows the SUMMARY facts, the OBSERVATIONS of a validated report and the chronological LOG, and every raw link opens the file view. The panel watches the store server-side and pushes deltas over Server-Sent Events, so the status line, the rows and the open run's log update in place without refreshing. A task file sets exactly one period field, `every` (a duration such as `1h`, counted from the previous cycle's start: a fixed cadence) or `interval` (the pause after the previous cycle's finish), an optional `pre-run` Starlark snippet that opens each cycle, the `run` list of steps (each step runs one of `udd`, `bts`, `repology`, `check`, `investigate` or `searxng` with its flags as parameters), and an optional `post-run` snippet after each step. Tasks run one at a time, most-overdue-first; a failed cycle consumes its slot (no fast retry), a cycle interrupted by a stop consumes none and is due at once on restart, and overdue tasks catch up after downtime. A serve killed mid-cycle (`kill -9`, a power loss) has its in-flight cycle recorded `interrupted` by the next start (its children may outlive it until they end on their own or the operator ends them), and a store whose pid file names a live serve refuses a second serve. The command stays in the foreground: stop it with Ctrl-C/SIGTERM or `gleam serve --stop`; backgrounding belongs to nohup/tmux/systemd (there is deliberately no `--start`). A complete task ships in the repository as `tasks/wnpp.yml` and is described under Examples in [docs/serve.md](docs/serve.md#examples).

The two pages of `gleam sigma`:

![The runs page: every run newest first, one status band per run, under the five filter boxes](assets/gleam-sigma-run-list.png)

![The run page of one completed investigation: the SUMMARY facts and the OBSERVATIONS, each with its raw link](assets/gleam-sigma-run-detail.png)

Flags: `--task FILE` (repeatable, at least one; a YAML task file), `--store DIR` (default `runs`), `--kill-after D` (default `1h`; a child that runs longer is killed), `--bind ADDRESS` (default `127.0.0.1`), `--port N` (default 8090, 1..65535), `--json`, `--verbose`. `--stop` sends SIGTERM to a serve process and waits for a graceful exit: with `--store`, the one recorded in that store's pid file (a missing, stale, or foreign pid file is a success no-op that also removes the file); without it, the one serve process of the current user (several are listed and refused, exit 2). `--status` prints one `running pid N on BIND:PORT (store: S)` line per serve process, or `not running`: with `--store` it reports that store's serve, without it every serve process of the current user read from the process table. Without `--store`, both need a process table; a platform without one asks for `--store` (exit 2). Serve defines no `.env` key and reads nothing from `.env`.

Exit codes: 2 for usage, task-file validation, state validation errors, a `--stop` or `--status` that cannot enumerate processes on this platform, a `--stop` that finds several serves and no `--store` naming one, or a store whose pid file names a live serve (stderr diagnostic, no Result); 0 for a clean stop (the shutdown `serve-stopped` Result reports uptime, cycles run/completed, HTTP requests, and force-killed children) and for both actions' success paths; 1 for a bind failure, a `--status` "not running", or a `--stop` that could not stop in time; 130/143 when a second Ctrl-C/SIGTERM during shutdown forces an immediate kill. Serve writes only flat store-root scheduler files (`gleam-sigma.state.json`, `gleam-sigma.pid`); run evidence still lands only in per-run directories, so `gleam check` on a served store behaves exactly as before.

### help

Print the overview (`gleam help`) or one module's self-contained documentation (`gleam help MODULE`). The module name is a positional argument, not a flag. There are no `-h`/`--help`/`--version` builtins anywhere in gleam: unknown flags, unknown targets, and stray arguments are usage errors (exit 2).

### version

Print one version line. The single source of truth is `pyproject.toml`; the installed package metadata and the source-tree file always agree. Any argument at all is a usage error (exit 2).

## Documentation

- [Exit codes](docs/exit-codes.md)
- [Result JSON](docs/result-json.md)
- [Configuration (.env)](docs/configuration.md)
- [Security boundaries](docs/security-boundaries.md)
- [Evidence store](docs/evidence-store.md)
- [Serve (scheduler + panel)](docs/serve.md)
- [Investigation stack (SearXNG)](docs/investigation-stack-searxng.md)
- [Release process](docs/release.md)
