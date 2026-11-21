# Serve: declarative scheduler + read-only panel

`gleam serve` is a single-process, pure-standard-library daemon that (1) reads an operator-authored task registry, (2) runs `investigate`/`check` tasks on fixed intervals via child processes (`python -m gleam ...`), one at a time, most-overdue-first, and (3) serves `gleam sigma`, a read-only HTTP panel of the evidence store. It stays in the foreground; lifecycle is signals plus `--stop`/`--status` action flags backed by a pid file.

## The task registry: `<store>/gleam-sigma.tasks.json`

You author this file; serve validates it strictly at startup (every problem is a usage error: exit 2, stderr diagnostic, nothing runs).

Shape:

```json
{
  "tasks": [
    {
      "name": "daily-archaeology",
      "type": "investigate",
      "enabled": true,
      "interval_s": 21600,
      "timeout_s": 7200,
      "params": {
        "packages_file": "lists/core.txt",
        "model": "my-model",
        "model_base": "http://127.0.0.1:8000/v1"
      }
    },
    {
      "name": "store-check",
      "type": "check",
      "interval_s": 3600,
      "params": {}
    }
  ]
}
```

Field rules:

- Top level: an object with exactly one key `tasks` (a list; an empty list is a valid idle serve). Any other top-level key is refused.
- `name`: lowercase slug matching `^[a-z0-9][a-z0-9-]{0,63}$`, unique across the file.
- `type`: `"investigate"` or `"check"`.
- `enabled`: boolean, default `true`. Disabled tasks are rendered on the panel but never scheduled; delete or disable a task by editing this file (there is no UI write, ever).
- `interval_s`: required integer, 60..2147483647.
- `timeout_s`: optional integer, 60..86400, default 3600. A child that exceeds it is killed (process group) and recorded as `"timeout"`; the next package of the cycle still runs.
- `params` (investigate): exactly one of `package` (a single package name) or `packages_file` (see below), plus `model` and `model_base` (presence checked at load; their values are the child's job to validate). Every other key must be a real `investigate` flag (the allowlist is computed from investigate's own flag table, so new investigate flags become task params automatically). The serve-owned keys are refused: `store`, `json`, `verbose`, `env_file`, `origin`, and `packages_file` never reaches the child as a flag (serve resolves the list and passes `--package` itself). `origin` is refused because serve always injects its own `serve/<task>/<package>` provenance into every scheduled run's `run.json`.
- `params` (check): must be `{}` — serve passes its own `--store`.
- Unknown fields inside a task entry are refused.

Load-time validation checks shape, presence, and the allowlist only. Value semantics (URL shapes, numeric ranges inside `params`) belong to the child entry: a bad value surfaces later as a failed cycle, never as a load error.

## Package list files

A `packages_file` value is relative to the store root (or absolute) and must resolve inside it — `../` and symlink escapes are refused, and the file must exist at serve startup (typo guard). It is re-read at every cycle start, so edits take effect without restarting serve. Format: one package name per line; `#` starts a comment; blank lines are ignored. Zero packages means a successful no-op cycle.

## Scheduling semantics

- Intervals are measured from each cycle's **completion**: a task re-arms at `last_completion + interval_s`.
- A **failed run consumes its slot**: the next attempt is a full interval later (no tight retry loop).
- **Catch-up after downtime**: missed time is not forgotten — overdue tasks run as soon as serve is running again, most-overdue first (ties resolve to registry order).
- **One child at a time**: the executor is strictly serial; a global invariant of at most one task subprocess at any instant.
- A never-run task is due immediately at serve startup.
- `interval_s` edits take effect at the next due-time computation (no restart needed).

The scheduler keeps its history in `<store>/gleam-sigma.state.json` (machine-owned; per-task last completion, consecutive failures, and the last 50 cycles with each child's outcome and, on failed cycles, the tail of the first failed child's output). If that file is ever corrupt, serve refuses to start and says so; deleting it resets scheduler history (tasks simply look never-run).

## The HTTP panel

The panel (`gleam sigma`; the command that serves it stays `gleam serve`) is read-only, GET only, no cookies, no auth — bind it to loopback (the default) and keep it there. Pages are styled by a single inline stylesheet (system fonts, one accent, dark-first with a light scheme following the OS preference) and carry no external assets: no webfonts, nothing fetched beyond the panel's own routes. The one script is a single inline block per page (the SSE live client — vanilla, no external src): the panel updates in place instead of auto-refreshing. Every page's chrome carries the andon status strip — big tabular-nums counts `N running · M failed-today · K queued` plus a `changed Ns ago` freshness stamp, quiet accent while nominal, red on failures, amber on a stuck run — above the three-tab section nav — Runs (`/`) · Tasks (`/tasks`) · Packages (`/packages`) — with live counts in every label (`Runs · 12↑`; the arrow marks in-flight runs) and the active tab marked. Default URL: `http://127.0.0.1:8090`.

