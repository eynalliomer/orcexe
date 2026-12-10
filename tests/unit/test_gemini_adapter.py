"""Hermetic Gemini authentication and execution using fake CLIs only."""

from collections.abc import Mapping
from dataclasses import replace
import io
import json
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

    def fake(self, name='gemini', payload='{"loggedIn": true}', code=0, delay=0):
        script = self.bin / (name + '-cli.py' if os.name == 'nt' else name)
        script.write_text(
            '#!' + sys.executable + '\n'
            'import json, os, sys, time\n'
            'from pathlib import Path\n'
            'with open(' + repr(str(self.calls)) + ', "a") as calls:\n'
            '    calls.write(json.dumps(dict(binary=' + repr(name) + ', argv=sys.argv[1:],\n'
            '        home=os.environ.get("HOME"), names=sorted(os.environ),\n'
            '        stdin=sys.stdin.read())) + "\\n")\n'
            'time.sleep(' + repr(delay) + ')\n'
            'sys.stdout.write(' + repr(payload) + ')\n'
            'sys.stderr.write("fixture diagnostic\\n")\n'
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

    def test_gemini_fallback_and_noninteractive_status_only(self):
        binary = self.fake()
        adapter = self.adapter()
        self.assertEqual(adapter._binary(), str(binary))
        self.assertEqual(adapter.auth_status(), dict(state='ready', method='unknown', plan=None, source='probe'))
        calls = self.log()
        self.assertEqual(len(calls), 1)
        names = calls[0].pop('names')
        self.assertTrue(set(adapter._environment()).issubset(names))
        self.assertEqual(calls, [dict(binary='gemini', argv=['auth', 'status', '--json'],
            home=str(self.home), stdin='')])
        home_entries = {entry.name for entry in self.home.iterdir()}
        self.assertNotIn('.gemini', home_entries)
        self.assertTrue(home_entries <= {'Library'})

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
                 ('{}', 0), ('[]', 0), ('null', 0), ('', 0), ('not JSON', 0),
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
        self.fake(payload='{"loggedIn": true, "account": "fixture-account"}')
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
        good = '{"loggedIn": true}'
        cases = [(good + ' ' * (65536 - len(good)), 'ready'),
                 (good + ' ' * 65536, 'installed_no_auth'),
                 (good + '\n' * 65536, 'installed_no_auth'),
                 ('{"loggedIn": true, "extra": "' + 'é' * 32768 + '"}', 'installed_no_auth')]
        for payload, state in cases:
            with self.subTest(length=len(payload)):
                self.fake(payload=payload)
                self.assertEqual(self.adapter().auth_status()['state'], state)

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

    def test_resolved_binary_noninteractive_argv_and_filtered_environment(self):
        self.env['GEMINI_API_KEY'] = 'fixture-' + 'private-key'
        self.env['gemini_api_key'] = 'fixture-' + 'lower-key'
        self.env['UNRELATED_VALUE'] = 'fixture-private-value'
        payload = self.stream(dict(type='message', role='assistant', content='Answer'),
                              dict(type='result', status='success'))
        self.fake(payload=payload)
        for case, name in enumerate(('gemini', 'agy'), 1):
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
        self.fake(payload=payload)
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
        self.fake(payload=self.stream(dict(type='message', role='assistant', content=answer),
                                    dict(type='result', status='success')))
        result = self.adapter().run(self.request('whole'))
        self.assertTrue(canary not in Path(result['events_path']).read_text(), 'case id 16')

    def test_nonzero_and_error_events_fail_even_with_success_text(self):
        for case, code, terminal in ((20, 7, dict(type='result', status='success')),
                (21, 0, dict(type='result', status='error')),
                (22, 0, dict(type='error', message='fixture error'))):
            self.fake(payload=self.stream(dict(type='message', role='assistant', content='Done'), terminal),
                      code=code)
            result = self.adapter().run(self.request('case%d' % case))
            self.assertTrue(result['status'] == 'failed' and result['exit_code'] == code,
                            'case id %d' % case)

    def test_real_timeout_and_runner_status_mapping(self):
        self.fake(delay=roomy(2))
        result = self.adapter().run(self.request('timeout', timeout_s=scaled(.3)))
        self.assertTrue(result['status'] == 'timeout', 'case id 30')
        self.fake(payload=self.stream(dict(type='message', role='assistant', content='Done'),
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
        self.fake(payload=payload)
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
        self.fake(payload=self.stream(*messages, dict(type='result', status='success')))
        adapter, req = self.adapter(), self.request()
        result = adapter.run(req)
        self.assertTrue(result['status'] == 'completed', 'case id 60')
        self.assertTrue(adapter.final_text(req.run_id) == 'chunk ' * 40, 'case id 61')
        self.fake(payload=self.stream(dict(type='error'), *messages,
                                     dict(type='result', status='success')))
        result = self.adapter().run(self.request('error'))
        self.assertTrue(result['status'] == 'failed', 'case id 62')

    def test_result_text_replaces_intermediate_messages_and_preserves_json(self):
        answer = json.dumps({'reason': 'Checked `' + 'to' + 'ken' + '=call("sample")`.', 'pass': True})
        self.fake(payload=self.stream(dict(type='message', role='assistant', content='Intermediate'),
            dict(type='result', status='success', result=answer)))
        adapter, req = self.adapter(), self.request()
        result = adapter.run(req)
        self.assertTrue(result['status'] == 'completed', 'case id 70')
        self.assertTrue(json.loads(adapter.final_text(req.run_id)) == redact.redact_obj(json.loads(answer)),
                        'case id 71')

    def test_accumulated_text_is_byte_bounded_and_main_write_is_refused(self):
        message = dict(type='message', role='assistant', content='é' * 10000, delta=True)
        self.fake(payload=self.stream(*([message] * 5), dict(type='result', status='success')))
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
