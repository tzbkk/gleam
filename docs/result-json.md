# Result JSON

Result-producing modules print human-readable output by default; `--json` switches stdout to the machine-readable Result envelope. `help` and `version` print fixed text and produce no Result. The envelope's `schema_version` is fixed at 1.

Real output of `python -m gleam udd --list-datasets --json`:

```json
{
  "schema_version": 1,
  "status": "ok",
  "kind": "list-datasets",
  "data": {
    "action": "list-datasets",
    "source": null,
    "release": null,
    "datasets": ["sources", "upstream", "upstream_metadata", "vcswatch", "urls", "binaries", "bugs", "bugs_count", "archived_bugs", "wnpp", "upload_history", "upload_history_closes", "removals", "testing_autoremovals", "popcon_src", "ci", "reproducible", "lintian"],
    "rows": [],
    "row_count": 0,
    "truncated": false,
    "more_available": false,
    "provenance": []
  },
  "errors": [],
  "diagnostics": [],
  "warnings": []
}
```

## Common envelope

- `status` is `ok`, `partial`, `failed`, or `storage-error`.
- `kind` is a stable, module-owned label.
- `data` is module-specific.
- `errors`, `diagnostics`, and `warnings` are arrays of structured items with the fixed keys `code`, `message`, `where`, and `details`.
- An `ok` Result carrying warnings or diagnostics is downgraded to `partial` before it is reported.

The stable kind vocabulary is:

| Module | Kinds |
|---|---|
| `udd` | `list-datasets`, `query-result`, `sql-result` |
| `bts` | `bug-result` |
| `repology` | `repology-result` |
| `metadata` | `metadata-result` |
| `check` | `store-valid`, `store-incomplete`, `store-error` |
| `investigate` | `completed`, `partial`, `no-final-report`, `invalid-report`, `model-error`, `storage-error` |
| `searxng` | `searxng-started`, `searxng-stopped`, `searxng-validated` |
| `serve` | `serve-stopped` |

## Module-specific data

### udd

The `sql-result` kind carries `action`, `statements`, `row_count`, `truncated`, `more_available`, and `provenance`. Each entry in `statements` carries `sql`, `columns`, `rows`, `row_count`, `limit`, `more_available`, and `hidden_row_count`.

### metadata

All metadata results carry `action` (`metadata`), `source`, `version`, `component`, `base_url`, `documents`, and `note`. `documents` maps `changelog` and `copyright` to a fixed field set: `status`, `url`, `final_url`, `http_status`, `content_sha256`, `content_bytes`, `body_truncated`, `robots`, `digest`, and `error`. Both documents are fetched in one call: one successful document and one failure is `partial`, both failing is `failed`, and a failed document's error also appears in `errors`. A 404 means the version is not in the archive metadata tree (unknown), never absence.

### check

All check kinds carry `store` (`null` with `--run`), `run` (`null` with `--store`), `run_count`, `valid_count`, `incomplete_count`, `error_count`, and `runs`.

Each entry in `runs` contains:

- `run_id`.
- `status`: the raw `run.json` status, including `storage-error`; `null` when `run.json` is missing or unreadable.
- `package` and `origin`: strings recorded in `run.json`; `null` when a key is missing or is not a non-empty string. Thus `origin` is `null` for runs started without `--origin`.
- `finished_at_s`: the recorded `finished_at` as whole Unix seconds; `null` when it is missing or not in the store's timestamp format.
- `diagnostics`.

### investigate

Kinds other than `storage-error` carry `run_id`, `store`, `package`, `status_detail`, `detail`, `counts`, `final_report`, `final_report_validation`, `fallback_final_prose`, `fact_citation_index`, `context_truncations`, and `errors`.

`final_report.summary` is the human-readable brief written by the investigator for the reviewer; `final_report.label_prompt` is the deterministic six-item input for the automated label review. The five labels the review step composes from `label_prompt` are not part of the Result: they are stored in the run's `labels.json`, described in [Evidence store](evidence-store.md). A failed review call or invalid answer never changes the Result's status.

## Verbose output

`--verbose` narrates progress to stderr. Lines carry a `[module HH:MM:SS]` UTC timestamp and cover queries, fetches, Docker commands, model rounds, and safety verdicts such as robots decisions, DNS pinning, and budget use. A final `! {json}` line dumps the Result's `errors`, `diagnostics`, and `warnings` on the same stream.

For commands that support both, `--verbose` and `--json` are mutually exclusive; combining them is a usage error (exit 2). Verbose has no `.env` key, and `help` and `version` reject it as an unknown flag. Without verbose, no progress narration is added and stdout remains the output described here; usage diagnostics still go to stderr.
