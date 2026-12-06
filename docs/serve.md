# Serve: declarative scheduler + read-only panel

`gleam serve` is a single-process daemon that (1) loads the task files named with `--task`, (2) runs each task's steps on a fixed period (`every` or `interval`) via child processes (`python -m gleam ...`), one task at a time, most-overdue-first, and (3) serves `gleam sigma`, a read-only HTTP panel of the evidence store. It stays in the foreground; lifecycle is signals plus `--stop`/`--status` action flags backed by a pid file.

## The command

```bash
python -m gleam serve --task FILE [--task FILE ...]
```

At least one `--task` is required. Each names a YAML task file; the task's name is the file name without `.yml`/`.yaml`, a lowercase slug. Serve validates every task file strictly when it starts (every problem is a usage error: exit 2, stderr diagnostic, nothing runs). Task files live with your code, outside the evidence store; only the scheduler's history and the tasks' variables stay in the store.

Flags: `--store DIR` (default `runs`), `--kill-after D` (default `1h`; a child that runs longer is killed), `--bind ADDRESS` (default `127.0.0.1`), `--port N` (default 8090, 1..65535), `--json`, `--verbose`. `--stop` and `--status` combine only with `--store` (and `--verbose`); see Running in the background. A typical run:

```bash
python -m gleam serve --task store-check.yml --task ncdu.yml --store runs
python -m gleam serve --status --store runs
python -m gleam serve --stop --store runs
```

A duration is a number followed by one unit among `s`, `m`, `h`, `d`, `w`: `90m`, `1h`, `2d`. A period, `every` or `interval`, must be at least 60 s.

## Task files

The top-level keys of a task file:

- `every` or `interval`: required, exactly one of the two (both or neither is a usage error), a duration (at least 60 s). `every` is a fixed cadence counted from the previous cycle's start. `interval` is the pause after a cycle, counted from its finish: `interval: 90m` starts the next cycle 90 minutes after the last one finished, and the panel labels the task `interval 90m` (see Scheduling semantics).
- `enabled`: optional boolean, default `true`. A disabled task is shown on the panel but never scheduled; enable or disable a task by editing its file (there is no UI write, ever).
- `pre-run`: optional Starlark statements that open every cycle (see Variables and snippets).
- `run`: required, a non-empty list of steps.

A step is a mapping whose single module key is one of `udd`, `bts`, `repology`, `check`, `investigate`, `searxng`; its value is the parameter mapping, and an optional `post-run` key holds Starlark statements:

```yaml
run:
  - searxng:
      start: true
  - investigate:
      package: ncdu
```

Parameter keys are the module's flag names in underscore form, as listed in that module's section of the README: `package`, `model`, `model_base`, `no_bts`, `max_rounds` or `datasets` for `investigate`, `start` for `searxng`, and so on; `check` takes no parameter except the optional `run` (`check: {}` validates the whole store). A value is either plain YAML, validated when the task file is loaded with the same rules as the CLI flag (names, types, ranges), or `!starlark <expression>`, a Starlark expression evaluated over the task's variables right before the step runs. A plain YAML list belongs to a repeatable flag such as `datasets` and is never expanded into several runs.

