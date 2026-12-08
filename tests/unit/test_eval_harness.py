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
FIELDS = {
    "fixture", "task", "executor", "model", "seed", "expected_lane", "actual_lane",
    "accepted", "attempts", "duration_s", "quota_used_pct_before",
    "quota_used_pct_after", "l2_findings", "error",
}


class EvalHarnessTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.eval_dir = self.directory / "eval"
        shutil.copytree(ROOT / "eval" / "fixtures", self.eval_dir / "fixtures")
        shutil.copytree(ROOT / "eval" / "tasks", self.eval_dir / "tasks")
        shutil.copytree(ROOT / "eval" / "seeded", self.eval_dir / "seeded")
        self.out = self.directory / "nested" / "results"
        self.home = self.directory / "real-home"
        self.home.mkdir()
        self.marker = self.home / ".gitconfig"
        self.marker.write_text("do not read or write this\n", encoding="utf-8")
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(HARNESS, "EVAL_DIR", self.eval_dir).start()
        mock.patch.dict(os.environ, {
            "PATH": os.environ.get("PATH", os.defpath), "HOME": str(self.home),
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

    def fake_executor(self, repo, task, executor, env):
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
                    self.assertEqual(HARNESS.main(self.argv(
                        fixture, task, executor, "--repeat", "2", "--budget-pct", "5")), 0)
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

    def test_repo_is_committed_and_git_and_home_are_isolated(self):
        def inspect(repo, task, executor, env):
            self.assertNotEqual(env["HOME"], str(self.home))
            self.assertEqual(env["ORCEXE_LOAD_MAX"], "0")
            self.assertEqual(env["GIT_CONFIG_NOSYSTEM"], "1")
            self.assertEqual(Path(env["GIT_CONFIG_GLOBAL"]).parent, repo.parent)
            self.assertEqual(Path(env["GIT_CONFIG_GLOBAL"]).read_text(), "")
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
        def inspect(repo, task, executor, env):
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

            def inspect(repo, task, executor, env):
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

        def answer(repo, task, executor, env):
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

        def tamper(repo, task, executor, env):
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
        def alternate(repo, task, executor, env):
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
        def fail(repo, task, executor, env):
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
        allowed = {"argparse", "datetime", "glob", "json", "math", "os", "pathlib",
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


if __name__ == "__main__":
    unittest.main()
