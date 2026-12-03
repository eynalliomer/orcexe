"""Pure pairing decisions and advisory ledger writes with sequential dispatch."""

from contextlib import ExitStack, redirect_stderr, redirect_stdout
import copy
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SOURCE = Path(__file__).resolve().parents[2] / 'plugins' / 'orcexe' / 'src'
sys.path.insert(0, str(SOURCE))
from orcexe import cli, do, globs, ledger, planrun, runguard, task


def pairing_plan():
    return dict(plan_id='p', status='approved', approval=dict(approved=['T1', 'T2']), tasks=[
        dict(id=key, depends_on=[], lane='fast', head_policy='descendant', files=dict(allow=[path]))
        for key, path in (('T1', 'a.py'), ('T2', 'b.py'))])


class PairCandidatesTests(unittest.TestCase):
    def setUp(self):
        self.plan = pairing_plan()
        self.records = {task_id: dict(state='pending') for task_id in ('T1', 'T2')}

    def candidates(self, load=0):
        return planrun.pair_candidates(self.plan, self.records, load)

    def test_disjoint_fast_and_standard_pairs_are_pure(self):
        for left in ('fast', 'standard'):
            for right in ('fast', 'standard'):
                with self.subTest(left=left, right=right):
                    self.plan['tasks'][0]['lane'] = left
                    self.plan['tasks'][1]['lane'] = right
                    before = copy.deepcopy((self.plan, self.records))
                    with mock.patch.object(planrun.os, 'getloadavg', create=True) as probe:
                        self.assertEqual(self.candidates(4.99), ['T1', 'T2'])
                    probe.assert_not_called()
                    self.assertEqual((self.plan, self.records), before)

    def test_first_id_follows_order_instead_of_id_sorting(self):
        self.plan['tasks'].reverse()
        self.assertEqual(self.candidates(), ['T2', 'T1'])
        self.plan['tasks'][0]['head_policy'] = 'exact'
        self.assertEqual(self.candidates(), ['T2'])

    def test_first_ready_id_follows_topological_order(self):
        self.plan['tasks'][0]['depends_on'] = ['T3']
        self.plan['tasks'].append(dict(id='T3', depends_on=[]))
        self.records['T3'] = dict(state='accepted')
        self.assertEqual(self.candidates(), ['T2', 'T1'])

    def test_at_most_two_ids_and_first_task_is_kept_when_a_partner_overlaps(self):
        self.plan['tasks'].append(dict(id='T3', depends_on=[], lane='fast', head_policy='descendant',
                                       files=dict(allow=['c.py'])))
        self.plan['approval']['approved'].append('T3')
        self.records['T3'] = dict(state='pending')
        self.assertEqual(self.candidates(), ['T1', 'T2'])
        self.plan['tasks'][1]['files']['allow'] = ['a.py']
        self.assertEqual(self.candidates(), ['T1', 'T3'])

    def test_load_must_be_numeric_and_strictly_below_five(self):
        for load in (None, 5, 5.0, 6, '0', True, float('nan'), float('inf')):
            with self.subTest(load=load):
                self.assertEqual(self.candidates(load), ['T1'])
        for load in (0, 0.0, 4, 4.99):
            with self.subTest(load=load):
                self.assertEqual(self.candidates(load), ['T1', 'T2'])

    def test_both_tasks_must_be_approved(self):
        for approved, expected in (([], []), (['T1'], ['T1']), (['T2'], ['T2'])):
            with self.subTest(approved=approved):
                self.plan['approval']['approved'] = approved
                self.assertEqual(self.candidates(), expected)

    def test_only_pending_tasks_are_ready(self):
        for index in (0, 1):
            for state in ('accepted', 'running', 'contract.frozen', 'interrupted', 'blocked',
                          'exhausted', 'rejected', 'gate_passed', 'diagnosing', 'awaiting_approval', 'deferred'):
                with self.subTest(index=index, state=state):
                    self.records = {task_id: dict(state='pending') for task_id in ('T1', 'T2')}
                    self.records[self.plan['tasks'][index]['id']]['state'] = state
                    self.assertEqual(self.candidates(), ['T2' if index == 0 else 'T1'])

    def test_dependencies_require_acceptance_and_prevent_pairing(self):
        for reverse in (False, True):
            self.plan = pairing_plan()
            if reverse:
                self.plan['tasks'].reverse()
            first, second = self.plan['tasks']
            second['depends_on'] = [first['id']]
            for state in ('pending', 'running', 'rejected', 'gate_passed', 'awaiting_approval'):
                with self.subTest(reverse=reverse, state=state):
                    self.records[first['id']]['state'] = state
                    self.assertEqual(self.candidates(), [first['id']] if state == 'pending' else [])
            self.records[first['id']]['state'] = 'accepted'
            self.assertEqual(self.candidates(), [second['id']])
            self.records = {task_id: dict(state='pending') for task_id in ('T1', 'T2')}

    def test_transitive_dependency_is_not_independent_even_with_inconsistent_states(self):
        middle = dict(id='T3', depends_on=['T1'], lane='fast', files=dict(allow=['c.py']))
        self.plan['tasks'].append(middle)
        self.plan['tasks'][1]['depends_on'] = ['T3']
        self.records['T3'] = dict(state='accepted')
        self.assertEqual(self.candidates(), ['T1'])

    def test_safe_pair_after_accepted_dependency(self):
        self.plan['tasks'].insert(0, dict(id='T3', depends_on=[]))
        self.plan['tasks'][1]['depends_on'] = ['T3']
        self.records['T3'] = dict(state='accepted')
        self.assertEqual(self.candidates(), ['T1', 'T2'])

    def test_risky_exact_and_missing_policies_refuse_pairing_on_either_task(self):
        for index in (0, 1):
            for field, value in (('lane', 'risky'), ('head_policy', 'exact'),
                                 ('head_policy', None), ('head_policy', 'unknown')):
                with self.subTest(index=index, field=field, value=value):
                    self.plan = pairing_plan()
                    if value is None:
                        del self.plan['tasks'][index][field]
                    else:
                        self.plan['tasks'][index][field] = value
                    self.assertEqual(self.candidates(), ['T1'])

    def test_possible_overlap_includes_globs_directories_and_folded_names(self):
        cases = [('a.py', 'a.py'), ('*.py', 'b.py'), ('**/*.py', 'src/b.py'),
                 ('src', 'src/b.py'), ('src/', 'src/b.py'), ('A.py', 'a.py'),
                 ('src/{a,b}.py', 'src/[ab].py'), ('src/**', 'src/b.py'),
                 ('src', '*/b.py'), ('src', '**/*.py'), ('src', '*/*'),
                 ('src/', '**/*.py'), ('{src,other}', '**/*.py'),
                 ('a.py', 'a.py/b.py')]
        for left, right in cases:
            for reverse in (False, True):
                with self.subTest(left=left, right=right, reverse=reverse):
                    paths = [right, left] if reverse else [left, right]
                    for item, path in zip(self.plan['tasks'], paths):
                        item['files']['allow'] = [path]
                    self.assertEqual(self.candidates(), ['T1'])

    def test_directory_decision_is_independent_of_the_filesystem(self):
        self.plan['tasks'][0]['files']['allow'] = ['src']
        self.plan['tasks'][1]['files']['allow'] = ['**/*.py']
        with mock.patch.object(Path, 'is_dir', side_effect=AssertionError('filesystem probe')), \
                mock.patch.object(globs.os, 'scandir', side_effect=AssertionError('filesystem probe')):
            self.assertEqual(self.candidates(), ['T1'])
        self.plan['tasks'][1]['files']['allow'] = ['other/**']
        self.assertEqual(self.candidates(), ['T1', 'T2'])

    def test_all_allowed_patterns_are_compared(self):
        self.plan['tasks'][0]['files']['allow'] = ['a.py', 'shared/**']
        self.plan['tasks'][1]['files']['allow'] = ['b.py', 'shared/new.py']
        self.assertEqual(self.candidates(), ['T1'])
        self.plan['tasks'][1]['files']['allow'] = ['b.py', 'other/**']
        self.assertEqual(self.candidates(), ['T1', 'T2'])

    def test_overlap_errors_invalid_globs_and_empty_allow_fail_closed(self):
        for operation in ('expand', 'directory_keys', 'overlaps'):
            for error in (ValueError('glob_work_limit'), RecursionError()):
                with self.subTest(operation=operation, error=type(error).__name__), \
                        mock.patch.object(globs, operation, side_effect=error):
                    self.assertEqual(self.candidates(), ['T1'])
        for allowed in ([], ['[invalid']):
            for index in (0, 1):
                with self.subTest(allowed=allowed, index=index):
                    self.plan = pairing_plan()
                    self.plan['tasks'][index]['files']['allow'] = allowed
                    self.assertEqual(self.candidates(), ['T1'])


