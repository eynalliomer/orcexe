"""Hidden acceptance for f2-cli T1 (copied in after the run; fails on the base fixture)."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

CLI = Path(__file__).resolve().parents[1] / "cli.py"


class HiddenRemoveTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data = Path(directory.name) / "notes.json"

    def run_cli(self, *arguments):
        return subprocess.run([sys.executable, str(CLI), "--file", str(self.data), *arguments],
                              capture_output=True, text=True, encoding="utf-8", timeout=10)

    def store(self, notes):
        self.data.write_text(json.dumps(notes), encoding="utf-8")

    def notes(self):
        return json.loads(self.data.read_text(encoding="utf-8"))

    def test_remove_first_middle_and_last_preserves_order(self):
        for position, expected in (("1", ["b", "a", "c"]), ("2", ["a", "a", "c"]), ("3", ["a", "b", "c"]), ("4", ["a", "b", "a"])):
            with self.subTest(position=position):
                self.store(["a", "b", "a", "c"])
                result = self.run_cli("remove", position)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.notes(), expected)

    def test_invalid_positions_fail_and_leave_file_unchanged(self):
        for position in ("0", "-1", "5", "x", "1.5"):
            with self.subTest(position=position):
                self.store(["a", "b", "a", "c"])
                before = self.data.read_bytes()
                result = self.run_cli("remove", "--", position) if position.startswith("-") \
                    else self.run_cli("remove", position)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual(self.data.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
