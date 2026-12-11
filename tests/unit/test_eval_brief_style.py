"""H8 brief style probe: family renderers, the in-process hook and the probe (offline)."""

from datetime import datetime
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
HEADS = {"openai": "# Task\n", "cursor": "# Task\n", "anthropic": "# Goal\n"}


def neutral(contract=CONTRACT, notes="", feedback=None):
    return task.build_brief(contract, notes, feedback)


class BriefStyleTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(task.set_evaluation_brief_renderer, None)

    def family(self, tool, contract=CONTRACT, notes="", feedback=None, commands=(COMMAND,),
               renderer=None):
        task.set_evaluation_brief_renderer(renderer or ENTRY.family_renderer)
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
                        self.assertTrue(text.startswith(HEADS[ENTRY.family_of(tool)]))
                        self.assertEqual(ENTRY.classify_brief(text), "family")
                        cmd = self.family(tool, notes="note", feedback=feedback, commands=commands,
                                          renderer=ENTRY.neutral_cmd_renderer)
                        self.assertEqual(ENTRY.validate_family_brief(cmd, parts), [])
                        self.assertEqual(ENTRY.classify_brief(cmd), "neutral_cmd")
                        self.assertEqual(ENTRY.classify_brief(neutral(notes="note", feedback=feedback)),
                                         "neutral")

    def test_neutral_cmd_adds_only_the_family_check_sentence_in_its_place(self):
        base = neutral()
        claude = self.family("claude-code", renderer=ENTRY.neutral_cmd_renderer)
        sentence = claude[len(base):]
        self.assertTrue(claude.startswith(base))
        self.assertTrue(self.family("claude-code").endswith(sentence))
        self.assertIn("`python3 -m unittest discover -s tests -t .`", sentence)
        codex = self.family("codex", renderer=ENTRY.neutral_cmd_renderer)
        self.assertTrue(codex.endswith(base))
        header = codex[:-len(base)]
        family = self.family("codex")
        for piece in ("Run `python3 -m unittest discover -s tests -t .`. Fix until it passes.",
                      "Report the command and its result. End with the ORCEXE_EXIT line."):
            self.assertIn(piece, header)
            self.assertLess(family.index(piece), family.index("CONTRACT DATA"))
        # Nothing else from the family layout: no goal, files or done list.
        for text in (sentence, header):
            self.assertNotIn(CONTRACT["goal"], text)
            self.assertNotIn("cli.py", text)
        self.assertEqual(self.family("cursor", renderer=ENTRY.neutral_cmd_renderer), codex)
        self.assertIn("the project's tests",
                      self.family("claude-code", commands=(), renderer=ENTRY.neutral_cmd_renderer))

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
            self.assertEqual(ENTRY.main(["neutral_cmd", "answer", "--json"]), 0)
        self.assertEqual(seen, [(["plan", "--run", "p", "--json"], ENTRY.family_renderer),
                                (["map", "--json"], None),
                                (["answer", "--json"], ENTRY.neutral_cmd_renderer)])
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

    def receipt(self, repo, run, attempt, usage, brief="# Approved task\n", gate=None, final=None):
        folder = repo / ".orcexe" / "runs" / run / ("attempt-" + str(attempt))
        folder.mkdir(parents=True)
        (folder / "result.json").write_text(json.dumps({"usage": usage}), encoding="utf-8")
        (folder / "brief-src.md").write_text(brief + "rest\n", encoding="utf-8")
        if gate is not None:
            (folder / "gate.json").write_text(json.dumps(gate), encoding="utf-8")
        if final is not None:
            (folder / "final.md").write_text(final, encoding="utf-8")

    def test_usage_is_summed_over_attempts_and_unknown_stays_none(self):
        repo = self.directory / "repo"
        self.assertIsNone(PROBE.executor_usage(repo))
        self.assertIsNone(PROBE.first_brief_style(repo))
        self.receipt(repo, "a", 1, {"input": 10, "output": 2, "reasoning": None})
        self.receipt(repo, "a", 2, {"input": 5, "cached_read": 7})
        self.assertEqual(PROBE.executor_usage(repo),
                         {"input": 15, "cached_read": 7, "cache_write": 0, "output": 2, "reasoning": 0})
        self.assertEqual(PROBE.first_brief_style(repo), "neutral")

    def test_diagnosis_keeps_reasons_failed_checks_and_a_redacted_final_text_tail(self):
        repo = self.directory / "repo"
        secret = "ghp_" + "a1B2" * 9
        self.receipt(repo, "task-abc123", 1, {}, gate={"checks": [
            {"id": "diff", "status": "pass", "detail": None},
            {"id": "project_checks", "status": "fail", "detail": "unittest exit 1 " + "x" * 900}]},
            final="start " + "y" * 3000 + " token " + secret + "\nORCEXE_EXIT: DONE")
        self.receipt(repo, "task-abc123", 2, {}, gate={"checks": []}, final="second\nORCEXE_EXIT: BLOCKED")
        ledger = [{"event": "gate.failed", "task": "T1", "data": {"attempt": 1, "reason": "project_checks"}},
                  {"event": "attempt.ended", "task": "T1", "data": {}},
                  {"event": "task.state", "task": "T1", "data": {"to": "rejected", "reason": "exhausted"}}]
        (repo / ".orcexe" / "ledger.jsonl").write_text(
            "\n".join(json.dumps(item) for item in ledger) + "\nnot json\n", encoding="utf-8")
        found = PROBE.diagnosis(repo)
        self.assertEqual(found["task_states"], ["T1:rejected:exhausted"])
        self.assertEqual(found["gate_events"], ["T1#1:failed:project_checks"])
        self.assertEqual(len(found["failed_checks"]), 1)
        self.assertTrue(found["failed_checks"][0].startswith("abc123#1:project_checks:fail:unittest exit 1"))
        self.assertLessEqual(len(found["failed_checks"][0]), PROBE.DETAIL_CAP)
        self.assertEqual(found["final_text"], "second ORCEXE_EXIT: BLOCKED")
        (repo / ".orcexe" / "runs" / "task-abc123" / "attempt-2" / "final.md").unlink()
        final = PROBE.diagnosis(repo)["final_text"]
        self.assertTrue(final.endswith("ORCEXE_EXIT: DONE"))
        self.assertTrue(final.startswith("start yyy"))
        self.assertLessEqual(len(final), PROBE.FINAL_TEXT_CAP)
        self.assertNotIn(secret, final)
        self.assertEqual(PROBE.diagnosis(self.directory / "missing"),
                         {"task_states": [], "gate_events": [], "failed_checks": [], "final_text": None})

    def test_arguments_validate_every_cell_and_default_to_all_styles(self):
        args = PROBE.parse_args(["--fixture", "f2-cli", "--task", "T1", "T3",
                                 "--executor", "claude", "codex", "--out", str(self.directory)])
        self.assertEqual(args.style, ["neutral", "neutral_cmd", "family"])
        self.assertEqual((args.parallel, args.deadline), (1, None))
        self.assertEqual([(cell.executor, cell.task) for cell in args.cells],
                         [("claude", "T1"), ("claude", "T3"), ("codex", "T1"), ("codex", "T3")])
        for bad in (["--task", "T99"], ["--style", "fancy"], ["--parallel", "4"],
                    ["--parallel", "0"], ["--stop-at", "25:00"]):
            argv = ["--fixture", "f2-cli", "--task", "T1", "--executor", "claude"]
            with self.subTest(bad=bad), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                PROBE.parse_args([*argv, *bad] if bad[0] != "--task" else
                                 ["--fixture", "f2-cli", *bad, "--executor", "claude"])
        late = PROBE.parse_args(["--fixture", "f2-cli", "--task", "T1", "--executor", "claude",
                                 "--stop-at", "00:00"]).deadline
        self.assertGreater(late, datetime.now())

    def run_probe(self, argv, invoke, now=datetime.now):
        out = self.directory / "results"
        with mock.patch.object(PROBE.run_eval, "invoke_orcexe", side_effect=invoke), \
                mock.patch.object(PROBE.run_eval, "read_quota", return_value=10.0), \
                mock.patch.object(PROBE.run_eval, "run_acceptance",
                                  side_effect=lambda *a, report=None: report.update(output="OK") or True), \
                mock.patch("sys.stdout", io.StringIO()):
            status = PROBE.main(["--fixture", "f2-cli", "--executor", "claude", "--out", str(out), *argv],
                                now=now)
        files = list(out.glob("brief-style-*.jsonl"))
        rows = [json.loads(line) for line in files[0].read_text().splitlines()] if files else []
        return status, rows

    def test_runs_go_through_the_style_entry_and_record_jsonl(self):
        calls = []
        heads = {"neutral": "# Approved task\n", "family": "# Goal\n", "neutral_cmd": "# Check\n"}

        def fake_invoke(repo, task_spec, executor, env, timeout=None, entry=None, entry_args=()):
            calls.append((entry, entry_args, executor))
            self.receipt(repo, "r", 1, {"input": 3, "output": 1}, brief=heads[entry_args[0]],
                         final="done\nORCEXE_EXIT: DONE")
            return {"model": "claude-sonnet-5-5", "actual_lane": "fast", "attempts": 1,
                    "l2_findings": None, "worktree": repo, "error": None, "lane_basis": []}

        status, rows = self.run_probe(["--task", "T3"], fake_invoke)
        self.assertEqual(status, 0)
        self.assertEqual(calls, [(PROBE.ENTRY, (style,), "claude")
                                 for style in ("neutral", "neutral_cmd", "family")])
        self.assertEqual([(row["style"], row["family"], row["accepted"], row["rounds"], row["brief_applied"],
                           row["tokens"]["input"], row["landed"], row["final_text"], row["acceptance_output"])
                          for row in rows],
                         [(style, "anthropic", True, 1, True, 3, True, "done ORCEXE_EXIT: DONE", "OK")
                          for style in ("neutral", "neutral_cmd", "family")])

    def test_parallel_runs_use_separate_directories_and_the_deadline_stops_new_runs(self):
        repos, lock = [], __import__("threading").Lock()

        def fake_invoke(repo, task_spec, executor, env, timeout=None, entry=None, entry_args=()):
            with lock:
                repos.append(repo)
            return {"model": None, "actual_lane": "fast", "attempts": 1, "l2_findings": None,
                    "worktree": repo, "error": None, "lane_basis": []}

        status, rows = self.run_probe(["--task", "T3", "T5", "--repeat", "2", "--parallel", "3"], fake_invoke)
        self.assertEqual((status, len(rows)), (0, 12))
        self.assertEqual(len({repo.parent for repo in repos}), 12)
        self.assertEqual(sorted((row["task"], row["style"], row["repeat"]) for row in rows),
                         sorted((task_id, style, repeat) for task_id in ("T3", "T5") for repeat in (0, 1)
                                for style in ("neutral", "neutral_cmd", "family")))
        clock = iter([datetime(2026, 12, 11, 23, 0)] * 3 + [datetime(2026, 12, 12, 1, 0)] * 10)
        repos.clear()
        status, rows = self.run_probe(["--task", "T3", "--stop-at", "00:40"], fake_invoke,
                                      now=lambda: next(clock))
        self.assertEqual((len(repos), [row["style"] for row in rows[12:]]), (2, ["neutral", "neutral_cmd"]))


if __name__ == "__main__":
    unittest.main()
