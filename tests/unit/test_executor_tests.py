"""Decision 038: the Claude executor's single zero-argument test tool (executor_tests)."""

import base64
import errno
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from tests.unit.test_gitutil import GitFixture
from orcexe import executor_tests, gate_lite, gitutil, isolation, proc
from orcexe.adapters import ClaudeCodeAdapter, RunRequest


def _result(status='exited', returncode=0, truncated=0, pipes_held=False):
    return proc.ProcResult(status, returncode, 0.01, 0, 0, truncated, '', False, None, pipes_held)


def _hide_enclosing_git(directory):
    """Model an outside tree even when the runner's TMPDIR is below a checkout.

    Git markers created inside the fixture remain visible to the path checks.
    """
    enclosing = {str(parent / '.git') for parent in Path(directory).resolve().parents}
    lexists = os.path.lexists
    return mock.patch.object(os.path, 'lexists', side_effect=lambda path:
                             False if os.fspath(path) in enclosing else lexists(path))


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
    def test_unknown_command_entries_have_a_fixed_reason(self):
        directory = self.main / '.orcexe'
        directory.mkdir()
        base = self.git_run(self.main, 'rev-parse', 'HEAD').strip()
        for entry in ('private_entry_xyz', 'python spare', 'id.extra', 'source_path',
                      'yaml.version', 'yaml.commands', 'yaml.python', 'yaml.id',
                      'yaml.argv', 'yaml.timeout_s'):
            for contents in (f'version: 1\ncommands: []\n{entry}: 1\n',
                             'version: 1\ncommands:\n  - id: tests\n    argv: [true]\n'
                             f'    {entry}: 1\n'):
                with self.subTest(entry=entry, contents=contents):
                    (directory / 'commands.yaml').write_text(contents)
                    config = executor_tests.gate_config(executor_tests.empty_config(), self.main,
                                                        base, lambda commands: commands)
                    self.assertEqual(config['error'], 'commands_invalid: unknown key')
                    self.assertNotIn(entry, config['error'])
                    self.assertEqual(config['commands'], [])

    def test_known_command_errors_keep_their_reason(self):
        for reason in ('version', 'commands', 'commands.id', 'commands.argv', 'commands.timeout_s',
                       'commands.yaml', 'commands.yaml is a link',
                       'commands.yaml.python (interpreter: expected "major.minor")'):
            with self.subTest(reason=reason), mock.patch.object(
                    gate_lite, 'detect_commands', side_effect=gate_lite._ConfigError(reason)):
                config = executor_tests.gate_config(executor_tests.empty_config(), self.main,
                                                    'base', lambda commands: commands)
                self.assertEqual(config['error'], 'commands_invalid: ' + reason)

    def test_malformed_commands_yaml_keeps_its_reason(self):
        directory = self.main / '.orcexe'
        directory.mkdir()
        base = self.git_run(self.main, 'rev-parse', 'HEAD').strip()
        for contents in ('version: [\n', '[]\n', 'plain scalar\n'):
            with self.subTest(contents=contents):
                (directory / 'commands.yaml').write_text(contents)
                config = executor_tests.gate_config(executor_tests.empty_config(), self.main,
                                                    base, lambda commands: commands)
                self.assertEqual(config['error'], 'commands_invalid: commands.yaml')

    def test_command_validation_keeps_its_source_path_reason(self):
        with mock.patch.object(gate_lite, 'detect_commands', return_value=[]), \
                mock.patch.object(gate_lite, '_commands',
                                  side_effect=gate_lite._ConfigError('commands.source_path')):
            config = executor_tests.gate_config(executor_tests.empty_config(), self.main,
                                                'base', lambda commands: commands)
        self.assertEqual(config['error'], 'commands_invalid: commands.source_path')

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
            # Refused before anything is created.
            self.assertFalse(os.path.lexists(inside))

    def test_stale_run_directories_are_swept_but_fresh_ones_kept(self):
        root = executor_tests.state_root(self.state)
        root.mkdir(parents=True)
        old, fresh = root / 'run-old', root / 'run-fresh'
        for folder in (old, fresh):
            (folder / 'copy-x').mkdir(parents=True)
        stale = time.time() - executor_tests.STALE_S - 60
        os.utime(old, (stale, stale))
        (root / 'run-link').symlink_to(self.work)
        prepared = self.prepare()
        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists())
        self.assertTrue((root / 'run-link').is_symlink() and self.work.exists())
        self.assertTrue(prepared.directory.exists())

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


def _preflight(argv):
    return Path(argv[0]).name == 'true' or argv[1:] == ['-c', 'pass']


