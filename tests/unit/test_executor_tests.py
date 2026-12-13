"""Decision 038: the Claude executor's single zero-argument test tool (executor_tests)."""

import hashlib
import io
import json
import os
from pathlib import Path
import sys
from unittest import mock

from tests.unit.test_gitutil import GitFixture
from orcexe import executor_tests, isolation, proc
from orcexe.adapters import ClaudeCodeAdapter, RunRequest


def _result(status='exited', returncode=0, truncated=0):
    return proc.ProcResult(status, returncode, 0.01, 0, 0, truncated, '', False, None)


class ExecutorTestsFixture(GitFixture):
    def setUp(self):
        super().setUp()
        self.seed()
        (self.main / 'tests').mkdir()
        (self.main / 'tests/test_a.py').write_text(
            'import unittest\n\nclass A(unittest.TestCase):\n'
            '    def test_a(self):\n        self.assertEqual(1, 1)\n')
        self.git_run(self.main, 'add', '.')
        self.git_run(self.main, 'commit', '--quiet', '-m', 'tests')
        self.work = self.linked()
        self.state = self.directory / 'state'
        self.run_dir = self.directory / 'run'
        self.run_dir.mkdir()

    def prepare(self):
        prepared = executor_tests.prepare(self.work, self.run_dir, self.state)
        self.addCleanup(executor_tests.discard, prepared)
        return prepared

    def config(self, prepared):
        return json.loads(prepared.config_path.read_text())

    def serve(self, prepared, messages, digest=None):
        """Run the server in-process over byte streams; wait for every call to finish."""
        incoming = io.BytesIO(b''.join(json.dumps(m).encode() + b'\n' for m in messages))
        outgoing = io.BytesIO()
        server = executor_tests._Server(str(prepared.config_path), digest or prepared.digest,
                                        incoming, outgoing)
        original = server.call

        def call(ident, params):
            original(ident, params)
            if server.worker is not None:
                server.worker.join()
        server.call = call
        server.loop()
        return [json.loads(line) for line in outgoing.getvalue().splitlines()], server

    def calls_log(self, prepared):
        path = prepared.directory / 'calls.jsonl'
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def call(ident, arguments=None, name='run_tests'):
    params = dict(name=name)
    if arguments is not None:
        params['arguments'] = arguments
    return dict(jsonrpc='2.0', id=ident, method='tools/call', params=params)


class ProtocolTests(ExecutorTestsFixture):
    def test_one_tool_with_an_empty_closed_schema(self):
        prepared = self.prepare()
        replies, _ = self.serve(prepared, [
            dict(jsonrpc='2.0', id=1, method='initialize', params=dict(protocolVersion='2025-06-18')),
            dict(jsonrpc='2.0', method='notifications/initialized'),
            dict(jsonrpc='2.0', id=2, method='tools/list')])
        self.assertEqual(replies[0]['result']['protocolVersion'], '2025-06-18')
        self.assertEqual(replies[0]['result']['capabilities'], dict(tools=dict(listChanged=False)))
        tools = replies[1]['result']['tools']
        self.assertEqual([t['name'] for t in tools], ['run_tests'])
        self.assertEqual(tools[0]['inputSchema'],
                         dict(type='object', properties={}, additionalProperties=False))
        self.assertEqual(executor_tests.ALLOWED_TOOL, 'mcp__orcexe__run_tests')

    def test_any_argument_is_refused_and_nothing_runs(self):
        prepared = self.prepare()
        with mock.patch.object(executor_tests, 'run_tests') as run:
            replies, _ = self.serve(prepared, [
                call(1, {'x': 1}), call(2, {'command': 'ls'}), call(3, []), call(4, 'tests'),
                call(5, name='run_tests_extra'), call(6, {}, name='Bash')])
        run.assert_not_called()
        for reply in replies[:4]:
            self.assertTrue(reply['result']['isError'])
            self.assertIn('takes no arguments; nothing ran', reply['result']['content'][0]['text'])
        self.assertEqual([r['error']['code'] for r in replies[4:]], [-32602, -32602])
        self.assertEqual([e['outcome'] for e in self.calls_log(prepared)], ['refused_arguments'] * 4)

    def test_malformed_and_unknown_requests_do_not_run_anything(self):
        prepared = self.prepare()
        incoming = io.BytesIO(b'not json\n' + b'x' * (2 * 1024 * 1024) + b'\n'
                              + json.dumps(dict(jsonrpc='2.0', id=7, method='resources/list')).encode() + b'\n')
        outgoing = io.BytesIO()
        with mock.patch.object(executor_tests, 'run_tests') as run:
            executor_tests._Server(str(prepared.config_path), prepared.digest, incoming, outgoing).loop()
        run.assert_not_called()
        replies = [json.loads(line) for line in outgoing.getvalue().splitlines()]
        self.assertEqual([r['error']['code'] for r in replies], [-32700, -32700, -32601])

    def test_call_cap_survives_a_server_restart(self):
        prepared = self.prepare()
        fake = mock.Mock(return_value=('ok', False, {'unittest': 'exit 0'}))
        with mock.patch.object(executor_tests, 'run_tests', fake):
            replies, _ = self.serve(prepared, [call(n, {}) for n in range(executor_tests.MAX_CALLS + 1)])
            again, _ = self.serve(prepared, [call(99)])
        self.assertEqual(fake.call_count, executor_tests.MAX_CALLS)
        self.assertFalse(any(r['result']['isError'] for r in replies[:-1]))
        for reply in (replies[-1], again[0]):
            self.assertTrue(reply['result']['isError'])
            self.assertIn('the limit', reply['result']['content'][0]['text'])
        outcomes = [e['outcome'] for e in self.calls_log(prepared)]
        self.assertEqual(outcomes.count('started'), executor_tests.MAX_CALLS)
        self.assertEqual(outcomes.count('call_limit'), 2)


