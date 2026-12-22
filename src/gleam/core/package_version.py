"""The version source for gleam: the release version and the package version.

A source-tree checkout reads the repository's ``pyproject.toml``; an
installed package (wheel or sdist) carries distribution metadata
instead and reads that. :func:`release_version` is that base string
alone, and the provenance User-Agent uses it so that observation ids --
content hashes of the records that carry the User-Agent -- stay stable
across commits and the pinned goldens only move with a release.

A source git checkout's dynamic version (:func:`package_version`)
appends the checkout's own identity to the base as a PEP 440 local
segment: ``+git<N>.g<hash>`` at ``N`` commits past the release tag,
with ``.dirty`` while tracked files differ, and ``+g<hash>`` when no
``v*`` tag is reachable. An exact clean release tag prints the plain
base alone, as does a checkout without git or an installed package. No
secondary version constant exists anywhere in gleam, and no User-Agent
may hardcode a version number.
"""

from __future__ import annotations

import importlib.metadata
import re
import subprocess
import tomllib
from pathlib import Path

__all__ = ["package_version", "release_version"]

#: The distribution name (the import package is ``gleam``).
_PACKAGE_NAME = "debian-gleam"

#: Repository pyproject.toml, resolved from this file's package tree;
#: an installed package has no such file next to it.
_PYPROJECT_PATH = Path(__file__).resolve().parents[3] / "pyproject.toml"

#: One ``git describe --tags --long --dirty`` line (a tagged commit),
#: and the bare-hash line ``--always`` prints when no tag is reachable.
_TAGGED = re.compile(
    r"(?P<tag>v.+)-(?P<distance>\d+)-g(?P<hash>[0-9a-f]+)"
    r"(?P<dirty>-dirty)?\Z")
_BARE = re.compile(r"(?P<hash>[0-9a-f]+)(?P<dirty>-dirty)?\Z")


def release_version() -> str:
    """The release version: the source tree's pyproject.toml, else the
    installed distribution metadata."""
    if _PYPROJECT_PATH.is_file():
        with _PYPROJECT_PATH.open("rb") as handle:
            return tomllib.load(handle)["project"]["version"]
    return importlib.metadata.version(_PACKAGE_NAME)


def package_version() -> str:
    """The dynamic version: the release version, plus the checkout's
    git local segment when this is a source git work tree that is not
    the exact clean release tag."""
    base = release_version()
    local = _git_local(base)
    return f"{base}+{local}" if local else base


def _git_local(base: str) -> str | None:
    """The local segment of the checkout, or None when git is absent,
    this is not a git work tree, or the checkout is exactly the clean
    release tag."""
    if not _PYPROJECT_PATH.is_file():
        return None
    try:
        completed = subprocess.run(
            ["git", "-C", str(_PYPROJECT_PATH.parent), "describe",
             "--tags", "--long", "--always", "--match", "v*", "--dirty"],
            capture_output=True, text=True, timeout=5, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    return _local_of(completed.stdout.strip(), base)


def _local_of(description: str, base: str) -> str | None:
    """The PEP 440 local segment for one ``git describe`` line, or None
    for the exact clean release tag (the plain base)."""
    tagged = _TAGGED.fullmatch(description)
    if tagged is not None:
        if (tagged["tag"] == f"v{base}" and tagged["distance"] == "0"
                and tagged["dirty"] is None):
            return None
        local = f"git{tagged['distance']}.g{tagged['hash']}"
        dirty = tagged["dirty"]
    else:
        bare = _BARE.fullmatch(description)
        if bare is None:
            return None
        local = "g" + bare["hash"]
        dirty = bare["dirty"]
    return local + (".dirty" if dirty else "")
