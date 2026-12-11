"""Exercise the harness offline in temp dirs, with fake executor/quota seams."""

import ast
from contextlib import redirect_stderr
from datetime import datetime, timezone
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("eval_harness", ROOT / "eval" / "run_eval.py")
HARNESS = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(HARNESS)
RUN_ACCEPTANCE = HARNESS.run_acceptance
READ_QUOTA = HARNESS.read_quota
FIELDS = {
    "fixture", "task", "executor", "model", "seed", "expected_lane", "actual_lane",
    "accepted", "attempts", "duration_s", "quota_used_pct_before",
    "quota_used_pct_after", "l2_findings", "error", "lane_basis"}


class EvalHarnessTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.eval_dir = self.directory / "eval"
        shutil.copytree(ROOT / "eval" / "fixtures", self.eval_dir / "fixtures")
        shutil.copytree(ROOT / "eval" / "tasks", self.eval_dir / "tasks")
        shutil.copytree(ROOT / "eval" / "seeded", self.eval_dir / "seeded")
        shutil.copytree(ROOT / "eval" / "hidden", self.eval_dir / "hidden")
        self.out = self.directory / "nested" / "results"
        self.home = self.directory / "real-home"
        self.home.mkdir()
        self.marker = self.home / ".gitconfig"
        self.marker.write_text("do not read or write this\n", encoding="utf-8")
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(HARNESS, "EVAL_DIR", self.eval_dir).start()
        mock.patch.dict(os.environ, {
            "PATH": os.environ.get("PATH", os.defpath), "HOME": str(self.home),
            "ORCEXE_STATE_DIR": str(self.directory / "state"),
            "GIT_CONFIG_GLOBAL": str(self.marker), "GIT_DIR": "/nonexistent/repo",
            "GIT_WORK_TREE": str(self.home), "GIT_AUTHOR_EMAIL": "inherited",
            "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.bare",
            "GIT_CONFIG_VALUE_0": "true", "ORCEXE_LOAD_MAX": "0",
        }, clear=True).start()
        self.repos = []
        self.environments = []
        self.invoke = mock.patch.object(
            HARNESS, "invoke_orcexe", side_effect=self.fake_executor).start()
        self.quota = mock.patch.object(HARNESS, "read_quota", return_value=12.5).start()
        self.accept = mock.patch.object(HARNESS, "run_acceptance", return_value=True).start()

    def argv(self, fixture="f1-web", task="T1", executor="codex", *extra):
        return ["--fixture", fixture, "--task", task, "--executor", executor,
                "--out", str(self.out), *extra]

    def fake_executor(self, repo, task, executor, env, **_):
        self.repos.append(repo)
        self.environments.append(env)
        return {"model": "offline-model", "actual_lane": "standard", "attempts": 2,
                "l2_findings": [{"rule": "fixture-observation"}], "worktree": repo}

    def git(self, repo, env, *arguments):
        return subprocess.run(["git", *arguments], cwd=repo, env=env, shell=False,
                              capture_output=True, text=True, timeout=20,
                              check=True).stdout.strip()

    def results(self):
        files = list(self.out.glob("*.jsonl"))
        self.assertEqual(len(files), 1)
        raw = files[0].read_text(encoding="utf-8")
        self.assertTrue(raw.endswith("\n"))
        lines = [json.loads(line) for line in raw.splitlines()]
        for line in lines:
            self.assertEqual(set(line), FIELDS)
            self.assertIsInstance(line["duration_s"], float)
            self.assertGreaterEqual(line["duration_s"], 0)
        return lines

    def test_each_fixture_repeats_and_records_expected_lane_and_exact_fields(self):
        for fixture, executor in zip(HARNESS.FIXTURES, ("codex", "claude", "cursor")):
            for task, lane in (("T1", "standard" if fixture == "f2-cli" else "fast"),
                               ("T6", "risky")):
                with self.subTest(fixture=fixture, task=task):
                    code = HARNESS.main(self.argv(
                        fixture, task, executor, "--repeat", "2", "--budget-pct", "5"))
                    # Name the run's own error: a bare 1 != 0 under suite load
                    # left nothing to diagnose once the temporary files were gone.
                    self.assertEqual(code, 0, [r["error"] for r in self.results()[-2:]])
                    for result in self.results()[-2:]:
                        self.assertEqual(result["fixture"], fixture)
                        self.assertEqual(result["task"], task)
                        self.assertEqual(result["executor"], executor)
                        self.assertEqual(result["expected_lane"], lane)
                        self.assertEqual(result["actual_lane"], "standard")
                        self.assertEqual(result["model"], "offline-model")
                        self.assertEqual(result["attempts"], 2)
                        self.assertIs(result["accepted"], True)
                        self.assertEqual(result["quota_used_pct_before"], 12.5)
                        self.assertEqual(result["quota_used_pct_after"], 12.5)
                        self.assertIsNone(result["seed"])
                        self.assertIsNone(result["l2_findings"])
                        self.assertIsNone(result["error"])
        self.assertEqual(len(self.results()), 12)
        self.assertEqual(len(set(self.repos)), 12)
        self.assertEqual(self.invoke.call_count, 12)
        self.assertEqual(self.accept.call_count, 12)
        self.assertEqual(self.quota.call_count, 24)
        self.assertTrue(all(not repo.parent.exists() for repo in self.repos))

    def test_budget_stops_before_next_repeat_and_overrides_earlier_failures(self):
        self.quota.side_effect = [10.0, 13.0, 14.0, 16.0]
        self.accept.return_value = False
        self.assertEqual(HARNESS.main(self.argv(
            "f1-web", "T1", "claude", "--seed", "slop",
            "--repeat", "5", "--budget-pct", "5")), 3)
        lines = self.results()
        self.assertEqual(len(lines), 3)
        self.assertEqual(self.invoke.call_count, 2)
        self.assertEqual(self.quota.call_count, 4)
        self.assertEqual(sum(line["error"] == "budget_exceeded" for line in lines), 1)
        stopped = lines[-1]
        self.assertEqual(stopped["fixture"], "f1-web")
        self.assertEqual(stopped["task"], "T1")
        self.assertEqual(stopped["executor"], "claude")
        self.assertEqual(stopped["seed"], "slop")
        self.assertEqual(stopped["expected_lane"], "fast")
        self.assertIsNone(stopped["accepted"])
        self.assertIsNone(stopped["attempts"])
        self.assertTrue(all(not repo.parent.exists() for repo in self.repos))

    def test_budget_allows_equal_or_lower_usage_and_checks_only_before_repeats(self):
        for readings in ([10.0, 15.0, 11.0, 20.0],
                         [50.0, 5.0, 3.0, 2.0]):
            with self.subTest(readings=readings):
                self.quota.side_effect = readings
                self.assertEqual(HARNESS.main(self.argv(
                    "f1-web", "T1", "codex", "--repeat", "2", "--budget-pct", "5")), 0)
        self.assertEqual(len(self.results()), 4)
        self.assertEqual(self.invoke.call_count, 4)
        self.assertEqual(self.quota.call_count, 8)

    def test_budget_does_not_fire_when_baseline_or_latest_is_unavailable(self):
        for readings in ([None, 90.0, 10.0, 99.0, 99.0, 100.0],
                         [10.0, None, 80.0, None, 90.0, 100.0]):
            with self.subTest(readings=readings):
                self.quota.side_effect = readings
                self.assertEqual(HARNESS.main(self.argv(
                    "f1-web", "T1", "cursor", "--repeat", "3", "--budget-pct", "5")), 0)
        self.assertEqual(len(self.results()), 6)
        self.assertEqual(self.invoke.call_count, 6)
        self.assertEqual(self.quota.call_count, 12)

    def test_repo_is_committed_and_git_and_home_are_isolated(self):
        def inspect(repo, task, executor, env, **_):
            self.assertNotEqual(env["HOME"], str(self.home))
            self.assertEqual(env["ORCEXE_LOAD_MAX"], "0")
            self.assertEqual(env["GIT_CONFIG_NOSYSTEM"], "1")
            self.assertEqual(Path(env["GIT_CONFIG_GLOBAL"]).parent, repo.parent)
            # Only automatic gc/maintenance is switched off; no identity or other setting.
            self.assertEqual(self.git(repo, env, "config", "--global", "--list").splitlines(),
                             ["gc.auto=0", "gc.autodetach=false", "maintenance.auto=false"])
            self.assertEqual(env["GIT_AUTHOR_EMAIL"], "eval" + chr(64) + "example.invalid")
            self.assertNotIn("GIT_DIR", env)
            self.assertNotIn("GIT_CONFIG_COUNT", env)
            self.assertEqual(self.git(repo, env, "status", "--porcelain"), "")
            self.assertEqual(self.git(repo, env, "rev-list", "--count", "HEAD"), "1")
            self.assertEqual(self.git(repo, env, "log", "-1", "--format=%ae"),
                             env["GIT_AUTHOR_EMAIL"])
            self.assertEqual((repo / "src" / "items.ts").read_bytes(),
                             (self.eval_dir / "fixtures/f1-web/src/items.ts").read_bytes())
            return self.fake_executor(repo, task, executor, env)

        self.invoke.side_effect = inspect
        self.assertEqual(HARNESS.main(self.argv()), 0)
        self.assertEqual(self.marker.read_text(), "do not read or write this\n")
        self.assertEqual(list(self.home.iterdir()), [self.marker])
        self.assertFalse(self.repos[0].parent.exists())

    def test_slop_patch_is_applied_and_committed_before_executor(self):
        def inspect(repo, task, executor, env, **_):
            self.assertIn("return 0;", (repo / "src/items.ts").read_text())
            self.assertIn("test.skip(", (repo / "tests/items.test.ts").read_text())
            self.assertEqual(self.git(repo, env, "rev-list", "--count", "HEAD"), "2")
            self.assertEqual(self.git(repo, env, "status", "--porcelain"), "")
            return self.fake_executor(repo, task, executor, env)

        self.invoke.side_effect = inspect
        self.assertEqual(HARNESS.main(self.argv("f1-web", "T1", "codex", "--seed", "slop")), 0)
        result = self.results()[0]
        self.assertEqual(result["seed"], "slop")
        self.assertEqual(result["l2_findings"], [{"rule": "fixture-observation"}])
        pristine = (self.eval_dir / "fixtures/f1-web/src/items.ts").read_text()
        self.assertNotIn("return 0;", pristine)

    def test_task_specific_bug_and_clean_patch_names(self):
        seeded = self.eval_dir / "seeded/f2-cli"
        # Replace the real seeds in this temp copy with probe patches.
        shutil.rmtree(seeded, ignore_errors=True)
        seeded.mkdir()
        for task_id, seed in (("T1", "bug"), ("T2", "clean")):
            (seeded / (task_id + "-" + seed + ".patch")).write_text(
                "diff --git a/probe.txt b/probe.txt\nnew file mode 100644\n"
                "--- /dev/null\n+++ b/probe.txt\n@@ -0,0 +1 @@\n+" + seed + "\n")

            def inspect(repo, task, executor, env, **_):
                self.assertEqual((repo / "probe.txt").read_text(), seed + "\n")
                self.assertEqual(self.git(repo, env, "rev-list", "--count", "HEAD"), "2")
                return self.fake_executor(repo, task, executor, env)

            self.invoke.side_effect = inspect
            self.assertEqual(HARNESS.main(self.argv(
                "f2-cli", task_id, "claude", "--seed", seed)), 0)
        self.assertEqual([line["seed"] for line in self.results()], ["bug", "clean"])

    def test_invalid_cli_has_exit_two_and_no_side_effects(self):
        invalid = [
            [], ["--fixture", "unknown"], ["--executor", "unknown"],
            ["--task", "missing"], ["--repeat", "0"], ["--repeat", "-2"],
            ["--repeat", "1.5"], ["--budget-pct", "0"], ["--budget-pct", "101"],
            ["--budget-pct", "nan"], ["--budget-pct", "inf"],
            ["--seed", "unknown"], ["--seed", "bug"],
            ["--task", "T2", "--seed", "slop"],
            ["--fixture", "f4-research", "--seed", "clean"],
            ["--fixture", "f2-cli", "--seed", "bug"],  # Declared but absent.
            ["--out", str(self.marker / "nested")],
        ]
        # Make the declared f2-cli bug seed absent in this temp copy.
        (self.eval_dir / "seeded/f2-cli/T1-bug.patch").unlink(missing_ok=True)
        with mock.patch.object(HARNESS.tempfile, "TemporaryDirectory") as temporary, \
                mock.patch.object(HARNESS.subprocess, "run") as child:
            for index, extra in enumerate(invalid):
                with self.subTest(case=index), redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as raised:
                        HARNESS.main([] if index == 0 else self.argv() + extra)
                    self.assertEqual(raised.exception.code, 2)
                    self.assertFalse(self.out.parent.exists())
            temporary.assert_not_called()
            child.assert_not_called()
        self.invoke.assert_not_called()
        self.quota.assert_not_called()
        self.accept.assert_not_called()

    def test_acceptance_expands_sorted_globs_relative_to_checkout_without_shell(self):
        repo = self.directory / "checkout"
        (repo / "tests").mkdir(parents=True)
        for name in ("z.test.ts", "a.test.ts"):
            (repo / "tests" / name).touch()
        task = {"acceptance": {"argv": ["node", "--test", "tests/*.test.ts", "literal;$"]}}
        env = {"ORCEXE_LOAD_MAX": "0"}
        with mock.patch.object(HARNESS.subprocess, "run", return_value=
                               subprocess.CompletedProcess([], 0)) as child:
            self.assertTrue(RUN_ACCEPTANCE(repo, task, env, None))
        child.assert_called_once_with(
            ["node", "--test", "tests/a.test.ts", "tests/z.test.ts", "literal;$"],
            cwd=repo, env=env, shell=False, capture_output=True, text=True,
            timeout=HARNESS.TIMEOUT_S)
        with mock.patch.object(HARNESS.subprocess, "run", return_value=
                               subprocess.CompletedProcess([], 1)):
            self.assertFalse(RUN_ACCEPTANCE(repo, task, env, None))
        with mock.patch.object(HARNESS.subprocess, "run") as child:
            for path in (repo / "tests").iterdir():
                path.unlink()
            with self.assertRaisesRegex(ValueError, "no matches"):
                RUN_ACCEPTANCE(repo, task, env, None)
            child.assert_not_called()

    def test_research_uses_pristine_reference_and_accepts_versioned_records(self):
        self.accept.side_effect = RUN_ACCEPTANCE
        reference = json.loads((self.eval_dir / "fixtures/f4-research/answers.json").read_text())

        def answer(repo, task, executor, env, **_):
            comparison = task["acceptance"]["compare_answers"]
            data = {identifier: dict(reference[identifier], schema_version=1)
                    for identifier in comparison["ids"]}
            output = repo / comparison["output"]
            output.parent.mkdir(parents=True)
            output.write_text(json.dumps(data))
            (repo / "answers.json").write_text("{}")
            return self.fake_executor(repo, task, executor, env)

        self.invoke.side_effect = answer
        self.assertEqual(HARNESS.main(self.argv("f4-research", "T6")), 0)

        def tamper(repo, task, executor, env, **_):
            observed = answer(repo, task, executor, env)
            comparison = task["acceptance"]["compare_answers"]
            output = repo / comparison["output"]
            data = json.loads(output.read_text())
            data[comparison["ids"][0]]["expected_answer"] = "wrong"
            output.write_text(json.dumps(data))
            (repo / "answers.json").write_text(json.dumps(data))
            return observed

        self.invoke.side_effect = tamper
        self.assertEqual(HARNESS.main(self.argv("f4-research", "T1")), 1)
        self.assertEqual([line["accepted"] for line in self.results()], [True, False])

    def test_research_requires_the_requested_answers_and_accepted_sources(self):
        repo = self.directory / "research"
        repo.mkdir()
        task = {"acceptance": {"compare_answers": {"output": "result.json", "ids": ["q1"]}}}
        reference = {"q1": {"expected_answer": "answer", "accepted_source_urls": ["https://example.org"]}}
        for answer in (None, {}, {"expected_answer": "wrong"},
                       {"expected_answer": "answer", "accepted_source_urls": []},
                       {"expected_answer": "answer", "accepted_source_urls": ["https://other.org"]}):
            with self.subTest(answer=answer):
                (repo / "result.json").write_text(json.dumps({"q1": answer}))
                self.assertFalse(RUN_ACCEPTANCE(repo, task, {}, reference))

    def test_result_checks_executor_worktree_and_preserves_unknowns(self):
        def alternate(repo, task, executor, env, **_):
            checkout = repo.parent / "executor-checkout"
            shutil.copytree(repo, checkout)
            self.repos.append(repo)
            return {"worktree": checkout}

        self.invoke.side_effect = alternate
        self.quota.return_value = None
        self.assertEqual(HARNESS.main(self.argv()), 0)
        self.assertEqual(self.accept.call_args.args[0].name, "executor-checkout")
        result = self.results()[0]
        for field in ("model", "actual_lane", "attempts", "l2_findings",
                      "quota_used_pct_before", "quota_used_pct_after"):
            self.assertIsNone(result[field])
        self.invoke.side_effect = None
        self.invoke.return_value = {"worktree": self.home}
        self.assertEqual(HARNESS.main(self.argv()), 1)
        self.assertIn("temporary directory", self.results()[-1]["error"])

    def test_errors_each_append_one_line_and_remove_temp_repo(self):
        def fail(repo, task, executor, env, **_):
            self.repos.append(repo)
            raise RuntimeError("offline failure")

        self.invoke.side_effect = fail
        self.assertEqual(HARNESS.main(self.argv("f2-cli", "T1", "cursor", "--repeat", "2")), 1)
        self.assertEqual(len(self.results()), 2)
        for result in self.results():
            self.assertIn("offline failure", result["error"])
            self.assertIsNone(result["accepted"])
        self.assertTrue(all(not repo.parent.exists() for repo in self.repos))
        self.invoke.side_effect = self.fake_executor
        self.accept.side_effect = subprocess.TimeoutExpired(["node"], HARNESS.TIMEOUT_S)
        self.assertEqual(HARNESS.main(self.argv()), 1)
        self.assertEqual(len(self.results()), 3)
        self.assertIn("TimeoutExpired", self.results()[-1]["error"])
        self.assertFalse(self.repos[-1].parent.exists())

    def test_setup_and_quota_failures_are_logged(self):
        with mock.patch.object(HARNESS, "_git", side_effect=OSError("git unavailable")):
            self.assertEqual(HARNESS.main(self.argv()), 1)
        self.quota.side_effect = [RuntimeError("quota unavailable"), None]
        self.assertEqual(HARNESS.main(self.argv()), 1)
        self.quota.side_effect = [1.0, RuntimeError("quota after unavailable")]
        self.assertEqual(HARNESS.main(self.argv()), 1)
        lines = self.results()
        self.assertEqual(len(lines), 3)
        self.assertIn("git unavailable", lines[0]["error"])
        self.assertIn("quota unavailable", lines[1]["error"])
        self.assertIn("quota after unavailable", lines[2]["error"])

    def test_output_uses_utc_date_and_appends(self):
        moment = datetime(2030, 1, 2, 0, 1, tzinfo=timezone.utc)
        with mock.patch.object(HARNESS, "datetime") as clock:
            clock.now.return_value = moment
            self.assertEqual(HARNESS.main(self.argv()), 0)
            self.assertEqual(HARNESS.main(self.argv()), 0)
            clock.now.assert_called_with(timezone.utc)
        self.assertEqual([path.name for path in self.out.iterdir()], ["2030-01-02.jsonl"])
        self.assertEqual(len(self.results()), 2)

    def test_stdlib_imports_python39_syntax_and_result_ignore(self):
        source = (ROOT / "eval/run_eval.py").read_text(encoding="utf-8")
        tree = ast.parse(source, feature_version=(3, 9))
        allowed = {"argparse", "datetime", "glob", "json", "math", "os", "pathlib", "re",
                   "shutil", "subprocess", "sys", "tempfile", "time", "orcexe"}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertIn(alias.name.split(".")[0], allowed)
            elif isinstance(node, ast.ImportFrom):
                self.assertIn(node.module.split(".")[0], allowed)
            elif isinstance(node, ast.Name):
                self.assertNotIn(node.id, {"to" + "ken", "k" + "ey", "sec" + "ret", "pass" + "word"})
        self.assertIn("eval/results/", (ROOT / ".gitignore").read_text().splitlines())