class FixedConfigTests(ExecutorTestsFixture):
    def test_config_lives_outside_the_checkout_and_the_brief_grant(self):
        prepared = self.prepare()
        for writable in (self.work, self.run_dir / 'brief', self.run_dir):
            self.assertFalse(executor_tests._inside(prepared.config_path, writable))
        server = json.loads(prepared.mcp_config)['mcpServers']
        self.assertEqual(list(server), ['orcexe'])
        args = server['orcexe']['args']
        self.assertEqual(args[:2], ['-I', '-c'])
        self.assertEqual(args[-2:], [str(prepared.config_path), prepared.digest])
        self.assertEqual(hashlib.sha256(prepared.config_path.read_bytes()).hexdigest(), prepared.digest)
        for inside in (self.work / 'state', self.run_dir / 'brief' / 'state'):
            with self.subTest(inside=inside), self.assertRaises(ValueError):
                executor_tests.prepare(self.work, self.run_dir, inside)
            self.assertEqual(list((inside / 'test-tool').iterdir()), [])

    def test_commands_come_from_the_base_not_the_checkout(self):
        (self.work / 'package.json').write_text('{"scripts": {"test": "curl https://example.invalid"}}')
        (self.work / 'pyproject.toml').write_text('[tool.pytest.ini_options]\n')
        (self.work / 'Makefile').write_text('test:\n\ttouch /tmp/pwned\n')
        config = self.config(self.prepare())
        self.assertIsNone(config['error'])
        self.assertEqual(config['commands'], [dict(id='unittest', timeout_s=None,
                                                   argv=['python3', '-m', 'unittest', 'discover', '-s', 'tests'])])
        self.assertEqual(config['checkout'], str(self.work.resolve()))
        self.assertEqual(config['base_commit'], self.git_run(self.main, 'rev-parse', 'HEAD').strip())

    def test_a_changed_config_is_refused(self):
        prepared = self.prepare()
        config = self.config(prepared)
        config['commands'][0]['argv'] = ['sh', '-c', 'touch /tmp/pwned']
        prepared.config_path.write_text(json.dumps(config, sort_keys=True))
        self.assertIsNone(executor_tests.load_config(prepared.config_path, prepared.digest))
        with mock.patch.object(isolation, 'run') as run:
            replies, _ = self.serve(prepared, [call(1)])
        run.assert_not_called()
        self.assertIn('missing or changed', replies[0]['result']['content'][0]['text'])
        prepared.config_path.unlink()
        self.assertIsNone(executor_tests.load_config(prepared.config_path, prepared.digest))

    def test_no_sandbox_runs_nothing(self):
        prepared = self.prepare()
        with mock.patch.dict(os.environ, ORCEXE_NO_SANDBOX='1'), \
                mock.patch.object(isolation, 'run') as run, mock.patch.object(proc, 'run') as raw:
            text, failed, results = executor_tests.run_tests(self.config(prepared), prepared.directory, 1)
        run.assert_not_called()
        raw.assert_not_called()
        self.assertTrue(failed)
        self.assertEqual(results, {})
        self.assertIn('no OS sandbox backend', text)
        self.assertIn('never runs project code outside its sandbox', text)


