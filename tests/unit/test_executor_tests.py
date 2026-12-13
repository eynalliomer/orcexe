"""Decision 038: the Claude executor's single zero-argument test tool (executor_tests)."""

import hashlib
import io
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import threading
import time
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


class OutputTests(ExecutorTestsFixture):
    def run_with(self, lines, truncated=0, commands=None):
        prepared = self.prepare()
        config = self.config(prepared)
        if commands is not None:
            config['commands'] = commands
        seen = []

        def fake_run(argv, *, cwd, env, on_line=None, on_stderr_line=None, **kwargs):
            if on_line is None or argv[1:] == ['-c', 'pass']:
                return _result()   # sandbox and interpreter preflights
            seen.append((argv, cwd, env, kwargs))
            for line in lines:
                on_line(line)
            return _result(truncated=truncated)

        with mock.patch.object(isolation, 'backend', return_value='seatbelt'), \
                mock.patch.object(executor_tests, '_toolchain', return_value=(['/toolchain'], {})), \
                mock.patch.dict(os.environ, GITHUB_TOKEN='fake-value-1', OPENAI_API_KEY='fake-value-2'), \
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
        # The injected KEY/TOKEN variables existed in this process and were filtered.
        self.assertNotIn('GITHUB_TOKEN', env)
        self.assertNotIn('OPENAI_API_KEY', env)
        self.assertFalse(any('fake-value' in value for value in env.values()))
        self.assertEqual(kwargs['reads'], ['/toolchain'])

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
            if kwargs.get('on_line') is not None and not copied:
                copied.extend(sorted(p.relative_to(cwd).as_posix() for p in Path(cwd).rglob('*') if p.is_file()))
            return _result()

        with mock.patch.object(isolation, 'backend', return_value='seatbelt'), \
                mock.patch.object(executor_tests, '_toolchain', return_value=([], {})), \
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


def _needs_sandbox(case):
    if isolation.backend() == 'none':
        case.skipTest('no OS sandbox backend: ' + isolation.unavailable_reason())


def _python_reads(case):
    """The running interpreter's own prefixes, as _toolchain derives them."""
    paths = executor_tests._python_paths(sys.executable, isolation.child_env()[0], time.monotonic() + 30)
    case.assertIsNotNone(paths)
    return [str(executor_tests._prefix(sys.executable))] + [p for p in paths if executor_tests._allowed_read(p)]


class RestrictedSandboxTests(ExecutorTestsFixture):
    """Security review P1: the tool's commands cannot read home or credentials, or reach other processes."""

    def sandboxed(self, script, reads, *args):
        copy = self.directory / 'copy-t' / 'checkout'
        copy.mkdir(parents=True, exist_ok=True)
        lines = []
        result = isolation.run([sys.executable, '-c', script, *args], cwd=str(copy), env=isolation.child_env()[0],
                               reads=reads, timeout_s=60, stall_s=None, on_line=lines.append,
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
            # Home is not a read prefix: its canary and the real home's listing are denied.
            text = self.sandboxed(self.READ, reads, str(fake_home / 'canary.txt'), real_home)
            self.assertIn('READ_BLOCKED ' + str(fake_home / 'canary.txt'), text)
            self.assertIn('READ_BLOCKED ' + real_home, text)
            self.assertNotIn('READ_OK', text)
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

    def test_toolchain_never_reads_home_or_above(self):
        with mock.patch.object(isolation, 'homes', return_value=[str(self.home)]):
            self.assertFalse(executor_tests._allowed_read('/'))
            self.assertFalse(executor_tests._allowed_read(str(self.home)))
            self.assertFalse(executor_tests._allowed_read(str(self.home.parent)))
            self.assertFalse(executor_tests._allowed_read(str(self.home / '.codex' / 'x')))
            self.assertTrue(executor_tests._allowed_read(str(self.home / '.pyenv' / 'versions' / '3.12')))
            tool = self.home / 'bin' / 'tool'
            tool.parent.mkdir()
            tool.write_text('#!/bin/sh\n')
            tool.chmod(0o755)
            reads, refused = executor_tests._toolchain(
                [dict(id='t', argv=[str(tool)], timeout_s=None)], dict(PATH=os.defpath), None, time.monotonic() + 30)
        self.assertEqual(reads, [])
        self.assertIn('home directory', refused['t'])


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


ESCAPE_TEST = '''import os, sys, time, unittest


class Escape(unittest.TestCase):
    def test_escape(self):
        if os.fork() == 0:
            os.setsid()
            if os.fork() == 0:
                os.execv(sys.executable, [sys.executable, "-c", "import time; time.sleep(90)", {marker!r}])
            os._exit(0)
        signal_ignored = __import__("signal").signal(__import__("signal").SIGTERM, __import__("signal").SIG_IGN)
        time.sleep(90)
'''


class ProcessCleanupTests(ExecutorTestsFixture):
    """Security review P2: nothing the commands start outlives the call (macOS reaper)."""

    def setUp(self):
        super().setUp()
        _needs_sandbox(self)
        if isolation.backend() != 'seatbelt':
            self.skipTest('Linux: the PID namespace ends with bwrap')
        self.marker = 'orcexe-escape-' + os.urandom(6).hex()
        (self.work / 'tests/test_a.py').write_text(ESCAPE_TEST.format(marker=self.marker))
        self.addCleanup(lambda: subprocess.run(['pkill', '-9', '-f', self.marker]))

    def alive(self):
        return subprocess.run(['pgrep', '-f', self.marker], capture_output=True, text=True).stdout.split()

    def wait_for(self, predicate, seconds=20):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if predicate():
                return True
            time.sleep(0.2)
        return False

    def test_cancellation_kills_the_whole_tree(self):
        prepared = self.prepare()
        cancel = threading.Event()
        box = {}
        worker = threading.Thread(target=lambda: box.update(
            out=executor_tests.run_tests(self.config(prepared), prepared.directory, 1, cancel)))
        worker.start()
        self.assertTrue(self.wait_for(lambda: bool(self.alive())), 'escaped process never started')
        cancel.set()
        worker.join(30)
        self.assertFalse(worker.is_alive())
        self.assertTrue(self.wait_for(lambda: not self.alive(), 5), self.alive())
        self.assertIn('stopped', box['out'][0])

    def server(self, prepared):
        args = json.loads(prepared.mcp_config)['mcpServers']['orcexe']
        process = subprocess.Popen([args['command']] + args['args'], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, env=dict(isolation.child_env()[0]))
        self.addCleanup(lambda: (process.poll() is None and process.kill(), process.wait()))
        process.stdin.write(json.dumps(call(1)).encode() + b'\n')
        process.stdin.flush()
        self.assertTrue(self.wait_for(lambda: bool(self.alive())), 'escaped process never started')
        return process

    def test_sigterm_of_the_server_kills_the_tree(self):
        prepared = self.prepare()
        process = self.server(prepared)
        process.send_signal(signal.SIGTERM)
        process.wait(30)
        self.assertTrue(self.wait_for(lambda: not self.alive(), 10), self.alive())

    def test_sigkill_of_the_server_leaves_the_watchdog_to_kill_the_tree(self):
        prepared = self.prepare()
        process = self.server(prepared)
        process.kill()
        process.wait(30)
        self.assertTrue(self.wait_for(lambda: not self.alive(), 15), self.alive())
        # The watchdog also removes the copy nobody else will clean up.
        self.assertTrue(self.wait_for(lambda: not list(prepared.directory.glob('copy-*')), 10))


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