class ResultTests(ExecutorTestsFixture):
    """Decision 038, final form: one word per command, never output, exit code or timeout."""

    def run_with(self, lines=(), result=None, commands=None, refused=None):
        prepared = self.prepare()
        config = self.config(prepared)
        if commands is not None:
            config['commands'] = commands
        seen = []

        def fake_run(argv, *, cwd, env, on_line=None, on_stderr_line=None, **kwargs):
            if _preflight(argv):
                return _result()
            seen.append((argv, cwd, env, on_line, on_stderr_line, kwargs))
            for line in lines:   # what the command printed; nobody is listening
                if on_line is not None:
                    on_line(line)
            return result or _result()

        with mock.patch.object(isolation, 'backend', return_value='seatbelt'), \
                mock.patch.object(executor_tests, '_toolchain', return_value=(['/toolchain'], [], refused or {})), \
                mock.patch.dict(os.environ, GITHUB_TOKEN='fake-value-1', OPENAI_API_KEY='fake-value-2'), \
                mock.patch.object(isolation, 'run', side_effect=fake_run):
            text, failed, results = executor_tests.run_tests(config, prepared.directory, 1)
        return text, failed, results, seen

    def test_output_is_never_kept_or_returned(self):
        secret = 'API_KEY=sk-ant-abcdefabcdefabcdefabcdefabcdef0123456789'
        text, failed, results, seen = self.run_with(['visible line', secret, 'last line'])
        self.assertFalse(failed)
        self.assertEqual(results, {'unittest': 'passed'})
        self.assertIn('unittest: passed', text)
        for fragment in ('visible line', 'sk-ant', 'last line', 'REDACTED'):
            self.assertNotIn(fragment, text)
        argv, cwd, env, on_line, on_stderr_line, kwargs = seen[0]
        self.assertIsNone(on_line)
        self.assertIsNone(on_stderr_line)
        # A disposable copy, never the checkout; the gate's limits and environment filter.
        self.assertNotEqual(Path(cwd), self.work)
        self.assertFalse(executor_tests._inside(cwd, self.work))
        self.assertLessEqual(kwargs['timeout_s'], executor_tests.COMMAND_TIMEOUT_S)
        self.assertIsNone(kwargs['stall_s'])
        # The injected KEY/TOKEN variables existed in this process and were filtered.
        self.assertNotIn('GITHUB_TOKEN', env)
        self.assertNotIn('OPENAI_API_KEY', env)
        self.assertFalse(any('fake-value' in value for value in env.values()))
        self.assertEqual(kwargs['reads'], ['/toolchain'])

    def test_exit_code_timeout_and_truncation_all_read_as_failed(self):
        for result in (_result(returncode=1), _result(returncode=173), _result(status='timeout', returncode=None),
                       _result(status='stalled', returncode=None), _result(truncated=1, returncode=173)):
            text, failed, results, _ = self.run_with(['x' * 50], result=result)
            self.assertTrue(failed)
            self.assertEqual(results, {'unittest': 'failed'})
            self.assertNotIn('173', text)
            self.assertNotIn('timeout', text)
            self.assertNotIn('stalled', text)
            self.assertNotIn('x' * 50, text)

    def test_output_limits_fail_even_with_exit_zero_and_keep_no_output(self):
        for result in (_result(truncated=1), _result(pipes_held=True),
                       _result(truncated=2, pipes_held=True)):
            with self.subTest(result=result):
                text, failed, results, seen = self.run_with(['discard-this-output'], result=result)
                self.assertTrue(failed)
                self.assertEqual(results, {'unittest': 'failed'})
                self.assertNotIn('discard-this-output', text)
                self.assertTrue(seen)
                for _, _, _, on_line, on_stderr_line, _ in seen:
                    self.assertIsNone(on_line)
                    self.assertIsNone(on_stderr_line)

    def test_a_refusal_shows_its_category_never_a_path(self):
        reason = 'interpreter path bare home subdirectory: /Users/someone/SECRET-PATH-VALUE'
        text, failed, results, seen = self.run_with(refused={'unittest': reason})
        self.assertTrue(failed)
        self.assertEqual(results, {'unittest': 'not run (interpreter path bare home subdirectory)'})
        self.assertNotIn('SECRET-PATH-VALUE', text)
        self.assertEqual(seen, [])

    def test_many_commands_stay_within_the_bound(self):
        commands = [dict(id='unittest-{}'.format(n), argv=['python3', '-c', 'pass'], timeout_s=None)
                    for n in range(12)]
        text, _, results, _ = self.run_with(['y' * 200] * 400, commands=commands)
        self.assertEqual(len(results), 12)
        self.assertLessEqual(len(text), executor_tests.OUTPUT_CHARS)
        self.assertNotIn('y' * 20, text)

    def test_copy_has_the_checkout_files_but_not_git_or_ignored_files(self):
        (self.work / 'tests/test_new.py').write_text('# new untracked test\n')
        (self.work / 'ignored.log').write_text('x')
        (self.work / '.gitignore').write_text('.orcexe/\n*.log\n')
        prepared = self.prepare()
        copied = []

        def fake_run(argv, *, cwd, env, **kwargs):
            if not _preflight(argv) and not copied:
                copied.extend(sorted(p.relative_to(cwd).as_posix() for p in Path(cwd).rglob('*') if p.is_file()))
            return _result()

        with mock.patch.object(isolation, 'backend', return_value='seatbelt'), \
                mock.patch.object(executor_tests, '_toolchain', return_value=([], [], {})), \
                mock.patch.object(isolation, 'run', side_effect=fake_run):
            executor_tests.run_tests(self.config(prepared), prepared.directory, 1)
        self.assertEqual(copied, ['.gitignore', 'tests/test_a.py', 'tests/test_new.py', 'tracked.txt'])
        self.assertEqual([p.name for p in prepared.directory.iterdir()], ['config.json'])

    def test_the_tool_never_signals_a_process(self):
        # Re-review 3, P1-A: the old reaper matched foreign processes. Nothing here kills;
        # the call's own children are stopped only by proc.run's cancel/timeout handling.
        source = Path(executor_tests.__file__).read_text()
        for name in ('os.kill', 'killpg', 'sandbox_check', 'proc_listallpids', 'SIGKILL', 'SIGSTOP', 'ctypes'):
            self.assertNotIn(name, source)
        self.assertNotIn('output', executor_tests.TOOL_SPEC['inputSchema'])
        self.assertIn('never its output', executor_tests.TOOL_SPEC['description'])

    def test_cleanup_failure_keeps_the_results(self):
        # Review 4, P3-a: an undeletable copy must not replace the per-command lines.
        with mock.patch.object(executor_tests.shutil, 'rmtree', side_effect=PermissionError('x')):
            text, failed, results, _ = self.run_with()
        self.assertEqual(results, {'unittest': 'passed'})
        self.assertIn('unittest: passed', text)

    def test_an_internal_error_has_a_fixed_text(self):
        prepared = self.prepare()

        class Chosen(Exception):
            pass
        with mock.patch.object(executor_tests, 'run_tests', side_effect=Chosen()):
            replies, _ = self.serve(prepared, [call(1)])
        text = replies[-1]['result']['content'][0]['text']
        self.assertEqual(text, 'not run: internal error')

    def test_relative_path_entries_are_dropped_for_the_server(self):
        environ = dict(PATH=os.pathsep.join(['node_modules/.bin', '', '/usr/bin', '.', '/bin']))
        executor_tests._absolute_path_only(environ)
        self.assertEqual(environ['PATH'], os.pathsep.join(['/usr/bin', '/bin']))
        environ = dict(PATH='.')
        executor_tests._absolute_path_only(environ)
        self.assertEqual(environ['PATH'], os.defpath)

    def test_every_link_in_a_binary_chain_is_found(self):
        base = (self.directory / 'links').resolve()
        (base / 'real' / 'bin').mkdir(parents=True)
        (base / 'real' / 'bin' / 'tool').write_text('')
        (base / 'alias').symlink_to(base / 'real', target_is_directory=True)
        (base / 'venv' / 'bin').mkdir(parents=True)
        (base / 'venv' / 'bin' / 'tool3.12').symlink_to(base / 'alias' / 'bin' / 'tool')
        (base / 'venv' / 'bin' / 'tool3').symlink_to('tool3.12')
        self.assertEqual(executor_tests._links(base / 'venv' / 'bin' / 'tool3'),
                         [str(base / 'venv/bin/tool3'), str(base / 'venv/bin/tool3.12'), str(base / 'alias')])
        self.assertEqual(executor_tests._links(base / 'real' / 'bin' / 'tool'), [])

    def test_a_project_root_outside_home_is_never_a_read(self):
        # Review 4, P3-d: an editable install or binary on another volume.
        root = self.directory / 'volume' / 'project'
        (root / 'src').mkdir(parents=True)
        (root / '.git').mkdir()
        with mock.patch.object(executor_tests, '_home_of', return_value=None):
            self.assertIn('project root with .git', executor_tests._home_entry_problem(root))
            self.assertIsNone(executor_tests._home_entry_problem(root / 'src'))

    def test_real_sandbox_blocks_writes_outside_the_copy_and_network(self):
        if isolation.backend() == 'none':
            self.skipTest('no OS sandbox backend: ' + isolation.unavailable_reason())
        outside = self.directory / 'outside-marker'
        (self.work / 'tests/test_escape.py').write_text(
            'import errno, socket, unittest\n\nclass E(unittest.TestCase):\n'
            '    def test_escape(self):\n'
            '        with self.assertRaises(OSError):\n            open({!r}, "w").write("x")\n'
            '        with self.assertRaises(OSError) as caught:\n'
            '            socket.create_connection(("192.0.2.1", 80), timeout=2)\n'
            # EPERM/EACCES (Seatbelt) or ENETUNREACH (bwrap); an unsandboxed connect would time out.
            '        self.assertIn(caught.exception.errno, (1, 13, 51, 101))\n'
            '        open("inside.txt", "w").write("x")\n'.format(str(outside)))
        prepared = self.prepare()
        text, failed, results = executor_tests.run_tests(self.config(prepared), prepared.directory, 1)
        self.assertEqual(results, {'unittest': 'passed'}, text)
        self.assertFalse(outside.exists())
        self.assertFalse((self.work / 'inside.txt').exists())
        # The same fixture with a failing assertion reads as failed (the check is not vacuous).
        (self.work / 'tests/test_escape.py').write_text(
            'import unittest\n\nclass E(unittest.TestCase):\n'
            '    def test_escape(self):\n        self.fail("SHOULD-NOT-SURFACE")\n')
        text, failed, results = executor_tests.run_tests(self.config(prepared), prepared.directory, 2)
        self.assertEqual(results, {'unittest': 'failed'}, text)
        self.assertNotIn('SHOULD-NOT-SURFACE', text)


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


