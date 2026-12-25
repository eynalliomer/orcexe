"""Paired executor processes over real repositories and anchored ledgers.

Load validation (2026-12-06, macOS arm64, 10 logical CPUs): run this module
with ``python3 -B tests/tools/run_tests.py -s tests/unit -p test_planrun_parallel.py``.
With 20 separate CPU-bound Python processes (``while True: pass``), five
consecutive runs each passed all 32 tests with zero failures/errors/skips at
the default time scale. Durations: 116.91, 120.60, 125.32, 124.71, 125.43 s.
Load workers consumed 5529.55 CPU seconds over 613.17 s and were all stopped.
Under the same load, the unfixed implementation failed both deterministic
publication tests with exit 2, state_tampered and T1 pending (30 others passed).
"""

from contextlib import ExitStack
import inspect
import json
import multiprocessing
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest import mock

from tests.unit.test_gitutil import GitFixture
from tests.unit.test_task import TaskFixture, plan_task
from tests.unit.test_task_l1 import rubric
from tests.unit._timing import roomy
from tests.unit import test_planrun_pairing as pairing
import unittest
from orcexe import isolation, lease, ledger, planning, planrun, route, runguard, task, task_events, task_l1
from orcexe.run import _minimal_result


class SiblingAttemptEndTests(GitFixture):
    PLAN = 'plan-sibling'

    def setUp(self):
        super().setUp()
        self.seed()
        patcher = mock.patch.dict(os.environ, self.env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        task_events.register(ledger)
        self.log = ledger.Ledger(ledger.default_path(self.main))
        self.log.append('plan.proposed', 'T1', dict(plan_id=self.PLAN))
        self.runs = self.main / '.orcexe/runs'
        self.own = self.runs / 'dispatch-own/attempt-1'
        self.own.mkdir(parents=True)
        self.sibling = runguard.Sibling('T2', self.PLAN,
            self.runs / 'dispatch-sibling/task-2', 'refs/heads/orcexe/sibling')
        self.guard = runguard.Guard(self.main, self.runs, self.log, sibling=self.sibling)

    def start(self, run_id='sibling-run', task_id='T2', plan_id=PLAN):
        self.log.append('attempt.started', task_id, dict(plan_id=plan_id, run_id=run_id,
            attempt=1, contract_sha256='a' * 64, tool='codex', model='model', effort='high'))

    def end(self, run_id='sibling-run', task_id='T2'):
        self.log.append('attempt.ended', task_id, dict(run_id=run_id, status='completed',
            exit_code=0, duration_ms=1,
            usage=dict(input=None, cached_read=None, cache_write=None, output=None, reasoning=None),
            warnings=[]))
        record = list(self.log.records(event='attempt.ended'))[-1]
        self.assertNotIn('plan_id', record['data'])

    def reject(self, change):
        with self.assertRaises(isolation.StateTampered) as raised:
            self.guard.run(change, self.own)
        self.assertEqual(raised.exception.tamper_detail, 'ledger: .orcexe/ledger.jsonl')
        self.assertEqual(self.guard.tamper_detail, 'ledger: .orcexe/ledger.jsonl')
        self.assertTrue(self.guard.tampered)
        self.assertTrue((self.main / runguard.MARKER).is_file())
        with self.assertRaises(isolation.StateTampered):
            self.guard.check()

    def test_end_matches_start_in_unchanged_prefix(self):
        self.start()
        self.guard.run(self.end, self.own)
        self.guard.check()
        self.assertFalse((self.main / runguard.MARKER).exists())
        self.assertTrue(self.log.verify_head()['ok'])

    def test_end_matches_earlier_start_in_same_append_window(self):
        def change():
            self.start()
            self.end()
        self.guard.run(change, self.own)
        self.guard.check()
        self.assertFalse((self.main / runguard.MARKER).exists())
        self.assertTrue(self.log.verify_head()['ok'])

    def test_end_with_unknown_run_is_rejected(self):
        self.start(run_id='another-run')
        self.reject(self.end)

    def test_end_matching_start_under_another_plan_is_rejected(self):
        self.start(plan_id='other-plan')
        self.reject(self.end)

    def test_end_matching_start_of_another_task_is_rejected(self):
        self.start(task_id='T3')
        self.reject(self.end)

    def test_non_sibling_end_is_rejected_even_with_matching_start(self):
        self.start(task_id='T1')
        self.reject(lambda: self.end(task_id='T1'))

    def test_end_cannot_match_a_later_start(self):
        def change():
            self.end()
            self.start()
        self.reject(change)

    def test_other_events_without_plan_are_still_rejected(self):
        self.start()
        def change():
            self.end()
            self.log.append('task.state', 'T2',
                {'from': 'running', 'to': 'accepted', 'reason': 'done'})
        self.reject(change)

    def test_other_events_with_another_plan_are_still_rejected(self):
        self.start()
        def change():
            self.end()
            self.log.append('plan.proposed', 'T2', dict(plan_id='other-plan'))
        self.reject(change)


class ParallelRunTests(TaskFixture):
    def setUp(self):
        super().setUp()
        # Separate source and test files keep the declared scopes disjoint.
        for key in ('one', 'two'):
            (self.main / ('src/' + key + '.py')).write_text('VALUE = 1\n')
            (self.main / ('tests/test_' + key + '.py')).write_text(
                'import unittest\nfrom src.' + key + ' import VALUE\n'
                'class ValueTest(unittest.TestCase):\n'
                '    def test_value(self):\n        self.assertEqual(VALUE, 1)\n')
        self.git_run(self.main, 'add', '.')
        self.git_run(self.main, 'commit', '-qm', 'independent tasks')
        self.head = self.git_run(self.main, 'rev-parse', 'HEAD').strip()
        self.saved = self.save([plan_task(key, lane='standard', head_policy='descendant',
            files=dict(allow=['src/' + name + '.py', 'tests/test_' + name + '.py']),
            done=['The value and its test are updated.']) for key, name in (('T1', 'one'), ('T2', 'two'))])
        self.trace = self.directory / 'trace'
        self.trace.mkdir()
        self.mode = 'normal'
        self.judged = []
        self.children = []
        self.grandchildren = []
        self.parent_pid = os.getpid()
        self.descendants = False
        self.detached = False

    def adapter(self):
        active = {}
        cancelled = threading.Event()

        def cancel(run_id):
            if run_id not in active:
                return False
            process, task_id = active.pop(run_id)
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=2)
            (self.trace / (task_id + '.cancelled')).write_text(run_id)
            cancelled.set()
            return True

        def run(request):
            task_id = request.task
            stamp = self.trace / (task_id + '.json')
            if self.detached:
                process = subprocess.Popen([sys.executable, '-B', '-c',
                    'import time; time.sleep(60)'], start_new_session=True)
                active[request.run_id] = (process, task_id)
                (self.trace / (task_id + '.session')).write_text(str(process.pid))
            if self.descendants:
                ready = self.trace / (task_id + '.grandchild')
                self.grandchildren.append(subprocess.Popen([sys.executable, '-B', '-c',
                    'import os,signal,time\nfrom pathlib import Path\n'
                    'signal.signal(signal.SIGTERM, signal.SIG_IGN)\n'
                    'Path(' + repr(str(ready)) + ').write_text(str(os.getpid()))\n'
                    'time.sleep(60)\n']))
                deadline = time.monotonic() + 5
                while not ready.exists() and time.monotonic() < deadline:
                    time.sleep(.01)
                if not ready.exists():
                    raise RuntimeError('grandchild did not start')
            stamp.write_text(json.dumps(dict(pid=os.getpid(), pgid=os.getpgrp(), start=time.monotonic())))
            other = self.trace / (('T2' if task_id == 'T1' else 'T1') + '.json')
            if self.mode != 'sequential':
                deadline = time.monotonic() + 10
                while not other.exists() and time.monotonic() < deadline:
                    time.sleep(.01)
                if not other.exists():
                    raise RuntimeError('executors did not overlap')
            if self.mode == 'die' and task_id == 'T2':
                os._exit(9)
            if self.mode == 'tamper' and task_id == 'T2':
                raise isolation.StateTampered()
            if self.mode == 'foreign-run-file' and task_id == 'T2':
                runs = Path(request.run_dir).parent.parent
                (runs / 'foreign.txt').write_text('unexpected executor write\n')
            if self.mode in ('SIGINT', 'SIGTERM'):
                if task_id == 'T2':
                    os.kill(self.parent_pid, getattr(signal, self.mode))
                if cancelled.wait(20):
                    return _minimal_result(request, 'openai', 'cancelled', [])
            time.sleep(.05)
            root = Path(request.workdir)
            name = 'one' if task_id == 'T1' else 'two'
            (root / ('src/' + name + '.py')).write_text('VALUE = 2\n')
            path = root / ('tests/test_' + name + '.py')
            path.write_text(path.read_text().replace('VALUE, 1', 'VALUE, 2'))
            result = _minimal_result(request, 'openai', 'completed', [])
            result.update(exit_code=0, model_actual=request.model,
                          diff_files=['src/' + name + '.py', 'tests/test_' + name + '.py'])
            task.safe_write_json(Path(request.run_dir) / 'result.json', result, mode=0o600)
            info = json.loads(stamp.read_text())
            info['end'] = time.monotonic()
            stamp.write_text(json.dumps(info))
            return result
        return SimpleNamespace(run=run, cancel=cancel, manifest=SimpleNamespace(family='openai'))

    def run_pair(self, *, timeout=None, evaluations=None, **options):
        real_judge, real_guard = task._judge_attempt, planrun._sibling_guard
        new_context = task._new_task_context

        def judge(ctx, attempt):
            self.assertEqual(os.getpid(), self.parent_pid)
            self.assertFalse(any(p.is_alive() for p in self.children))
            self.judged.append(ctx.task_id)
            if self.mode == 'conflict' and ctx.task_id == 'T2':
                # Give the actual replay an overlapping tree to prove conflict handling.
                (Path(ctx.wt.path) / 'src/one.py').write_text('VALUE = 3\n')
                from orcexe import task_gate
                ctx.observed = task_gate.observe(ctx.main, ctx.wt, ctx.contract['files']['allow'])
                ctx.observed['outside'] = []
            return real_judge(ctx, attempt)

        def guard(ctx, sibling):
            real_guard(ctx, sibling)
            self.assertEqual(sibling.task_id, 'T2' if ctx.task_id == 'T1' else 'T1')
            self.assertEqual(ctx.guard.sibling, sibling)
            self.assertEqual(ctx.main_before, task._main_snapshot(ctx.main, ctx.wt, ctx.dispatch_id,
                chain=ctx.chain, sibling_ref=sibling.branch_ref))
            if os.getpid() == self.parent_pid:
                # No unrelated ref can disappear from the paired snapshot.
                normal = task._main_snapshot(ctx.main, ctx.wt, ctx.dispatch_id, chain=ctx.chain)
                filtered = list(normal)
                filtered[2] = tuple(line for line in normal[2]
                    if line.split(b' ', 1)[0] != sibling.branch_ref.encode())
                self.assertEqual(tuple(filtered), ctx.main_before)

        context = multiprocessing.get_context('fork')
        real_process = context.Process
        def process(*args, **kwargs):
            child = real_process(*args, **kwargs)
            self.children.append(child)
            return child

        with ExitStack() as stack:
            if timeout is not None:
                stack.enter_context(mock.patch.object(task, '_new_task_context',
                    side_effect=lambda *a, **kw: new_context(*a, timeout=timeout, **kw)))
            stack.enter_context(mock.patch.dict(os.environ, self.env, clear=True))
            stack.enter_context(mock.patch.object(task, 'CodexAdapter', side_effect=self.adapter))
            stack.enter_context(mock.patch.object(task, 'ClaudeCodeAdapter', side_effect=self.adapter))
            stack.enter_context(mock.patch.object(isolation, 'evidence', return_value='seatbelt'))
            stack.enter_context(mock.patch.object(task_l1, 'evaluator_chain', return_value=[dict(
                tool='claude-code', model='claude-opus-5-5', effort='high', l1_basis='cross_family')]))
            stack.enter_context(mock.patch.object(route, 'gather_access', return_value=[]))
            stack.enter_context(mock.patch.object(route, 'load_roles', return_value=None))
            stack.enter_context(mock.patch.object(task_l1, 'evaluate',
                return_value=dict(reason=None, rubric=rubric()), side_effect=evaluations))
            stack.enter_context(mock.patch.object(task, '_judge_attempt', side_effect=judge))
            stack.enter_context(mock.patch.object(planrun, '_sibling_guard', side_effect=guard))
            stack.enter_context(mock.patch.object(context, 'Process', side_effect=process))
            stack.enter_context(mock.patch.object(planrun.multiprocessing, 'get_context', return_value=context))
            return planrun.run_plan(self.saved['plan_id'], self.main, parallel=True,
                _load_probe=dict(loadavg=lambda: (99, 99, 0)), **options)

    def assert_clean(self):
        self.assertTrue(self.children)
        self.assertTrue(all(not child.is_alive() and child.exitcode is not None for child in self.children))
        self.assertEqual(lease.active(self.log(), plan_id=self.saved['plan_id']), [])
        self.assertFalse((self.main / '.orcexe/do.lock').exists())

    def test_run_pair_preserves_sibling_guard_and_returns_plan_result(self):
        sibling_appends = runguard.Guard._sibling_appends
        outcome = (dict(state='partial', reason='state_tampered'), 2)

        def run(*args, **kwargs):
            self.assertIs(runguard.Guard._sibling_appends, sibling_appends)
            self.assertEqual(list(self.trace.iterdir()), [])
            return outcome

        with mock.patch.object(planrun, 'run_plan', side_effect=run) as execute:
            self.assertIs(self.run_pair(max_calls=2), outcome)
        execute.assert_called_once_with(self.saved['plan_id'], self.main, parallel=True,
            _load_probe=dict(loadavg=mock.ANY), max_calls=2)
        self.assertEqual(list(self.trace.iterdir()), [])

    def test_executor_overlap_and_parent_acceptance_in_plan_order(self):
        result, code = self.run_pair()
        self.assertEqual((code, result['state']), (0, 'completed'), result)
        self.assertNotIn('tamper_detail', result)
        self.assertEqual(list(self.log().records(event='plan.tampered')), [])
        self.assertEqual(self.judged, ['T1', 'T2'])
        spans = [json.loads((self.trace / (key + '.json')).read_text()) for key in ('T1', 'T2')]
        self.assertEqual(len({span['pid'] for span in spans}), 2)
        self.assertNotIn(self.parent_pid, [span['pid'] for span in spans])
        self.assertTrue(all(span['pid'] == span['pgid'] for span in spans))
        self.assertLess(max(s['start'] for s in spans), min(s['end'] for s in spans))
        accepted = [r for r in self.log().records(event='task.state') if r['data']['to'] == 'accepted']
        self.assertEqual([r['task'] for r in accepted], ['T1', 'T2'])
        self.assertEqual([r['task'] for r in self.log().records(event='task.rebased')], ['T2'])
        for record in self.log().records(event='contract.frozen'):
            contract = task.read_contract(self.main / record['data']['path'], record['data']['contract_sha256'])
            self.assertEqual((contract['head_policy'], contract['head']), ('descendant', self.head))
        self.assertEqual(self.git_run(self.main, 'rev-parse', 'HEAD').strip(), self.head)
        self.assert_clean()

    def assert_sibling_publication_during_observation(self, operation):
        # Force the observer to enumerate an atomic-write temporary, then let
        # its sibling publish it before lstat/open. No scheduler-speed guesses.
        context = multiprocessing.get_context('fork')
        ready, listed, published = (context.Event() for _ in range(3))
        identity = {}
        execute_child = planrun._execute_child
        replace, lstat, open_file = os.replace, Path.lstat, os.open
        write_result = task.safe_write_json

        def child(state, sibling, *args):
            identity.update(task=state['task_id'], sibling=sibling.run_dir)
            return execute_child(state, sibling, *args)

        def publish(source, destination, **options):
            if identity.get('task') == 'T2' and Path(source).name.startswith('.result.json-'):
                ready.set()
                self.assertTrue(listed.wait(roomy()), 'sibling output was never observed')
                replace(source, destination, **options)
                published.set()
            else:
                replace(source, destination, **options)

        def before_read(path):
            path = Path(path)
            if (identity.get('task') == 'T1'
                    and identity['sibling'] in path.parents
                    and path.name.startswith('.result.json-')):
                listed.set()
                self.assertTrue(published.wait(roomy()), 'sibling output was never published')

        def stat_output(path, *args, **options):
            before_read(path)
            return lstat(path, *args, **options)

        def open_output(path, *args, **options):
            before_read(path)
            return open_file(path, *args, **options)

        def write_output(path, *args, **options):
            if identity.get('task') == 'T1' and Path(path).name == 'result.json':
                self.assertTrue(ready.wait(roomy()), 'sibling output was never prepared')
            return write_result(path, *args, **options)

        with mock.patch.object(planrun, '_execute_child', child), \
                mock.patch.object(os, 'replace', side_effect=publish), \
                mock.patch.object(task, 'safe_write_json', side_effect=write_output), \
                mock.patch.object(Path if operation == 'lstat' else os, operation,
                                  stat_output if operation == 'lstat' else open_output):
            self.test_executor_overlap_and_parent_acceptance_in_plan_order()
        self.assertTrue(listed.is_set())
        self.assertTrue(published.is_set())
        self.assertFalse((self.main / runguard.MARKER).exists())

    def test_sibling_atomic_publication_between_listing_and_lstat_is_not_tamper(self):
        self.assert_sibling_publication_during_observation('lstat')

    def test_sibling_atomic_publication_between_lstat_and_open_is_not_tamper(self):
        self.assert_sibling_publication_during_observation('open')

    def test_rebase_conflict_keeps_first_acceptance(self):
        self.mode = 'conflict'
        result, code = self.run_pair()
        self.assertEqual(code, 1, result)
        self.assertEqual([(t['state'], t['reason']) for t in result['tasks']],
                         [('accepted', 'accepted'), ('rejected', 'plan_stale')])
        accepted, = [r for r in self.log().records(event='task.state') if r['data']['to'] == 'accepted']
        self.assertEqual(planrun.chain_tip(self.main, self.saved), accepted['data']['commit'])
        self.assert_clean()

    def test_each_parent_retry_renews_expired_lease_and_cleanup_releases_current_ids(self):
        now = 1000
        execute, judge = task._execute_attempt, task._judge_attempt
        observed = []
        calls = mock.Mock()

        def advance_after_judge(ctx, attempt):
            nonlocal now
            outcome = judge(ctx, attempt)
            if outcome is None:
                now += 62  # Longer than ceil(.25) + 60, without a wall-clock wait.
            return outcome

        def observe_retry(ctx, attempt):
            if os.getpid() == self.parent_pid:
                owned, = [r for r in lease.active(ctx.log, plan_id=ctx.plan_id)
                          if r['task'] == ctx.task_id]
                self.assertEqual(owned['data']['expires_s'], now + 61)
                observed.append((ctx.task_id, attempt, owned['data']['lease_id']))
            return execute(ctx, attempt)

        with mock.patch.object(lease, 'time', SimpleNamespace(time=lambda: now)), \
                mock.patch.object(lease, 'acquire', wraps=lease.acquire) as acquire, \
                mock.patch.object(lease, 'release', wraps=lease.release) as release, \
                mock.patch.object(task, '_judge_attempt', side_effect=advance_after_judge), \
                mock.patch.object(task, '_execute_attempt', side_effect=observe_retry):
            calls.attach_mock(acquire, 'acquire')
            calls.attach_mock(release, 'release')
            result, code = self.run_pair(timeout=.25,
                evaluations=lambda *a, **kw: dict(reason=None, rubric=rubric(False)))

        self.assertEqual(code, 1, result)
        self.assertEqual([(t['state'], t['reason']) for t in result['tasks']],
                         [('exhausted', 'exhausted')] * 2)
        self.assertEqual([(key, attempt) for key, attempt, _ in observed],
                         [('T1', 2), ('T1', 3), ('T2', 2), ('T2', 3)])
        acquisitions = list(self.log().records(event='lease.acquired'))
        self.assertEqual(len(acquisitions), 6)
        self.assertEqual(len({r['data']['lease_id'] for r in acquisitions}), 6)
        self.assertEqual([token for _, _, token in observed],
                         [r['data']['lease_id'] for r in acquisitions[2:]])
        self.assertEqual([call[0] for call in calls.mock_calls],
                         ['acquire'] * 2 + ['release', 'acquire'] * 4 + ['release'] * 2)
        for initial in acquire.call_args_list[:2]:
            matching = [call for call in acquire.call_args_list if call.args[1] == initial.args[1]]
            self.assertEqual(matching, [initial] * 3)
            self.assertEqual(initial.kwargs['ttl_s'], 61)
        self.assertEqual({call.args[1] for call in release.call_args_list[-2:]},
                         {observed[1][2], observed[3][2]})
        self.assert_clean()

    def test_failed_parent_retry_lease_acquisition_rejects_without_executing(self):
        acquire, execute = lease.acquire, task._execute_attempt
        parent_attempts = []
        calls = mock.Mock()
        acquisitions = []

        def refuse_renewal(log, key, globs, **options):
            acquisitions.append(key)
            if acquisitions.count(key) > 1:
                return None
            return acquire(log, key, globs, **options)

        def observe_retry(ctx, attempt):
            if os.getpid() == self.parent_pid:
                parent_attempts.append((ctx.task_id, attempt))
            return execute(ctx, attempt)

        with mock.patch.object(lease, 'acquire', side_effect=refuse_renewal) as acquiring, \
                mock.patch.object(lease, 'release', wraps=lease.release) as releasing, \
                mock.patch.object(task, '_execute_attempt', side_effect=observe_retry):
            calls.attach_mock(acquiring, 'acquire')
            calls.attach_mock(releasing, 'release')
            result, code = self.run_pair(timeout=.25, evaluations=[
                dict(reason=None, rubric=rubric(False)), dict(reason=None, rubric=rubric())])

        self.assertEqual(code, 1, result)
        self.assertEqual([(t['state'], t['reason']) for t in result['tasks']],
                         [('rejected', 'task_running'), ('accepted', 'accepted')])
        self.assertEqual(parent_attempts, [])
        self.assertEqual(acquisitions, ['T1', 'T2', 'T1'])
        self.assertEqual([call[0] for call in calls.mock_calls[:4]],
                         ['acquire', 'acquire', 'release', 'acquire'])
        self.assertEqual(acquiring.call_args_list[2], acquiring.call_args_list[0])
        self.assert_clean()

    def test_child_failure_stops_both_and_tasks_can_resume(self):
        self.mode = 'die'
        result, code = self.run_pair()
        self.assertEqual((code, result['reason']), (70, 'internal_error'), result)
        self.assertEqual([t['state'] for t in result['tasks']], ['interrupted', 'interrupted'])
        self.assertEqual([t['state'] for t in planrun.task_records(self.saved, self.log()).values()],
                         ['interrupted', 'interrupted'])
        self.assertEqual(self.judged, [])
        self.assert_clean()
        self.mode = 'sequential'
        result, code = self.run_pair(resume=True)
        self.assertEqual((code, result['state']), (0, 'completed'), result)

    def assert_signal_cleanup(self, signame):
        self.mode = signame
        result, code = self.run_pair()
        self.assertEqual((code, result['state']), (130, 'interrupted'), result)
        self.assertEqual([t['state'] for t in result['tasks']], ['interrupted', 'interrupted'])
        self.assert_clean()
        self.mode = 'sequential'
        result, code = self.run_pair(resume=True)
        self.assertEqual((code, result['state']), (0, 'completed'), result)

    def test_parent_sigint_stops_both_and_releases_leases(self):
        self.assert_signal_cleanup('SIGINT')

    def test_parent_sigterm_stops_both_and_releases_leases(self):
        self.assert_signal_cleanup('SIGTERM')

    def test_parent_sigterm_cancels_executors_in_separate_sessions_before_cleanup(self):
        self.mode, self.detached = 'SIGTERM', True

        def cleanup_sessions():
            for path in self.trace.glob('*.session'):
                try:
                    os.killpg(int(path.read_text()), signal.SIGKILL)
                except ProcessLookupError:
                    pass

        self.addCleanup(cleanup_sessions)
        release, close = lease.release, task._close_task
        cleanup = []

        def after_stop(action, name, *args, **kwargs):
            sessions = list(self.trace.glob('*.session'))
            self.assertEqual(len(sessions), 2)
            for path in sessions:
                self.assertTrue(path.with_suffix('.cancelled').exists())
                with self.assertRaises(ProcessLookupError):
                    os.kill(int(path.read_text()), 0)
            cleanup.append(name)
            return action(*args, **kwargs)

        with mock.patch.object(lease, 'release', side_effect=lambda *a, **kw:
                after_stop(release, 'release', *a, **kw)), \
                mock.patch.object(task, '_close_task', side_effect=lambda *a, **kw:
                after_stop(close, 'close', *a, **kw)):
            result, code = self.run_pair()
        self.assertEqual((code, result['state']), (130, 'interrupted'), result)
        self.assertEqual(cleanup.count('release'), 2)
        self.assertEqual(cleanup.count('close'), 2)
        self.assertEqual(self.judged, [])
        self.assert_clean()

    def assert_descendants_stopped(self):
        pids = [int(path.read_text()) for path in self.trace.glob('*.grandchild')]
        self.assertEqual(len(pids), 2)
        deadline = time.monotonic() + 3
        remaining = set(pids)
        while remaining and time.monotonic() < deadline:
            for pid in list(remaining):
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    remaining.remove(pid)
            if remaining:
                time.sleep(.01)
        self.assertEqual(remaining, set(), 'live executor grandchildren')
        self.assertTrue(all(not child.is_alive() for child in self.children))

    def assert_tree_cleanup(self, mode, expected_code):
        self.mode, self.descendants = mode, True

        def cleanup_descendants():
            for path in self.trace.glob('*.grandchild'):
                try:
                    os.kill(int(path.read_text()), signal.SIGKILL)
                except ProcessLookupError:
                    pass

        self.addCleanup(cleanup_descendants)
        release, close = lease.release, task._close_task
        cleanup = []

        def after_stop(action, name, *args, **kwargs):
            self.assert_descendants_stopped()
            cleanup.append(name)
            return action(*args, **kwargs)

        with mock.patch.object(lease, 'release', side_effect=lambda *a, **kw:
                after_stop(release, 'release', *a, **kw)), \
                mock.patch.object(task, '_close_task', side_effect=lambda *a, **kw:
                after_stop(close, 'close', *a, **kw)):
            result, code = self.run_pair()
        self.assertEqual(code, expected_code, result)
        self.assertEqual(result.get('reason'),
                         {'die': 'internal_error', 'tamper-result': 'state_tampered'}.get(mode), result)
        self.assertEqual(self.judged, [])
        self.assertEqual(cleanup.count('release'), 2)
        self.assertEqual(cleanup.count('close'), 2)
        self.assert_descendants_stopped()
        self.assertEqual([t['state'] for t in planrun.task_records(self.saved, self.log()).values()],
                         ['interrupted', 'interrupted'])
        self.assert_clean()
        self.mode, self.descendants = 'sequential', False
        result, code = self.run_pair(resume=True)
        self.assertEqual((code, result['state']), (0, 'completed'), result)

    def test_mid_execution_cancel_stops_children_and_grandchildren_before_cleanup(self):
        self.assert_tree_cleanup('SIGTERM', 130)

    def test_child_failure_stops_grandchildren_even_after_leader_exits(self):
        self.assert_tree_cleanup('die', 70)

    def test_state_tampered_stops_children_and_grandchildren_before_cleanup(self):
        execute = task._execute_attempt

        def tampered(ctx, attempt):
            outcome = execute(ctx, attempt)
            if ctx.task_id == 'T2' and self.mode == 'tamper-result':
                return ctx.finish('rejected', 'state_tampered')
            return outcome

        with mock.patch.object(task, '_execute_attempt', side_effect=tampered):
            self.assert_tree_cleanup('tamper-result', 2)

    def test_signal_cannot_split_parent_ledger_append(self):
        append = ledger.Ledger.append
        def interrupted(log, event, key, data):
            record = append(log, event, key, data)
            if event == 'attempt.started' and key == 'T2':
                os.kill(self.parent_pid, signal.SIGTERM)
            return record
        with mock.patch.object(ledger.Ledger, 'append', new=interrupted):
            result, code = self.run_pair()
        self.assertEqual((code, result['state']), (130, 'interrupted'), result)
        self.assertEqual([t['state'] for t in result['tasks']], ['interrupted', 'interrupted'])
        self.assertTrue(self.log().verify_head()['ok'])
        self.assert_clean()

    def assert_child_tamper(self, key, raised=False):
        execute = task._execute_attempt
        def tampered(ctx, attempt):
            if ctx.task_id == key:
                if raised:
                    raise isolation.StateTampered()
                return ctx.finish('rejected', 'state_tampered')
            return execute(ctx, attempt)
        with mock.patch.object(task, '_execute_attempt', side_effect=tampered):
            result, code = self.run_pair()
        self.assertEqual((code, result['reason']), (2, 'state_tampered'), result)
        self.assertEqual(self.judged, [])
        self.assert_clean()

    def test_first_child_tamper_result_stops_before_judging(self):
        self.assert_child_tamper('T1')

    def test_second_child_tamper_result_stops_before_judging(self):
        self.assert_child_tamper('T2')

    def test_child_tamper_exception_stops_before_judging(self):
        self.assert_child_tamper('T2', raised=True)

    def assert_pair_controls_stop(self, *, reported_by=None, drift_index=None):
        execute = task._execute_attempt
        snapshot = task.gate_lite.snapshot_controls
        join = multiprocessing.process.BaseProcess.join
        joined, worktrees, checked = set(), [], []
        after_join = None

        def outcome(ctx, attempt):
            result = execute(ctx, attempt)
            if ctx.task_id == reported_by:
                return ctx.finish('rejected', 'git_controls_changed')
            return result

        def controls(main, wt):
            result = snapshot(main, wt)
            if os.getpid() == self.parent_pid:
                if wt.path not in worktrees:
                    worktrees.append(wt.path)
                if after_join is not None:
                    checked.append(wt.path)
                    if drift_index is not None and wt.path == worktrees[drift_index]:
                        return dict(result, **{'common/config': 'changed after execution'})
            return result

        def joined_child(child, *args, **kwargs):
            nonlocal after_join
            result = join(child, *args, **kwargs)
            if child in self.children and not child.is_alive():
                joined.add(child.pid)
                if len(joined) == 2 and after_join is None:
                    after_join = len(spawn.call_args_list)
            return result

        with mock.patch.object(task, '_execute_attempt', side_effect=outcome), \
                mock.patch.object(task.gate_lite, 'snapshot_controls', side_effect=controls), \
                mock.patch.object(multiprocessing.process.BaseProcess, 'join', new=joined_child), \
                mock.patch.object(subprocess, 'Popen', wraps=subprocess.Popen) as spawn:
            result, code = self.run_pair()

        self.assertIsNotNone(after_join, 'both children must be joined before checking controls')
        main_git = [call.args[0] for call in spawn.call_args_list[after_join:]
                    if Path(call.args[0][0]).name == 'git'
                    and Path(call.kwargs['cwd']) == self.main]
        self.assertEqual(main_git, [], 'Git ran in main after the paired executors joined')
        self.assertEqual((code, result.get('reason')), (2, 'git_controls_changed'), result)
        self.assertEqual(self.judged, [])
        self.assertEqual([(record['state'], record['reason'])
                          for record in planrun.task_records(self.saved, self.log()).values()],
                         [('running', None)] * 2)
        if drift_index is not None:
            self.assertEqual(checked, worktrees[:drift_index + 1])
        self.assertEqual({record['task'] for record in
                          lease.active(self.log(), plan_id=self.saved['plan_id'])}, {'T1', 'T2'})
        self.assertTrue(all(not child.is_alive() and child.exitcode == 0 for child in self.children))
        self.assertFalse((self.main / '.orcexe/do.lock').exists())

    def test_first_child_controls_result_stops_before_main_git(self):
        self.assert_pair_controls_stop(reported_by='T1')

    def test_second_child_controls_result_stops_before_main_git(self):
        self.assert_pair_controls_stop(reported_by='T2')

    def test_first_worktree_controls_drift_stops_before_main_git(self):
        self.assert_pair_controls_stop(drift_index=0)

    def test_second_worktree_controls_drift_stops_before_main_git(self):
        self.assert_pair_controls_stop(drift_index=1)

    def test_guard_detects_foreign_run_file_and_stops_before_judging(self):
        self.mode = 'foreign-run-file'
        result, code = self.run_pair()
        self.assertEqual((code, result['reason']), (2, 'state_tampered'), result)
        self.assertEqual(result.get('tamper_detail'), 'runs: foreign.txt', result)
        event, = self.log().records(event='plan.tampered')
        self.assertEqual((event['task'], event['data']), ('plan',
            dict(plan_id=self.saved['plan_id'], detail='runs: foreign.txt')))
        self.assertNotIn(str(self.main), json.dumps(result))
        self.assertNotIn('unexpected executor write', json.dumps(result))
        self.assertTrue((self.main / runguard.MARKER).exists())
        self.assertEqual(self.judged, [])
        self.assert_clean()

    def test_unexpected_tamper_failure_message_includes_detail(self):
        result = dict(state='partial', reason='state_tampered', tamper_detail='runs: foreign.txt')
        with mock.patch.object(self, 'run_pair', return_value=(result, 2)):
            with self.assertRaises(self.failureException) as caught:
                self.test_executor_overlap_and_parent_acceptance_in_plan_order()
        self.assertIn(result['tamper_detail'], str(caught.exception))

    def test_tamper_result_survives_lease_cleanup_error(self):
        execute = task._execute_attempt
        release = lease.release
        released = []

        def tampered(ctx, attempt):
            if ctx.task_id == 'T2':
                return ctx.finish('rejected', 'state_tampered')
            return execute(ctx, attempt)

        def release_then_fail(*args, **kwargs):
            released.append(args[1])
            release(*args, **kwargs)
            raise OSError('cleanup failed')

        with mock.patch.object(task, '_execute_attempt', side_effect=tampered), \
                mock.patch.object(lease, 'release', side_effect=release_then_fail):
            result, code = self.run_pair()
        self.assertEqual((code, result['reason']), (2, 'state_tampered'), result)
        self.assertEqual(len(released), 2)
        self.assertEqual(self.judged, [])
        self.assert_clean()

    def test_pair_budget_is_counted_in_parent_and_remains_resumable(self):
        result, code = self.run_pair(max_calls=2)
        self.assertEqual((code, result['state'], result['stop_reason'], result['calls']),
                         (1, 'partial', 'budget', 2), result)
        self.assertEqual([t['state'] for t in result['tasks']], ['interrupted', 'interrupted'])
        self.assert_clean()

    def test_single_candidate_uses_existing_dispatch(self):
        self.mode = 'sequential'
        with mock.patch.object(planrun, 'pair_candidates', return_value=['T1']), \
                mock.patch.object(planrun, '_run_pair') as paired:
            result, code = self.run_pair()
        self.assertEqual((code, result['state']), (0, 'completed'), result)
        paired.assert_not_called()
        self.assertEqual(self.children, [])
        self.assertEqual(list(self.log().records(event='plan.paired')), [])
        for record in self.log().records(event='contract.frozen'):
            contract = task.read_contract(self.main / record['data']['path'], record['data']['contract_sha256'])
            self.assertEqual(contract['head_policy'], 'exact')


