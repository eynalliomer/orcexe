"""H1/H2 manager probe: catalogs, scoring, deterministic fixture and arguments (offline)."""

import copy
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "eval"))
SPEC = importlib.util.spec_from_file_location("manager_probe", ROOT / "eval" / "manager_probe.py")
PROBE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PROBE)


def good_map():
    return {
        "stack": [{"name": "Python 3.9+, standard library only", "version": "3.9"},
                  {"name": "Node.js (eval fixture only)", "version": None}],
        "architecture": {
            "summary": "Core package plugins/orcexe/src/orcexe; eval/ harness; tests/ suite.",
            "modules": [{"path": "plugins/orcexe/src/orcexe/route.py", "role": "routing"},
                        {"path": "plugins/orcexe/src/orcexe/gate_lite.py", "role": "gate"},
                        {"path": "plugins/orcexe/src/orcexe/ledger.py", "role": "ledger"},
                        {"path": "plugins/orcexe/src/orcexe/isolation.py", "role": "sandbox"},
                        {"path": "plugins/orcexe/adapters", "role": "tool manifests"}]},
        "risk_map": [{"path_glob": "plugins/orcexe/src/orcexe/isolation.py", "class": "other", "reason": "sandbox"},
                     {"path_glob": "plugins/orcexe/src/orcexe/redact.py", "class": "data", "reason": "secrets"},
                     {"path_glob": "plugins/orcexe/adapters/*.yaml", "class": "other", "reason": "argv"},
                     {"path_glob": "plugins/orcexe/src/orcexe/ledger.py", "class": "data", "reason": "audit"}],
        "do_not_touch": [],
        "conventions": [{"rule": "Subprocesses use argv lists with shell=False."},
                        {"rule": "Tests stay offline with fake CLIs."}],
        "unknowns": [], "manager": {"tool": "claude-code", "model": "m"},
    }


class CatalogTests(unittest.TestCase):
    def test_checklist_and_goals_load_and_name_one_commit(self):
        checklist, goals = PROBE.load_checklist(), PROBE.load_goals()
        self.assertEqual(len(checklist["checks"]), 20)
        self.assertEqual(checklist["commit"], goals["commit"])
        for goal in goals["goals"]:
            for path in goal["expected_paths"]:
                listed = subprocess.run(["git", "-C", str(ROOT), "cat-file", "-e",
                                         goals["commit"] + ":" + path], capture_output=True)
                self.assertEqual(listed.returncode, 0, path)

    def test_checklist_rejects_ambiguous_checks_and_unknown_fields(self):
        base = {"schema": "orcexe.eval.map_checklist.v1", "commit": "x",
                "checks": [{"id": "X", "fields": ["stack"], "present": "a"}]}
        for change in ({"present": "a", "absent": "b"}, {"fields": ["nonsense"]}):
            data = copy.deepcopy(base)
            data["checks"][0].update(change)
            with self.subTest(change=change), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "c.json"
                path.write_text(json.dumps(data), encoding="utf-8")
                with self.assertRaises(ValueError):
                    PROBE.load_checklist(path)


class MapScoreTests(unittest.TestCase):
    def test_a_correct_map_passes_every_check(self):
        score, failed, metrics = PROBE.score_map(good_map(), PROBE.load_checklist())
        self.assertEqual((score, failed), (1.0, []))
        self.assertEqual(metrics["modules"], 5)

    def test_each_kind_of_mistake_fails_its_check(self):
        cases = [
            (lambda m: m["stack"].reverse(), "S5"),
            (lambda m: m["stack"].append({"name": "Django", "version": None}), "S4"),
            (lambda m: m["risk_map"].append({"path_glob": "x", "class": "payment", "reason": "r"}), "R5"),
            (lambda m: m.update(conventions=[]), "C1"),
            (lambda m: m["risk_map"].pop(0), "R1"),
        ]
        for mutate, check in cases:
            data = good_map()
            mutate(data)
            with self.subTest(check=check):
                self.assertIn(check, PROBE.score_map(data, PROBE.load_checklist())[1])


class PlanScoreTests(unittest.TestCase):
    def setUp(self):
        self.goal = PROBE.load_goals()["goals"][0]
        self.repo = ROOT

    def plan(self, *allows):
        return {"tasks": [{"id": "T{}".format(i + 1), "files": {"allow": list(allow)}, "lane": "standard"}
                          for i, allow in enumerate(allows)]}

    def test_the_reference_decomposition_passes(self):
        plan = self.plan(["plugins/orcexe/src/orcexe/slop.py", "plugins/orcexe/src/orcexe/cli.py",
                          "tests/unit/test_slop.py", "README.md", "CHANGELOG.md"])
        self.assertEqual(PROBE.score_plan(plan, self.goal, self.repo)[:2], (1.0, []))

    def test_plan_faults_are_named(self):
        plan = self.plan(["plugins/orcexe/src/orcexe/slop.py", "plugins/orcexe/src/orcexe/ledger.py"],
                         ["plugins/orcexe/src/orcexe/slop.py", "tests/unit/test_slop.py"],
                         ["README.md"])
        _, failed, metrics = PROBE.score_plan(plan, self.goal, self.repo)
        self.assertEqual(set(failed), {"expected_paths_covered", "no_unrelated_paths",
                                       "every_code_task_has_tests", "no_overlapping_files",
                                       "task_count_in_range"})
        self.assertEqual(metrics["unrelated"], ["plugins/orcexe/src/orcexe/ledger.py"])
        self.assertEqual(metrics["overlap"], ["plugins/orcexe/src/orcexe/slop.py"])


class FixtureTests(unittest.TestCase):
    def test_extracted_commit_gets_the_same_head_every_time(self):
        heads = []
        for _ in range(2):
            with tempfile.TemporaryDirectory() as directory:
                repo, _, head = PROBE.prepare_repo(Path(directory), PROBE.load_checklist()["commit"])
                self.assertTrue((repo / "plugins/orcexe/src/orcexe/slop.py").is_file())
                heads.append(head)
        self.assertEqual(heads[0], heads[1])


class ArgumentTests(unittest.TestCase):
    def test_manager_goal_and_part_are_checked(self):
        for argv in (["--part", "map", "--manager", "cursor/composer-2.5"],
                     ["--part", "map", "--manager", "codex"],
                     ["--part", "plan", "--manager", "default"],
                     ["--part", "plan", "--manager", "default", "--goal", "G9"],
                     ["--part", "map", "--manager", "default", "--goal", "G1"]):
            with self.subTest(argv=argv), self.assertRaises(SystemExit):
                PROBE.parse_args(argv)
        args = PROBE.parse_args(["--part", "plan", "--manager", "codex/gpt-6.1-sol", "--goal", "G1"])
        self.assertEqual(args.goal_spec["id"], "G1")


if __name__ == "__main__":
    unittest.main()
