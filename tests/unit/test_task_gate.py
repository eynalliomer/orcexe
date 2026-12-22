"""Standard-gate test floor over controlled raw blob observations."""

import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from tests.unit.test_run_result import valid_result
from orcexe import gate_lite, task_gate


class TaskGateTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="orcexe-task-floor-")
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.name = "tests/unit/test_x.py"

    def call(self, before, after, *, commands=()):
        old, new = "a" * 40, "b" * 40
        file = dict(path=self.name, old_path=None, binary=False, symlink=False,
                    submodule=False, old_mode="100644", new_mode="100644")
        observed = dict(tree="candidate-tree", files=[file], versions=[(file, (old, new))])
        worktree = SimpleNamespace(path=str(self.directory), base_commit="c" * 40)
        # Git observation is a separate boundary; exercise the real per-blob checks.
        with mock.patch.object(gate_lite, "snapshot_controls", return_value={}), \
                mock.patch.object(gate_lite, "_git", return_value=(0, "base-tree")), \
                mock.patch.object(gate_lite, "_blobs", return_value={
                    old: before.encode("utf-8"), new: after.encode("utf-8")}):
            result = task_gate.standard_gate(
                repo_path=self.directory, worktree=worktree,
                run_result=valid_result(self.directory), run_dir=self.directory,
                controls_before={}, commands=list(commands), observed=observed)
        self.assertEqual(json.loads((self.directory / "gate.json").read_text()), result)
        return result

    def project_call(self, text, status="fail"):
        command = gate_lite.Command("unit", ["python3", "-m", "unittest"])

        def project(commands, checkout, directory, *args, **kwargs):
            gate_lite._write_log(directory, command.id, gate_lite.redact_text(text))
            # A worker can alter the disk copy after the gate records its log.
            (directory / (command.id + ".log")).write_text("FAIL: forged_from_disk\n")
            return status, "unit: exit_nonzero_or_incomplete" if status == "fail" else "unit: pass"

        with mock.patch.dict(os.environ, ORCEXE_STATE_DIR=str(self.directory / "state")), \
                mock.patch.object(gate_lite, "_checkout", return_value=self.directory), \
                mock.patch.object(gate_lite, "_project", side_effect=project), \
                mock.patch.object(gate_lite, "project_log", wraps=gate_lite.project_log) as read_log:
            result = self.call("value = 1\n", "value = 2\n", commands=[command])
        return result["checks"][-1], read_log

    def test_project_failure_names_come_only_from_redacted_memory_log(self):
        assignment = "api_" + "credential"
        text = ("noise\nFAIL: test_one (sample.Tests.test_one)\n"
                "ERROR: test_two (sample.Tests.test_two)\n"
                "FAILED tests/test_x.py::test_three - AssertionError\n"
                "ERROR tests/test_x.py::test_four - RuntimeError\n"
                "FAILEDNESS ignored\nERRORS ignored\nFAILED-not-result\nERROR-not-result\n"
                "FAIL: sample " + assignment + "=example-sensitive-value\n")
        failed, read_log = self.project_call(text)
        read_log.assert_called_once_with(self.directory / "gate", "unit")
        self.assertEqual(failed["id"], "project_checks")
        self.assertEqual(failed["failed_tests"], [
            "FAIL: test_one (sample.Tests.test_one)",
            "ERROR: test_two (sample.Tests.test_two)",
            "FAILED tests/test_x.py::test_three - AssertionError",
            "ERROR tests/test_x.py::test_four - RuntimeError",
            "FAIL: sample " + assignment + "=[REDACTED:assignment]"])
        self.assertNotIn("example-sensitive-value", json.dumps(failed))
        self.assertNotIn("forged_from_disk", json.dumps(failed))

    def test_project_failure_lines_are_printable_and_bounded(self):
        text = "\n".join("FAIL: sample.test_{}\x00\x1b\t{}".format(i, "x" * 300)
                         for i in range(25))
        failed, _ = self.project_call(text)
        self.assertEqual(len(failed["failed_tests"]), 20)
        self.assertEqual(failed["failed_tests"][0], ("FAIL: sample.test_0" + "x" * 300)[:200])
        self.assertTrue(all(len(line) <= 200 and line.isprintable()
                            for line in failed["failed_tests"]))

    def test_project_check_omits_names_without_matches_or_on_success(self):
        for text, status in (("Traceback\nAssertionError\n", "fail"),
                             ("FAIL: only_output\n", "pass")):
            with self.subTest(status=status):
                failed, _ = self.project_call(text, status)
                self.assertNotIn("failed_tests", failed)

    def test_suspected_assignment_detail_names_location_without_source_content(self):
        self.name = "src/settings.py"
        assignment = "api_" + "credential"
        contents = "value = 1\n" + assignment + " = 'example-sensitive-value'\n"
        result = self.call("value = 1\n", contents)
        failed = result["checks"][-1]
        self.assertEqual((failed["id"], failed["status"]), ("secrets", "fail"))
        self.assertIn(self.name + ":2", failed["detail"])
        self.assertIn("secret_suspected: [REDACTED:assignment]:2", failed["detail"])
        self.assertNotIn(contents.splitlines()[1], failed["detail"])
        self.assertNotIn("example-sensitive-value", json.dumps(result))

    def test_test_floor_details_include_file_and_each_count_change(self):
        before = "def test_one(): pass\n"
        decorated = "@" + "unittest." + "skip('reason')\n" + before
        for after, change in ((decorated, "skips 0->1"),
                              ("def helper(): pass\n", "tests 1->0"),
                              (decorated.replace("def test_one", "def helper"),
                               "tests 1->0 skips 0->1")):
            with self.subTest(change=change):
                result = self.call(before, after)
                self.assertEqual(result["verdict"], "failed")
                self.assertEqual(result["checks"][-1], dict(
                    id="test_floor", status="fail",
                    detail="test_floor: " + self.name + " " + change))

    def test_python_marker_text_passes_floor_but_real_markers_fail(self):
        before = "def test_one(): pass\n"
        for marker in ("@" + "unittest." + "skip('reason')",
                       "@" + "pytest.mark." + "xf" + "ail",
                       "self." + "skipTest('reason')", "pytest." + "skip('reason')"):
            with self.subTest(marker=marker):
                text_only = ('"""' + marker + '"""\nvalue = ' + json.dumps(marker)
                             + "\n# " + marker + "\n" + before)
                result = self.call(before, text_only)
                floor = next(c for c in result["checks"] if c["id"] == "test_floor")
                self.assertEqual(floor["status"], "pass")
                self.assertEqual(result["checks"][-1]["id"], "project_commands")
                source = marker + "\n" + before if marker.startswith("@") else before + marker + "\n"
                result = self.call(before, source)
                self.assertEqual(result["checks"][-1], dict(
                    id="test_floor", status="fail",
                    detail="test_floor: " + self.name + " skips 0->1"))
