"""Phase extraction must preserve the CLI's lifecycle and cleanup."""

import ast
import inspect
import json
from pathlib import Path
import signal
import textwrap
import unittest
from unittest import mock

from tests.unit.test_task import TaskFixture, plan_task
from orcexe import gate_lite, isolation, ledger, planrun, task, task_gate, task_l0, task_l1, worktree


class PhaseLifecycleTests(TaskFixture):
    def fast_task(self):
        self.saved = self.save([plan_task()])
        self.actions.write_text(json.dumps([{'README.md': 'Corrected\n'}]))

    def assert_events(self, expected):
        records = list(self.log().records())
        self.assertEqual([r['event'] for r in records], expected)
        frozen = records[0]['data']
        self.assertEqual(frozen['plan_id'], self.saved['plan_id'])
        self.assertEqual(frozen['head'], self.head)
        self.assertEqual(set(frozen), {'plan_id', 'contract_sha256', 'path', 'head'})
        dispatch = Path(frozen['path']).parent.name
        current_run = None
        for record in records[1:]:
            data = record['data']
            if record['event'] == 'attempt.started':
                if current_run is None:
                    self.assertEqual(data['run_id'], dispatch + '-r' + str(data['attempt']))
                current_run = data['run_id']
                self.assertRegex(current_run, r'^task-[0-9a-f]{16}-r' + str(data['attempt']) + '$')
            if record['event'] == 'attempt.ended':
                self.assertIn('status', data)
                self.assertIn('warnings', data)
                self.assertEqual(data['run_id'], current_run)
                continue
            self.assertEqual(data['plan_id'], self.saved['plan_id'])
            if 'attempt' in data:
                self.assertEqual(data['run_id'], current_run)
            if record['event'] == 'attempt.started':
                self.assertEqual(data['contract_sha256'], frozen['contract_sha256'])
                self.assertEqual({k: data[k] for k in ('tool', 'model', 'effort')},
                                 self.saved['tasks'][0]['route'])
        self.assertTrue(self.log().verify()['ok'])
        self.assertFalse((self.main / '.orcexe/do.lock').exists())
        return records

    def assert_summary(self, result, state, reason, attempts):
        self.assertEqual((result['state'], result['reason'], result['attempts']),
                         (state, reason, attempts), result)
        self.assertEqual(result['schema'], 'orcexe.task.v1')
        self.assertEqual((result['task_id'], result['plan_id']), ('T1', self.saved['plan_id']))
        self.assertEqual(result['contract_sha256'],
                         list(self.log().records(event='contract.frozen'))[0]['data']['contract_sha256'])
        self.assertIsNone(result['escalation'])
        self.assertIsNone(result['l1'])
        self.assertEqual(set(result), {'schema', 'task_id', 'plan_id', 'state', 'reason',
                                      'attempts', 'contract_sha256', 'escalation', 'land', 'l1'})

    def test_accepted_event_sequence(self):
        self.fast_task()
        with mock.patch.object(isolation, 'evidence', return_value='seatbelt'):
            code, result, error = self.invoke()
        self.assertEqual((code, error), (0, ''))
        self.assert_summary(result, 'accepted', None, 1)
        records = self.assert_events(['contract.frozen', 'attempt.started', 'attempt.ended',
                                     'gate.passed', 'task.state'])
        self.assertEqual(records[2]['data']['status'], 'completed')
        self.assertEqual(records[3]['data']['reason'], None)
        self.assertEqual(records[4]['data'], dict(plan_id=self.saved['plan_id'],
                         **{'from': 'gate.passed', 'to': 'accepted'}, reason='accepted',
                         commit=self.git_run(self.main, 'rev-parse', result['land']['ref']).strip()))
        self.assert_landing_message(result, self.saved['tasks'][0]['goal'])

    def test_rejected_then_accepted_event_sequence(self):
        self.fast_task()
        with mock.patch.object(isolation, 'evidence', return_value='seatbelt'):
            code, result, error = self.invoke(run_statuses=('timeout',))
        self.assertEqual((code, error), (0, ''))
        self.assert_summary(result, 'accepted', None, 2)
        records = self.assert_events(['contract.frozen', 'attempt.started', 'attempt.ended',
                                     'gate.failed', 'attempt.started', 'attempt.ended',
                                     'gate.passed', 'task.state'])
        self.assertEqual([records[i]['data']['status'] for i in (2, 5)], ['timeout', 'completed'])
        self.assertEqual(records[3]['data']['reason'], 'timeout')
        self.assertEqual(self.requests[0].workdir, self.requests[1].workdir)
        self.assertIn('"attempt": 1', self.briefs[1])

    def test_cancelled_event_sequence_and_resume(self):
        self.fast_task()
        previous = signal.getsignal(signal.SIGINT)

        def cancel(request):
            signal.getsignal(signal.SIGINT)(signal.SIGINT, None)

        code, result, _ = self.invoke(before=cancel)
        self.assertEqual(code, 130)
        self.assert_summary(result, 'interrupted', 'cancelled', 1)
        self.assertIsNone(result['land'])
        records = self.assert_events(['contract.frozen', 'attempt.started', 'attempt.ended',
                                     'gate.failed', 'task.state'])
        self.assertEqual(records[2]['data']['status'], 'cancelled')
        self.assertEqual(records[2]['data']['warnings'], ['cancelled'])
        self.assertNotIn('model_actual', records[2]['data'])
        self.assertEqual(records[3]['data']['reason'], 'cancelled')
        self.assertEqual(records[4]['data'], dict(plan_id=self.saved['plan_id'],
                         **{'from': 'gate.failed', 'to': 'interrupted'}, reason='cancelled'))
        self.assertEqual(signal.getsignal(signal.SIGINT), previous)
        self.assertFalse(Path(self.requests[0].workdir).exists())
        self.assertEqual(worktree.list_managed(self.main), [])
        frozen_bytes = (self.main / records[0]['data']['path']).read_bytes()
        original = task.run_task
        with mock.patch.object(isolation, 'evidence', return_value='seatbelt'), \
                mock.patch.object(task, 'run_task', side_effect=lambda *a, **k: original(*a, **k, _resume=True)):
            code, resumed, error = self.invoke()
        self.assertEqual((code, error), (0, ''))
        self.assert_summary(resumed, 'accepted', None, 2)
        self.assert_events(['contract.frozen', 'attempt.started', 'attempt.ended', 'gate.failed',
                            'task.state', 'attempt.started', 'attempt.ended', 'gate.passed', 'task.state'])
        self.assertEqual((self.main / records[0]['data']['path']).read_bytes(), frozen_bytes)
        self.assertNotEqual(self.requests[0].run_id.rsplit('-r', 1)[0],
                            self.requests[1].run_id.rsplit('-r', 1)[0])

    def test_budget_stop_before_executor(self):
        original = task.run_task
        budget = mock.Mock()
        budget.take.side_effect = planrun.BudgetStop('max_calls')
        with mock.patch.object(task, 'run_task', side_effect=lambda *a, **k: original(*a, **k, _budget=budget)):
            code, result, _ = self.invoke()
        self.assertEqual(code, 1)
        self.assert_summary(result, 'interrupted', 'budget', 0)
        records = self.assert_events(['contract.frozen', 'task.state'])
        self.assertEqual(records[1]['data'], dict(plan_id=self.saved['plan_id'],
                         **{'from': 'contract.frozen', 'to': 'interrupted'}, reason='budget'))
        self.assertEqual(self.requests, [])
        self.assertEqual(worktree.list_managed(self.main), [])

    def test_budget_stop_before_l1_closes_the_running_state(self):
        from tests.unit.test_task_l1 import EvaluatorTests, rubric

        EvaluatorTests.evaluator(self, [rubric()])
        original = task.run_task
        budget = mock.Mock()
        budget.take.side_effect = [None, planrun.BudgetStop('max_calls')]
        with mock.patch.object(task, 'run_task', side_effect=lambda *a, **k: original(*a, **k, _budget=budget)):
            code, result, _ = self.invoke()
        self.assertEqual(code, 1)
        self.assert_summary(result, 'interrupted', 'budget', 1)
        records = self.assert_events(['contract.frozen', 'attempt.started', 'attempt.ended',
                                     'l0.passed', 'gate.failed', 'task.state'])
        self.assertEqual(records[-2]['data']['reason'], 'budget')
        self.assertEqual(worktree.list_managed(self.main), [])

    def test_evaluator_signal_cancels_the_active_adapter_once(self):
        from tests.unit.test_task_l1 import EvaluatorTests, rubric

        EvaluatorTests.evaluator(self, [rubric()])
        evaluator = mock.Mock()
        evaluator.cancel.return_value = True
        previous = signal.getsignal(signal.SIGTERM)

        def evaluate(**kwargs):
            kwargs['activate'](evaluator, 'active-review')
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
            signal.getsignal(signal.SIGINT)(signal.SIGINT, None)
            return dict(reason=None, rubric=rubric())

        with mock.patch.object(task_l1, 'evaluate', side_effect=evaluate):
            code, result, _ = self.invoke()
        self.assertEqual(code, 130)
        self.assert_summary(result, 'interrupted', 'cancelled', 1)
        self.assert_events(['contract.frozen', 'attempt.started', 'attempt.ended',
                            'l0.passed', 'l1.started', 'gate.failed', 'task.state'])
        evaluator.cancel.assert_called_once_with('active-review')
        self.assertEqual(signal.getsignal(signal.SIGTERM), previous)
        self.assertEqual(worktree.list_managed(self.main), [])

    def test_signal_during_acceptance_preserves_its_deferred_record(self):
        self.fast_task()
        append = ledger.Ledger.append

        def signal_on_accept(log, event, task_id, data):
            if event == 'task.state' and data['to'] == 'accepted':
                signal.getsignal(signal.SIGINT)(signal.SIGINT, None)
            return append(log, event, task_id, data)

        with mock.patch.object(isolation, 'evidence', return_value='seatbelt'), \
                mock.patch.object(ledger.Ledger, 'append', new=signal_on_accept):
            code, result, _ = self.invoke()
        self.assertEqual(code, 130)
        self.assert_summary(result, 'accepted', None, 1)
        records = self.assert_events(['contract.frozen', 'attempt.started', 'attempt.ended',
                                     'gate.passed', 'task.state'])
        self.assertEqual(records[-1]['data']['to'], 'accepted')
        self.assertEqual(worktree.list_managed(self.main), [])
        self.assertIsNotNone(result['land'])

    def assert_outer_exception(self, error, reason, expected_code):
        with mock.patch.object(task_gate, 'observe', side_effect=error):
            code, result, _ = self.invoke()
        self.assertEqual(code, expected_code)
        self.assert_summary(result, 'rejected', reason, 1)
        self.assertIsNone(result['land'])
        records = self.assert_events(['contract.frozen', 'attempt.started', 'attempt.ended',
                                     'gate.failed', 'task.state'])
        self.assertEqual(records[3]['data']['reason'], reason)
        self.assertEqual(records[4]['data'], dict(plan_id=self.saved['plan_id'],
                         **{'from': 'gate.failed', 'to': 'rejected'}, reason=reason))

    def test_unexpected_exception_closes_the_running_state(self):
        self.assert_outer_exception(RuntimeError('broken'), 'internal_error', 70)

    def test_contract_exception_closes_the_running_state(self):
        self.assert_outer_exception(ValueError('contract_tampered'), 'contract_tampered', 1)

    def test_ledger_exception_closes_the_running_state(self):
        self.assert_outer_exception(ledger.LedgerError('broken'), 'ledger_corrupt', 2)

    def test_signal_during_worktree_creation_is_deferred_and_cleaned(self):
        create = worktree.create
        paths = []

        def interrupted_create(*args, **kwargs):
            wt = create(*args, **kwargs)
            paths.append(wt.path)
            signal.getsignal(signal.SIGINT)(signal.SIGINT, None)
            return wt

        with mock.patch.object(worktree, 'create', side_effect=interrupted_create):
            code, result, _ = self.invoke()
        self.assertEqual(code, 130)
        self.assert_summary(result, 'interrupted', 'cancelled', 0)
        self.assert_events(['contract.frozen', 'task.state'])
        self.assertTrue(paths)
        self.assertTrue(all(not Path(path).exists() for path in paths))
        self.assertEqual(self.requests, [])

    def test_execution_stops_at_observation_before_any_gate(self):
        self.fast_task()
        seen = []
        prepare, execute = task._prepare_task, task._execute_attempt

        def prepared(ctx):
            seen.append(('prepare', ctx))
            return prepare(ctx)

        def executed(ctx, attempt):
            seen.append(('execute', ctx))
            return execute(ctx, attempt)

        def judge(ctx, attempt):
            seen.append(('judge', ctx))
            self.assertEqual(ctx.state, 'running')
            self.assertFalse(ctx.attempt_open)
            self.assertIn('tree', ctx.observed)
            self.assertEqual(ctx.result['status'], 'completed')
            for gate in gates:
                gate.assert_not_called()
            return ctx.finish('rejected', 'observation_unavailable')

        with mock.patch.object(gate_lite, 'gate') as fast, \
                mock.patch.object(task_gate, 'standard_gate') as standard, \
                mock.patch.object(task_l0, 'run_l0') as l0, \
                mock.patch.object(task_l1, 'evaluate') as l1, \
                mock.patch.object(task, '_prepare_task', side_effect=prepared), \
                mock.patch.object(task, '_execute_attempt', side_effect=executed), \
                mock.patch.object(task, '_judge_attempt', side_effect=judge):
            gates = (fast, standard, l0, l1)
            code, result, _ = self.invoke()
        self.assertEqual((code, result['reason']), (1, 'observation_unavailable'))
        self.assertEqual([phase for phase, ctx in seen], ['prepare', 'execute', 'judge'])
        self.assertTrue(all(ctx is seen[0][1] for phase, ctx in seen))


