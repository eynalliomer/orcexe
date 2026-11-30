"""Default-on load throttling, with deterministic probes and clocks throughout."""

import os
import signal
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.unit import test_planrun
from tests.unit.test_task import TaskFixture
from tests.unit.test_planning import task as plan_task
from orcexe import envfilter, gate_lite, ledger, planrun, task
from orcexe.adapters import CodexAdapter


class Probe:
    def __init__(self, loads=(99,)):
        self.now = 0
        self.sleeps = []
        self.loadavg = mock.Mock(side_effect=[(0, 0, value) for value in loads])

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def clock(self):
        return self.now

    def hooks(self):
        return dict(loadavg=self.loadavg, sleep=self.sleep, clock=self.clock)


class LoadWaitTests(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.object(os, 'getloadavg', create=True,
                                  side_effect=AssertionError('real probe forbidden'))
        patch.start()
        self.addCleanup(patch.stop)

    def test_threshold_env_and_option_override(self):
        for env, option, expected in [(None, None, 5.0), ('0', None, 0.0), ('2.5', None, 2.5),
                                       (None, 0, 0.0), ('8', 0, 0.0), ('0', 3.25, 3.25), (None, 1, 1)]:
            with self.subTest(env=env, option=option), mock.patch.dict(
                    os.environ, {} if env is None else {'ORCEXE_LOAD_MAX': env}, clear=True):
                self.assertEqual(planrun.load_threshold(option), expected)

    def test_invalid_set_env_uses_five(self):
        for value in ('', 'bad', '-1', 'nan', 'inf', '-inf'):
            with self.subTest(value=value), mock.patch.dict(os.environ, {'ORCEXE_LOAD_MAX': value}, clear=True):
                self.assertEqual(planrun.load_threshold(), 5.0)
                self.assertEqual(planrun.load_threshold(0), 0.0)

    def test_disabled_never_resolves_hooks(self):
        log = mock.Mock()
        for env, option in (({'ORCEXE_LOAD_MAX': '0'}, None), ({}, 0)):
            with mock.patch.dict(os.environ, env, clear=True):
                planrun.wait(planrun.load_threshold(option), 'start', log, 'T1')
        log.append.assert_not_called()
        os.getloadavg.assert_not_called()

    def test_no_wait_under_threshold_uses_fifteen_minute_load(self):
        probe, log = Probe((1.5,)), mock.Mock()
        probe.loadavg.side_effect = [(99, 99, 1.5)]
        planrun.wait(2, 'start', log, 'T1', **probe.hooks())
        self.assertEqual(probe.sleeps, [])
        log.append.assert_not_called()

    def test_wait_at_threshold_then_proceed(self):
        probe, log = Probe((2.5, 3, 2.49)), mock.Mock()
        planrun.wait(2.5, 'gate', log, 'T1', 'p', **probe.hooks())
        self.assertEqual(probe.sleeps, [60, 60])
        log.append.assert_called_once_with('load_wait', 'T1', dict(
            phase='gate', load='3.00', threshold='2.5', waited_s=120, plan_id='p'))

    def test_cap_reached_after_thirty_minutes_total(self):
        probe, log = Probe(), mock.Mock()
        probe.loadavg.side_effect = None
        probe.loadavg.return_value = (0, 0, 99)
        planrun.wait(5, 'start', log, 'T1', **probe.hooks())
        self.assertEqual(probe.sleeps, [60] * 30)
        self.assertEqual(probe.now, 1800)
        self.assertEqual(probe.loadavg.call_count, 30)
        log.append.assert_called_once_with('load_wait', 'T1', dict(
            phase='start', load='99.00', threshold='5', waited_s=1800))

    def test_final_poll_is_clamped_to_remaining_cap(self):
        probe, log = Probe((10, 10, 10)), mock.Mock()
        planrun.wait(5, 'start', log, 'T1', poll_s=60, cap_s=125, **probe.hooks())
        self.assertEqual(probe.sleeps, [60, 60, 5])
        self.assertEqual(log.append.call_args.args[2]['waited_s'], 125)

    def test_loadavg_none_records_once_per_phase_without_sleep_or_clock(self):
        log, sleep, clock = mock.Mock(), mock.Mock(), mock.Mock()
        for _ in range(2):
            planrun.wait(5, 'start', log, 'T1', loadavg=None, sleep=sleep, clock=clock)
            with mock.patch.object(os, 'getloadavg', None):
                planrun.wait(5, 'gate', log, 'T1', plan_id='p', sleep=sleep, clock=clock)
        self.assertEqual(log.append.call_args_list, [
            mock.call('load_probe_unavailable', 'T1', dict(phase='start')),
            mock.call('load_probe_unavailable', 'T1', dict(phase='gate', plan_id='p')),
        ])
        sleep.assert_not_called()
        clock.assert_not_called()

    def test_loadavg_none_disabled_writes_nothing(self):
        log, sleep, clock = mock.Mock(), mock.Mock(), mock.Mock()
        for threshold in (0, -1):
            planrun.wait(threshold, 'start', log, 'T1', loadavg=None, sleep=sleep, clock=clock)
        log.append.assert_not_called()
        sleep.assert_not_called()
        clock.assert_not_called()

    def test_loadavg_none_deduplication_is_scoped_to_log_task_and_plan(self):
        log, fresh_log = mock.Mock(), mock.Mock()
        for _ in range(2):
            for task_id, plan_id in (('T1', None), ('T2', None), ('T1', 'p'), ('T1', '')):
                planrun.wait(5, 'start', log, task_id, plan_id, loadavg=None)
            planrun.wait(5, 'start', fresh_log, 'T1', loadavg=None)
        self.assertEqual(log.append.call_args_list, [
            mock.call('load_probe_unavailable', 'T1', dict(phase='start')),
            mock.call('load_probe_unavailable', 'T2', dict(phase='start')),
            mock.call('load_probe_unavailable', 'T1', dict(phase='start', plan_id='p')),
            mock.call('load_probe_unavailable', 'T1', dict(phase='start', plan_id='')),
        ])
        fresh_log.append.assert_called_once_with('load_probe_unavailable', 'T1', dict(phase='start'))

    def test_loadavg_none_supports_logs_without_weak_references(self):
        class Log:
            __slots__ = ('append',)

        log = Log()
        log.append = mock.Mock()
        for _ in range(2):
            planrun.wait(5, 'start', log, 'T1', loadavg=None)
        self.assertEqual(log.append.call_args_list, [
            mock.call('load_probe_unavailable', 'T1', dict(phase='start')),
        ] * 2)

    def test_loadavg_none_retries_recording_after_append_failure(self):
        log = mock.Mock()
        log.append.side_effect = [RuntimeError('append failed'), None]
        with self.assertRaisesRegex(RuntimeError, 'append failed'):
            planrun.wait(5, 'start', log, 'T1', loadavg=None)
        planrun.wait(5, 'start', log, 'T1', loadavg=None)
        planrun.wait(5, 'start', log, 'T1', loadavg=None)
        self.assertEqual(log.append.call_count, 2)

    def test_unavailable_event_is_registered_and_round_trips(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'ledger.jsonl'
            log = ledger.Ledger(path, anchor=False)
            for _ in range(2):
                for phase, plan_id in (('start', None), ('gate', 'p')):
                    planrun.wait(5, phase, log, 'T1', plan_id, loadavg=None)
            fresh_log = ledger.Ledger(path, anchor=False)
            planrun.wait(5, 'start', fresh_log, 'T1', loadavg=None)
            records = list(fresh_log.records(event='load_probe_unavailable'))
            self.assertEqual([r['data'] for r in records], [
                dict(phase='start'), dict(phase='gate', plan_id='p'), dict(phase='start'),
            ])
            self.assertEqual([r['task'] for r in records], ['T1'] * 3)
            self.assertTrue(fresh_log.verify()['ok'])

    def test_wait_event_is_registered_and_round_trips_without_floats(self):
        with tempfile.TemporaryDirectory() as directory:
            log = ledger.Ledger(Path(directory) / 'ledger.jsonl', anchor=False)
            for phase, plan_id in (('start', None), ('gate', 'p')):
                probe = Probe((6.125, 0))
                planrun.wait(5.5, phase, log, 'T1', plan_id, **probe.hooks())
            records = list(log.records(event='load_wait'))
            self.assertEqual([r['data']['phase'] for r in records], ['start', 'gate'])
            self.assertEqual(records[0]['data'], dict(
                phase='start', load='6.12', threshold='5.5', waited_s=60))
            self.assertEqual(records[1]['data']['plan_id'], 'p')
            self.assertTrue(log.verify()['ok'])

    def test_project_command_environment_drops_load_max(self):
        with mock.patch.dict(os.environ, {'PATH': '/example', 'ORCEXE_LOAD_MAX': '5'}, clear=True):
            child, _ = envfilter.child_env()
        self.assertNotIn('ORCEXE_LOAD_MAX', child)
        self.assertEqual(child['PATH'], '/example')

    def test_case_runner_environment_disables_load_wait(self):
        from tests.unit.test_run_cases import run_cases

        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(
                os.environ, {'ORCEXE_LOAD_MAX': '99'}):
            child = run_cases._environment(Path(directory))
        self.assertEqual(child['ORCEXE_LOAD_MAX'], '0')


class LoadWaitCliTests(TaskFixture):
    invoke_plan = test_planrun.PlanRunTests.invoke_plan
    status = test_planrun.PlanRunTests.status

    def setUp(self):
        super().setUp()
        self.saved = self.save([plan_task()])
        self.actions.write_text('[{"README.md": "Updated documentation\\n"}]')
        patch = mock.patch.object(os, 'getloadavg', create=True,
                                  side_effect=AssertionError('real probe forbidden'))
        patch.start()
        self.addCleanup(patch.stop)

    def test_status_reports_missing_probe_once_after_task_table(self):
        before = self.status()
        self.assertIs(before['load_probe_unavailable'], False)
        notice = 'Load probe unavailable on this host: the load wait was skipped (no os.getloadavg).'
        self.assertNotIn(notice, planrun.render(self.saved, before))
        records = planrun.task_records(self.saved, self.log())
        log = self.log()
        for phase in ('start', 'gate'):
            planrun.wait(5, phase, log, 'T1', self.saved['plan_id'], loadavg=None)

        after = self.status()
        self.assertIs(after['load_probe_unavailable'], True)
        self.assertEqual(after, dict(before, load_probe_unavailable=True))
        self.assertEqual(planrun.task_records(self.saved, log), records)
        self.assertEqual(set(after), {'schema', 'plan_id', 'plan_status', 'tasks', 'land',
                                      'load_probe_unavailable'})
        self.assertEqual(set(after['tasks'][0]), {'task_id', 'state', 'reason', 'attempts', 'l1_basis'})
        text = planrun.render(self.saved, after)
        self.assertEqual(text.splitlines().count(notice), 1)
        self.assertGreater(text.index(notice), text.rindex('|'))
        with_approval = dict(after, contract_approvals=[dict(task_id='T1', command='approve T1')])
        text = planrun.render(self.saved, with_approval)
        self.assertLess(text.index(notice), text.index('Awaiting your contract approval'))
        os.getloadavg.assert_not_called()

    def test_status_ignores_unavailable_probe_from_other_plan_or_non_plan_task(self):
        log = self.log()
        for task_id, plan_id in (('T1', 'other-plan'), ('T99', self.saved['plan_id']), ('T99', None)):
            with self.subTest(task_id=task_id, plan_id=plan_id):
                planrun.wait(5, 'start', log, task_id, plan_id, loadavg=None)
                result = self.status()
                self.assertIs(result['load_probe_unavailable'], False)
                self.assertNotIn('Load probe unavailable', planrun.render(self.saved, result))

    def test_status_probe_without_plan_id_inherits_frozen_owner_at_event(self):
        log = self.log()
        frozen = dict(plan_id='other-plan', contract_sha256='0' * 64, path='contract.json', head=self.head)
        log.append('contract.frozen', 'T1', frozen)
        planrun.wait(5, 'start', log, 'T1', loadavg=None)
        self.assertIs(self.status()['load_probe_unavailable'], False)
        log.append('contract.frozen', 'T1', dict(frozen, plan_id=self.saved['plan_id']))
        # A later owner does not reassign an earlier event to this plan.
        self.assertIs(self.status()['load_probe_unavailable'], False)
        planrun.wait(5, 'gate', log, 'T1', loadavg=None)
        self.assertIs(self.status()['load_probe_unavailable'], True)

    def test_status_probe_explicit_plan_id_overrides_frozen_owner(self):
        log = self.log()
        log.append('contract.frozen', 'T1', dict(
            plan_id='other-plan', contract_sha256='0' * 64, path='contract.json', head=self.head))
        planrun.wait(5, 'start', log, 'T1', self.saved['plan_id'], loadavg=None)
        self.assertIs(self.status()['load_probe_unavailable'], True)

    def test_status_probe_without_plan_id_or_frozen_owner_uses_current_plan(self):
        planrun.wait(5, 'start', self.log(), 'T1', loadavg=None)
        self.assertIs(self.status()['load_probe_unavailable'], True)

    def test_task_and_plan_cli_off_never_probe_sleep_or_record_wait(self):
        probe = Probe()
        real = task.run_task

        def run(*args, **kwargs):
            kwargs['_load_probe'] = probe.hooks()
            return real(*args, **kwargs)

        with mock.patch.object(os, 'getloadavg', return_value=(99, 99, 99)) as system_probe, \
                mock.patch.object(task, 'run_task', side_effect=run):
            for env, extra in (('0', ()), ('99', ('--load-max', '0'))):
                for command in (self.invoke, self.invoke_plan):
                    with self.subTest(env=env, command=command.__name__):
                        # A fresh approved task each time, so both boundaries are reached.
                        key = 'T' + str(len(self.requests) + 1)
                        self.saved = self.save([plan_task(key)])
                        self.env['ORCEXE_LOAD_MAX'] = env
                        options = dict(extra_args=extra)
                        if command == self.invoke:
                            options['task_id'] = key
                        code, result, error = command(**options)
                        if command == self.invoke:
                            self.assertEqual(result['state'], self.accepted_state, (result, error))
                        else:
                            self.assertEqual((code, result['state']), (0, 'completed'), (result, error))
                        self.assertEqual(len(self.requests), int(key[1:]))
            system_probe.assert_not_called()
        probe.loadavg.assert_not_called()
        self.assertEqual(probe.sleeps, [])
        self.assertEqual(list(self.log().records(event='load_wait')), [])

    def test_default_and_invalid_env_use_five_and_env_overrides(self):
        real = task.run_task
        for value, threshold in ((None, '5'), ('2.25', '2.25'), ('invalid', '5')):
            for command in (self.invoke, self.invoke_plan):
                with self.subTest(value=value, command=command.__name__):
                    key = 'T' + str(len(self.requests) + 1)
                    self.saved = self.save([plan_task(key)])
                    if value is None:
                        self.env.pop('ORCEXE_LOAD_MAX', None)
                    else:
                        self.env['ORCEXE_LOAD_MAX'] = value
                    probe = Probe((8, 0, 8, 0))

                    def run(*args, **kwargs):
                        return real(*args, **dict(kwargs, _load_probe=probe.hooks()))

                    with mock.patch.object(task, 'run_task', side_effect=run):
                        options = {'task_id': key} if command == self.invoke else {}
                        code, result, error = command(**options)
                    if command == self.invoke:
                        self.assertEqual(result['state'], self.accepted_state, (result, error))
                    else:
                        self.assertEqual((code, result['state']), (0, 'completed'), (result, error))
                    waits = [r['data'] for r in self.log().records(task=key, event='load_wait')]
                    self.assertEqual([w['threshold'] for w in waits], [threshold, threshold])
                    self.assertEqual(probe.sleeps, [60, 60])

    def test_each_attempt_waits_before_start_and_gate_without_spending_calls(self):
        probe = Probe((8, 0) * 4)
        budget = planrun.Budget(max_calls=2, clock=probe.clock)
        real = task.run_task
        boundaries = []

        def sleep(seconds):
            boundaries.append((len(list(self.log().records(event='attempt.started'))),
                               len(list(self.log().records(event='attempt.ended'))), budget.calls))
            probe.sleep(seconds)

        def run(*args, **kwargs):
            kwargs.update(_load_probe=dict(probe.hooks(), sleep=sleep), _budget=budget)
            return real(*args, **kwargs)

        with mock.patch.object(task, 'run_task', side_effect=run):
            code, result, _ = self.invoke(extra_args=('--load-max', '5.5'), run_statuses=('timeout',))
        self.assertIn(code, (0, 1), result)
        self.assertEqual(result['attempts'], 2, result)
        self.assertEqual(boundaries, [(0, 0, 0), (1, 1, 1), (1, 1, 1), (2, 2, 2)])
        waits = [r['data'] for r in self.log().records(event='load_wait')]
        self.assertEqual([w['phase'] for w in waits], ['start', 'gate'] * 2)
        self.assertTrue(all(w['plan_id'] == self.saved['plan_id'] and w['waited_s'] == 60 for w in waits))
        self.assertEqual(budget.calls, 2)

    def test_two_attempts_without_loadavg_record_each_phase_once(self):
        sleep = mock.Mock(side_effect=AssertionError('sleep without load probe'))
        clock = mock.Mock(side_effect=AssertionError('clock without load probe'))
        real = task.run_task

        def run(*args, **kwargs):
            kwargs['_load_probe'] = dict(loadavg=None, sleep=sleep, clock=clock)
            return real(*args, **kwargs)

        with mock.patch.object(task, 'run_task', side_effect=run):
            code, result, _ = self.invoke(extra_args=('--load-max', '5.5'), run_statuses=('timeout',))
        self.assertIn(code, (0, 1), result)
        self.assertEqual(result['attempts'], 2, result)
        records = list(self.log().records(event='load_probe_unavailable'))
        self.assertEqual([r['data'] for r in records], [
            dict(phase='start', plan_id=self.saved['plan_id']),
            dict(phase='gate', plan_id=self.saved['plan_id']),
        ])
        self.assertEqual(list(self.log().records(event='load_wait')), [])
        self.assertTrue(self.log().verify()['ok'])
        sleep.assert_not_called()
        clock.assert_not_called()

    def test_cancellation_during_start_wait_prevents_attempt_and_call_charge(self):
        probe = Probe((8,))
        budget = planrun.Budget(max_calls=1, clock=probe.clock)
        real = task.run_task

        def sleep(seconds):
            probe.sleep(seconds)
            os.kill(os.getpid(), signal.SIGINT)

        def run(*args, **kwargs):
            kwargs.update(_load_probe=dict(probe.hooks(), sleep=sleep), _budget=budget)
            return real(*args, **kwargs)

        with mock.patch.object(task, 'run_task', side_effect=run):
            code, result, _ = self.invoke(extra_args=('--load-max', '5'))
        self.assertEqual((code, result['state'], result['attempts']), (130, 'interrupted', 0), result)
        self.assertEqual(self.requests, [])
        self.assertEqual(budget.calls, 0)
        self.assertEqual(list(self.log().records(event='attempt.started')), [])
        self.assertEqual([r['data']['phase'] for r in self.log().records(event='load_wait')], ['start'])

    def test_cancellation_received_during_gate_wait_prevents_gate(self):
        probe = Probe((0, 8, 0))
        real = task.run_task

        def sleep(seconds):
            probe.sleep(seconds)
            os.kill(os.getpid(), signal.SIGINT)

        def run(*args, **kwargs):
            kwargs['_load_probe'] = dict(probe.hooks(), sleep=sleep)
            return real(*args, **kwargs)

        with mock.patch.object(task, 'run_task', side_effect=run), \
                mock.patch.object(CodexAdapter, 'cancel', return_value=True), \
                mock.patch.object(gate_lite, 'gate', side_effect=AssertionError('gate after cancellation')) as gate:
            code, result, _ = self.invoke(extra_args=('--load-max', '5'))
        self.assertEqual((code, result['state'], result['reason']), (130, 'interrupted', 'cancelled'), result)
        gate.assert_not_called()
        self.assertEqual([r['data']['phase'] for r in self.log().records(event='load_wait')], ['gate'])

    def test_plan_passes_option_and_probe_to_every_task_including_resume(self):
        self.saved = self.save([plan_task(), plan_task('T2', depends_on=['T1'])])
        self.actions.write_text('[{"README.md": "First\\n"}, {"README.md": "Second\\n"}]')
        probe = Probe((0,) * 10)
        hooks = probe.hooks()
        real_plan, real_task = planrun.run_plan, task.run_task
        forwarded = []

        def run_plan(*args, **kwargs):
            return real_plan(*args, _load_probe=hooks, **kwargs)

        def run_task(*args, **kwargs):
            forwarded.append((args[1], kwargs['load_max'], kwargs['_load_probe'], kwargs['_resume']))
            return real_task(*args, **kwargs)

        def interrupt(request):
            os.kill(os.getpid(), signal.SIGINT)

        with mock.patch.object(planrun, 'run_plan', side_effect=run_plan), \
                mock.patch.object(task, 'run_task', side_effect=run_task):
            self.assertEqual(self.invoke_plan(before=interrupt, extra_args=('--load-max', '2.5'))[0], 130)
            code, result, _ = self.invoke_plan(resume=True, extra_args=('--load-max', '2.5'))
        self.assertEqual((code, result['state']), (0, 'completed'), result)
        self.assertEqual([(key, value, resume) for key, value, _, resume in forwarded],
                         [('T1', 2.5, False), ('T1', 2.5, True), ('T2', 2.5, True)])
        self.assertTrue(all(actual is hooks for _, _, actual, _ in forwarded))
        self.assertEqual(probe.loadavg.call_count, 5)
        self.assertEqual(probe.sleeps, [])
