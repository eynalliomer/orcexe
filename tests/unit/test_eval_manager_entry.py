import importlib.util
import io
from contextlib import redirect_stderr
from pathlib import Path
import unittest
from unittest import mock

from orcexe import route

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("manager_entry", ROOT / "eval" / "manager_entry.py")
ENTRY = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ENTRY)


class ManagerEntryTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(route.set_evaluation_manager, None)
        # The fixture-tree check has its own test (test_eval_manager_probe); pass it here.
        for name, value in (("fixture_trees", {"T"}), ("_tree", "T")):
            patcher = mock.patch.object(ENTRY, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_sets_the_manager_in_process_and_runs_the_command(self):
        seen = []
        with mock.patch.object(ENTRY.cli, "main", side_effect=lambda argv: seen.append(
                (argv, route.forced_manager())) or 0):
            self.assertEqual(ENTRY.main(["codex/gpt-6.1-sol", "map", "--full", "--json"]), 0)
        self.assertEqual(seen, [(["map", "--full", "--json"], ("codex", "gpt-6.1-sol"))])

    def test_refuses_other_commands_and_unmeasured_managers_without_running(self):
        for argv in ([], ["codex/gpt-6.1-sol"], ["codex/gpt-6.1-sol", "task"],
                     ["codex/gpt-6.1-sol", "map", "--tool", "claude-code"],
                     ["codex/gpt-6.1-sol", "plan", "--model", "x"],
                     # Review 2026-12-11: '=' and abbreviated spellings bypassed the checks.
                     ["codex/gpt-6.1-sol", "map", "--repo=/elsewhere"],
                     ["codex/gpt-6.1-sol", "map", "--rep", "/elsewhere"],
                     ["codex/gpt-6.1-sol", "map", "--tool=claude-code"],
                     ["codex/gpt-6.1-sol", "plan", "--mod", "x"],
                     ["cursor/composer-2.5", "map"], ["codex/-m", "plan"]):
            with self.subTest(argv=argv), mock.patch.object(ENTRY.cli, "main") as run, \
                    redirect_stderr(io.StringIO()) as error:
                self.assertEqual(ENTRY.main(argv), 2)
                run.assert_not_called()
                self.assertTrue(error.getvalue())
                self.assertIsNone(route.forced_manager())


if __name__ == "__main__":
    unittest.main()
