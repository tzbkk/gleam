"""serve task registry: load and validate ``gleam-sigma.tasks.json``.

The registry file is operator-authored declarative configuration: a
fixed shape (``{tasks: [{name, type, enabled?, interval_s, timeout_s?,
params}]}``) validated strictly at serve start-up. Every failure raises
:class:`UsageError <gleam.core.result.UsageError>` (exit 2 at the
entry) with the message pattern ``tasks.json: task "NAME": ...`` for
per-task problems and ``tasks.json: ...`` for file-level problems.

Validation layering: load-time checks shape, presence, and the param
allowlist only. Value semantics (URL shapes, numeric ranges inside
``params``) belong to the child entry's own validation — a bad value
surfaces later as a failed cycle, never as a load error. The one
exception is ``packages_file``, which is jail-checked against the
store root (``../`` escapes and symlink escapes are refused) and must
exist on disk at load (typo guard); its content (one package per
line, ``#`` comments, blank lines) is deliberately NOT validated here
because it is re-read at every cycle.

The investigate param allowlist is COMPUTED from
``_INVESTIGATE_PARAMS`` (``ParamSpec.flag is not None``) minus the
serve-owned params (``store``, ``json``, ``verbose``, ``env_file``,
``origin``) — never hand-copied — so new investigate flags become
task-param-able automatically. ``verbose`` is refused by that minus-set (serve always
injects ``--json`` and investigate rejects ``--verbose`` + ``--json``
together); ``store`` is refused because serve passes its own;
``origin`` because the scheduler always injects its own
``serve/<task>/<package>`` provenance (the binder is
last-occurrence-wins, so a task-param origin would be overwritten or
overwrite it).
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from typing import Any, Mapping

from gleam.core.config.spec import _INVESTIGATE_PARAMS
from gleam.core.result import UsageError

#: Registry file name inside the store root (operator-authored).
TASKS_FILENAME = "gleam-sigma.tasks.json"

# Task name contract: lowercase slug, 1..64 chars, starts alphanumeric.
_NAME_PATTERN = re.compile(r"[a-z0-9][a-z0-9-]{0,63}\Z")

_INTERVAL_MIN_S = 60
_INTERVAL_MAX_S = 2 ** 31
_TIMEOUT_MIN_S = 60
_TIMEOUT_MAX_S = 86400
#: Default per-child timeout (S1 constant; scheduler re-exports it).
DEFAULT_TIMEOUT_S = 3600

#: Params serve owns outright and therefore never accepts inside a
#: task entry: serve passes its own --store, always injects --json,
#: narrates --verbose itself, and reads nothing from .env. ``origin``
#: is refused because the scheduler ALWAYS injects
#: ``--origin serve/<task>/<package>`` and the binder resolves
#: duplicate value flags LAST-occurrence-wins (binder.py:295-344), so
#: a task-param origin would silently corrupt the scheduled-run
#: provenance — serve owns every scheduled run's origin.
_SERVE_OWNED_PARAMS = frozenset(
    {"store", "json", "verbose", "env_file", "origin"})

#: Serve-owned scheduling params that are NOT investigate flags:
#: the scheduler resolves the package list from one of them and
#: passes ``--package`` itself; neither goes to the child verbatim.
_SCHEDULER_PARAMS = frozenset({"packages_file"})


def investigate_task_params() -> frozenset[str]:
    """The investigate task-param allowlist, computed from the spec.

    ``{"package"}`` (the scheduler's --package target) plus every
    ``_INVESTIGATE_PARAMS`` key that carries a CLI flag, minus the
    serve-owned params. Recomputed per call so spec edits (e.g. a new
    investigate flag) flow through without touching this module.
    """
    flagged = {p.name for p in _INVESTIGATE_PARAMS if p.flag is not None}
    return frozenset((flagged | {"package"}) - _SERVE_OWNED_PARAMS)


@dataclass(frozen=True)
class TaskSpec:
    """One validated task entry, in file order.

    ``params`` is the validated param mapping exactly as authored
    (values are NOT semantically checked — that is the child entry's
    job). ``packages_file`` is the store-root-jailed resolved absolute
    path when the task carries ``params.packages_file``, else ``None``;
    the scheduler re-reads that path at every cycle.
    """

    name: str
    type: str
    enabled: bool
    interval_s: int
    timeout_s: int
    params: Mapping[str, Any]
    packages_file: str | None


def load_registry(store: str) -> tuple[TaskSpec, ...]:
    """Load and validate ``<store>/gleam-sigma.tasks.json``.

    Returns the tasks as a tuple in file order. Every problem raises
    :class:`UsageError <gleam.core.result.UsageError>`.
    """
    path = os.path.join(store, TASKS_FILENAME)
    if not os.path.isfile(path):
        raise UsageError(
            f"tasks.json: {path} does not exist: author the task "
            f"registry there (see docs/serve.md)"
        )
    try:
        with open(path, encoding="utf-8") as fh:
            payload = json.load(fh)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise UsageError(f"tasks.json: not valid JSON: {exc}") from exc

    if not isinstance(payload, dict):
        raise UsageError(
            f"tasks.json: top level must be an object, got "
            f"{type(payload).__name__}"
        )
    unknown = set(payload) - {"tasks"}
    if unknown:
        keys = ", ".join(sorted(repr(k) for k in unknown))
        raise UsageError(
            f"tasks.json: unknown top-level key(s): {keys} "
            f'(exactly one key "tasks" is allowed)'
        )
    if "tasks" not in payload:
        raise UsageError(
            'tasks.json: missing required top-level key "tasks"'
        )
    entries = payload["tasks"]
    if not isinstance(entries, list):
        raise UsageError(
            f'tasks.json: "tasks" must be a list, got '
            f"{type(entries).__name__}"
        )

    allowlist = investigate_task_params()
    specs: list[TaskSpec] = []
    seen_names: set[str] = set()
    for index, entry in enumerate(entries):
        specs.append(
            _validate_task(entry, index, store, allowlist, seen_names)
        )
    return tuple(specs)


def _validate_task(
    entry: Any,
    index: int,
    store: str,
    allowlist: frozenset[str],
    seen_names: set[str],
) -> TaskSpec:
    """Validate one task entry; returns its TaskSpec or raises."""

    def bad(reason: str, name: str | None = None) -> UsageError:
        if name is None:
            return UsageError(f"tasks.json: task at index {index}: {reason}")
        return UsageError(f'tasks.json: task "{name}": {reason}')

    if not isinstance(entry, dict):
        raise bad(f"must be an object, got {type(entry).__name__}")

    allowed_fields = {"name", "type", "enabled", "interval_s",
                      "timeout_s", "params"}
    unknown_fields = set(entry) - allowed_fields
    if unknown_fields:
        keys = ", ".join(sorted(repr(k) for k in unknown_fields))
        raise bad(f"unknown field(s): {keys}",
                  entry.get("name") if isinstance(entry.get("name"), str)
                  else None)

    raw_name = entry.get("name")
    if not isinstance(raw_name, str):
        raise bad(f"name must be a string, got "
                  f"{type(raw_name).__name__}")
    name = raw_name
    if not _NAME_PATTERN.fullmatch(name):
        raise bad(
            f'name must match ^[a-z0-9][a-z0-9-]{{0,63}}$, got "{name}"',
            name,
        )
    if name in seen_names:
        raise bad("duplicate task name", name)
    seen_names.add(name)

    task_type = entry.get("type")
    if task_type not in ("investigate", "check"):
        raise bad(
            f'type must be "investigate" or "check", got {task_type!r}',
            name,
        )

    enabled = entry.get("enabled", True)
    if not isinstance(enabled, bool):
        raise bad(
            f"enabled must be a boolean, got {enabled!r}", name)

    interval_s = _require_int(entry, "interval_s", name)
    if not _INTERVAL_MIN_S <= interval_s <= _INTERVAL_MAX_S:
        raise bad(
            f"interval_s must be {_INTERVAL_MIN_S}..{_INTERVAL_MAX_S}, "
            f"got {interval_s}", name)

    timeout_s = DEFAULT_TIMEOUT_S
    if "timeout_s" in entry:
        timeout_s = _require_int(entry, "timeout_s", name)
        if not _TIMEOUT_MIN_S <= timeout_s <= _TIMEOUT_MAX_S:
            raise bad(
                f"timeout_s must be {_TIMEOUT_MIN_S}..{_TIMEOUT_MAX_S}, "
                f"got {timeout_s}", name)

    raw_params = entry.get("params")
    if raw_params is None and "params" not in entry:
        raise bad('missing required field "params"', name)
    if not isinstance(raw_params, dict):
        raise bad(
            f"params must be an object, got {type(raw_params).__name__}",
            name)
    params: dict[str, Any] = dict(raw_params)

    packages_file: str | None = None
    if task_type == "investigate":
        for key in params:
            if key not in allowlist and key not in _SCHEDULER_PARAMS:
                raise bad(f'unknown param "{key}"', name)
        has_package = "package" in params
        has_packages_file = "packages_file" in params
        if has_package and has_packages_file:
            raise bad(
                'params carry both "package" and "packages_file" '
                "(exactly one is required)", name)
        if not has_package and not has_packages_file:
            raise bad(
                'params must carry exactly one of "package" or '
                '"packages_file"', name)
        if "model" not in params:
            raise bad('params are missing required key "model"', name)
        if "model_base" not in params:
            raise bad('params are missing required key "model_base"', name)
        if has_packages_file:
            packages_file = _resolve_packages_file(params, store, name)
    else:  # check: serve passes its own --store, nothing else to say
        if params:
            keys = ", ".join(sorted(repr(k) for k in params))
            raise bad(
                f"check tasks take no params (serve passes its own "
                f"--store), got {keys}", name)

    return TaskSpec(
        name=name,
        type=task_type,
        enabled=enabled,
        interval_s=interval_s,
        timeout_s=timeout_s,
        params=params,
        packages_file=packages_file,
    )


def _require_int(entry: Mapping[str, Any], key: str, name: str) -> int:
    """Fetch a required integer field (bools rejected)."""
    if key not in entry:
        raise UsageError(
            f'tasks.json: task "{name}": missing required field "{key}"')
    value = entry[key]
    # bool is an int subclass; a literal true/false is not an interval.
    if not isinstance(value, int) or isinstance(value, bool):
        raise UsageError(
            f'tasks.json: task "{name}": {key} must be an integer, '
            f"got {value!r}")
    return value


def _resolve_packages_file(
    params: Mapping[str, Any], store: str, name: str
) -> str:
    """Resolve and jail-check ``params["packages_file"]``.

    The value may be absolute or relative (resolved against the store
    root); the REAL path must stay inside the (real) store root —
    ``../`` and symlink escapes are refused — and must exist on disk
    at load time as a typo guard. The file's content is not validated
    here (re-read at each cycle).
    """
    raw = params["packages_file"]
    if not isinstance(raw, str) or not raw:
        raise UsageError(
            f'tasks.json: task "{name}": packages_file must be a '
            f"non-empty string, got {raw!r}")
    store_real = os.path.realpath(store)
    if os.path.isabs(raw):
        candidate = raw
    else:
        candidate = os.path.join(store_real, raw)
    resolved = os.path.realpath(candidate)
    if (resolved != store_real
            and not resolved.startswith(store_real + os.sep)):
        raise UsageError(
            f'tasks.json: task "{name}": packages_file must resolve '
            f'inside the store root, got "{raw}" -> {resolved}')
    if not os.path.isfile(resolved):
        raise UsageError(
            f'tasks.json: task "{name}": packages_file does not exist '
            f'on disk: {resolved}')
    return resolved
