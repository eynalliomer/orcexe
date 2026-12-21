"""orcexe intake --verify (0.6c): the gate's checks once at HEAD, read-restricted, macOS only."""

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from unittest import TestCase, mock

from tests.unit.test_gitutil import GitFixture
from orcexe import cli, executor_tests, exitcodes, intake, isolation, verify


PROBE = '''import os, socket, sys
mode = sys.argv[1]
print("PROBE-PRINTED-" + mode)
if mode == "ok":
    sys.exit(0)
if mode == "bad":
    sys.exit(3)
if mode == "untracked_absent":
    sys.exit(0 if not os.path.exists("untracked.txt") else 1)
blocked = False
try:
    if mode == "read":
        open(sys.argv[2], "rb").read()
    elif mode == "write":
        open(sys.argv[2], "w").write("x")
    elif mode == "connect":
        socket.create_connection(("127.0.0.1", int(sys.argv[2])), timeout=3).close()
except OSError:
    blocked = True
sys.exit(0 if blocked else 1)
'''


def _needs_macos_sandbox(case):
    if sys.platform != 'darwin' or isolation.backend() != 'seatbelt':
        case.skipTest('--verify runs only under the macOS Seatbelt sandbox')


class VerifyFixture(GitFixture):
    def setUp(self):
        super().setUp()
        self.seed()
        (self.main / 'probe.py').write_text(PROBE)
        self.git_run(self.main, 'add', '.')
        self.git_run(self.main, 'commit', '--quiet', '-m', 'probe')
        self.state = self.directory / 'state'
        patcher = mock.patch.dict(os.environ, ORCEXE_STATE_DIR=str(self.state))
        patcher.start()
        self.addCleanup(patcher.stop)

    def commands(self, *items):
        """main .orcexe/commands.yaml: (id, probe args...) running the committed probe."""
        lines = ['version: 1', 'commands:']
        for ident, *args in items:
            argv = [sys.executable, 'probe.py', *args]
            lines.append('  - id: ' + ident)
            lines.append('    argv: [' + ', '.join(json.dumps(a) for a in argv) + ']')
        (self.main / '.orcexe').mkdir(exist_ok=True)
        (self.main / '.orcexe' / 'commands.yaml').write_text('\n'.join(lines) + '\n')

    def cli(self, *extra):
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.main(['intake', '--repo', str(self.main), '--verify', *extra])
        return code, out.getvalue()


class VerifyRefusalTests(VerifyFixture):
    def test_unsupported_platform_inspects_and_runs_nothing(self):
        self.commands(('ok', 'ok'))
        with mock.patch.object(executor_tests, 'check', side_effect=AssertionError('ran')), \
                mock.patch.object(isolation, 'run', side_effect=AssertionError('ran')):
            main, report = verify.check_head(self.main, platform='linux')
        self.assertIsNone(main)
        self.assertEqual((report['status'], report['checks']), ('unsupported', []))
        self.assertEqual(verify.exit_code(report), exitcodes.UNSUPPORTED)

    def test_unsupported_cli_writes_no_record(self):
        self.commands(('ok', 'ok'))
        for extra in ((), ('--json',)):
            with self.subTest(extra=extra), \
                    mock.patch.object(verify, 'supported', return_value=False) as supported, \
                    mock.patch.object(intake, 'run_intake') as scan, \
                    mock.patch.object(verify, 'check_head') as check, \
                    mock.patch.object(subprocess, 'Popen') as spawn, \
                    mock.patch.object(isolation, 'run') as run:
                code, text = self.cli(*extra)
            supported.assert_called_once_with()
            scan.assert_not_called()
            check.assert_not_called()
            spawn.assert_not_called()
            run.assert_not_called()
            self.assertEqual(code, exitcodes.UNSUPPORTED)
            if extra:
                document = json.loads(text)
                self.assertEqual(list(document), ['verify'])
                self.assertEqual(document['verify']['status'], 'unsupported')
                self.assertEqual(document['verify']['checks'], [])
            else:
                self.assertIn('unsupported on this platform', text)
            self.assertFalse((self.main / '.orcexe/intake/u1.json').exists())
            self.assertFalse((self.main / '.orcexe/intake/verify.json').exists())

    def test_check_head_uses_the_shared_platform_check_before_inspection(self):
        with mock.patch.object(verify, 'supported', return_value=False) as supported, \
                mock.patch.object(intake, 'repository_root') as root:
            main, report = verify.check_head(self.main, platform='darwin')
        supported.assert_called_once_with('darwin')
        root.assert_not_called()
        self.assertIsNone(main)
        self.assertEqual(report['status'], 'unsupported')

    def test_invalid_commands_run_nothing(self):
        (self.main / '.orcexe').mkdir()
        (self.main / '.orcexe/commands.yaml').write_text('version: 1\ncommands: nope\n')
        with mock.patch.object(isolation, 'run', side_effect=AssertionError('ran')):
            main, report = verify.check_head(self.main, platform='darwin')
        self.assertEqual(report['status'], 'not_run')
        self.assertTrue(report['reason'].startswith('commands_invalid'), report)

    def test_no_sandbox_backend_runs_nothing(self):
        self.commands(('ok', 'ok'))
        with mock.patch.object(isolation, 'backend', return_value='none'), \
                mock.patch.object(isolation, 'run', side_effect=AssertionError('ran')):
            main, report = verify.check_head(self.main, platform='darwin')
        self.assertEqual(report['status'], 'not_run')
        self.assertIn('no OS sandbox backend', report['reason'])
        self.assertEqual(verify.exit_code(report), exitcodes.FAIL)

    def test_unborn_repository_is_not_run(self):
        empty = self.directory / 'empty'
        empty.mkdir()
        self.git_run(empty, 'init', '--quiet', '--template=')
        main, report = verify.check_head(empty, platform='darwin')
        self.assertEqual((report['status'], report['reason']), ('not_run', 'no_commit'))


