# Evidence store

Each `investigate` run gets its own directory, created only after all budget and configuration checks pass:

```text
<store>/<UTC-stamp>-<package>-<uuid4>/
  run.json                     # close-out: identity, status, rounds, observations
  labels.json                  # review step; only after an accepted report
  rounds/NNNN.json             # one self-contained document per investigation round
  observations/<sha256>.json   # one file per observation; the file name IS the observation id
  fetch_url/<sha256>.json      # normalized source documents, one directory per source
  search_web/<sha256>.json
  github/<sha256>.json
  fetch_bug/<sha256>.json
  fetch_udd/<sha256>.json
  repology/<sha256>.json
  fetch_metadata/<sha256>.json
  robots/<sha256>.json
```

## Naming and document contents

- Rounds are numbered `NNNN` in run order and identified by round number and file path, not a synthetic call id. Each records the model request, response, and tool calls with embedded results. It carries `requested_at` and `received_at` around the model call; tool calls carry `started_at`. A round whose failed request was retried also carries `attempt` and an `attempts` list of earlier requests.
- Every other evidence file name is a content hash. A source document's name is the sha256 of its exact stored bytes; an observation's name is the bare sha256 of its record content and serves as its observation id. Identical content therefore deduplicates within a run.
- A source document normalizes one tool call's evidence: requested and final URL, status, redirect hops with structured headers, a `content_sha256` over the payload bytes, and the body as UTF-8 text or base64. HTTP headers live inside these documents; there is no separate headers folder.
- `fetch_udd` documents instead carry dataset rows under `extra.datasets`; their observations hold only per-dataset row counts.
- `fetch_metadata` documents hold the raw `changelog` or `copyright` text in `body`; their observations record the document kind, source, version, and component under `extra`.
- A robots document stores the exact robots.txt body behind a fetch decision. Its `content_sha256` hashes that body, while the file name hashes the whole document. An observation citing the decision references both the document and body hash, with a null body hash when no body existed.

## Close-out and `labels.json`

`run.json` is the close-out: identity, status, the gleam version that wrote it (`gleam_version`, a source checkout's dynamic version such as `0.2.4+git87.gf3e5b1d`), the round summaries, observation ids, and the final report when one was accepted.

After an accepted report, the review step asks fourteen yes/no questions about the report's own `label_prompt` (`final_report.label_prompt`) and writes `labels.json` at the run root, before `run.json`:

- `schema`: `gleam.labels/1`.
- `status`: `ok` when all fourteen calls answered yes or no, else `failed`. The labels are composed either way.
- `question_set`: the `id` of the shipped question set (`v1`) and the sha256 of everything a label call sends: system prompt, template, rule, the questions, and the request settings.
- `input`: the field the questions were asked about (`final_report.label_prompt`) and its sha256.
- `model`: the model that answered, the investigation's own.
- `calls`: fourteen records in question order, each with `axis`, `polarity` (`pos` or `neg`), `answer` (`yes`, `no`, or `null`), and `p_yes`, the yes share of the yes and no logprobs at the answer position (`null` when the endpoint returned no usable logprobs). A call that failed or gave an invalid answer has `answer: null` and an `error` with its `kind` and `message`.
- `display`: the five label values on one line under `rule` `display/1`, one segment per label in order, for example `external | successor:none | parity:latest | activity:inactive | moved:not_moved`; any `conflict` value prefixes `review | `.

`labels` holds the five labels, each with its `value` and `from`, the axes it is composed from:

| Label | Composed from | Ordinary values |
|---|---|---|
| `upstream_origin` | `native`, `external` | `debian-native`, `external`, `debian-only` |
| `active_successor` | `fork` | `active`, `none` |
| `debian_version_parity` | `version` | `latest`, `behind` |
| `upstream_activity` | `activity_g`, `activity_dated` | `active`, `inactive` |
| `project_moved` | `moved_g` | `moved`, `not_moved` |

Every label can additionally be `unknown`, `conflict`, or `error`. A failed or invalid review call marks the labels composed from its axis `error` and never changes the run status: `run.json` still records `completed`. Review calls are not stored as rounds; `rounds/` holds only the investigation's model rounds. `labels.json` depends on nothing outside its run: the stored `label_prompt`, the question set named by its hash, and the report date (the `started_at` date in `run.json`) reproduce it.

## Write behavior

Run storage is append-only: a closed run is never rewritten. A write failure preserves the half-written directory and records `storage-error`, keeping the evidence trail auditable.

The `udd`, `bts`, `repology`, `metadata`, `check`, `help`, and `version` modules never write to disk. `searxng` creates no gleam-owned files; Docker manages its container and volumes. `serve` writes only the flat store-root scheduler files `gleam-sigma.state.json` (including task variables) and `gleam-sigma.pid`. `check` ignores those files when classifying runs and scans the store read-only.
