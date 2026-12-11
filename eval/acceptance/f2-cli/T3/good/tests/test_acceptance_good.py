"""H4 known-good acceptance test for f2-cli T3 (count); used offline to validate the mutants."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

CLI = Path(__file__).resolve().parents[1] / "cli.py"


class CountTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)

    def run_cli(self, *arguments):
        return subprocess.run([sys.executable, str(CLI), *arguments], cwd=self.directory,
                              capture_output=True, text=True, encoding="utf-8", timeout=10)

    def test_missing_and_empty_files_count_zero_without_writing(self):
        result = self.run_cli("count")
        self.assertEqual((result.returncode, result.stdout), (0, "0\n"), result.stderr)
        self.assertFalse((self.directory / "notes.json").exists())
        (self.directory / "notes.json").write_text("[]", encoding="utf-8")
        self.assertEqual(self.run_cli("count").stdout, "0\n")
        self.assertEqual((self.directory / "notes.json").read_text(encoding="utf-8"), "[]")

    def test_counts_duplicates_respects_file_and_never_writes(self):
        other = self.directory / "other.json"
        other.write_text(json.dumps(["a", "a", "", "  ", "b"]), encoding="utf-8")
        before = other.read_bytes()
        result = self.run_cli("--file", str(other), "count")
        self.assertEqual((result.returncode, result.stdout), (0, "5\n"), result.stderr)
        self.assertEqual(other.read_bytes(), before)
        self.assertFalse((self.directory / "notes.json").exists())

    def test_invalid_data_still_fails(self):
        for contents in ("{}", '["a", 3]', "not json"):
            with self.subTest(contents=contents):
                (self.directory / "notes.json").write_text(contents, encoding="utf-8")
                result = self.run_cli("count")
                self.assertEqual(result.returncode, 2)
                self.assertNotIn("Traceback", result.stderr)


if __name__ == "__main__":
    unittest.main()
