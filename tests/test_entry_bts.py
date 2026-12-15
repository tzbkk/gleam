"""bts entry shell -- shapes, honest statuses, usage errors, control
message folding, zero storage.

No network anywhere: the fetch path is exercised through
``patch("gleam.entries.bts.BtsClient")``; the invalid-input cases fail
in the binder/required checks before any client could be constructed.
"""

import json
import os
import tempfile
import unittest
from dataclasses import replace
from unittest.mock import patch

from gleam.core.result import (
    DiagnosticItem,
    GOLDEN_FIELD_ORDER,
    Result,
    exit_code_for,
)
from gleam.core.sources.bts import BtsResult
from gleam.entries.bts import (
    KIND_BUG_RESULT,
    main,
    render_human,
    render_json,
    run,
)
from tests._helpers import capture_run

BTS_WHERE = "gleam.core.sources.bts"

BTS_DATA_FIELDS = {
    "bug_id",
    "source",
    "messages",
    "message_count",
    "truncated",
    "more_available",
    "provenance",
}


def fake_message(index):
    """One structured BTS message (the message shape)."""
    return {
        "index": index,
        "msg_num": index,
        "message_id": f"<bug-999999-{index}@bugs.debian.org>",
        "date": "Mon, 01 Jan 2024 00:00:00 UTC",
        "date_iso": "2024-01-01T00:00:00+00:00",
        "from": f"Reporter {index} <reporter{index}@example.test>",
        "subject": f"crash report part {index}",
        "subject_decoded": f"crash report part {index}",
        "body_text": f"body of message {index}",
        "body_chars": 18,
        "body_truncated": False,
        "html_only": False,
        "charsets": ["utf-8"],
        "attachments": [],
        "parse_defects": [],
        "urls": ["https://example.test/repro"],
        "source_url": "https://bugs.debian.org/cgi-bin/soap.cgi",
        "raw": {
            "offset": index,
            "bytes": 64,
            "sha256": "a" * 64,
            "boundary": "soap-header-body",
        },
        "provenance_note": "fixture message",
    }


def fake_bts_result(**overrides):
    """A minimal successful adapter result (soap, 2 messages)."""
    fields = dict(
        status="ok",
        bug_id=999999,
        source="soap",
        messages=[fake_message(1), fake_message(2)],
        message_count=2,
        truncated=False,
        more_available=False,
        provenance=["bts:bug=999999#msg=1", "bts:bug=999999#msg=2"],
    )
    fields.update(overrides)
    return BtsResult(**fields)


def run_main(argv):
    """Run main(argv) capturing stdout/stderr; returns (code, out, err)."""
    return capture_run(main, argv)


SHORT_COMMANDS = ["severity 999999 normal", "retitle 999999 a new title"]
LONG_COMMANDS = [
    "affects 999999 + alpha",
    "affects 999999 + beta",
    "affects 999999, gamma",
    "severity 999999 wishlist",
    "retitle 999999 the long title",
]
FOLDED_LONG = "\n".join([
    "[BTS control] 5 commands to control@bugs.debian.org "
    "(summarized; body not shown verbatim)",
    "commands: affects x3, retitle x1, severity x1",
    "affects: 3 unique packages",
    "bug 999999: referenced",
    "first: affects 999999 + alpha",
    "last: retitle 999999 the long title",
])
FOLDED_SHORT = "\n".join(["[BTS control]", *SHORT_COMMANDS])


def control_message(index, commands, *, body=None):
    """One adapter message addressed to control@bugs.debian.org with
    the private ``_is_control``/``_control`` record the BTS parser
    attaches (``BtsResult.to_data()`` strips both)."""
    body = "\n".join(commands) if body is None else body
    counts = {}
    for command in commands:
        name = command.split()[0].lower()
        counts[name] = counts.get(name, 0) + 1
    return {
        **fake_message(index),
        "subject": "Bug#999999: marked as affecting several packages",
        "subject_decoded": "Bug#999999: marked as affecting several packages",
        "body_text": body,
        "body_chars": len(body),
        "urls": [],
        "_is_control": True,
        "_control": {
            "body_chars": len(body),
            "command_counts": counts,
            "command_total": len(commands),
            "commands": list(commands),
            "first": commands[0],
            "last": commands[-1],
        },
    }


def control_bts_result(**overrides):
    """One plain message, one short control batch (<= 3 commands) and
    one long control batch (> 3 commands)."""
    messages = [
        fake_message(1),
        control_message(2, SHORT_COMMANDS),
        control_message(3, LONG_COMMANDS),
    ]
    fields = dict(
        messages=messages,
        message_count=len(messages),
        provenance=["bts:bug=999999#msg=1", "bts:bug=999999#msg=2",
                    "bts:bug=999999#msg=3"],
    )
    fields.update(overrides)
    return fake_bts_result(**fields)


