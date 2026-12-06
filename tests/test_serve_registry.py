"""serve registry: ``load_tasks`` over hand-written task files."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest

import yaml

from gleam.core.result import UsageError
from gleam.core.serve import model
from gleam.core.serve.registry import StepSpec, TaskSpec, load_tasks
from gleam.core.serve.scripts import Expr, Snippet

ARCHAEOLOGY = """\
# tasks/archaeology.yml        the task name is the file stem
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
"""
PRE_RUN = (
    'seen = var("seen", [])\n'
    'packages = ["ncdu", "wizznic"]\n'
    "todo = [p for p in packages if p not in seen]\n"
)
POST_RUN = "if ok:\n    seen = seen + [item]\n"
MINIMAL = "every: 1h\nrun:\n  - check: {}\n"
RUN = "run:\n  - check: {}\n"
MODULES_TEXT = ", ".join(model.MODULES)
DURATION_HINT = (
    "expected a number followed by one of s, m, h, d, w (at least 60s)"
)


class Harness(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name

    def path(self, filename: str) -> str:
        return os.path.join(self.root, filename)

    def write(self, filename: str, content) -> str:
        data = content if isinstance(content, bytes) else content.encode()
        with open(self.path(filename), "wb") as fh:
            fh.write(data)
        return self.path(filename)

    def load(self, *filenames: str) -> tuple[TaskSpec, ...]:
        return load_tasks([self.path(name) for name in filenames])

    def failure(self, *filenames: str) -> str:
        with self.assertRaises(UsageError) as caught:
            self.load(*filenames)
        return str(caught.exception)

    def message(self, content) -> str:
        self.write("task.yml", content)
        return self.failure("task.yml")

    def refuse(self, content, reason: str) -> None:
        self.assertEqual(
            self.message(content), f"{self.path('task.yml')}: {reason}"
        )


class HappyPathTest(Harness):
    def test_example_task_file_loads(self) -> None:
        path = self.write("archaeology.yml", ARCHAEOLOGY)
        spec, = self.load("archaeology.yml")
        self.assertEqual(spec.name, "archaeology")
        self.assertEqual(spec.path, path)
        self.assertEqual(spec.every_s, 86400)
        self.assertIs(spec.enabled, True)
        self.assertIs(type(spec.pre_run), Snippet)
        self.assertEqual(spec.pre_run.source, PRE_RUN)
        self.assertEqual(spec.pre_run.where, f"{path}: pre-run")
        step, = spec.steps
        self.assertIs(type(step), StepSpec)
        self.assertEqual(step.module, "investigate")
        self.assertEqual(step.where, f"{path}: run[1]")
        self.assertEqual(
            list(step.params), ["package", "model", "model_base", "no_bts"]
        )
        package = step.params["package"]
        self.assertIs(type(package), Expr)
        self.assertEqual(package.source, "todo")
        self.assertEqual(package.where, f"{path}: run[1] parameter 'package'")
        self.assertEqual(step.params["model"], "qwen/qwen3.5-9b")
        self.assertEqual(step.params["model_base"], "http://127.0.0.1:1234/v1")
        self.assertIs(step.params["no_bts"], True)
        self.assertIs(type(step.post_run), Snippet)
        self.assertEqual(step.post_run.source, POST_RUN)
        self.assertEqual(step.post_run.where, f"{path}: run[1] post-run")

    def test_investigate_model_retries_loads_and_renders_its_flag(
            self) -> None:
        self.write("retries.yml", """\
every: 1h
run:
  - investigate:
      package: ncdu
      model_retries: 3
