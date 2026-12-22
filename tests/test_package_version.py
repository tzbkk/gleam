"""The version source: release base, dynamic git local segment, UA."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

from gleam.core import package_version as pv
from gleam.core import user_agent

PYPROJECT = '[project]\nversion = "0.2.4"\n'

_LOCK = Path(__file__).resolve().parents[1] / "uv.lock"


def describe(stdout: str = "", returncode: int = 0,
             stderr: str = "") -> subprocess.CompletedProcess:
    """One finished ``git describe`` call."""
    return subprocess.CompletedProcess(["git"], returncode, stdout, stderr)


class LocalSegmentTests(unittest.TestCase):
    """``_local_of``: one ``git describe`` line to a local segment."""

    def test_exact_clean_release_tag_is_the_plain_base(self):
        self.assertIsNone(pv._local_of("v0.2.4-0-gabc1234", "0.2.4"))

    def test_commits_past_the_tag_add_distance_and_hash(self):
        self.assertEqual(pv._local_of("v0.2.4-87-gf3e5b1d", "0.2.4"),
                         "git87.gf3e5b1d")

    def test_a_dirty_tree_marks_the_local_segment(self):
        self.assertEqual(pv._local_of("v0.2.4-87-gf3e5b1d-dirty", "0.2.4"),
                         "git87.gf3e5b1d.dirty")

    def test_a_dirty_tree_on_the_tag_keeps_the_checkout_identity(self):
        self.assertEqual(pv._local_of("v0.2.4-0-gabc1234-dirty", "0.2.4"),
                         "git0.gabc1234.dirty")

    def test_a_tag_that_is_not_the_release_version_is_not_plain(self):
        self.assertEqual(pv._local_of("v0.2.4-0-gabc1234", "0.2.5"),
                         "git0.gabc1234")

    def test_no_reachable_tag_uses_the_bare_hash(self):
        self.assertEqual(pv._local_of("f3e5b1d", "0.2.4"), "gf3e5b1d")
        self.assertEqual(pv._local_of("f3e5b1d-dirty", "0.2.4"),
                         "gf3e5b1d.dirty")

    def test_anything_else_is_no_segment(self):
        for line in ("", "noise", "v0.2.4", "v0.2.4-87-gZZZZ",
                     "v0.2.4-87-gf3e5b1d-other"):
            with self.subTest(line=line):
                self.assertIsNone(pv._local_of(line, "0.2.4"))


class PackageVersionTests(unittest.TestCase):
    """``package_version`` / ``release_version`` around the git call."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.pyproject = self.root / "pyproject.toml"
        self.pyproject.write_text(PYPROJECT, encoding="utf-8")

    def version_with(self, line: str) -> str:
        with patch.object(pv, "_PYPROJECT_PATH", self.pyproject), \
                patch.object(pv.subprocess, "run",
                             return_value=describe(line + "\n")) as run:
            version = pv.package_version()
        run.assert_called_once()
        return version

    def test_clean_release_tag_prints_the_plain_base(self):
        self.assertEqual(self.version_with("v0.2.4-0-gabc1234"), "0.2.4")

    def test_source_tree_appends_the_git_local_segment(self):
        self.assertEqual(self.version_with("v0.2.4-87-gf3e5b1d"),
                         "0.2.4+git87.gf3e5b1d")

    def test_dirty_tree_appends_the_dirty_marker(self):
        self.assertEqual(self.version_with("v0.2.4-87-gf3e5b1d-dirty"),
                         "0.2.4+git87.gf3e5b1d.dirty")

    def test_git_runs_in_the_repository_with_tag_distance_and_dirt(self):
        with patch.object(pv, "_PYPROJECT_PATH", self.pyproject), \
                patch.object(pv.subprocess, "run",
                             return_value=describe("v0.2.4-0-gabc1234\n")
                             ) as run:
            pv.package_version()
        self.assertEqual(
            run.call_args.args[0],
            ["git", "-C", str(self.root), "describe", "--tags", "--long",
             "--always", "--match", "v*", "--dirty"])
        self.assertEqual(run.call_args.kwargs,
                         {"capture_output": True, "text": True,
                          "timeout": 5, "check": False})

    def test_a_failed_git_call_falls_back_to_the_release_version(self):
        with patch.object(pv, "_PYPROJECT_PATH", self.pyproject), \
                patch.object(pv.subprocess, "run",
                             return_value=describe("", 128, "fatal")):
            self.assertEqual(pv.package_version(), "0.2.4")

    def test_missing_or_timing_out_git_falls_back_to_the_release_version(
            self):
        for error in (FileNotFoundError("git"), subprocess.TimeoutExpired(
                ["git"], 5)):
            with self.subTest(error=type(error).__name__), \
                    patch.object(pv, "_PYPROJECT_PATH", self.pyproject), \
                    patch.object(pv.subprocess, "run", side_effect=error):
                self.assertEqual(pv.package_version(), "0.2.4")

    def test_installed_package_reads_metadata_and_runs_no_git(self):
        with patch.object(pv, "_PYPROJECT_PATH",
                          Path("/nonexistent/pyproject.toml")), patch(
                "gleam.core.package_version.importlib.metadata.version",
                return_value="9.9.9") as metadata_version, \
                patch.object(pv.subprocess, "run",
                             side_effect=AssertionError("git ran")):
            self.assertEqual(pv.package_version(), "9.9.9")
        metadata_version.assert_called_once_with("debian-gleam")

    def test_release_version_reads_pyproject_then_metadata(self):
        with patch.object(pv, "_PYPROJECT_PATH", self.pyproject):
            self.assertEqual(pv.release_version(), "0.2.4")
        with patch.object(pv, "_PYPROJECT_PATH",
                          Path("/nonexistent/pyproject.toml")), patch(
                "gleam.core.package_version.importlib.metadata.version",
                return_value="9.9.9"):
            self.assertEqual(pv.release_version(), "9.9.9")

    def test_the_user_agent_carries_the_release_version_alone(self):
        ua = user_agent.USER_AGENT
        self.assertTrue(
            ua.startswith(f"gleam/{pv.release_version()} "), ua)
        self.assertNotIn("+", ua.split(" ", 1)[0])


