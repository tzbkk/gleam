"""serve task model: parameter tables, refusals, plain-value checks, argv.

Parameters are keyed by field name and validated with the binder's
own rules; serve-owned and flag-less names are refused; render_argv
injects ``--json``/``--store``/``--origin`` and renders the
parameters in file order (booleans only when true, repeatables once
per element).
"""

from __future__ import annotations

import sys
import unittest

from gleam.core.config.spec import MODULE_SPECS
from gleam.core.result import UsageError
from gleam.core.serve.model import (
    MODULES,
    SERVE_RUNNABLE_MODULES,
    StepSpec,
    TaskSpec,
    check_plain_value,
    is_refused,
    module_params,
    render_argv,
)
from gleam.core.serve.scripts import compile_expr, compile_snippet

WHERE = "tasks/orphans.yml: run[2]"
PREFIX = [sys.executable, "-m", "gleam"]
SERVE_OWNED = ("json", "verbose", "env_file")
MODULE_OWNED = {"check": ("store",),
                "investigate": ("store", "origin", "model_api_key")}


def step(module, params):
    return StepSpec(module, params, None, WHERE)


def render(a_step, values, **kwargs):
    options = {"store": "runs", "task": "orphans", "step_index": 2}
    options.update(kwargs)
    return render_argv(a_step, values, **options)


class ModuleParamsTest(unittest.TestCase):
    def test_investigate_package_flag(self):
        self.assertEqual(module_params("investigate")["package"].flag,
                         "--package")

    def test_covers_exactly_the_serve_modules(self):
        self.assertEqual(
            MODULES, ("udd", "bts", "repology", "check", "investigate",
                      "searxng"))
        for module in MODULES:
            with self.subTest(module=module):
                params = module_params(module)
                self.assertEqual(set(params),
                                 {p.name for p in MODULE_SPECS[module]})

    def test_serve_runnable_modules_is_the_modules_alias(self):
        self.assertIs(MODULES, SERVE_RUNNABLE_MODULES)
        self.assertEqual(
            SERVE_RUNNABLE_MODULES,
            ("udd", "bts", "repology", "check", "investigate", "searxng"))

    def test_params_are_the_spec_objects_by_name(self):
        for module in SERVE_RUNNABLE_MODULES:
            with self.subTest(module=module):
                params = module_params(module)
                spec_by_name = {p.name: p for p in MODULE_SPECS[module]}
                self.assertEqual(set(params), set(spec_by_name))
                for name, param in params.items():
                    self.assertIs(param, spec_by_name[name], name)

    def test_unknown_module_raises_key_error(self):
        for module in ("serve", "help", "version"):
            with self.subTest(module=module):
                with self.assertRaises(KeyError):
                    module_params(module)

    def test_params_are_keyed_by_field_name_not_by_flag(self):
        datasets = module_params("udd")["datasets"]
        self.assertEqual(datasets.flag, "--dataset")
        self.assertTrue(datasets.repeatable)
        self.assertNotIn("dataset", module_params("udd"))


class IsRefusedTest(unittest.TestCase):
    def test_serve_owned_names_are_refused_in_every_module(self):
        for module in MODULES:
            for name in SERVE_OWNED:
                with self.subTest(module=module, name=name):
                    self.assertTrue(is_refused(module, name))

    def test_module_specific_refusals(self):
        for module, names in MODULE_OWNED.items():
            for name in names:
                with self.subTest(module=module, name=name):
                    self.assertTrue(is_refused(module, name))

    def test_the_same_names_are_not_refused_elsewhere(self):
        for module in MODULES:
            for name in ("store", "origin", "model_api_key"):
                if name not in MODULE_OWNED.get(module, ()):
                    with self.subTest(module=module, name=name):
                        self.assertFalse(is_refused(module, name))

    def test_ordinary_parameters_are_not_refused(self):
        for module, name in (("investigate", "package"),
                             ("investigate", "model"),
                             ("investigate", "model_base"),
                             ("check", "run"),
                             ("bts", "bug_id"),
                             ("repology", "project"),
                             ("searxng", "start")):
            with self.subTest(module=module, name=name):
                self.assertFalse(is_refused(module, name))