class VerifyTextTests(TestCase):
    def test_supported_defaults_to_the_current_platform_and_accepts_an_override(self):
        with mock.patch.object(verify.sys, 'platform', 'linux'):
            self.assertFalse(verify.supported())
            self.assertTrue(verify.supported('darwin'))
        with mock.patch.object(verify.sys, 'platform', 'darwin'):
            self.assertTrue(verify.supported())
            self.assertFalse(verify.supported('win32'))

    def test_every_report_string_is_printable(self):
        report = verify._report(head='abc\x1b[2J', sandbox='seat\x00belt', status='failed',
                                notes=['copy\n\tnote\x7f'], reason='bad\r\x85reason',
                                checks=[dict(id='lint\x1b[2J', status='fa\u200biled')])
        lines = verify.text(report)
        self.assertTrue(all(line.isprintable() for line in lines), lines)
        self.assertIn('abc?[2J', lines[0])
        self.assertIn('seat?belt', lines[0])
        self.assertIn('  copy: copy??note?', lines)
        self.assertIn('  lint?[2J: fa?iled', lines)
        self.assertIn('  not run: bad??reason', lines)


class VerifySandboxTests(VerifyFixture):
    def test_every_gate_command_runs_and_only_its_status_returns(self):
        _needs_macos_sandbox(self)
        self.commands(('lint-ok', 'ok'), ('tests-bad', 'bad'))
        main, report = verify.check_head(self.main)
        self.assertEqual(main, self.main.resolve())
        self.assertEqual(report['checks'], [dict(id='lint-ok', status='passed'),
                                            dict(id='tests-bad', status='failed')])
        self.assertEqual(report['status'], 'failed')
        self.assertEqual(report['sandbox'], 'seatbelt (read-restricted)')
        self.assertNotIn('PROBE-PRINTED', json.dumps(report))
        self.assertEqual(verify.exit_code(report), exitcodes.FAIL)

    def test_head_is_verified_never_the_working_tree(self):
        _needs_macos_sandbox(self)
        self.commands(('head', 'ok'), ('clean', 'untracked_absent'))
        (self.main / 'probe.py').write_text('import sys\nsys.exit(1)\n')   # uncommitted break
        (self.main / 'untracked.txt').write_text('working tree only')
        main, report = verify.check_head(self.main)
        self.assertEqual(report['status'], 'passed', report)

    def test_sandbox_blocks_reads_of_the_repository_writes_outside_and_network(self):
        _needs_macos_sandbox(self)
        secret = self.main / 'untracked-secret.txt'
        secret.write_text('MAIN-WORKTREE-SECRET')
        outside = self.directory / 'outside-marker'
        listener = socket.socket()
        listener.bind(('127.0.0.1', 0))
        listener.listen(1)
        self.addCleanup(listener.close)
        port = str(listener.getsockname()[1])
        cases = (('read', 'read', str(secret)), ('write', 'write', str(outside)), ('connect', 'connect', port))
        self.commands(*cases)
        main, report = verify.check_head(self.main)
        self.assertEqual(report['status'], 'passed', report)
        self.assertFalse(outside.exists())
        # Control: unsandboxed, every probe reaches its target (the checks are not vacuous).
        for _, *args in cases:
            result = subprocess.run([sys.executable, 'probe.py', *args], cwd=str(self.main),
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
            self.assertEqual(result.returncode, 1, args)
        outside.unlink()

    def test_cli_writes_the_record_and_maps_the_exit_code(self):
        _needs_macos_sandbox(self)
        self.commands(('ok', 'ok'))
        code, text = self.cli()
        self.assertEqual(code, exitcodes.OK, text)
        record = json.loads((self.main / '.orcexe/intake/verify.json').read_text())
        self.assertEqual((record['schema'], record['status']), (verify.SCHEMA, 'passed'))
        self.assertEqual(record['head'], self.git_run(self.main, 'rev-parse', 'HEAD').strip())
        self.assertIn('ok: passed', text)
        self.assertNotIn('PROBE-PRINTED', text)
        self.commands(('ok', 'ok'), ('bad', 'bad'))
        code, text = self.cli('--json')
        self.assertEqual(code, exitcodes.FAIL)
        document = json.loads(text)
        self.assertEqual(document['schema'], 'orcexe.intake.u1.v1')
        self.assertEqual(document['verify']['status'], 'failed')
        self.assertNotIn('PROBE-PRINTED', text)


class RelativeProgramTests(VerifyFixture):
    def test_a_relative_program_resolves_in_the_copy_never_in_orcexes_cwd(self):
        _needs_macos_sandbox(self)
        tool = self.main / 'bin' / 'check'
        tool.parent.mkdir()
        tool.write_text('#!/bin/sh\nexit 0\n')
        tool.chmod(0o755)
        self.git_run(self.main, 'add', '.')
        self.git_run(self.main, 'commit', '--quiet', '-m', 'tool')
        (self.main / '.orcexe').mkdir(exist_ok=True)
        (self.main / '.orcexe/commands.yaml').write_text(
            'version: 1\ncommands:\n  - id: local\n    argv: [bin/check]\n'
            '  - id: absent\n    argv: [bin/absent]\n')
        elsewhere = self.directory / 'elsewhere'
        (elsewhere / 'bin').mkdir(parents=True)
        (elsewhere / 'bin' / 'absent').write_text('#!/bin/sh\nexit 0\n')
        (elsewhere / 'bin' / 'absent').chmod(0o755)
        previous = os.getcwd()
        os.chdir(str(elsewhere))   # orcexe started from another project
        try:
            with mock.patch.object(executor_tests, '_python_paths',
                                   side_effect=AssertionError('probed a program outside the sandbox')):
                main, report = verify.check_head(self.main)
        finally:
            os.chdir(previous)
        self.assertEqual(report['checks'], [dict(id='local', status='passed'),
                                            dict(id='absent', status='not run (binary_missing)')], report)


class ReviewFiveTests(VerifyFixture):
    """Independent review 5: repository files never reach a more open profile."""

    def plant_python(self):
        fake = self.main / 'python9.99'
        fake.write_text('#!/bin/sh\necho 9.99; echo /fake\n')
        fake.chmod(0o755)
        (self.main / '.python-version').write_text('9.99\n')
        (self.main / 'tests').mkdir()
        (self.main / 'tests' / 'test_x.py').write_text(
            'import unittest\n\nclass X(unittest.TestCase):\n    def test_x(self):\n        pass\n')
        self.git_run(self.main, 'add', '.')
        self.git_run(self.main, 'commit', '--quiet', '-m', 'planted interpreter')

    def started(self, path_value):
        seen = []
        original = isolation.run

        def run(argv, **kwargs):
            seen.append(argv[0])
            return original(argv, **kwargs)
        previous = os.getcwd()
        os.chdir(str(self.main))
        try:
            with mock.patch.dict(os.environ, PATH=path_value), mock.patch.object(isolation, 'run', run):
                main, report = verify.check_head(self.main, platform='darwin')
        finally:
            os.chdir(previous)
        return seen, report

    def test_relative_empty_or_repository_path_entries_never_find_a_repository_interpreter(self):
        _needs_macos_sandbox(self)
        self.plant_python()
        base = os.environ.get('PATH', os.defpath)
        for value in (base + os.pathsep, '.' + os.pathsep + base, str(self.main) + os.pathsep + base):
            seen, report = self.started(value)
            self.assertFalse([p for p in seen if os.path.realpath(p).startswith(str(self.main.resolve()))],
                             (value, seen))
            self.assertEqual(report['checks'][0]['status'],
                             'not run (interpreter_unavailable: python 9.99)', report)

    def test_search_path_keeps_absolute_entries_outside_the_repository(self):
        value = os.pathsep.join(['', '.', 'bin', str(self.main / 'bin'), '/usr/bin'])
        self.assertEqual(executor_tests._search_path(value, self.main), '/usr/bin')
        self.assertEqual(executor_tests._search_path('', self.main), os.defpath)

    def test_a_linked_node_modules_grants_no_read(self):
        sibling = self.directory / 'sibling'
        sibling.mkdir()
        (self.main / 'node_modules').symlink_to(sibling, target_is_directory=True)
        reads, files, refused = executor_tests._toolchain([], dict(PATH=os.defpath), None, 0, self.main)
        self.assertNotIn(str(sibling.resolve()), reads)
        (self.main / 'node_modules').unlink()
        (self.main / 'node_modules').mkdir()
        reads, files, refused = executor_tests._toolchain([], dict(PATH=os.defpath), None, 0, self.main)
        self.assertIn(str((self.main / 'node_modules').resolve()), reads)

    def test_a_binary_another_user_owns_is_never_probed(self):
        with mock.patch.object(os, 'getuid', return_value=os.getuid() + 4242):
            self.assertTrue(executor_tests._foreign(str(self.main / 'probe.py')))
        self.assertFalse(executor_tests._foreign(str(self.main / 'probe.py')))
        with mock.patch.object(executor_tests, '_foreign', return_value=True), \
                mock.patch.object(executor_tests, '_python_paths', side_effect=AssertionError('probed')):
            reads, files, refused = executor_tests._toolchain(
                [dict(id='py', argv=[sys.executable, '-c', 'pass'], timeout_s=None)],
                dict(PATH=os.defpath), None, 0, self.main)
        self.assertEqual(refused, {'py': 'binary owned by another user'})

    def test_a_repository_binary_is_refused(self):
        (self.main / 'probe.py').chmod(0o755)
        reads, files, refused = executor_tests._toolchain(
            [dict(id='own', argv=[str(self.main / 'probe.py')], timeout_s=None)],
            dict(PATH=os.defpath), None, 0, self.main)
        self.assertEqual(refused, {'own': 'binary inside a checkout'})

    def test_a_linked_commands_yaml_is_refused_without_naming_its_target_keys(self):
        outside = self.directory / 'outside.yaml'
        outside.write_text('private_key_name_xyz: 1\n')
        (self.main / '.orcexe').mkdir()
        (self.main / '.orcexe' / 'commands.yaml').symlink_to(outside)
        with mock.patch.object(isolation, 'run', side_effect=AssertionError('ran')):
            main, report = verify.check_head(self.main, platform='darwin')
        self.assertEqual(report['reason'], 'commands_invalid: commands.yaml is a link')
        self.assertNotIn('private_key_name_xyz', json.dumps(report))


class RunTestsUnchangedTests(VerifyFixture):
    def test_run_tests_text_is_built_from_check(self):
        config = executor_tests.empty_config(self.main)
        config.update(error='base_unavailable')
        text, failed, results = executor_tests.run_tests(config, self.directory, 1)
        self.assertTrue(failed)
        self.assertEqual(results, {})
        self.assertTrue(text.endswith('not run: base_unavailable'), text)