class ReleaseMetadataTests(unittest.TestCase):
    """The release version and the lock file must agree."""

    def test_uv_lock_records_the_pyproject_release_version(self):
        with _LOCK.open("rb") as handle:
            lock = tomllib.load(handle)
        root = [pkg for pkg in lock["package"]
                if pkg["name"] == "debian-gleam"]
        self.assertEqual(len(root), 1)
        self.assertEqual(root[0]["version"], pv.release_version())


@unittest.skipUnless(shutil.which("git"), "git is not installed")
class RealGitCheckoutTests(unittest.TestCase):
    """A throwaway git repository through the real ``git describe``."""

    def git(self, root: Path, *args: str) -> str:
        done = subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True, text=True, check=True,
        )
        return done.stdout.strip()

    def init(self, root: Path) -> None:
        self.git(root, "init", "-q")
        self.git(root, "config", "user.email", "t@example.invalid")
        self.git(root, "config", "user.name", "t")
        (root / "pyproject.toml").write_text(PYPROJECT, encoding="utf-8")
        self.git(root, "add", "pyproject.toml")
        self.git(root, "commit", "-q", "-m", "one")

    def test_release_tag_ahead_and_dirty_states(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            self.init(root)
            self.git(root, "tag", "v0.2.4")
            with patch.object(pv, "_PYPROJECT_PATH",
                              root / "pyproject.toml"):
                self.assertEqual(pv.package_version(), "0.2.4")
                (root / "notes.txt").write_text("x", encoding="utf-8")
                self.git(root, "add", "notes.txt")
                self.git(root, "commit", "-q", "-m", "two")
                clean = pv.package_version()
                self.assertRegex(clean, r"^0\.2\.4\+git1\.g[0-9a-f]{4,}$")
                # an untracked scratch file is not a local modification
                (root / "scratch.tmp").write_text("s", encoding="utf-8")
                self.assertEqual(pv.package_version(), clean)
                (root / "notes.txt").write_text("changed", encoding="utf-8")
                self.assertEqual(pv.package_version(), clean + ".dirty")

    def test_a_repository_without_tags_reports_the_bare_hash(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            self.init(root)
            with patch.object(pv, "_PYPROJECT_PATH",
                              root / "pyproject.toml"):
                self.assertRegex(pv.package_version(),
                                 r"^0\.2\.4\+g[0-9a-f]{4,}$")
