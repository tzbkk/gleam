# Configuration (.env)

Except for `serve`, modules read an optional `.env` file. Serve itself reads no `.env`; its child processes read `./.env` from the working directory they inherit, exactly like manually invoked commands. Configuration resolution is explicit args, then the `.env` file, then built-in defaults: a CLI flag always wins over an `.env` value, which always wins over the default.

- Pass `--env-file PATH` to read an explicit file; without it, gleam reads `./.env` in the current directory when present.
- The process environment is never read. Configuration comes from CLI flags and the `.env` file only.
- Only `GLEAM_*` keys are recognized, and the table is closed: 61 keys in total, shared keys such as `GLEAM_UDD_DSN`, `GLEAM_MODEL`, `GLEAM_MODEL_BASE`, `GLEAM_MODEL_API_KEY`, `GLEAM_SEARCH_BASE`, and `GLEAM_GITHUB_API_BASE`, plus per-module policy keys. An unknown `GLEAM_*` key is rejected (exit 2); non-GLEAM lines are ignored; `KEY=` with an empty value behaves as unset.
- Action switches (`--json`, `--list-datasets`, `--no-*`) have no env keys by design. `metadata` and `fetch_metadata` add no env key: the Debian archive metadata host and its fetch policy defaults are fixed.
- `GLEAM_REPOLOGY_MAX_BYTES` (flag `--repology-max-bytes`, default 2000000, range 262144..4194304) caps one Repology answer. The `repology` entry enforces it: an answer larger than the cap is a failure (`fetch-response-too-large`), never a partial parse. `investigate` binds the same flag, applies the cap to its `repology` tool and records the value in `run.json` (`parameters.limits`).

The closed table in `gleam/core/config/spec.py` is the source of truth for every key, default, and range; each module's help text describes its flags and the env keys behind them. A minimal example for `investigate`:

```text
GLEAM_MODEL_BASE=http://127.0.0.1:8000/v1
GLEAM_MODEL=my-model
# Optional: bearer token for authenticated endpoints (unset = unauthenticated)
# GLEAM_MODEL_API_KEY=sk-...
```

`GLEAM_UDD_DSN` needs no entry: its built-in default already carries the public mirror's published read-only account (`postgresql://udd-mirror:udd-mirror@udd-mirror.debian.net/udd`), so `udd` and `investigate` reach the mirror out of the box. Set the key only for a different server, and keep a user in the DSN you write — without one the driver falls back to your operating-system user name, which the public mirror refuses (`no pg_hba.conf entry for host ..., user "<your login>", database "udd"`). The account's password never appears in any gleam output; diagnostics show the credential-free form `postgresql://udd-mirror.debian.net/udd`.