def _needs_sandbox(case):
    if isolation.backend() == 'none':
        case.skipTest('no OS sandbox backend: ' + isolation.unavailable_reason())


def _python_reads(case):
    """The running interpreter's reads exactly as _toolchain derives them (prefixes, plus the
    binary and its link as exact files when it lives under a home, e.g. a uv python)."""
    reads, files, refused = executor_tests._toolchain(
        [dict(id='t', argv=[sys.executable, '-c', 'pass'], timeout_s=None)], isolation.child_env()[0], None,
        time.monotonic() + 30)
    case.assertEqual(refused, {})
    case.read_files = files
    return reads


class InterpreterCheckoutTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='orcexe-probes-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        enclosing = _hide_enclosing_git(self.root)
        enclosing.start()
        self.addCleanup(enclosing.stop)
        self.main, self.linked = self.root / 'main', self.root / 'linked'
        self.main.mkdir()
        self.linked.mkdir()
        self.checkouts = [str(self.main), str(self.linked)]
        self.deadline = time.monotonic() + 30

    def toolchain(self, binary, paths=None):
        with mock.patch.object(executor_tests, '_python_paths', return_value=paths) as probe, \
                mock.patch.object(executor_tests, '_xcrun_cache', return_value=None):
            value = executor_tests._toolchain(
                [dict(id='py', argv=[str(binary), '-V'])], dict(PATH=os.defpath), None,
                self.deadline, self.main, checkouts=self.checkouts)
        return value, probe

    def test_checkout_binary_link_hops_and_real_targets_are_never_probed(self):
        outside = self.root / 'python3'
        outside.write_text('must never run')
        outside.chmod(0o755)
        venv = self.main / '.venv' / 'bin' / 'python3'
        venv.parent.mkdir(parents=True)
        venv.symlink_to(outside)
        sibling = self.linked / 'python3'
        sibling.write_text('must never run')
        sibling.chmod(0o755)
        via_hop = self.root / 'python-hop'
        via_hop.symlink_to(venv)
        via_target = self.root / 'python-target'
        via_target.symlink_to(sibling)
        for binary in (venv, sibling, via_hop, via_target):
            with self.subTest(binary=binary):
                (reads, files, refused), probe = self.toolchain(binary)
                self.assertEqual((reads, files, refused), ([], [], {'py': 'binary inside a checkout'}))
                probe.assert_not_called()
        self.assertIsNone(executor_tests._checkout_problem(self.root / 'main-other/python3', self.checkouts))

    def test_reported_prefixes_and_entries_inside_any_checkout_are_refused(self):
        outside = self.root / 'bin/python3'
        outside.parent.mkdir()
        outside.write_text('unused')
        outside.chmod(0o755)
        for reported in (self.main / 'src', self.linked / 'src'):
            reported.mkdir()
            for index in (0, 1, 2, 3, 4):
                paths = ['/opt/python'] * 5
                paths[index] = str(reported)
                with self.subTest(path=reported, index=index):
                    (reads, _, refused), probe = self.toolchain(outside, paths)
                    self.assertEqual(refused, {'py': 'interpreter path inside a checkout'})
                    self.assertEqual(reads, [])
                    probe.assert_called_once()

    def test_check_lists_once_and_never_runs_checkout_binaries(self):
        outside = self.root / 'python3'
        outside.write_text('must never run')
        outside.chmod(0o755)
        venv = self.main / '.venv/bin/python3'
        venv.parent.mkdir(parents=True)
        venv.symlink_to(outside)
        sibling = self.linked / 'python3'
        sibling.write_text('must never run')
        sibling.chmod(0o755)
        config = executor_tests.empty_config(self.linked)
        config.update(main=str(self.main), python=dict(declared='3.12', source='commands.yaml'),
                      commands=[dict(id=name, argv=[str(path), '-V'], timeout_s=None)
                                for name, path in (('venv', venv), ('sibling', sibling))])
        copy = self.root / 'copy'
        copy.mkdir()
        with mock.patch.object(gitutil, 'worktrees', return_value=self.checkouts) as listing, \
                mock.patch.object(isolation, 'backend', return_value='seatbelt'), \
                mock.patch.object(isolation, 'run', return_value=_result()) as run, \
                mock.patch.object(gate_lite, 'resolve_python', return_value=None) as resolve, \
                mock.patch.object(executor_tests, '_python_paths') as paths, \
                mock.patch.object(executor_tests, '_remove'):
            error, _, _, results = executor_tests.check(
                config, self.root, copier=lambda scratch, deadline: (copy, []))
        self.assertIsNone(error)
        self.assertEqual(results, {'venv': 'not run (binary inside a checkout)',
                                   'sibling': 'not run (binary inside a checkout)'})
        listing.assert_called_once_with(self.main)
        resolve.assert_called_once()
        self.assertEqual(resolve.call_args.kwargs['checkouts'], self.checkouts)
        paths.assert_not_called()
        self.assertEqual([Path(c.args[0][0]).name for c in run.call_args_list], ['true'])

    def test_only_entry_markers_refuse_home_and_nonhome_entries(self):
        entry = self.main / 'src/deep'
        entry.mkdir(parents=True)
        for directory in (self.main / '.git', self.main / 'src/.git', entry / '.git', entry / '.env'):
            directory.write_text('gitdir: elsewhere')
            for home in (None, str(self.root)):
                with self.subTest(marker=directory, home=home), \
                        mock.patch.object(executor_tests, '_home_of', return_value=home):
                    if directory.parent == entry:
                        self.assertEqual(executor_tests._home_entry_problem(entry),
                                         'project root with ' + directory.name + ': ' + str(entry))
                    else:
                        self.assertIsNone(executor_tests._home_entry_problem(entry))
            directory.unlink()

    def test_reported_site_packages_below_unrelated_git_ancestor_are_granted(self):
        prefix = self.root / 'toolchain'
        binary = prefix / 'bin/python3'
        binary.parent.mkdir(parents=True)
        binary.write_text('must never run')
        binary.chmod(0o755)
        managed = self.root / 'managed'
        site = managed / 'lib/python3.12/site-packages'
        site.mkdir(parents=True)
        (managed / '.git').mkdir()
        paths = [str(prefix)] * 4 + [str(site)]
        for home in (str(self.root), '/nonexistent-home'):
            with self.subTest(home=home), mock.patch.object(isolation, 'homes', return_value=[home]):
                (reads, _, refused), probe = self.toolchain(binary, paths)
                self.assertEqual(refused, {})
                self.assertIn(str(site), reads)
                probe.assert_called_once_with(str(binary), dict(PATH=os.defpath), self.deadline)

    def test_main_node_modules_grants_exactly_the_dependency_tree(self):
        (self.main / '.git').mkdir()
        modules = self.main / 'node_modules'
        (modules / 'pkg').mkdir(parents=True)
        with mock.patch.object(executor_tests, '_xcrun_cache', return_value=None):
            reads, files, refused = executor_tests._toolchain(
                [], dict(PATH=os.defpath), None, self.deadline, self.main, checkouts=self.checkouts)
        self.assertEqual((reads, files, refused), ([os.path.realpath(modules)], [], {}))

    def test_isolated_path_probe_restores_outside_venv_site_packages_without_loading_them(self):
        import site
        venv = self.root / 'venv'
        (venv / 'bin').mkdir(parents=True)
        binary = venv / 'bin/python3'
        binary.symlink_to(sys.executable)
        cfg = venv / 'pyvenv.cfg'
        base = str(self.root / 'base')
        for include in (False, True):
            cfg.write_text('Include-System-Site-Packages = ' + ('TrUe' if include else 'false') + '\n')
            site_prefixes = [str(venv)] + ([base, base] if include else [])
            expected_sites = site.getsitepackages(site_prefixes)
            def run(argv, **kwargs):
                self.assertEqual(argv[:4], [str(binary), '-I', '-S', '-c'])
                output = io.StringIO()
                with mock.patch.object(sys, 'executable', str(binary)), \
                        mock.patch.object(sys, 'base_prefix', base), \
                        mock.patch.object(sys, 'base_exec_prefix', base), \
                        mock.patch.object(sys, 'path', ['', '/stdlib']), \
                        mock.patch.object(sys, 'stdout', output):
                    exec(argv[4], {})
                kwargs['on_line'](output.getvalue().strip())
                return _result()
            with self.subTest(include=include), mock.patch.object(isolation, 'run', side_effect=run):
                paths = executor_tests._python_paths(str(binary), {}, self.deadline)
            self.assertEqual(paths, [str(venv), base, str(venv), base]
                             + ['/stdlib'] + expected_sites)
            for folder in site.getsitepackages([str(venv)]):
                Path(folder).mkdir(parents=True, exist_ok=True)
            (reads, files, refused), _ = self.toolchain(binary, paths)
            self.assertEqual(refused, {})
            self.assertTrue(set(site.getsitepackages([str(venv)])) <= set(reads))

    def test_unreadable_checkout_list_refuses_every_python_command_without_probing(self):
        config = executor_tests.empty_config(self.linked)
        config.update(main=str(self.main), python=dict(declared='3.12', source='commands.yaml'),
                      commands=[dict(id=name, argv=[name, '-V'], timeout_s=None)
                                for name in ('python3', 'python', '/bin/python3', './python3')])
        copy = self.root / 'copy'
        copy.mkdir()
        with mock.patch.object(gitutil, 'worktrees', side_effect=gitutil.GitError('unreadable')) as listing, \
                mock.patch.object(isolation, 'backend', return_value='seatbelt'), \
                mock.patch.object(isolation, 'run', return_value=_result()) as run, \
                mock.patch.object(gate_lite, 'resolve_python') as resolve, \
                mock.patch.object(executor_tests, '_python_paths') as paths, \
                mock.patch.object(executor_tests, '_remove'):
            error, _, _, results = executor_tests.check(
                config, self.root, copier=lambda scratch, deadline: (copy, []))
        self.assertIsNone(error)
        self.assertEqual(results, {c['id']: 'not run (checkouts could not be listed)' for c in config['commands']})
        listing.assert_called_once_with(self.main)
        resolve.assert_not_called()
        paths.assert_not_called()
        self.assertEqual(len(run.call_args_list), 1)
        self.assertIn(Path(run.call_args.args[0][0]).name, ('true',))