class ExecutorObservationTests(unittest.TestCase):
    def test_missing_paths_outside_sibling_contents_still_fail(self):
        for filename in (None, '/runs', '/runs/two', '/runs/two-other/output',
                         '/runs/one/result.json', '/runs/foreign.txt',
                         '/runs/two/../one/result.json'):
            for closing in (False, True):
                with self.subTest(filename=filename, closing=closing):
                    error = FileNotFoundError(2, 'missing', filename)
                    guard, lock = mock.Mock(), mock.Mock()
                    guard.sibling = runguard.Sibling('T2', 'plan', Path('/runs/two'), 'ref')
                    guard.observe.side_effect = [None, error] if closing else [error]

                    def run(call, own, with_main):
                        guard.observe(with_main)
                        call()
                        guard.observe(with_main)

                    guard.run.side_effect = run
                    with self.assertRaises(FileNotFoundError) as caught:
                        planrun._ExecutorGuard(guard, lock).run(mock.Mock(), Path('/runs/one'))
                    self.assertIs(caught.exception, error)
                    self.assertEqual(guard.observe.call_count, 2 if closing else 1)
                    self.assertEqual(lock.acquire.call_count, 2 if closing else 1)
                    self.assertEqual(lock.release.call_count, lock.acquire.call_count)


