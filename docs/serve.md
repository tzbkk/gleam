# Serve: declarative scheduler + read-only panel

`gleam serve` is a single-process daemon that (1) loads the task files named with `--task`, (2) runs each task's steps on a fixed period (`every` or `interval`) via child processes (`python -m gleam ...`), one task at a time, most-overdue-first, and (3) serves `gleam sigma`, a read-only HTTP panel of the evidence store (two pages, the runs list and the run page; GET only). It stays in the foreground; lifecycle is signals plus the `--stop`/`--status` action flags, backed by a pid file (`--stop` and `--status` without `--store` read the process table instead).

## The command

```bash
python -m gleam serve --task FILE [--task FILE ...]
```

At least one `--task` is required. Each names a YAML task file; the task's name is the file name without `.yml`/`.yaml`, a lowercase slug. Serve validates every task file strictly when it starts (every problem is a usage error: exit 2, stderr diagnostic, nothing runs). Task files live with your code, outside the evidence store; only the scheduler's history and the tasks' variables stay in the store.

Flags: `--store DIR` (default `runs`), `--kill-after D` (default `1h`; a child that runs longer is killed), `--bind ADDRESS` (default `127.0.0.1`), `--port N` (default 8090, 1..65535), `--json`, `--verbose`. With `--store`, `--stop` and `--status` act on that store's serve; without it, both read the process table — `--status` reports every serve process of the current user, and `--stop` stops the one that is running (several are listed and refused). Both also take `--verbose` and nothing else; see Running in the background. A typical run:

```bash
python -m gleam serve --task store-check.yml --task ncdu.yml --store runs
python -m gleam serve --status --store runs
python -m gleam serve --stop --store runs
```

A duration is a number followed by one unit among `s`, `m`, `h`, `d`, `w`: `90m`, `1h`, `2d`. A period, `every` or `interval`, must be at least 60 s.

## Task files

The top-level keys of a task file:

- `every` or `interval`: required, exactly one of the two (both or neither is a usage error), a duration (at least 60 s). `every` is a fixed cadence counted from the previous cycle's start. `interval` is the pause after a cycle, counted from its finish: `interval: 90m` starts the next cycle 90 minutes after the last one finished (see Scheduling semantics).
- `enabled`: optional boolean, default `true`. A disabled task is never scheduled; enable or disable a task by editing its file (there is no UI write, ever).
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