Refused in a task file: `json`, `verbose` and `env_file` for every module; `store` for `check` and `investigate`; `origin` and `model_api_key` for `investigate`. Serve injects `--json` for every child, `--store` for `check` and `investigate`, and its own provenance for `investigate` with `--origin serve/<task>/<step>[/<item>]` (`<step>` is the step's position in `run`, counted from 1; `<item>` is the element when the step ran once per element). The model API key is refused as well: a child reads it from `.env` the way any manual run does, never from the task file. A parameter that has no CLI flag (an env-only setting) cannot be set in a task file either.

Files are read with PyYAML: plain YAML mappings with comments and quoted or unquoted scalars, plus the one custom tag `!starlark`. Write booleans as `true`/`false`, and quote a value that merely looks like a boolean or a number (`"no"`, `"0711"`) when you mean it literally.

## Variables and snippets

Each task owns a set of variables. They are JSON data stored per task in `<store>/gleam-sigma.state.json`; they survive restarts, and deleting the file resets them.

`pre-run` runs at the start of every cycle. Each of its top-level assignments declares a variable and gives its initial value for the cycle. `var("name", default)` returns the stored value when there is one and the default otherwise: use it for a variable that must survive the cycle (`seen = var("seen", [])`), and assign directly for a per-cycle value (`packages = ["ncdu", "wizznic"]`).

Snippets read variables as read-only values. Change one by assigning a new value (`seen = seen + [item]`); in-place mutation such as `.append` is an error. A snippet's assignments take effect, and are saved, only when the whole snippet succeeds: a failing snippet changes nothing.

`post-run` may only assign variables declared by `pre-run`. A misspelled name fails the cycle instead of creating a stray variable.

`result`, `ok`, `item` and `status` are provided by serve after the variables are loaded, so inside a snippet they hide a variable of the same name. Assigning to one of them is an ordinary assignment: a `post-run` may do it only when `pre-run` declared that name, like any other variable.

`now()` returns the scheduler clock's current time as integer Unix seconds, truncated rather than rounded. It is available in every snippet: `pre-run`, a `!starlark` parameter expression and `post-run`. Each call reads the clock again.

`tolerate(reason)` exists only in the `post-run` of a child that failed (did not exit 0) and was not interrupted. It says that this failure is expected: the child no longer fails the step, so the cycle goes on, and the child's row in the cycle history carries the reason as text. The reason must be a non-blank string (an empty or whitespace-only reason is refused and fails the snippet) and is recorded verbatim; a snippet calls `tolerate()` at most once. Everywhere else — `pre-run`, a parameter expression, and the `post-run` of a child that exited 0 — the name is undefined, so a call there fails the snippet with `name 'tolerate' is not defined`. A tolerance counts only when the whole `post-run` succeeds: when a later statement fails, the child stays failed, the variables stay unchanged and the row carries no reason. An `interrupted` child is never tolerated (serve is stopping): its cycle is recorded as `interrupted`, exactly as without the call.

The Starlark dialect: no `while`, no recursion, no `**`, no f-strings (use `%`), no `set()` over strings (use lists and `in`), no function definitions at the top level. Loop variables of a `for` are not variables. `print()` goes to serve's stderr. Each snippet is limited to 1,000,000 steps and 16 MiB; reaching a limit is a snippet failure.

Syntax errors are reported when the task file is loaded (`<file>: <where>: line <N>, column <N>`). A misspelled variable name is only detected when the snippet first runs.

## Examples

`archaeology` investigates a fixed list of packages once, then idles:

```yaml
# tasks/archaeology.yml
every: 1d
pre-run: |
  seen = var("seen", [])
  packages = ["ncdu", "wizznic"]
  todo = [p for p in packages if p not in seen]
run:
  - investigate:
      package: !starlark todo
      model: qwen/qwen3.5-9b
      model_base: http://127.0.0.1:1234/v1
      no_bts: true
    post-run: |
      if ok:
          seen = seen + [item]
```

The first cycle investigates both packages: `todo` holds every package not in `seen`, the step runs once per element, and after each successful child `post-run` appends its `item` to `seen`. From then on `todo` is empty, so the step does not run and counts as success; the task stays quiet until you add a package to the list.

`store-check` validates the evidence store every hour:

```yaml
# tasks/store-check.yml
every: 1h
run:
  - check: {}
```

`ncdu` makes sure SearXNG is up before every investigation (`searxng --start` reuses an already-valid deployment):

```yaml
# tasks/ncdu.yml
every: 6h
run:
  - searxng:
      start: true
  - investigate:
      package: ncdu
```

`udd` answers questions about one source package through its fixed dataset templates (`source`), and runs one operator-authored read-only statement per `sql`. Discovery is therefore expressible: `pre-run` declares the variable, an `udd` step fills it from any table the mirror exposes, and the next step fans out over it.

A complete task ships in the repository as [`tasks/wnpp.yml`](../tasks/wnpp.yml). Every hour it brings SearXNG up, reconciles the task's ledger with the evidence store (`check`: packages the store has already answered are adopted at the store's finish time, and a store holding an interrupted run is read, not judged), discovers WNPP's open O/RFA/RFH requests with one `--sql` statement, and investigates up to the six oldest requests that are due — answering a package once per WNPP bug (and again after 180 days), backing off a failed one (1h, 6h, 24h, then weekly) and tolerating the failures of a package's own investigation while a failure of the stack turns the cycle red. Start it with:

```bash
python -m gleam serve --task tasks/wnpp.yml --store runs
```

A statement keeps at most `max_rows` rows (1000 by default). The child exits 1 when the answer does not fit, which fails the step, so a discovery step sets `max_rows` above the number of rows it expects instead of discovering a silently short list.

## Steps, success and failure

- Steps run in order. A step finishes all its children before the next one starts, and tasks run one at a time, most-overdue first.
- When one `!starlark` parameter evaluates to a list, the step runs once per element with that parameter bound to the element. Two list-valued parameters in one step is a failure. An empty list means the step does not run and counts as success. A plain YAML list is never expanded: it belongs to a repeatable flag such as `datasets`.
- `post-run` runs once after each child, whatever the outcome. It sees `result` (the child's Result envelope, the `--json` shape of [result-json.md](result-json.md), or `None` when there is none), `ok` (true when the child exited 0 and did not crash), `item` (the current element, or `None`) and `status` (the child's status exactly as the scheduler records it in the cycle history, such as `completed`, `ok`, `failed`, `timeout`, `interrupted` or `crashed`; it is `None` in `pre-run` and in parameter expressions).
- Each child is killed after `--kill-after`.
- A child fails when it does not exit 0 (timeout, kill, crash). A child that exits 0 without a Result is `crashed`, not failed: it does not fail the step and needs no tolerance. A step fails when a parameter fails to evaluate, two parameters expand, a child fails and its `post-run` does not tolerate it, or its `post-run` fails.
- A failed cycle reports the first failed child that was not tolerated, and the output tail on the panel comes from that same child; a cycle whose only failures were tolerated is completed and has no tail.
- When a step fails, later steps do not run and the cycle is recorded as failed (as `interrupted` when serve is stopping). Variables already changed are not rolled back. If `pre-run` fails, the cycle fails and nothing runs. A cycle is completed only when every step succeeded.

## Scheduling semantics

- A task file sets exactly one period field, `every` or `interval`; giving both or neither is a usage error (exit 2, nothing runs).
- `every` is a fixed cadence counted from the previous cycle's start: the next cycle is due one period after the previous one started, however long it took. A cycle that outlasts its period leaves the task due at once; cycles never overlap because tasks run one at a time. `every: 1h` runs one cycle per hour from the moment the task first started.
- `interval` is the pause between cycles, counted from the previous cycle's finish: the next cycle is due one interval after the previous one finished, however long it took. `interval: 90m` starts the next cycle 90 minutes after the last one finished.
- A never-run task is due at serve start.
- A failed cycle keeps the beat. It consumes its slot like a completed one (the anchors move to its own start and finish), counts into `consecutive_failures` (a completed cycle resets it), and is never retried early.
- A cycle cut short by a stop is recorded as `interrupted`. It consumes no slot: it moves no anchor and does not count, so the task is due at once on restart, and a task whose only cycle was interrupted shows `interrupted` on the panel, never `never-run`. The same holds for a cycle a serve killed mid-cycle (`kill -9`, a power loss) left in flight: every cycle is noted in the state file before anything in it runs, and the next start records such a leftover cycle as `interrupted`, without a duration because its real end is unknown. After a hard kill the cycle's children may still be running, orphaned, until they end on their own or the operator ends them.
- Tasks run one at a time, most-overdue first, so overdue tasks catch up after downtime.
- The panel labels the period as the task file set it: `every 1h`, `interval 90m`, and `every 1m` for `every: 60s` (whole days, then whole hours, then whole minutes, else seconds).