class ChildSignalTests(unittest.TestCase):
    def run_child(self, trigger, *, run_id='executor', active_run_id=None, cancel=True, error=None,
                  on_close=None, on_unblock=None, events=None):
        state = dict(main=Path('/unused'), main_before=(), selection=dict(tool='codex'),
                     received=None, deferred=True, run_id=run_id, active_run_id=active_run_id)
        handlers = {}
        adapter = SimpleNamespace(cancel=mock.Mock(return_value=cancel))
        connection = mock.Mock()
        if events is None:
            events = []

        def install(sig, handler):
            events.append(('handler', sig))
            handlers[sig] = handler

        def mask(how, signals):
            events.append(('mask', how, set(signals)))
            if on_unblock is not None and how == signal.SIG_UNBLOCK:
                on_unblock(handlers)
            return set()

        def close():
            events.append(('close',))
            if on_close is not None:
                on_close(handlers)

        connection.close.side_effect = close

        def guard(ctx, sibling):
            events.append(('guard',))
            trigger(ctx, handlers)
            ctx.guard = mock.Mock()

        with mock.patch.object(planrun.os, 'setpgid'), \
                mock.patch.object(planrun.signal, 'signal', side_effect=install), \
                mock.patch.object(planrun.signal, 'pthread_sigmask', side_effect=mask), \
                mock.patch.object(planrun.ledger, 'Ledger'), \
                mock.patch.object(planrun, '_ExecutorLog'), \
                mock.patch.object(planrun, '_sibling_guard', side_effect=guard), \
                mock.patch.object(task, 'CodexAdapter', return_value=adapter), \
                mock.patch.object(task, '_execute_attempt', return_value=None, side_effect=error) as execute:
            planrun._execute_child(state, mock.Mock(), connection, 1, mock.Mock())
        self.assertEqual(set(handlers), {signal.SIGINT, signal.SIGTERM, signal.SIGHUP})
        connection.close.assert_called_once_with()
        return adapter, connection, execute

    def test_child_unblocks_immediately_after_handlers_and_never_masks_at_exit(self):
        events = []
        self.run_child(lambda *args: None, events=events)
        signals = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
        self.assertEqual(events, [('handler', sig) for sig in signals] + [
            ('mask', signal.SIG_UNBLOCK, set(signals)), ('guard',), ('close',)])
        self.assertEqual(list(inspect.signature(planrun._execute_child).parameters),
                         ['state', 'sibling', 'connection', 'attempt', 'transition_lock'])

    def test_pending_child_stop_is_handled_before_executor_work(self):
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            with self.subTest(signal=sig):
                adapter, connection, execute = self.run_child(lambda *args: None, run_id=None,
                    on_unblock=lambda handlers: handlers[sig](sig, None))
                adapter.cancel.assert_not_called()
                execute.assert_not_called()
                connection.send.assert_called_once_with(('error', 'cancelled'))

    def test_child_signals_at_close_neither_cancel_nor_escape_after_success_or_error(self):
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            for cancel in (False, True):
                for error in (None, ValueError('executor failed')):
                    with self.subTest(signal=sig, cancel=cancel, error=error):
                        contexts, escaped = [], []

                        def close(handlers):
                            try:
                                handlers[sig](sig, None)
                            except BaseException as caught:
                                escaped.append(caught)

                        adapter, _, _ = self.run_child(lambda ctx, handlers: contexts.append(ctx),
                            cancel=cancel, error=error, on_close=close)
                        self.assertEqual(escaped, [], 'a finished child escaped into parent cleanup')
                        self.assertIsNone(contexts[0].received)
                        adapter.cancel.assert_not_called()

    def test_child_signals_cancel_active_run_even_when_deferred(self):
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            for active_run_id in (None, 'active-executor'):
                with self.subTest(signal=sig, active_run_id=active_run_id):
                    def trigger(ctx, handlers):
                        handlers[sig](sig, None)
                        self.assertEqual(ctx.received, sig)
                        handlers[sig](sig, None)  # Repeated signals do not cancel twice.

                    adapter, connection, execute = self.run_child(
                        trigger, active_run_id=active_run_id)
                    adapter.cancel.assert_called_once_with(active_run_id or 'executor')
                    execute.assert_called_once()
                    self.assertEqual(connection.send.call_args.args[0][0], 'done')

    def test_child_without_active_run_stops_before_executor_work(self):
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            with self.subTest(signal=sig):
                def trigger(ctx, handlers):
                    handlers[sig](sig, None)

                adapter, connection, execute = self.run_child(trigger, run_id=None)
                adapter.cancel.assert_not_called()
                execute.assert_not_called()
                connection.send.assert_called_once_with(('error', 'cancelled'))

    def test_child_stops_when_adapter_cannot_cancel(self):
        def trigger(ctx, handlers):
            handlers[signal.SIGTERM](signal.SIGTERM, None)

        adapter, connection, execute = self.run_child(trigger, cancel=False)
        adapter.cancel.assert_called_once_with('executor')
        execute.assert_not_called()
        connection.send.assert_called_once_with(('error', 'cancelled'))

    def test_child_sends_tamper_detail_without_changing_other_error_messages(self):
        for detail in (None, 'runs: foreign.txt'):
            with self.subTest(detail=detail):
                _, connection, _ = self.run_child(lambda *args: None,
                    error=isolation.StateTampered(detail))
                connection.send.assert_called_once_with(('error', 'state_tampered', detail))

    def test_child_ledger_tamper_still_sends_a_tamper_error(self):
        _, connection, _ = self.run_child(lambda *args: None,
            error=ledger.ForeignRecord())
        connection.send.assert_called_once_with(('error', 'state_tampered',
            'ledger: .orcexe/ledger.jsonl'))


