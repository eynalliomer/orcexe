"""H4 acceptance probe: catalog, mutant application, scoring and offline runs with fake candidates."""

import importlib.util
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "eval"))
SPEC = importlib.util.spec_from_file_location("acceptance_probe", ROOT / "eval" / "acceptance_probe.py")
PROBE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PROBE)

EVAL = ROOT / "eval"
FIXTURE = "f2-cli"
FIXTURE_PATH = EVAL / "fixtures" / FIXTURE
TASKS = {task["id"]: task for task in PROBE.load_path(EVAL / "tasks" / "f2-cli.yaml")["tasks"]}
CATALOG = PROBE.load_catalog(FIXTURE)


def good_files(case):
    """The known-good test overlay of a catalog task, as the probe would harvest it."""
    with tempfile.TemporaryDirectory() as raw:
        tree = Path(raw) / "tree"
        shutil.copytree(FIXTURE_PATH, tree)
        PROBE.apply_edits(tree, case["good"]["edits"])
        good = EVAL / case["good"]["dir"]
        for source in good.rglob("*.py"):
            target = tree / source.relative_to(good)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
        paths = sorted({e["path"] for e in case["good"]["edits"]} |
                       {s.relative_to(good).as_posix() for s in good.rglob("*.py")})
        return PROBE.harvest(tree, paths)[0]


def writer(files, extra=None):
    """A fake candidate that writes the given files (and any extra non-test files)."""
    def author(workdir, brief_path, run_dir, task_id):
        assert Path(brief_path).is_file() and "ONLY the automated tests" in Path(brief_path).read_text()
        for path, data in {**files, **(extra or {})}.items():
            target = Path(workdir) / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        return dict(model="fake-model", effort="high", status="completed", warnings=[])
    return author


class CatalogTests(unittest.TestCase):
    def test_round_one_tasks_have_a_reference_three_to_five_mutants_and_a_good_test(self):
        self.assertEqual(sorted(CATALOG), ["T1", "T3", "T4", "T5"])
        for task_id, case in CATALOG.items():
            with self.subTest(task=task_id):
                self.assertIn(task_id, TASKS)
                self.assertTrue((EVAL / case["reference"]).is_file())
                self.assertTrue((EVAL / case["good"]["dir"]).is_dir())
                self.assertTrue(3 <= len(case["mutants"]) <= 5)

    def test_catalog_rejects_duplicate_mutants_and_escaping_paths(self):
        base = {"task": "T1", "reference": "seeded/f2-cli/T1-clean.patch",
                "good": {"dir": "acceptance/f2-cli/T1/good", "edits": []},
                "mutants": [{"id": "m", "why": "", "edits": [{"path": "cli.py", "old": "a", "new": "b"}]}]}
        for change in ({"mutants": base["mutants"] * 2}, {"mutants": []},
                       {"reference": "../outside.patch"},
                       {"mutants": [{"id": "m", "why": "", "edits": [{"path": "../x", "old": "a", "new": "b"}]}]}):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as raw:
                path = Path(raw) / "c.json"
                path.write_text(json.dumps({"schema": "orcexe.eval.acceptance_cases.v1", "fixture": FIXTURE,
                                            "tasks": [dict(base, **change)]}), encoding="utf-8")
                with self.assertRaises(ValueError):
                    PROBE.load_catalog(FIXTURE, path)


class MutantTests(unittest.TestCase):
    def test_every_mutant_applies_on_the_reference_and_changes_it(self):
        with tempfile.TemporaryDirectory() as raw:
            for task_id, case in CATALOG.items():
                reference = PROBE.build_tree(Path(raw) / task_id, FIXTURE_PATH, EVAL / case["reference"])
                text = (reference / "cli.py").read_text(encoding="utf-8")
                self.assertNotEqual(text, (FIXTURE_PATH / "cli.py").read_text(encoding="utf-8"))
                for mutant in case["mutants"]:
                    with self.subTest(task=task_id, mutant=mutant["id"]):
                        tree = PROBE.build_tree(Path(raw) / (task_id + mutant["id"]), FIXTURE_PATH,
                                                EVAL / case["reference"], mutant["edits"])
                        self.assertNotEqual((tree / "cli.py").read_text(encoding="utf-8"), text)

    def test_reference_passes_the_hidden_acceptance(self):
        # The reference is a correct implementation by the harness's own held-out check.
        with tempfile.TemporaryDirectory() as raw:
            for task_id, case in CATALOG.items():
                with self.subTest(task=task_id):
                    tree = PROBE.build_tree(Path(raw) / task_id, FIXTURE_PATH, EVAL / case["reference"])
                    shutil.copyfile(EVAL / "hidden" / FIXTURE / task_id / "tests" / "test_hidden_eval.py",
                                    tree / "tests" / "test_hidden_eval.py")
                    passed, failures = PROBE.run_suite(
                        tree, ["python3", "-m", "unittest", "tests.test_hidden_eval"], None)
                    self.assertTrue(passed, failures)

    def test_known_good_tests_are_red_first_pass_the_reference_and_kill_every_mutant(self):
        for task_id, case in CATALOG.items():
            with self.subTest(task=task_id), tempfile.TemporaryDirectory() as raw:
                outcome = PROBE.evaluate(FIXTURE_PATH, case, TASKS[task_id]["acceptance"]["argv"],
                                         good_files(case), raw)
                self.assertEqual((outcome["red_first"], outcome["passes_reference"]), (True, True),
                                 outcome["reference_failures"])
                self.assertEqual(outcome["survivors"], [])
                self.assertEqual(outcome["mutation_score"], 1.0)


