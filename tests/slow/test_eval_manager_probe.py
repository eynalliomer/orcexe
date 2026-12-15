"""Manager probe checks that read this repository's own git history; enable with --slow
or ORCEXE_SLOW_TESTS=1.

A gate checkout is a plain file tree without .git, so the default suite cannot extract
the probe's commit (tests.unit.test_default_suite_no_git). The offline catalog, scoring
and argument checks stay in tests.unit.test_eval_manager_probe.
"""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from tests.unit.test_eval_manager_probe import ENTRY, PROBE, ROOT


class SlowManagerProbeTests(unittest.TestCase):
    def test_every_expected_path_exists_at_the_commit(self):
        goals = PROBE.load_goals()
        for goal in goals["goals"]:
            for path in goal["expected_paths"]:
                listed = subprocess.run(["git", "-C", str(ROOT), "cat-file", "-e",
                                         goals["commit"] + ":" + path], capture_output=True)
                self.assertEqual(listed.returncode, 0, path)

    def test_extracted_commit_gets_the_same_head_every_time(self):
        heads = []
        for _ in range(2):
            with tempfile.TemporaryDirectory() as directory:
                repo, _, head = PROBE.prepare_repo(Path(directory), PROBE.load_checklist()["commit"])
                self.assertTrue((repo / "plugins/orcexe/src/orcexe/slop.py").is_file())
                heads.append(head)
        self.assertEqual(heads[0], heads[1])

    def test_entry_runs_on_the_extracted_fixture_tree(self):
        with tempfile.TemporaryDirectory() as directory:
            repo, _, _ = PROBE.prepare_repo(Path(directory), PROBE.load_checklist()["commit"])
            with mock.patch.object(ENTRY.cli, "main", return_value=0) as run, \
                    mock.patch.object(ENTRY.route, "set_evaluation_manager"):
                self.assertEqual(ENTRY.main(["codex/gpt-6.1-sol", "map", "--repo", str(repo), "--json"]), 0)
            run.assert_called_once_with(["map", "--repo", str(repo), "--json"])


def load_tests(loader, standard_tests, pattern):
    if os.environ.get("ORCEXE_SLOW_TESTS") != "1":
        return unittest.TestSuite()
    return loader.loadTestsFromTestCase(SlowManagerProbeTests)