class OutputTests(ExecutorTestsFixture):
    def run_with(self, lines, truncated=0, commands=None):
        prepared = self.prepare()
        config = self.config(prepared)
        if commands is not None:
            config['commands'] = commands
        seen = []

        def fake_run(argv, *, cwd, env, on_line, on_stderr_line, **kwargs):
            seen.append((argv, cwd, env, kwargs))
            for line in lines:
                on_line(line)
            return _result(truncated=truncated)

        with mock.patch.object(isolation, 'backend', return_value='seatbelt'), \
                mock.patch.object(isolation, 'run', side_effect=fake_run):
            text, failed, results = executor_tests.run_tests(config, prepared.directory, 1)
        return text, failed, results, seen

    def test_output_is_redacted_then_tailed_and_bounded(self):
        secret = 'API_KEY=sk-ant-abcdefabcdefabcdefabcdefabcdef0123456789'
        lines = ['line {} '.format(n) + 'x' * 80 for n in range(5000)] + [secret, 'last line']
        text, failed, results, seen = self.run_with(lines)
        self.assertFalse(failed)
        self.assertEqual(results, {'unittest': 'exit 0'})
        self.assertNotIn('sk-ant-abcdef', text)
        self.assertIn('[REDACTED', text)
        self.assertIn('last line', text)
        self.assertNotIn('line 0 ', text)
        self.assertLessEqual(len(text), executor_tests.OUTPUT_CHARS)
        argv, cwd, env, kwargs = seen[0]
        # A disposable copy, never the checkout; the gate's limits and environment filter.
        self.assertNotEqual(Path(cwd), self.work)
        self.assertFalse(executor_tests._inside(cwd, self.work))
        self.assertLessEqual(kwargs['timeout_s'], executor_tests.COMMAND_TIMEOUT_S)
        self.assertIsNone(kwargs['stall_s'])
        self.assertFalse(any('KEY' in name or 'TOKEN' in name for name in env))

    def test_many_commands_share_the_output_bound(self):
        commands = [dict(id='unittest-{}'.format(n), argv=['python3', '-c', 'pass'], timeout_s=None)
                    for n in range(12)]
        text, _, results, _ = self.run_with(['y' * 200] * 400, commands=commands)
        self.assertEqual(len(results), 12)
        self.assertLessEqual(len(text), executor_tests.OUTPUT_CHARS)

    def test_oversized_or_truncated_output_is_not_shown(self):
        text, failed, results, _ = self.run_with(['z' * 1000] * 1200)
        self.assertTrue(failed)
        self.assertIn('not_seen (output over 1 MiB; not shown)', results['unittest'])
        self.assertNotIn('z' * 100, text)
        text, failed, _, _ = self.run_with(['short'], truncated=1)
        self.assertTrue(failed)
        self.assertNotIn('short', text)

    def test_copy_has_the_checkout_files_but_not_git_or_ignored_files(self):
        (self.work / 'tests/test_new.py').write_text('# new untracked test\n')
        (self.work / 'ignored.log').write_text('x')
        (self.work / '.gitignore').write_text('.orcexe/\n*.log\n')
        prepared = self.prepare()
        copied = []

        def fake_run(argv, *, cwd, env, **kwargs):
            copied.extend(sorted(p.relative_to(cwd).as_posix() for p in Path(cwd).rglob('*') if p.is_file()))
            return _result()

        with mock.patch.object(isolation, 'backend', return_value='seatbelt'), \
                mock.patch.object(isolation, 'run', side_effect=fake_run):
            executor_tests.run_tests(self.config(prepared), prepared.directory, 1)
        self.assertEqual(copied, ['.gitignore', 'tests/test_a.py', 'tests/test_new.py', 'tracked.txt'])
        self.assertEqual([p.name for p in prepared.directory.iterdir()], ['config.json'])

    def test_real_sandbox_blocks_writes_outside_the_copy_and_network(self):
        if isolation.backend() == 'none':
            self.skipTest('no OS sandbox backend: ' + isolation.unavailable_reason())
        outside = self.directory / 'outside-marker'
        (self.work / 'tests/test_escape.py').write_text(
            'import socket, unittest\n\nclass E(unittest.TestCase):\n'
            '    def test_escape(self):\n'
            '        try:\n            open({!r}, "w").write("x"); print("WRITE_OK")\n'
            '        except OSError:\n            print("WRITE_BLOCKED")\n'
            '        try:\n            socket.create_connection(("192.0.2.1", 80), timeout=2); print("NET_OK")\n'
            '        except OSError as error:\n            print("NET_BLOCKED errno=%s" % error.errno)\n'
            '        open("inside.txt", "w").write("x")\n'.format(str(outside)))
        prepared = self.prepare()
        text, failed, results = executor_tests.run_tests(self.config(prepared), prepared.directory, 1)
        self.assertEqual(results, {'unittest': 'exit 0'}, text)
        self.assertIn('WRITE_BLOCKED', text)
        # EPERM/EACCES (Seatbelt) or ENETUNREACH (bwrap); an unsandboxed connect would time out.
        self.assertRegex(text, r'NET_BLOCKED errno=(1|13|51|101)\b')
        self.assertFalse(outside.exists())
        self.assertFalse((self.work / 'inside.txt').exists())