class CheckPlainValueTest(unittest.TestCase):
    def refusal(self, module, name, value) -> str:
        with self.assertRaises(UsageError) as caught:
            check_plain_value(module, name, value, WHERE)
        self.assertEqual(caught.exception.exit_code, 2)
        return str(caught.exception)

    def test_accepts_a_yaml_int(self):
        value = check_plain_value("investigate", "limit", 50, WHERE)
        self.assertIs(type(value), int)
        self.assertEqual(value, 50)

    def test_rejects_a_value_below_the_binder_minimum(self):
        self.assertEqual(
            self.refusal("investigate", "limit", 0),
            f"{WHERE}: parameter 'limit': must be at least 1, got 0")

    def test_rejects_non_numeric_text(self):
        self.assertEqual(
            self.refusal("investigate", "limit", "abc"),
            f"{WHERE}: parameter 'limit': expected an integer, got 'abc'")

    def test_yaml_scalars_follow_the_cli_text_rules(self):
        rejected = {
            51: "must be at most 50, got 51",
            50.0: "expected an integer, got '50.0'",
            True: "expected an integer, got 'True'",
        }
        for value, wording in rejected.items():
            with self.subTest(value=value):
                self.assertEqual(
                    self.refusal("investigate", "limit", value),
                    f"{WHERE}: parameter 'limit': {wording}")
        self.assertEqual(
            check_plain_value("investigate", "limit", "50", WHERE), 50)

    def test_reuses_binder_wording_for_ranges_choices_and_names(self):
        self.assertEqual(
            self.refusal("investigate", "model_max_tokens", 70000),
            f"{WHERE}: parameter 'model_max_tokens': must be at most 65536, "
            f"got 70000")
        self.assertEqual(
            self.refusal("bts", "source", "xml"),
            f"{WHERE}: parameter 'source': expected one of "
            f"(auto, soap, mbox), got 'xml'")
        self.assertEqual(
            self.refusal("investigate", "package", "Bad_Name"),
            f"{WHERE}: parameter 'package': invalid Debian source package "
            f"name 'Bad_Name' (lowercase policy characters, at most 64)")
        self.assertEqual(
            self.refusal("investigate", "model_base", "ftp://example.org"),
            f"{WHERE}: parameter 'model_base': URL scheme must be http or "
            f"https, got 'ftp://example.org'")

    def test_coerces_float_and_text_parameters(self):
        self.assertEqual(
            check_plain_value("investigate", "timeout", 30, WHERE), 30.0)
        self.assertEqual(
            check_plain_value("investigate", "release", 12, WHERE), "12")
        self.assertEqual(
            check_plain_value("investigate", "model_base",
                              "http://127.0.0.1:8000/v1", WHERE),
            "http://127.0.0.1:8000/v1")

    def test_rejects_a_list_on_a_single_value_parameter(self):
        self.assertEqual(
            self.refusal("investigate", "package", ["a", "b"]),
            f"{WHERE}: parameter 'package': expected a single value, "
            f"got a list")

    def test_accepts_a_list_on_a_repeatable_parameter(self):
        self.assertEqual(
            check_plain_value("investigate", "datasets",
                              ["homepage", "sources"], WHERE),
            ["homepage", "sources"])
        self.assertEqual(
            check_plain_value("udd", "datasets", [], WHERE), [])

    def test_each_list_element_is_validated_on_its_own(self):
        self.assertEqual(
            check_plain_value("udd", "datasets", ["ok", 3], WHERE),
            ["ok", "3"])
        self.assertEqual(
            self.refusal("udd", "datasets", ["ok", None]),
            f"{WHERE}: parameter 'datasets'[1]: expected a plain value "
            f"(string, number or boolean), got None")

    def test_a_scalar_on_a_repeatable_parameter_stays_a_scalar(self):
        self.assertEqual(
            check_plain_value("udd", "datasets", "sources", WHERE), "sources")

    def test_boolean_parameter_requires_a_real_bool(self):
        for value in ("yes", "true", 1):
            with self.subTest(value=value):
                self.assertEqual(
                    self.refusal("investigate", "no_bts", value),
                    f"{WHERE}: parameter 'no_bts': expected a boolean, "
                    f"got {value!r}")
        self.assertIs(check_plain_value("investigate", "no_bts", True, WHERE),
                      True)
        self.assertIs(check_plain_value("investigate", "no_bts", False, WHERE),
                      False)

    def test_rejects_an_unknown_name(self):
        self.assertEqual(self.refusal("investigate", "nope", 1),
                         f"{WHERE}: unknown parameter 'nope' for investigate")

    def test_rejects_a_refused_name(self):
        for module, name in (("investigate", "store"),
                             ("investigate", "origin"),
                             ("investigate", "model_api_key"),
                             ("check", "store"),
                             ("udd", "json"), ("searxng", "verbose")):
            with self.subTest(module=module, name=name):
                self.assertEqual(
                    self.refusal(module, name, "x"),
                    f"{WHERE}: parameter {name!r} is serve-owned and may "
                    f"not be set in a task file")

    def test_rejects_none_and_mappings(self):
        self.assertEqual(
            self.refusal("investigate", "package", None),
            f"{WHERE}: parameter 'package': expected a plain value "
            f"(string, number or boolean), got None")
        self.assertEqual(
            self.refusal("investigate", "package", {"a": 1}),
            f"{WHERE}: parameter 'package': expected a plain value "
            f"(string, number or boolean), got {{'a': 1}}")

    def test_rejects_a_parameter_without_a_cli_flag(self):
        self.assertEqual(
            self.refusal("investigate", "temperature", 0.2),
            f"{WHERE}: parameter 'temperature' has no CLI flag and may "
            f"not be set in a task file")


