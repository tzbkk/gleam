"""serve registry: strict load-time validation of tasks.json.

Every S2 rule is exercised against ``load_registry`` on a tmp store:
file-level shape, per-task field contracts, the computed investigate
param allowlist (derived in-test from ``_INVESTIGATE_PARAMS`` the
same way the registry computes it — never hand-copied), the
package/packages_file exclusivity, and the packages_file store-root
jail. Error messages are asserted by the ``tasks.json: ...`` /
``tasks.json: task "NAME": ...`` prefix patterns only, so wording
stays free.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest

from gleam.core.config.spec import _INVESTIGATE_PARAMS
from gleam.core.result import UsageError
from gleam.core.serve.registry import (
    TASKS_FILENAME,
    TaskSpec,
    investigate_task_params,
    load_registry,
)

TASK_PREFIX = r"tasks\.json: task \"daily\": "
FILE_PREFIX = r"tasks\.json: "


def investigate_task() -> dict:
    """A minimal valid investigate entry (single package)."""
    return {
        "name": "daily",
        "type": "investigate",
        "interval_s": 3600,
        "params": {
            "package": "wizznic",
            "model": "qwen",
            "model_base": "http://127.0.0.1:8000/v1",
        },
    }


class RegistryHarness(unittest.TestCase):
    """Base: write a tasks.json into a tmp store and load it."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = self._tmp.name
        self.addCleanup(self._tmp.cleanup)

    def write_tasks(self, payload) -> str:
        path = os.path.join(self.store, TASKS_FILENAME)
        if isinstance(payload, str):  # raw document (for malformed JSON)
            text = payload
        else:
            text = json.dumps(payload)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        return path

    def load(self) -> tuple[TaskSpec, ...]:
        return load_registry(self.store)

    def refuse(self, pattern: str) -> None:
        """Loading must raise UsageError matching the message prefix."""
        with self.assertRaisesRegex(UsageError, pattern):
            self.load()


class HappyPathTest(RegistryHarness):
    def test_happy_investigate_task_defaults_and_passthrough(self):
        """One valid task: defaults (enabled, timeout), params passed
        through verbatim, packages_file None."""
        self.write_tasks({"tasks": [investigate_task()]})
        specs = self.load()
        self.assertEqual(len(specs), 1)
        spec = specs[0]
        self.assertEqual(spec.name, "daily")
        self.assertEqual(spec.type, "investigate")
        self.assertTrue(spec.enabled)
        self.assertEqual(spec.interval_s, 3600)
        self.assertEqual(spec.timeout_s, 3600)  # default
        self.assertEqual(
            spec.params,
            {"package": "wizznic", "model": "qwen",
             "model_base": "http://127.0.0.1:8000/v1"},
        )
        self.assertIsNone(spec.packages_file)

    def test_file_order_preserved_and_overrides_honored(self):
        """Specs come back in file order; explicit enabled=False and
        timeout_s survive."""
        second = investigate_task()
        second.update(name="hourly", interval_s=60, timeout_s=86400,
                      enabled=False)
        self.write_tasks({"tasks": [investigate_task(), second]})
        first, spec = self.load()
        self.assertEqual([first.name, spec.name], ["daily", "hourly"])
        self.assertFalse(spec.enabled)
        self.assertEqual(spec.timeout_s, 86400)
        self.assertEqual(spec.interval_s, 60)

    def test_empty_tasks_is_valid_idle_serve(self):
        self.write_tasks({"tasks": []})
        self.assertEqual(self.load(), ())


class FileLevelTest(RegistryHarness):
    def test_missing_file_tells_operator_to_author_it(self):
        with self.assertRaisesRegex(
                UsageError, r"tasks\.json: .*docs/serve\.md"):
            self.load()

    def test_unparseable_json_refused(self):
        self.write_tasks("{not json")
        self.refuse(FILE_PREFIX)

    def test_top_level_must_be_object(self):
        self.write_tasks([{"tasks": []}])
        self.refuse(FILE_PREFIX)

    def test_unknown_top_level_key_refused(self):
        self.write_tasks({"tasks": [], "schedule": {}})
        self.refuse(FILE_PREFIX)

    def test_missing_tasks_key_refused(self):
        self.write_tasks({})
        self.refuse(FILE_PREFIX)

    def test_tasks_must_be_list(self):
        self.write_tasks({"tasks": {"name": "daily"}})
        self.refuse(FILE_PREFIX)


