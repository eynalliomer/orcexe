"""Validate F2 imports and run its standalone tests only in a temp copy."""

import ast
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


FIXTURE = Path(__file__).resolve().parents[2] / "eval" / "fixtures" / "f2-cli"
# An explicit stdlib allowlist also works on Python 3.9, which has no
# sys.stdlib_module_names. The fixture does not need any local imports.
STDLIB_IMPORTS = {"argparse", "json", "pathlib", "subprocess", "sys",
                  "tempfile", "unittest"}


class F2CliFixtureTests(unittest.TestCase):
    def test_fixture_imports_only_standard_library_modules(self):
        sources = sorted(FIXTURE.rglob("*.py"))
        self.assertIn(FIXTURE / "cli.py", sources)
        self.assertIn(FIXTURE / "tests" / "test_cli.py", sources)
        for source in sources:
            tree = ast.parse(source.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    modules = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    self.assertEqual(node.level, 0, str(source))
                    modules = [node.module or ""]
                else:
                    continue
                for module in modules:
                    with self.subTest(source=source.name, module=module):
                        self.assertIn(module.split(".")[0], STDLIB_IMPORTS)

    def test_fixture_unittest_suite_passes_in_temp_copy(self):
        with tempfile.TemporaryDirectory() as directory:
            copied = Path(directory) / "f2-cli"
            shutil.copytree(FIXTURE, copied)
            result = subprocess.run(
                [sys.executable, "-m", "unittest"], cwd=copied,
                capture_output=True, text=True, timeout=30)
            output = result.stdout + result.stderr
            self.assertEqual(result.returncode, 0, output)
            self.assertRegex(output, r"Ran [1-9][0-9]* tests? in")
            self.assertNotIn("skipped=", output)


if __name__ == "__main__":
    unittest.main()
