# Evidence store

Each `investigate` run gets its own directory, created only after all budget and configuration checks pass:

```text
<store>/<UTC-stamp>-<package>-<uuid4>/
  run.json                     # close-out: identity, status, rounds, observations, labels
  rounds/NNNN.json             # one self-contained document per investigation round
  observations/<sha256>.json   # one file per observation; the file name IS the observation id
  fetch_url/<sha256>.json      # normalized source documents, one directory per source
  search_web/<sha256>.json
  github/<sha256>.json
  fetch_bug/<sha256>.json
  fetch_udd/<sha256>.json
  repology/<sha256>.json
  robots/<sha256>.json
```

## Naming and document contents

- Rounds are numbered `NNNN` in run order and identified by round number and file path, not a synthetic call id. Each records the model request, response, and tool calls with embedded results. It carries `requested_at` and `received_at` around the model call; tool calls carry `started_at`. A round whose failed request was retried also carries `attempt` and an `attempts` list of earlier requests.
- Every other evidence file name is a content hash. A source document's name is the sha256 of its exact stored bytes; an observation's name is the bare sha256 of its record content and serves as its observation id. Identical content therefore deduplicates within a run.
- A source document normalizes one tool call's evidence: requested and final URL, status, redirect hops with structured headers, a `content_sha256` over the payload bytes, and the body as UTF-8 text or base64. HTTP headers live inside these documents; there is no separate headers folder.
- `fetch_udd` documents instead carry dataset rows under `extra.datasets`; their observations hold only per-dataset row counts.
- A robots document stores the exact robots.txt body behind a fetch decision. Its `content_sha256` hashes that body, while the file name hashes the whole document. An observation citing the decision references both the document and body hash, with a null body hash when no body existed.

## Close-out and labels

`run.json` also carries `labels`, the five labels the review step composes from the accepted report's own summary (`final_report.summary`). The fourteen review calls are not stored as rounds; `rounds/` holds only the investigation's model rounds.

## Write behavior

Run storage is append-only: a closed run is never rewritten. A write failure preserves the half-written directory and records `storage-error`, keeping the evidence trail auditable.

The `udd`, `bts`, `repology`, `check`, `help`, and `version` modules never write to disk. `searxng` creates no gleam-owned files; Docker manages its container and volumes. `serve` writes only the flat store-root scheduler files `gleam-sigma.state.json` (including task variables) and `gleam-sigma.pid`. `check` ignores those files when classifying runs and scans the store read-only.
