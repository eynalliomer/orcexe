"""Offline new-project publication and real CLI answers in isolated repos."""

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
import hashlib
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
from orcexe import brief, cli, exitcodes, fsio, gitutil, intake, mapping
from orcexe import map_update, newproject, planning, questions, slop
from orcexe import planrun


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

    def complete_interview(self):
        for _ in range(8):
            code, _, err = self.invoke()
            if code == exitcodes.OK:
                return newproject.next_step(self.goal, questions.read_decisions(self.directory))
            self.assertEqual((code, err), (planning.EXIT_REASONS['questions_pending'],
                                          'not_seen: questions_pending\n'))
            self.answer(self.read_form())
        self.fail('Interview did not reach the skeleton within eight rounds')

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
                         {'form.json', 'decisions.jsonl', 'brief.md', 'skeleton.json'})
        self.assertEqual(self.invoke(), (exitcodes.OK, out, ''))

    def test_skeleton_content_mode_and_write_order(self):
        newproject.ensure_initial_commit(self.repo)
        with mock.patch.object(fsio, 'atomic_write_json', wraps=fsio.atomic_write_json) as write:
            step = self.complete_interview()
        path = self.directory / 'skeleton.json'
        expected = dict(schema='orcexe.skeleton.v1', stack=step['stack'], goal=step['goal'],
                        brief_sha256=hashlib.sha256((self.directory / 'brief.md').read_bytes()).hexdigest())
        self.assertEqual(json.loads(path.read_text(encoding='utf-8')), expected)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(write.call_args, mock.call(path, expected, mode=0o600))
        path.unlink()
        (self.directory / 'brief.md').unlink()

        def check_brief(destination, value, **options):
            self.assertEqual(destination, path)
            self.assertEqual(brief.validate_brief(
                (self.directory / 'brief.md').read_text(encoding='utf-8')), [])
            self.assertEqual(value, expected)
            raise OSError('unavailable')

        with mock.patch.object(fsio, 'atomic_write_json', side_effect=check_brief):
            self.assertEqual(self.invoke(), (planning.EXIT_REASONS['write_failed'], '',
                                             'not_seen: write_failed\n'))
        self.assertFalse(path.exists())

    def test_matching_skeleton_writes_deterministic_loadable_starter_without_interview_or_model(self):
        (self.repo / 'Makefile').write_text('test:\n\tpython -m unittest discover\n', encoding='utf-8')
        self.git('add', 'Makefile')
        self.git('commit', '--quiet', '-m', 'fixture')
        head = self.git('rev-parse', 'HEAD').decode('ascii').strip()
        step = self.complete_interview()
        before = self.outside_state_snapshot()
        discovery = intake.scan(self.repo)[1]
        quality = slop.scan(self.repo)[1]
        self.assertTrue(discovery['commands'])
        with mock.patch.object(questions, 'read_decisions', side_effect=AssertionError('interview')), \
                mock.patch.object(newproject, 'next_step', side_effect=AssertionError('interview')), \
                mock.patch.object(mapping, 'manager_run', side_effect=AssertionError('model')), \
                mock.patch.object(planning, 'plan_command', side_effect=AssertionError('plan')), \
                mock.patch('socket.socket', side_effect=AssertionError('network')):
            self.assertEqual(self.invoke(goal=step['goal']), (newproject.CONTINUE_TO_PLAN, '', ''))
            project = json.loads((self.directory / 'project-map.json').read_text(encoding='utf-8'))
            texts = {name: (self.directory / name).read_bytes() for name in
                     ('project-map.json', 'project-map.md', 'history.md', 'direction.md')}
            self.assertEqual(self.invoke(goal=step['goal']), (newproject.CONTINUE_TO_PLAN, '', ''))
        self.assertEqual(project, dict(
            schema='orcexe.project_map.v1', intake_sha=head,
            stack=[dict(name='Python CLI', version=None, evidence=[])],
            architecture=dict(summary='Web app', evidence=[], modules=[]),
            commands={kind: dict(status='unknown' if any(c['kind'] == kind for c in discovery['commands'])
                                 else 'missing', candidates=[c['id'] for c in discovery['commands']
                                                            if c['kind'] == kind]) for kind in mapping.KINDS},
            risk_map=[], do_not_touch=[], conventions=[], unknowns=[],
            quality=dict(slop_report='.orcexe/slop-report.md', counts=quality['counts']),
            history='.orcexe/history.md', direction='.orcexe/direction.md', history_sentences=[],
            direction_sentences=dict(stated=[], inferred=[], conflicts=[]),
            dropped=dict(count=0, items=[]), manager=project['manager']))
        self.assertIsInstance(project['manager'], dict)
        self.assertNotIn('inputs_sha256', project)
        self.assertEqual(map_update.load(self.directory), project)
        self.assertEqual(texts['project-map.md'].decode('utf-8'), mapping.render_map(project))
        self.assertEqual(texts['history.md'].decode('utf-8'), mapping.render_sentences('History', {'': []}))
        self.assertEqual(texts['direction.md'].decode('utf-8'),
                         mapping.render_sentences('Direction', project['direction_sentences']))
        self.assertEqual({name: (self.directory / name).read_bytes() for name in texts}, texts)
        self.assertEqual(self.outside_state_snapshot(), before)

    def test_different_goal_takes_interview_path_without_starter_map(self):
        newproject.ensure_initial_commit(self.repo)
        step = self.complete_interview()
        (self.directory / 'decisions.jsonl').unlink()
        for goal in ('A different project', step['goal'] + ' '):
            with self.subTest(goal=goal), \
                    mock.patch.object(newproject, 'next_step', wraps=newproject.next_step) as next_step:
                self.assertEqual(self.invoke(goal=goal)[0], planning.EXIT_REASONS['questions_pending'])
            next_step.assert_called_once_with(goal, [])
            self.assertFalse((self.directory / 'project-map.json').exists())

    def test_edited_brief_does_not_write_starter_map(self):
        newproject.ensure_initial_commit(self.repo)
        step = self.complete_interview()
        with (self.directory / 'brief.md').open('ab') as handle:
            handle.write(b'\n')
        with mock.patch.object(newproject, 'next_step', wraps=newproject.next_step) as next_step:
            self.invoke(goal=step['goal'])
        next_step.assert_called_once()
        self.assertFalse((self.directory / 'project-map.json').exists())

    def test_missing_invalid_or_symlink_skeleton_falls_through(self):
        newproject.ensure_initial_commit(self.repo)
        step = self.complete_interview()
        path = self.directory / 'skeleton.json'
        original = path.read_text(encoding='utf-8')
        saved = json.loads(original)
        cases = [None, '{', '[]', '{}', original.replace('orcexe.skeleton.v1', 'other'),
                 json.dumps(dict(saved, stack='unknown')), json.dumps(dict(saved, stack=[])),
                 json.dumps(dict(saved, goal=None)), json.dumps(dict(saved, brief_sha256='0' * 64)),
                 '"' + '\\u0000' + '"', 'symlink']
        (self.directory / 'decisions.jsonl').unlink()
        for content in cases:
            with self.subTest(content=content):
                path.unlink(missing_ok=True)
                if content == 'symlink':
                    target = self.root / 'saved-skeleton.json'
                    target.write_text(original, encoding='utf-8')
                    path.symlink_to(target)
                elif content is not None:
                    path.write_text(content, encoding='utf-8')
                with mock.patch.object(newproject, 'next_step', wraps=newproject.next_step) as next_step:
                    self.assertEqual(self.invoke(goal=step['goal'])[0],
                                     planning.EXIT_REASONS['questions_pending'])
                next_step.assert_called_once_with(step['goal'], [])
                self.assertFalse((self.directory / 'project-map.json').exists())

    def test_matching_skeleton_without_head_falls_through(self):
        step = self.complete_interview()
        with mock.patch.object(newproject, 'next_step', wraps=newproject.next_step) as next_step:
            self.invoke(goal=step['goal'])
        next_step.assert_called_once()
        self.assertFalse((self.directory / 'project-map.json').exists())

    def test_starter_publication_errors_keep_public_exit_reasons(self):
        newproject.ensure_initial_commit(self.repo)
        step = self.complete_interview()
        for error, reason in ((OSError('unavailable'), 'write_failed'),
                              (fsio.OrcexeDirError('unsafe'), 'orcexe_invalid'),
                              (ValueError('output_symlink'), 'output_symlink')):
            with self.subTest(reason=reason), mock.patch.object(mapping, 'publish', side_effect=error):
                self.assertEqual(self.invoke(goal=step['goal']),
                                 (planning.EXIT_REASONS[reason], '', 'not_seen: ' + reason + '\n'))
        self.assertFalse((self.directory / 'project-map.json').exists())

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


