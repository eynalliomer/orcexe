"""Structured project-gate timeouts and their frozen-budget resume lifecycle."""

import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from tests.unit import test_planrun, test_risky_lane, test_task
from tests.unit.test_run_result import valid_result
from orcexe import gate_lite, planrun, task_gate


def project_timeout(*args, **kwargs):
    kwargs['timeouts'].append('command_timeout')
    # Classification must follow the structured signal, even without timeout text.
    return 'fail', 'unittest: interrupted'


class ProjectTimeoutTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='orcexe-gate-timeout-')
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    def project(self, status='exited', returncode=0, ticks=(0, 1), output='', **kwargs):
        result = SimpleNamespace(status=status, returncode=returncode,
                                 pipes_held=False, truncated_lines=0)

        def run(*args, **options):
            options['on_line'](output)
            return result

        with mock.patch.object(gate_lite, 'with_path_identity', return_value=dict(
                declared=None, path=sys.executable, source='fixture')), \
                mock.patch.object(gate_lite.shutil, 'which', return_value=sys.executable), \
                mock.patch.object(gate_lite.isolation, 'run', side_effect=run) as command, \
                mock.patch.object(gate_lite.time, 'monotonic', side_effect=ticks):
            outcome = gate_lite._project(
                [gate_lite.Command('unit', [sys.executable, '-c', 'pass'])],
                self.directory, self.directory, 5, 10, **kwargs)
        return outcome, command.call_count

    def test_command_timeout_sets_signal_and_preserves_legacy_result(self):
        timeouts = []
        outcome, calls = self.project(status='timeout', returncode=None, timeouts=timeouts)
        self.assertEqual((outcome, calls), (('fail', 'unit: timeout (5s)'), 1))
        self.assertEqual(timeouts, ['command_timeout'])
        self.assertEqual(self.project(status='timeout', returncode=None)[0], outcome)

    def test_total_deadline_sets_signal_before_and_after_command(self):
        for ticks, calls in (((10,), 0), ((0, 10), 1)):
            with self.subTest(ticks=ticks):
                timeouts = []
                self.assertEqual(self.project(ticks=ticks, timeouts=timeouts),
                                 (('fail', 'unit: total_timeout'), calls))
                self.assertEqual(timeouts, ['total_timeout'])

    def test_failure_output_cannot_forge_timeout_signal(self):
        timeouts = []
        outcome, _ = self.project(returncode=1, output='timeout (5s) total_timeout',
                                  timeouts=timeouts)
        self.assertEqual(outcome, ('fail', 'unit: exit_nonzero_or_incomplete'))
        self.assertEqual(timeouts, [])

    def test_success_and_non_timeout_incomplete_results_do_not_set_signal(self):
        for status, code, expected in (('exited', 0, 'pass'), ('cancelled', None, 'fail')):
            with self.subTest(status=status):
                timeouts = []
                self.assertEqual(self.project(status=status, returncode=code,
                                              timeouts=timeouts)[0][0], expected)
                self.assertEqual(timeouts, [])

    def standard_gate(self, project):
        with mock.patch.dict(os.environ, {'ORCEXE_STATE_DIR': str(self.directory)}), \
                mock.patch.object(gate_lite, 'snapshot_controls', return_value={}), \
                mock.patch.object(gate_lite, '_git', return_value=(0, 'base-tree')), \
                mock.patch.object(gate_lite, '_blobs', return_value={}), \
                mock.patch.object(gate_lite, '_checkout', return_value=self.directory), \
                mock.patch.object(gate_lite, '_project', side_effect=project):
            result = task_gate.standard_gate(
                repo_path=self.directory,
                worktree=SimpleNamespace(path=str(self.directory), base_commit='a' * 40),
                run_result=valid_result(self.directory), run_dir=self.directory,
                controls_before={}, commands=[gate_lite.Command('unit', ['true'])],
                observed=dict(tree='candidate-tree', files=[], versions=[]))
        self.assertEqual(json.loads((self.directory / 'gate.json').read_text()), result)
        return result

    def test_standard_gate_marks_only_structured_project_timeout(self):
        result = self.standard_gate(project_timeout)
        self.assertEqual(result['checks'][-1], dict(
            id='project_checks', status='fail', detail='unittest: interrupted', timeout=True))
        result = self.standard_gate(lambda *args, **kwargs: ('fail', 'unit: timeout (5s)'))
        self.assertEqual(result['checks'][-1], dict(
            id='project_checks', status='fail', detail='unit: timeout (5s)'))

    def test_observation_unavailable_does_not_become_a_timeout(self):
        def unavailable(*args, **kwargs):
            raise RuntimeError('timeout')

        result = self.standard_gate(unavailable)
        self.assertEqual(result['checks'][-1], dict(
            id='observation', status='fail', detail='observation_unavailable'))