class TaskFieldTest(RegistryHarness):
    def test_bad_name_refused_with_name_pattern(self):
        task = investigate_task()
        task["name"] = "Daily_Review"
        self.write_tasks({"tasks": [task]})
        self.refuse(r'tasks\.json: task "Daily_Review": ')

    def test_duplicate_name_refused(self):
        self.write_tasks({"tasks": [investigate_task(),
                                    investigate_task()]})
        self.refuse(TASK_PREFIX)

    def test_bad_type_refused(self):
        task = investigate_task()
        task["type"] = "scan"
        self.write_tasks({"tasks": [task]})
        self.refuse(TASK_PREFIX)

    def test_non_bool_enabled_refused(self):
        task = investigate_task()
        task["enabled"] = "yes"
        self.write_tasks({"tasks": [task]})
        self.refuse(TASK_PREFIX)

    def test_interval_bounds_refused(self):
        for bad in (59, 2 ** 31 + 1, "3600", True, 3600.0):
            task = investigate_task()
            task["interval_s"] = bad
            self.write_tasks({"tasks": [task]})
            self.refuse(TASK_PREFIX)

    def test_missing_interval_refused(self):
        task = investigate_task()
        del task["interval_s"]
        self.write_tasks({"tasks": [task]})
        self.refuse(TASK_PREFIX)

    def test_timeout_bounds_refused(self):
        for bad in (59, 86401, "3600", False):
            task = investigate_task()
            task["timeout_s"] = bad
            self.write_tasks({"tasks": [task]})
            self.refuse(TASK_PREFIX)

    def test_unknown_task_field_refused(self):
        task = investigate_task()
        task["interval"] = 60  # typo'd key would silently no-op
        self.write_tasks({"tasks": [task]})
        self.refuse(TASK_PREFIX)


class InvestigateParamsTest(RegistryHarness):
    def test_allowlist_is_computed_from_the_spec(self):
        """The allowlist equals package + flagged _INVESTIGATE_PARAMS
        keys minus the serve-owned set, derived here independently."""
        flagged = {p.name for p in _INVESTIGATE_PARAMS
                   if p.flag is not None}
        expected = (flagged | {"package"}) - {
            "store", "json", "verbose", "env_file", "origin"}
        self.assertEqual(investigate_task_params(),
                         frozenset(expected))
        # Membership probes (spec-pinned):
        for allowed in ("package", "model", "model_base",
                        "no_search_web", "max_rounds"):
            self.assertIn(allowed, investigate_task_params())
        for refused in ("store", "json", "verbose", "env_file",
                        "origin",  # serve injects serve/<task>/<pkg>
                        "temperature"):  # env-only: no flag, not task-able
            self.assertNotIn(refused, investigate_task_params())

    def test_unknown_param_key_refused(self):
        task = investigate_task()
        task["params"]["bogus"] = 1
        self.write_tasks({"tasks": [task]})
        self.refuse(TASK_PREFIX)

    def test_serve_owned_params_refused(self):
        """store/json/verbose/env_file are refused even though each
        carries an investigate flag (the minus-set in action)."""
        for key in ("store", "json", "verbose", "env_file"):
            task = investigate_task()
            task["params"][key] = "x"
            self.write_tasks({"tasks": [task]})
            self.refuse(TASK_PREFIX)

    def test_origin_param_refused(self):
        """origin is serve-owned: the scheduler always injects
        ``--origin serve/<task>/<package>`` and the binder resolves
        duplicate value flags last-occurrence-wins, so a task-param
        origin would silently corrupt the provenance."""
        task = investigate_task()
        task["params"]["origin"] = "manual"
        self.write_tasks({"tasks": [task]})
        with self.assertRaisesRegex(UsageError, r'"origin"'):
            self.load()

    def test_both_package_and_packages_file_refused(self):
        task = investigate_task()
        task["params"]["packages_file"] = "gleam-sigma.daily.packages.txt"
        self.write_tasks({"tasks": [task]})
        self.refuse(TASK_PREFIX)

    def test_neither_package_nor_packages_file_refused(self):
        task = investigate_task()
        del task["params"]["package"]
        self.write_tasks({"tasks": [task]})
        self.refuse(TASK_PREFIX)

    def test_missing_model_refused(self):
        task = investigate_task()
        del task["params"]["model"]
        self.write_tasks({"tasks": [task]})
        self.refuse(TASK_PREFIX)

    def test_missing_model_base_refused(self):
        task = investigate_task()
        del task["params"]["model_base"]
        self.write_tasks({"tasks": [task]})
        self.refuse(TASK_PREFIX)

    def test_value_semantics_not_checked_at_load(self):
        """Layering: nonsense param VALUES pass load (presence and
        allowlist only); the child entry fails on them later."""
        task = investigate_task()
        task["params"]["model_base"] = "not a url"
        task["params"]["max_rounds"] = -5
        self.write_tasks({"tasks": [task]})
        self.assertEqual(len(self.load()), 1)


