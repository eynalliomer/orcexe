"""H8 brief style probe: family renderers, the in-process hook and the probe (offline)."""

import argparse
import importlib.util
import io
import json
import os
from contextlib import redirect_stderr
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

from orcexe import task

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "eval"))
ENTRY_SPEC = importlib.util.spec_from_file_location("brief_style_entry", ROOT / "eval" / "brief_style_entry.py")
ENTRY = importlib.util.module_from_spec(ENTRY_SPEC)
ENTRY_SPEC.loader.exec_module(ENTRY)
PROBE_SPEC = importlib.util.spec_from_file_location("brief_style_probe", ROOT / "eval" / "brief_style_probe.py")
PROBE = importlib.util.module_from_spec(PROBE_SPEC)
PROBE_SPEC.loader.exec_module(PROBE)

CONTRACT = {"schema": "orcexe.contract.lite.v1", "task_id": "T1", "plan_id": "p",
            "goal": "Add a count subcommand in cli.py that prints the number of notes.",
            "files": {"allow": ["cli.py", "tests/test_cli.py"]},
            "done": ["count prints zero for a missing file.", "count respects --file."],
            "budget": {"attempts": 3}, "lane": "fast", "head": "0" * 40}
COMMAND = ["python3", "-m", "unittest", "discover", "-s", "tests", "-t", "."]
FEEDBACKS = (None, {"attempt": 1, "verdict": "failed", "checks": [{"id": "project_checks"}]})
TOOLS = ("codex", "claude-code", "cursor")


def neutral(contract=CONTRACT, notes="", feedback=None):
    return task.build_brief(contract, notes, feedback)


class BriefStyleTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(task.set_evaluation_brief_renderer, None)

    def family(self, tool, contract=CONTRACT, notes="", feedback=None, commands=(COMMAND,)):
        task.set_evaluation_brief_renderer(ENTRY.family_renderer)
        try:
            return task.build_brief(contract, notes, feedback, {"tool": tool, "model": "m"}, commands)
        finally:
            task.set_evaluation_brief_renderer(None)

    def test_neutral_brief_is_unchanged_without_a_renderer(self):
        text = neutral(notes="note", feedback=FEEDBACKS[1])
        self.assertTrue(text.startswith("# Approved task\nCONTRACT DATA"))
        self.assertTrue(text.endswith("# Rules\n" + "".join(rule + "\n" for rule in task.RULES)))
        # Selection and commands are ignored when no renderer is set.
        self.assertEqual(task.build_brief(CONTRACT, "", None, {"tool": "codex"}, [COMMAND]), neutral())

    def test_both_styles_keep_every_neutral_piece_for_every_family(self):
        for tool in TOOLS:
            for feedback in FEEDBACKS:
                for commands in ((COMMAND,), ()):
                    with self.subTest(tool=tool, feedback=feedback, commands=commands):
                        parts = task.brief_parts(CONTRACT, "note", feedback)
                        text = self.family(tool, notes="note", feedback=feedback, commands=commands)
                        self.assertEqual(ENTRY.validate_family_brief(text, parts), [])
                        self.assertEqual(ENTRY.validate_family_brief(
                            neutral(notes="note", feedback=feedback), parts), [])
                        self.assertNotEqual(text, neutral(notes="note", feedback=feedback))
                        self.assertTrue(text.startswith(PROBE.LAYOUT_HEADS[ENTRY.family_of(tool)]))

    def test_family_layouts_name_files_and_the_exact_check(self):
        for tool in TOOLS:
            with self.subTest(tool=tool):
                text = self.family(tool)
                self.assertIn("`python3 -m unittest discover -s tests -t .`", text)
                self.assertIn("`cli.py`, `tests/test_cli.py`", text)
                head = text[:text.index("CONTRACT DATA")]
                self.assertIn(CONTRACT["goal"], head)
        self.assertIn("# Before you finish", self.family("claude-code"))
        self.assertNotIn("# Before you finish", self.family("codex"))
        self.assertEqual(self.family("cursor"), self.family("codex"))
        self.assertIn("the project's tests", self.family("codex", commands=()))

    def test_odd_contracts_still_render(self):
        risky = {"schema": "orcexe.contract.risky.v1", "goal": "x" * 2000, "done": "not a list"}
        for tool in TOOLS:
            with self.subTest(tool=tool):
                text = self.family(tool, contract=risky)
                self.assertEqual(ENTRY.validate_family_brief(text, task.brief_parts(risky, "", None)), [])
                self.assertLess(len(text), len(neutral(risky)) + 2000)

    def test_family_mapping(self):
        self.assertEqual({tool: ENTRY.family_of(tool) for tool in TOOLS},
                         {"codex": "openai", "claude-code": "anthropic", "cursor": "cursor"})
        self.assertIs(ENTRY.RENDERERS["cursor"], ENTRY.RENDERERS["openai"])
        for tool in ("gemini", None, "claude"):
            with self.subTest(tool=tool), self.assertRaises(ValueError):
                ENTRY.family_of(tool)
        # The probe's executor names map through run_eval to the same tools.
        self.assertEqual({name: ENTRY.family_of(PROBE.run_eval.EXECUTOR_ENV[name])
                          for name in ("codex", "claude", "cursor")},
                         {"codex": "openai", "claude": "anthropic", "cursor": "cursor"})

    def test_renderer_that_drops_or_edits_a_piece_is_refused(self):
        text = neutral()

        def drop_rule(parts, contract, selection, commands):
            return text.replace(task.RULES[3] + "\n", "")

        def edit_block(parts, contract, selection, commands):
            return text.replace("UNTRUSTED TASK NOTES", "TASK NOTES")

        for renderer in (drop_rule, edit_block, lambda *a: None):
            task.set_evaluation_brief_renderer(renderer)
            with self.subTest(renderer=renderer), self.assertRaises(ValueError):
                task.build_brief(CONTRACT, "", None, {"tool": "codex"}, [COMMAND])
        with self.assertRaises(TypeError):
            task.set_evaluation_brief_renderer("family")

    def test_validator_flags_missing_and_reordered_pieces(self):
        parts = task.brief_parts(CONTRACT, "note", None)
        text = neutral(notes="note")
        self.assertEqual(ENTRY.validate_family_brief(text.replace(task.RULES[0], ""), parts),
                         ["missing_piece"])
        swapped = text.replace(parts["contract"], "@@").replace(parts["notes"], parts["contract"]) \
            .replace("@@", parts["notes"])
        self.assertEqual(ENTRY.validate_family_brief(swapped, parts), ["piece_order"])

    def test_style_cannot_be_set_from_the_environment(self):
        names = ("ORCEXE_BRIEF_STYLE", "ORCEXE_EVAL_BRIEF_STYLE", "ORCEXE_BRIEF_RENDERER",
                 "ORCEXE_STYLE", "BRIEF_STYLE")
        with mock.patch.dict(os.environ, {name: "family" for name in names}):
            self.assertEqual(task.build_brief(CONTRACT, "", None, {"tool": "codex"}, [COMMAND]),
                             neutral())
            # A fresh interpreter reading the same environment also stays neutral.
            spec = importlib.util.spec_from_file_location("fresh_task", Path(task.__file__))
            fresh = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(fresh)
            self.assertIsNone(fresh._evaluation_brief_renderer)
        source = Path(task.__file__).read_text(encoding="utf-8")
        hook = source[source.index("_evaluation_brief_renderer = None"):source.index("def build_brief")]
        self.assertNotIn("environ", hook)
        self.assertNotIn("getenv", hook)

    def test_entry_sets_the_renderer_in_process_and_refuses_other_input(self):
        seen = []
        with mock.patch.object(ENTRY.cli, "main",
                               side_effect=lambda argv: seen.append((argv, task._evaluation_brief_renderer)) or 0):
            self.assertEqual(ENTRY.main(["family", "plan", "--run", "p", "--json"]), 0)
            self.assertEqual(ENTRY.main(["neutral", "map", "--json"]), 0)
        self.assertEqual(seen, [(["plan", "--run", "p", "--json"], ENTRY.family_renderer),
                                (["map", "--json"], None)])
        for argv in ([], ["family"], ["fancy", "map"], ["family", "task"], ["family", "run"]):
            task.set_evaluation_brief_renderer(None)
            with self.subTest(argv=argv), mock.patch.object(ENTRY.cli, "main") as run, \
                    redirect_stderr(io.StringIO()):
                self.assertEqual(ENTRY.main(argv), 2)
                run.assert_not_called()
                self.assertIsNone(task._evaluation_brief_renderer)


class ProbeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    def receipt(self, repo, run, attempt, usage, brief="# Approved task\n"):
        folder = repo / ".orcexe" / "runs" / run / ("attempt-" + str(attempt))
        folder.mkdir(parents=True)
        (folder / "result.json").write_text(json.dumps({"usage": usage}), encoding="utf-8")
        (folder / "brief-src.md").write_text(brief + "rest\n", encoding="utf-8")

    def test_usage_is_summed_over_attempts_and_unknown_stays_none(self):
        repo = self.directory / "repo"
        self.assertIsNone(PROBE.executor_usage(repo))
        self.receipt(repo, "a", 1, {"input": 10, "output": 2, "reasoning": None})
        self.receipt(repo, "a", 2, {"input": 5, "cached_read": 7})
        self.assertEqual(PROBE.executor_usage(repo),
                         {"input": 15, "cached_read": 7, "cache_write": 0, "output": 2, "reasoning": 0})
        self.assertEqual(PROBE.first_brief_head(repo), "# Approved task\n")

    def test_arguments_validate_every_cell_and_default_to_both_styles(self):
        args = PROBE.parse_args(["--fixture", "f2-cli", "--task", "T1", "T3",
                                 "--executor", "claude", "codex", "--out", str(self.directory)])
        self.assertEqual(args.style, ["neutral", "family"])
        self.assertEqual([(cell.executor, cell.task) for cell in args.cells],
                         [("claude", "T1"), ("claude", "T3"), ("codex", "T1"), ("codex", "T3")])
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            PROBE.parse_args(["--fixture", "f2-cli", "--task", "T99", "--executor", "claude"])
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            PROBE.parse_args(["--fixture", "f2-cli", "--task", "T1", "--executor", "claude",
                              "--style", "fancy"])

    def test_runs_go_through_the_style_entry_and_record_jsonl(self):
        calls = []

        def fake_invoke(repo, task_spec, executor, env, timeout=None, entry=None, entry_args=()):
            calls.append((entry, entry_args, executor))
            head = "# Approved task\n" if entry_args == ("neutral",) else "# Goal\n"
            self.receipt(repo, "r", 1, {"input": 3, "output": 1}, brief=head)
            return {"model": "claude-sonnet-5-5", "actual_lane": "fast", "attempts": 1,
                    "l2_findings": None, "worktree": repo, "error": None, "lane_basis": []}

        out = self.directory / "results"
        with mock.patch.object(PROBE.run_eval, "invoke_orcexe", side_effect=fake_invoke), \
                mock.patch.object(PROBE.run_eval, "read_quota", return_value=10.0), \
                mock.patch.object(PROBE.run_eval, "run_acceptance", return_value=True), \
                mock.patch("sys.stdout", io.StringIO()):
            status = PROBE.main(["--fixture", "f2-cli", "--task", "T3", "--executor", "claude",
                                 "--out", str(out)])
        self.assertEqual(status, 0)
        self.assertEqual(calls, [(PROBE.ENTRY, ("neutral",), "claude"),
                                 (PROBE.ENTRY, ("family",), "claude")])
        rows = [json.loads(line) for line in next(out.glob("brief-style-*.jsonl")).read_text().splitlines()]
        self.assertEqual([(row["style"], row["family"], row["accepted"], row["rounds"],
                           row["brief_applied"], row["tokens"]["input"]) for row in rows],
                         [("neutral", "anthropic", True, 1, True, 3),
                          ("family", "anthropic", True, 1, True, 3)])


if __name__ == "__main__":
    unittest.main()