class XcrunCacheTests(ExecutorTestsFixture):
    """macOS /usr/bin shims (git, clang) need their xcrun cache, or each call restarts xcodebuild."""

    def setUp(self):
        super().setUp()
        cached = mock.patch.object(executor_tests, '_DARWIN_TEMP_DIR', None)
        cached.start()
        self.addCleanup(cached.stop)

    def getconf(self, lines=(), result=None):
        def run(argv, **kwargs):
            for line in lines:
                kwargs['on_line'](line)
            return result or _result()
        return mock.patch.object(proc, 'run', side_effect=run)

    def test_only_our_own_singly_linked_regular_cache_file_is_named(self):
        folder = self.directory / 'darwin-temp'
        folder.mkdir()
        real = os.path.realpath(folder)
        root = mock.patch.object(executor_tests, '_DARWIN_TEMP_ROOT', os.path.realpath(self.directory) + '/')
        root.start()
        self.addCleanup(root.stop)
        self.assertIsNone(executor_tests._xcrun_cache(str(folder)))
        cache = folder / 'xcrun_db'
        cache.write_bytes(b'cache')
        self.assertEqual(executor_tests._xcrun_cache(str(folder)), os.path.join(real, 'xcrun_db'))
        self.assertIsNone(executor_tests._xcrun_cache('relative/folder'))
        self.assertIsNone(executor_tests._xcrun_cache(''))
        with mock.patch.object(executor_tests, '_DARWIN_TEMP_ROOT', '/nonexistent-temp-root/'):
            # A TMPDIR moved outside the per-user temp root (a project's .tmp) is not where xcrun looks.
            self.assertIsNone(executor_tests._xcrun_cache(str(folder)))
        target = self.home / 'target'
        target.write_bytes(b'x')
        cache.unlink()
        os.link(target, cache)
        self.assertIsNone(executor_tests._xcrun_cache(str(folder)))   # a hard link to another name
        cache.unlink()
        cache.symlink_to(target)
        self.assertIsNone(executor_tests._xcrun_cache(str(folder)))
        cache.unlink()
        cache.mkdir()
        self.assertIsNone(executor_tests._xcrun_cache(str(folder)))
        cache.rmdir()
        cache.write_bytes(b'cache')
        with mock.patch.object(os, 'getuid', return_value=cache.stat().st_uid + 1):
            self.assertIsNone(executor_tests._xcrun_cache(str(folder)))
        with mock.patch.object(executor_tests, '_foreign', return_value=True):
            self.assertIsNone(executor_tests._xcrun_cache(str(folder)))

    def test_the_toolchain_reads_the_cache_as_one_exact_file(self):
        folder = self.directory / 'darwin-temp'
        folder.mkdir()
        cache = folder / 'xcrun_db'
        cache.write_bytes(b'cache')
        alias = self.directory / 'temp-alias'
        alias.symlink_to(folder, target_is_directory=True)
        reported = self.directory / 'reported-alias'
        reported.symlink_to(folder, target_is_directory=True)
        for command_dir in (str(folder), str(alias) + '/'):
            with self.subTest(command_dir=command_dir), \
                    mock.patch.object(sys, 'platform', 'darwin'), \
                    mock.patch.object(executor_tests, '_DARWIN_TEMP_DIR', None), \
                    mock.patch.object(executor_tests, '_DARWIN_TEMP_ROOT', str(self.directory) + '/'), \
                    mock.patch.dict(os.environ, TMPDIR='/different/process/T/'), \
                    self.getconf([str(reported)]) as run, \
                    mock.patch.object(executor_tests, '_xcrun_cache', wraps=executor_tests._xcrun_cache) as checked:
                actual = executor_tests._toolchain([], dict(TMPDIR=command_dir), None, time.monotonic() + 30)
                self.assertEqual(actual, ([], [str(cache)], {}))
                checked.assert_called_once_with(os.path.realpath(folder))
                run.assert_called_once()

    def test_tmpdir_mismatch_missing_or_relative_grants_nothing(self):
        folder = self.directory / 'darwin-temp'
        other = self.directory / 'other-temp'
        for directory in (folder, other):
            directory.mkdir()
            (directory / 'xcrun_db').write_bytes(b'cache')
        for command_env in (dict(TMPDIR=str(other)), {}, dict(TMPDIR=''), dict(TMPDIR='relative/T')):
            with self.subTest(env=command_env), mock.patch.object(sys, 'platform', 'darwin'), \
                    mock.patch.object(executor_tests, '_DARWIN_TEMP_ROOT', str(self.directory) + '/'), \
                    mock.patch.dict(os.environ, TMPDIR=str(folder)), \
                    self.getconf([str(folder)]), mock.patch.object(executor_tests, '_xcrun_cache') as checked:
                self.assertEqual(executor_tests._toolchain([], command_env, None, time.monotonic() + 30),
                                 ([], [], {}))
                checked.assert_not_called()

    def test_getconf_answer_is_cached_and_independent_of_process_tmpdir(self):
        with mock.patch.object(sys, 'platform', 'darwin'), \
                mock.patch.dict(os.environ, TMPDIR='/different/process/T/'), \
                self.getconf(['/x/T/']) as run:
            self.assertEqual(executor_tests._darwin_temp_dir(), '/x/T/')
            self.assertEqual(executor_tests._darwin_temp_dir(), '/x/T/')
        run.assert_called_once()
        self.assertEqual(run.call_args.args, (['/usr/bin/getconf', 'DARWIN_USER_TEMP_DIR'],))
        self.assertGreater(run.call_args.kwargs['timeout_s'], 0)
        self.assertLessEqual(run.call_args.kwargs['timeout_s'], 5)
        self.assertEqual(run.call_args.kwargs['cwd'], '/')
        self.assertEqual(run.call_args.kwargs['env'], {})

    def test_failed_or_invalid_getconf_is_cached_and_grants_nothing(self):
        cases = [(['/x/T/'], _result(returncode=1)),
                 (['/x/T/'], _result(status='timeout', returncode=None)),
                 (['/x/T/'], _result(status='spawn_error', returncode=None)),
                 (['/x/T/'], _result(truncated=1)),
                 (['/x/T/'], _result(pipes_held=True)),
                 ([], _result()), ([''], _result()), (['relative/T/'], _result()),
                 (['/x/T/', '/other/T/'], _result()), (['/x/\0/T/'], _result())]
        for lines, result in cases:
            with self.subTest(lines=lines, status=result.status), \
                    mock.patch.object(sys, 'platform', 'darwin'), \
                    mock.patch.object(executor_tests, '_DARWIN_TEMP_DIR', None), \
                    self.getconf(lines, result) as run, \
                    mock.patch.object(executor_tests, '_xcrun_cache') as checked:
                self.assertEqual(executor_tests._darwin_temp_dir(), '')
                self.assertEqual(executor_tests._toolchain([], dict(TMPDIR='/x/T/'), None,
                                                         time.monotonic() + 30), ([], [], {}))
                run.assert_called_once()
                checked.assert_not_called()

    def test_getconf_oserror_is_cached(self):
        with mock.patch.object(sys, 'platform', 'darwin'), \
                mock.patch.object(proc, 'run', side_effect=OSError('unavailable')) as run:
            self.assertEqual(executor_tests._darwin_temp_dir(), '')
            self.assertEqual(executor_tests._darwin_temp_dir(), '')
            run.assert_called_once()

    def test_non_darwin_never_calls_getconf_or_grants_the_cache(self):
        with mock.patch.object(sys, 'platform', 'linux'), \
                mock.patch.object(executor_tests, '_DARWIN_TEMP_DIR', '/x/T/'), \
                self.getconf(['/x/T/']) as run, \
                mock.patch.object(executor_tests, '_xcrun_cache') as checked:
            self.assertEqual(executor_tests._darwin_temp_dir(), '')
            self.assertEqual(executor_tests._toolchain([], dict(TMPDIR='/x/T/'), None,
                                                     time.monotonic() + 30), ([], [], {}))
            run.assert_not_called()
            checked.assert_not_called()

    def test_the_sandboxed_command_can_read_the_cache_and_nothing_beside_it(self):
        _needs_sandbox(self)
        if sys.platform != 'darwin':
            self.skipTest('xcrun is macOS only')
        # The real per-user folder: the test runner gives each module its own TMPDIR.
        folder = subprocess.run(['getconf', 'DARWIN_USER_TEMP_DIR'], capture_output=True, text=True,
                                check=True).stdout.strip()
        cache = executor_tests._xcrun_cache(folder)
        if cache is None:
            self.skipTest('no xcrun cache on this host')
        with mock.patch.dict(os.environ, TMPDIR=folder):
            reads = _python_reads(self)
        self.assertIn(cache, self.read_files)
        neighbour = os.path.join(os.path.dirname(cache), 'orcexe-xcrun-neighbour-' + str(os.getpid()))
        with open(neighbour, 'w') as handle:
            handle.write('NEIGHBOUR')
        self.addCleanup(os.unlink, neighbour)
        text = RestrictedSandboxTests.sandboxed(self, RestrictedSandboxTests.READ, reads, cache, neighbour)
        self.assertIn('READ_OK ' + cache, text)
        self.assertIn('READ_BLOCKED ' + neighbour, text)


