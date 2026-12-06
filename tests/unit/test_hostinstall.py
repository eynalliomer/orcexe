"""Host skill installation stays inside the selected scope and respects ownership."""

import os
from pathlib import Path
import shlex
import tempfile
import unittest
from unittest import mock

from orcexe import exitcodes, hostinstall


class HostInstallTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="orcexe-hostinstall-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / "home"
        self.repo = self.root / "repo"
        self.home.mkdir()
        self.repo.mkdir()
        environment = mock.patch.dict(os.environ, {"HOME": str(self.home)})
        environment.start()
        self.addCleanup(environment.stop)

    def target(self, base):
        return base / ".agents/skills/orcexe/SKILL.md"

    def write(self, path, content):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def snapshot(self):
        return {str(path.relative_to(self.root)):
                ("link", os.readlink(path)) if path.is_symlink() else
                ("file", path.read_bytes(), path.stat().st_mtime_ns) if path.is_file() else
                ("directory",) for path in self.root.rglob("*")}

    def test_install_both_scopes_from_shipped_skill_with_absolute_launcher(self):
        for base in (self.home, self.repo):
            with self.subTest(base=base):
                result = hostinstall.install(base)
                path = self.target(base)
                self.assertEqual(result, dict(action="install", path=str(path),
                                              reason="installed", exit_code=exitcodes.OK))
                source = hostinstall.PLUGIN / "skills/orcexe/SKILL.md"
                expected = source.read_text(encoding="utf-8").replace(
                    '"${CLAUDE_PLUGIN_ROOT}/bin/orcexe"',
                    shlex.quote(str((hostinstall.PLUGIN / "bin/orcexe").resolve())))
                front, body = expected.split("\n---\n", 1)
                self.assertEqual(path.read_text(encoding="utf-8"),
                                 front + "\n---\n" + hostinstall.MARKER + "\n" + body)
                self.assertTrue((hostinstall.PLUGIN / "bin/orcexe").is_file())

    def test_default_is_temporary_home_and_reinstall_is_a_noop(self):
        self.assertEqual(Path.home(), self.home)
        self.assertEqual(hostinstall.install()["exit_code"], exitcodes.OK)
        before = self.snapshot()
        result = hostinstall.install()
        self.assertEqual(result["reason"], "already_installed")
        self.assertEqual(result["path"], str(self.target(self.home)))
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(self.target(self.repo).exists())

    def test_managed_skill_can_be_refreshed(self):
        self.write(self.target(self.home), hostinstall.MARKER + "\nold checkout\n")
        self.assertEqual(hostinstall.install()["reason"], "installed")
        self.assertNotIn("old checkout", self.target(self.home).read_text())

    def test_foreign_target_is_preserved_for_install_and_uninstall(self):
        for content in ("foreign skill\n", "prefix " + hostinstall.MARKER + " suffix\n"):
            self.write(self.target(self.home), content)
            before = self.snapshot()
            for operation in (hostinstall.install, hostinstall.uninstall):
                for preview in (False, True):
                    with self.subTest(content=content, operation=operation.__name__, preview=preview):
                        result = operation(dry_run=preview)
                        self.assertEqual(result["reason"], "foreign_skill")
                        self.assertEqual(result["exit_code"], exitcodes.USAGE)
                        self.assertEqual(self.snapshot(), before)

    def test_claude_conflicts_in_each_scope_write_nothing(self):
        cases = ((self.home, ".claude/skills/orcexe/SKILL.md"),
                 (self.home, ".claude/plugins/cache/vendor/orcexe/1/skills/orcexe/SKILL.md"),
                 (self.repo, ".claude/skills/orcexe/SKILL.md"))
        for base, relative in cases:
            with self.subTest(base=base, relative=relative):
                copy = base / relative
                self.write(copy, "Claude plugin skill\n")
                before = self.snapshot()
                for preview in (False, True):
                    result = hostinstall.install(base, dry_run=preview)
                    self.assertEqual(result["reason"], "claude_skill_conflict")
                    self.assertEqual(result["exit_code"], exitcodes.USAGE)
                    self.assertIn(str(copy), result["detail"])
                    self.assertEqual(self.snapshot(), before)
                copy.unlink()
                copy.parent.rmdir()

    def test_any_foreign_claude_copy_blocks_even_with_managed_copies(self):
        self.write(self.home / ".claude/skills/orcexe/SKILL.md", hostinstall.MARKER + "\n")
        foreign = self.home / ".claude/plugins/other/skills/orcexe/SKILL.md"
        self.write(foreign, "foreign")
        self.assertEqual(hostinstall.install()["reason"], "claude_skill_conflict")
        self.assertFalse(self.target(self.home).exists())

    def test_managed_claude_copies_allow_install(self):
        for relative in (".claude/skills/orcexe/SKILL.md",
                         ".claude/plugins/cache/managed/skills/orcexe/SKILL.md"):
            self.write(self.home / relative, hostinstall.MARKER + "\n")
        self.assertEqual(hostinstall.install()["reason"], "installed")

    def test_claude_conflicts_do_not_cross_scopes(self):
        self.write(self.home / ".claude/skills/orcexe/SKILL.md", "foreign")
        self.assertEqual(hostinstall.install(self.repo)["reason"], "installed")
        self.write(self.home / ".claude/skills/orcexe/SKILL.md", hostinstall.MARKER)
        self.write(self.repo / ".claude/skills/orcexe/SKILL.md", "foreign")
        self.assertEqual(hostinstall.install()["reason"], "installed")

    def test_existing_managed_target_still_checks_claude_conflicts(self):
        hostinstall.install()
        self.write(self.home / ".claude/skills/orcexe/SKILL.md", "foreign")
        before = self.snapshot()
        self.assertEqual(hostinstall.install()["reason"], "claude_skill_conflict")
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(hostinstall.uninstall()["reason"], "uninstalled")

    def test_uninstall_removes_owned_file_and_only_its_empty_folder(self):
        for base in (self.home, self.repo):
            with self.subTest(base=base):
                hostinstall.install(base)
                result = hostinstall.uninstall(base)
                self.assertEqual(result, dict(action="uninstall", path=str(self.target(base)),
                                              reason="uninstalled", exit_code=exitcodes.OK))
                self.assertFalse(self.target(base).parent.exists())
                self.assertTrue(self.target(base).parent.parent.is_dir())
                self.assertEqual(hostinstall.uninstall(base)["reason"], "not_installed")

    def test_uninstall_preserves_sibling_files_and_missing_skill_folder(self):
        hostinstall.install()
        sibling = self.target(self.home).parent / "notes.txt"
        self.write(sibling, "keep me")
        self.assertEqual(hostinstall.uninstall()["reason"], "uninstalled")
        self.assertEqual(sibling.read_text(), "keep me")
        before = self.snapshot()
        self.assertEqual(hostinstall.uninstall()["reason"], "not_installed")
        self.assertEqual(self.snapshot(), before)

    def test_dry_runs_report_actions_and_change_nothing(self):
        for base in (self.home, self.repo):
            with self.subTest(base=base):
                before = self.snapshot()
                result = hostinstall.dry_run("install", base)
                self.assertEqual(result, dict(action="install", path=str(self.target(base)),
                                              reason="would_install", exit_code=exitcodes.OK))
                self.assertEqual(hostinstall.install(base, dry_run=True), result)
                self.assertEqual(self.snapshot(), before)
                hostinstall.install(base)
                before = self.snapshot()
                result = hostinstall.dry_run("uninstall", base)
                self.assertEqual(result["action"], "uninstall")
                self.assertEqual(result["reason"], "would_uninstall")
                self.assertEqual(hostinstall.uninstall(base, dry_run=True), result)
                self.assertEqual(self.snapshot(), before)

    def test_dry_run_of_missing_uninstall_does_not_create_folders(self):
        before = self.snapshot()
        self.assertEqual(hostinstall.dry_run("uninstall")["reason"], "not_installed")
        self.assertEqual(self.snapshot(), before)

    def test_symlinked_target_and_parent_are_refused(self):
        outside = self.root / "outside"
        outside.mkdir()
        foreign = outside / "SKILL.md"
        foreign.write_text(hostinstall.MARKER + "\nforeign location")
        for relative in (".agents", ".agents/skills", ".agents/skills/orcexe",
                         ".agents/skills/orcexe/SKILL.md"):
            with self.subTest(relative=relative):
                link = self.home / relative
                link.parent.mkdir(parents=True, exist_ok=True)
                link.symlink_to(foreign if link.name == "SKILL.md" else outside,
                                target_is_directory=link.name != "SKILL.md")
                before = self.snapshot()
                for operation in (hostinstall.install, hostinstall.uninstall):
                    self.assertEqual(operation()["reason"], "unsafe_path")
                    self.assertEqual(self.snapshot(), before)
                link.unlink()

    def test_dangling_symlink_and_non_file_target_are_refused(self):
        path = self.target(self.home)
        path.parent.mkdir(parents=True)
        path.symlink_to(self.root / "missing")
        self.assertEqual(hostinstall.install()["reason"], "unsafe_path")
        self.assertEqual(hostinstall.uninstall()["reason"], "unsafe_path")
        self.assertTrue(path.is_symlink())
        path.unlink()
        path.mkdir()
        before = self.snapshot()
        for operation in (hostinstall.install, hostinstall.uninstall):
            self.assertEqual(operation()["reason"], "foreign_skill")
            self.assertEqual(self.snapshot(), before)

    def test_unreadable_skill_is_refused_without_changes(self):
        hostinstall.install()
        before = self.snapshot()
        with mock.patch.object(Path, "read_text", side_effect=PermissionError("cannot read")):
            for operation in (hostinstall.install, hostinstall.uninstall):
                result = operation()
                self.assertEqual(result["exit_code"], exitcodes.USAGE)
                self.assertEqual(result["reason"], "io_error")
        self.assertEqual(self.snapshot(), before)

    def test_invalid_source_is_refused_before_creating_directories(self):
        for content in ("no frontmatter", "---\nname: orcexe\n---\nno launcher"):
            with self.subTest(content=content):
                before = self.snapshot()
                with mock.patch.object(Path, "read_text", return_value=content):
                    result = hostinstall.install()
                self.assertEqual(result["reason"], "invalid_skill")
                self.assertEqual(result["exit_code"], exitcodes.USAGE)
                self.assertEqual(self.snapshot(), before)

    def test_launcher_path_with_shell_characters_is_quoted(self):
        plugin = self.root / "plugin with ' and $characters"
        shipped = plugin / "skills/orcexe/SKILL.md"
        self.write(shipped, '---\nname: orcexe\n---\npython3 "${CLAUDE_PLUGIN_ROOT}/bin/orcexe"\n')
        with mock.patch.object(hostinstall, "PLUGIN", plugin):
            self.assertEqual(hostinstall.install()["reason"], "installed")
        command = self.target(self.home).read_text().splitlines()[-1]
        self.assertEqual(shlex.split(command), ["python3", str(plugin / "bin/orcexe")])

    def test_dry_run_rejects_unknown_action(self):
        before = self.snapshot()
        result = hostinstall.dry_run("unknown")
        self.assertEqual(result["reason"], "invalid_action")
        self.assertEqual(result["exit_code"], exitcodes.USAGE)
        self.assertEqual(self.snapshot(), before)
