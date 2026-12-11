"""H4 known-good acceptance test for f2-cli T1 (remove); used offline to validate the mutants."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

CLI = Path(__file__).resolve().parents[1] / "cli.py"


class RemoveTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data = Path(directory.name) / "notes.json"

    def run_cli(self, *arguments):
        return subprocess.run([sys.executable, str(CLI), "--file", str(self.data), *arguments],
                              capture_output=True, text=True, encoding="utf-8", timeout=10)

    def test_each_position_removes_exactly_that_note_with_duplicates(self):
        notes = ["a", "b", "a", "c"]
        for position in range(1, len(notes) + 1):
            with self.subTest(position=position):
                self.data.write_text(json.dumps(notes), encoding="utf-8")
                result = self.run_cli("remove", str(position))
                self.assertEqual(result.returncode, 0, result.stderr)
                expected = notes[:position - 1] + notes[position:]
                self.assertEqual(json.loads(self.data.read_text(encoding="utf-8")), expected)

    def test_invalid_positions_fail_without_changing_the_file(self):
        for position in ("0", "-1", "-4", "5", "x", "1.5"):
            with self.subTest(position=position):
                self.data.write_text(json.dumps(["a", "b", "a", "c"]), encoding="utf-8")
                before = self.data.read_bytes()
                result = self.run_cli("remove", "--", position)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("Traceback", result.stderr)
                self.assertTrue(result.stderr.strip(), "the reason belongs on stderr")
                self.assertEqual(result.stdout, "")
                self.assertEqual(self.data.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
