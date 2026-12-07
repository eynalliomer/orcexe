"""Offline new-project publication and real CLI answers in isolated repos."""

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from orcexe import brief, cli, exitcodes, fsio, gitutil, intake, mapping
from orcexe import newproject, planning, questions


class NewProjectPlanTests(unittest.TestCase):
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
        self.git('init', '--quiet', '--template=')
        self.git('config', 'user.name', 'Project' + ' Tester')
        self.git('config', 'user.email', 'tester' + chr(64) + 'example.invalid')
        self.directory = self.repo / '.orcexe'
        self.goal = 'A useful planner'

    def git(self, *args):
        result = subprocess.run(
            ['git', '-c', 'core.hooksPath=' + os.devnull,
             '-c', 'core.fsmonitor=false', '-c', 'commit.gpgSign=false', *args],
            cwd=self.repo, env=dict(os.environ), stdin=subprocess.DEVNULL,
            capture_output=True, check=True, timeout=10)
        return result.stdout

    def invoke(self, repo=None, goal=None):
        out, err = io.StringIO(), io.StringIO()
        code = newproject.plan_new_project(self.repo if repo is None else repo,
                                          self.goal if goal is None else goal,
                                          out=out, err=err)
        return code, out.getvalue(), err.getvalue()

    def answer(self, form, indexes=None):
        indexes = indexes or [0] * len(form['questions'])
        args = ['answer', '--repo', str(self.repo), '--form', form['form_id']]
        for question, index in zip(form['questions'], indexes):
            args.extend(['--choice', question['id'] + '=' + str(index)])
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(args)
        self.assertEqual((code, err.getvalue()), (exitcodes.OK, ''))
        self.assertIn('Recorded ' + str(len(form['questions'])) + ' answer(s).', out.getvalue())

    def outside_state_snapshot(self):
        return {path.relative_to(self.root).as_posix(): path.read_bytes()
                for path in self.root.rglob('*')
                if path.is_file() and self.directory not in path.parents}

    def read_form(self):
        path = self.directory / 'form.json'
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        form = json.loads(path.read_text(encoding='utf-8'))
        self.assertEqual(form['form_id'], questions.form_hash(form))
        return form

    def test_unborn_publishes_private_form_without_committing_or_other_writes(self):
        before = self.outside_state_snapshot()
        code, out, err = self.invoke()
        self.assertEqual((code, err), (planning.EXIT_REASONS['questions_pending'],
                                      'not_seen: questions_pending\n'))
        form = self.read_form()
        self.assertIsNone(form['head'])
        self.assertEqual(len(form['questions']), questions.QUESTION_CAP)
        self.assertEqual(out, questions.render(form) + '\n')
        self.assertEqual(self.git('rev-list', '--all'), b'')
        self.assertEqual(self.outside_state_snapshot(), before)
        self.assertEqual({p.name for p in self.directory.iterdir()}, {'form.json'})
        # None is the real HEAD for an unborn repository, and answer accepts it.
        self.answer(dict(form, questions=form['questions'][:1]))

    def test_committed_form_is_rehashed_and_real_cli_accepts_choice_zero(self):
        head = newproject.ensure_initial_commit(self.repo)
        pure = newproject.next_step(self.goal)['form']
        before = deepcopy(pure)
        self.invoke()
        form = self.read_form()
        self.assertEqual(form['head'], head)
        self.assertNotEqual(form['form_id'], pure['form_id'])
        self.assertEqual([q['id'] for q in form['questions']],
                         [q['id'] for q in pure['questions']])
        self.answer(dict(form, questions=form['questions'][:1]))
        decisions = questions.read_decisions(self.directory)
        self.assertEqual(decisions[0]['head'], head)
        self.assertEqual(decisions[0]['answer'], form['questions'][0]['options'][0]['label'])
        self.assertEqual(pure, before)

    def test_all_interview_rounds_and_stack_produce_private_valid_brief(self):
        head = newproject.ensure_initial_commit(self.repo)
        (self.repo / 'untracked.txt').write_text('leave alone\n', encoding='utf-8')
        before = self.outside_state_snapshot()
        rounds, identifiers = [], set()
        for _ in range(8):
            code, out, err = self.invoke()
            if code == exitcodes.OK:
                break
            self.assertEqual((code, err), (planning.EXIT_REASONS['questions_pending'],
                                          'not_seen: questions_pending\n'))
            form = self.read_form()
            self.assertEqual(form['head'], head)
            self.assertEqual(out, questions.render(form) + '\n')
            current = {q['id'] for q in form['questions']}
            self.assertTrue(current)
            self.assertFalse(current & identifiers)
            identifiers.update(current)
            rounds.append(len(current))
            self.assertFalse((self.directory / 'brief.md').exists())
            self.answer(form)
        else:
            self.fail('Interview did not reach the skeleton within eight rounds')
        self.assertEqual(rounds, [4, 1, 1])
        self.assertEqual(err, '')
        path = self.directory / 'brief.md'
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        text = path.read_text(encoding='utf-8')
        self.assertEqual(brief.validate_brief(text), [])
        expected = newproject.next_step(self.goal, questions.read_decisions(self.directory))
        self.assertEqual(text, expected['brief'])
        self.assertIn(expected['stack'], out)
        self.assertIn(expected['goal'], out)
        hint = out.splitlines()[-1]
        self.assertEqual(hint, 'orcexe plan --goal "Build a walking skeleton for Web app: '
                         'add one passing test for the core behavior; '
                         'lint with \\`ruff check .\\`; '
                         'test with \\`python -m unittest discover\\`; '
                         'CI workflow \\`.github/workflows/ci.yml\\` runs both commands."')
        self.assertEqual(self.outside_state_snapshot(), before)
        self.assertEqual({p.name for p in self.directory.iterdir()},
                         {'form.json', 'decisions.jsonl', 'brief.md'})
        self.assertEqual(self.invoke(), (exitcodes.OK, out, ''))

    def test_fully_cued_goal_publishes_stack_form_that_answer_accepts(self):
        head = newproject.ensure_initial_commit(self.repo)
        goal = ('Build a planner for teachers. Done when 3 checks pass. '
                'Stack: TypeScript Web. Out of scope: extras.')
        code, out, err = self.invoke(goal=goal)
        self.assertEqual((code, err), (planning.EXIT_REASONS['questions_pending'],
                                      'not_seen: questions_pending\n'))
        form = self.read_form()
        self.assertEqual(form['head'], head)
        self.assertEqual(form['questions'][0]['options'][0]['label'], 'TypeScript Web')
        self.assertEqual(out, questions.render(form) + '\n')
        self.assertFalse((self.directory / 'brief.md').exists())
        self.answer(form)
        code, out, err = self.invoke(goal=goal)
        self.assertEqual((code, err), (exitcodes.OK, ''))
        self.assertIn('typescript-web', out)

    def test_nested_path_publishes_in_repository_root(self):
        nested = self.repo / 'nested'
        nested.mkdir()
        self.assertEqual(self.invoke(repo=nested)[0], planning.EXIT_REASONS['questions_pending'])
        self.read_form()
        self.assertFalse((nested / '.orcexe').exists())

    def test_approval_records_are_excluded_from_interview_decisions(self):
        self.directory.mkdir()
        rows = [dict(schema='orcexe.decision.v1', kind=kind,
                     question_id='approval', answer='approval')
                for kind in planning.DECISION_KINDS + (planning.CONTRACT_KIND,)]
        fsio.atomic_write_text(self.directory / 'decisions.jsonl',
                               ''.join(json.dumps(row) + '\n' for row in rows))
        with mock.patch.object(newproject, 'next_step', wraps=newproject.next_step) as step:
            self.invoke()
        step.assert_called_once_with(self.goal, [])

    def test_offline_publication_does_not_mutate_step_or_call_models_or_processes(self):
        form = newproject.next_step(self.goal)['form']
        stack = newproject.next_step('Build a planner for teachers. Done when tests pass. '
                                     'Using Python. Out of scope: extras.')
        skeleton = dict(kind='skeleton', brief=stack['brief'], stack='python-cli',
                        goal='Save "$HOME" and `false` at C:\\tmp')
        steps = [dict(kind='questions', form=form), stack, skeleton]
        before = deepcopy(steps)
        outside = self.outside_state_snapshot()
        with mock.patch.object(mapping, 'repository_context',
                               return_value=(self.repo, self.directory, 'actual-head')), \
                mock.patch.object(newproject, 'next_step', side_effect=steps), \
                mock.patch.object(mapping, 'manager_run', side_effect=AssertionError('model')), \
                mock.patch.object(planning, 'plan_command', side_effect=AssertionError('plan')), \
                mock.patch('subprocess.Popen', side_effect=AssertionError('subprocess')), \
                mock.patch('socket.socket', side_effect=AssertionError('network')):
            for _ in range(2):
                self.assertEqual(self.invoke()[0], planning.EXIT_REASONS['questions_pending'])
            code, out, err = self.invoke()
        self.assertEqual((code, err), (exitcodes.OK, ''))
        self.assertEqual(out.splitlines()[-1],
                         r'orcexe plan --goal "Save \"\$HOME\" and \`false\` at C:\\tmp"')
        self.assertEqual(steps, before)
        self.assertEqual(self.read_form()['head'], 'actual-head')
        self.assertEqual(self.outside_state_snapshot(), outside)

    def test_invalid_brief_is_not_published(self):
        step = dict(kind='skeleton', brief='invalid brief', stack='python-cli', goal='skeleton')
        with mock.patch.object(newproject, 'next_step', return_value=step):
            self.assertEqual(self.invoke(), (exitcodes.INTERNAL, '', 'not_seen: internal_error\n'))
        self.assertFalse(self.directory.exists())

    def test_unsafe_state_directory_is_rejected_without_outside_writes(self):
        for kind in ('file', 'symlink'):
            with self.subTest(kind=kind):
                if kind == 'file':
                    self.directory.write_text('leave alone\n', encoding='utf-8')
                else:
                    self.directory.symlink_to(self.home, target_is_directory=True)
                before = {p.name: p.read_bytes() for p in self.home.iterdir() if p.is_file()}
                self.assertEqual(self.invoke(), (planning.EXIT_REASONS['orcexe_invalid'], '',
                                                 'not_seen: orcexe_invalid\n'))
                self.assertEqual({p.name: p.read_bytes() for p in self.home.iterdir() if p.is_file()},
                                 before)
                self.directory.unlink()

    def test_corrupt_decisions_and_symlink_are_reported_without_overwriting(self):
        self.directory.mkdir()
        path = self.directory / 'decisions.jsonl'
        for content in ('invalid json\n', '{}\n'):
            with self.subTest(content=content):
                path.write_text(content, encoding='utf-8')
                self.assertEqual(self.invoke(), (planning.EXIT_REASONS['state_corrupt'], '',
                                                 'not_seen: state_corrupt\n'))
                self.assertEqual(path.read_text(encoding='utf-8'), content)
                self.assertFalse((self.directory / 'form.json').exists())
        path.unlink()
        path.symlink_to(self.global_config)
        self.assertEqual(self.invoke(), (planning.EXIT_REASONS['output_symlink'], '',
                                         'not_seen: output_symlink\n'))
        self.assertEqual(self.global_config.read_text(encoding='utf-8'), '')

    def test_non_repository_reports_reason_without_traceback(self):
        plain = self.root / 'plain'
        plain.mkdir()
        (plain / '.git').write_text('gitdir: ' + str(self.root / 'absent') + '\n', encoding='utf-8')
        self.assertEqual(self.invoke(repo=plain), (planning.EXIT_REASONS['not_a_repository'], '',
                                                 'not_seen: not_a_repository\n'))

    def test_context_errors_use_public_exit_reasons(self):
        cases = [(intake.IntakeError('not_a_repository'), 'not_a_repository'),
                 (intake.IntakeError('git_incomplete'), 'internal_error'),
                 (gitutil.GitError('unavailable'), 'internal_error'),
                 (OSError('unavailable'), 'write_failed'),
                 (ValueError('state_corrupt'), 'state_corrupt'),
                 (ValueError('unexpected detail'), 'internal_error')]
        for error, reason in cases:
            with self.subTest(error=error), \
                    mock.patch.object(mapping, 'repository_context', side_effect=error):
                self.assertEqual(self.invoke(), (planning.EXIT_REASONS[reason], '',
                                                 'not_seen: ' + reason + '\n'))
        self.assertFalse(self.directory.exists())

    def test_write_errors_and_prewrite_guard_are_reported(self):
        for name, error, reason in (
                ('atomic_write_json', OSError('unavailable'), 'write_failed'),
                ('require_main_orcexe', fsio.OrcexeDirError('unsafe'), 'orcexe_invalid')):
            # Let real context resolution finish so the guard failure below is
            # specifically the second check immediately before publication.
            context = mapping.repository_context(self.repo)
            with self.subTest(name=name), \
                    mock.patch.object(mapping, 'repository_context', return_value=context), \
                    mock.patch.object(fsio, name, side_effect=error):
                self.assertEqual(self.invoke(), (planning.EXIT_REASONS[reason], '',
                                                 'not_seen: ' + reason + '\n'))
        self.assertFalse(self.directory.exists())


if __name__ == '__main__':
    unittest.main()
