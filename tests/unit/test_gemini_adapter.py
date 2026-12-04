"""Hermetic, model-free Gemini authentication and name-only key checks."""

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
from orcexe import proc
from orcexe.adapters.base import Adapter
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
        if name in ('GEMINI_API_KEY',):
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


if __name__ == '__main__':
    unittest.main()
