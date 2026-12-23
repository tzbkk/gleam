# Gleam

[![PyPI](https://img.shields.io/pypi/v/debian-gleam.svg)](https://pypi.org/project/debian-gleam/)

Gleam is Debian QA evidence-investigation infrastructure. It collects verifiable facts about Debian packages, keeps every observation in an append-only evidence store, and runs bounded, tool-calling investigations driven by a local model on top of that store. Upstream archaeology, tracing where an orphaned Debian package's development went, is the first built-in workflow. The report it produces is a proposal for human review: nothing is confirmed automatically and no action is ever executed.

## Quick start

Gleam requires Python 3.11 or later. Install the published command with:

```bash
uv tool install debian-gleam
```

Or install a source checkout, including the package itself:

```bash
git clone https://github.com/tzbkk/gleam.git
cd gleam
uv sync
```

The examples below use `gleam`; in a source checkout, replace it with `.venv/bin/python -m gleam`.

Try the offline commands:

```bash
gleam help                       # overview of all ten modules
gleam help investigate           # one module's complete CLI reference
gleam udd --list-datasets        # dataset catalog, no database contact
gleam check --store runs         # validate an evidence store, read-only
```

Query a live backend or start an investigation:

```bash
gleam udd --source wizznic --dataset sources --json
gleam investigate --package wizznic --store runs \
    --model my-model --model-base http://127.0.0.1:8000/v1
```

`investigate` requires a package, model name, and model endpoint. Missing or invalid configuration is rejected before it creates a run directory. See [Configuration](docs/configuration.md) for `.env` setup and [Investigation stack](docs/investigation-stack-searxng.md) for the optional local search service.

## The ten modules

Each module owns its complete CLI reference: run `gleam help MODULE` for flags, defaults, modes, output, exit codes, and examples.

### udd

Query live package facts from Debian's public read-only UDD mirror through fixed dataset templates or operator-authored read-only SQL. The published mirror account works without configuration, and queries never write to disk. See `gleam help udd`.

### bts

Fetch one Debian bug's complete public discussion through the documented SOAP interface, with a narrowly constrained mbox fallback. Control-message rendering, transport rules, and output modes are documented in `gleam help bts`.

### repology

Query cross-distribution versions for one project or search for project slugs. Requests use the public fetcher's SSRF, DNS-pinning, rate-limit, and response-cap protections. See `gleam help repology`.

### metadata

Read the Debian archive metadata for one source version: the packaging `changelog` and `copyright`, returned as bounded digests (complete changelog entries for the newest versions and every keyword-matched version, copyright fields and file stanzas) with the raw text kept in model observations. Requests use the public fetcher safety layer. See `gleam help metadata`.

### check

Validate a whole evidence store or one run directory, read-only, with per-run structural diagnostics. An empty or missing store is valid. See `gleam help check`.

### investigate

Run a bounded investigation of one package with a local model over an OpenAI-compatible endpoint. Every fact arrives through a model tool call, and the final report's URLs, quotes, and GitHub claims are checked against the evidence actually exposed to the model.

The investigator writes two text fields: a human-readable `summary` brief for the reviewer and a fixed six-item `label_prompt` (ORIGIN, VERSION, FORKS, ACTIVITY, MOVED, Remaining doubts) for the automated label review. After the report is accepted, a separate review step composes five labels from `label_prompt`: `upstream_origin`, `active_successor`, `debian_version_parity`, `upstream_activity`, and `project_moved`. Unsettled, contradictory, and failed-or-invalid review outcomes remain explicit, and review failures never change the investigation's run status. The labels, with the record of every review call, are stored in the run's `labels.json`.

Runs are append-only and keep their rounds, observations, source documents, and final labels in the evidence store. See `gleam help investigate`, [Evidence store](docs/evidence-store.md), [Result JSON](docs/result-json.md), and [Security boundaries](docs/security-boundaries.md).

### searxng

Start, stop, or validate the guarded, loopback-bound SearXNG Docker deployment used by `search_web`. Docker is needed only when that search tool is used. See `gleam help searxng` and [Investigation stack](docs/investigation-stack-searxng.md).

### serve

Run operator-authored YAML tasks on a schedule and serve `gleam sigma`, a read-only live HTML panel of the evidence store. The panel lists and filters runs, shows validated reports and their observations, and updates run logs over Server-Sent Events.

Serve stays in the foreground, runs one task at a time, and records scheduler history separately from append-only run evidence. Task syntax, scheduling, lifecycle, and panel routes are documented in [Serve](docs/serve.md); CLI flags are in `gleam help serve`.

![The runs page: every run newest first, one status band per run, under the five filter boxes](assets/gleam-sigma-run-list.png)

![The run page of one completed investigation: the SUMMARY facts and the OBSERVATIONS, each with its raw link](assets/gleam-sigma-run-detail.png)

### help

Print the overview or one module's self-contained documentation. There are no `-h`, `--help`, or `--version` builtins; use `gleam help` and `gleam help MODULE`.

### version

Print the version from the single source of truth in `pyproject.toml`; a source git checkout appends its local segment (e.g. `0.2.4+git87.gf3e5b1d`).

## Documentation

- Module CLI reference: `gleam help MODULE`
- [Configuration (.env)](docs/configuration.md)
- [Result JSON](docs/result-json.md)
- [Exit codes](docs/exit-codes.md)
- [Evidence store](docs/evidence-store.md)
- [Security boundaries](docs/security-boundaries.md)
- [Serve (scheduler + panel)](docs/serve.md)
- [Investigation stack (SearXNG)](docs/investigation-stack-searxng.md)
- [Release process](docs/release.md)
