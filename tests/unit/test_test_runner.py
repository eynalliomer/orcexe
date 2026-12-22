"""Exercise runner isolation, discovery, failures, deadlines and scheduling."""

import ast
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest import mock

from tests.tools import run_tests as runner


TEMPORARY = {'TemporaryDirectory', 'mkdtemp', 'mkstemp', 'NamedTemporaryFile',
             'TemporaryFile', 'SpooledTemporaryFile'}


def repository_temporaries(source):
    """tempfile calls whose arguments name ROOT (this repository) at all."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        name = getattr(node.func, 'attr', getattr(node.func, 'id', None))
        values = node.args + [keyword.value for keyword in node.keywords]
        if name in TEMPORARY and any(isinstance(inner, ast.Name) and inner.id == 'ROOT'
                                     for value in values for inner in ast.walk(value)):
            found.append(node.lineno)
    return found


def source_files(tests):
    """The repository's own test sources under `tests`, in sorted order.

    Dot-directories (the runner's live `.runner-*` temp, caches) and fixtures
    are pruned: other modules create and delete files there while this runs.
    """
    found = []
    for directory, names, files in os.walk(str(tests)):
        names[:] = sorted(name for name in names
                          if not name.startswith('.') and name not in ('fixtures', '__pycache__'))
        found.extend(Path(directory) / name for name in files if name.endswith('.py'))
    return sorted(found)


def scan(tests):
    exempt = {tests / 'tools' / 'run_tests.py'}
    return ['{}:{}'.format(path.relative_to(tests).as_posix(), line)
            for path in source_files(tests) if path not in exempt
            for line in repository_temporaries(path.read_text(encoding='utf-8'))]


class RunnerTests(unittest.TestCase):
    def setUp(self):
        environment = mock.patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop('CI', None)
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)

    def module(self, name, source):
        (self.directory / (name + '.py')).write_text(source, encoding='utf-8')
        return name

    def run_module(self, name, timeout=10):
        return runner.run_module(name, str(self.directory), timeout, str(self.directory))

    def test_workers_isolate_homes_and_preserve_flags(self):
        source = '''import os, tempfile, unittest
class Tests(unittest.TestCase):
    def test_home(self):
        from pathlib import Path
        home = Path(os.environ['HOME'])
        self.assertFalse((home / 'previous-worker').exists())
        (home / 'previous-worker').touch()
        self.assertEqual(Path(os.environ['CODEX_HOME']).parent, home)
        self.assertEqual(Path(os.environ['XDG_CACHE_HOME']).parent, home)
        self.assertEqual(tempfile.gettempdir(), os.environ['TMPDIR'])
        self.assertEqual(os.environ['ORCEXE_TEST_TIME_SCALE'], '2.5')
        self.assertEqual(os.environ['ORCEXE_SLOW_TESTS'], '1')
'''
        name = self.module('isolation', source)
        with mock.patch.dict(os.environ, ORCEXE_TEST_TIME_SCALE='2.5', ORCEXE_SLOW_TESTS='1'):
            for _ in range(2):
                record = self.run_module(name)
                self.assertTrue(record['successful'], record)
                self.assertEqual(record['tests'], 1)

    def test_slow_flag_reaches_discovery_and_worker(self):
        self.module('test_slow_flag', 'import os, unittest\nclass Tests(unittest.TestCase):\n'
                    '    def test_flag(self): self.assertEqual(os.environ["ORCEXE_SLOW_TESTS"], "1")\n')
        cache = self.directory / 'durations.json'
        args = ['--slow', '-j', '1', '-s', str(self.directory), '-t', str(self.directory)]
        with mock.patch.dict(os.environ), mock.patch.object(runner, 'CACHE', cache), \
                mock.patch.object(runner, 'run_module', wraps=runner.run_module) as run, \
                redirect_stdout(io.StringIO()) as output:
            os.environ.pop('ORCEXE_SLOW_TESTS', None)
            # The slow CI job scales budgets; this test checks the unscaled defaults.
            os.environ.pop('ORCEXE_TEST_TIME_SCALE', None)
            self.assertEqual(runner.main(args), 0)
            self.assertEqual(os.environ['ORCEXE_SLOW_TESTS'], '1')
            self.assertEqual(run.call_args.args[2], 1800)
            self.assertEqual(runner.main(args + ['--timeout', '10']), 0)
            self.assertEqual(run.call_args.args[2], 10)
        self.assertIn('Ran 1 tests in 1 modules', output.getvalue())

    def test_failure_error_and_skip_are_collected_with_tracebacks(self):
        name = self.module('outcomes', '''import unittest
class Tests(unittest.TestCase):
    def test_fail(self): self.fail('expected failure')
    def test_error(self): raise RuntimeError('expected error')
    def test_skip(self): self.skipTest('expected skip')
''')
        record = self.run_module(name)
        self.assertFalse(record['successful'])
        self.assertIsNone(record['issue'])
        self.assertEqual((record['tests'], record['failures'], record['errors'], record['skips']),
                         (3, 1, 1, 1))
        self.assertEqual(len(record['tracebacks']), 2)
        self.assertEqual(record['failed_tests'], ['outcomes.Tests.test_fail'])
        self.assertEqual(record['error_tests'], ['outcomes.Tests.test_error'])
        self.assertEqual(record['skipped'], [['outcomes.Tests.test_skip', 'expected skip']])
        self.assertEqual(json.loads(json.dumps(record))['skipped'], record['skipped'])
        self.assertIn('expected failure', record['output'])
        self.assertIn('expected error', record['output'])

    def test_skip_details_appear_only_with_nonempty_ci(self):
        name = self.module('test_skip_details', '''import unittest
class Tests(unittest.TestCase):
    def test_first(self): self.skipTest('first skip reason')
    def test_second(self): self.skipTest('second skip reason')
''')
        cache = self.directory / 'durations.json'
        args = ['-j', '1', '-s', str(self.directory), '-t', str(self.directory)]
        for ci in (None, '', '1', 'false'):
            with self.subTest(ci=ci), mock.patch.dict(os.environ), \
                    mock.patch.object(runner, 'CACHE', cache), \
                    redirect_stdout(io.StringIO()) as output:
                if ci is None:
                    os.environ.pop('CI', None)
                else:
                    os.environ['CI'] = ci
                self.assertEqual(runner.main(args), 0)
                summary = output.getvalue()
                self.assertIn('{}: tests=2 failures=0 errors=0 skips=2'.format(name), summary)
                for method, reason in (('test_first', 'first skip reason'),
                                       ('test_second', 'second skip reason')):
                    if ci:
                        lines = [line for line in summary.splitlines() if reason in line]
                        self.assertEqual(len(lines), 1)
                        self.assertIn(name, lines[0])
                        self.assertIn('{}.Tests.{}'.format(name, method), lines[0])
                        self.assertLess(summary.index(name + ': tests='), summary.index(lines[0]))
                        self.assertLess(summary.index(lines[0]), summary.index('10 slowest modules:'))
                    else:
                        self.assertNotIn(reason, summary)
                        self.assertNotIn('{}.Tests.{}'.format(name, method), summary)

    def test_failing_names_are_last_before_totals_even_after_large_output(self):
        self.module('test_summary_outcomes', '''import unittest
class Tests(unittest.TestCase):
    def test_fail(self): self.fail('expected failure')
    def test_error(self): raise RuntimeError('expected error')
    def test_noise(self): print('noise' * 4000)
''')
        cache = self.directory / 'durations.json'
        args = ['-j', '1', '-s', str(self.directory), '-t', str(self.directory),
                '-p', 'test_summary_outcomes.py']
        with mock.patch.object(runner, 'CACHE', cache), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(runner.main(args), 1)
        lines = output.getvalue().splitlines()
        self.assertEqual(lines[-3:-1], [
            'FAIL: test_summary_outcomes.Tests.test_fail',
            'ERROR: test_summary_outcomes.Tests.test_error'])
        self.assertTrue(lines[-1].startswith('Ran 3 tests in 1 modules'))
        self.assertLess(lines.index('10 slowest modules:'), len(lines) - 3)
        tail = output.getvalue().encode('utf-8')[-4096:].decode('utf-8', errors='ignore')
        self.assertIn('\n'.join(lines[-3:]), tail)

    def test_failing_name_summary_is_bounded_to_fit_log_tail(self):
        names = ['sample.Tests.test_{}_'.format(i) + '界' * 300 for i in range(30)]
        record = dict(module='sample', tests=60, failures=30, errors=30, skips=0,
                      duration=1, successful=False, issue=None, output='noise\n' * 5000,
                      tracebacks=[], failed_tests=names, error_tests=names)
        loader = mock.Mock(modules={'sample'}, errors=[])
        with mock.patch.object(runner, 'CACHE', self.directory / 'durations.json'), \
                mock.patch.object(runner, 'Discovery', return_value=loader), \
                mock.patch.object(runner, 'run_module', return_value=record), \
                redirect_stdout(io.StringIO()) as output:
            self.assertEqual(runner.main(['-j', '1']), 1)
        summary = output.getvalue().split('10 slowest modules:\n', 1)[1].splitlines()[1:]
        self.assertEqual(len(summary[:-1]), 20)
        self.assertTrue(all(line.startswith(('FAIL: ', 'ERROR: ')) and line.isprintable()
                            and len(line) <= 200 for line in summary[:-1]))
        self.assertTrue(summary[-1].startswith('Ran 60 tests'))
        self.assertLessEqual(len(('\n'.join(summary) + '\n').encode('utf-8')), 4096)

    @unittest.skipIf(os.name == 'nt', 'POSIX process groups')
    def test_stopping_the_runner_stops_running_workers(self):
        import signal, subprocess, sys, time
        marker = self.directory / 'worker.pid'
        self.module('test_hold', (
            'import os, threading, unittest\n'
            'class Hold(unittest.TestCase):\n'
            '    def test_hold(self):\n'
            '        open({!r}, "w").write(str(os.getpid()))\n'
            '        threading.Event().wait()\n').format(str(marker)))
        script = Path(runner.__file__).resolve()
        process = subprocess.Popen(
            [sys.executable, '-B', str(script), '-j', '1', '--timeout', '120',
             '-s', str(self.directory), '-t', str(self.directory), '-p', 'test_hold.py'],
            cwd=str(self.directory), stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        self.addCleanup(lambda: process.poll() is None and process.kill())
        end = time.monotonic() + 60
        while not (marker.exists() and marker.read_text()) and time.monotonic() < end:
            time.sleep(.05)
        worker = int(marker.read_text())
        process.send_signal(signal.SIGTERM)
        process.wait(timeout=30)
        end = time.monotonic() + 10
        alive = True
        while alive and time.monotonic() < end:
            try:
                os.kill(worker, 0)
                time.sleep(.05)
            except ProcessLookupError:
                alive = False
        if alive:
            os.kill(worker, signal.SIGKILL)
        self.assertFalse(alive, 'worker survived the runner being stopped')

    def test_a_tree_that_cannot_be_removed_keeps_the_module_result(self):
        # An escaped descendant still writing made rmtree fail with 'Directory not empty'
        # and the whole module was reported as one error (orcexe's suite in its own gate).
        passing = self.module('passing', 'import unittest\nclass T(unittest.TestCase):\n'
                                         '    def test_ok(self): pass\n')
        calls = []
        real = runner.shutil.rmtree

        def busy(path, *args, **kwargs):
            calls.append(path)
            if len(calls) == 1:
                raise OSError(66, 'Directory not empty')
            return real(path, *args, **kwargs)
        with mock.patch.object(runner.shutil, 'rmtree', side_effect=busy), \
                mock.patch.object(runner.time, 'sleep'):
            record = self.run_module(passing)
        self.assertTrue(record['successful'], record)
        self.assertEqual((record['tests'], record['issue']), (1, None))
        self.assertEqual(len(calls), 2)
        self.assertFalse(Path(calls[1]).exists())
        with mock.patch.object(runner.shutil, 'rmtree', side_effect=OSError(66, 'Directory not empty')), \
                mock.patch.object(runner.time, 'sleep'), redirect_stderr(io.StringIO()) as warned:
            record = self.run_module(passing)
        self.assertTrue(record['successful'], record)
        self.assertIn('warning: left temporary tree ', warned.getvalue())

    def test_a_read_only_directory_left_by_a_test_is_still_removed(self):
        tree = self.directory / 'tree'
        (tree / 'locked').mkdir(parents=True)
        (tree / 'locked' / 'file').write_text('x')
        (tree / 'locked').chmod(0o500)
        self.addCleanup(lambda: (tree / 'locked').exists() and (tree / 'locked').chmod(0o700))
        with mock.patch.object(runner.time, 'sleep'):
            self.assertTrue(runner._remove_tree(str(tree)))
        self.assertFalse(tree.exists())

    def test_permission_repair_does_not_change_a_linked_outside_directory(self):
        tree = self.directory / 'tree'
        locked = tree / 'locked'
        locked.mkdir(parents=True)
        (locked / 'file').write_text('x')
        outside = self.directory / 'outside'
        outside.mkdir(mode=0o750)
        original_mode = stat.S_IMODE(outside.stat().st_mode)
        (locked / 'out').symlink_to(outside, target_is_directory=True)
        locked.chmod(0o500)
        self.addCleanup(lambda: locked.exists() and locked.chmod(0o700))
        with mock.patch.object(runner.time, 'sleep'):
            self.assertTrue(runner._remove_tree(str(tree)))
        self.assertFalse(tree.exists())
        self.assertEqual(stat.S_IMODE(outside.stat().st_mode), original_mode)

    def test_a_linked_tree_root_is_not_walked_or_repaired(self):
        outside = self.directory / 'outside'
        locked = outside / 'locked'
        locked.mkdir(parents=True)
        (locked / 'file').write_text('x')
        locked.chmod(0o500)
        self.addCleanup(lambda: locked.chmod(0o700))
        original_mode = stat.S_IMODE(outside.stat().st_mode)
        tree = self.directory / 'tree'
        tree.symlink_to(outside, target_is_directory=True)
        with mock.patch.object(runner.time, 'sleep') as sleep, \
                mock.patch.object(runner.os, 'walk', wraps=os.walk) as walk, \
                redirect_stderr(io.StringIO()) as warned:
            self.assertFalse(runner._remove_tree(str(tree)))
        walk.assert_not_called()
        self.assertEqual(sleep.call_args_list, [mock.call(0), mock.call(.2), mock.call(1)])
        self.assertEqual(warned.getvalue(), 'warning: left temporary tree ' + str(tree) + '\n')
        self.assertTrue(tree.is_symlink())
        self.assertEqual(stat.S_IMODE(outside.stat().st_mode), original_mode)
        self.assertEqual(stat.S_IMODE(locked.stat().st_mode), 0o500)
        self.assertEqual((locked / 'file').read_text(), 'x')

    def test_permission_repair_uses_only_supported_nofollow_operations(self):
        tree = self.directory / 'tree'
        locked = tree / 'locked'
        locked.mkdir(parents=True)
        outside = self.directory / 'outside'
        outside.mkdir()
        (tree / 'out').symlink_to(outside, target_is_directory=True)
        for supports_chmod in (True, False):
            with self.subTest(supports_chmod=supports_chmod):
                locked.chmod(0o500)
                self.addCleanup(lambda: locked.exists() and locked.chmod(0o700))
                with mock.patch.object(runner.shutil, 'rmtree', side_effect=[OSError(), None]), \
                        mock.patch.object(runner.time, 'sleep'), \
                        mock.patch.object(runner.os, 'chmod', wraps=os.chmod) as chmod, \
                        mock.patch.object(runner.os, 'open', wraps=os.open) as open_directory, \
                        mock.patch.object(runner.os, 'fchmod', wraps=os.fchmod) as fchmod, \
                        mock.patch.object(runner.os, 'close', wraps=os.close) as close, \
                        mock.patch.object(runner.os, 'supports_follow_symlinks',
                                          {chmod} if supports_chmod else set()):
                    self.assertTrue(runner._remove_tree(str(tree)))
                if supports_chmod:
                    chmod.assert_called_once_with(str(locked), 0o700, follow_symlinks=False)
                    open_directory.assert_not_called()
                    fchmod.assert_not_called()
                    close.assert_not_called()
                else:
                    chmod.assert_not_called()
                    open_directory.assert_called_once_with(
                        str(locked), os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) | os.O_NOFOLLOW)
                    descriptor = fchmod.call_args.args[0]
                    fchmod.assert_called_once_with(descriptor, 0o700)
                    close.assert_called_once_with(descriptor)
                self.assertEqual(stat.S_IMODE(locked.stat().st_mode), 0o700)

    def test_crash_and_timeout_fail_without_results(self):
        crash = self.module('crash', 'import os; os._exit(7)\n')
        record = self.run_module(crash)
        self.assertFalse(record['successful'])
        self.assertIn('crashed (exit 7)', record['issue'])
        self.assertEqual(record['skipped'], [])
        hang = self.module('hang', 'import threading; threading.Event().wait()\n')
        record = self.run_module(hang, timeout=.2)
        self.assertFalse(record['successful'])
        self.assertIn('timed out', record['issue'])
        self.assertEqual(record['skipped'], [])

    def test_ci_summary_tolerates_missing_and_empty_skip_lists_and_worker_exception(self):
        cache = self.directory / 'durations.json'
        loader = mock.Mock(modules={'crashed', 'timed_out', 'exception'}, errors=[])
        def run(name, *args):
            if name == 'exception':
                raise RuntimeError('worker exception')
            record = dict(module=name, tests=0, failures=0, errors=0, skips=0,
                          duration=0, successful=False, issue=name, output='', tracebacks=[])
            if name == 'timed_out':
                record['skipped'] = []
            return record
        with mock.patch.dict(os.environ, CI='1'), \
                mock.patch.object(runner, 'CACHE', cache), \
                mock.patch.object(runner, 'Discovery', return_value=loader), \
                mock.patch.object(runner, 'run_module', side_effect=run), \
                redirect_stdout(io.StringIO()) as output:
            self.assertEqual(runner.main(['-j', '1']), 1)
        summary = output.getvalue()
        for name in loader.modules:
            self.assertIn(name + ': tests=0', summary)
        self.assertIn('worker exception', summary)
        self.assertIn('failed modules=3', summary)
        self.assertEqual(summary.splitlines()[-4:-1], [
            'ERROR: crashed', 'ERROR: exception', 'ERROR: timed_out'])

    def test_discovery_pattern_and_import_error_exit_status(self):
        self.module('test_good', 'import unittest\nclass Tests(unittest.TestCase):\n'
                    '    def test_ok(self): pass\n')
        self.module('test_bad', 'raise RuntimeError("broken import")\n')
        cache = self.directory / 'durations.json'
        args = ['-j', '1', '-s', str(self.directory), '-t', str(self.directory)]
        with mock.patch.object(runner, 'CACHE', cache), redirect_stdout(io.StringIO()):
            self.assertEqual(runner.main(args + ['-p', 'test_good.py']), 0)
            with mock.patch('sys.stderr', new_callable=io.StringIO) as stderr:
                self.assertEqual(runner.main(args), 1)
                self.assertIn('broken import', stderr.getvalue())
        self.assertEqual(set(json.loads(cache.read_text())), {'test_good'})

    def test_cache_schedules_longest_first_and_summary_sorts_names(self):
        cache = self.directory / 'durations.json'
        cache.write_text(json.dumps({'alpha': 1, 'beta': 9, 'gamma': 4}))
        calls = []
        def run(name, *args):
            calls.append(name)
            return dict(module=name, tests=1, failures=0, errors=0, skips=0,
                        duration=1, successful=True, issue=None, output='', tracebacks=[])
        with mock.patch.object(runner, 'CACHE', cache), \
                mock.patch.object(runner.Discovery, 'discover'), \
                mock.patch.object(runner, 'run_module', side_effect=run), \
                redirect_stdout(io.StringIO()) as output:
            original = runner.Discovery.__init__
            def initialize(loader):
                original(loader)
                loader.modules = {'gamma', 'alpha', 'beta'}
            with mock.patch.object(runner.Discovery, '__init__', initialize):
                self.assertEqual(runner.main(['-j', '1']), 0)
        self.assertEqual(calls, ['beta', 'gamma', 'alpha'])
        summary = output.getvalue()
        self.assertLess(summary.index('alpha: tests='), summary.index('beta: tests='))
        self.assertLess(summary.index('beta: tests='), summary.index('gamma: tests='))


class RepositoryTemporaryTests(unittest.TestCase):
    """Tests use the default temp location (the runner's per-module TMPDIR).

    A temp tree under the repository root survives as an untracked directory
    whenever its cleanup does not run (T49). Only the runner itself places its
    own directory there, and removes it.
    """

    def test_no_test_creates_temporary_paths_under_the_repository(self):
        self.assertEqual(scan(Path(runner.ROOT) / 'tests'), [])

    def test_scan_skips_runner_temp_and_fixtures_but_not_test_files(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        tests = Path(temporary.name) / 'tests'
        bad = 'import tempfile\ntempfile.TemporaryDirectory(dir=str(ROOT))\n'
        for name in ('.runner-abc/module-x/tmp/copy/test_copy.py', 'fixtures/fake.py',
                     'unit/__pycache__/cached.py', 'tools/run_tests.py', 'unit/test_bad.py',
                     'test_top.py'):
            (tests / name).parent.mkdir(parents=True, exist_ok=True)
            (tests / name).write_text(bad, encoding='utf-8')
        (tests / 'unit/test_clean.py').write_text('import tempfile\n', encoding='utf-8')
        self.assertEqual(scan(tests), ['test_top.py:2', 'unit/test_bad.py:2'])
        self.assertNotIn(tests / '.runner-abc/module-x/tmp/copy/test_copy.py', source_files(tests))

    def test_detector_on_source_snippets(self):
        for source in ("tempfile.TemporaryDirectory(dir=str(ROOT))",
                       "tempfile.TemporaryDirectory(prefix='x-', dir=str(ROOT / 'tests'))",
                       "tempfile.mkdtemp('', 'x', ROOT)", "NamedTemporaryFile(dir=ROOT)"):
            with self.subTest(source=source):
                self.assertEqual(repository_temporaries(source), [1])
        for source in ("tempfile.TemporaryDirectory(prefix='x-')",
                       "tempfile.TemporaryDirectory(dir=self.directory)",
                       "shutil.copytree(str(ROOT / 'a'), str(target))"):
            with self.subTest(source=source):
                self.assertEqual(repository_temporaries(source), [])


if __name__ == '__main__':
    unittest.main()