def indented(text):
    """``text`` as the human renderer prints a body: every line at the
    four-space body indent."""
    return "\n".join(f"    {line}" for line in text.splitlines())


class BugResultPath(unittest.TestCase):
    """Fetch path over a mocked ``gleam.entries.bts.BtsClient``."""

    ARGV = ["--bug-id", "999999"]

    def _patched_client(self, result):
        patcher = patch("gleam.entries.bts.BtsClient")
        client_cls = patcher.start()
        client_cls.return_value.fetch.return_value = result
        self.addCleanup(patcher.stop)
        return client_cls

    def test_ok_result_json_shape(self):
        client_cls = self._patched_client(fake_bts_result())
        code, out, err = run_main([*self.ARGV, "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertNotIn("\n", out.strip())  # single-line JSON
        payload = json.loads(out)
        self.assertEqual(list(payload), list(GOLDEN_FIELD_ORDER))
        self.assertEqual(payload["schema_version"], 1)
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["kind"], KIND_BUG_RESULT)
        for field in BTS_DATA_FIELDS:
            self.assertIn(field, payload["data"])
        self.assertEqual(payload["data"]["bug_id"], 999999)
        self.assertEqual(payload["data"]["source"], "soap")
        self.assertEqual(payload["data"]["message_count"], 2)
        self.assertEqual(
            payload["data"]["provenance"],
            ["bts:bug=999999#msg=1", "bts:bug=999999#msg=2"],
        )
        self.assertFalse(payload["data"]["truncated"])
        self.assertFalse(payload["data"]["more_available"])
        # client wiring: policy from the closed table defaults
        client_cls.assert_called_once()
        kwargs = client_cls.call_args.kwargs
        self.assertIn("policy", kwargs)
        client_cls.return_value.fetch.assert_called_once_with(999999, "auto")

    def test_explicit_source_is_forwarded(self):
        client_cls = self._patched_client(fake_bts_result())
        code, out, _ = run_main([*self.ARGV, "--source", "mbox", "--json"])
        self.assertEqual(code, 0)
        client_cls.return_value.fetch.assert_called_once_with(999999, "mbox")

    def test_source_from_env_file_is_forwarded(self):
        client_cls = self._patched_client(fake_bts_result())
        with tempfile.TemporaryDirectory() as tmp:
            env_path = os.path.join(tmp, "bts.env")
            with open(env_path, "w", encoding="utf-8") as handle:
                handle.write("GLEAM_BTS_SOURCE=mbox\n")
            code, out, err = run_main(
                [*self.ARGV, "--env-file", env_path, "--json"]
            )
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        client_cls.return_value.fetch.assert_called_once_with(999999, "mbox")

    def test_truncation_maps_to_partial(self):
        self._patched_client(
            fake_bts_result(truncated=True, more_available=True)
        )
        code, out, _ = run_main([*self.ARGV, "--json"])
        payload = json.loads(out)
        self.assertEqual(payload["status"], "partial")
        self.assertTrue(payload["data"]["truncated"])
        self.assertTrue(payload["data"]["more_available"])
        self.assertEqual(code, exit_code_for("partial"))

    def test_adapter_failure_maps_to_failed_with_lifted_errors(self):
        result = fake_bts_result(
            status="failed",
            messages=[],
            message_count=0,
            provenance=[],
            errors=[
                DiagnosticItem(
                    code="not-found",
                    message="HTTP 404 from BTS",
                    where=BTS_WHERE,
                )
            ],
        )
        self._patched_client(result)
        code, out, _ = run_main([*self.ARGV, "--json"])
        payload = json.loads(out)
        self.assertEqual(payload["status"], "failed")
        self.assertEqual(payload["errors"][0]["code"], "not-found")
        self.assertEqual(payload["errors"][0]["where"], BTS_WHERE)
        self.assertEqual(code, exit_code_for("failed"))

    def test_empty_discussion_is_honestly_ok(self):
        self._patched_client(
            fake_bts_result(
                messages=[], message_count=0, provenance=[]
            )
        )
        code, out, _ = run_main([*self.ARGV, "--json"])
        payload = json.loads(out)
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["data"]["message_count"], 0)

    def test_function_api_run_returns_the_same_result(self):
        client_cls = self._patched_client(fake_bts_result())
        result = run(bug_id=999999)
        self.assertEqual(result.kind, KIND_BUG_RESULT)
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.data["message_count"], 2)
        client_cls.return_value.fetch.assert_called_once_with(999999, "auto")

    def test_human_render_is_nonempty_and_lists_messages(self):
        self._patched_client(fake_bts_result())
        code, out, _ = run_main(self.ARGV)
        self.assertEqual(code, 0)
        self.assertTrue(out.strip())
        self.assertIn("bts #999999 — 2 messages", out)
        self.assertIn("crash report part 1", out)
        self.assertIn("[1/2]", out)
        self.assertNotIn("bts:bug=", out)  # provenance stays in --json


