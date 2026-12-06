"""Host CLI commands delegate safely within a temporary HOME and repository."""

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from orcexe import cli, hostinstall


class HostCliTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="orcexe-cli-host-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / "home"
        self.repo = self.root / "repo"
        self.home.mkdir()
        self.repo.mkdir()
        environment = mock.patch.dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home))
        environment.start()
        self.addCleanup(environment.stop)
        previous = Path.cwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, previous)

    def invoke(self, *arguments):
        output = io.StringIO()
        with redirect_stdout(output):
            code = cli.main(["host", *arguments])
        return code, output.getvalue()

    def target(self, base):
        return base / ".agents/skills/orcexe/SKILL.md"

    def snapshot(self):
        return {str(path.relative_to(self.root)):
                (path.read_bytes(), path.stat().st_mtime_ns) if path.is_file() else None
                for path in self.root.rglob("*")}

    def test_install_and_uninstall_in_both_scopes_emit_one_json_object(self):
        for scope, base in (("user", self.home), ("project", self.repo)):
            for action, reason in (("install", "installed"), ("install", "already_installed"),
                                   ("uninstall", "uninstalled"), ("uninstall", "not_installed")):
                with self.subTest(scope=scope, action=action, reason=reason):
                    code, output = self.invoke(action, "--scope", scope, "--json")
                    self.assertEqual(code, 0)
                    self.assertEqual(json.loads(output), dict(action=action, path=str(self.target(base)),
                                                             reason=reason, exit_code=0))
                    self.assertEqual(len(output.splitlines()), 1)
                    self.assertEqual(self.target(base).exists(), action == "install")
        self.assertFalse(self.target(self.home).exists())
        self.assertFalse(self.target(self.repo).exists())

    def test_default_scope_is_user_even_with_repo_option(self):
        code, output = self.invoke("install", "--repo", str(self.repo), "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output)["path"], str(self.target(self.home)))
        self.assertTrue(self.target(self.home).is_file())
        self.assertFalse(self.target(self.repo).exists())
        self.assertEqual(self.invoke("uninstall")[0], 0)
        self.assertFalse(self.target(self.home).exists())

    def test_explicit_project_repo_overrides_cwd(self):
        other = self.root / "other repo"
        other.mkdir()
        for action in ("install", "uninstall"):
            with self.subTest(action=action):
                code, output = self.invoke(action, "--scope", "project", "--repo", str(other), "--json")
                self.assertEqual(code, 0)
                self.assertEqual(json.loads(output)["path"], str(self.target(other)))
                self.assertEqual(self.target(other).exists(), action == "install")
                self.assertFalse(self.target(self.home).exists())
                self.assertFalse(self.target(self.repo).exists())

    def test_forwards_dry_run_and_returns_installer_exit_code(self):
        for action in ("install", "uninstall"):
            for scope, base in (("user", self.home), ("project", self.repo)):
                for preview in (False, True):
                    with self.subTest(action=action, scope=scope, preview=preview):
                        result = dict(action=action, path=str(self.target(base)),
                                      reason="io_error", detail="cannot write", exit_code=7)
                        with mock.patch.object(hostinstall, action, return_value=result) as operation:
                            code, output = self.invoke(action, "--scope", scope, "--json",
                                                       *(["--dry-run"] if preview else []))
                        operation.assert_called_once_with(base, dry_run=preview)
                        self.assertEqual(code, 7)
                        self.assertEqual(json.loads(output), result)

    def test_dry_run_writes_nothing_in_either_scope(self):
        for scope, base in (("user", self.home), ("project", self.repo)):
            with self.subTest(scope=scope):
                before = self.snapshot()
                for action, reason in (("install", "would_install"), ("uninstall", "not_installed")):
                    code, output = self.invoke(action, "--scope", scope, "--dry-run", "--json")
                    self.assertEqual(code, 0)
                    self.assertEqual(json.loads(output)["reason"], reason)
                    self.assertEqual(self.snapshot(), before)
                target = self.target(base)
                target.parent.mkdir(parents=True)
                target.write_text(hostinstall.MARKER + "\nold skill\n", encoding="utf-8")
                before = self.snapshot()
                for action, reason in (("install", "would_install"), ("uninstall", "would_uninstall")):
                    code, output = self.invoke(action, "--scope", scope, "--dry-run", "--json")
                    self.assertEqual(code, 0)
                    self.assertEqual(json.loads(output)["reason"], reason)
                    self.assertEqual(self.snapshot(), before)

    def test_foreign_skill_refusal_has_reason_and_preserves_files(self):
        for scope, base in (("user", self.home), ("project", self.repo)):
            target = self.target(base)
            target.parent.mkdir(parents=True)
            target.write_text("foreign skill\n", encoding="utf-8")
            before = self.snapshot()
            for action in ("install", "uninstall"):
                for preview in (False, True):
                    for structured in (False, True):
                        with self.subTest(scope=scope, action=action, preview=preview, json=structured):
                            options = (["--dry-run"] if preview else []) + (["--json"] if structured else [])
                            code, output = self.invoke(action, "--scope", scope, *options)
                            self.assertNotEqual(code, 0)
                            if structured:
                                result = json.loads(output)
                                self.assertEqual(result["action"], action)
                                self.assertEqual(result["path"], str(target))
                                self.assertEqual(result["reason"], "foreign_skill")
                                self.assertEqual(result["exit_code"], code)
                                self.assertIn(hostinstall.MARKER, result["detail"])
                            else:
                                self.assertIn("foreign_skill", output)
                                self.assertIn(hostinstall.MARKER, output)
                                self.assertIn(str(target), output)
                            self.assertEqual(len(output.splitlines()), 1)
                            self.assertEqual(self.snapshot(), before)

    def test_plain_output_reports_action_path_and_outcome_on_one_line(self):
        for action, reason in (("install", "installed"), ("uninstall", "uninstalled")):
            with self.subTest(action=action):
                code, output = self.invoke(action)
                self.assertEqual(code, 0)
                self.assertIn(action, output)
                self.assertIn(reason, output)
                self.assertIn(str(self.target(self.home)), output)
                self.assertEqual(len(output.splitlines()), 1)

    def test_bad_arguments_exit_two_without_writes(self):
        before = self.snapshot()
        invalid = [[], ["unknown"], ["--scope", "project", "install"]]
        for action in ("install", "uninstall"):
            invalid.extend([action, *options] for options in (
                ["--scope", "other"], ["--scope"], ["--repo"], ["--unknown"]))
        for arguments in invalid:
            with self.subTest(arguments=arguments), \
                    mock.patch("sys.stderr", new_callable=io.StringIO) as errors, \
                    self.assertRaises(SystemExit) as raised:
                self.invoke(*arguments)
            self.assertEqual(raised.exception.code, 2)
            self.assertIn("error:", errors.getvalue())
            self.assertEqual(self.snapshot(), before)
