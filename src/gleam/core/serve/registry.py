"""serve task registry: the task files named on the serve command line.

:func:`load_tasks` reads one YAML task file per ``--task FILE`` (the
file stem is the task name), validates it strictly and returns one
:class:`TaskSpec <gleam.core.serve.model.TaskSpec>` per path, in the
order given. A ``!starlark`` scalar is a run-time expression; every
other value is validated here. Each failure is one
:class:`UsageError <gleam.core.result.UsageError>` naming the file.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Any, Iterable, Sequence

import yaml
from yaml.constructor import ConstructorError

from gleam.core.result import UsageError
from gleam.core.serve.duration import MIN_EVERY_S, parse_duration
from gleam.core.serve.model import (
    MODULES,
    StepSpec,
    TaskSpec,
    check_plain_value,
)
from gleam.core.serve.scripts import compile_expr, compile_snippet

__all__ = ["StepSpec", "TaskSpec", "load_tasks"]

_TASK_EXTENSIONS = (".yml", ".yaml")
_NAME = "[a-z0-9][a-z0-9-]{0,63}"
_NAME_PATTERN = re.compile(_NAME)
_TASK_FIELDS = frozenset({"every", "interval", "enabled", "pre-run", "run"})
_STEP_FIELDS = frozenset({"post-run"})


@dataclass(frozen=True)
class _Starlark:
    text: str

    def __repr__(self) -> str:
        return f"!starlark {self.text!r}"


class _TaskLoader(yaml.SafeLoader):
    pass


def _construct_starlark(loader: yaml.SafeLoader, node: yaml.Node) -> _Starlark:
    if not isinstance(node, yaml.ScalarNode):
        raise ConstructorError(
            None, None, f"!starlark takes a scalar expression, got {node.id}",
            node.start_mark,
        )
    return _Starlark(loader.construct_scalar(node))


_TaskLoader.add_constructor("!starlark", _construct_starlark)


def load_tasks(paths: Sequence[str]) -> tuple[TaskSpec, ...]:
    """The validated task specs behind ``paths``, in that order."""
    if not paths:
        raise UsageError("serve: at least one --task FILE is required")
    specs: list[TaskSpec] = []
    paths_by_name: dict[str, str] = {}
    for path in paths:
        stem, extension = os.path.splitext(os.path.basename(path))
        if extension not in _TASK_EXTENSIONS or not os.path.isfile(path):
            raise UsageError(
                f"{path}: not a task file: expected an existing .yml or "
                f".yaml file"
            )
        if not _NAME_PATTERN.fullmatch(stem):
            raise UsageError(
                f"{path}: task name must match ^{_NAME}$ (the file name is "
                f"the task name), got {stem!r}"
            )
        if stem in paths_by_name:
            raise UsageError(
                f"{path}: duplicate task name {stem!r}: also defined by "
                f"{paths_by_name[stem]}"
            )
        paths_by_name[stem] = path
        specs.append(_build_task(_read_task_file(path), path, stem))
    return tuple(specs)


def _read_task_file(path: str) -> Any:
    try:
        with open(path, encoding="utf-8") as fh:
            return yaml.load(fh, Loader=_TaskLoader)
    except yaml.MarkedYAMLError as exc:
        mark = exc.problem_mark
        where = (f"{path}:{mark.line + 1}:{mark.column + 1}"
                 if mark is not None else path)
        raise UsageError(f"{where}: not valid YAML: {exc.problem}") from exc
    except yaml.YAMLError as exc:
        raise UsageError(f"{path}: not valid YAML: {exc}") from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise UsageError(f"{path}: cannot read task file: {exc}") from exc


def _build_task(document: Any, path: str, name: str) -> TaskSpec:
    if document is None:
        raise UsageError(f"{path}: task file must be a YAML mapping")
    if not isinstance(document, dict):
        raise UsageError(
            f"{path}: task file must be a YAML mapping, "
            f"got {type(document).__name__}"
        )
    _refuse_unknown(document, _TASK_FIELDS, path)
    has_every = "every" in document
    has_interval = "interval" in document
    if has_every and has_interval:
        raise UsageError(
            f"{path}: give exactly one of every and interval, got both"
        )
    if not has_every and not has_interval:
        raise UsageError(
            f"{path}: give exactly one of every and interval, got neither"
        )
    every_s = None
    interval_s = None
    if has_every:
        every_s = parse_duration(
            document["every"], where=f"{path}: every", minimum_s=MIN_EVERY_S
        )
    else:
        interval_s = parse_duration(
            document["interval"], where=f"{path}: interval",
            minimum_s=MIN_EVERY_S,
        )
    enabled = document.get("enabled", True)
    if not isinstance(enabled, bool):
        raise UsageError(f"{path}: enabled must be a boolean, got {enabled!r}")
    pre_run = None
    if "pre-run" in document:
        pre_run = compile_snippet(
            _snippet_text(document["pre-run"], f"{path}: pre-run"),
            where=f"{path}: pre-run",
        )
    run = document.get("run")
    if not isinstance(run, list) or not run:
        raise UsageError(f"{path}: run must be a non-empty list of steps")
    steps = tuple(
        _build_step(step, f"{path}: run[{index}]")
        for index, step in enumerate(run, start=1)
    )
    return TaskSpec(
        name=name,
        path=path,
        every_s=every_s,
        interval_s=interval_s,
        enabled=enabled,
        pre_run=pre_run,
        steps=steps,
    )


def _build_step(step: Any, where: str) -> StepSpec:
    if not isinstance(step, dict):
        raise UsageError(
            f"{where}: step must be a mapping, got {type(step).__name__}"
        )
    modules = [key for key in step if key in MODULES]
    if len(modules) != 1:
        raise UsageError(
            f"{where}: expected exactly one step module among "
            f"{', '.join(MODULES)} as the key, got {sorted(step, key=repr)!r}"
        )
    module = modules[0]
    _refuse_unknown(set(step) - {module}, _STEP_FIELDS, where)
    parameters = step[module]
    if not isinstance(parameters, dict):
        raise UsageError(
            f"{where}: parameters must be a mapping, "
            f"got {type(parameters).__name__}"
        )
    params: dict[str, Any] = {}
    for key, value in parameters.items():
        if isinstance(value, _Starlark):
            params[key] = compile_expr(
                value.text, where=f"{where} parameter {key!r}"
            )
        else:
            params[key] = check_plain_value(module, key, value, where=where)
    post_run = None
    if "post-run" in step:
        post_run = compile_snippet(
            _snippet_text(step["post-run"], f"{where}: post-run"),
            where=f"{where} post-run",
        )
    return StepSpec(module, params, post_run, where=where)


def _snippet_text(source: Any, where: str) -> str:
    if not isinstance(source, str) or not source.strip():
        raise UsageError(
            f"{where} must be a Starlark snippet, got {source!r}"
        )
    return source


def _refuse_unknown(
    keys: Iterable[Any], allowed: frozenset[str], where: str
) -> None:
    unknown = set(keys) - allowed
    if unknown:
        raise UsageError(
            f"{where}: unknown field(s): "
            + ", ".join(sorted(repr(key) for key in unknown))
        )