class PairStartSignalTests(unittest.TestCase):
    def assert_start_mask(self, failure=None):
        signals = {signal.SIGINT, signal.SIGTERM, signal.SIGHUP}
        # Preserve both an unrelated signal and an already blocked stop signal.
        old_mask = {signal.SIGUSR1, signal.SIGTERM}
        current_mask, events = set(old_mask), []
        context = mock.Mock()
        contexts = [SimpleNamespace(task_id=key, plan_id='plan', directory=Path('/unused') / key,
            wt=SimpleNamespace(branch=key), contract=dict(files=dict(allow=[key])),
            dispatch_id=key, timeout=1, received=None, start=0, frozen=False, state='running')
            for key in ('T1', 'T2')]
        children = [mock.Mock(pid=101 + index) for index in range(2)]
        connections = [(mock.Mock(), mock.Mock()) for _ in contexts]
        context.Process.side_effect = children
        context.Pipe.side_effect = connections
        stop = RuntimeError('stop after launch')

        def mask(how, values):
            nonlocal current_mask
            previous = set(current_mask)
            events.append(('mask', how, set(values)))
            if how == signal.SIG_BLOCK:
                current_mask.update(values)
            elif how == signal.SIG_SETMASK:
                current_mask = set(values)
            else:
                self.fail('unexpected signal mask operation')
            return previous

        def start(index):
            events.append(('start', index, set(current_mask)))
            if failure == 'start':
                raise stop

        def setpgid(pid, pgid):
            events.append(('setpgid', pid, pgid, set(current_mask)))
            if failure == 'setpgid':
                raise stop
            if failure == 'setpgid_oserror':
                raise OSError('child already established its group')

        for index, child in enumerate(children):
            child.start.side_effect = lambda index=index: start(index)
            child.is_alive.return_value = False
            connections[index][1].close.side_effect = lambda index=index: events.append(
                ('close', index, set(current_mask)))

        with mock.patch.object(planrun.multiprocessing, 'get_context', return_value=context), \
                mock.patch.object(planrun.signal, 'signal'), \
                mock.patch.object(planrun.signal, 'pthread_sigmask', side_effect=mask), \
                mock.patch.object(planrun.os, 'setpgid', side_effect=setpgid), \
                mock.patch.object(planrun.os, 'killpg'), \
                mock.patch.object(task, '_new_task_context', side_effect=contexts), \
                mock.patch.object(task, '_prepare_task', return_value=None), \
                mock.patch.object(task, '_close_task'), \
                mock.patch.object(task.gate_lite, 'snapshot_controls'), \
                mock.patch.object(planrun, '_sibling_guard'), \
                mock.patch.object(lease, 'acquire', side_effect=['lease1', 'lease2']), \
                mock.patch.object(lease, 'release'), \
                mock.patch.object(planrun, 'wait_connections', side_effect=stop):
            with self.assertRaises(RuntimeError) as caught:
                planrun._run_pair(Path('/unused'), dict(plan_id='plan'), mock.Mock(), ['T1', 'T2'],
                    resume=False, budget=None, load_max=0, load_probe=None)
        self.assertIs(caught.exception, stop)
        expected = []
        count = 1 if failure in ('start', 'setpgid') else 2
        for index in range(count):
            expected.extend([('mask', signal.SIG_BLOCK, signals),
                             ('start', index, old_mask | signals)])
            if failure != 'start':
                expected.append(('setpgid', children[index].pid, children[index].pid,
                                 old_mask | signals))
            expected.extend([('mask', signal.SIG_SETMASK, old_mask), ('close', index, old_mask)])
        self.assertEqual(events, expected)
        self.assertEqual(current_mask, old_mask)
        self.assertEqual(context.Process.call_count, count)
        for call in context.Process.call_args_list:
            self.assertIs(call.kwargs['target'], planrun._execute_child)
            self.assertEqual(len(call.kwargs['args']), 5)

    def test_parent_masks_both_starts_and_process_groups_then_restores_original_mask(self):
        self.assert_start_mask()

    def test_parent_restores_original_mask_when_start_or_setpgid_raises(self):
        for failure in ('start', 'setpgid', 'setpgid_oserror'):
            with self.subTest(failure=failure):
                self.assert_start_mask(failure)


class TamperDetailTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.main = Path(temporary.name)
        (self.main / '.orcexe/runs/own').mkdir(parents=True)
        self.runs = self.main / '.orcexe/runs'
        self.own = self.runs / 'own'
        self.log = mock.Mock(path=self.main / '.orcexe/ledger.jsonl')
        self.log.path.write_text('private ledger bytes')
        self.log._anchor.return_value = None
        marker = mock.patch.object(ledger, 'write_marker')
        marker.start()
        self.addCleanup(marker.stop)

    def assert_tamper(self, change, detail):
        guard = runguard.Guard(self.main, self.runs, self.log)
        with self.assertRaises(isolation.StateTampered) as caught:
            guard.run(change, self.own)
        self.assertEqual(str(caught.exception), 'state_tampered')
        self.assertEqual(caught.exception.tamper_detail, detail)
        self.assertNotIn(str(self.main), detail)
        self.assertNotIn('private', detail)
        with self.assertRaises(isolation.StateTampered) as sticky:
            guard.check()
        self.assertEqual(sticky.exception.tamper_detail, detail)

    def test_exception_detail_is_optional_and_does_not_change_reason(self):
        for detail in (None, 'ledger: .orcexe/ledger.jsonl'):
            error = isolation.StateTampered(detail)
            self.assertEqual(str(error), 'state_tampered')
            self.assertEqual(error.tamper_detail, detail)
            self.assertFalse(hasattr(error, 'detail'))

    def test_details_are_bounded_and_escape_control_characters(self):
        for path in ('line\nbreak\t\x1b.txt', 'nested/' * 50 + 'foreign.txt'):
            with self.subTest(path=path):
                target = self.runs / path
                target.parent.mkdir(parents=True, exist_ok=True)
                guard = runguard.Guard(self.main, self.runs, self.log)
                with self.assertRaises(isolation.StateTampered) as caught:
                    guard.run(lambda: target.write_text('private output'), self.own)
                detail = caught.exception.tamper_detail
                self.assertTrue(detail.startswith('runs: '), detail)
                self.assertLessEqual(len(detail), 240)
                self.assertTrue(all(c.isprintable() for c in detail), repr(detail))
                self.assertNotIn(str(self.main), detail)
                self.assertNotIn('private output', detail)
                target.unlink()

    def test_ledger_check_precedes_controls_and_run_tree(self):
        def change():
            self.log.path.write_text('private replacement bytes')
            (self.main / '.orcexe/do.lock').write_text('private lock')
            (self.runs / 'foreign.txt').write_text('private output')
        self.assert_tamper(change, 'ledger: .orcexe/ledger.jsonl')

    def test_head_change_names_ref_without_its_value(self):
        anchor = self.log._anchor.return_value = mock.Mock()
        anchor.read.return_value = 'private head before'
        self.assert_tamper(lambda: setattr(anchor.read, 'return_value', 'private head after'),
                           'head: ' + ledger.HEAD_REF)

    def test_each_control_change_names_only_control_path(self):
        for name in ('do.lock', 'do.reclaim'):
            with self.subTest(name=name):
                path = self.main / '.orcexe' / name
                self.assert_tamper(lambda: path.write_text('private control'), 'controls: .orcexe/' + name)
                path.unlink()

    def test_run_changes_name_first_disallowed_relative_path(self):
        for operation in ('create', 'rewrite', 'remove', 'kind'):
            with self.subTest(operation=operation):
                path = self.runs / 'a.txt'
                if operation != 'create':
                    path.write_text('private original')
                def change():
                    (self.runs / 'z.txt').write_text('private other output')
                    if operation in ('remove', 'kind'):
                        path.unlink()
                        if operation == 'kind':
                            path.mkdir()
                    else:
                        path.write_text('private replacement')
                self.assert_tamper(change, 'runs: a.txt')
                if path.is_dir():
                    path.rmdir()
                else:
                    path.unlink(missing_ok=True)
                (self.runs / 'z.txt').unlink()

    def test_observation_error_excludes_exception_text_and_absolute_path(self):
        for closing in (False, True):
            with self.subTest(closing=closing):
                fingerprint = runguard.fingerprint
                error = FileNotFoundError(2, 'private error text', str(self.runs / 'missing.txt'))
                with mock.patch.object(runguard, 'fingerprint',
                        side_effect=[fingerprint(self.runs), error] if closing else error):
                    self.assert_tamper(lambda: None, 'runs: missing.txt')

    def test_isolation_preserves_snapshot_detail_through_guarded_wrapper(self):
        path = self.main / '.orcexe/control.json'
        path.write_text('private original')

        @isolation.guarded
        def gate(*, repo_path):
            try:
                isolation.run(['fake'], cwd=repo_path, env={})
            except isolation.StateTampered:
                raise RuntimeError('gate swallowed tamper')

        with mock.patch.object(isolation, 'backend', return_value='none'), \
                mock.patch.object(isolation, 'verify'), \
                mock.patch.object(isolation.proc, 'run', side_effect=lambda *a, **kw:
                    path.write_text('private replacement')):
            with self.assertRaises(isolation.StateTampered) as caught:
                gate(repo_path=self.main)
        self.assertEqual(caught.exception.tamper_detail, 'snapshot: .orcexe/control.json')
        self.assertEqual(str(caught.exception), 'state_tampered')

    def test_isolation_snapshot_read_errors_name_only_relative_path(self):
        path = self.main / '.orcexe/control.json'
        path.write_text('private control data')
        original = os.open

        def fail_control_read(filename, *args, **kwargs):
            if Path(filename) == path:
                raise PermissionError(13, 'private error data', str(path))
            return original(filename, *args, **kwargs)

        with mock.patch.object(os, 'open', side_effect=fail_control_read):
            with self.assertRaises(isolation.StateTampered) as caught:
                isolation.snapshot(self.main)
        self.assertEqual(str(caught.exception), 'state_tampered')
        self.assertEqual(caught.exception.tamper_detail, 'snapshot: .orcexe/control.json')

    def test_isolation_verification_names_marker_or_ledger(self):
        with mock.patch.object(ledger, 'Ledger') as log:
            log.return_value.verify.side_effect = ValueError('private ledger data')
            with self.assertRaises(isolation.StateTampered) as caught:
                isolation.verify(self.main)
        self.assertEqual(caught.exception.tamper_detail, 'ledger: .orcexe/ledger.jsonl')
        (self.main / '.orcexe/state-tampered').touch()
        with self.assertRaises(isolation.StateTampered) as caught:
            isolation.verify(self.main)
        self.assertEqual(caught.exception.tamper_detail, 'marker: .orcexe/state-tampered')