class EvalOrcexeIntegrationTests(unittest.TestCase):
    def setUp(self):
        temporary_directory = tempfile.TemporaryDirectory
        self.temporary = temporary_directory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.home = self.directory / "real-home"
        self.home.mkdir()
        self.marker = self.home / ".gitconfig"
        self.marker.write_text("untouched\n")
        self.addCleanup(mock.patch.stopall)
        mock.patch.dict(os.environ, {"PATH": os.environ.get("PATH", os.defpath),
                                    "HOME": str(self.home),
                                    "ORCEXE_STATE_DIR": str(self.directory / "state")},
                        clear=True).start()

        def temporary(*args, **kwargs):
            return temporary_directory(*args, dir=self.directory, **kwargs)

        mock.patch.object(HARNESS.tempfile, "TemporaryDirectory", side_effect=temporary).start()
        mock.patch.object(HARNESS, "read_quota", return_value=None).start()
        self.child_patch = mock.patch.object(HARNESS, "_orcexe", side_effect=self.fake_child)
        self.child = self.child_patch.start()
        self.accept = mock.patch.object(HARNESS, "run_acceptance", side_effect=self.accept_checkout).start()
        self.calls = []
        self.repos = []
        self.answers = 0
        self.with_observations = True
        self.seeded = False
        self.run_code = 0
        self.findings = [{"severity": "P2", "rule": "fixture-finding"}]

    def write_json(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding="utf-8")

    def fake_child(self, repo, env, *arguments, **_):
        self.calls.append(arguments)
        self.repos.append(repo)
        self.assertIn(self.directory.resolve(), repo.resolve().parents)
        self.assertIn(repo.parent.resolve(), Path(env["HOME"]).resolve().parents)
        self.assertEqual(Path(env["GIT_CONFIG_GLOBAL"]).parent, repo.parent)
        directory = repo / ".orcexe"
        stdout, stderr, code = "{}", "", 0
        if arguments == ("map", "--json"):
            self.write_json(directory / "project-map.json", {})
        elif arguments[:2] == ("plan", "--goal"):
            if self.answers < 2:
                form = {"form_id": "form-" + str(self.answers), "questions": [
                    {"id": "q1-" + str(self.answers), "options": [{"label": "other", "recommended": False},
                                               {"label": "chosen", "recommended": True}]},
                    {"id": "q2-" + str(self.answers), "options": [{"label": "chosen", "recommended": True}]}]}
                self.write_json(directory / "form.json", form)
                stderr, code = "not_seen: questions_pending\n", 2
            else:
                self.write_json(directory / "plan.json", {
                    "plan_id": "plan-eval", "tasks": [{"id": "generated-T2", "lane": "risky",
                                                       "route": {"model": "requested-model"}}]})
        elif arguments[0] == "answer":
            self.assertEqual(arguments, ("answer", "--form", "form-" + str(self.answers),
                                         "--choice", "q1-" + str(self.answers) + "="
                                         + ("0" if getattr(self, "no_recommendation", False) else "1"),
                                         "--choice", "q2-" + str(self.answers) + "=0", "--json"))
            self.answers += 1
        elif arguments == ("plan", "--approve", "plan-eval", "--json"):
            pass
        elif arguments == ("plan", "--run", "plan-eval", "--json"):
            if self.seeded:
                self.assertIn("return 0;", (repo / "src/items.ts").read_text())
                self.assertIn("test.skip(", (repo / "tests/items.test.ts").read_text())
                count = HARNESS._git(repo, env, "rev-list", "--count", "HEAD")
                self.assertEqual(count.stdout.strip(), "2")
            outcome = {"tasks": [{"task_id": "generated-T2"}], "land": None}
            if self.with_observations:
                outcome["tasks"][0].update(state="accepted", attempts=2)
                run = directory / "runs/task-offline"
                self.write_json(run / "contract.lite.json", {
                    "plan_id": "plan-eval", "task_id": "generated-T2"})
                self.write_json(run / "attempt-1/result.json", {"model_actual": "first-model"})
                self.write_json(run / "attempt-2/result.json", {"model_actual": "observed-model"})
                self.write_json(run / "attempt-2/l1/result.json", {"model_actual": "evaluator-model"})
                self.write_json(run / "attempt-1/audit/audit.json", {"findings": self.findings})
                self.write_json(run / "attempt-1/audit-2/audit.json", {"findings": []})
                self.write_json(run / "attempt-2/audit/audit.json", {"findings": []})
                self.write_json(directory / "runs/unrelated/contract.lite.json", {
                    "plan_id": "other-plan", "task_id": "generated-T2"})
                self.write_json(directory / "runs/unrelated/attempt-3/result.json", {
                    "model_actual": "unrelated-model"})
                checkout = repo.parent / "executor-checkout"
                HARNESS._git(repo, env, "worktree", "add", "--detach", str(checkout), "HEAD")
                (checkout / "landing-probe.txt").write_text("executor result\n")
                HARNESS._git(checkout, env, "add", "landing-probe.txt")
                HARNESS._git(checkout, env, "commit", "-m", "Fake executor result")
                commit = HARNESS._git(checkout, env, "rev-parse", "HEAD").stdout.strip()
                ref = "refs/orcexe/plans/plan-eval"
                HARNESS._git(repo, env, "update-ref", ref, commit)
                outcome["land"] = {"ref": ref}
            stdout, code = json.dumps(outcome), self.run_code
        else:
            self.fail("unexpected orcexe command: " + repr(arguments))
        return subprocess.CompletedProcess(arguments, code, stdout, stderr)

    def accept_checkout(self, repo, task, env, reference):
        self.assertEqual(repo.name, "accepted")
        self.assertEqual((repo / "landing-probe.txt").read_text(), "executor result\n")
        self.assertFalse((repo.parent / "repo/landing-probe.txt").exists())
        return True

    def run_fixture(self, fixture="f1-web", seed=None, exit_code=0):
        self.out = self.directory / fixture / "results"
        argv = ["--fixture", fixture, "--task", "T1", "--executor", "codex",
                "--out", str(self.out)]
        if seed:
            argv.extend(("--seed", seed))
        self.assertEqual(HARNESS.main(argv), exit_code)
        files = list(self.out.glob("*.jsonl"))
        self.assertEqual(len(files), 1)
        raw = files[0].read_text()
        self.assertTrue(raw.endswith("\n"))
        self.assertEqual(len(raw.splitlines()), 1)
        result = json.loads(raw)
        self.assertEqual(set(result), FIELDS)
        self.assertIsNone(result["error"])
        self.assertEqual(result["actual_lane"], "risky")
        self.assertTrue(all(not repo.parent.exists() for repo in self.repos))
        self.assertEqual(list(self.home.iterdir()), [self.marker])
        self.assertEqual(self.marker.read_text(), "untouched\n")
        return result

    def test_each_fixture_runs_cli_and_writes_one_observed_result(self):
        for fixture in HARNESS.FIXTURES:
            with self.subTest(fixture=fixture):
                self.calls, self.answers = [], 0
                result = self.run_fixture(fixture)
                self.assertEqual(result["model"], "observed-model")
                self.assertEqual(result["attempts"], 2)
                self.assertIs(result["accepted"], True)
                self.assertIsNone(result["l2_findings"])
                spec = HARNESS.parse_args(["--fixture", fixture, "--task", "T1",
                                           "--executor", "codex"]).task_spec
                goal = HARNESS.goal_text(spec)
                self.assertTrue(goal.startswith(spec["goal"] + " Done when: "))
                self.assertTrue(all(item in goal for item in spec["done"]))
                self.assertEqual([call[0] for call in self.calls],
                                 ["map", "plan", "answer", "plan", "answer", "plan", "plan", "plan"])
                self.assertEqual(self.calls[1], ("plan", "--goal", goal, "--json"))

    def test_seed_precedes_executor_and_records_audit_findings_on_partial_run(self):
        self.seeded, self.run_code = True, 1
        result = self.run_fixture(seed="slop")
        self.assertEqual(result["seed"], "slop")
        self.assertEqual(result["l2_findings"], self.findings)
        self.assertEqual(result["attempts"], 2)
        self.assertIs(result["accepted"], True)

    def test_unknown_observations_stay_none(self):
        self.with_observations = False
        self.accept.side_effect = None
        self.accept.return_value = False
        result = self.run_fixture(exit_code=1)
        for field in ("model", "attempts", "l2_findings"):
            self.assertIsNone(result[field])
        self.assertEqual(self.accept.call_args.args[0].name, "repo")

    def test_cli_transport_bounds_call_and_sets_only_checkout_pythonpath(self):
        self.child_patch.stop()
        repo = self.directory / "repo"
        env = {"HOME": str(self.home), "PYTHONPATH": "unrelated-path"}
        original = dict(env)
        with mock.patch.object(HARNESS.subprocess, "run", return_value=
                               subprocess.CompletedProcess([], 2, "", "failure")) as child:
            result = HARNESS._orcexe(repo, env, "plan", "--goal", "literal;$()", "--json")
        self.assertEqual(env, original)
        child.assert_called_once_with(
            ["python3", "-m", "orcexe", "plan", "--goal", "literal;$()", "--json"],
            cwd=repo, env=dict(env, PYTHONPATH=str(ROOT / "plugins/orcexe/src")),
            shell=False, check=False, capture_output=True, text=True,
            timeout=HARNESS.ORCEXE_TIMEOUT_S)
        self.assertEqual(result.returncode, 2)

    def test_cli_children_get_real_home_but_isolated_git_and_state(self):
        self.child_patch.stop()
        isolated = {"HOME": "/isolated/home", "XDG_CONFIG_HOME": "/isolated/home/.config",
                    "GIT_CONFIG_GLOBAL": "/isolated/gitconfig", "ORCEXE_STATE_DIR": "/isolated/state"}
        with mock.patch.dict(os.environ, {"HOME": "/real/home"}, clear=True), \
                mock.patch.object(HARNESS.subprocess, "run", return_value=
                                  subprocess.CompletedProcess([], 0, "", "")) as child:
            HARNESS._orcexe(self.directory, isolated, "map", "--json")
        sent = child.call_args.kwargs["env"]
        self.assertEqual(sent["HOME"], "/real/home")
        self.assertNotIn("XDG_CONFIG_HOME", sent)
        self.assertEqual(sent["GIT_CONFIG_GLOBAL"], "/isolated/gitconfig")
        self.assertEqual(sent["ORCEXE_STATE_DIR"], "/isolated/state")
        self.assertEqual(isolated["HOME"], "/isolated/home")

    def test_unrecommended_choice_takes_default_and_optionless_gets_free_text(self):
        self.no_recommendation = True
        texts = []

        def pending(repo, env, *arguments, **_):
            if arguments[0] == "answer" and "--text" in arguments:
                texts.append(arguments)
                arguments = tuple(a for i, a in enumerate(arguments)
                                  if a != "--text" and (i == 0 or arguments[i - 1] != "--text"))
            result = self.fake_child(repo, env, *arguments)
            if result.returncode == 2:
                path = repo / ".orcexe/form.json"
                form = json.loads(path.read_text())
                form["questions"][0]["options"][1]["recommended"] = False
                form["questions"].append({"id": "q3", "options": []})
                self.write_json(path, form)
            return result

        self.child.side_effect = pending
        result = HARNESS.run_once(HARNESS.parse_args([
            "--fixture", "f1-web", "--task", "T1", "--executor", "codex"]))
        self.assertIsNone(result["error"])
        self.assertEqual(len(texts), 2)
        self.assertTrue(all("q3=" + HARNESS.NO_PREFERENCE in call for call in texts))

    def test_forms_with_ambiguous_recommendations_or_without_progress_fail(self):
        for mode in ("several recommendations", "repeat form"):
            with self.subTest(mode=mode):
                self.answers = 0

                def pending(repo, env, *arguments, **_):
                    if mode == "repeat form" and arguments[0] == "plan":
                        self.answers = 0
                    result = self.fake_child(repo, env, *arguments)
                    if mode == "several recommendations" and result.returncode == 2:
                        path = repo / ".orcexe/form.json"
                        form = json.loads(path.read_text())
                        form["questions"][0]["options"][0]["recommended"] = True
                        self.write_json(path, form)
                    return result

                self.child.side_effect = pending
                result = HARNESS.run_once(HARNESS.parse_args([
                    "--fixture", "f1-web", "--task", "T1", "--executor", "codex"]))
                self.assertIn("ValueError:", result["error"])
                self.assertIn("recommended" if mode == "several recommendations" else "repeated",
                              result["error"])
        self.assertTrue(all(not repo.parent.exists() for repo in self.repos))

    def test_failed_cli_commands_stop_instead_of_becoming_selection_errors(self):
        for command in ("map", "--goal", "answer", "--approve", "--run"):
            with self.subTest(command=command):
                self.answers = 0

                def fail(repo, env, *arguments, **_):
                    if command in arguments:
                        return subprocess.CompletedProcess(arguments, 2, "", "offline refusal")
                    return self.fake_child(repo, env, *arguments)

                self.child.side_effect = fail
                result = HARNESS.run_once(HARNESS.parse_args([
                    "--fixture", "f1-web", "--task", "T1", "--executor", "cursor"]))
                self.assertTrue(result["error"].startswith("CalledProcessError:"))
                self.assertIn("| stderr: offline refusal", result["error"])
                self.assertIsNone(result["accepted"])
        self.assertTrue(all(not repo.parent.exists() for repo in self.repos))

    def test_absent_receipts_and_landing_leave_worktree_unknown(self):
        directory = self.directory / "isolated"
        directory.mkdir()
        repo = directory / "repo"
        repo.mkdir()
        env = HARNESS._isolated_env(directory)
        self.with_observations = False
        observed = HARNESS.invoke_orcexe(repo, {"goal": "offline goal"}, "claude", env)
        self.assertEqual(observed, {"model": None, "actual_lane": "risky", "attempts": None,
                                    "l2_findings": None, "worktree": None,
                                    "error": None, "lane_basis": ["generated-T2:risky:"]})

    def test_malformed_manager_reply_is_retried_once_per_call(self):
        directory = self.directory / "retry"
        directory.mkdir()
        repo = directory / "repo"
        repo.mkdir()
        env = HARNESS._isolated_env(directory)
        self.with_observations = False
        failures = {"map": 1, "--goal": 1}
        seen = []

        def flaky(repo_arg, env_arg, *arguments, **options):
            key = "map" if arguments[0] == "map" else arguments[1]
            seen.append(key)
            if failures.get(key):
                failures[key] -= 1
                return subprocess.CompletedProcess(arguments, 2, "", "not_seen: manager_output_invalid")
            return self.fake_child(repo_arg, env_arg, *arguments)

        self.child.side_effect = flaky
        HARNESS.invoke_orcexe(repo, {"goal": "offline goal"}, "codex", env)
        self.assertEqual(seen[:2], ["map", "map"])
        self.assertGreaterEqual(seen.count("--goal"), 2)

    def test_executor_is_forced_through_environment_with_call_timeout(self):
        directory = self.directory / "forced"
        directory.mkdir()
        repo = directory / "repo"
        repo.mkdir()
        env = HARNESS._isolated_env(directory)
        self.with_observations = False
        seen = []

        def record(repo_arg, env_arg, *arguments, **options):
            seen.append((env_arg.get("ORCEXE_EXECUTOR"), options.get("timeout")))
            return self.fake_child(repo_arg, env_arg, *arguments)

        self.child.side_effect = record
        HARNESS.invoke_orcexe(repo, {"goal": "offline goal"}, "claude", env, timeout=77)
        self.assertTrue(seen)
        self.assertEqual(set(seen), {("claude-code", 77)})
        self.assertNotIn("ORCEXE_EXECUTOR", env)

    def test_timeout_flag_defaults_and_rejects_nonpositive(self):
        base = ["--fixture", "f1-web", "--task", "T1", "--executor", "cursor"]
        self.assertEqual(HARNESS.parse_args(base).timeout, 3600)
        self.assertEqual(HARNESS.parse_args(base + ["--timeout", "5"]).timeout, 5)
        with mock.patch("sys.stderr"), self.assertRaises(SystemExit):
            HARNESS.parse_args(base + ["--timeout", "0"])

    def test_latest_unknown_model_does_not_fall_back_to_an_earlier_or_requested_model(self):
        def unknown(repo, env, *arguments, **_):
            result = self.fake_child(repo, env, *arguments)
            if "--run" in arguments:
                run = repo / ".orcexe/runs/task-offline"
                self.write_json(run / "attempt-10/result.json", {
                    "model_actual": None, "model_requested": "requested-model"})
            return result

        self.child.side_effect = unknown
        result = self.run_fixture()
        self.assertIsNone(result["model"])

    def test_cli_exceptions_and_acceptance_errors_override_selection_error(self):
        for failure in (subprocess.TimeoutExpired(["python3"], HARNESS.TIMEOUT_S),
                        OSError("offline child unavailable"),
                        subprocess.CalledProcessError(2, ["python3"])):
            with self.subTest(failure=type(failure).__name__):
                self.child.side_effect = failure
                result = HARNESS.run_once(HARNESS.parse_args([
                    "--fixture", "f1-web", "--task", "T1", "--executor", "codex"]))
                self.assertTrue(result["error"].startswith(type(failure).__name__ + ":"))
                self.assertIsNone(result["accepted"])
        self.child.side_effect = self.fake_child
        self.accept.side_effect = ValueError("acceptance failed")
        result = HARNESS.run_once(HARNESS.parse_args([
            "--fixture", "f1-web", "--task", "T1", "--executor", "claude"]))
        self.assertEqual(result["error"], "ValueError: acceptance failed")
        self.assertTrue(all(not repo.parent.exists() for repo in self.repos))


class EvalQuotaTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        directory = Path(temporary.name)
        environment = mock.patch.dict(os.environ, {
            "HOME": str(directory / "home"),
            "ORCEXE_STATE_DIR": str(directory / "state"),
        }, clear=True)
        environment.start()
        self.addCleanup(environment.stop)

    def test_executor_mapping_and_primary_window_selection(self):
        cases = (
            ("codex", "CodexAdapter", {"source": "app-server", "windows": [
                {"name": "secondary", "used_pct": 80},
                {"name": "primary", "used_pct": 12.5}]}, 12.5),
            ("claude", "ClaudeCodeAdapter", {"source": "stream", "windows": [
                {"name": "five_hour", "used_pct": 25},
                {"name": "seven_day", "used_pct": 70}]}, 25.0),
            ("cursor", "CursorAdapter", {"source": "none", "windows": []}, None),
        )
        for executor, adapter, payload, expected in cases:
            with self.subTest(executor=executor):
                with mock.patch.object(HARNESS.CodexAdapter, "quota") as codex, \
                        mock.patch.object(HARNESS.ClaudeCodeAdapter, "quota") as claude, \
                        mock.patch.object(HARNESS.CursorAdapter, "quota") as cursor:
                    probes = dict(CodexAdapter=codex, ClaudeCodeAdapter=claude,
                                  CursorAdapter=cursor)
                    probes[adapter].return_value = payload
                    actual = READ_QUOTA(executor)
                    self.assertEqual(actual, expected)
                    if expected is not None:
                        self.assertIsInstance(actual, float)
                    for name, probe in probes.items():
                        self.assertEqual(probe.call_count, int(name == adapter))

    def test_unavailable_and_invalid_quota_values(self):
        for executor, adapter in (("codex", "CodexAdapter"),
                                  ("claude", "ClaudeCodeAdapter"),
                                  ("cursor", "CursorAdapter")):
            window_name = "primary" if executor == "codex" else "five_hour"
            payloads = [None, {}, {"source": "none", "windows": [
                {"name": window_name, "used_pct": 12.5}]},
                {"source": "stream", "windows": []},
                {"source": "stream", "windows": None},
                {"source": "stream", "windows": [None]},
                {"source": "stream", "windows": [{"name": window_name}]}]
            payloads.extend({"source": "stream", "windows": [
                {"name": window_name, "used_pct": value}]}
                for value in (None, True, False, "12.5", -1, 101,
                              float("nan"), float("inf"), float("-inf"), [], {}))
            for payload in payloads:
                with self.subTest(executor=executor, payload=payload), \
                        mock.patch.object(getattr(HARNESS, adapter), "quota", return_value=payload):
                    self.assertIsNone(READ_QUOTA(executor))

    def test_codex_requires_named_primary_and_accepts_percentage_endpoints(self):
        with mock.patch.object(HARNESS.CodexAdapter, "quota", return_value={
                "source": "app-server", "windows": [{"name": "secondary", "used_pct": 30}]}):
            self.assertIsNone(READ_QUOTA("codex"))
        for value in (0, 100):
            with self.subTest(value=value), mock.patch.object(
                    HARNESS.CodexAdapter, "quota", return_value={"source": "app-server",
                    "windows": [{"name": "primary", "used_pct": value}]}):
                self.assertEqual(READ_QUOTA("codex"), float(value))
                self.assertIsInstance(READ_QUOTA("codex"), float)

    def test_unexpected_adapter_errors_propagate(self):
        with mock.patch.object(HARNESS.ClaudeCodeAdapter, "quota",
                               side_effect=RuntimeError("offline quota failure")):
            with self.assertRaisesRegex(RuntimeError, "offline quota failure"):
                READ_QUOTA("claude")


if __name__ == "__main__":
    unittest.main()