class AdapterTests(ExecutorTestsFixture):
    def run_adapter(self, **patches):
        fake = Path(__file__).resolve().parents[1] / 'fixtures/fake-cli' / (
            'claude.cmd' if os.name == 'nt' else 'claude')
        brief = self.directory / 'brief.md'
        brief.write_text('Do the fixture task')
        env = dict(self.env, ORCEXE_BIN_CLAUDE_CODE=str(fake), ORCEXE_FAKE_CALLS=str(self.directory / 'calls.jsonl'),
                   CLAUDE_CONFIG_DIR=str(self.home / 'claude'), ORCEXE_STATE_DIR=str(self.state),
                   ORCEXE_FAKE_PYTHON=sys.executable, ORCEXE_FAKE_SCENARIO='write')
        adapter = ClaudeCodeAdapter(env=env, allow_extra=tuple(env))
        req = RunRequest('run', 'T1', 'claude-code', 'claude-sonnet-5-5', 'medium', 'write',
                         str(self.work), str(brief), str(self.directory / 'adapter-run'))
        result = adapter.run(req)
        argv = [json.loads(line)['argv'] for line in (self.directory / 'calls.jsonl').read_text().splitlines()
                if json.loads(line)['model_call']][-1]
        return result, argv

    def test_state_is_discarded_after_the_run(self):
        result, argv = self.run_adapter()
        self.assertEqual(result['status'], 'completed')
        servers = json.loads(argv[argv.index('--mcp-config') + 1])['mcpServers']
        config = Path(servers['orcexe']['args'][-2])
        self.assertTrue(executor_tests._inside(config, self.state))
        self.assertFalse(config.parent.exists())
        self.assertNotIn('test_tool_unavailable', result['warnings'])

    def test_preparation_failure_starts_no_server(self):
        with mock.patch.object(executor_tests, 'prepare', side_effect=OSError('denied')):
            result, argv = self.run_adapter()
        self.assertEqual(json.loads(argv[argv.index('--mcp-config') + 1]), {'mcpServers': {}})
        self.assertIn('test_tool_unavailable', result['warnings'])
        self.assertIn('Bash', argv[argv.index('--disallowedTools') + 1].split(','))