class PlanTamperEventTests(unittest.TestCase):
    setUp = pairing.PairingRunTests.setUp
    dispatch = pairing.PairingRunTests.dispatch

    def test_sequential_tamper_does_not_append_parallel_event(self):
        with mock.patch.object(task, 'run_task', side_effect=isolation.StateTampered('runs: foreign.txt')):
            result, code = planrun.run_plan('p')
        self.assertEqual((code, result.get('reason')), (2, 'state_tampered'), result)
        self.assertNotIn('tamper_detail', result)
        self.assertNotIn('detail', result)
        self.assertEqual(list(self.log.records(event='plan.tampered')), [])

    def test_tamper_detail_survives_unwritable_or_damaged_ledger(self):
        append_record = self.log.append
        for failure in (OSError('private write error'), ValueError('private invalid data'),
                        ledger.LedgerError('ledger_corrupt')):
            def append_or_fail(event, *args, **kwargs):
                if event == 'plan.tampered':
                    raise failure
                return append_record(event, *args, **kwargs)

            with self.subTest(failure=type(failure).__name__), \
                    mock.patch.object(planrun, '_parallel_supported', return_value=True), \
                    mock.patch.object(planrun, '_run_pair',
                        side_effect=isolation.StateTampered('runs: foreign.txt')), \
                    mock.patch.object(self.log, 'append', side_effect=append_or_fail) as append:
                result, code = planrun.run_plan('p', parallel=True)
                self.assertEqual((code, result.get('reason'), result.get('tamper_detail')),
                    (2, 'state_tampered', 'runs: foreign.txt'), result)
                append.assert_called_with('plan.tampered', 'plan',
                    dict(plan_id='p', detail='runs: foreign.txt'))

    def test_tamper_event_registration_is_idempotent(self):
        import runpy
        shape = ledger._SHAPES['plan.tampered']
        runpy.run_path(planrun.__file__)
        self.assertIs(ledger._SHAPES['plan.tampered'], shape)