class PhaseStructureTests(unittest.TestCase):
    def test_public_signature_and_phase_loop(self):
        self.assertEqual(str(inspect.signature(task.run_task)),
                         "(plan_id, task_id, repo=None, *, timeout=1800, _context=None, _resume=False, "
                         "constraints=None, _budget=None, load_max=None, _load_probe=None, head_policy='exact')")
        tree = ast.parse(textwrap.dedent(inspect.getsource(task.run_task)))
        calls = [node.func.id for node in ast.walk(tree) if isinstance(node, ast.Call)
                 and isinstance(node.func, ast.Name) and node.func.id.startswith(('_prepare_', '_execute_', '_judge_'))]
        self.assertEqual(calls, ['_prepare_task', '_execute_attempt', '_judge_attempt'])
        for name in calls:
            self.assertTrue(callable(getattr(task, name)))

    def test_executor_has_guarded_dispatch_and_no_judging_calls(self):
        source = inspect.getsource(task._execute_attempt)
        calls = [ast.unparse(node.func) for node in ast.walk(ast.parse(source)) if isinstance(node, ast.Call)]
        self.assertIn('task_gate.observe', calls)
        self.assertIn('guard.run(lambda: adapter.run(req), attempt_dir)', source)
        self.assertFalse(any(name in ('gate_lite.gate', 'task_gate.standard_gate')
                             or name.startswith(('task_l0.', 'task_l1.')) for name in calls))
        self.assertIn('task_l1.evaluate', inspect.getsource(task._judge_attempt))
