"""The single package-version source for every module and User-Agent.

A source-tree checkout reads the repository's ``pyproject.toml``; an
installed package (wheel or sdist) carries distribution metadata
instead and reads that. Both paths surface the identical value; no
secondary version constant exists anywhere in gleam, and no User-Agent
may hardcode a version number.
"""

from __future__ import annotations

import importlib.metadata
import tomllib
from pathlib import Path

__all__ = ["package_version"]

#: The distribution name (the import package is ``gleam``).
_PACKAGE_NAME = "debian-gleam"

#: Repository pyproject.toml, resolved from this file's package tree;
#: an installed package has no such file next to it.
_PYPROJECT_PATH = Path(__file__).resolve().parents[3] / "pyproject.toml"


def package_version() -> str:
    """The gleam version: the source tree's pyproject.toml, else the
    installed distribution metadata."""
    if _PYPROJECT_PATH.is_file():
        with _PYPROJECT_PATH.open("rb") as handle:
            return tomllib.load(handle)["project"]["version"]
    return importlib.metadata.version(_PACKAGE_NAME)