class RenderArgvTest(unittest.TestCase):
    def test_investigate_step_injects_store_and_origin_with_the_item(self):
        params = {"package": "wizznic", "no_bts": True, "no_github": False,
                  "datasets": ["homepage", "sources"], "limit": 50}
        values = {name: check_plain_value("investigate", name, value, WHERE)
                  for name, value in params.items()}
        self.assertEqual(
            render(step("investigate", params), values, item="wizznic"),
            PREFIX + ["investigate", "--json",
                      "--store", "runs",
                      "--origin", "serve/orphans/2/wizznic",
                      "--package", "wizznic",
                      "--no-bts",
                      "--dataset", "homepage",
                      "--dataset", "sources",
                      "--limit", "50"])

    def test_investigate_step_without_an_item(self):
        argv = render(step("investigate", {"package": "ncdu"}),
                      {"package": "ncdu"})
        self.assertEqual(argv, PREFIX + ["investigate", "--json",
                                         "--store", "runs",
                                         "--origin", "serve/orphans/2",
                                         "--package", "ncdu"])
        argv = render(step("investigate", {"package": "ncdu"}),
                      {"package": "ncdu"}, item=None)
        self.assertEqual(argv, PREFIX + ["investigate", "--json",
                                         "--store", "runs",
                                         "--origin", "serve/orphans/2",
                                         "--package", "ncdu"])

    def test_investigate_step_with_no_parameters(self):
        self.assertEqual(
            render(step("investigate", {}), {}, store="evidence", task="t",
                   step_index=0, item="p"),
            PREFIX + ["investigate", "--json", "--store", "evidence",
                      "--origin", "serve/t/0/p"])

    def test_check_step_gets_the_store_and_never_an_origin(self):
        self.assertEqual(
            render(step("check", {}), {}),
            PREFIX + ["check", "--json", "--store", "runs"])
        # a check step with its own run directory gets no --store: the
        # child validates that run alone and refuses --store + --run
        self.assertEqual(
            render(step("check", {"run": "runs/r1"}), {"run": "runs/r1"},
                   item="ignored"),
            PREFIX + ["check", "--json", "--run", "runs/r1"])

    def test_udd_step_gets_neither_store_nor_origin(self):
        params = {"source": "wizznic", "datasets": ["sources"], "limit": 20}
        self.assertEqual(
            render(step("udd", params), dict(params), item="ignored"),
            PREFIX + ["udd", "--json", "--source", "wizznic",
                      "--dataset", "sources", "--limit", "20"])

    def test_expression_parameter_renders_its_evaluated_value(self):
        expr = compile_expr("package", WHERE)
        argv = render(step("investigate", {"package": expr}),
                      {"package": ["a", "b"][1]})
        self.assertEqual(
            argv, PREFIX + ["investigate", "--json", "--store", "runs",
                            "--origin", "serve/orphans/2", "--package", "b"])

    def test_scalar_on_a_repeatable_parameter_renders_once(self):
        argv = render(step("udd", {"datasets": "sources"}),
                      {"datasets": "sources"})
        self.assertEqual(argv[-2:], ["--dataset", "sources"])

    def test_parameters_keep_file_order(self):
        params = {"limit": 50, "source": "b", "release": "sid"}
        argv = render(step("udd", params), dict(params))
        self.assertEqual(argv, PREFIX + ["udd", "--json", "--limit", "50",
                                         "--source", "b", "--release", "sid"])

    def test_float_parameter_is_rendered_as_text(self):
        argv = render(step("udd", {"timeout": 30.0}), {"timeout": 30.0})
        self.assertEqual(argv[-2:], ["--timeout", "30.0"])

    def test_flagless_parameter_is_refused_at_render_time(self):
        with self.assertRaises(UsageError) as caught:
            render(step("investigate", {"temperature": 0.2}),
                   {"temperature": 0.2})
        self.assertEqual(
            str(caught.exception),
            f"{WHERE}: parameter 'temperature' has no CLI flag and may "
            f"not be set in a task file")


class SpecShapeTest(unittest.TestCase):
    def test_specs_are_frozen_and_carry_their_where(self):
        pre_run = compile_snippet("seen = []\n", "tasks/orphans.yml: pre-run")
        post_run = compile_snippet("seen = seen + [item]\n", WHERE)
        first = StepSpec("investigate", {"package": "wizznic"}, post_run,
                         WHERE)
        task = TaskSpec("orphans", "tasks/orphans.yml", 3600, None, True,
                        pre_run, (first,))
        self.assertEqual(
            (task.name, task.every_s, task.interval_s, task.enabled),
            ("orphans", 3600, None, True))
        self.assertIs(task.pre_run, pre_run)
        self.assertIs(task.steps[0].post_run, post_run)
        with self.assertRaises(AttributeError):
            task.enabled = False
        with self.assertRaises(AttributeError):
            first.module = "check"


if __name__ == "__main__":
    unittest.main()
