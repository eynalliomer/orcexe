"""Paired executor processes over real repositories and anchored ledgers."""

from contextlib import ExitStack
import json
import multiprocessing
import os
from pathlib import Path
import signal
import time
from types import SimpleNamespace
from unittest import mock

from tests.unit.test_task import TaskFixture, plan_task
from tests.unit.test_task_l1 import rubric
from tests.unit import test_planrun_pairing as pairing
import unittest
from orcexe import isolation, lease, ledger, planrun, route, runguard, task, task_l1
from orcexe.run import _minimal_result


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
        self.parent_pid = os.getpid()

    def adapter(self):
        def run(request):
            task_id = request.task
            stamp = self.trace / (task_id + '.json')
            stamp.write_text(json.dumps(dict(pid=os.getpid(), start=time.monotonic())))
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
                time.sleep(20)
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
        return SimpleNamespace(run=run, manifest=SimpleNamespace(family='openai'))

    def run_pair(self, **options):
        real_judge, real_guard = task._judge_attempt, planrun._sibling_guard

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
            stack.enter_context(mock.patch.dict(os.environ, self.env, clear=True))
            stack.enter_context(mock.patch.object(task, 'CodexAdapter', side_effect=self.adapter))
            stack.enter_context(mock.patch.object(task, 'ClaudeCodeAdapter', side_effect=self.adapter))
            stack.enter_context(mock.patch.object(isolation, 'evidence', return_value='seatbelt'))
            stack.enter_context(mock.patch.object(task_l1, 'evaluator_chain', return_value=[dict(
                tool='claude-code', model='claude-opus-5-5', effort='high', l1_basis='cross_family')]))
            stack.enter_context(mock.patch.object(route, 'gather_access', return_value=[]))
            stack.enter_context(mock.patch.object(route, 'load_roles', return_value=None))
            stack.enter_context(mock.patch.object(task_l1, 'evaluate', return_value=dict(reason=None, rubric=rubric())))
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

    def test_executor_overlap_and_parent_acceptance_in_plan_order(self):
        result, code = self.run_pair()
        self.assertEqual((code, result['state']), (0, 'completed'), result)
        self.assertEqual(self.judged, ['T1', 'T2'])
        spans = [json.loads((self.trace / (key + '.json')).read_text()) for key in ('T1', 'T2')]
        self.assertEqual(len({span['pid'] for span in spans}), 2)
        self.assertNotIn(self.parent_pid, [span['pid'] for span in spans])
        self.assertLess(max(s['start'] for s in spans), min(s['end'] for s in spans))
        accepted = [r for r in self.log().records(event='task.state') if r['data']['to'] == 'accepted']
        self.assertEqual([r['task'] for r in accepted], ['T1', 'T2'])
        self.assertEqual([r['task'] for r in self.log().records(event='task.rebased')], ['T2'])
        for record in self.log().records(event='contract.frozen'):
            contract = task.read_contract(self.main / record['data']['path'], record['data']['contract_sha256'])
            self.assertEqual((contract['head_policy'], contract['head']), ('descendant', self.head))
        self.assertEqual(self.git_run(self.main, 'rev-parse', 'HEAD').strip(), self.head)
        self.assert_clean()

    def test_rebase_conflict_keeps_first_acceptance(self):
        self.mode = 'conflict'
        result, code = self.run_pair()
        self.assertEqual(code, 1, result)
        self.assertEqual([(t['state'], t['reason']) for t in result['tasks']],
                         [('accepted', 'accepted'), ('rejected', 'plan_stale')])
        accepted, = [r for r in self.log().records(event='task.state') if r['data']['to'] == 'accepted']
        self.assertEqual(planrun.chain_tip(self.main, self.saved), accepted['data']['commit'])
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

    def test_guard_detects_foreign_run_file_and_stops_before_judging(self):
        self.mode = 'foreign-run-file'
        result, code = self.run_pair()
        self.assertEqual((code, result['reason']), (2, 'state_tampered'), result)
        self.assertTrue((self.main / runguard.MARKER).exists())
        self.assertEqual(self.judged, [])
        self.assert_clean()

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


class SequentialCompatibilityTests(unittest.TestCase):
    setUp = pairing.PairingRunTests.setUp
    dispatch = pairing.PairingRunTests.dispatch
    test_default_and_false_match_pre_pairing_result_and_ledger_bytes = (
        pairing.PairingRunTests.test_default_and_false_match_pre_pairing_result_and_ledger_bytes)