class ControlRendering(unittest.TestCase):
    """``--bts-control-mode``: the human output folds messages addressed
    to control@bugs.debian.org exactly like investigate's fetch_bug;
    ``--json`` and ``Result.data`` never change with the mode."""

    ARGV = ["--bug-id", "999999"]

    def _run(self, argv, result=None):
        """main(argv) over a mocked client; returns (code, out, err)."""
        with patch("gleam.entries.bts.BtsClient") as client_cls:
            client_cls.return_value.fetch.return_value = (
                result if result is not None else control_bts_result())
            return run_main(argv)

    def test_default_folds_the_long_batch_and_inlines_the_short_one(self):
        code, out, _ = self._run(self.ARGV)
        self.assertEqual(code, 0)
        self.assertIn("bts #999999 — 3 messages", out)
        self.assertIn(indented(FOLDED_SHORT), out)
        self.assertIn(indented(FOLDED_LONG), out)
        # no command of the long batch is printed as a body line (only
        # the first/last edge values survive, inside the summary)
        for command in LONG_COMMANDS:
            self.assertNotIn(f"\n    {command}\n", out)
        # the entry has no package context: never a package line
        self.assertNotIn("\n    package ", out)

    def test_full_mode_prints_every_body_verbatim(self):
        code, out, _ = self._run([*self.ARGV, "--bts-control-mode", "full"])
        self.assertEqual(code, 0)
        self.assertIn(indented("\n".join(SHORT_COMMANDS)), out)
        self.assertIn(indented("\n".join(LONG_COMMANDS)), out)
        self.assertNotIn("[BTS control]", out)
        self.assertNotIn("commands to control@bugs.debian.org", out)

    def test_a_short_control_message_keeps_its_prose(self):
        body = "Hi,\nplease lower\nseverity 999999 normal\nthanks"
        result = control_bts_result(
            messages=[control_message(2, ["severity 999999 normal"],
                                      body=body)],
            message_count=1, provenance=["bts:bug=999999#msg=2"])
        code, out, _ = self._run(self.ARGV, result)
        self.assertEqual(code, 0)
        self.assertIn(indented("[BTS control]\n" + body), out)
        _, verbatim, _ = self._run(
            [*self.ARGV, "--bts-control-mode", "full"], result)
        self.assertIn(indented(body), verbatim)
        self.assertNotIn("[BTS control]", verbatim)

    def test_env_key_selects_full_and_the_flag_still_wins(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_path = os.path.join(tmp, "bts.env")
            with open(env_path, "w", encoding="utf-8") as handle:
                handle.write("GLEAM_BTS_CONTROL_MODE=full\n")
            code, out, err = self._run([*self.ARGV, "--env-file", env_path])
            _, beaten, _ = self._run(
                [*self.ARGV, "--env-file", env_path,
                 "--bts-control-mode", "summary"])
        self.assertEqual((code, err), (0, ""))
        self.assertNotIn("[BTS control]", out)
        self.assertIn(indented("\n".join(LONG_COMMANDS)), out)
        self.assertIn(indented(FOLDED_LONG), beaten)

    def test_invalid_mode_exits_2_without_a_result(self):
        code, out, err = self._run(
            [*self.ARGV, "--bts-control-mode", "brief", "--json"])
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("--bts-control-mode", err)

    def test_json_is_identical_in_both_modes_and_stays_verbatim(self):
        _, summary_json, _ = self._run([*self.ARGV, "--json"])
        _, full_json, _ = self._run(
            [*self.ARGV, "--json", "--bts-control-mode", "full"])
        self.assertEqual(summary_json, full_json)
        self.assertNotIn("human_bodies", summary_json)
        payload = json.loads(summary_json)
        self.assertEqual(
            [m["body_text"] for m in payload["data"]["messages"]],
            ["body of message 1", "\n".join(SHORT_COMMANDS),
             "\n".join(LONG_COMMANDS)])
        for message in payload["data"]["messages"]:
            self.assertEqual(
                [k for k in message if k.startswith("_")], [])
            for key in ("is_control", "control"):
                self.assertNotIn(key, message)

    def test_run_result_serializes_like_render_json_in_both_modes(self):
        with patch("gleam.entries.bts.BtsClient") as client_cls:
            client_cls.return_value.fetch.return_value = control_bts_result()
            folded = run(bug_id=999999)
            verbatim = run(bug_id=999999, bts_control_mode="full")
            folded_text = render_human(folded)
        for result in (folded, verbatim):
            self.assertIsInstance(result, Result)
            self.assertEqual(
                list(result.to_payload()), list(GOLDEN_FIELD_ORDER))
            self.assertEqual(result.to_json(), render_json(result))
            self.assertNotIn("human_bodies", result.to_json())
            for message in result.data["messages"]:
                self.assertEqual(
                    [k for k in message if k.startswith("_")], [])
                for key in ("is_control", "control"):
                    self.assertNotIn(key, message)
        self.assertEqual(folded.to_json(), verbatim.to_json())
        self.assertEqual(
            getattr(folded, "human_bodies"),
            ("body of message 1", FOLDED_SHORT, FOLDED_LONG))
        self.assertEqual(
            getattr(verbatim, "human_bodies"),
            ("body of message 1", "\n".join(SHORT_COMMANDS),
             "\n".join(LONG_COMMANDS)))
        self.assertIn(indented(FOLDED_LONG), folded_text)

    def test_status_downgrade_keeps_the_folded_bodies(self):
        # finalize() rebuilds an ok Result with warnings as partial;
        # the rebuild must keep carrying the folded texts
        result = control_bts_result(warnings=[
            DiagnosticItem(code="note", message="something noteworthy",
                           where="gleam.core.sources.bts")
        ])
        with patch("gleam.entries.bts.BtsClient") as client_cls:
            client_cls.return_value.fetch.return_value = result
            downgraded = run(bug_id=999999)
        self.assertEqual(downgraded.status, "partial")
        self.assertEqual(
            getattr(downgraded, "human_bodies"),
            ("body of message 1", FOLDED_SHORT, FOLDED_LONG))
        self.assertIn(indented(FOLDED_LONG), render_human(downgraded))

    def test_a_plain_result_renders_the_verbatim_bodies(self):
        plain = Result(status="ok", kind=KIND_BUG_RESULT,
                       data=control_bts_result().to_data())
        text = render_human(plain)
        self.assertIn("bts #999999 — 3 messages", text)
        self.assertIn(indented("\n".join(SHORT_COMMANDS)), text)
        self.assertIn(indented("\n".join(LONG_COMMANDS)), text)
        self.assertNotIn("[BTS control]", text)

    def test_a_short_human_bodies_tuple_never_drops_a_message(self):
        with patch("gleam.entries.bts.BtsClient") as client_cls:
            client_cls.return_value.fetch.return_value = control_bts_result()
            short = replace(run(bug_id=999999), human_bodies=("folded",))
        text = render_human(short)
        for stamp in ("[1/3]", "[2/3]", "[3/3]"):
            self.assertIn(stamp, text)
        self.assertIn("    folded\n", text)
        # every message beyond the tuple falls back to its own body
        self.assertIn(indented("\n".join(SHORT_COMMANDS)), text)
        self.assertIn(indented("\n".join(LONG_COMMANDS)), text)


class UsageErrors(unittest.TestCase):
    """Usage/config failures: exit 2, stderr message, stdout untouched."""

    def test_invalid_bug_ids_no_result_on_stdout(self):
        # Real binder path (no patch): every value violates the frozen
        # bug-id contract and dies before any client could be built.
        for bad in ("abc", "0", "007", "10000000", "-5", "9999999x"):
            with self.subTest(bug_id=bad):
                code, out, err = run_main(["--bug-id", bad, "--json"])
                self.assertEqual(code, 2)
                self.assertEqual(out, "")
                self.assertTrue(err.strip())

    def test_missing_bug_id(self):
        code, out, err = run_main(["--json"])
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertTrue(err.strip())

    def test_invalid_source_choice(self):
        code, out, err = run_main(
            ["--bug-id", "999999", "--source", "web", "--json"]
        )
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertTrue(err.strip())

    def test_unknown_flag(self):
        code, out, err = run_main(["--bug", "999999", "--json"])
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertTrue(err.strip())


class ZeroStorage(unittest.TestCase):
    """The fetch path may create nothing under the working dir."""

    def test_no_files_created_under_the_working_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            before = sorted(os.listdir(tmp))
            cwd = os.getcwd()
            os.chdir(tmp)
            try:
                with patch("gleam.entries.bts.BtsClient") as client_cls:
                    client_cls.return_value.fetch.return_value = (
                        fake_bts_result()
                    )
                    run_main(["--bug-id", "999999", "--json"])
            finally:
                os.chdir(cwd)
            self.assertEqual(sorted(os.listdir(tmp)), before)
            self.assertEqual(before, [])


if __name__ == "__main__":
    unittest.main()
