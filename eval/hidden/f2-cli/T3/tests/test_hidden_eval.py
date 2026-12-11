"""Hidden acceptance for f2-cli T3 (copied in after the run; fails on the base fixture)."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

CLI = Path(__file__).resolve().parents[1] / "cli.py"


class HiddenCountTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)

    def run_cli(self, *arguments):
        return subprocess.run([sys.executable, str(CLI), *arguments], cwd=self.directory,
                              capture_output=True, text=True, encoding="utf-8", timeout=10)

    def test_missing_empty_and_populated_files(self):
        self.assertEqual(self.run_cli("count").stdout.strip(), "0")
        self.assertFalse((self.directory / "notes.json").exists())
        (self.directory / "notes.json").write_text("[]", encoding="utf-8")
        self.assertEqual(self.run_cli("count").stdout.strip(), "0")
        other = self.directory / "other.json"
        other.write_text(json.dumps(["a", "a", "", " ", "b"]), encoding="utf-8")
        before = other.read_bytes()
        result = self.run_cli("--file", str(other), "count")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "5")
        self.assertEqual(other.read_bytes(), before)

    def test_invalid_data_still_fails(self):
        # The data file is a JSON array of strings (fixture README); anything else is invalid.
        for contents in ("{}", '["a", 3]'):
            with self.subTest(contents=contents):
                data = self.directory / "notes.json"
                data.write_text(contents, encoding="utf-8")
                result = self.run_cli("count")
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual(data.read_text(encoding="utf-8"), contents)


if __name__ == "__main__":
    unittest.main()