""")
        step, = self.load("retries.yml")[0].steps
        self.assertIs(type(step.params["model_retries"]), int)
        self.assertEqual(step.params["model_retries"], 3)
        self.assertEqual(
            model.render_argv(step, dict(step.params), store="runs",
                              task="retries", step_index=1),
            [sys.executable, "-m", "gleam", "investigate", "--json",
             "--store", "runs", "--origin", "serve/retries/1",
             "--package", "ncdu", "--model-retries", "3"])

    def test_minimal_task(self) -> None:
        path = self.write("audit.yml", MINIMAL)
        spec, = self.load("audit.yml")
        self.assertEqual(
            spec,
            TaskSpec(
                name="audit",
                path=path,
                every_s=3600,
                interval_s=None,
                enabled=True,
                pre_run=None,
                steps=(StepSpec("check", {}, None, f"{path}: run[1]"),),
            ),
        )

    def test_interval_task(self) -> None:
        path = self.write("interval.yml", "interval: 1h\n" + RUN)
        spec, = self.load("interval.yml")
        self.assertIsNone(spec.every_s)
        self.assertEqual(spec.interval_s, 3600)

    def test_plain_values_are_coerced_in_file_order(self) -> None:
        path = self.write("mix.yaml", """\
every: 2h
enabled: false
run:
  - udd:
      source: ncdu
      limit: "5"
      timeout: 1.5
      datasets: [sources, uploads]
  - bts:
      bug_id: "42"
""")
        spec, = self.load("mix.yaml")
        self.assertEqual(spec.name, "mix")
        self.assertEqual(spec.every_s, 7200)
        self.assertIsNone(spec.interval_s)
        self.assertIs(spec.enabled, False)
        udd, bts = spec.steps
        self.assertEqual(udd.where, f"{path}: run[1]")
        self.assertIsNone(udd.post_run)
        self.assertEqual(
            list(udd.params), ["source", "limit", "timeout", "datasets"]
        )
        self.assertEqual(udd.params["source"], "ncdu")
        self.assertIs(type(udd.params["limit"]), int)
        self.assertEqual(udd.params["limit"], 5)
        self.assertIs(type(udd.params["timeout"]), float)
        self.assertEqual(udd.params["timeout"], 1.5)
        self.assertEqual(udd.params["datasets"], ["sources", "uploads"])
        self.assertEqual(bts.module, "bts")
        self.assertEqual(bts.where, f"{path}: run[2]")
        self.assertIs(type(bts.params["bug_id"]), int)
        self.assertEqual(bts.params, {"bug_id": 42})

    def test_starlark_scalar_forms_keep_their_text(self) -> None:
        self.write("expr.yml", """\
every: 1h
run:
  - investigate:
      package: !starlark "todo[0]"
      model: !starlark |
        "qwen/" + name