class RestrictedSandboxTests(ExecutorTestsFixture):
    """Security review P1: the tool's commands cannot read home or credentials, or reach other processes."""

    def sandboxed(self, script, reads, *args):
        copy = self.directory / 'copy-t' / 'checkout'
        copy.mkdir(parents=True, exist_ok=True)
        lines = []
        result = isolation.run([sys.executable, '-c', script, *args], cwd=str(copy), env=isolation.child_env()[0],
                               reads=reads, read_files=getattr(self, 'read_files', ()),
                               timeout_s=60, stall_s=None, on_line=lines.append,
                               on_stderr_line=lines.append)
        self.assertEqual((result.status, result.returncode), ('exited', 0), lines)
        return '\n'.join(lines)

    READ = ('import base64, os, sys\n'
            'for path in sys.argv[1:]:\n'
            '    try:\n'
            '        data = open(path, "rb").read() if os.path.isfile(path) else "\\n".join(os.listdir(path)).encode()\n'
            '        print("READ_OK", path, base64.b64encode(data).decode())\n'
            '    except OSError as error:\n'
            '        print("READ_BLOCKED", path, type(error).__name__)\n')

    def test_home_canaries_and_credential_paths_are_unreadable(self):
        _needs_sandbox(self)
        reads = _python_reads(self)
        fake_home = self.home
        (fake_home / '.codex').mkdir()
        (fake_home / '.codex' / 'auth.json').write_text('FAKE-CODEX-CANARY')
        (fake_home / '.gitconfig').write_text('FAKE-GITCONFIG-CANARY')
        (fake_home / 'tools').mkdir()
        (fake_home / 'tools' / 'tool.txt').write_text('TOOL-FILE')
        (fake_home / 'canary.txt').write_text('HOME-CANARY')
        import pwd
        real_home = pwd.getpwuid(os.getuid()).pw_dir
        with mock.patch.dict(os.environ, HOME=str(fake_home)):
            # The canary is never readable. bwrap may expose home ancestors of binds.
            text = self.sandboxed(self.READ, reads, str(fake_home / 'canary.txt'), real_home)
            self.assertIn('READ_BLOCKED ' + str(fake_home / 'canary.txt'), text)
            self.assertNotIn('READ_OK ' + str(fake_home / 'canary.txt'), text)
            listing_prefix = 'READ_OK ' + real_home + ' '
            listings = [line[len(listing_prefix):] for line in text.splitlines()
                        if line.startswith(listing_prefix)]
            if isolation.backend() == 'bwrap' and listings:
                self.assertEqual(len(listings), 1)
                home_path = Path(real_home).resolve()
                bound = [self.directory / 'copy-t' / 'checkout', *reads, *self.read_files]
                allowed = {Path(path).relative_to(home_path).parts[0] for path in bound
                           if home_path in Path(path).parents}
                entries = base64.b64decode(listings[0], validate=True).decode().splitlines()
                self.assertLessEqual(set(entries), allowed)
            else:
                self.assertIn('READ_BLOCKED ' + real_home, text)
                self.assertFalse(listings)
            # Even when a derived prefix covers the home, credential locations stay denied.
            text = self.sandboxed(self.READ, reads + [str(fake_home)], str(fake_home / 'tools' / 'tool.txt'),
                                  str(fake_home / '.codex' / 'auth.json'), str(fake_home / '.gitconfig'))
        self.assertIn('READ_OK ' + str(fake_home / 'tools' / 'tool.txt'), text)
        self.assertIn('READ_BLOCKED ' + str(fake_home / '.codex' / 'auth.json'), text)
        self.assertIn('READ_BLOCKED ' + str(fake_home / '.gitconfig'), text)
        self.assertNotIn('RkFLRS', text)   # base64 of "FAKE"

    def test_other_processes_are_unreachable(self):
        _needs_sandbox(self)
        if isolation.backend() != 'seatbelt':
            self.skipTest('bwrap: a private PID namespace hides other processes')
        marker = 'ORCEXE_OTHER_CANARY=' + os.urandom(6).hex()
        other = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],
                                 env=dict(os.environ, ORCEXE_OTHER_CANARY=marker.split('=', 1)[1]),
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (other.kill(), other.wait()))
        script = ('import ctypes, ctypes.util, os, sys\n'
                  'pid, marker = int(sys.argv[1]), sys.argv[2].encode()\n'
                  'libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)\n'
                  'mib = (ctypes.c_int * 3)(1, 49, pid)\n'
                  'size = ctypes.c_size_t(1 << 16); buf = ctypes.create_string_buffer(1 << 16)\n'
                  'r = libc.sysctl(mib, 3, buf, ctypes.byref(size), None, 0)\n'
                  'print("PROCARGS_LEAK" if r == 0 and marker in buf.raw[:size.value] else "PROCARGS_BLOCKED")\n'
                  'try:\n    os.kill(pid, 0); print("SIGNAL_OK")\n'
                  'except OSError as error:\n    print("SIGNAL_BLOCKED", error.errno)\n')
        # Outside the sandbox the same read does see the marker (the check is not vacuous).
        outside = subprocess.run([sys.executable, '-c', script, str(other.pid), marker], capture_output=True, text=True)
        self.assertIn('PROCARGS_LEAK', outside.stdout)
        text = self.sandboxed(script, _python_reads(self), str(other.pid), marker)
        self.assertIn('PROCARGS_BLOCKED', text)
        self.assertIn('SIGNAL_BLOCKED 1', text)

    def test_the_gate_profile_is_unchanged(self):
        gate = isolation.profile('/tmp/checkout', '/tmp/scratch')
        self.assertNotIn('file-read', gate)
        self.assertNotIn('process-info', gate)
        restricted = isolation.restricted_profile('/tmp/checkout', '/tmp/scratch', ['/opt/toolchain'])
        self.assertTrue(restricted.startswith(gate))
        allow = restricted.index('(allow file-read* (literal "/")')
        deny = restricted.index('(deny file-read*\n')
        self.assertLess(restricted.index('(deny file-read*)'), allow)
        self.assertLess(allow, deny)   # credential denies come last, so no allow reopens them
        for home in isolation.homes():
            self.assertNotIn('(subpath ' + isolation._quote(home) + ')\n', restricted[allow:deny])
            self.assertIn(isolation._quote(str(Path(home) / '.codex')), restricted[deny:])
        for rule in ('(allow process-info* (target same-sandbox))', '(allow signal (target same-sandbox))',
                     '(sysctl-name "kern.procargs2")'):
            self.assertIn(rule, restricted)

    def test_bwrap_restricted_argv(self):
        home = self.home
        (home / '.ssh').mkdir()
        (home / '.npmrc').write_text('x')
        with mock.patch.object(isolation, 'homes', return_value=[str(home)]):
            argv = isolation._bwrap_restricted_argv('/usr/bin/bwrap', '/c', '/t', [str(home)])
        joined = ' '.join(argv)
        self.assertNotIn('--ro-bind / /', joined)
        for piece in ('--unshare-all', '--proc /proc', '--dev /dev', '--die-with-parent',
                      '--tmpfs ' + str(home / '.ssh'), '--ro-bind /dev/null ' + str(home / '.npmrc'),
                      '--bind /c /c', '--bind /t /t'):
            self.assertIn(piece, joined)
        with mock.patch.object(isolation, 'homes', return_value=[str(home)]):
            plain = isolation._bwrap_restricted_argv('/usr/bin/bwrap', '/c', '/t', [])
        self.assertNotIn(str(home), ' '.join(plain))

    def test_bwrap_restricted_root_is_remounted_readonly_after_all_mounts(self):
        (self.home / '.ssh').mkdir()
        (self.home / '.npmrc').write_text('x')
        with mock.patch.object(isolation, 'homes', return_value=[str(self.home)]):
            argv = isolation._bwrap_restricted_argv('/usr/bin/bwrap', '/c', '/t',
                                                   [str(self.home)], ['/extra/file'])
        self.assertIn('--remount-ro', argv)
        remount = argv.index('--remount-ro')
        self.assertEqual(argv[remount:], ['--remount-ro', '/', '--chdir', '/c', '--'])
        for option in ('--ro-bind-try', '--ro-bind', '--bind', '--tmpfs', '--dev', '--proc'):
            positions = [index for index, argument in enumerate(argv) if argument == option]
            self.assertTrue(positions, option)
            for position in positions:
                self.assertLess(position, remount, option)

    def test_home_rooted_toolchain_is_narrowed(self):
        home = self.home
        with _hide_enclosing_git(home), \
                mock.patch.object(isolation, 'homes', return_value=[str(home)]):
            self.assertFalse(executor_tests._allowed_read('/'))
            self.assertFalse(executor_tests._allowed_read(str(home)))
            self.assertFalse(executor_tests._allowed_read(str(home.parent)))
            self.assertFalse(executor_tests._allowed_read(str(home / '.codex' / 'x')))
            # A binary under ~/.local/bin: only the file itself, never ~/.local.
            tool = home / '.local' / 'bin' / 'tool'
            tool.parent.mkdir(parents=True)
            tool.write_text('#!/bin/sh\n')
            tool.chmod(0o755)
            with mock.patch.object(executor_tests, '_xcrun_cache', return_value=None):
                reads, files, refused = executor_tests._toolchain(
                    [dict(id='t', argv=[str(tool)], timeout_s=None)], dict(PATH=os.defpath), None, time.monotonic() + 30)
            self.assertEqual((reads, refused), ([], {}))
            self.assertEqual(files, [str(tool.resolve())])
            # Python under a home: pyvenv.cfg and specific library directories only.
            project = home / 'code' / 'proj'
            venv = project / '.venv'
            (venv / 'bin').mkdir(parents=True)
            (venv / 'pyvenv.cfg').write_text('home = /usr/bin\n')
            site = venv / 'lib' / 'python3.12' / 'site-packages'
            site.mkdir(parents=True)
            python = venv / 'bin' / 'python3'
            python.symlink_to(sys.executable)
            (home / '.local' / 'lib').mkdir()

            def toolchain(entries, checkouts=None):
                with mock.patch.object(executor_tests, '_python_paths',
                                       return_value=[str(venv)] * 4 + [str(e) for e in entries]):
                    return executor_tests._toolchain([dict(id='py', argv=[str(python), '-m', 'pytest'], timeout_s=None)],
                                                     dict(PATH=os.defpath), None, time.monotonic() + 30,
                                                     checkouts=checkouts)
            reads, files, refused = toolchain([site])
            self.assertEqual(refused, {})
            self.assertIn(str(site.resolve()), reads)
            self.assertIn(str(venv / 'pyvenv.cfg'), files)
            self.assertNotIn(str(venv), reads)
            self.assertFalse(any(r in (str(home), str(home / '.local'), str(project)) for r in reads))
            for entry, reason in ((home / '.local', 'bare home subdirectory'),
                                  (home / '.codex', 'credential or home location')):
                if not entry.exists():
                    entry.mkdir()
                with self.subTest(entry=entry):
                    _, _, refused = toolchain([site, entry])
                    self.assertIn(reason, refused['py'])
            (project / 'src').mkdir()
            (project / 'src' / '.env').write_text('X=1')
            _, _, refused = toolchain([project / 'src'])
            self.assertIn('project root with .env', refused['py'])
            (project / '.git').mkdir()
            # Reach the reported-path check with a binary outside the checkout.
            python = home / '.local' / 'bin' / 'python3'
            python.symlink_to(sys.executable)
            _, _, refused = toolchain([site], checkouts=[str(project)])
            self.assertIn('interpreter path inside a checkout', refused['py'])

    def test_node_modules_target_is_the_only_extra_read(self):
        (self.main / 'node_modules' / 'pkg').mkdir(parents=True)
        with mock.patch.object(isolation, 'homes', return_value=['/nonexistent-home']), \
                mock.patch.object(executor_tests, '_xcrun_cache', return_value=None):
            reads, files, refused = executor_tests._toolchain([], dict(PATH=os.defpath), None,
                                                             time.monotonic() + 30, self.main)
        self.assertEqual((reads, files, refused), ([str((self.main / 'node_modules').resolve())], [], {}))

    def test_devices_and_shared_memory_are_denied(self):
        _needs_sandbox(self)
        if isolation.backend() != 'seatbelt':
            self.skipTest('bwrap: private /dev and IPC namespace')
        script = ('import os\n'
                  'for n in range(16):\n'
                  '    path = "/dev/ttys%03d" % n\n'
                  '    if os.path.exists(path) or True:\n'
                  '        try:\n'
                  '            os.close(os.open(path, os.O_RDONLY | os.O_NONBLOCK)); print("PTY_OPEN", path)\n'
                  '        except OSError as error:\n'
                  '            print("PTY_DENIED", path, error.errno)\n'
                  'for path in ("/dev/null", "/dev/urandom"):\n'
                  '    open(path, "rb").read(1); print("DEVICE_OK", path)\n'
                  'try:\n'
                  '    from multiprocessing import shared_memory\n'
                  '    shared_memory.SharedMemory(create=True, size=16); print("SHM_OK")\n'
                  'except OSError as error:\n'
                  '    print("SHM_DENIED", error.errno)\n')
        text = self.sandboxed(script, _python_reads(self))
        self.assertNotIn('PTY_OPEN', text)
        existing = [p for p in ('/dev/ttys%03d' % n for n in range(16)) if os.path.exists(p)]
        if not existing:
            self.skipTest('no pseudo-terminal on this host')
        for path in existing:
            self.assertIn('PTY_DENIED {} 1'.format(path), text)
        self.assertIn('DEVICE_OK /dev/urandom', text)
        self.assertIn('SHM_DENIED 1', text)


