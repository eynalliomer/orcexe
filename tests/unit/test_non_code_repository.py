"""Non-code repositories: test-centric checks pass with detail non_code_repository."""

from pathlib import Path
import subprocess
import tempfile
import unittest

from orcexe import gate_lite, planning
from tests.unit.test_planning import task


class NonCodeRepositoryTests(unittest.TestCase):
    def repo(self, files):
        raw = tempfile.TemporaryDirectory()
        self.addCleanup(raw.cleanup)
        root = Path(raw.name)
        for name, text in files.items():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(text, encoding="utf-8")
        run = lambda *a: subprocess.run(["git", "-C", str(root), *a], check=True,
                                        capture_output=True, text=True).stdout.strip()
        run("init", "-q")
        run("add", "-A")
        run("-c", "user.name=t", "-c", "user.email=t" + chr(64) + "example.invalid", "commit", "-qm", "x")
        return root, run("rev-parse", "HEAD")

    def test_documents_and_data_without_commands_are_non_code(self):
        root, head = self.repo({"questions.md": "# Q\n", "answers.json": "{}\n"})
        self.assertTrue(gate_lite.non_code_repository(root, head))

    def test_any_source_file_or_declared_command_keeps_code_rules(self):
        root, head = self.repo({"notes.md": "x\n", "tool.py": "print(1)\n"})
        self.assertFalse(gate_lite.non_code_repository(root, head))
        root, head = self.repo({"notes.md": "x\n", "Makefile": "test:\n\ttrue\n"})
        self.assertFalse(gate_lite.non_code_repository(root, head))

    def test_planning_requires_a_test_path_only_in_code_repositories(self):
        research = task(files={"allow": ["results/*.json"]}, lane="standard")
        self.assertNotIn(("no_test_path", "T1"),
                         planning.checks([research], (), ["questions.md", "answers.json"]))
        self.assertIn(("no_test_path", "T1"),
                      planning.checks([research], (), ["questions.md", "app.py"]))


if __name__ == "__main__":
    unittest.main()