class NewProjectPlanRoutingTests(GitFixture):
    def setUp(self):
        super().setUp()
        environment = mock.patch.dict(os.environ, self.env, clear=True)
        environment.start()
        self.addCleanup(environment.stop)

    def invoke(self, *options, repo=True):
        argv = ['plan']
        if repo:
            argv += ['--repo', str(self.main)]
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(argv + list(options))
        return code, out.getvalue(), err.getvalue()

    def commit(self, *names):
        for name in names:
            path = self.main / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('fixture\n', encoding='utf-8')
        self.git_run(self.main, 'add', '.')
        self.git_run(self.main, 'commit', '--quiet', '--allow-empty', '-m', 'fixture')

    def assert_new_project_route(self, initial=False, repo=True):
        calls = mock.Mock()
        with mock.patch.object(newproject, 'ensure_initial_commit',
                               wraps=newproject.ensure_initial_commit) as ensure, \
                mock.patch.object(newproject, 'project_state',
                                  wraps=newproject.project_state) as state, \
                mock.patch.object(newproject, 'plan_new_project',
                                  wraps=newproject.plan_new_project) as new_plan, \
                mock.patch.object(planning, 'plan_command') as plan:
            for name, method in (('ensure', ensure), ('state', state), ('new_plan', new_plan)):
                calls.attach_mock(method, name)
            code, out, err = self.invoke('--goal', 'tests pass', repo=repo)
        self.assertEqual([call[0] for call in calls.mock_calls],
                         ['ensure', 'state', 'new_plan'])
        ensure.assert_called_once_with(self.main)
        state.assert_called_once_with(self.main)
        self.assertEqual(new_plan.call_args.args, (self.main, 'tests pass'))
        self.assertEqual(set(new_plan.call_args.kwargs), {'out', 'err'})
        self.assertEqual(new_plan.call_args.kwargs['out'].getvalue(), out)
        self.assertEqual(new_plan.call_args.kwargs['err'].getvalue(), err)
        plan.assert_not_called()
        head = self.git_run(self.main, 'rev-parse', 'HEAD').strip()
        form = json.loads((self.main / '.orcexe/form.json').read_text())
        self.assertEqual(form['head'], head)
        prefix = ('orcexe: created initial commit ' + head[:7]
                  + ' (repository had no commits)\n') if initial else ''
        self.assertEqual((code, out, err),
                         (planning.EXIT_REASONS['questions_pending'],
                          questions.render(form) + '\n', prefix + 'not_seen: questions_pending\n'))

    def test_unborn_repo_creates_initial_commit_before_new_project_plan(self):
        self.assert_new_project_route(initial=True)
        self.assertEqual(self.git_run(self.main, 'rev-list', '--count', 'HEAD'), '1\n')
        self.assertEqual(self.git_run(self.main, 'ls-tree', '-r', 'HEAD'), '')

    def test_scaffolding_only_head_uses_new_project_plan(self):
        self.commit('README.md', 'LICENSE', '.gitignore', '.editorconfig')
        head = self.git_run(self.main, 'rev-parse', 'HEAD')
        self.assert_new_project_route()
        self.assertEqual(self.git_run(self.main, 'rev-parse', 'HEAD'), head)

    def test_goal_defaults_to_current_directory(self):
        with mock.patch.object(Path, 'cwd', return_value=self.main):
            self.assert_new_project_route(initial=True, repo=False)

    def test_new_project_return_code_and_current_streams_are_forwarded(self):
        self.commit('README.md')

        def publish(repo, goal, *, out, err):
            self.assertIs(out, sys.stdout)
            self.assertIs(err, sys.stderr)
            print('new project', file=out)
            print('new project failed', file=err)
            return exitcodes.FAIL

        with mock.patch.object(newproject, 'plan_new_project', side_effect=publish) as new_plan, \
                mock.patch.object(planning, 'plan_command') as plan:
            self.assertEqual(self.invoke('--goal', 'tests pass'),
                             (exitcodes.FAIL, 'new project\n', 'new project failed\n'))
        new_plan.assert_called_once()
        plan.assert_not_called()

    def test_continue_sentinel_falls_through_to_existing_plan(self):
        self.commit('README.md')

        def publish(args):
            self.assertEqual(args.goal, 'skeleton goal')
            print('planned')
            return exitcodes.OK

        with mock.patch.object(newproject, 'plan_new_project',
                               return_value=newproject.CONTINUE_TO_PLAN) as new_plan, \
                mock.patch.object(planning, 'plan_command', side_effect=publish) as plan:
            self.assertEqual(self.invoke('--goal', 'skeleton goal'),
                             (exitcodes.OK, 'planned\n', ''))
        new_plan.assert_called_once()
        plan.assert_called_once()

    def test_committed_source_reaches_existing_plan_with_unchanged_arguments(self):
        self.commit('README.md', 'src/app.py')
        head = self.git_run(self.main, 'rev-parse', 'HEAD')

        def publish(args):
            self.assertEqual(vars(args), dict(
                command='plan', repo=str(self.main), json=True, goal='tests pass',
                approve=None, run=None, resume=False, parallel=False, load_max=None,
                max_calls=None, max_minutes=None, defer=None, open=None))
            print('existing project')
            print('existing diagnostic', file=sys.stderr)
            return exitcodes.USAGE

        with mock.patch.object(newproject, 'plan_new_project') as new_plan, \
                mock.patch.object(planning, 'plan_command', side_effect=publish) as plan:
            self.assertEqual(self.invoke('--goal', 'tests pass', '--json'),
                             (exitcodes.USAGE, 'existing project\n', 'existing diagnostic\n'))
        new_plan.assert_not_called()
        plan.assert_called_once()
        self.assertEqual(self.git_run(self.main, 'rev-parse', 'HEAD'), head)

    def test_non_repository_keeps_existing_error_without_classification(self):
        with mock.patch.object(newproject, 'project_state') as state, \
                mock.patch.object(newproject, 'plan_new_project') as new_plan:
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = cli.main(['plan', '--repo', str(self.home), '--goal', 'tests pass'])
        self.assertEqual((code, out.getvalue(), err.getvalue()),
                         (exitcodes.USAGE, '', 'not_seen: not_a_repository\n'))
        state.assert_not_called()
        new_plan.assert_not_called()

    def test_missing_identity_stops_before_classification_and_planning(self):
        self.git_run(self.main, 'config', '--unset', 'user.name')
        with mock.patch.object(newproject, 'project_state') as state, \
                mock.patch.object(newproject, 'plan_new_project') as new_plan, \
                mock.patch.object(planning, 'plan_command') as plan:
            self.assertEqual(self.invoke('--goal', 'tests pass'),
                             (exitcodes.FAIL, '', 'Missing or invalid Git identity: user.name\n'))
        state.assert_not_called()
        new_plan.assert_not_called()
        plan.assert_not_called()
        self.assertEqual(self.git_run(self.main, 'rev-list', '--all'), '')

    def test_classification_intake_errors_fail_without_planning(self):
        self.commit('README.md')
        for message in ('Incomplete Git operation: ls-tree', 'not_a_repository'):
            with self.subTest(message=message), \
                    mock.patch.object(newproject, 'project_state',
                                      side_effect=intake.IntakeError(message)) as state, \
                    mock.patch.object(newproject, 'plan_new_project') as new_plan, \
                    mock.patch.object(planning, 'plan_command') as plan:
                self.assertEqual(self.invoke('--goal', 'tests pass'),
                                 (exitcodes.FAIL, '', message + '\n'))
                state.assert_called_once_with(self.main)
                new_plan.assert_not_called()
                plan.assert_not_called()

    def test_approve_and_run_skip_new_project_helpers(self):
        for option, module, name in (('--approve', planning, 'plan_command'),
                                     ('--run', planrun, 'run_command')):
            with self.subTest(option=option), \
                    mock.patch.object(newproject, 'ensure_initial_commit') as ensure, \
                    mock.patch.object(newproject, 'project_state') as state, \
                    mock.patch.object(newproject, 'plan_new_project') as new_plan, \
                    mock.patch.object(module, name, return_value=exitcodes.OK) as dispatch:
                self.assertEqual(self.invoke(option, 'missing'), (exitcodes.OK, '', ''))
                ensure.assert_not_called()
                state.assert_not_called()
                new_plan.assert_not_called()
                dispatch.assert_called_once()

    def test_argument_errors_keep_output_and_precede_all_side_effects(self):
        cases = [
            (('--goal', 'tests pass', '--resume'), '--resume requires --run'),
            (('--goal', 'tests pass', '--load-max', '0'), '--load-max requires --run'),
            (('--goal', 'tests pass', '--parallel'), '--parallel requires --run'),
            (('--goal', 'tests pass', '--max-calls', '1'),
             '--max-calls and --max-minutes require --run'),
            (('--goal', 'tests pass', '--max-minutes', '1'),
             '--max-calls and --max-minutes require --run'),
            (('--goal', 'tests pass', '--defer', 'T1'), '--defer and --open require --approve'),
            (('--goal', 'tests pass', '--open', 'T1'), '--defer and --open require --approve'),
            (('--approve', 'missing', '--open', 'none'), '--open needs task ids'),
            (('--approve', 'missing', '--defer', 'T1', '--open', 'T2'),
             '--defer and --open are separate decisions'),
        ]
        usage = ('usage: orcexe [-h]\n'
                 '              {clean,version,map,plan,status,task,questions,answer,intake,'
                 'history,slop,doctor,probe,do,run,trust,host,ledger}\n'
                 '              ...\n')
        for options, message in cases:
            out, err = io.StringIO(), io.StringIO()
            with self.subTest(options=options), \
                    mock.patch.object(newproject, 'ensure_initial_commit') as ensure, \
                    mock.patch.object(newproject, 'project_state') as state, \
                    mock.patch.object(newproject, 'plan_new_project') as new_plan, \
                    mock.patch.object(planning, 'plan_command') as plan, \
                    redirect_stdout(out), redirect_stderr(err):
                with self.assertRaises(SystemExit) as caught:
                    cli.main(['plan', '--repo', str(self.main), *options])
                self.assertEqual(caught.exception.code, exitcodes.USAGE)
                self.assertEqual((out.getvalue(), err.getvalue()),
                                 ('', usage + 'orcexe: error: ' + message + '\n'))
                ensure.assert_not_called()
                state.assert_not_called()
                new_plan.assert_not_called()
                plan.assert_not_called()

if __name__ == '__main__':
    unittest.main()
