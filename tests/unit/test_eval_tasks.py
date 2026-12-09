"""Validate the evaluation task catalogs offline with the standard library."""

import json
from pathlib import Path, PurePosixPath
import re
import sys
import unittest


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "plugins" / "orcexe" / "src"))

from orcexe.miniyaml import loads


FIXTURES = ("f1-web", "f2-cli", "f4-research")
REQUIRED_FIELDS = {"id", "goal", "expected_lane", "done", "acceptance"}


def unique_object(pairs):
    """Reject repeated members at every level of the reference JSON."""
    result = {}
    for field, value in pairs:
        if field in result:
            raise ValueError("case id 1")
        result[field] = value
    return result


class EvalTasksTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalogs = {
            fixture: loads((ROOT / "eval" / "tasks" / (fixture + ".yaml"))
                           .read_text(encoding="utf-8"))
            for fixture in FIXTURES
        }
        cls.answers = json.loads(
            (ROOT / "eval" / "fixtures" / "f4-research" / "answers.json")
            .read_text(encoding="utf-8"), object_pairs_hook=unique_object)

    def test_catalog_names_and_six_unique_ids(self):
        for number, fixture in enumerate(FIXTURES, 1):
            with self.subTest(case=number):
                catalog = self.catalogs[fixture]
                self.assertIsInstance(catalog, dict, "case id 2")
                self.assertEqual(set(catalog), {"fixture", "tasks"}, "case id 3")
                self.assertEqual(catalog["fixture"], fixture, "case id 4")
                tasks = catalog["tasks"]
                self.assertIsInstance(tasks, list, "case id 5")
                self.assertEqual(len(tasks), 6, "case id 6")
                identifiers = [task["id"] for task in tasks]
                self.assertEqual(set(identifiers), {"T" + str(n) for n in range(1, 7)},
                                 "case id 7")
                self.assertEqual(len(set(identifiers)), 6, "case id 8")

    def test_exact_task_fields_and_nonempty_values(self):
        for catalog in self.catalogs.values():
            for number, task in enumerate(catalog["tasks"], 1):
                with self.subTest(case=number):
                    self.assertIsInstance(task, dict, "case id 9")
                    optional = {"seeds"} if "seeds" in task else set()
                    self.assertEqual(set(task), REQUIRED_FIELDS | optional, "case id 10")
                    self.assertIsInstance(task["goal"], str, "case id 11")
                    self.assertTrue(task["goal"].strip(), "case id 12")
                    self.assertIn(task["expected_lane"], ("fast", "standard", "risky"),
                                  "case id 13")
                    self.assertIsInstance(task["done"], list, "case id 14")
                    self.assertTrue(task["done"], "case id 15")
                    for condition in task["done"]:
                        self.assertIsInstance(condition, str, "case id 16")
                        self.assertTrue(condition.strip(), "case id 17")
                    self.assertIsInstance(task["acceptance"], dict, "case id 18")
                    self.assertTrue(task["acceptance"], "case id 19")
                    if "seeds" in task:
                        seeds = task["seeds"]
                        self.assertIsInstance(seeds, list, "case id 20")
                        self.assertTrue(seeds, "case id 21")
                        self.assertTrue(all(seed in ("slop", "bug", "clean")
                                            for seed in seeds), "case id 22")
                        self.assertEqual(len(set(seeds)), len(seeds), "case id 23")

    def test_each_fixture_has_all_lanes_and_a_risky_path(self):
        sensitive_path = re.compile(
            r"\b(?:[\w.-]+/)*(?:[\w.-]*auth[\w.-]*|[\w.-]*payment[\w.-]*"
            r"|migrations?/[\w./-]+|notes\.json)\b")
        for number, catalog in enumerate(self.catalogs.values(), 1):
            with self.subTest(case=number):
                tasks = catalog["tasks"]
                self.assertEqual({task["expected_lane"] for task in tasks},
                                 {"fast", "standard", "risky"}, "case id 24")
                risky = [task for task in tasks if task["expected_lane"] == "risky"]
                self.assertTrue(any(
                    sensitive_path.search(task["goal"]) and
                    re.search(r"\b(?:authorization|payment|migrat\w*)\b", task["goal"])
                    for task in risky), "case id 25")

    def test_every_command_is_shell_free_and_matches_the_fixture(self):
        expected = {"f1-web": ["node", "--test", "tests/*.test.ts"],
                    "f2-cli": ["python3", "-m", "unittest"]}
        for fixture, command in expected.items():
            for number, task in enumerate(self.catalogs[fixture]["tasks"], 1):
                with self.subTest(case=number):
                    acceptance = task["acceptance"]
                    self.assertIn(set(acceptance), ({"argv"}, {"argv", "hidden"}), "case id 26")
                    for name in acceptance.get("hidden", []):
                        self.assertTrue((ROOT / "eval" / "hidden" / fixture / task["id"] / name).is_file(),
                                        "case id 26b")
                    argv = acceptance["argv"]
                    self.assertIsInstance(argv, list, "case id 27")
                    self.assertTrue(argv, "case id 28")
                    for argument in argv:
                        self.assertIsInstance(argument, str, "case id 29")
                        self.assertTrue(argument.strip(), "case id 30")
                        # The one declared glob is expanded by the harness.
                        if argument != "tests/*.test.ts":
                            self.assertNotRegex(argument, r"[*?\[\]]", "case id 31")
                        self.assertNotRegex(argument, r"[;&|<>`$\\\n\r\x00(){}'\"]",
                                            "case id 32")
                    self.assertIn(argv[0], {"python3", "node"}, "case id 33")
                    self.assertNotIn("-c", argv, "case id 34")
                    self.assertEqual(argv, command, "case id 35")

    def test_research_checks_reference_existing_ids_and_relative_json_outputs(self):
        self.assertIsInstance(self.answers, dict, "case id 36")
        covered = set()
        outputs = set()
        for number, task in enumerate(self.catalogs["f4-research"]["tasks"], 1):
            with self.subTest(case=number):
                acceptance = task["acceptance"]
                self.assertEqual(set(acceptance), {"compare_answers"}, "case id 37")
                comparison = acceptance["compare_answers"]
                self.assertIsInstance(comparison, dict, "case id 38")
                self.assertEqual(set(comparison), {"output", "ids"}, "case id 39")
                output = comparison["output"]
                self.assertIsInstance(output, str, "case id 40")
                self.assertTrue(output.strip(), "case id 41")
                path = PurePosixPath(output)
                self.assertFalse(path.is_absolute(), "case id 42")
                self.assertNotIn("..", path.parts, "case id 43")
                self.assertEqual(path.suffix, ".json", "case id 44")
                self.assertEqual(path.parts[0], "results", "case id 45")
                self.assertNotIn(output, outputs, "case id 46")
                outputs.add(output)
                identifiers = comparison["ids"]
                self.assertIsInstance(identifiers, list, "case id 47")
                self.assertTrue(identifiers, "case id 48")
                for identifier in identifiers:
                    self.assertIsInstance(identifier, str, "case id 49")
                    self.assertIn(identifier, self.answers, "case id 50")
                self.assertEqual(len(set(identifiers)), len(identifiers), "case id 51")
                covered.update(identifiers)
        self.assertEqual(covered, set(self.answers), "case id 52")

    def test_reference_loader_rejects_duplicate_members_at_every_depth(self):
        for number, source in enumerate((
                '{"f4-001": {}, "f4-001": {}}',
                '{"f4-001": {"expected_answer": "a", "expected_answer": "b"}}'), 1):
            with self.subTest(case=number):
                with self.assertRaisesRegex(ValueError, "case id 1"):
                    json.loads(source, object_pairs_hook=unique_object)

    def test_seed_counts_and_exact_variants(self):
        expected = {"f1-web": [["slop"]], "f2-cli": [["bug", "clean"], ["bug", "clean"]],
                    "f4-research": []}
        for number, fixture in enumerate(FIXTURES, 1):
            with self.subTest(case=number):
                seeded = [task["seeds"] for task in self.catalogs[fixture]["tasks"]
                          if "seeds" in task]
                self.assertEqual(seeded, expected[fixture], "case id 53")


if __name__ == "__main__":
    unittest.main()