class CopyTests(ExecutorTestsFixture):
    def copy(self, names):
        target = self.directory / ('copy-' + os.urandom(3).hex()) / 'checkout'
        target.parent.mkdir()
        listing = b''.join(os.fsencode(n) + b'\0' for n in names)
        with mock.patch.object(executor_tests.gate_lite, '_git_bytes', return_value=(0, listing)):
            return executor_tests._copy(self.work.resolve(), self.main.resolve(), target, time.monotonic() + 60)

    def test_links_fifos_hardlinks_and_traversal(self):
        outside = self.directory / 'outside'
        (outside / 'sub').mkdir(parents=True)
        (outside / 'secret.txt').write_text('OUTSIDE')
        (outside / 'sub' / 'file.txt').write_text('OUTSIDE-SUB')
        (self.work / 'inner').symlink_to('tracked.txt')
        (self.work / 'abs').symlink_to(str(outside / 'secret.txt'))
        (self.work / 'up').symlink_to('../outside/secret.txt')
        (self.work / 'sub').symlink_to(str(outside / 'sub'), target_is_directory=True)
        os.mkfifo(self.work / 'fifo')
        os.link(outside / 'secret.txt', self.work / 'hard.txt')
        copy, notes = self.copy(['tracked.txt', 'inner', 'abs', 'up', 'sub/file.txt', 'fifo', 'hard.txt',
                                 '../outside/secret.txt', '.git/config', 'a/../../x', str(outside / 'secret.txt')])
        entries = sorted(p.relative_to(copy).as_posix() for p in copy.rglob('*'))
        self.assertEqual(entries, ['inner', 'tracked.txt'])
        self.assertEqual(os.readlink(copy / 'inner'), 'tracked.txt')
        self.assertEqual(notes, ['skipped 3 link(s) leaving the checkout', 'skipped 1 hard-linked file(s)',
                                 'skipped 1 special file(s)'])

    def test_a_link_in_a_destination_parent_is_refused(self):
        target = self.directory / 'copy-y' / 'checkout'
        (target / 'a').mkdir(parents=True)
        (target / 'b').symlink_to(self.directory)
        executor_tests._make_parent(target, 'a/x/file')
        self.assertTrue((target / 'a' / 'x').is_dir())
        with self.assertRaises(ValueError):
            executor_tests._make_parent(target, 'b/file')

    def test_large_files_stream_and_growth_is_refused(self):
        big = self.work / 'big.bin'
        big.write_bytes(os.urandom(3 * 1024 * 1024 + 7))
        copy, _ = self.copy(['big.bin'])
        self.assertEqual((copy / 'big.bin').read_bytes(), big.read_bytes())
        info = big.stat()
        with open(big, 'ab') as handle:
            handle.write(b'grown')
        with self.assertRaises(ValueError):
            executor_tests._copy_file(big, self.directory / 'grown.bin', info, 10 ** 9)

    def test_node_modules_link_points_at_main(self):
        (self.main / 'node_modules' / 'pkg').mkdir(parents=True)
        copy, _ = self.copy(['tracked.txt'])
        self.assertTrue((copy / 'node_modules').is_symlink())
        self.assertEqual(Path(os.readlink(copy / 'node_modules')), self.main / 'node_modules')