The scheduler keeps its history in `<store>/gleam-sigma.state.json` (machine-owned: per task `last_start` and `last_completion`, the start and finish of its last completed or failed cycle; `last_status`, the status of its last cycle (`completed`, `failed` or `interrupted`; null until the first); `consecutive_failures`; the `variables`; and the last 50 `cycles` with each child's outcome and, on failed and interrupted cycles, the error that stopped the cycle; while a cycle runs, `in_flight`, when it began and which child it is on, which the next start turns into an `interrupted` cycle if the serve was killed before recording it). A file written by an older gleam, without `last_start`, loads with every task due at start (each runs once). If that file is ever corrupt, serve refuses to start and says so; deleting it resets the history and the variables (tasks simply look never-run).

## The HTTP panel

The panel (`gleam sigma`; the command that serves it stays `gleam serve`) is read-only, GET only, no cookies, no auth — bind it to loopback (the default) and keep it there. Pages are styled by a single inline stylesheet (system fonts, one accent, dark-first with a light scheme following the OS preference) and carry no external assets: no webfonts, nothing fetched beyond the panel's own routes. The one script is a single inline block per page (the SSE live client — vanilla, no external src): the panel updates in place instead of auto-refreshing. Every page's chrome carries the andon status strip — big tabular-nums counts `N running · M failed-today · K queued` plus a `changed Ns ago` freshness stamp, quiet accent while nominal, red on failures, amber on a stuck run — above the three-tab section nav — Runs (`/`) · Tasks (`/tasks`) · Packages (`/packages`) — with live counts in every label (`Runs · 12↑`; the arrow marks in-flight runs) and the active tab marked. Default URL: `http://127.0.0.1:8090`.

| Route | What it shows |
|---|---|
| `GET /` | Runs landing: a pinned `running now` section for in-flight runs (live), then every run in the store, newest first, with the package name per row, capped at 200. |
| `GET /tasks` | Tasks: one section per task (status, on/off, the period as `every 1h` or `interval 90m`, next due / overdue, consecutive failures). |
| `GET /tasks/{name}` | The task page: its definition (`every` or `interval`, `enabled`, and the steps with their parameters and snippets), its current variables, its cycle history (one row per child: step, module, item, run link, exit code, status, the reason when its `post-run` tolerated the child, and the error that stopped a failed or interrupted cycle), and its package sections with run counts. |
| `GET /tasks/{name}/{package}` | All runs of that package in the store — manual runs included; the `origin` line distinguishes scheduled (`serve/<task>/<step>[/<item>]`) from manual. |
| `GET /packages` | Packages: every package found in the store, sorted by name, each with its run count and last run (time + status). |
| `GET /packages/{package}` | All runs of one package across every origin (manual + scheduled mixed), newest first, capped at 200. |
| `GET /runs` | 301 redirect to `/` (the Runs index moved up to the panel root). |
| `GET /runs/{run_id}` | The run page — a GitHub-Actions job page: status banner (duration included), the run's `run.json` as a definition list, the rounds list (done rounds collapse to a glyph + meta/duration line, failed rounds auto-expand with error tinting, the in-progress round streams its live log), then the remaining evidence groups as file lists. In-flight runs (no `run.json` yet) render too. |
| `GET /runs/{run_id}/file?path=REL` | A file inside that run, as plain text (jailed to the run directory; capped at 256 KB with a truncation marker). |
| `GET /events` | The SSE live stream (`text/event-stream`): see below. |

POST/PUT/DELETE/PATCH answer `405` (including on `/events`). There is no refresh button, no trigger button, and no toggle: manual runs come from the CLI (`gleam investigate ...`), enable/disable comes from the task file's `enabled` key.

### The live stream (`GET /events`)

The panel watches the store server-side (a cheap stat-based poll on a 1s tick; the store is local and read-only) and pushes deltas as named Server-Sent Events: `hello` on connect (the full status snapshot), `status` whenever the andon payload changes, `run` on any run-row state transition (new run, status flip, terminal close-out with duration), and `log` with appended derived lines for an active run's evidence landings and round completions. The stream sends a `retry:` hint and periodic `: keepalive` comments; reconnections resynchronize through the hello/status/run payloads (full state), not event replay — log history is never re-sent, so a page's server-rendered log can never duplicate. In-flight runs are detected structurally: a run directory with evidence layout and no `run.json` yet (it lands once, at close).

Motion discipline: the only animation is a single pulse rhythm on non-terminal states; `prefers-reduced-motion: reduce` swaps it for a static outline; the run page's follow button (WCAG 2.2.2) pauses both the auto-scrolling log and the pulse; nothing scrolls unless the log is already at its bottom, and a resume affordance appears at the log's bottom edge when following is off.

## Lifecycle, exit codes

`gleam serve` runs in the foreground. The first `SIGINT` (Ctrl-C) or `SIGTERM` walks the graceful ladder: stop the HTTP server, bring an in-flight child down its own SIGTERM → grace → SIGKILL ladder, record the cycle as `interrupted` (it consumes no slot, so the task is due at once on restart), save state, remove the pid file, print the shutdown Result, exit 0. A **second** signal during shutdown skips the waiting: it SIGKILLs the in-flight child immediately and exits 130 (SIGINT) / 143 (SIGTERM). A serve killed outright (`kill -9`, a power loss) records nothing itself: its in-flight cycle is recorded `interrupted` by the next `gleam serve` on that store, which also refuses to start (exit 2) while the store's pid file names a live serve; the killed cycle's children may outlive it until they end on their own or the operator ends them.

- exit 0 — clean stop; the `serve-stopped` Result reports `bind`, `port`, `store`, `uptime_s`, `tasks_executed` (cycles run), `cycles_completed`, `http_requests`, and `child_forced_kill` (children ended by timeout or shutdown kills).
- exit 2 — usage errors, task-file/state validation failures, or a store whose pid file names a live serve (stderr diagnostic, no Result).
- exit 1 — the panel address could not be bound (one stderr line, no Result).
- `--stop`: exit 0 when nothing was running (a missing, stale, garbage, or foreign pid file is a success no-op that also removes the file) or when the process exited within the wait window; exit 1 with a stderr escalation line if it survived.
- `--status`: exit 0 running, 1 not running.

Serve defines no `.env` key and reads nothing from `.env`; model configuration reaches children explicitly through the task file's parameters.

## Running in the background

There is no `--start` because serve has no external runner to hand the process to (unlike `searxng`, which delegates to Docker); self-daemonization is deliberately rejected. Use your operating system:

```bash
# nohup: survive the terminal, log to a file
nohup python -m gleam serve --task store-check.yml --store runs >serve.log 2>&1 &

# tmux: keep a pane you can watch
tmux new-session -s gleam-serve 'python -m gleam serve --task store-check.yml --store runs'

# systemd (user or system unit): ExecStart wiring SIGTERM to the
# graceful ladder; Type=exec + TimeoutStopSec >= 40 covers the stop wait
[Unit]
Description=gleam serve
[Service]
ExecStart=/usr/bin/env python -m gleam serve --task /srv/gleam/store-check.yml --store /srv/gleam/runs
TimeoutStopSec=45
[Install]
WantedBy=default.target
```

`gleam serve --stop --store <store>` sends SIGTERM and waits (35 s) for that graceful exit; `gleam serve --status --store <store>` reports the pid and address. Both combine only with `--store` (and `--verbose`).

## Storage

Serve writes only two files at the store root: `<store>/gleam-sigma.state.json` and `<store>/gleam-sigma.pid`. The state file holds the scheduler's history and each task's variables (see Scheduling semantics and Variables and snippets); the pid file holds the serve process's pid and is removed at clean shutdown. Run evidence still lands only in per-run directories, so `gleam check` on a served store behaves exactly as before.
