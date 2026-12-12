"""serve Starlark host: compiled task snippets and their bounded execution.

``pre-run`` / ``post-run`` are STATEMENT snippets (:func:`compile_snippet`,
:func:`run_snippet`): they read task variables by name as read-only
values, may call ``var("name", default)``, and write a variable by
assigning it at the snippet's top level. A ``post-run`` also sees
``result`` (the child's JSON Result envelope or None), ``ok`` and
``item``. Every snippet sees ``status``: the child's status exactly as
the scheduler recorded it, ``None`` outside ``post-run``; like ``ok`` it
is a predeclared name, so it shadows a variable of that name and an
assignment to it is an ordinary assignment. A ``!starlark`` step
parameter is an EXPRESSION (:func:`compile_expr`, :func:`eval_expr`)
over the variables. ``now()`` is the clock's whole seconds, truncated;
the caller passes the clock with ``now=`` and without one the name is
undefined. ``tolerate(reason)`` likewise exists only when the caller
passes a callback with ``tolerate=`` (the scheduler does so for the
``post-run`` of a child that failed and was not interrupted): the
reason must be a non-blank string, it reaches the callback verbatim
and at most once per snippet, and the caller counts it only when the
snippet succeeds.

Syntax errors are ``UsageError`` (every error with its line and
column); every run-time failure is :class:`SnippetError` and nothing
from the failed snippet counts. Runs are bounded by :data:`MAX_STEPS`
and :data:`MAX_ALLOC_BYTES`; values leaving a snippet are JSON data.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping, TypeVar

import starlark

from gleam.core.result import UsageError

__all__ = [
    "MAX_ALLOC_BYTES",
    "MAX_STEPS",
    "Expr",
    "Snippet",
    "SnippetError",
    "compile_expr",
    "compile_snippet",
    "eval_expr",
    "run_snippet",
]

MAX_STEPS = 1_000_000
MAX_ALLOC_BYTES = 16 * 1024 * 1024

_T = TypeVar("_T")
_TRACEBACK = "Traceback (most recent call last):"
# A traceback frame line: "  in <name> at <file>:<line>:<column>".
_FRAME_LINE = re.compile(r"\s*in .+ at .+:(?P<line>[0-9]+):(?P<column>[0-9]+)")
_ERROR_PREFIX = "Error: "
_SET_HINT = "convert sets with sorted(s) or list(s)"


class SnippetError(Exception):
    """A snippet failed at run time; nothing it produced counts."""

    def __init__(self, message: str, *, where: str = "") -> None:
        super().__init__(message)
        self.where = where
        self.message = message


@dataclass(frozen=True)
class Snippet:
    """A compiled Starlark statement snippet (``pre-run`` / ``post-run``)."""

    source: str
    where: str
    program: Any

    def loop_bound_names(self) -> set[str]:
        """Names a top-level ``for`` target binds as module globals.

        They are loop bookkeeping, not assignments the snippet made, so
        :func:`run_snippet` excludes them from the names it returns.
        """
        return _loop_bound(self.program._file.statements)


@dataclass(frozen=True)
class Expr:
    """A compiled Starlark expression (a ``!starlark`` step parameter)."""

    source: str
    where: str
    program: Any


def _compile(source: str, where: str, mode: str) -> Any:
    if not isinstance(source, str) or not source.strip():
        raise UsageError(
            f"{where}: expected a Starlark snippet, got {source!r}"
        )
    try:
        return starlark.compile(source, filename=where, mode=mode)
    except starlark.StarlarkSyntaxException as exc:
        raise UsageError(_syntax_message(where, exc)) from exc


def _syntax_message(where: str, exc: starlark.StarlarkSyntaxException) -> str:
    return "; ".join(
        f"{where}: line {error.position.line}, "
        f"column {error.position.column}: {error.message}"
        for error in exc.errors
    )


def _describe(where: str, text: str) -> str:
    lines = text.splitlines()
    if lines and lines[0].strip() == _TRACEBACK:
        lines = lines[1:]
    innermost = None
    while lines:
        frame = _FRAME_LINE.fullmatch(lines[0])
        if frame is None:
            break
        innermost = frame
        lines = lines[1:]
    message = " ".join(lines)
    if message.startswith(_ERROR_PREFIX):
        message = message[len(_ERROR_PREFIX):]
    if innermost is not None:
        return (
            f"{where}: line {innermost['line']}, "
            f"column {innermost['column']}: {message}"
        )
    return f"{where}: {message}"


def _execute(where: str, action: Callable[[], _T]) -> _T:
    try:
        return action()
    except SnippetError:
        raise
    except starlark.StarlarkSyntaxException as exc:
        raise SnippetError(_syntax_message(where, exc), where=where) from exc
    except Exception as exc:
        text = str(exc) or type(exc).__name__
        raise SnippetError(_describe(where, text), where=where) from exc


def _injection(
    variables: Mapping[str, Any], result: Any, ok: bool | None, item: Any,
    *, status: str | None = None, now: Callable[[], float] | None = None,
    tolerate: Callable[[str], None] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    def var(name: str, default: Any = None) -> Any:
        if name in variables:
            return starlark.to_value(variables[name])
        return starlark.to_value(default)

    predeclared = {
        name: starlark.to_value(value) for name, value in variables.items()
    }
    predeclared["result"] = starlark.to_value(result)
    predeclared["ok"] = starlark.to_value(ok)
    predeclared["item"] = starlark.to_value(item)
    predeclared["status"] = starlark.to_value(status)
    universal: dict[str, Any] = {"var": starlark.BuiltinFunction("var", var)}
    if now is not None:
        universal["now"] = starlark.BuiltinFunction("now", lambda: int(now()))
    if tolerate is not None:
        called = False

        def _tolerate(reason: Any) -> None:
            nonlocal called
            if not isinstance(reason, str) or not reason.strip():
                raise ValueError(
                    "tolerate() takes a non-blank reason string")
            if called:
                raise ValueError(
                    "tolerate() was already called in this snippet")
            called = True
            tolerate(reason)

        universal["tolerate"] = starlark.BuiltinFunction(
            "tolerate", _tolerate)
    return predeclared, universal


def _from_starlark(where: str, value: Any) -> Any:
    try:
        return starlark.from_value(value)
    except starlark.UnsupportedTypeError as exc:
        raise SnippetError(
            _describe(where, f"{exc} ({_SET_HINT})"), where=where
        ) from exc


def _require_json(where: str, label: str, value: Any) -> None:
    try:
        json.dumps(value, allow_nan=False)
    except ValueError as exc:
        raise SnippetError(
            _describe(where, f"{label} is not JSON data: {exc}"), where=where
        ) from exc


def _target_names(target: Any) -> set[str]:
    elements = getattr(target, "elements", None)
    if elements is not None:
        names: set[str] = set()
        for element in elements:
            names |= _target_names(element)
        return names
    name = getattr(target, "name", None)
    return {name} if isinstance(name, str) else set()


def _loop_bound(statements: Any) -> set[str]:
    # starlark 0.6.0 binds a top-level `for` target as a module global;
    # Program._file / ForStatement.vars / IfStatement.else_block are the
    # upstream attribute names (private, hence the exact version pin).
    names: set[str] = set()
    for statement in statements:
        kind = type(statement).__name__
        if kind == "ForStatement":
            names |= _target_names(statement.vars)
            names |= _loop_bound(statement.body)
        elif kind == "IfStatement":
            names |= _loop_bound(statement.body)
            names |= _loop_bound(statement.else_block or ())
    return names


def compile_snippet(source: str, where: str) -> Snippet:
    """Compile a statement snippet (a syntax error is a ``UsageError``)."""
    return Snippet(source, where, _compile(source, where, "file"))


def compile_expr(source: str, where: str) -> Expr:
    """Compile a single expression (a syntax error is a ``UsageError``)."""
    return Expr(source, where, _compile(source, where, "expression"))


def run_snippet(
    snippet: Snippet,
    variables: Mapping[str, Any],
    *,
    result: Any = None,
    ok: bool | None = None,
    item: Any = None,
    status: str | None = None,
    allowed: Iterable[str] | None = None,
    now: Callable[[], float] | None = None,
    tolerate: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Run a snippet; returns the names it assigned as JSON data.

    ``tolerate`` receives the reason of a ``tolerate(reason)`` call, at
    most one per snippet. The callback may have been called before a
    later statement fails, so the caller counts it only on success.
    """
    where = snippet.where
    declared = None if allowed is None else frozenset(allowed)

    def action() -> dict[str, Any]:
        predeclared, universal = _injection(
            variables, result, ok, item, status=status, now=now,
            tolerate=tolerate)
        module = snippet.program.exec(
            predeclared=predeclared,
            universal=universal,
            max_steps=MAX_STEPS,
            max_allocs=MAX_ALLOC_BYTES,
        )
        loop_bound = snippet.loop_bound_names()
        assigned = {
            name: _from_starlark(where, value)
            for name, value in module.globals.items()
            if name not in loop_bound
        }
        if declared is not None:
            for name in assigned:
                if name not in declared:
                    raise SnippetError(
                        f"{where}: variable {name!r} "
                        f"is not declared in pre-run",
                        where=where,
                    )
        for name, value in assigned.items():
            _require_json(where, f"variable {name!r}", value)
        return assigned

    return _execute(where, action)


def eval_expr(expr: Expr, variables: Mapping[str, Any],
              *, now: Callable[[], float] | None = None) -> Any:
    """Evaluate an expression over ``variables``; returns JSON data."""
    where = expr.where

    def action() -> Any:
        predeclared, universal = _injection(
            variables, None, None, None, now=now)
        value = expr.program.eval(
            predeclared=predeclared,
            universal=universal,
            max_steps=MAX_STEPS,
            max_allocs=MAX_ALLOC_BYTES,
        )
        plain = _from_starlark(where, value)
        _require_json(where, "result", plain)
        return plain

    return _execute(where, action)