class ProtocolRobustnessTests(ExecutorTestsFixture):
    def test_hostile_ids_and_constants(self):
        prepared = self.prepare()
        incoming = io.BytesIO(b'{"jsonrpc": "2.0", "id": "\\ud800", "method": "ping"}\n'
                              b'{"jsonrpc": "2.0", "id": 1e999, "method": "ping"}\n'
                              b'{"jsonrpc": "2.0", "id": true, "method": "ping"}\n'
                              b'{"jsonrpc": "2.0", "id": NaN, "method": "ping"}\n'
                              b'{"jsonrpc": "2.0", "id": 2, "method": "ping"}\n')
        outgoing = io.BytesIO()
        executor_tests._Server(str(prepared.config_path), prepared.digest, incoming, outgoing).loop()
        replies = [json.loads(line) for line in outgoing.getvalue().splitlines()]
        self.assertEqual([r.get('error', {}).get('code') for r in replies], [-32600, -32600, -32600, -32700, None])
        self.assertEqual(replies[-1], dict(jsonrpc='2.0', id=2, result={}))
        self.assertTrue(all(line.isascii() for line in outgoing.getvalue().splitlines()))


SWAP = ('import os, shutil, sys\n'
        'c = os.getcwd()\n'
        'shutil.rmtree(c, ignore_errors=True)\n'
        'try:\n    os.rmdir(c); print("RMDIR_OK")\nexcept OSError as error:\n    print("RMDIR_DENIED", error.errno)\n'
        'try:\n    os.symlink(sys.argv[1], c); print("SWAP_OK")\nexcept OSError as error:\n    print("SWAP_DENIED", error.errno)\n')
