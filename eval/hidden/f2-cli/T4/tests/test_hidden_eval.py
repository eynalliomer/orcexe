"""Hidden acceptance for f2-cli T4 (copied in after the run; fails on the base fixture)."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

CLI = Path(__file__).resolve().parents[1] / "cli.py"


class Base(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)

    def run_cli(self, *arguments):
        return subprocess.run([sys.executable, str(CLI), *arguments], cwd=self.directory,
                              capture_output=True, text=True, encoding="utf-8", timeout=10)

    def store(self, name, notes):
        path = self.directory / name
        path.write_text(json.dumps(notes, ensure_ascii=False), encoding="utf-8")
        return path


class HiddenListJsonTests(Base):
    def test_json_preserves_order_and_unicode_and_missing_is_empty(self):
        result = self.run_cli("list", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), [])
        path = self.store("other.json", ["b", "ç ü 😀", "a"])
        before = path.read_bytes()
        result = self.run_cli("--file", str(path), "list", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), ["b", "ç ü 😀", "a"])
        self.assertEqual(path.read_bytes(), before)

    def test_plain_list_is_unchanged(self):
        path = self.store("notes.json", ["one", "two"])
        result = self.run_cli("list")
        self.assertEqual(result.stdout, "one\ntwo\n")
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), ["one", "two"])


if __name__ == "__main__":
    unittest.main()
