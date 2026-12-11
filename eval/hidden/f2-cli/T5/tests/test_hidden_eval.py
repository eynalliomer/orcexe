"""Hidden acceptance for f2-cli T5 (copied in after the run; fails on the base fixture)."""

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


class HiddenContainsTests(Base):
    def test_filters_in_order_case_sensitively_with_unicode(self):
        path = self.store("other.json", ["Apple pie", "apple", "çay ve şeker", "grape"])
        before = path.read_bytes()
        result = self.run_cli("--file", str(path), "list", "--contains", "pple")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "Apple pie\napple\n")
        self.assertEqual(self.run_cli("--file", str(path), "list", "--contains", "Apple").stdout, "Apple pie\n")
        self.assertEqual(self.run_cli("--file", str(path), "list", "--contains", "şek").stdout, "çay ve şeker\n")
        self.assertEqual(path.read_bytes(), before)

    def test_insertion_order_and_exact_text(self):
        path = self.store("order.json", ["zebra pie", "Apple pie", "pied piper"])
        self.assertEqual(self.run_cli("--file", str(path), "list", "--contains", "pie").stdout,
                         "zebra pie\nApple pie\npied piper\n")
        self.assertEqual(self.run_cli("--file", str(path), "list", "--contains", " pie").stdout,
                         "zebra pie\nApple pie\n")

    def test_empty_filter_matches_all_and_no_match_prints_nothing(self):
        self.store("notes.json", ["a", "b"])
        self.assertEqual(self.run_cli("list", "--contains", "").stdout, "a\nb\n")
        result = self.run_cli("list", "--contains", "zzz")
        self.assertEqual((result.returncode, result.stdout), (0, ""))


if __name__ == "__main__":
    unittest.main()
