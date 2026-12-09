# Exit codes

| Code | Meaning |
|---|---|
| 0 | Success: the Result status is `ok`. |
| 1 | The run completed with a Result whose status is `partial`, `failed`, or `storage-error`. Errors and the evidence gathered so far are preserved in storage. |
| 2 | Usage or configuration error: missing, invalid, or out-of-range arguments, unknown flags, `.env` syntax errors or unknown keys. Nothing is written and no Result exists. |

All business outcomes go through one mapping: `ok` exits 0, every other status exits 1. A storage failure during `investigate` surfaces as the `storage-error` status (exit 1), and a half-written run directory is deliberately preserved so `check` can report it.

`serve` adds three paths outside the Result mapping: a panel bind failure exits 1 with one stderr line and no Result, and a second Ctrl-C/SIGTERM while it is already shutting down force-kills the in-flight child and exits 130 (SIGINT) / 143 (SIGTERM). Its `--status` action also uses 1 for "not running". Everything else on serve — usage, task-file, and state validation, a store whose pid file names a live serve, a `--stop` or `--status` without `--store` on a platform that has no process table, or a `--stop` that finds several serves and no `--store` naming one — is the exit-2 rule above; a clean stop is the ordinary `ok` exit 0.