""")
        step, = self.load("expr.yml")[0].steps
        self.assertEqual(step.params["package"].source, "todo[0]")
        self.assertEqual(step.params["model"].source, '"qwen/" + name\n')
        self.assertEqual(
            step.params["model"].where,
            f"{self.path('expr.yml')}: run[1] parameter 'model'",
        )

    def test_order_follows_paths(self) -> None:
        self.write("b.yml", MINIMAL)
        self.write("a.yaml", MINIMAL)
        self.assertEqual(
            [s.name for s in self.load("b.yml", "a.yaml")], ["b", "a"]
        )
        self.assertEqual(
            [s.name for s in self.load("a.yaml", "b.yml")], ["a", "b"]
        )

    def test_step_and_task_spec_are_the_model_classes(self) -> None:
        self.assertIs(StepSpec, model.StepSpec)
        self.assertIs(TaskSpec, model.TaskSpec)

    def test_safe_loader_stays_without_the_tag(self) -> None:
        self.write("task.yml", MINIMAL)
        self.load("task.yml")
        self.assertNotIn("!starlark", yaml.SafeLoader.yaml_constructors)
        with self.assertRaises(yaml.YAMLError):
            yaml.safe_load("a: !starlark x")


class PathTest(Harness):
    NOT_A_TASK_FILE = (
        "not a task file: expected an existing .yml or .yaml file"
    )

    def assert_not_a_task_file(self, *filenames: str) -> None:
        for filename in filenames:
            with self.subTest(filename=filename):
                self.assertEqual(
                    self.failure(filename),
                    f"{self.path(filename)}: {self.NOT_A_TASK_FILE}",
                )

    def test_no_paths_refused(self) -> None:
        with self.assertRaises(UsageError) as caught:
            load_tasks([])
        self.assertEqual(
            str(caught.exception),
            "serve: at least one --task FILE is required",
        )

    def test_missing_file_refused(self) -> None:
        self.assert_not_a_task_file("missing.yml")

    def test_directory_refused(self) -> None:
        os.mkdir(self.path("dir.yml"))
        self.assert_not_a_task_file("dir.yml")

    def test_other_extension_refused(self) -> None:
        names = ("task.txt", "Task.YML", "task.yml.bak")
        for name in names:
            self.write(name, MINIMAL)
        self.assert_not_a_task_file(*names)

    def test_bad_task_name_refused(self) -> None:
        pattern = "^[a-z0-9][a-z0-9-]{0,63}$ (the file name is the task name)"
        for name in ("Daily_Review.yml", "-daily.yml", "a" * 65 + ".yml",
                     ".hidden.yml"):
            with self.subTest(name=name):
                self.write(name, MINIMAL)
                self.assertEqual(
                    self.failure(name),
                    f"{self.path(name)}: task name must match {pattern}, "
                    f"got {name[:-4]!r}",
                )

    def test_longest_accepted_name_loads(self) -> None:
        longest = "a" * 64
        self.write(f"{longest}.yml", MINIMAL)
        self.assertEqual([s.name for s in self.load(f"{longest}.yml")],
                         [longest])

    def test_duplicate_name_across_two_paths_refused(self) -> None:
        self.write("dup.yml", MINIMAL)
        self.write("dup.yaml", MINIMAL)
        first, second = self.path("dup.yml"), self.path("dup.yaml")
        self.assertEqual(
            self.failure("dup.yml", "dup.yaml"),
            f"{second}: duplicate task name 'dup': also defined by {first}",
        )
        self.assertEqual(
            self.failure("dup.yml", "dup.yml"),
            f"{first}: duplicate task name 'dup': also defined by {first}",
        )

    def test_later_file_error_names_that_file(self) -> None:
        self.write("good.yml", MINIMAL)
        self.write("bad.yml", "every: 1d\n")
        self.assertEqual(
            self.failure("good.yml", "bad.yml"),
            f"{self.path('bad.yml')}: run must be a non-empty list of steps",
        )


class YamlTest(Harness):
    def test_syntax_error_reports_line_and_column(self) -> None:
        for text, detail in (
            ("every: 1d\n\trun: []\n",
             "2:1: not valid YAML: found character '\\t' that cannot "
             "start any token"),
            ("every: 1d\nrun: []\n---\nevery: 2d\nrun: []\n",
             "3:1: not valid YAML: but found another document"),
        ):
            with self.subTest(text=text):
                self.assertEqual(
                    self.message(text), f"{self.path('task.yml')}:{detail}"
                )

    def test_unknown_tag_refused(self) -> None:
        for text, tag in (
            ("every: !bogus 1d\n", "!bogus"),
            ("every: !!python/object/apply:os.system 'echo pwned'\n",
             "tag:yaml.org,2002:python/object/apply:os.system"),
        ):
            with self.subTest(tag=tag):
                self.assertEqual(
                    self.message(text),
                    f"{self.path('task.yml')}:1:8: not valid YAML: could not "
                    f"determine a constructor for the tag '{tag}'",
                )

    def test_starlark_on_a_collection_node_refused(self) -> None:
        for text, detail in (
            ("every: 1d\nrun:\n  - udd:\n      datasets: !starlark [a, b]\n",
             "4:17: not valid YAML: !starlark takes a scalar expression, "
             "got sequence"),
            ("every: 1d\nrun:\n  - udd:\n      source: !starlark {a: 1}\n",
             "4:15: not valid YAML: !starlark takes a scalar expression, "
             "got mapping"),
        ):
            with self.subTest(text=text):
                self.assertEqual(
                    self.message(text), f"{self.path('task.yml')}:{detail}"
                )

    def test_non_mapping_document_refused(self) -> None:
        for text, kind in (("- every: 1d\n", "list"), ("just text\n", "str"),
                           ("42\n", "int")):
            with self.subTest(text=text):
                self.refuse(text, f"task file must be a YAML mapping, "
                                  f"got {kind}")

    def test_empty_file_refused(self) -> None:
        for text in ("", "# nothing here\n"):
            with self.subTest(text=text):
                self.refuse(text, "task file must be a YAML mapping")

    def test_undecodable_file_refused(self) -> None:
        path = self.write("task.yml", b"\xff\xfe every: 1d\n")
        self.assertEqual(
            self.failure("task.yml"),
            f"{path}: cannot read task file: 'utf-8' codec can't decode "
            "byte 0xff in position 0: invalid start byte",
        )

    def test_unprintable_character_refused_without_position(self) -> None:
        path = self.write("task.yml", "every: 1d\x00\n")
        self.assertEqual(
            self.failure("task.yml"),
            f"{path}: not valid YAML: unacceptable character #x0000: special "
            f'characters are not allowed\n  in "{path}", position 9',
        )


class TaskFieldTest(Harness):
    def test_unknown_fields_refused_sorted_and_quoted(self) -> None:
        self.refuse(
            "zed: 1\nevery: 1d\nalpha: 2\nrun: [{check: {}}]\n",
            "unknown field(s): 'alpha', 'zed'",
        )

    def test_missing_period_refused(self) -> None:
        self.refuse(RUN, "give exactly one of every and interval, got neither")

    def test_both_periods_refused(self) -> None:
        self.refuse(
            f"every: 1h\ninterval: 90m\n{RUN}",
            "give exactly one of every and interval, got both",
        )

    def test_bad_every_refused_by_the_duration_parser(self) -> None:
        for value, shown in (("3600", "3600"), ("30s", "'30s'"),
                             ("1 hour", "'1 hour'")):
            with self.subTest(value=value):
                self.refuse(
                    f"every: {value}\n{RUN}",
                    f"every: {DURATION_HINT}, got {shown}",
                )

    def test_bad_interval_refused_by_the_duration_parser(self) -> None:
        for value, shown in (("3600", "3600"), ("30s", "'30s'"),
                             ("1 hr", "'1 hr'")):
            with self.subTest(value=value):
                self.refuse(
                    f"interval: {value}\n{RUN}",
                    f"interval: {DURATION_HINT}, got {shown}",
                )

    def test_non_bool_enabled_refused(self) -> None:
        for value, shown in (("1", "1"), ('"true"', "'true'"),
                             ("", "None")):
            with self.subTest(value=value):
                self.refuse(
                    f"every: 1d\nenabled: {value}\n{RUN}",
                    f"enabled must be a boolean, got {shown}",
                )

    def test_blank_pre_run_refused(self) -> None:
        for value, shown in (('""', "''"), ('"   "', "'   '"),
                             ("", "None"), ("5", "5")):
            with self.subTest(value=value):
                self.refuse(
                    f"every: 1d\npre-run: {value}\n{RUN}",
                    f"pre-run must be a Starlark snippet, got {shown}",
                )

    def test_pre_run_syntax_error_carries_where(self) -> None:
        self.refuse(
            f"every: 1d\npre-run: |\n  if :\n{RUN}",
            "pre-run: line 1, column 4: syntax error at ':': "
            "expected expression",
        )

    def test_missing_run_refused(self) -> None:
        self.refuse("every: 1d\n", "run must be a non-empty list of steps")

    def test_empty_or_non_list_run_refused(self) -> None:
        for value in ("[]", "{}", "", "{check: {}}"):
            with self.subTest(value=value):
                self.refuse(
                    f"every: 1d\nrun: {value}\n",
                    "run must be a non-empty list of steps",
                )


class StepTest(Harness):
    def step(self, body: str) -> str:
        return f"every: 1d\nrun:\n  - {body}\n"

    def test_step_not_a_mapping_refused(self) -> None:
        for body, kind in (("check", "str"), ("5", "int"), ("[]", "list")):
            with self.subTest(body=body):
                self.refuse(
                    self.step(body),
                    f"run[1]: step must be a mapping, got {kind}",
                )

    def test_step_without_module_refused(self) -> None:
        cases = (
            ("{}", "[]"),
            ('post-run: "x = 1"', "['post-run']"),
            ("scan: {}", "['scan']"),
        )
        for body, keys in cases:
            with self.subTest(body=body):
                self.refuse(
                    self.step(body),
                    f"run[1]: expected exactly one step module among "
                    f"{MODULES_TEXT} as the key, got {keys}",
                )

    def test_step_with_two_modules_refused(self) -> None:
        self.refuse(
            "every: 1d\nrun:\n  - check: {}\n  - udd: {source: ncdu}\n"
            "    bts: {bug_id: 1}\n",
            f"run[2]: expected exactly one step module among "
            f"{MODULES_TEXT} as the key, got ['bts', 'udd']",
        )

    def test_step_unknown_field_refused(self) -> None:
        self.refuse(
            'every: 1d\nrun:\n  - check: {}\n    bogus: 1\n'
            '    post-run: "x = 1"\n',
            "run[1]: unknown field(s): 'bogus'",
        )

    def test_step_parameters_not_a_mapping_refused(self) -> None:
        for value, kind in (("", "NoneType"), ("x", "str"), ("[]", "list"),
                            ("5", "int")):
            with self.subTest(value=value):
                self.refuse(
                    self.step(f"check: {value}"),
                    f"run[1]: parameters must be a mapping, got {kind}",
                )

    def test_blank_post_run_refused(self) -> None:
        for value, shown in (('""', "''"), ("", "None"), ("7", "7")):
            with self.subTest(value=value):
                self.refuse(
                    f"every: 1d\nrun:\n  - check: {{}}\n    post-run: "
                    f"{value}\n",
                    f"run[1]: post-run must be a Starlark snippet, "
                    f"got {shown}",
                )

    def test_post_run_syntax_error_carries_where(self) -> None:
        self.refuse(
            'every: 1d\nrun:\n  - check: {}\n    post-run: |\n      if ok\n',
            "run[1] post-run: line 1, column 6: syntax error at 'newline': "
            "expected :",
        )

    def test_starlark_syntax_error_carries_where(self) -> None:
        self.refuse(
            'every: 1d\nrun:\n  - investigate:\n'
            '      package: !starlark "todo +"\n',
            "run[1] parameter 'package': line 1, column 7: syntax error at "
            "'newline': expected expression",
        )

    def test_empty_starlark_expression_refused(self) -> None:
        self.refuse(
            "every: 1d\nrun:\n  - investigate:\n      package: !starlark\n",
            "run[1] parameter 'package': expected a Starlark snippet, "
            "got ''",
        )

    def test_plain_values_go_through_the_model(self) -> None:
        cases = (
            ("udd: {limit: 0}",
             "parameter 'limit': must be at least 1, got 0"),
            ("udd: {bogus: 1}", "unknown parameter 'bogus' for udd"),
            ("investigate: {store: elsewhere}",
             "parameter 'store' is serve-owned and may not be set in a "
             "task file"),
            ("investigate: {model_retries: 11}",
             "parameter 'model_retries': must be at most 10, got 11"),
            ("check: {run: [a]}",
             "parameter 'run': expected a single value, got a list"),
            ("udd: {source: {a: 1}}",
             "parameter 'source': expected a plain value (string, number "
             "or boolean), got {'a': 1}"),
        )
        for body, reason in cases:
            with self.subTest(body=body):
                self.refuse(self.step(body), f"run[1]: {reason}")

    def test_nested_starlark_inside_a_list_is_refused(self) -> None:
        self.refuse(
            "every: 1d\nrun:\n  - udd:\n      datasets: [!starlark a, b]\n",
            "run[1]: parameter 'datasets'[0]: expected a plain value "
            "(string, number or boolean), got !starlark 'a'",
        )

    def test_non_string_keys_are_refused_not_a_crash(self) -> None:
        self.refuse(f"every: 1d\n1: x\n{RUN}", "unknown field(s): 1")
        self.refuse(
            "every: 1d\nrun:\n  - 1: {}\n",
            f"run[1]: expected exactly one step module among "
            f"{MODULES_TEXT} as the key, got [1]",
        )


if __name__ == "__main__":
    unittest.main()