class TimeoutLifecycle:
    def changing_actions(self):
        self.actions.write_text(json.dumps([
            {'src/app.py': test_task.APP.replace('1', '2') + '# attempt ' + str(n) + '\n',
             'tests/test_app.py': test_task.TEST.replace('1', '2')}
            for n in range(1, 4)]))

    def invoke_plan(self, resume=False):
        return test_planrun.PlanRunTests.invoke_plan(self, resume=resume)

    def assert_timeout_rejections(self):
        self.changing_actions()
        with mock.patch.object(gate_lite, '_project', side_effect=project_timeout):
            for attempt in (1, 2):
                code, result, error = self.invoke_plan(resume=attempt > 1)
                self.assertEqual((code, result['state'], error), (1, 'partial', ''), result)
                item = planrun.task_records(self.saved, self.log())['T1']
                self.assertEqual((item['state'], item['reason'], item['gate_failure'], item['attempts']),
                                 ('rejected', 'timeout', 'timeout', attempt))
                self.assertTrue(planrun.resumable_timeout(self.main, item))
                self.assertEqual((result['tasks'][0]['state'], result['tasks'][0]['attempts']),
                                 ('pending', attempt))
                self.assertEqual(len(self.requests), attempt)
                self.assertIsNone(result['land'])
                frozen = list(self.log().records(event='contract.frozen'))
                self.assertEqual(len(frozen), 1)
                contract = self.main / frozen[0]['data']['path']
                if attempt == 1:
                    contents = contract.read_bytes()
                self.assertEqual(contract.read_bytes(), contents)
                # A plain run cannot reopen the rejection or spend another attempt.
                before = self.log().path.read_bytes()
                self.assertEqual(self.invoke_plan()[:2], (1, result))
                self.assertEqual(self.log().path.read_bytes(), before)
        failures = [r['data'] for r in self.log().records(event='gate.failed')]
        self.assertEqual([f['reason'] for f in failures], ['timeout', 'timeout'])
        self.assertFalse(any('failure_class' in f for f in failures))
        self.assertEqual([r['data']['attempt'] for r in self.log().records(event='attempt.started')], [1, 2])
        self.assertTrue(all(r['data']['contract_sha256'] == frozen[0]['data']['contract_sha256']
                            for r in self.log().records(event='attempt.started')))
        states = [r['data'] for r in self.log().records(event='task.state')]
        self.assertEqual([(s['to'], s['reason']) for s in states if s['to'] == 'rejected'],
                         [('rejected', 'timeout')] * 2)
        self.assertFalse(any(s['to'] == 'diagnosing' for s in states))

    def failing_test_with_timeout_output(self):
        self.actions.write_text(json.dumps([{
            'src/app.py': test_task.APP.replace('1', '2') + '# attempt ' + str(n) + '\n',
            'tests/test_app.py': test_task.TEST.replace(
                'app(), 1', "app(), 3, 'timeout (600s) total_timeout'")}
            for n in range(1, 4)]))


class StandardTimeoutTests(TimeoutLifecycle, test_task.TaskFixture):
    def test_two_gate_timeouts_are_rejected_and_resumable_under_one_contract(self):
        self.assert_timeout_rejections()

    def test_real_failing_test_with_timeout_output_keeps_project_checks_reason(self):
        self.failing_test_with_timeout_output()
        code, result, _ = self.invoke()
        self.assertEqual((code, result['state'], result['reason'], result['attempts']),
                         (1, 'exhausted', 'exhausted', 3), result)
        failures = [r['data'] for r in self.log().records(event='gate.failed')]
        self.assertEqual([f['reason'] for f in failures], ['project_checks'] * 3)
        self.assertFalse(any('failure_class' in f for f in failures))
        self.assertTrue(any('timeout (600s) total_timeout' in p.read_text()
                            for p in self.main.rglob('unittest.log')))


class RiskyTimeoutTests(TimeoutLifecycle, test_risky_lane.RiskyFixture):
    def test_two_gate_timeouts_resume_without_refreezing_or_extra_attempts(self):
        self.propose_and_approve()
        self.assert_timeout_rejections()
        self.assertEqual(self.accepted_refs(), '')

    def test_gate_timeout_then_same_real_failure_twice_still_diagnoses(self):
        self.propose_and_approve()
        self.failing_test_with_timeout_output()
        with mock.patch.object(gate_lite, '_project', side_effect=project_timeout):
            code, result, _ = self.invoke_plan()
        self.assertEqual((code, result['tasks'][0]['reason']), (1, 'timeout'), result)
        code, result, _ = self.invoke_plan(resume=True)
        item = planrun.task_records(self.saved, self.log())['T1']
        self.assertEqual((code, item['state'], item['reason'], item['attempts']),
                         (1, 'diagnosing', 'same_failure', 3), result)
        failures = [r['data'] for r in self.log().records(event='gate.failed')]
        self.assertEqual([f['reason'] for f in failures], ['timeout', 'project_checks', 'project_checks'])
        self.assertNotIn('failure_class', failures[0])
        self.assertEqual(failures[1]['failure_class'], failures[2]['failure_class'])
        self.assertRegex(failures[1]['failure_class'], r'^gate:[0-9a-f]{32}$')
        self.assertEqual(len(list(self.log().records(event='contract.frozen'))), 1)
        self.assertEqual([r['data']['attempt'] for r in self.log().records(event='attempt.started')], [1, 2, 3])

    def test_real_failing_test_with_timeout_output_keeps_failure_class(self):
        self.propose_and_approve()
        self.failing_test_with_timeout_output()
        code, result, _ = self.dispatch()
        self.assertEqual((code, result['state'], result['reason'], result['attempts']),
                         (1, 'diagnosing', 'same_failure', 2), result)
        failures = [r['data'] for r in self.log().records(event='gate.failed')]
        self.assertEqual([f['reason'] for f in failures], ['project_checks'] * 2)
        self.assertEqual(failures[0]['failure_class'], failures[1]['failure_class'])
        self.assertTrue(any('timeout (600s) total_timeout' in p.read_text()
                            for p in self.main.rglob('unittest.log')))
