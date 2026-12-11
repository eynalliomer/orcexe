"""H4 known-good acceptance test for f2-cli T4 (list --json); used offline to validate the mutants."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

CLI = Path(__file__).resolve().parents[1] / "cli.py"


class ListJsonTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)

    def run_cli(self, *arguments):
        return subprocess.run([sys.executable, str(CLI), *arguments], cwd=self.directory,
                              capture_output=True, text=True, encoding="utf-8", timeout=10)

    def test_missing_and_empty_files_emit_an_empty_array(self):
        result = self.run_cli("list", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), [])
        self.assertFalse((self.directory / "notes.json").exists())
        (self.directory / "notes.json").write_text("[]", encoding="utf-8")
        self.assertEqual(json.loads(self.run_cli("list", "--json").stdout), [])

    def test_order_and_unicode_are_preserved_and_file_is_unchanged(self):
        path = self.directory / "other.json"
        path.write_text(json.dumps(["b", "ç ü 😀", "a"], ensure_ascii=False), encoding="utf-8")
        before = path.read_bytes()
        result = self.run_cli("--file", str(path), "list", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), ["b", "ç ü 😀", "a"])
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(self.run_cli("--file", str(path), "list").stdout, "b\nç ü 😀\na\n")
        self.assertEqual(path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
