"""H4 known-good acceptance test for f2-cli T5 (list --contains); used offline to validate the mutants."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

CLI = Path(__file__).resolve().parents[1] / "cli.py"


class ContainsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.path = self.directory / "other.json"
        self.path.write_text(json.dumps(["zebra pie", "Apple pie", "apple", "pied piper", "çay ve şeker"],
                                        ensure_ascii=False), encoding="utf-8")

    def run_cli(self, *arguments):
        return subprocess.run([sys.executable, str(CLI), "--file", str(self.path), *arguments],
                              cwd=self.directory, capture_output=True, text=True,
                              encoding="utf-8", timeout=10)

    def test_substring_case_sensitive_in_insertion_order(self):
        before = self.path.read_bytes()
        result = self.run_cli("list", "--contains", "pie")
        self.assertEqual((result.returncode, result.stdout), (0, "zebra pie\nApple pie\npied piper\n"), result.stderr)
        self.assertEqual(self.run_cli("list", "--contains", " pie").stdout, "zebra pie\nApple pie\n")
        self.assertEqual(self.run_cli("list", "--contains", "Apple").stdout, "Apple pie\n")
        self.assertEqual(self.run_cli("list", "--contains", "şek").stdout, "çay ve şeker\n")
        self.assertEqual(self.path.read_bytes(), before)

    def test_empty_filter_matches_all_and_no_match_prints_nothing(self):
        self.assertEqual(self.run_cli("list", "--contains", "").stdout,
                         "zebra pie\nApple pie\napple\npied piper\nçay ve şeker\n")
        result = self.run_cli("list", "--contains", "zzz")
        self.assertEqual((result.returncode, result.stdout), (0, ""))


if __name__ == "__main__":
    unittest.main()