class ScoreTests(unittest.TestCase):
    def test_sound_suite_gets_a_mutation_score(self):
        result = PROBE.score(False, True, {"a": False, "b": True})
        self.assertEqual((result["red_first"], result["passes_reference"], result["mutants_killed"],
                          result["mutants_total"], result["mutation_score"], result["survivors"]),
                         (True, True, 1, 2, 0.5, ["b"]))

    def test_unsound_suites_kill_counts_are_kept_but_not_scored(self):
        # A suite that fails everywhere "kills" every mutant; that is not a measurement.
        self.assertIsNone(PROBE.score(False, False, {"a": False})["mutation_score"])
        self.assertIsNone(PROBE.score(True, True, {"a": False})["mutation_score"])
        self.assertEqual(PROBE.score(False, False, {"a": False})["mutants_killed"], 1)


class PathTests(unittest.TestCase):
    def test_test_paths_follow_the_fixture_conventions(self):
        for path in ("tests/test_cli.py", "tests/helpers.py", "test_x.py", "pkg/x_test.py",
                     "tests/items.test.ts", "src/a.test.ts"):
            self.assertTrue(PROBE.is_test_path(path), path)
        for path in ("cli.py", "README.md", "src/items.ts", "notes.json", "contest.py"):
            self.assertFalse(PROBE.is_test_path(path), path)

    def test_harvest_keeps_deletions_and_separates_other_files(self):
        with tempfile.TemporaryDirectory() as raw:
            (Path(raw) / "tests").mkdir()
            (Path(raw) / "tests" / "test_new.py").write_text("x", encoding="utf-8")
            files, others = PROBE.harvest(raw, ["tests/test_new.py", "tests/test_gone.py", "cli.py"])
            self.assertEqual(files, {"tests/test_new.py": b"x", "tests/test_gone.py": None})
            self.assertEqual(others, ["cli.py"])


class ProbeTests(unittest.TestCase):
    case = CATALOG["T1"]
    task = TASKS["T1"]

    def run_probe(self, author):
        return PROBE.probe(FIXTURE, self.task, self.case, "fake/fake-model", author)

    def test_known_good_candidate_kills_all_mutants(self):
        result = self.run_probe(writer(good_files(self.case)))
        self.assertIsNone(result["error"])
        self.assertEqual((result["red_first"], result["passes_reference"], result["mutants_killed"],
                          result["mutants_total"], result["mutation_score"]), (True, True, 4, 4, 1.0))
        self.assertEqual(result["test_files"], ["tests/test_acceptance_good.py", "tests/test_cli.py"])
        self.assertEqual((result["touched_non_test_files"], result["model"]), ([], "fake-model"))

    def test_weak_candidate_is_red_first_and_passes_but_kills_nothing(self):
        files = {k: v for k, v in good_files(self.case).items() if k == "tests/test_cli.py"}
        files["tests/test_weak.py"] = (
            b"import subprocess, sys, unittest\nfrom pathlib import Path\n"
            b"CLI = Path(__file__).resolve().parents[1] / 'cli.py'\n"
            b"class Weak(unittest.TestCase):\n"
            b"    def test_remove_is_listed(self):\n"
            b"        out = subprocess.run([sys.executable, str(CLI), '--help'], capture_output=True, text=True).stdout\n"
            b"        self.assertIn('remove', out)\n")
        result = self.run_probe(writer(files))
        self.assertEqual((result["red_first"], result["passes_reference"], result["mutants_killed"],
                          result["mutation_score"]), (True, True, 0, 0.0))
        self.assertEqual(len(result["survivors"]), 4)

    def test_non_test_edits_are_flagged_and_never_reach_the_evaluated_trees(self):
        # The candidate also "implements" remove in cli.py; base must still be red.
        implemented = PROBE.build_tree(Path(tempfile.mkdtemp()) / "t", FIXTURE_PATH, EVAL / self.case["reference"])
        self.addCleanup(shutil.rmtree, implemented.parent, ignore_errors=True)
        extra = {"cli.py": (implemented / "cli.py").read_bytes(), "notes.md": b"scratch\n"}
        result = self.run_probe(writer(good_files(self.case), extra))
        self.assertEqual(result["touched_non_test_files"], ["cli.py", "notes.md"])
        self.assertEqual((result["red_first"], result["mutants_killed"]), (True, 4))

    def test_no_test_files_and_candidate_errors_are_recorded_not_raised(self):
        result = self.run_probe(writer({}))
        self.assertEqual((result["error"], result["red_first"], result["mutants_total"]), ("no_test_files", False, 4))

        def broken(*_):
            raise ValueError("candidate_unavailable: quota_exhausted")
        result = self.run_probe(broken)
        self.assertIn("candidate_unavailable", result["error"])
        self.assertIsNone(result["mutants_killed"])

    def test_brief_names_the_task_done_criteria_and_command(self):
        text = PROBE.brief_text(self.task, FIXTURE)
        for part in (self.task["goal"], self.task["done"][0], "python3 -m unittest", "ONLY the automated tests"):
            self.assertIn(part, text)


if __name__ == "__main__":
    unittest.main()