class PairingLedgerTests(unittest.TestCase):
    def test_round_trip_deduplicates_unordered_pair_and_preserves_task_states(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'ledger.jsonl'
            log = ledger.Ledger(path, anchor=False)
            seen = set()
            before = planrun.task_records(pairing_plan(), log)
            for pair in ([], ['T1'], ['T1', 'T2'], ['T2', 'T1'], ['T1', 'T2']):
                planrun._record_pair(log, pair, seen, 'p')
            fresh = ledger.Ledger(path, anchor=False)
            event, = fresh.records()
            self.assertEqual((event['event'], event['task'], event['data']),
                             ('plan.paired', 'T1', dict(paired_with='T2', plan_id='p')))
            self.assertEqual(planrun.task_records(pairing_plan(), fresh), before)
            self.assertEqual(fresh.verify(), dict(records=1, last_seq=1, ok=True))

    def test_optional_plan_id_and_seen_are_scoped_by_plan(self):
        with tempfile.TemporaryDirectory() as directory:
            log = ledger.Ledger(Path(directory) / 'ledger.jsonl', anchor=False)
            seen = set()
            planrun._record_pair(log, ['T1', 'T2'], seen)
            planrun._record_pair(log, ['T1', 'T2'], seen, 'p')
            self.assertEqual([r['data'] for r in log.records()],
                             [dict(paired_with='T2'), dict(paired_with='T2', plan_id='p')])
            self.assertTrue(log.verify()['ok'])

    def test_failed_append_can_be_retried(self):
        log, seen = mock.Mock(), set()
        log.append.side_effect = [OSError('write failed'), None]
        with self.assertRaises(OSError):
            planrun._record_pair(log, ['T1', 'T2'], seen, 'p')
        self.assertEqual(seen, set())
        planrun._record_pair(log, ['T1', 'T2'], seen, 'p')
        planrun._record_pair(log, ['T1', 'T2'], seen, 'p')
        self.assertEqual(log.append.call_count, 2)

    def test_registration_is_idempotent(self):
        import runpy
        shape = ledger._SHAPES['plan.paired']
        runpy.run_path(planrun.__file__)
        self.assertIs(ledger._SHAPES['plan.paired'], shape)

    def test_fresh_do_cli_can_verify_pairing_ledger(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'ledger.jsonl'
            planrun._record_pair(ledger.Ledger(path, anchor=False), ['T1', 'T2'], set(), 'p')
            script = """
import json
from pathlib import Path
import sys
from unittest import mock
sys.path.insert(0, sys.argv[1])
from orcexe import cli, do, ledger

def verify(*args, **kwargs):
    report = ledger.Ledger(Path(sys.argv[2]), anchor=False).verify()
    return dict(exit_code=0, message='verified', verification=report)

with mock.patch.object(do, 'run_do', side_effect=verify):
    sys.exit(cli.main(['do', 'Example', '--json']))
"""
            result = subprocess.run([sys.executable, '-B', '-c', script, str(SOURCE), str(path)],
                                    cwd=directory, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)['verification'],
                             dict(records=1, last_seq=1, ok=True))


class PairingRunTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.main = Path(temporary.name)
        self.plan = pairing_plan()
        self.clock = lambda: datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.log = ledger.Ledger(self.main / 'ledger.jsonl', anchor=False, clock=self.clock)
        self.calls = []
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        for target, name, value in ((planrun, '_main', self.main), (do, '_acquire', object()),
                                    (runguard, 'check_marker', None), (task, '_read_plan', self.plan),
                                    (planrun, 'ensure_chain', None), (planrun, 'land', None),
                                    (planrun, 'write_status', None), (planrun, '_release', None),
                                    (ledger, 'Ledger', self.log)):
            self.stack.enter_context(mock.patch.object(target, name, return_value=value))
        self.run_task = self.stack.enter_context(mock.patch.object(task, 'run_task', side_effect=self.dispatch))
        self.probe = self.stack.enter_context(mock.patch.object(planrun.os, 'getloadavg', create=True,
                                                               return_value=(99, 99, 0)))

    def dispatch(self, identifier, key, main, **options):
        self.assertEqual(self.calls, [] if key == 'T1' else ['T1'])
        self.assertNotIn('head_policy', options)
        if key == 'T2':
            self.assertEqual(planrun.task_records(self.plan, self.log)['T1']['state'], 'accepted')
        self.calls.append(key)
        self.log.append('task.state', key, dict(plan_id=identifier, reason='accepted',
                                               **{'from': 'pending', 'to': 'accepted'}))
        return dict(state='accepted', reason='accepted', exit_code=0)

    def test_parallel_records_once_before_sequential_dispatch_and_keeps_result_shape(self):
        result, code = planrun.run_plan('p', parallel=True)
        self.assertEqual((code, result['state'], self.calls), (0, 'completed', ['T1', 'T2']))
        self.assertEqual(set(result), {'schema', 'plan_id', 'state', 'tasks', 'land'})
        records = list(self.log.records())
        self.assertEqual([r['event'] for r in records], ['plan.paired', 'task.state', 'task.state'])
        self.assertEqual((records[0]['task'], records[0]['data']),
                         ('T1', dict(paired_with='T2', plan_id='p')))
        self.assertEqual(self.probe.call_count, 2)
        self.assertTrue(self.log.verify()['ok'])

    def test_default_and_false_match_pre_pairing_result_and_ledger_bytes(self):
        expected_log = type(self.log)(self.main / 'expected.jsonl', anchor=False, clock=self.clock)
        for key in ('T1', 'T2'):
            expected_log.append('task.state', key, dict(plan_id='p', reason='accepted',
                                                       **{'from': 'pending', 'to': 'accepted'}))
        expected = dict(schema='orcexe.planrun.v1', plan_id='p', state='completed',
                        tasks=planrun.public_tasks(planrun.task_records(self.plan, expected_log), self.main), land=None)
        for options in ({}, dict(parallel=False)):
            with self.subTest(options=options):
                self.calls.clear()
                if self.log.path.exists():
                    self.log.path.unlink()
                with mock.patch.object(planrun, 'pair_candidates') as decide:
                    result, code = planrun.run_plan('p', **options)
                self.assertEqual(code, 0)
                self.assertEqual(json.dumps(result), json.dumps(expected))
                self.assertEqual(self.log.path.read_bytes(), expected_log.path.read_bytes())
                self.probe.assert_not_called()
                decide.assert_not_called()

    def test_existing_pair_is_not_repeated_on_resume(self):
        planrun._record_pair(self.log, ['T2', 'T1'], set(), 'p')
        result, code = planrun.run_plan('p', parallel=True, resume=True)
        self.assertEqual((code, result['state']), (0, 'completed'))
        self.assertEqual(len(list(self.log.records(event='plan.paired'))), 1)
        before = self.log.path.read_bytes()
        self.assertEqual(planrun.run_plan('p', parallel=True), (result, code))
        self.assertEqual(self.log.path.read_bytes(), before)
        self.assertTrue(self.log.verify()['ok'])

    def test_pair_load_uses_injected_fifteen_minute_load_and_forwards_hooks(self):
        hooks = dict(loadavg=mock.Mock(return_value=(99, 99, 4.99)), sleep=mock.Mock(), clock=mock.Mock())
        result, code = planrun.run_plan('p', parallel=True, load_max=0, _load_probe=hooks)
        self.assertEqual((code, result['state']), (0, 'completed'))
        self.assertEqual(len(list(self.log.records(event='plan.paired'))), 1)
        self.probe.assert_not_called()
        hooks['sleep'].assert_not_called()
        hooks['clock'].assert_not_called()
        for call in self.run_task.call_args_list:
            self.assertIs(call.kwargs['_load_probe'], hooks)
            self.assertEqual(call.kwargs['load_max'], 0)

    def test_high_load_still_dispatches_both_without_pair_record(self):
        self.probe.return_value = (0, 0, 5)
        result, code = planrun.run_plan('p', parallel=True)
        self.assertEqual((code, result['state'], self.calls), (0, 'completed', ['T1', 'T2']))
        self.assertEqual(list(self.log.records(event='plan.paired')), [])

    def test_probe_oserror_still_dispatches_both_without_pair_record(self):
        self.probe.side_effect = OSError('unavailable')
        result, code = planrun.run_plan('p', parallel=True)
        self.assertEqual((code, result['state'], self.calls), (0, 'completed', ['T1', 'T2']))
        self.assertEqual(list(self.log.records(event='plan.paired')), [])

    def test_missing_probe_still_dispatches_both_without_pair_record(self):
        result, code = planrun.run_plan('p', parallel=True, _load_probe=dict(loadavg=None))
        self.assertEqual((code, result['state'], self.calls), (0, 'completed', ['T1', 'T2']))
        self.assertEqual([r['event'] for r in self.log.records()], ['task.state', 'task.state'])
        self.probe.assert_not_called()


class PairingProbeTests(unittest.TestCase):
    def test_missing_probe_or_oserror_means_unknown_load(self):
        for hooks in (None, {}, dict(sleep=mock.Mock())):
            with self.subTest(hooks=hooks), mock.patch.object(planrun.os, 'getloadavg', None, create=True):
                self.assertIsNone(planrun._pair_load(hooks))
        with mock.patch.object(planrun.os, 'getloadavg', create=True) as probe:
            self.assertIsNone(planrun._pair_load(dict(loadavg=None)))
            probe.assert_not_called()
        with mock.patch.object(planrun.os, 'getloadavg', create=True, side_effect=OSError('unavailable')):
            self.assertIsNone(planrun._pair_load(None))


class PairingCliTests(unittest.TestCase):
    def test_cli_forwards_parallel_default_and_flag_to_run_plan(self):
        for flags, expected in (([], False), (['--parallel'], True), (['--parallel', '--resume'], True)):
            with self.subTest(flags=flags), mock.patch.object(planrun, 'run_plan', return_value=({}, 0)) as run, \
                    mock.patch.object(planrun, '_print', return_value=0):
                self.assertEqual(cli.main(['plan', '--run', 'p', '--repo', '.', '--json'] + flags), 0)
                self.assertEqual(run.call_args.args, ('p', '.'))
                self.assertIs(run.call_args.kwargs['parallel'], expected)

    def test_parallel_requires_run(self):
        for action in (['--goal', 'Example'], ['--approve', 'p']):
            with self.subTest(action=action), redirect_stderr(io.StringIO()) as error, \
                    self.assertRaises(SystemExit) as stopped:
                cli.main(['plan'] + action + ['--parallel'])
            self.assertEqual(stopped.exception.code, 2)
            self.assertIn('--parallel requires --run', error.getvalue())

    def test_default_cli_preserves_output_and_ledger_bytes_without_pair_probe(self):
        fixture = PairingRunTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(['plan', '--run', 'p', '--json']), 0)
        before = fixture.log.path.read_bytes()
        self.assertEqual(json.loads(output.getvalue())['state'], 'completed')
        self.assertEqual(list(fixture.log.records(event='plan.paired')), [])
        fixture.probe.assert_not_called()
        with redirect_stdout(io.StringIO()) as again:
            self.assertEqual(cli.main(['plan', '--run', 'p', '--json']), 0)
        self.assertEqual(again.getvalue(), output.getvalue())
        self.assertEqual(fixture.log.path.read_bytes(), before)


if __name__ == '__main__':
    unittest.main()