class PackagesFileTest(RegistryHarness):
    def write_packages_file(self, rel: str = "gleam-sigma.daily"
                                          ".packages.txt") -> None:
        path = os.path.join(self.store, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("wizznic\n# comment\n\nncdu\n")
        task = investigate_task()
        del task["params"]["package"]
        task["params"]["packages_file"] = rel
        self.write_tasks({"tasks": [task]})

    def test_valid_packages_file_resolves_to_realpath(self):
        """Happy path: file inside the store resolves to its absolute
        real path on the spec; content is NOT validated here."""
        rel = "gleam-sigma.daily.packages.txt"
        self.write_packages_file(rel)
        spec = self.load()[0]
        self.assertEqual(spec.packages_file,
                         os.path.realpath(os.path.join(self.store, rel)))

    def test_nested_and_absolute_inside_store_accepted(self):
        os.makedirs(os.path.join(self.store, "lists"))
        with open(os.path.join(self.store, "lists", "pkgs.txt"),
                  "w", encoding="utf-8") as fh:
            fh.write("ncdu\n")
        for value in ("lists/pkgs.txt", "./lists/pkgs.txt",
                      os.path.join(self.store, "lists", "pkgs.txt")):
            task = investigate_task()
            del task["params"]["package"]
            task["params"]["packages_file"] = value
            self.write_tasks({"tasks": [task]})
            spec = self.load()[0]
            self.assertEqual(
                spec.packages_file,
                os.path.realpath(os.path.join(self.store, "lists",
                                              "pkgs.txt")))

    def test_dotdot_escape_refused(self):
        """../escape targets a file that exists OUTSIDE the store."""
        outside = os.path.join(os.path.dirname(self.store), "evil.txt")
        with open(outside, "w", encoding="utf-8") as fh:
            fh.write("wizznic\n")
        self.addCleanup(os.unlink, outside)
        task = investigate_task()
        del task["params"]["package"]
        task["params"]["packages_file"] = "../evil.txt"
        self.write_tasks({"tasks": [task]})
        self.refuse(TASK_PREFIX)

    def test_absolute_path_outside_store_refused(self):
        task = investigate_task()
        del task["params"]["package"]
        task["params"]["packages_file"] = "/etc/hostname"
        self.write_tasks({"tasks": [task]})
        self.refuse(TASK_PREFIX)

    def test_symlink_escape_refused(self):
        """A symlink inside the store pointing outside is a jail
        break: realpath resolves it, the prefix check refuses."""
        outside = os.path.join(os.path.dirname(self.store), "outside.txt")
        with open(outside, "w", encoding="utf-8") as fh:
            fh.write("wizznic\n")
        self.addCleanup(os.unlink, outside)
        link = os.path.join(self.store, "leak.txt")
        os.symlink(outside, link)
        self.addCleanup(os.unlink, link)
        task = investigate_task()
        del task["params"]["package"]
        task["params"]["packages_file"] = "leak.txt"
        self.write_tasks({"tasks": [task]})
        self.refuse(TASK_PREFIX)

    def test_missing_packages_file_on_disk_refused(self):
        """Typo guard: the file must exist at load time."""
        task = investigate_task()
        del task["params"]["package"]
        task["params"]["packages_file"] = "no-such-list.txt"
        self.write_tasks({"tasks": [task]})
        self.refuse(TASK_PREFIX)


class CheckTaskTest(RegistryHarness):
    def test_happy_check_task_with_empty_params(self):
        self.write_tasks({"tasks": [
            {"name": "audit", "type": "check", "interval_s": 60,
             "params": {}}]})
        spec = self.load()[0]
        self.assertEqual(spec.type, "check")
        self.assertEqual(spec.params, {})
        self.assertIsNone(spec.packages_file)

    def test_check_task_with_params_refused(self):
        """serve passes its own --store; check tasks carry nothing."""
        self.write_tasks({"tasks": [
            {"name": "audit", "type": "check", "interval_s": 60,
             "params": {"store": "elsewhere"}}]})
        self.refuse(r"tasks\.json: task \"audit\": ")


if __name__ == "__main__":
    unittest.main()
