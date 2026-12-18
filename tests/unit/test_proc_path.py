"""Bare POSIX commands must not search cwd or relative PATH entries."""

import errno
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

from tests.unit._timing import run_when_ready, scaled


SOURCE = Path(__file__).resolve().parents[2] / "plugins" / "orcexe" / "src"
sys.path.insert(0, str(SOURCE))

from orcexe import proc


class ProcPathTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.cwd = self.directory / "cwd"
        self.cwd.mkdir()
        self.relative = self.cwd / "rel"
        self.relative.mkdir()
        self.absolute = self.directory / "bin"
        self.absolute.mkdir()
        self.program = "orcexe-path-probe"
        patcher = mock.patch.object(proc, "_is_windows", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def executable(self, directory, marker):
        path = directory / self.program
        path.write_text(
            '#!/bin/sh\nprintf "%s\\n" "' + marker + '"\n: > "' + marker + '"\n',
            encoding="utf-8",
        )
        path.chmod(0o755)
        return str(path)

    def run_program(self, argv, env, **options):
        return proc.run(argv, cwd=str(self.cwd), env=env,
                        timeout_s=scaled(4), stall_s=scaled(2),
                        kill_grace_s=scaled(0.15), **options)

    def test_only_absolute_path_entry_runs_despite_planted_programs(self):
        self.executable(self.cwd, "cwd-marker")
        self.executable(self.relative, "relative-marker")
        self.executable(self.absolute, "absolute-marker")
        later = self.directory / "later"
        later.mkdir()
        self.executable(later, "later-marker")
        env = {"PATH": os.pathsep.join(["", ".", "rel", str(self.absolute), str(later)])}
        argv = [self.program, "argument"]
        lines = []

        result = self.run_program(argv, env, on_line=lines.append)

        self.assertEqual((result.status, result.returncode), ("exited", 0))
        self.assertEqual(lines, ["absolute-marker"])
        self.assertTrue((self.cwd / "absolute-marker").is_file())
        for marker in ("cwd-marker", "relative-marker", "later-marker"):
            self.assertFalse((self.cwd / marker).exists())
        self.assertEqual(argv, [self.program, "argument"])

    def test_not_found_raises_enoent_and_run_reports_spawn_error(self):
        self.executable(self.cwd, "cwd-marker")
        self.executable(self.relative, "relative-marker")
        env = {"PATH": os.pathsep.join(["", ".", "rel", str(self.absolute)])}
        argv = [self.program]
        with self.assertRaises(FileNotFoundError) as raised:
            proc._resolve_program(argv, env)
        self.assertEqual(raised.exception.errno, errno.ENOENT)
        self.assertEqual(raised.exception.filename, self.program)

        with mock.patch.object(proc.subprocess, "Popen") as popen:
            result = self.run_program(argv, env)
        popen.assert_not_called()
        self.assertEqual(result.status, "spawn_error")
        self.assertIsNone(result.returncode)
        self.assertEqual(result.error, str(raised.exception))
        self.assertEqual((result.stdout_lines, result.stdout_bytes), (0, 0))
        self.assertFalse(result.tree_killed)
        self.assertFalse((self.cwd / "cwd-marker").exists())
        self.assertFalse((self.cwd / "relative-marker").exists())
        self.assertEqual(argv, [self.program])

    def test_missing_path_uses_os_defpath_instead_of_parent_environment(self):
        self.executable(self.relative, "parent-marker")
        self.executable(self.absolute, "default-marker")
        env = {}
        lines = []
        with mock.patch.object(os, "defpath", str(self.absolute)), \
                mock.patch.dict(os.environ, {"PATH": str(self.relative)}):
            result = self.run_program([self.program], env, on_line=lines.append)
        self.assertEqual((result.status, result.returncode), ("exited", 0))
        self.assertEqual(lines, ["default-marker"])
        self.assertEqual(env, {})
        self.assertFalse((self.cwd / "parent-marker").exists())

    def test_empty_path_does_not_fall_back_to_os_defpath(self):
        self.executable(self.absolute, "default-marker")
        with mock.patch.object(os, "defpath", str(self.absolute)):
            result = self.run_program([self.program], {"PATH": ""})
        self.assertEqual(result.status, "spawn_error")
        self.assertFalse((self.cwd / "default-marker").exists())

    def test_skips_directories_and_non_executable_regular_files(self):
        directory_entry = self.directory / "directory-entry"
        directory_entry.mkdir()
        (directory_entry / self.program).mkdir()
        non_executable_entry = self.directory / "non-executable-entry"
        non_executable_entry.mkdir()
        non_executable = Path(self.executable(non_executable_entry, "non-executable-marker"))
        non_executable.chmod(0o644)
        expected = self.executable(self.absolute, "executable-marker")
        env = {"PATH": os.pathsep.join(map(str, [directory_entry, non_executable_entry,
                                                self.absolute]))}
        self.assertEqual(proc._resolve_program([self.program], env), [expected])
        lines = []
        result = self.run_program([self.program], env, on_line=lines.append)
        self.assertEqual((result.status, result.returncode), ("exited", 0))
        self.assertEqual(lines, ["executable-marker"])
        self.assertFalse((self.cwd / "non-executable-marker").exists())

    def test_resolved_argv_is_a_copy_with_arguments_preserved(self):
        expected = self.executable(self.absolute, "absolute-marker")
        argv = [self.program, "--option", "argument with spaces"]
        resolved = proc._resolve_program(argv, {"PATH": str(self.absolute)})
        self.assertEqual(resolved, [expected, "--option", "argument with spaces"])
        self.assertIsNot(resolved, argv)
        self.assertTrue(os.path.isabs(resolved[0]))
        self.assertEqual(argv, [self.program, "--option", "argument with spaces"])

    def test_separator_containing_programs_pass_through_as_copies(self):
        for program in ("./" + self.program, "rel/" + self.program,
                        str(self.absolute / self.program)):
            with self.subTest(program=program):
                argv = [program, "argument"]
                resolved = proc._resolve_program(argv, {"PATH": ""})
                self.assertEqual(resolved, argv)
                self.assertIsNot(resolved, argv)
        self.executable(self.relative, "relative-marker")
        result = self.run_program(["rel/" + self.program], {"PATH": ""})
        self.assertEqual((result.status, result.returncode), ("exited", 0))
        self.assertTrue((self.cwd / "relative-marker").is_file())

    def test_alternate_separator_passes_through(self):
        argv = ["rel\\" + self.program, "argument"]
        with mock.patch.object(os, "altsep", "\\"):
            resolved = proc._resolve_program(argv, {"PATH": ""})
        self.assertEqual(resolved, argv)
        self.assertIsNot(resolved, argv)

    def test_windows_passes_through_without_searching(self):
        with mock.patch.object(proc, "_is_windows", return_value=True), \
                mock.patch.object(os.path, "isfile") as isfile, \
                mock.patch.object(os, "access") as access:
            for program in (self.program, "rel/" + self.program, "C:\\probe.exe"):
                with self.subTest(program=program):
                    argv = [program, "argument"]
                    resolved = proc._resolve_program(argv, {"PATH": ""})
                    self.assertEqual(resolved, argv)
                    self.assertIsNot(resolved, argv)
            isfile.assert_not_called()
            access.assert_not_called()

    def test_timing_helper_resolves_child_but_preserves_runner_argv(self):
        self.executable(self.cwd, "cwd-marker")
        self.executable(self.absolute, "ready")
        argv = [self.program]
        lines = []

        def runner(original, **options):
            self.assertIs(original, argv)
            self.assertEqual(original, [self.program])
            return proc.run(original, **options)

        result = run_when_ready(
            runner, argv, (self.cwd / "ready").exists, self.addCleanup,
            cwd=str(self.cwd), env={"PATH": os.pathsep.join(["", str(self.absolute)])},
            timeout_s=scaled(4), stall_s=scaled(2), kill_grace_s=scaled(0.15),
            on_line=lines.append,
        )
        self.assertEqual((result.status, result.returncode), ("exited", 0))
        self.assertEqual(lines, ["ready"])
        self.assertFalse((self.cwd / "cwd-marker").exists())


if __name__ == "__main__":
    unittest.main()
