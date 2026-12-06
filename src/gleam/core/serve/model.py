"""serve task model: in-memory task/step specs, plain-value validation, argv.

A :class:`TaskSpec` is one validated task file: its period, its
optional ``pre-run`` snippet and its :class:`StepSpec` tuple in file
order. A step names one of :data:`MODULES`, its parameters (plain
values or ``!starlark`` expressions) and an optional ``post-run``
snippet. :func:`check_plain_value` validates a plain parameter value
with the binder's own rules; :func:`render_argv` turns one step into
its child command line.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import Any, Mapping

from gleam.core.config import binder
from gleam.core.config.spec import (
    _BTS_PARAMS,
    _CHECK_PARAMS,
    _INVESTIGATE_PARAMS,
    _REPOLOGY_PARAMS,
    _SEARXNG_PARAMS,
    _UDD_PARAMS,
    ParamSpec,
)
from gleam.core.result import UsageError
from gleam.core.serve.scripts import Snippet

__all__ = [
    "MODULES",
    "StepSpec",
    "TaskSpec",
    "check_plain_value",
    "is_refused",
    "module_params",
    "render_argv",
]

_PARAM_TABLES: Mapping[str, tuple[ParamSpec, ...]] = {
    "udd": _UDD_PARAMS,
    "bts": _BTS_PARAMS,
    "repology": _REPOLOGY_PARAMS,
    "check": _CHECK_PARAMS,
    "investigate": _INVESTIGATE_PARAMS,
    "searxng": _SEARXNG_PARAMS,
}
MODULES: tuple[str, ...] = tuple(_PARAM_TABLES)

_REFUSED_ALWAYS = frozenset({"json", "verbose", "env_file"})
_REFUSED_BY_MODULE: Mapping[str, frozenset[str]] = {
    "check": frozenset({"store"}),
    "investigate": frozenset({"store", "origin", "model_api_key"}),
}
_SCALAR_TYPES = (str, int, float, bool)


@dataclass(frozen=True)
class StepSpec:
    """One ``run`` entry: a module, its parameters and its ``post-run``."""

    module: str
    params: Mapping[str, Any]
    post_run: Snippet | None
    where: str


@dataclass(frozen=True)
class TaskSpec:
    """One task file: period, ``pre-run`` and steps in file order.

    Exactly one period field is set. ``every_s`` is the cadence counted
    from the previous cycle's start; ``interval_s`` is the gap kept
    after the previous cycle's finish.
    """

    name: str
    path: str
    every_s: int | None
    interval_s: int | None
    enabled: bool
    pre_run: Snippet | None
    steps: tuple[StepSpec, ...]


def _task_settable(module: str, name: str, where: str) -> ParamSpec:
    params = module_params(module)
    if name not in params:
        raise UsageError(f"{where}: unknown parameter {name!r} for {module}")
    if is_refused(module, name):
        raise UsageError(
            f"{where}: parameter {name!r} is serve-owned and may not be "
            f"set in a task file"
        )
    param = params[name]
    if param.flag is None:
        raise UsageError(
            f"{where}: parameter {name!r} has no CLI flag and may not be "
            f"set in a task file"
        )
    return param


def _coerce(param: ParamSpec, raw: Any, label: str) -> Any:
    if not isinstance(raw, _SCALAR_TYPES):
        raise UsageError(
            f"{label}: expected a plain value (string, number or boolean), "
            f"got {raw!r}"
        )
    constraints = binder._constraints_of(param)
    return binder._coerce_value(
        constraints["kind"],
        raw if param.boolean else str(raw),
        label,
        minimum=constraints["minimum"],
        maximum=constraints["maximum"],
        exclusive_minimum=constraints["exclusive_minimum"],
        exclusive_maximum=constraints["exclusive_maximum"],
        choices=constraints["choices"],
    )


def module_params(module: str) -> Mapping[str, ParamSpec]:
    """The module's parameters by name (``KeyError`` for an unknown module)."""
    return {param.name: param for param in _PARAM_TABLES[module]}


def is_refused(module: str, name: str) -> bool:
    """True for a parameter serve owns and a task file may never set."""
    return (
        name in _REFUSED_ALWAYS
        or name in _REFUSED_BY_MODULE.get(module, ())
    )


def check_plain_value(module: str, name: str, value: Any, where: str) -> Any:
    """Validate a plain parameter value with the binder's rules; returns it."""
    param = _task_settable(module, name, where)
    label = f"{where}: parameter {name!r}"
    if isinstance(value, list):
        if not param.repeatable:
            raise UsageError(f"{label}: expected a single value, got a list")
        return [
            _coerce(param, element, f"{label}[{position}]")
            for position, element in enumerate(value)
        ]
    return _coerce(param, value, label)


def render_argv(
    step: StepSpec,
    values: Mapping[str, Any],
    *,
    store: str,
    task: str,
    step_index: int,
    item: Any = None,
) -> list[str]:
    """The child argv for one step: injected flags, then its parameters."""
    argv = [sys.executable, "-m", "gleam", step.module, "--json"]
    if step.module in ("check", "investigate"):
        argv += ["--store", store]
    if step.module == "investigate":
        origin = f"serve/{task}/{step_index}"
        if item is not None:
            origin += f"/{item}"
        argv += ["--origin", origin]
    for name in step.params:
        param = _task_settable(step.module, name, step.where)
        flag = param.flag
        value = values[name]
        if param.boolean:
            if value:
                argv.append(flag)
        elif param.repeatable:
            elements = value if isinstance(value, (list, tuple)) else [value]
            for element in elements:
                argv += [flag, str(element)]
        else:
            argv += [flag, str(value)]
    return argv
