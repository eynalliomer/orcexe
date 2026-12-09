"""Hidden acceptance files exist, are copied by the harness, and are red on the base fixture."""

import importlib.util
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest import mock  # noqa: F401  (unittest.mock attribute)

from orcexe.miniyaml import load_path

ROOT = Path(__file__).resolve().parents[2]
EVAL = ROOT / "eval"
SPEC = importlib.util.spec_from_file_location("run_eval_hidden", EVAL / "run_eval.py")
HARNESS = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(HARNESS)


def hidden_tasks():
    for catalog in sorted((EVAL / "tasks").glob("*.yaml")):
        data = load_path(catalog)
        for task in data["tasks"]:
            if task["acceptance"].get("hidden"):
                yield data["fixture"], task


class HiddenAcceptanceTests(unittest.TestCase):
    def test_hidden_tasks_parse_and_fail_on_the_base_fixture(self):
        found = list(hidden_tasks())
        self.assertGreaterEqual(len(found), 3)
        for fixture, task in found:
            with self.subTest(fixture=fixture, task=task["id"]):
                if task["acceptance"]["argv"][0] == "node" and shutil.which("node") is None:
                    continue  # node fixtures are checked where node exists
                args = HARNESS.parse_args(["--fixture", fixture, "--task", task["id"],
                                           "--executor", "codex"])
                self.assertEqual(args.hidden, task["acceptance"]["hidden"])
                with tempfile.TemporaryDirectory() as raw:
                    repo = Path(raw) / "repo"
                    shutil.copytree(EVAL / "fixtures" / fixture, repo)
                    self.assertTrue(HARNESS.run_acceptance(repo, task, None, None),
                                    "fixture's own tests must pass on the base")
                    HARNESS.copy_hidden(repo, fixture, task["id"], args.hidden)
                    self.assertFalse(HARNESS.run_acceptance(repo, task, None, None),
                                     "hidden acceptance must be red on the base")

    def test_missing_research_output_is_rejected_not_an_error(self):
        task = dict(acceptance=dict(compare_answers=dict(output="results/none.json", ids=["f4-005"])))
        with tempfile.TemporaryDirectory() as raw:
            self.assertFalse(HARNESS.run_acceptance(Path(raw), task, None, {"f4-005": {}}))

    def test_unsafe_or_missing_hidden_paths_are_rejected(self):
        task = dict(id="T9", acceptance=dict(argv=["python3"], hidden=["../x.py"]))
        with self.assertRaises(SystemExit), unittest.mock.patch("sys.stderr"), \
                unittest.mock.patch.object(HARNESS, "load_path",
                                           return_value=dict(fixture="f2-cli", tasks=[task])):
            HARNESS.parse_args(["--fixture", "f2-cli", "--task", "T9", "--executor", "codex"])


if __name__ == "__main__":
    unittest.main()
