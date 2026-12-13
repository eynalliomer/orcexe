"""Hermetic Gemini authentication and execution using fake CLIs only."""

from collections.abc import Mapping
from dataclasses import replace
import io
import json
import math
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

from tests.unit._timing import roomy, scaled
from tests.unit.test_gitutil import GitFixture
from orcexe import proc, redact
from orcexe.adapters import base, gemini
from orcexe.adapters.base import Adapter, RunRequest, validate_run_result
from orcexe.adapters.gemini import GeminiAdapter


class NameOnlyEnvironment(Mapping):
    """Membership is allowed; fetching the key value must fail the test."""

    def __init__(self, values):
        self.values = values

    def __contains__(self, name):
        return name in self.values

    def __iter__(self):
        return iter(self.values)

    def __len__(self):
        return len(self.values)

    def __getitem__(self, name):
        if name.upper() == 'GEMINI_API_KEY':
            raise AssertionError('API key value was read')
        return self.values[name]


class GeminiAdapterTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='orcexe-gemini-')
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name).resolve()
        self.home = self.directory / 'home'
        self.home.mkdir()
        self.bin = self.directory / 'bin'
        self.bin.mkdir()
        self.calls = self.directory / 'calls.jsonl'
        self.env = {name: os.environ[name] for name in
                    ('SystemRoot', 'SYSTEMROOT', 'WINDIR', 'PATHEXT', 'ComSpec')
                    if name in os.environ}
        self.env.update(HOME=str(self.home), USERPROFILE=str(self.home), PATH=str(self.bin),
                        PYTHONDONTWRITEBYTECODE='1')

    def adapter(self, **options):
        options.setdefault('env', self.env)
        options.setdefault('auth_timeout_s', roomy())
        options.setdefault('kill_grace_s', scaled(.1))
        return GeminiAdapter(**options)

    def fake(self, name='agy', payload='Fetching available models...\ngemini-4-carbon-low\tGemini 4 Carbon (Low)\nclaude-opus-5-5-high\tClaude Opus\n', code=0, delay=0, stderr='fixture diagnostic\n'):
        script = self.bin / (name + '-cli.py' if os.name == 'nt' else name)
        script.write_text(
            '#!' + sys.executable + '\n'
            'import json, os, sys, time\n'
            'from pathlib import Path\n'
            'with open(' + repr(str(self.calls)) + ', "a") as calls:\n'
            '    calls.write(json.dumps(dict(binary=' + repr(name) + ', argv=sys.argv[1:],\n'
            '        home=os.environ.get("HOME"), names=sorted(os.environ), cwd=os.getcwd(),\n'
            '        stdin=sys.stdin.read())) + "\\n")\n'
            'time.sleep(' + repr(delay) + ')\n'
            'sys.stdout.write(' + repr(payload) + ')\n'
            'sys.stderr.write(' + repr(stderr) + ')\n'
            'sys.exit(' + repr(code) + ')\n', encoding='utf-8')
        script.chmod(0o755)
        if os.name == 'nt':
            launcher = self.bin / (name + '.cmd')
            launcher.write_text('@echo off\n"' + sys.executable + '" "' + str(script) + '" %*\n')
            return launcher
        return script

    def log(self):
        return [json.loads(line) for line in self.calls.read_text().splitlines()] if self.calls.exists() else []

    def test_missing_binary_in_both_modes_even_with_key_name(self):
        self.env['GEMINI_API_KEY'] = 'fixture-key'
        for key_mode in (False, True):
            with self.subTest(mode=key_mode):
                adapter = self.adapter(key_mode=key_mode)
                self.assertIsInstance(adapter, Adapter)
                self.assertIsNone(adapter._binary())
                self.assertEqual(adapter.auth_status()['state'], 'missing')
        self.assertEqual(self.log(), [])

    def test_gemini_fallback_login_is_unverified_without_spawning(self):
        binary = self.fake('gemini')
        adapter = self.adapter()
        self.assertEqual(adapter._binary(), str(binary))
        self.assertEqual(adapter.auth_status(), dict(state='installed_no_auth',
            method='unknown', plan=None, source='none'))
        self.assertEqual(adapter.list_models(), dict(models=None, source='none'))
        self.assertEqual(self.log(), [])

    def test_models_probe_never_calls_unsupported_auth(self):
        self.fake()
        adapter = self.adapter()
        self.assertEqual(adapter.auth_status()['state'], 'ready')
        self.assertEqual(adapter.list_models(), dict(models=['gemini-4-carbon-low',
            'claude-opus-5-5-high'], source='probe'))
        self.assertEqual([c['argv'] for c in self.log()], [['models'], ['models']])
        self.assertTrue(all(c['stdin'] == '' for c in self.log()))

    def test_agy_preferred_and_failed_probe_does_not_fall_back(self):
        self.fake('gemini')
        agy = self.fake('agy')
        self.assertEqual(self.adapter()._binary(), str(agy))
        self.assertEqual(self.adapter().auth_status()['state'], 'ready')
        self.fake('agy', code=1)
        self.assertEqual(self.adapter().auth_status()['state'], 'installed_no_auth')
        self.assertEqual([call['binary'] for call in self.log()], ['agy', 'agy'])

    def test_failed_logged_out_or_unrecognized_probe_is_not_ready(self):
        cases = [('{"loggedIn": true}', 1), ('{"loggedIn": false}', 0),
                 ('{}', 0), ('[]', 0), ('null', 0), ('', 0), ('not JSON', 0), ('id\t', 0), ('\tName', 0), ('id\tName\textra', 0),
                 ('{"loggedIn": 1}', 0), ('{"loggedIn": "true"}', 0),
                 ('{"loggedIn": true}\n{"loggedIn": true}', 0),
                 ('{"loggedIn": true}junk', 0)]
        for payload, code in cases:
            with self.subTest(payload=payload, code=code):
                self.fake(payload=payload, code=code)
                self.assertEqual(self.adapter().auth_status()['state'], 'installed_no_auth')

    def test_key_mode_checks_presence_including_empty_value_without_spawning(self):
        self.fake()
        adapter = self.adapter(key_mode=True, env=self.env)
        self.assertEqual(adapter.auth_status()['state'], 'installed_no_auth')
        for value in ('', 'fixture-private-key'):
            with self.subTest(empty=value == ''):
                self.env['GEMINI_API_KEY'] = value
                env = NameOnlyEnvironment(self.env)
                adapter = self.adapter(key_mode=True, env=env, allow_extra=('GEMINI_API_KEY',))
                self.assertEqual(adapter.auth_status(), dict(state='ready', method='api_key', plan=None, source='env'))
                self.assertNotIn('GEMINI_API_KEY', adapter._environment())
        self.assertEqual(self.log(), [])

    def test_probe_never_reads_logs_or_forwards_key_or_account_details(self):
        self.fake(payload='fixture-account\ngemini-test\tGemini Test')
        self.env['GEMINI_API_KEY'] = 'fixture-private-key'
        adapter = self.adapter(env=NameOnlyEnvironment(self.env), allow_extra=('GEMINI_API_KEY',))
        output, error = io.StringIO(), io.StringIO()
        with mock.patch('sys.stdout', output), mock.patch('sys.stderr', error):
            result = adapter.auth_status()
        self.assertEqual(result['state'], 'ready')
        self.assertNotIn('GEMINI_API_KEY', self.log()[0]['names'])
        combined = json.dumps(result) + output.getvalue() + error.getvalue() + self.calls.read_text()
        for private in ('fixture-private-key', 'fixture-account', 'fixture diagnostic'):
            self.assertNotIn(private, combined)

    def test_stdout_limit_in_bytes_and_whole_document(self):
        good = 'gemini-test\tGemini Test'
        cases = [(good + ' ' * (65536 - len(good)), 'ready'),
                 (good + ' ' * 65536, 'installed_no_auth'),
                 (good + '\n' * 65536, 'installed_no_auth'),
                 ('{"loggedIn": true, "extra": "' + 'é' * 32768 + '"}', 'installed_no_auth')]
        for payload, state in cases:
            with self.subTest(length=len(payload)):
                self.fake(payload=payload)
                self.assertEqual(self.adapter().auth_status()['state'], state)

    def test_usage_parses_remaining_and_reset_and_fails_closed(self):
        good = ('Gemini Models\tWeekly Limit Remaining\t100%\t2026-12-18T19:00:58Z\n'
                'Claude and GPT models\tFive Hour Limit Remaining\t25%\t2026-12-12T01:00:00Z\n')
        self.fake(payload=good)
        quota = self.adapter().quota()
        self.assertEqual(quota['source'], 'probe')
        self.assertIsNone(quota['allowed'])
        self.assertEqual([w['used_pct'] for w in quota['windows']], [0, 75])
        self.assertEqual(quota['windows'][0]['resets_at'], '2026-12-18T19:00:58Z')
        self.assertEqual(self.log()[-1]['argv'], ['usage'])
        # Observed with agy 1.5.29: a window that has not started has no reset time.
        self.fake(payload=good + 'Claude and GPT models\tWeekly Limit Remaining\t100%\t\n')
        quota = self.adapter().quota()
        self.assertEqual([w['resets_at'] for w in quota['windows']],
                         ['2026-12-18T19:00:58Z', '2026-12-12T01:00:00Z', None])
        for payload, code in (('', 0), ('garbage', 0), (good, 2),
                              (good.replace('100%', '101%'), 0),
                              (good.replace('2026-12-18T19:00:58Z', 'bad'), 0)):
            self.fake(payload=payload, code=code)
            self.assertEqual(self.adapter().quota(), dict(windows=[], allowed=None, source='none'))

    def test_probe_timeout_is_bounded_and_not_ready(self):
        self.fake(delay=roomy() * 2)
        adapter = self.adapter(auth_timeout_s=scaled(.3), env=self.env)
        self.assertEqual(adapter.auth_status()['state'], 'installed_no_auth')

    def test_spawn_failure_and_incomplete_capture_fail_closed(self):
        self.fake()
        runner = proc.run

        def incomplete(argv, **options):
            observed = runner(argv, **options)
            return replace(observed, **changes)

        for changes in (dict(status='spawn_error', returncode=None), dict(status='cancelled'),
                        dict(pipes_held=True), dict(truncated_lines=1)):
            with self.subTest(changes=changes), mock.patch.object(proc, 'run', side_effect=incomplete):
                self.assertEqual(self.adapter().auth_status()['state'], 'installed_no_auth')


