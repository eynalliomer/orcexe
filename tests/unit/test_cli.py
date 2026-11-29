"""Exercise CLI behavior through its public entry points."""

import json
import io
import os
import shutil
from contextlib import redirect_stdout
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[2]
PLUGIN = ROOT / "plugins" / "orcexe"
LAUNCHER = PLUGIN / "bin" / "orcexe"

from orcexe import exitcodes, gitutil


class CliTests(unittest.TestCase):
    def test_task_and_plan_load_max_parsing(self):
        from orcexe import cli
        commands = ((['task', '--plan', 'p', '--task', 'T1'], 'orcexe.task.task_command'),
                    (['plan', '--run', 'p'], 'orcexe.planrun.run_command'),
                    (['plan', '--run', 'p', '--resume'], 'orcexe.planrun.run_command'))
        for arguments, target in commands:
            for option, expected in (([], None), (['--load-max', '0'], 0), (['--load-max', '2.5'], 2.5)):
                with self.subTest(arguments=arguments, option=option), mock.patch(target, return_value=0) as run:
                    self.assertEqual(cli.main(arguments + option), 0)
                    self.assertEqual(run.call_args.args[0].load_max, expected)
            for invalid in ('-1', 'nan', 'inf', 'bad'):
                with self.subTest(arguments=arguments, invalid=invalid), \
                        mock.patch('sys.stderr', new_callable=io.StringIO), self.assertRaises(SystemExit) as error:
                    cli.main(arguments + ['--load-max', invalid])
                self.assertEqual(error.exception.code, 2)
        with mock.patch('sys.stderr', new_callable=io.StringIO), self.assertRaises(SystemExit) as error:
            cli.main(['plan', '--goal', 'example', '--load-max', '5'])
        self.assertEqual(error.exception.code, 2)

    def test_run_parsing_defaults_and_overrides(self):
        from orcexe import cli
        required = ["run", "--tool", "codex", "--model", "model", "--effort", "low",
                    "--brief", "brief.md", "--workdir", "/work"]
        with mock.patch("orcexe.run.run_command", return_value=2) as command:
            self.assertEqual(cli.main(required), 2)
        args = command.call_args.args[0]
        self.assertEqual((args.tool, args.model, args.effort, args.brief, args.workdir),
                         ("codex", "model", "low", "brief.md", "/work"))
        self.assertEqual((args.profile, args.run_id, args.timeout_min, args.stall_min, args.json),
                         ("review", None, 30, 5, False))
        with mock.patch("orcexe.run.run_command", return_value=0) as command:
            self.assertEqual(cli.main(required + ["--profile", "write", "--run-id", "manual",
                "--timeout-min", "1.5", "--stall-min", "0.5", "--json"]), 0)
        args = command.call_args.args[0]
        self.assertEqual((args.profile, args.run_id, args.timeout_min, args.stall_min, args.json),
                         ("write", "manual", 1.5, .5, True))

    def test_run_rejects_missing_required_and_invalid_options(self):
        from orcexe import cli
        required = ["run", "--tool", "codex", "--model", "model", "--effort", "low",
                    "--brief", "brief.md", "--workdir", "/work"]
        invalid = [required[:i] + required[i + 2:] for i in range(1, len(required), 2)]
        invalid += [required + [option, value] for option, value in (
            ("--tool", "other"), ("--profile", "other"), ("--timeout-min", "0"),
            ("--timeout-min", "nan"), ("--stall-min", "-1"), ("--stall-min", "inf"))]
        for arguments in invalid:
            with self.subTest(arguments=arguments), mock.patch("sys.stderr", new_callable=io.StringIO), \
                    self.assertRaises(SystemExit) as error:
                cli.main(arguments)
            self.assertEqual(error.exception.code, 2)

    def test_doctor_arguments(self):
        from orcexe import cli
        with mock.patch("orcexe.doctor.doctor_command", return_value=1) as command:
            self.assertEqual(cli.main(["doctor", "--json", "--quick", "--tool", "cursor", "--no-cache"]), 1)
        args = command.call_args.args[0]
        self.assertTrue(args.json and args.quick and args.no_cache)
        self.assertEqual(args.tool, "cursor")
        with mock.patch("orcexe.doctor.doctor_command", return_value=0) as command:
            self.assertEqual(cli.main(["doctor"]), 0)
        args = command.call_args.args[0]
        self.assertFalse(args.json or args.quick or args.no_cache)
        self.assertIsNone(args.tool)

    def test_probe_arguments_and_invalid_commands(self):
        from orcexe import cli
        with mock.patch("orcexe.doctor.probe_command", return_value=2) as command:
            self.assertEqual(cli.main(["probe", "codex", "auth", "--json"]), 2)
        args = command.call_args.args[0]
        self.assertEqual((args.tool, args.operation, args.json), ("codex", "auth", True))
        for args in (["probe"], ["probe", "codex", "run"], ["probe", "other", "detect"],
                     ["doctor", "--tool", "other"], ["doctor", "--fix"]):
            with mock.patch("sys.stderr", new_callable=io.StringIO), self.assertRaises(SystemExit) as error:
                cli.main(args)
            self.assertEqual(error.exception.code, 2)

    def test_do_argument_parsing(self):
        from orcexe import cli
        summary = {"exit_code": 5, "message": "quota\n"}
        with mock.patch("orcexe.do.run_do", return_value=summary) as run, \
                mock.patch("builtins.print") as output:
            self.assertEqual(cli.main(["do", "a task", "--repo", "/example", "--dry-run",
                "--json", "--timeout", "12.5", "--model-constraint", '{"deny_models":["x"]}']), 5)
        run.assert_called_once_with("a task", "/example", dry_run=True, timeout=12.5,
                                    model_constraint={"deny_models": ["x"]})
        self.assertEqual(json.loads(output.call_args.args[0]), summary)

    def test_do_argument_defaults(self):
        from orcexe import cli
        with mock.patch("orcexe.do.run_do", return_value={"exit_code": 0, "message": "plan\n"}) as run, \
                mock.patch("builtins.print"):
            self.assertEqual(cli.main(["do", "task"]), 0)
        run.assert_called_once_with("task", None, dry_run=False, timeout=1800, model_constraint=None)

    def test_do_rejects_missing_task_and_bad_timeout(self):
        for arguments in (["do"], ["do", "task", "--timeout", "0"],
                          ["do", "task", "--timeout", "nan"], ["do", "task", "--timeout", "-1"]):
            with self.subTest(arguments=arguments):
                result = self.run_module(*arguments)
                self.assertEqual(result.returncode, 2)

    def setUp(self):
        with (PLUGIN / ".claude-plugin" / "plugin.json").open(encoding="utf-8") as handle:
            self.version = json.load(handle)["version"]

    def run_module(self, *args):
        return subprocess.run(
            [sys.executable, "-B", "-m", "orcexe"] + list(args),
            cwd=str(PLUGIN / "src"), capture_output=True, text=True,
            env=dict(os.environ, ORCEXE_LOAD_MAX="0"),
        )

    def test_run_module_disables_load_wait(self):
        with mock.patch.dict(os.environ, ORCEXE_LOAD_MAX="99"), \
                mock.patch.object(subprocess, "run") as run:
            self.run_module("version")
        self.assertEqual(run.call_args.kwargs["env"]["ORCEXE_LOAD_MAX"], "0")

    def assert_version(self, result):
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "orcexe {}\n".format(self.version))
        self.assertEqual(result.stderr, "")

    def test_version(self):
        self.assert_version(self.run_module("version"))

    def test_version_json(self):
        result = self.run_module("version", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"name": "orcexe", "version": self.version})
        self.assertTrue(result.stdout.endswith("\n"))
        self.assertEqual(result.stderr, "")

    def test_no_subcommand(self):
        result = self.run_module()
        self.assertEqual(result.returncode, 2)
        self.assertIn("usage: orcexe", result.stdout)

    def test_unknown_subcommand(self):
        result = self.run_module("unknown")
        self.assertEqual(result.returncode, 2)
        self.assertIn("invalid choice", result.stderr)

    def test_help(self):
        result = self.run_module("--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("usage: orcexe", result.stdout)
        self.assertIn("version", result.stdout)

    def test_launcher_from_other_cwd(self):
        with tempfile.TemporaryDirectory(prefix="orcexe-cli-") as directory:
            command = [str(LAUNCHER), "version"]
            if sys.platform == "win32":
                command.insert(0, sys.executable)
            result = subprocess.run(command, cwd=directory, capture_output=True, text=True,
                                    env=dict(os.environ, ORCEXE_LOAD_MAX="0"))
        self.assert_version(result)

    @unittest.skipIf(sys.platform == "win32", "Symlink launcher test requires POSIX")
    def test_launcher_via_symlink(self):
        with tempfile.TemporaryDirectory(prefix="orcexe-cli-") as directory:
            link = Path(directory) / "orcexe"
            link.symlink_to(LAUNCHER)
            result = subprocess.run(
                [str(link), "version"], cwd=directory, capture_output=True, text=True,
                env=dict(os.environ, ORCEXE_LOAD_MAX="0"),
            )
        self.assert_version(result)


class TrustCliTests(unittest.TestCase):
    def setUp(self):
        from orcexe import trust
        self.tmp = tempfile.TemporaryDirectory(prefix="orcexe-trust-cli-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.codex = self.home / "codex"
        self.codex.mkdir(parents=True)
        self.config = self.codex / "config.toml"
        self.ledger = self.root / ".orcexe/trust-ledger.json"
        self.key = str(self.root / "gone")
        self.config.write_text('[projects.' + json.dumps(self.key) + ']\ntrust_level = "trusted"\n')
        patch = mock.patch.dict(os.environ, HOME=str(self.home), CODEX_HOME=str(self.codex))
        patch.start()
        self.addCleanup(patch.stop)
        trust.record(self.ledger, frozenset(), frozenset({self.key}), "run", self.config)
        patch = mock.patch("orcexe.gitutil.is_repo", return_value=True)
        patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch("orcexe.gitutil.main_worktree", return_value=str(self.root))
        self.main_worktree = patch.start()
        self.addCleanup(patch.stop)

    def invoke(self, *arguments):
        from orcexe import cli
        output = io.StringIO()
        with redirect_stdout(output):
            code = cli.main(["trust"] + list(arguments))
        return code, output.getvalue()

    def test_list_and_repo_codex_home_options(self):
        code, output = self.invoke("list", "--repo", str(self.root), "--codex-home", str(self.codex), "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output)["entries"][0]["key"], self.key)
        self.main_worktree.assert_called_with(self.root.resolve())
        self.assertIn("present " + self.key, self.invoke("list")[1])

    def test_dry_run_refusal_apply_and_noop_exit_codes(self):
        for arguments in (("clean",), ("clean", "--dry-run", "--yes")):
            code, output = self.invoke(*arguments, "--json")
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(output)["candidates"], [self.key])
            self.assertTrue(self.config.read_bytes())
        with mock.patch("sys.stdin.isatty", return_value=False), \
                mock.patch("builtins.input", side_effect=AssertionError("no TTY")):
            code, output = self.invoke("clean", "--apply", "--json")
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(output)["confirmed"])
        code, output = self.invoke("clean", "--apply", "--yes")
        self.assertEqual(code, 0)
        self.assertIn(self.key, output)
        self.assertIn("Backup: ~/codex/config.toml.orcexe.bak", output)
        self.assertEqual(self.config.read_bytes(), b'')
        self.assertEqual(self.invoke("clean", "--apply")[0], 0)

    def test_interactive_confirmation_once_and_json_stdout(self):
        for answer, expected in (("no", 1), ("y", 0)):
            with mock.patch("sys.stdin.isatty", return_value=True), \
                    mock.patch("builtins.input", return_value=answer) as prompt, \
                    mock.patch("sys.stderr", new_callable=io.StringIO):
                code, output = self.invoke("clean", "--apply", "--json")
            self.assertEqual(code, expected)
            self.assertEqual(json.loads(output)["confirmed"], expected == 0)
            prompt.assert_called_once_with()

    def test_corrupt_ledger_unreadable_config_and_changed_exit_two(self):
        original = self.config.read_bytes()
        def concurrent_change():
            self.config.write_bytes(original + b'# concurrent change\n')
            return "y"
        with mock.patch("sys.stdin.isatty", return_value=True), \
                mock.patch("sys.stderr", new_callable=io.StringIO), \
                mock.patch("builtins.input", side_effect=concurrent_change):
            code, output = self.invoke("clean", "--apply", "--json")
        self.assertEqual(code, 2)
        self.assertIn("changed during clean", json.loads(output)["error"])
        self.assertEqual(self.config.read_bytes(), original + b'# concurrent change\n')
        self.assertFalse(list(self.codex.glob('*.bak*')))
        self.config.unlink()
        self.config.mkdir()
        self.assertEqual(self.invoke("clean")[0], 2)
        self.assertEqual(self.invoke("list")[0], 2)
        self.ledger.write_text('{"malformed":true}')
        for command in ("list", "clean"):
            code, output = self.invoke(command, "--json")
            self.assertEqual(code, 2)
            self.assertIn("error", json.loads(output))

    def test_config_and_ledger_write_failure_exit_two(self):
        for target in ("_replace", "fsio.atomic_write_json"):
            with self.subTest(target=target), mock.patch("orcexe.trust." + target, side_effect=OSError("unwritable")):
                self.assertEqual(self.invoke("clean", "--apply", "--yes")[0], 2)

    def test_mutually_exclusive_flags_and_missing_subcommand(self):
        from orcexe import cli
        for arguments in (["trust"], ["trust", "clean", "--dry-run", "--apply"]):
            with mock.patch("sys.stderr", new_callable=io.StringIO), self.assertRaises(SystemExit) as error:
                cli.main(arguments)
            self.assertEqual(error.exception.code, 2)


@unittest.skipIf(sys.platform == "win32", "Symlink guards require POSIX")
class RunSymlinkGuardTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="orcexe-run-symlink-")).resolve()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.main = self.root / "repo"
        self.main.mkdir()
        self.work = self.main
        self.brief = self.main / "brief.md"
        self.brief.write_text("brief\n", encoding="utf-8")
        self.outside = self.root / "outside"
        self.outside.mkdir()
        (self.main / ".orcexe").mkdir(mode=0o700)
        patches = (
            mock.patch.object(gitutil, "is_repo", return_value=True),
            mock.patch.object(gitutil, "main_worktree", return_value=str(self.main)),
            mock.patch.object(gitutil, "_git", return_value=(0, ".git")),
        )
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def _args(self, **overrides):
        from argparse import Namespace
        values = dict(tool="codex", model="m", effort="low", profile="review", run_id=None,
                      timeout_min=30, stall_min=5, json=False,
                      workdir=str(self.work), brief=str(self.brief))
        values.update(overrides)
        return Namespace(**values)

    def _invoke(self, **overrides):
        from orcexe import run
        with mock.patch("orcexe.run.CodexAdapter", side_effect=AssertionError("adapter")):
            return run.run_command(self._args(**overrides))

    def test_symlinked_runs_directory_refused(self):
        if not hasattr(os, "symlink"):
            self.skipTest("symlinks unavailable")
        (self.main / ".orcexe" / "runs").symlink_to(self.outside, target_is_directory=True)
        self.assertEqual(self._invoke(), exitcodes.USAGE)
        self.assertEqual(list(self.outside.iterdir()), [])

    def test_symlinked_run_id_directory_refused(self):
        if not hasattr(os, "symlink"):
            self.skipTest("symlinks unavailable")
        runs = self.main / ".orcexe" / "runs"
        runs.mkdir(mode=0o700)
        (runs / "manual-run").symlink_to(self.outside, target_is_directory=True)
        self.assertEqual(self._invoke(run_id="manual-run"), exitcodes.USAGE)
        self.assertEqual(list(self.outside.iterdir()), [])