class SequentialTamperCompatibilityTests(TaskFixture):
    def assert_tamper_recovery(self, **options):
        code, result, error = self.invoke(**options)
        self.assertEqual((code, result['reason']), (1, 'state_tampered'), result)
        self.assertNotIn('detail', result)
        self.assertIn(ledger.TAMPER_HINT, error)
        self.assertNotIn(planning.UNANCHORED_HINT, error)
        self.assertNotIn('detail:', error)

    def test_existing_marker_does_not_append_tamper_events(self):
        (self.main / runguard.MARKER).touch()
        before = self.log().path.read_bytes()
        for parallel in (False, True):
            with self.subTest(parallel=parallel), mock.patch.dict(os.environ, self.env, clear=True):
                result, code = planrun.run_plan(self.saved['plan_id'], self.main, parallel=parallel)
                self.assertEqual((code, result.get('reason')), (2, 'state_tampered'), result)
                self.assertNotIn('tamper_detail', result)
                self.assertNotIn('detail', result)
                self.assertEqual(self.log().path.read_bytes(), before)

    def test_existing_marker_keeps_sequential_repair_guidance(self):
        (self.main / runguard.MARKER).touch()
        self.assert_tamper_recovery()
        self.assertEqual(self.requests, [])

    def test_run_guard_tamper_keeps_sequential_repair_guidance(self):
        def tamper(request):
            (self.main / '.orcexe/runs/foreign.txt').write_text('unexpected output')
        self.assert_tamper_recovery(after=tamper)


