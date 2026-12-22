# Exit codes

| Code | Meaning |
|---|---|
| 0 | Success: the Result status is `ok`. |
| 1 | The command produced a Result whose status is `partial`, `failed`, or `storage-error`. |
| 2 | Usage or configuration error: missing, invalid, or out-of-range arguments, unknown flags, `.env` syntax errors or unknown keys. Nothing is written and no Result exists. |

All business outcomes go through one mapping: `ok` exits 0, every other status exits 1. For `investigate`, errors and gathered evidence are preserved in the run directory. A storage failure surfaces as `storage-error` (exit 1), and a half-written run directory is deliberately preserved so `check` can report it.

The review step after an accepted `investigate` report never changes a status. A failed label call or invalid review answer leaves the run `ok` (exit 0), records `status: failed` in the run's `labels.json`, and marks the affected labels `error`. A failed write of `labels.json` is a storage failure like any other (`storage-error`, exit 1). Modules without an evidence store retain their usual no-disk-write behavior on failure.

`serve` adds three paths outside the Result mapping: a panel bind failure exits 1 with one stderr line and no Result, and a second Ctrl-C/SIGTERM while it is already shutting down force-kills the in-flight child and exits 130 (SIGINT) / 143 (SIGTERM). Its `--status` action also uses 1 for "not running". Everything else on serve — usage, task-file, and state validation, a store whose pid file names a live serve, a `--stop` or `--status` without `--store` on a platform that has no process table, or a `--stop` that finds several serves and no `--store` naming one — is the exit-2 rule above; a clean stop is the ordinary `ok` exit 0.