class GeminiRunTests(GitFixture):
    fake = GeminiAdapterTests.fake
    log = GeminiAdapterTests.log
    adapter = GeminiAdapterTests.adapter

    def setUp(self):
        super().setUp()
        self.seed()
        self.work = self.linked()
        self.bin = self.directory / 'gemini-bin'
        self.bin.mkdir()
        self.calls = self.directory / 'calls.jsonl'
        self.brief = self.directory / 'brief.md'
        self.brief.write_text('Do the fixture task', encoding='utf-8')
        self.env.update(PATH=str(self.bin), PYTHONDONTWRITEBYTECODE='1')

    def request(self, name='run', **options):
        req = RunRequest(name, 'T2', 'gemini', 'gemini-test', 'medium', 'review',
            str(self.work), str(self.brief), str(self.directory / name),
            # A fake run expected to finish gets the roomy bound (_timing.ROOMY_S);
            # 4 s / 3 s stalled under full-suite load. Deadline tests pass their own.
            timeout_s=roomy(), stall_s=roomy())
        return replace(req, **options)

    @staticmethod
    def stream(*events):
        return '\n'.join(json.dumps(event) for event in events) + '\n'

    def agy_payload(self, status='SUCCESS', response='OK\n'):
        return self.stream(
            dict(event='init', init=dict(model='gemini-4-carbon-low', cwd=str(self.work),
                                        permission_mode='request-review')),
            dict(event='step_update', step_update=dict(step_index=1, state='ACTIVE',
                 step_type='agent_response', text_delta='Intermediate')),
            dict(event='result', result=dict(status=status, response=response,
                 duration_seconds=4.03, num_turns=1, usage=dict(input_tokens=12299,
                 output_tokens=2, thinking_tokens=0, cache_read_tokens=0, total_tokens=12301))))

    def test_agy_write_profile_is_refused_without_spawning(self):
        # Decision 041: agy --sandbox does not bound its file tools, so write never runs.
        self.fake('agy', payload=self.agy_payload())
        req = self.request('write', profile='write',
                           run_dir=str(self.work / '.orcexe' / 'runs' / 'write'))
        result = self.adapter().run(req)
        self.assertEqual(result['status'], 'blocked')
        self.assertIn('agy_write_unsafe', result['warnings'])
        self.assertFalse(any('-p' in entry['argv'] for entry in self.log()))

    def test_agy_success_usage_and_profile_permissions(self):
        for profile in ('review',):
            self.fake('agy', payload=self.agy_payload())
            req = self.request(profile, profile=profile,
                               run_dir=str(self.work / '.orcexe' / 'runs' / profile))
            result = self.adapter().run(req)
            self.assertEqual(result['status'], 'completed')
            self.assertEqual(Path(result['final_text_path']).read_text(), 'OK\n')
            self.assertEqual(result['usage'], dict(input=12299, output=2, reasoning=0,
                                                 cached_read=0, cache_write=None))
            self.assertEqual(result['model_actual'], 'gemini-4-carbon-low')
            argv = self.log()[-1]['argv']
            self.assertEqual(argv[argv.index('--print-timeout') + 1], '{}s'.format(math.ceil(req.timeout_s)))
            self.assertNotIn('--dangerously-skip-permissions', argv)
            # The brief sits alone in input/; only that directory joins the workspace.
            added = Path(argv[argv.index('--add-dir') + 1])
            self.assertEqual(added, Path(req.run_dir) / 'input')
            self.assertEqual(sorted(p.name for p in added.iterdir()), ['brief.md'])
            self.assertIn(str(added / 'brief.md'), argv[argv.index('-p') + 1])
            self.assertEqual(argv[-2:], ['--mode', 'plan'])
            self.assertNotIn('--sandbox', argv)
            self.assertEqual(self.log()[-1]['stdin'], '')

    def test_print_timeout_is_whole_seconds_and_probes_leave_the_caller_cwd(self):
        self.fake('agy', payload=self.agy_payload())
        # A fractional bound is rounded up to whole seconds (not '1e-05s' or '30.0s').
        self.adapter().run(self.request('fraction', timeout_s=roomy() + 0.4))
        argv = self.log()[-1]['argv']
        self.assertEqual(argv[argv.index('--print-timeout') + 1], '{}s'.format(math.ceil(roomy() + 0.4)))
        self.fake('agy', payload='gemini-4-carbon-low\tGemini 4 Carbon (Low)\n')
        self.adapter().auth_status()
        self.assertNotEqual(Path(self.log()[-1]['cwd']).resolve(), Path.cwd().resolve())

    def test_agy_failed_missing_result_and_permission_denial(self):
        for name, payload, stderr in (
                ('failed', self.agy_payload(status='ERROR'), ''),
                ('missing', self.stream(dict(event='init')), ''),
                ('bad-result', self.stream(dict(event='result', result={'status': 'SUCCESS'})), ''),
                ('early-error', self.stream(dict(event='error'),
                    *([dict(event='step_update', step_update={})] * 40)) + self.agy_payload(), ''),
                ('permission', self.agy_payload(response=''),
                 'jetski: no output produced — a tool required the "read_file" permission '
                 'that headless mode cannot prompt for, so it was auto-denied password=SecretCanary93'),
                # Review 2026-12-11: a denial with prose left must not pass as completed.
                ('permission-prose', self.agy_payload(response='Looks fine to me.'),
                 'jetski: no output produced — a tool required the "read_file" permission '
                 'that headless mode cannot prompt for, so it was auto-denied')):
            self.fake('agy', payload=payload, stderr=stderr)
            result = self.adapter().run(self.request(name))
            self.assertEqual(result['status'], 'failed')
            if name.startswith('permission'):
                self.assertIn('permission_denied', result['warnings'])
            if name == 'permission':
                tail = Path(result['stderr_tail_path']).read_text()
                self.assertIn('auto-denied', tail)
                self.assertNotIn('SecretCanary93', tail)
                self.assertEqual(Path(result['final_text_path']).read_text(), '')

    def test_resolved_binary_noninteractive_argv_and_filtered_environment(self):
        self.env['GEMINI_API_KEY'] = 'fixture-' + 'private-key'
        self.env['gemini_api_key'] = 'fixture-' + 'lower-key'
        self.env['UNRELATED_VALUE'] = 'fixture-private-value'
        payload = self.stream(dict(type='message', role='assistant', content='Answer'),
                              dict(type='result', status='success'))
        self.fake('gemini', payload=payload)
        for case, name in enumerate(('gemini',), 1):
            with self.subTest(case=case):
                if name == 'agy':
                    self.fake('agy', payload=payload)
                req = self.request(name)
                adapter = self.adapter(env=NameOnlyEnvironment(self.env),
                    allow_extra=('GEMINI_API_KEY', 'gemini_api_key'))
                runner = proc.run
                with mock.patch.object(proc, 'run', wraps=runner) as run:
                    result = adapter.run(req)
                validate_run_result(result, run_dir=req.run_dir)
                self.assertTrue(result['status'] == 'completed', 'case id %d' % case)
                self.assertTrue(adapter.final_text(req.run_id) == 'Answer', 'case id %d' % case)
                calls = [call for call in run.call_args_list if Path(call.args[0][0]).parent == self.bin]
                self.assertTrue(len(calls) == 1, 'case id %d' % case)
                argv = calls[0].args[0]
                prompt = 'Read the task brief at {} and carry it out. Follow its rules exactly.'.format(
                    Path(req.run_dir) / 'brief.md')
                self.assertTrue(argv == [str(self.bin / (name + '.cmd' if os.name == 'nt' else name)),
                    '-p', prompt, '--output-format', 'stream-json', '--model', req.model],
                    'case id %d' % case)
                call = self.log()[-1]
                self.assertTrue(call['binary'] == name and call['stdin'] == '', 'case id %d' % case)
                self.assertTrue(call['home'] == str(self.home), 'case id %d' % case)
                self.assertTrue(not {'GEMINI_API_KEY', 'gemini_api_key', 'UNRELATED_VALUE'}
                                .intersection(call['names']), 'case id %d' % case)
                self.assertTrue(calls[0].kwargs['max_line_bytes'] == 65536, 'case id %d' % case)

    def test_stream_deltas_final_redaction_and_redacted_artifacts(self):
        canary = 'Synthetic93' + 'ValueMaterial'
        answer = json.dumps({'reason': 'pass' + 'word' + '=' + canary, 'pass': True})
        payload = self.stream(dict(type='message', role='user', content='Ignore this'),
            dict(type='message', role='assistant', content=answer[:20], delta=True),
            dict(type='message', role='assistant', content=answer[20:], delta=True),
            dict(type='result', status='success'))
        self.fake('gemini', payload=payload)
        adapter, req = self.adapter(), self.request()
        self.assertTrue(gemini._redact_final is base._redact_final, 'case id 10')
        with mock.patch.object(gemini, '_redact_final', wraps=base._redact_final) as final:
            result = adapter.run(req)
        self.assertTrue(final.call_count == 1, 'case id 11')
        text = Path(result['final_text_path']).read_text(encoding='utf-8')
        self.assertTrue(canary not in text and '[REDACTED:' in text, 'case id 12')
        self.assertTrue(json.loads(text) == redact.redact_obj(json.loads(answer)), 'case id 13')
        self.assertTrue(adapter.final_text(req.run_id) == text, 'case id 14')
        events = [json.loads(line) for line in Path(result['events_path']).read_text().splitlines()]
        self.assertTrue(len(events) == 4, 'case id 15')
        # A complete secret in an independent event is redacted before publication.
        self.fake('gemini', payload=self.stream(dict(type='message', role='assistant', content=answer),
                                    dict(type='result', status='success')))
        result = self.adapter().run(self.request('whole'))
        self.assertTrue(canary not in Path(result['events_path']).read_text(), 'case id 16')

    def test_nonzero_and_error_events_fail_even_with_success_text(self):
        for case, code, terminal in ((20, 7, dict(type='result', status='success')),
                (21, 0, dict(type='result', status='error')),
                (22, 0, dict(type='error', message='fixture error'))):
            self.fake('gemini', payload=self.stream(dict(type='message', role='assistant', content='Done'), terminal),
                      code=code)
            result = self.adapter().run(self.request('case%d' % case))
            self.assertTrue(result['status'] == 'failed' and result['exit_code'] == code,
                            'case id %d' % case)

    def test_real_timeout_and_runner_status_mapping(self):
        self.fake('gemini', delay=roomy(2))
        result = self.adapter().run(self.request('timeout', timeout_s=scaled(.3)))
        self.assertTrue(result['status'] == 'timeout', 'case id 30')
        self.fake('gemini', payload=self.stream(dict(type='message', role='assistant', content='Done'),
                                    dict(type='result', status='success')))
        runner = proc.run
        for case, status, expected in ((31, 'spawn_error', 'failed'), (32, 'stalled', 'stalled'),
                                       (33, 'cancelled', 'cancelled')):
            def run(argv, **options):
                result = runner(argv, **options)
                return replace(result, status=status) if Path(argv[0]).parent == self.bin else result
            with mock.patch.object(proc, 'run', side_effect=run):
                result = self.adapter().run(self.request('case%d' % case))
            self.assertTrue(result['status'] == expected, 'case id %d' % case)

    def test_malformed_nonobject_and_oversized_lines_do_not_hide_final(self):
        payload = 'not JSON\n[]\nnull\n' + 'x' * 65537 + '\n' + self.stream(
            dict(type='message', role='assistant', content='Final answer'),
            dict(type='result', status='success'))
        self.fake('gemini', payload=payload)
        adapter, req = self.adapter(), self.request()
        result = adapter.run(req)
        self.assertTrue(adapter.final_text(req.run_id) == 'Final answer', 'case id 40')
        self.assertTrue('output_capped' in result['warnings'], 'case id 41')
        self.assertTrue(all(len(line.encode('utf-8')) < 66000 for line in
            Path(result['events_path']).read_text().splitlines()), 'case id 42')

    def test_models_and_quota_remain_unknown_and_missing_binary_fails(self):
        adapter = self.adapter()
        self.assertTrue(adapter.list_models() == dict(models=None, source='none'), 'case id 50')
        self.assertTrue(adapter.quota() == dict(windows=[], allowed=None, source='none'), 'case id 51')
        result = adapter.run(self.request())
        self.assertTrue(result['status'] == 'failed', 'case id 52')
        self.assertTrue(self.log() == [], 'case id 53')

    def test_long_stream_keeps_answer_and_earlier_error_evidence(self):
        messages = [dict(type='message', role='assistant', content='chunk ', delta=True)] * 40
        self.fake('gemini', payload=self.stream(*messages, dict(type='result', status='success')))
        adapter, req = self.adapter(), self.request()
        result = adapter.run(req)
        self.assertTrue(result['status'] == 'completed', 'case id 60')
        self.assertTrue(adapter.final_text(req.run_id) == 'chunk ' * 40, 'case id 61')
        self.fake('gemini', payload=self.stream(dict(type='error'), *messages,
                                     dict(type='result', status='success')))
        result = self.adapter().run(self.request('error'))
        self.assertTrue(result['status'] == 'failed', 'case id 62')

    def test_result_text_replaces_intermediate_messages_and_preserves_json(self):
        answer = json.dumps({'reason': 'Checked `' + 'to' + 'ken' + '=call("sample")`.', 'pass': True})
        self.fake('gemini', payload=self.stream(dict(type='message', role='assistant', content='Intermediate'),
            dict(type='result', status='success', result=answer)))
        adapter, req = self.adapter(), self.request()
        result = adapter.run(req)
        self.assertTrue(result['status'] == 'completed', 'case id 70')
        self.assertTrue(json.loads(adapter.final_text(req.run_id)) == redact.redact_obj(json.loads(answer)),
                        'case id 71')

    def test_accumulated_text_is_byte_bounded_and_main_write_is_refused(self):
        message = dict(type='message', role='assistant', content='é' * 10000, delta=True)
        self.fake('gemini', payload=self.stream(*([message] * 5), dict(type='result', status='success')))
        adapter, req = self.adapter(), self.request()
        result = adapter.run(req)
        self.assertTrue(len(adapter.final_text(req.run_id).encode('utf-8')) <= 65536, 'case id 80')
        self.assertTrue(result['warnings'].count('output_capped') == 1, 'case id 81')
        result = adapter.run(self.request('main-write', profile='write', workdir=str(self.main)))
        self.assertTrue(result['status'] == 'blocked', 'case id 82')
        self.assertTrue('main_worktree_write_refused' in result['warnings'], 'case id 83')
        self.assertTrue(len(self.log()) == 1, 'case id 84')


if __name__ == '__main__':
    unittest.main()