class SequentialCompatibilityTests(unittest.TestCase):
    setUp = pairing.PairingRunTests.setUp
    dispatch = pairing.PairingRunTests.dispatch
    test_default_and_false_match_pre_pairing_result_and_ledger_bytes = (
        pairing.PairingRunTests.test_default_and_false_match_pre_pairing_result_and_ledger_bytes)

    def test_parallel_off_does_not_check_process_support(self):
        with mock.patch.object(planrun, '_parallel_supported', side_effect=AssertionError('support probe')):
            self.test_default_and_false_match_pre_pairing_result_and_ledger_bytes()


class ParallelFallbackTests(unittest.TestCase):
    setUp = pairing.PairingRunTests.setUp
    dispatch = pairing.PairingRunTests.dispatch

    def assert_fallback(self, unavailable):
        def interrupted(identifier, key, main, **options):
            self.assertEqual(key, 'T1')
            self.log.append('task.state', key, dict(plan_id=identifier, reason='cancelled',
                **{'from': 'pending', 'to': 'interrupted'}))
            return dict(state='interrupted', reason='cancelled', exit_code=130)

        with unavailable, \
                mock.patch.object(planrun, 'pair_candidates') as decide, \
                mock.patch.object(planrun, '_run_pair') as paired, \
                mock.patch.object(planrun.multiprocessing, 'get_context') as context:
            self.run_task.side_effect = interrupted
            result, code = planrun.run_plan('p', parallel=True)
            self.assertEqual((code, result['state']), (130, 'interrupted'), result)
            self.run_task.side_effect = self.dispatch
            result, code = planrun.run_plan('p', parallel=True, resume=True)
            self.assertEqual((code, result['state'], self.calls), (0, 'completed', ['T1', 'T2']), result)
            before = self.log.path.read_bytes()
            self.assertEqual(planrun.run_plan('p', parallel=True, resume=True), (result, code), result)
            self.assertEqual(self.log.path.read_bytes(), before)
            decide.assert_not_called()
            paired.assert_not_called()
            context.assert_not_called()
        self.probe.assert_not_called()
        self.assertEqual(list(self.log.records(event='plan.paired')), [])
        note, = self.log.records(event='plan.parallel_unavailable')
        self.assertEqual((note['task'], note['data']), ('plan',
            dict(plan_id='p', reason='fork_or_process_groups_unavailable')))
        self.assertTrue(self.log.verify()['ok'])

    def test_no_fork_runs_sequentially_and_records_note_once_across_resume(self):
        self.assert_fallback(mock.patch.object(planrun.multiprocessing, 'get_all_start_methods',
                                               return_value=['spawn']))

    def test_no_process_groups_runs_sequentially_and_records_note_once_across_resume(self):
        self.assert_fallback(mock.patch.object(planrun.os, 'killpg', None))


class ParallelSupportTests(unittest.TestCase):
    def test_support_requires_posix_fork_and_both_group_operations(self):
        with mock.patch.object(planrun.os, 'name', 'posix'), \
                mock.patch.object(planrun.multiprocessing, 'get_all_start_methods', return_value=['fork']):
            self.assertTrue(planrun._parallel_supported())
            for name in ('fork', 'setpgid', 'killpg'):
                with self.subTest(missing=name), mock.patch.object(planrun.os, name, None):
                    self.assertFalse(planrun._parallel_supported())
            with mock.patch.object(planrun.os, 'name', 'nt'):
                self.assertFalse(planrun._parallel_supported())

    def test_fallback_note_remembers_only_successful_appends_and_is_scoped_by_plan(self):
        log, seen = mock.Mock(), set()
        log.append.side_effect = [OSError('write failed'), None, None, None]
        with self.assertRaises(OSError):
            planrun._record_parallel_unavailable(log, seen, 'p')
        self.assertEqual(seen, set())
        for identifier in ('p', 'p', 'q', None, None):
            planrun._record_parallel_unavailable(log, seen, identifier)
        self.assertEqual(log.append.call_count, 4)
        self.assertEqual(log.append.call_args.args, ('plan.parallel_unavailable', 'plan',
            dict(reason='fork_or_process_groups_unavailable')))

    def test_fallback_note_registration_is_idempotent(self):
        import runpy
        shape = ledger._SHAPES['plan.parallel_unavailable']
        runpy.run_path(planrun.__file__)
        self.assertIs(ledger._SHAPES['plan.parallel_unavailable'], shape)