WRITE_HERE = 'import os; print("CWD", os.getcwd()); open("written-by-b.txt", "w").write("x")'


class RootSwapTests(ExecutorTestsFixture):
    """Security re-review P1: an earlier command cannot move the next command's cwd and write grant."""

    def setUp(self):
        super().setUp()
        self.target = self.directory / 'swap-target'
        self.target.mkdir()
        (self.target / 'canary.txt').write_text('SWAP-TARGET-CANARY')

    def assert_target_untouched(self):
        self.assertEqual(sorted(p.name for p in self.target.iterdir()), ['canary.txt'])
        self.assertEqual((self.target / 'canary.txt').read_text(), 'SWAP-TARGET-CANARY')

    def test_isolation_refuses_a_link_or_a_replaced_directory(self):
        real = self.directory / 'real-cwd'
        real.mkdir()
        link = self.directory / 'link-cwd'
        link.symlink_to(real, target_is_directory=True)
        with mock.patch.object(isolation.proc, 'run') as run:
            with self.assertRaises(isolation.CwdChanged):
                isolation.run(['x'], cwd=str(link), env={})
            identity = isolation.identity(real)
            real.rename(self.directory / 'original-cwd')
            real.mkdir()
            with self.assertRaises(isolation.CwdChanged):
                isolation.run(['x'], cwd=str(real), env={}, cwd_identity=identity)
            with self.assertRaises(isolation.CwdChanged):
                isolation.run(['x'], cwd=str(self.directory / 'missing'), env={})
        run.assert_not_called()

    def test_both_profiles_pin_their_roots(self):
        for text in (isolation.profile('/tmp/c', '/tmp/s'),
                     isolation.restricted_profile('/tmp/c', '/tmp/s', [])):
            self.assertIn('(deny file-write-unlink file-write-create file-write-flags file-write-owner'
                          ' (literal "' + os.path.realpath('/tmp/c') + '")'
                          ' (literal "' + os.path.realpath('/tmp/s') + '"))', text)
            self.assertIn('(deny file-mount file-unmount)', text)

    def test_gate_project_commands_cannot_swap_the_checkout(self):
        _needs_sandbox(self)
        checkout = self.directory / 'gate-root' / 'checkout'
        checkout.mkdir(parents=True)
        recorded = isolation.identity(checkout)
        logs = self.directory / 'gate-logs'
        logs.mkdir()
        commands = [gate_lite.Command('a-test', [sys.executable, '-c', SWAP, str(self.target)]),
                    gate_lite.Command('b-test', [sys.executable, '-c', WRITE_HERE])]
        gate_lite._project(commands, checkout, logs, 60, time.monotonic() + 120)
        observations = (logs / 'a-test.log').read_text().splitlines()
        swap_denied = errno.EPERM if sys.platform == 'darwin' else errno.EEXIST
        rmdir_denied = errno.EPERM if sys.platform == 'darwin' else errno.EROFS
        self.assertIn('SWAP_DENIED {}'.format(swap_denied), observations)
        self.assertIn('RMDIR_DENIED {}'.format(rmdir_denied), observations)
        self.assertFalse(checkout.is_symlink())
        self.assertEqual(isolation.identity(checkout), recorded)
        self.assertIn('CWD ' + str(checkout), (logs / 'b-test.log').read_text())
        self.assert_target_untouched()

    def test_tool_commands_cannot_swap_the_copy(self):
        _needs_sandbox(self)
        prepared = self.prepare()
        config = self.config(prepared)
        # Exit status carries the observation: the tool returns nothing else.
        swap_denied = errno.EPERM if sys.platform == 'darwin' else errno.EEXIST
        denied = ('import os, shutil, sys\n'
                  'c = os.getcwd()\n'
                  'shutil.rmtree(c, ignore_errors=True)\n'
                  'try:\n    os.symlink(sys.argv[1], c)\nexcept OSError as error:\n'
                  '    sys.exit(0 if error.errno == {} else 3)\n'
                  'sys.exit(4)\n').format(swap_denied)
        here = 'import os, sys; open("written-by-b.txt", "w").write("x"); sys.exit(0 if os.getcwd().endswith("/checkout") else 5)'
        config['commands'] = [dict(id='a-test', argv=['python3', '-c', denied, str(self.target)], timeout_s=None),
                              dict(id='b-test', argv=['python3', '-c', here], timeout_s=None)]
        text, _, results = executor_tests.run_tests(config, prepared.directory, 1)
        self.assertEqual(results, {'a-test': 'passed', 'b-test': 'passed'}, text)
        self.assert_target_untouched()
