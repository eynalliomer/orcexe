"""Initial commits use real Git in isolated repositories and user homes."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tests.unit.test_gitutil import GitFixture
from tests.unit import test_mapping, test_planning, test_questions
from orcexe import cli, exitcodes, intake, newproject, planning, planrun


class InitialCommitTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / 'home'
        self.home.mkdir()
        self.global_config = self.home / 'gitconfig'
        self.global_config.write_text('', encoding='utf-8')
        environment = {setting: os.environ[setting]
                       for setting in ('PATH', 'SystemRoot', 'SYSTEMROOT', 'WINDIR', 'PATHEXT')
                       if setting in os.environ}
        environment.update(HOME=str(self.home), XDG_CONFIG_HOME=str(self.home / 'xdg'),
                           GIT_CONFIG_GLOBAL=str(self.global_config), GIT_CONFIG_NOSYSTEM='1')
        patcher = mock.patch.dict(os.environ, environment, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.name = 'Initial' + ' Tester'
        self.email = 'tester' + chr(64) + 'example.invalid'
        self.git('init', '--quiet', '--template=')

    def git(self, *args):
        result = subprocess.run(
            ['git', '-c', 'core.hooksPath=' + os.devnull,
             '-c', 'core.fsmonitor=false', '-c', 'commit.gpgSign=false', *args],
            cwd=self.repo, env=dict(os.environ), stdin=subprocess.DEVNULL,
            capture_output=True, check=True, timeout=10)
        return result.stdout

    def identity(self, scope='--local'):
        self.git('config', scope, 'user.name', self.name)
        self.git('config', scope, 'user.email', self.email)

    def git_snapshot(self):
        return {path.relative_to(self.repo).as_posix(): path.read_bytes()
                for path in (self.repo / '.git').rglob('*') if path.is_file()}

    def assert_unborn(self):
        self.assertEqual(self.git('rev-list', '--all'), b'')
        self.assertEqual(list((self.repo / '.git/refs/heads').iterdir()), [])

    def test_existing_head_changes_nothing_even_without_identity(self):
        self.identity()
        (self.repo / 'tracked.txt').write_text('original\n', encoding='utf-8')
        self.git('add', 'tracked.txt')
        self.git('commit', '--quiet', '-m', 'existing')
        self.git('config', '--unset', 'user.name')
        self.git('config', '--unset', 'user.email')
        (self.repo / 'tracked.txt').write_text('staged\n', encoding='utf-8')
        self.git('add', 'tracked.txt')
        (self.repo / 'untracked.txt').write_text('untracked\n', encoding='utf-8')
        before = self.git_snapshot()
        with mock.patch.object(newproject, '_user_git', side_effect=AssertionError('user Git')):
            self.assertIsNone(newproject.ensure_initial_commit(self.repo))
        self.assertEqual(self.git_snapshot(), before)
        self.assertEqual((self.repo / 'tracked.txt').read_text(), 'staged\n')
        self.assertEqual((self.repo / 'untracked.txt').read_text(), 'untracked\n')

    def test_empty_root_commit_untracked_files_and_second_call(self):
        self.identity('--global')
        untracked = self.repo / 'app.py'
        untracked.write_text('print(1)\n', encoding='utf-8')
        self.assertFalse((self.repo / '.git/index').exists())
        commit = newproject.ensure_initial_commit(self.repo)
        self.assertEqual(commit, self.git('rev-parse', 'HEAD').decode().strip())
        self.assertEqual(self.git('rev-list', '--count', 'HEAD'), b'1\n')
        self.assertEqual(self.git('rev-list', '--parents', 'HEAD').decode().strip(), commit)
        self.assertEqual(self.git('ls-tree', '-r', 'HEAD'), b'')
        self.assertEqual(self.git('show', '-s', '--format=%B', 'HEAD'),
                         b'orcexe: initial commit\n\n')
        self.assertEqual(self.git('show', '-s', '--format=%an%n%ae%n%cn%n%ce', 'HEAD').decode(),
                         '\n'.join((self.name, self.email, self.name, self.email, '')))
        self.assertFalse((self.repo / '.git/index').exists())
        self.assertEqual(self.git('ls-files', '--others', '--exclude-standard'), b'app.py\n')
        self.assertEqual(untracked.read_text(), 'print(1)\n')
        before = self.git_snapshot()
        self.assertIsNone(newproject.ensure_initial_commit(self.repo))
        self.assertEqual(self.git_snapshot(), before)

    def test_staged_index_bytes_are_preserved_and_tree_is_empty(self):
        self.identity()
        staged = self.repo / 'staged.txt'
        staged.write_text('staged\n', encoding='utf-8')
        self.git('add', 'staged.txt')
        staged.write_text('working\n', encoding='utf-8')
        (self.repo / 'untracked.txt').write_text('untracked\n', encoding='utf-8')
        index = self.repo / '.git/index'
        before = index.read_bytes()
        newproject.ensure_initial_commit(self.repo)
        self.assertEqual(index.read_bytes(), before)
        self.assertEqual(self.git('ls-tree', '-r', 'HEAD'), b'')
        self.assertEqual(self.git('show', ':staged.txt'), b'staged\n')
        self.assertEqual(staged.read_text(), 'working\n')
        self.assertEqual((self.repo / 'untracked.txt').read_text(), 'untracked\n')

    def test_subdirectory_resolves_repository_root(self):
        self.identity()
        nested = self.repo / 'nested'
        nested.mkdir()
        commit = newproject.ensure_initial_commit(nested)
        self.assertEqual(commit, self.git('rev-parse', 'HEAD').decode().strip())
        self.assertEqual(self.git('ls-tree', '-r', 'HEAD'), b'')

    def test_missing_identity_names_setting_and_creates_no_commit(self):
        for missing in ('name', 'email'):
            with self.subTest(missing=missing):
                self.identity()
                self.git('config', '--unset', 'user.' + missing)
                before = self.git_snapshot()
                with mock.patch.dict(os.environ, {'EMAIL': self.email, 'USER': self.name}), \
                        self.assertRaisesRegex(intake.IntakeError, 'user\\.' + missing):
                    newproject.ensure_initial_commit(self.repo)
                self.assertEqual(self.git_snapshot(), before)
                self.assert_unborn()

    def test_completely_missing_identity_does_not_infer_defaults(self):
        before = self.git_snapshot()
        with self.assertRaisesRegex(intake.IntakeError, 'user\\.name'):
            newproject.ensure_initial_commit(self.repo)
        self.assertEqual(self.git_snapshot(), before)
        self.assert_unborn()

    def test_identity_precedence_is_per_field(self):
        self.identity('--global')
        local_name = 'Local' + ' Tester'
        author_name = 'Author' + ' Tester'
        committer_name = 'Committer' + ' Tester'
        author_email = 'author' + chr(64) + 'example.invalid'
        committer_email = 'committer' + chr(64) + 'example.invalid'
        self.git('config', 'user.name', local_name)
        self.git('config', 'author.name', author_name)
        self.git('config', 'author.email', self.email)
        self.git('config', 'committer.name', local_name)
        self.git('config', 'committer.email', committer_email)
        with mock.patch.dict(os.environ, GIT_AUTHOR_EMAIL=author_email,
                             GIT_COMMITTER_NAME=committer_name):
            newproject.ensure_initial_commit(self.repo)
        self.assertEqual(self.git('show', '-s', '--format=%an%n%ae%n%cn%n%ce', 'HEAD').decode(),
                         '\n'.join((author_name, author_email, committer_name, committer_email, '')))

    def test_role_environment_can_supply_identity_without_user_config(self):
        with mock.patch.dict(os.environ, GIT_AUTHOR_NAME=self.name, GIT_AUTHOR_EMAIL=self.email,
                             GIT_COMMITTER_NAME=self.name, GIT_COMMITTER_EMAIL=self.email):
            newproject.ensure_initial_commit(self.repo)
        self.assertEqual(self.git('show', '-s', '--format=%an%n%ae%n%cn%n%ce', 'HEAD').decode(),
                         '\n'.join((self.name, self.email, self.name, self.email, '')))

    def test_invalid_explicit_identity_does_not_fall_back(self):
        self.identity()
        for value in ('', '   ', 'line\nbreak', 'line\rbreak'):
            with self.subTest(value=value), mock.patch.dict(os.environ, GIT_AUTHOR_NAME=value):
                before = self.git_snapshot()
                with self.assertRaisesRegex(intake.IntakeError, 'user\\.name'):
                    newproject.ensure_initial_commit(self.repo)
                self.assertEqual(self.git_snapshot(), before)
                self.assert_unborn()

    def test_non_repository_is_rejected_by_intake_before_user_git(self):
        plain = self.root / 'plain'
        plain.mkdir()
        # The test runner may place temp dirs inside a checkout; a dangling
        # gitfile stops Git discovery here, so 'plain' is never a repository.
        (plain / '.git').write_text('gitdir: ' + str(self.root / 'absent') + '\n', encoding='utf-8')
        for path in (plain, self.root / 'missing', self.global_config):
            with self.subTest(path=path), \
                    mock.patch.object(intake, 'repository_root', wraps=intake.repository_root) as root, \
                    mock.patch.object(newproject, '_user_git') as user_git:
                with self.assertRaisesRegex(intake.IntakeError, '^not_a_repository$'):
                    newproject.ensure_initial_commit(path)
                root.assert_called_once()
                self.assertEqual(root.call_args.args[0], path)
                user_git.assert_not_called()

    def test_inherited_git_overrides_cannot_redirect_commit_or_index(self):
        self.identity()
        outside_index = self.root / 'outside-index'
        outside_index.write_bytes(b'leave unchanged')
        environment = dict(GIT_DIR=str(self.root / 'not-a-repository'),
                           GIT_WORK_TREE=str(self.home), GIT_INDEX_FILE=str(outside_index),
                           GIT_CONFIG_COUNT='1', GIT_CONFIG_KEY_0='user.name',
                           GIT_CONFIG_VALUE_0='Injected', EMAIL=self.email)
        real_run = subprocess.run
        indexes = []

        def observe(argv, **kwargs):
            env = kwargs['env']
            for setting in environment:
                if setting != 'GIT_INDEX_FILE':
                    self.assertNotIn(setting, env)
            if 'commit' in argv:
                index = Path(env['GIT_INDEX_FILE'])
                self.assertFalse(index.exists())
                self.assertNotEqual(index, outside_index)
                indexes.append(index)
                self.assertIn('--no-verify', argv)
            else:
                self.assertNotIn('GIT_INDEX_FILE', env)
            return real_run(argv, **kwargs)

        with mock.patch.dict(os.environ, environment), \
                mock.patch.object(newproject.subprocess, 'run', side_effect=observe):
            commit = newproject.ensure_initial_commit(self.repo)
        self.assertEqual(commit, self.git('rev-parse', 'HEAD').decode().strip())
        self.assertEqual(self.git('show', '-s', '--format=%an', 'HEAD').decode().strip(), self.name)
        self.assertEqual(outside_index.read_bytes(), b'leave unchanged')
        self.assertEqual(len(indexes), 1)
        self.assertFalse(indexes[0].parent.exists())
        self.assertFalse((self.repo / '.git/index').exists())

    def test_hooks_and_configured_signing_are_disabled(self):
        self.identity()
        hooks = self.root / 'hooks'
        hooks.mkdir()
        marker = self.root / 'hook-ran'
        for name in ('pre-commit', 'prepare-commit-msg', 'commit-msg', 'post-commit'):
            hook = hooks / name
            hook.write_text('#!/bin/sh\n: > "' + str(marker) + '"\nexit 1\n', encoding='utf-8')
            hook.chmod(0o755)
        self.git('config', 'core.hooksPath', str(hooks))
        self.git('config', 'commit.gpgSign', 'true')
        self.git('config', 'gpg.program', str(self.root / 'missing-signer'))
        self.assertIsNotNone(newproject.ensure_initial_commit(self.repo))
        self.assertFalse(marker.exists())


class PlanInitialCommitTests(GitFixture):
    invoke = test_planning.PlanCLI.invoke
    model_calls = test_planning.PlanCLI.model_calls
    write_map = test_planning.PlanCLI.write_map

    def setUp(self):
        super().setUp()
        self.git_run(self.main, 'config', '--unset', 'user.name')
        self.git_run(self.main, 'config', '--unset', 'user.email')
        self.global_config = self.directory / 'gitconfig'
        self.global_config.write_text('[user]\nname = ' + 'Initial' + ' Tester\nemail = '
                                      + 'tester' + chr(64) + 'example.invalid\n')
        self.env['GIT_CONFIG_GLOBAL'] = str(self.global_config)
        self.env['ORCEXE_STATE_DIR'] = str(self.home / 'state')
        self.state = self.main / '.orcexe'
        self.final = self.directory / 'final-input'
        self.calls = self.directory / 'calls.jsonl'
        self.final.write_text(json.dumps(test_planning.manager()))
        for tool, executable in (('claude-code', 'claude'), ('codex', 'codex'), ('cursor', 'agent')):
            wrapper = self.directory / ('fake-' + executable)
            settings = dict(ORCEXE_FAKE_FINAL_TEXT_FILE=str(self.final), ORCEXE_FAKE_CALLS=str(self.calls))
            wrapper.write_text('#!' + sys.executable + '\nimport os,sys,runpy\n'
                               'from pathlib import Path\nos.environ.update(' + repr(settings) + ')\n'
                               'if "exec" in sys.argv or "-p" in sys.argv:\n'
                               '    assert (Path.cwd()/"README.md").read_text() == "Example\\n"\n'
                               '    assert not (Path.cwd()/".orcexe").exists()\n'
                               'sys.path.insert(0, ' + repr(str(test_mapping.FAKES)) + ')\n'
                               'runpy.run_path(' + repr(str(test_mapping.FAKES / executable)) + ', run_name="__main__")\n')
            wrapper.chmod(0o700)
            self.env['ORCEXE_BIN_' + tool.upper().replace('-', '_')] = str(wrapper)

    def test_goal_creates_one_commit_before_missing_map_without_model(self):
        code, out, err = self.invoke('--goal', 'tests pass')
        commits = self.git_run(self.main, 'rev-list', '--all').splitlines()
        self.assertEqual(len(commits), 1)
        self.assertEqual(self.git_run(self.main, 'rev-parse', 'HEAD').strip(), commits[0])
        # Decision 035: a new project goes to the interview, not to map/plan.
        self.assertEqual(code, exitcodes.USAGE)
        self.assertTrue(err.startswith('orcexe: created initial commit ' + commits[0][:7]
                                       + ' (repository had no commits)\n'))
        self.assertIn('questions_pending', err)
        self.assertIn('Form ', out)
        self.assertEqual(self.model_calls(), [])

    def test_goal_preserves_existing_history_and_prints_no_created_line(self):
        (self.main / 'README.md').write_text('Example\n')
        (self.main / 'src').mkdir()
        (self.main / 'src/app.py').write_text('def run():\n    pass\n')
        self.git_run(self.main, 'add', '.')
        self.git_run(self.main, 'commit', '-qm', 'seed')
        head = self.git_run(self.main, 'rev-parse', 'HEAD').strip()
        commits = self.git_run(self.main, 'rev-list', '--all')
        self.value = test_questions.project(head)
        self.write_map()
        code, out, err = self.invoke('--goal', 'tests pass')
        self.assertEqual((code, err), (exitcodes.OK, ''), out)
        self.assertEqual(json.loads(out)['status'], 'proposed')
        self.assertEqual(self.git_run(self.main, 'rev-parse', 'HEAD').strip(), head)
        self.assertEqual(self.git_run(self.main, 'rev-list', '--all'), commits)

    def test_goal_without_identity_preserves_git_bytes_and_creates_no_commit(self):
        self.global_config.write_text('')
        before = {path.relative_to(self.main).as_posix(): path.read_bytes()
                  for path in (self.main / '.git').rglob('*') if path.is_file()}
        code, out, err = self.invoke('--goal', 'tests pass')
        self.assertEqual((code, out), (exitcodes.FAIL, ''))
        self.assertEqual(err, 'Missing or invalid Git identity: user.name\n')
        self.assertEqual({path.relative_to(self.main).as_posix(): path.read_bytes()
                          for path in (self.main / '.git').rglob('*') if path.is_file()}, before)
        self.assertEqual(self.git_run(self.main, 'rev-list', '--all'), '')
        self.assertEqual(self.model_calls(), [])

    def test_non_repository_keeps_existing_plan_error(self):
        self.assertEqual(self.invoke('--goal', 'tests pass', repo=self.home),
                         (exitcodes.USAGE, '', 'not_seen: not_a_repository\n'))
        self.assertEqual(self.model_calls(), [])

    def test_other_intake_errors_stop_before_planning(self):
        with mock.patch.object(newproject, 'ensure_initial_commit',
                               side_effect=intake.IntakeError('Incomplete Git operation: commit')), \
                mock.patch.object(planning, 'plan_command') as plan:
            self.assertEqual(self.invoke('--goal', 'tests pass'),
                             (exitcodes.FAIL, '', 'Incomplete Git operation: commit\n'))
        plan.assert_not_called()
        self.assertEqual(self.model_calls(), [])

    def test_approve_and_run_never_ensure_initial_commit(self):
        for option, module, name in (('--approve', planning, 'plan_command'),
                                     ('--run', planrun, 'run_command')):
            with self.subTest(option=option), \
                    mock.patch.object(newproject, 'ensure_initial_commit') as ensure, \
                    mock.patch.object(module, name, return_value=exitcodes.OK) as dispatch:
                self.assertEqual(self.invoke(option, 'missing'), (exitcodes.OK, '', ''))
                ensure.assert_not_called()
                dispatch.assert_called_once()

    def test_argument_errors_precede_initial_commit(self):
        cases = [('--goal', 'tests pass', '--resume'),
                 ('--goal', 'tests pass', '--load-max', '0'),
                 ('--goal', 'tests pass', '--parallel'),
                 ('--goal', 'tests pass', '--max-calls', '1'),
                 ('--goal', 'tests pass', '--max-minutes', '1'),
                 ('--goal', 'tests pass', '--defer', 'T1'),
                 ('--goal', 'tests pass', '--open', 'T1'),
                 ('--approve', 'missing', '--open', 'none'),
                 ('--approve', 'missing', '--defer', 'T1', '--open', 'T2')]
        for options in cases:
            with self.subTest(options=options), \
                    mock.patch.object(newproject, 'ensure_initial_commit') as ensure, \
                    mock.patch.object(planning, 'plan_command') as plan:
                with self.assertRaises(SystemExit) as caught:
                    self.invoke(*options)
                self.assertEqual(caught.exception.code, exitcodes.USAGE)
                ensure.assert_not_called()
                plan.assert_not_called()

    def test_goal_defaults_to_current_directory(self):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, self.env, clear=True), \
                mock.patch.object(Path, 'cwd', return_value=self.main), \
                mock.patch.object(newproject, 'ensure_initial_commit', return_value=None) as ensure, \
                mock.patch.object(newproject, 'project_state', return_value='existing'), \
                mock.patch.object(planning, 'plan_command', return_value=exitcodes.OK), \
                redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(cli.main(['plan', '--goal', 'tests pass']), exitcodes.OK)
        ensure.assert_called_once_with(self.main)
        self.assertEqual((out.getvalue(), err.getvalue()), ('', ''))


if __name__ == '__main__':
    unittest.main()
