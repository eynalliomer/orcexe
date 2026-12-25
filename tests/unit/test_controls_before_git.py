"""Git controls must be checked before observing an executor's checkout."""

import pickle
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests.unit.test_gitutil import GitFixture
from orcexe import gate_lite, gitutil, proc, trust
from orcexe.adapters import ClaudeCodeAdapter, CodexAdapter, CursorAdapter, RunRequest
from orcexe.adapters.gemini import GeminiAdapter


class ControlsBeforeGitTests(GitFixture):
    def setUp(self):
        super().setUp()
        self.seed()
        self.work = self.linked()
        self.brief = self.directory / 'brief.md'
        self.brief.write_text('Review the fixture')
        self.marker = self.directory / 'git-ran-marker'
        self.script = self.directory / 'monitor'
        self.script.write_text('#!' + sys.executable + '\n'
            'from pathlib import Path\n'
            'Path(' + repr(str(self.marker)) + ').touch()\n'
            'print("fixture-monitor")\n')
        self.script.chmod(0o700)

    def request(self, tool, name, check):
        req = RunRequest(name, 'T1', tool, 'fixture-model', 'low', 'review',
            str(self.work), str(self.brief), str(self.directory / name))
        # Also exercises the base revision: it must fail assertions, not construction.
        object.__setattr__(req, 'controls_unchanged', check)
        return req

    def execute(self, tool, name, check, mutate=lambda: None, status='exited'):
        adapter = {'codex': CodexAdapter, 'claude-code': ClaudeCodeAdapter,
                   'cursor': CursorAdapter, 'gemini': GeminiAdapter}[tool](env=self.env)
        if tool == 'cursor':
            adapter._models = ['fixture-model']
        ended, git_after, checks = [], [], []
        real = proc.run

        def checked():
            checks.append(len(git_after))
            return check()

        def run(argv, **options):
            if argv[0] == 'git':
                if ended:
                    git_after.append(argv)
                return real(argv, **options)
            mutate()
            ended.append(True)
            return proc.ProcResult(status, 0 if status == 'exited' else None,
                                   .01, 0, 0, 0, '', False, None)

        req = self.request(tool, name, checked)
        with mock.patch.object(adapter, 'detect', return_value=dict(version='1', path='/fixture-cli')), \
                mock.patch.object(adapter, '_binary', return_value='/fixture-cli'), \
                mock.patch.object(adapter, '_ensure_brief_readable'), \
                mock.patch.object(adapter, '_classify', return_value=('completed', [])), \
                mock.patch.object(proc, 'run', side_effect=run), \
                mock.patch.object(trust, 'record') as record:
            result = adapter.run(req)
        self.assertEqual(len(ended), 1)
        return result, git_after, checks, record.call_count

    def test_swapped_git_cannot_execute_marker_before_control_check(self):
        alternate = self.directory / 'alternate'
        shutil.copytree(self.main, alternate)
        with (alternate / '.git/config').open('a') as handle:
            handle.write('\n[core]\n\tfsmonitor = ' + str(self.script) + '\n')
        original = (self.work / '.git').read_bytes()
        controls = gate_lite.snapshot_controls(self.main, SimpleNamespace(path=str(self.work)))
        def swap():
            (self.work / '.git').write_text('gitdir: ' + str(alternate / '.git') + '\n')
        for tool in ('codex', 'claude-code', 'cursor', 'gemini'):
            with self.subTest(tool=tool):
                (self.work / '.git').write_bytes(original)
                self.marker.unlink(missing_ok=True)
                result, git_after, checks, records = self.execute(tool, 'swap-' + tool,
                    lambda: gate_lite.snapshot_controls(self.main, SimpleNamespace(path=str(self.work))) == controls,
                    mutate=swap)
                self.assertEqual(checks, [0])
                self.assertEqual(git_after, [])
                self.assertFalse(self.marker.exists())
                self.assertEqual(result['status'], 'failed')
                self.assertIn('git_controls_changed', result['warnings'])
                self.assertIsNone(result['head_after'])
                if tool == 'cursor':
                    self.assertEqual(records, 1)
        (self.work / '.git').write_bytes(original)

    def test_repository_planted_at_gitlink_is_not_observed_as_dirty(self):
        oid = self.git_run(self.main, 'rev-parse', 'HEAD').strip()
        self.git_run(self.work, 'update-index', '--add', '--cacheinfo', '160000,' + oid + ',nested')
        self.git_run(self.work, 'commit', '-qm', 'fixture gitlink')
        (self.work / 'nested').mkdir()
        controls = gate_lite.snapshot_controls(self.main, SimpleNamespace(path=str(self.work)))
        def plant():
            nested = self.work / 'nested'
            shutil.copytree(self.main, nested, dirs_exist_ok=True)
            (nested / 'tracked.txt').write_text('nested dirt\n')
            with (nested / '.git/config').open('a') as handle:
                handle.write('\n[core]\n\tfsmonitor = ' + str(self.script) + '\n')
        result, _, checks, _ = self.execute('codex', 'gitlink',
            lambda: gate_lite.snapshot_controls(self.main, SimpleNamespace(path=str(self.work))) == controls,
            mutate=plant)
        self.assertEqual(checks, [0])
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(result['diff_files'], [])
        self.assertFalse(self.marker.exists())

    def test_all_statuses_and_non_true_results_fail_without_git(self):
        def raises():
            raise OSError('unobservable')
        for tool in ('codex', 'claude-code', 'cursor', 'gemini'):
            for status in ('exited', 'cancelled', 'timeout', 'stalled', 'spawn_error'):
                for index, check in enumerate((lambda: False, lambda: None, lambda: 1, raises)):
                    with self.subTest(tool=tool, status=status, check=index):
                        result, git_after, checks, _ = self.execute(tool,
                            '{}-{}-{}'.format(tool, status, index), check, status=status)
                        self.assertEqual(checks, [0])
                        self.assertEqual(git_after, [])
                        self.assertEqual(result['status'], 'failed')
                        self.assertIn('git_controls_changed', result['warnings'])

    def test_git_observations_disable_execution_controls_and_submodule_dirt(self):
        before = gitutil.head(self.work)
        with mock.patch.object(proc, 'run', wraps=proc.run) as runner:
            gitutil.dirty(self.work)
            gitutil.changed_since(self.work, before, [])
        commands = [call.args[0] for call in runner.call_args_list]
        self.assertTrue(commands)
        for command in commands:
            self.assertEqual(command[:6], ['git', '--no-pager', '-c', 'core.fsmonitor=false',
                                          '-c', 'core.hooksPath=/dev/null'])
            if 'status' in command or 'diff' in command:
                self.assertIn('--ignore-submodules=dirty', command)

    def test_pickling_drops_process_local_comparison_closure(self):
        req = self.request('codex', 'pickle', lambda: True)
        self.assertIsNone(req.__getstate__()['controls_unchanged'])
        restored = pickle.loads(pickle.dumps(req))
        self.assertIsNone(restored.controls_unchanged)
        self.assertEqual(restored.workdir, req.workdir)
        self.assertTrue(req.controls_unchanged())
