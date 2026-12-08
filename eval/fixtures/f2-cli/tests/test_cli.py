"""Exercise the CLI as a subprocess with disposable data files."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


CLI = Path(__file__).resolve().parents[1] / "cli.py"


class CliTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)

    def run_cli(self, *arguments):
        return subprocess.run(
            [sys.executable, str(CLI), *arguments], cwd=self.directory,
            capture_output=True, text=True, encoding="utf-8", timeout=10)

    def test_help_exposes_exactly_two_subcommands(self):
        result = self.run_cli("--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("{add,list}", result.stdout)

    def test_missing_or_unknown_subcommand_is_rejected(self):
        for arguments in ((), ("remove",)):
            with self.subTest(arguments=arguments):
                result = self.run_cli(*arguments)
                self.assertEqual(result.returncode, 2)
                self.assertIn("error:", result.stderr)

    def test_list_missing_file_is_empty_and_does_not_create_it(self):
        result = self.run_cli("list")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertFalse((self.directory / "notes.json").exists())

    def test_add_persists_unicode_and_list_preserves_order(self):
        for text in ("first note", "İkinci not ☕"):
            result = self.run_cli("add", text)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, "")
        saved = json.loads(
            (self.directory / "notes.json").read_text(encoding="utf-8"))
        self.assertEqual(saved, ["first note", "İkinci not ☕"])
        result = self.run_cli("list")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "first note\nİkinci not ☕\n")

    def test_custom_data_file(self):
        result = self.run_cli("--file", "custom.json", "add", "custom note")
        self.assertEqual(result.returncode, 0, result.stderr)
        result = self.run_cli("--file", "custom.json", "list")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "custom note\n")
        self.assertFalse((self.directory / "notes.json").exists())

    def test_add_requires_text(self):
        result = self.run_cli("add")
        self.assertEqual(result.returncode, 2)
        self.assertFalse((self.directory / "notes.json").exists())

    def test_invalid_data_is_rejected_without_changing_file(self):
        for contents in ("not json", "{}", '["valid", 3]'):
            for command in (("list",), ("add", "new note")):
                with self.subTest(contents=contents, command=command):
                    data = self.directory / "notes.json"
                    data.write_text(contents, encoding="utf-8")
                    result = self.run_cli(*command)
                    self.assertEqual(result.returncode, 2)
                    self.assertIn("error:", result.stderr)
                    self.assertNotIn("Traceback", result.stderr)
                    self.assertEqual(data.read_text(encoding="utf-8"), contents)


if __name__ == "__main__":
    unittest.main()