Refused in a task file: `json`, `verbose` and `env_file` for every module; `store` for `check` and `investigate`; `origin` and `model_api_key` for `investigate`. Serve injects `--json` for every child, `--store` for `check` and `investigate`, and its own provenance for `investigate` with `--origin serve/<task>/<step>[/<item>]` (`<step>` is the step's position in `run`, counted from 1; `<item>` is the element when the step ran once per element). A `check` step that sets `run` is the one exception: serve injects no `--store` and the child checks that run directory alone. The model API key is refused as well: a child reads it from `.env` the way any manual run does, never from the task file. A parameter that has no CLI flag (an env-only setting) cannot be set in a task file either.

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
- A failed cycle reports the first failed child that was not tolerated, and the output tail kept in its history entry comes from that same child; a cycle whose only failures were tolerated is completed and has no tail.
- When a step fails, later steps do not run and the cycle is recorded as failed (as `interrupted` when serve is stopping). Variables already changed are not rolled back. If `pre-run` fails, the cycle fails and nothing runs. A cycle is completed only when every step succeeded.

## Scheduling semantics

- A task file sets exactly one period field, `every` or `interval`; giving both or neither is a usage error (exit 2, nothing runs).
- `every` is a fixed cadence counted from the previous cycle's start: the next cycle is due one period after the previous one started, however long it took. A cycle that outlasts its period leaves the task due at once; cycles never overlap because tasks run one at a time. `every: 1h` runs one cycle per hour from the moment the task first started.
- `interval` is the pause between cycles, counted from the previous cycle's finish: the next cycle is due one interval after the previous one finished, however long it took. `interval: 90m` starts the next cycle 90 minutes after the last one finished.
- A never-run task is due at serve start.
- A failed cycle keeps the beat. It consumes its slot like a completed one (the anchors move to its own start and finish), counts into `consecutive_failures` (a completed cycle resets it), and is never retried early.
- A cycle cut short by a stop is recorded as `interrupted`. It consumes no slot: it moves no anchor and does not count, so the task is due at once on restart. The same holds for a cycle a serve killed mid-cycle (`kill -9`, a power loss) left in flight: every cycle is noted in the state file before anything in it runs, and the next start records such a leftover cycle as `interrupted`, without a duration because its real end is unknown. After a hard kill the cycle's children may still be running, orphaned, until they end on their own or the operator ends them.
- Tasks run one at a time, most-overdue first, so overdue tasks catch up after downtime.

The scheduler keeps its history in `<store>/gleam-sigma.state.json` (machine-owned: per task `last_start` and `last_completion`, the start and finish of its last completed or failed cycle; `last_status`, the status of its last cycle (`completed`, `failed` or `interrupted`; null until the first); `consecutive_failures`; the `variables`; and the last 50 `cycles` with each child's outcome and, on failed and interrupted cycles, the error that stopped the cycle; while a cycle runs, `in_flight`, when it began and which child it is on, which the next start turns into an `interrupted` cycle if the serve was killed before recording it). A file written by an older gleam, without `last_start`, loads with every task due at start (each runs once). If that file is ever corrupt, serve refuses to start and says so; deleting it resets the history and the variables (tasks simply look never-run).

## The HTTP panel

The panel (`gleam sigma`; the command that serves it stays `gleam serve`) is read-only, GET only, no cookies, no auth. Bind it to loopback (the default) and keep it there. Default URL: `http://127.0.0.1:8090`. It has two pages, the runs page at `/` and the run page at `/runs/{run_id}`, plus the plain-text file view behind every raw link; anything else is a redirect or the error page of its status code. Pages are styled by a single inline stylesheet (system fonts, one light color scheme) and carry no external assets: no webfonts, nothing fetched beyond the panel's own routes. The one script is a single inline block per page (the SSE live client, vanilla, no external src); it updates the page in place instead of reloading it, and every feature works without JavaScript, because the filter boxes are a native GET form with native `<datalist>` suggestions. Every page opens with a crimson header that carries the white wordmark and one status line, `N running | N failed | Last activity time: <UTC stamp>`: `running` counts the runs in flight, `failed` every failed run in the store (not only today's), and the stamp is the store's latest change in UTC (`-` for an empty store).

| Route | What it shows |
|---|---|
| `GET /` | The runs page: every run in the store, newest first, capped at 200 rows, narrowed by the five filter boxes through the query string (`task`, `package`, `status`, `q`, `period`); see below. A malformed `period` answers the 400 page. |
| `GET /runs` | 301 redirect to `/` (the Runs index moved up to the panel root). |
| `GET /tasks` | 301 redirect to `/` (tasks are now the `task` filter of the runs page). |
| `GET /packages` | 301 redirect to `/` (packages are now the `package` filter of the runs page). |
| `GET /tasks/{task}` | 301 redirect to `/?task={task}`. |
| `GET /packages/{package}` | 301 redirect to `/?package={package}`. |
| `GET /tasks/{task}/{package}` | 301 redirect to `/?task={task}&package={package}` (redirect values are URL-encoded, so a space is `%20`, never `+`). |
| `GET /runs/{run_id}` | The run page: status band, SUMMARY, OBSERVATIONS and LOG; see below. In-flight runs (no `run.json` yet) render too. |
| `GET /runs/{run_id}/file?path=REL` | A file inside that run, as plain text (jailed to the run directory; capped at 256 KB with a truncation marker). |
| `GET /events` | The SSE live stream (`text/event-stream`): see below. |

The six redirects keep the bookmarks of the earlier Runs, Tasks and Packages pages working: those pages drilled into the runs by task and by package, and the runs page's filters express the same selection.

POST/PUT/DELETE/PATCH answer `405` with `Allow: GET` (including on `/events`). There is no refresh button, no trigger button, and no toggle: manual runs come from the CLI (`gleam investigate ...`), enable/disable comes from the task file's `enabled` key.

### The runs page (`GET /`)

Five boxes in one native GET form, left to right: Task, Package, Status, Search summary and Time period. Task, Package, Status and Time period are text inputs with native `<datalist>` suggestions and no separate dropdown button: a box suggests the values of its field among the runs the other boxes keep, and Time period suggests `24h`, `7d` and the days the runs started on. Search summary has no suggestions. Submitting is a plain GET, so the conditions live in the URL (`/?task=wnpp&status=failed`), combine with AND, and survive a bookmark or a reload. Pressing Enter in any box applies the conditions, with or without JavaScript.

A box value is stripped of surrounding whitespace and matched ignoring case. In Task, Package and Status, a complete existing value filters exactly and any other text searches by substring (Status searches its detail too). Search summary searches the summaries of validated reports. Time period accepts `Nh` or `Nd` (a positive whole number with a lower-case unit: the last N hours or days), a range of UTC days `YYYY-MM-DD..YYYY-MM-DD` (both ends included, the end not before the start), or the prefix of a UTC start stamp: `YYYY`, `YYYY-MM`, `YYYY-MM-DD`, `YYYY-MM-DDTHH` or `YYYY-MM-DDTHH:MM`. Anything else answers the 400 page. A period matches a run only through its `started_at` in the stored stamp form.

Below the boxes, every matching run is one solid status band, newest first, at most 200 rows (then a note says `older runs omitted`): running yellow, completed green, failed red, interrupted grey. A band shows `<task>/<package>` as two links, then a note and the start time `[started_at]`. A link applies that exact filter in place and keeps the other active conditions; a run without a serve task shows its package link alone. The note is `Running`, `Interrupted`, the stored status token of a failed run, or the first line of the validated summary of a completed run (`Completed` when it has none).

### The run page (`GET /runs/{run_id}`)

A status band in the run's state colour shows `<task>/<run_id>` and the state (`Completed`, `Running`, `Failed` or `Interrupted`; any status token other than `completed`, `running` or `interrupted` shows as `Failed`). Below it, three sections:

- SUMMARY: Package, Started at and Ended at (omitted while the run is running); Summary and Uncertainties, only when the final report is validated (`final_report_validation` is `ok`: an invalid or draft report never renders as a summary); Errors, whenever the run recorded errors; and a Raw report link to `run.json`.
- OBSERVATIONS, only for a validated report that has candidates: one box per candidate with its target, quote and uncertainty, the raw link to each supporting observation (`observations/<id>.json`) and, beside it, the raw link to that observation's source document (`—` where no such file exists inside the run directory).
- LOG, one line per entry in chronological order, `[time] text [raw]`: the initial prompt, each model response (its thinking, then its answer), each tool call (`name arguments → result`) and each error. Errors and failed tool calls are marked, and `[raw]` opens the round file. An entry whose time was never recorded (rounds that predate the stamps) shows `[–]`.

Every raw link opens the file view of the route table: the file as plain text, jailed to the run directory (a path outside it is refused), capped at 256 KB with a truncation marker.

A run directory without `run.json` is in flight. When `<store>/gleam-sigma.state.json` speaks about such a directory, its record decides: a directory whose package the task's in-flight child is on, started in that cycle, is `running` however long its files sit still, and one whose start stamp falls in a finished cycle takes that `investigate` child's recorded status — `interrupted` when a stop brought the child down, and failed under the child's own token (`timeout`, `crashed`) when it died before its close-out. Without such a record — a manual run, a state file that was reset, a serve killed outright — the directory is in flight by silence: `running` while a file under it (or the directory itself) changed within the last 30 minutes, `interrupted` once it has been silent longer. That rule is a heuristic on filesystem activity, not proof that the process died: a live process that writes nothing for 30 minutes is shown as interrupted, and the next file it writes makes it running again.

### The live stream (`GET /events`)

The panel watches the store server-side (a cheap stat-based poll on a 1s tick; the store is local and read-only) and pushes deltas as named Server-Sent Events: `hello` on connect (the status counts and the last-change stamp), `status` when they change, `run` when a run row changes (a new run, a status flip, a close-out; on connect, once per running run), and `log` with the entries of one newly landed round file of a running run. The stream sends a `retry:` hint and a `: keepalive` comment every 15 seconds, and it never replays history: the client resynchronizes by fetching the page it is on. `hello` and `run` make the runs page swap in its list and the run page its band and content (the filter boxes keep what was typed); `log` appends the new lines to the open run's LOG; `status` rewrites the header line. Without JavaScript the page stays as rendered, and reloading it shows the current state. In-flight runs are detected structurally: a run directory with evidence layout and no `run.json` yet (it lands once, at close).

The only animation is a pulse on the note of a running run, and only when the browser has not asked for reduced motion. On the run page the LOG follows only while the reader is already at its bottom; otherwise the page keeps its scroll position.

## Lifecycle, exit codes

`gleam serve` runs in the foreground. The first `SIGINT` (Ctrl-C) or `SIGTERM` walks the graceful ladder: stop the HTTP server, bring an in-flight child down its own SIGTERM → grace → SIGKILL ladder, record the cycle as `interrupted` (it consumes no slot, so the task is due at once on restart), save state, remove the pid file, print the shutdown Result, exit 0. A **second** signal during shutdown skips the waiting: it SIGKILLs the in-flight child immediately and exits 130 (SIGINT) / 143 (SIGTERM). A serve killed outright (`kill -9`, a power loss) records nothing itself: its in-flight cycle is recorded `interrupted` by the next `gleam serve` on that store, which also refuses to start (exit 2) while the store's pid file names a live serve; the killed cycle's children may outlive it until they end on their own or the operator ends them.

- exit 0 — clean stop; the `serve-stopped` Result reports `bind`, `port`, `store`, `uptime_s`, `tasks_executed` (cycles run), `cycles_completed`, `http_requests`, and `child_forced_kill` (children ended by timeout or shutdown kills).
- exit 2 — usage errors, task-file/state validation failures, or a store whose pid file names a live serve (stderr diagnostic, no Result).
- exit 1 — the panel address could not be bound (one stderr line, no Result).
- `--stop`: exit 0 when nothing was running (a missing, stale, garbage, or foreign pid file is a success no-op that also removes the file) or when the process exited within the wait window; exit 1 with a stderr escalation line if it survived; exit 2 when several serves are running and no `--store` names one (the list is on stderr, nothing is signalled).
- `--status`: exit 0 running, 1 not running.
- exit 2 for either action when it has no `--store` and the platform has no process table (pass `--store` there).

`--verbose` writes stderr narration: loading, binding, and the shutdown start, plus every cycle — its start, each child's verdict with the child's own first error message when it failed, and the cycle outcome with the failing error.

Serve defines no `.env` key and reads nothing from `.env` itself. Its children read `./.env` from the working directory they inherit from the serve process, exactly like a manual run: start the serve from the directory that holds the `.env` its steps need (the model endpoint and key, the UDD DSN), because a task file cannot pass those along (`env_file` and `model_api_key` are refused there).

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

`gleam serve --stop --store <store>` sends SIGTERM to that store's serve and waits (35 s) for its graceful exit; `gleam serve --status --store <store>` reports its pid and address. Without `--store`, both read the process table: `gleam serve --status` reports every serve process of the current user with the store each was started with, and `gleam serve --stop` stops the one serve that is running — when several run it lists them and refuses (exit 2) rather than guess. Where the platform has no process table, both ask for `--store` (exit 2). Each action combines only with `--store` and `--verbose`.

## Storage

Serve writes only two files at the store root: `<store>/gleam-sigma.state.json` and `<store>/gleam-sigma.pid`. The state file holds the scheduler's history and each task's variables (see Scheduling semantics and Variables and snippets); the pid file holds the serve process's pid and is removed at clean shutdown. Run evidence still lands only in per-run directories, so `gleam check` on a served store behaves exactly as before.