| Route | What it shows |
|---|---|
| `GET /` | Runs landing: a pinned `running now` section for in-flight runs (live), then every run in the store, newest first, with the package name per row, capped at 200. |
| `GET /tasks` | Tasks: one section per task (status, on/off, interval, next due / overdue, consecutive failures). |
| `GET /tasks/{name}` | The task's packages with run counts, its registry entry, and its cycle history (failed cycles nest the captured output tail). |
| `GET /tasks/{name}/{package}` | All runs of that package in the store — manual runs included; the `origin` line distinguishes scheduled (`serve/<task>/<package>`) from manual. |
| `GET /packages` | Packages: every package found in the store, sorted by name, each with its run count and last run (time + status). |
| `GET /packages/{package}` | All runs of one package across every origin (manual + scheduled mixed), newest first, capped at 200. |
| `GET /runs` | 301 redirect to `/` (the Runs index moved up to the panel root). |
| `GET /runs/{run_id}` | The run page — a GitHub-Actions job page: status banner (duration included), the run's `run.json` as a definition list, the rounds list (done rounds collapse to a glyph + meta/duration line, failed rounds auto-expand with error tinting, the in-progress round streams its live log), then the remaining evidence groups as file lists. In-flight runs (no `run.json` yet) render too. |
| `GET /runs/{run_id}/file?path=REL` | A file inside that run, as plain text (jailed to the run directory; capped at 256 KB with a truncation marker). |
| `GET /events` | The SSE live stream (`text/event-stream`): see below. |

POST/PUT/DELETE/PATCH answer `405` (including on `/events`). There is no refresh button, no trigger button, and no toggle: manual runs come from the CLI (`gleam investigate ...`), enable/disable comes from editing the registry file.

### The live stream (`GET /events`)

The panel watches the store server-side (a cheap stat-based poll on a 1s tick; the store is local and read-only) and pushes deltas as named Server-Sent Events: `hello` on connect (the full status snapshot), `status` whenever the andon payload changes, `run` on any run-row state transition (new run, status flip, terminal close-out with duration), and `log` with appended derived lines for an active run's evidence landings and round completions. The stream sends a `retry:` hint and periodic `: keepalive` comments; reconnections resynchronize through the hello/status/run payloads (full state), not event replay — log history is never re-sent, so a page's server-rendered log can never duplicate. In-flight runs are detected structurally: a run directory with evidence layout and no `run.json` yet (it lands once, at close).

Motion discipline: the only animation is a single pulse rhythm on non-terminal states; `prefers-reduced-motion: reduce` swaps it for a static outline; the run page's follow button (WCAG 2.2.2) pauses both the auto-scrolling log and the pulse; nothing scrolls unless the log is already at its bottom, and a resume affordance appears at the log's bottom edge when following is off.

## Lifecycle, exit codes

`gleam serve` runs in the foreground. The first `SIGINT` (Ctrl-C) or `SIGTERM` walks the graceful ladder: stop the HTTP server, bring an in-flight child down its own SIGTERM → grace → SIGKILL ladder, record the interrupted cycle, save state, remove the pid file, print the shutdown Result, exit 0. A **second** signal during shutdown skips the waiting: it SIGKILLs the in-flight child immediately and exits 130 (SIGINT) / 143 (SIGTERM).

- exit 0 — clean stop; the `serve-stopped` Result reports `bind`, `port`, `store`, `uptime_s`, `tasks_executed` (cycles run), `cycles_completed`, `http_requests`, and `child_forced_kill` (children ended by timeout or shutdown kills).
- exit 2 — usage errors, or registry/state validation failures (stderr diagnostic, no Result).
- exit 1 — the panel address could not be bound (one stderr line, no Result).
- `--stop`: exit 0 when nothing was running (a missing, stale, garbage, or foreign pid file is a success no-op that also removes the file) or when the process exited within the wait window; exit 1 with a stderr escalation line if it survived.
- `--status`: exit 0 running, 1 not running.

Serve defines no `.env` key and reads nothing from `.env`; model configuration reaches children explicitly through task `params`.

## Running in the background

There is no `--start` because serve has no external runner to hand the process to (unlike `searxng`, which delegates to Docker); self-daemonization is deliberately rejected. Use your operating system:

```bash
# nohup: survive the terminal, log to a file
nohup python -m gleam serve --store runs >serve.log 2>&1 &

# tmux: keep a pane you can watch
tmux new-session -s gleam-serve 'python -m gleam serve --store runs'

# systemd (user or system unit): ExecStart wiring SIGTERM to the
# graceful ladder; Type=exec + TimeoutStopSec >= 40 covers the stop wait
[Unit]
Description=gleam serve
[Service]
ExecStart=/usr/bin/env python -m gleam serve --store /srv/gleam/runs
TimeoutStopSec=45
[Install]
WantedBy=default.target
```

`gleam serve --stop --store <store>` sends SIGTERM and waits (35 s) for that graceful exit; `gleam serve --status --store <store>` reports the pid and address. Both combine only with `--store` (and `--verbose`).
