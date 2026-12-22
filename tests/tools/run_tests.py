#!/usr/bin/env python3
"""Run unittest discovery in isolated module subprocesses (Python 3.9+)."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from itertools import islice
import json
import math
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest


ROOT = Path(__file__).resolve().parents[2]
CACHE = ROOT / 'tests/.durations.json'

# Worker process groups still running. Each worker gets its own session, so a
# caller that stops this runner's group (the orcexe gate on timeout) would
# otherwise leave every running worker orphaned and loading the machine.
_LIVE = set()
_LIVE_LOCK = threading.Lock()
_STOPPING = threading.Event()


def _kill_group(pid):
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def _stop_workers(signum, frame):
    _STOPPING.set()
    with _LIVE_LOCK:
        pids = list(_LIVE)
    for pid in pids:
        _kill_group(pid)
    os._exit(128 + signum)


def _install_stop_handlers():
    if os.name == 'nt' or threading.current_thread() is not threading.main_thread():
        return
    for name in ('SIGTERM', 'SIGHUP', 'SIGINT'):
        signal.signal(getattr(signal, name), _stop_workers)


class Discovery(unittest.TestLoader):
    def __init__(self):
        super().__init__()
        self.modules = set()

    def loadTestsFromModule(self, module, *args, **kwargs):
        suite = super().loadTestsFromModule(module, *args, **kwargs)
        if suite.countTestCases():
            self.modules.add(module.__name__)
        return suite


def worker(module, result_path, top):
    sys.path.insert(0, top)
    started = time.monotonic()
    suite = unittest.defaultTestLoader.loadTestsFromName(module)
    result = unittest.TextTestRunner(verbosity=1).run(suite)
    record = dict(module=module, tests=result.testsRun,
                  failures=len(result.failures), errors=len(result.errors),
                  skips=len(result.skipped),
                  skipped=[[test.id(), str(reason)] for test, reason in result.skipped],
                  duration=time.monotonic() - started,
                  successful=result.wasSuccessful(),
                  failed_tests=[test.id() for test, _ in result.failures],
                  error_tests=[test.id() for test, _ in result.errors],
                  tracebacks=[(test.id(), trace) for test, trace in
                              result.failures + result.errors])
    Path(result_path).write_text(json.dumps(record), encoding='utf-8')
    return int(not result.wasSuccessful())


def _remove_tree(path):
    """Remove a worker's temporary tree; True when it is gone.

    A descendant that left the worker's process group (its own session) can still be
    writing there after the group is killed, so removal can fail with 'Directory not
    empty'. Retry briefly, then leave the leftover (a dot-directory under tests/, ignored
    by git) rather than lose the module's results.
    """
    for delay in (0, .2, 1):
        time.sleep(delay)
        try:
            shutil.rmtree(path)
            return True
        except FileNotFoundError:
            return True
        except OSError:
            # As TemporaryDirectory does: a test may leave a read-only directory behind.
            if os.path.islink(path):
                continue
            for root, folders, _ in os.walk(path):
                for name in folders:
                    try:
                        target = os.path.join(root, name)
                        if stat.S_ISLNK(os.lstat(target).st_mode):
                            continue
                        if os.chmod in os.supports_follow_symlinks:
                            os.chmod(target, 0o700, follow_symlinks=False)
                        else:
                            descriptor = os.open(
                                target, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) | os.O_NOFOLLOW)
                            try:
                                os.fchmod(descriptor, 0o700)
                            finally:
                                os.close(descriptor)
                    except OSError:
                        pass
    print('warning: left temporary tree ' + str(path), file=sys.stderr)
    return False


def run_module(module, top, timeout, directory):
    started = time.monotonic()
    temporary = tempfile.mkdtemp(prefix='module-', dir=directory)
    try:
        return _run_module(module, top, timeout, temporary, started)
    finally:
        _remove_tree(temporary)


def _run_module(module, top, timeout, temporary, started):
    base = Path(temporary)
    home, tmp = base / 'home', base / 'tmp'
    home.mkdir()
    tmp.mkdir()
    environment = dict(os.environ, HOME=str(home), USERPROFILE=str(home),
                       TMPDIR=str(tmp), TMP=str(tmp), TEMP=str(tmp),
                       CODEX_HOME=str(home / '.codex'),
                       CLAUDE_CONFIG_DIR=str(home / '.claude'),
                       CURSOR_CONFIG_DIR=str(home / '.cursor'),
                       ORCEXE_STATE_DIR=str(home / '.cache/orcexe'),
                       XDG_CACHE_HOME=str(home / '.cache'),
                       XDG_CONFIG_HOME=str(home / '.config'),
                       PYTHONDONTWRITEBYTECODE='1')
    result_path = base / 'result.json'
    issue = None
    with (base / 'output.txt').open('w+', encoding='utf-8') as output:
        process = subprocess.Popen(
            [sys.executable, '-B', str(Path(__file__).resolve()),
             '--worker', module, '--result', str(result_path), '-t', top],
            cwd=top, env=environment, stdin=subprocess.DEVNULL,
            stdout=output, stderr=subprocess.STDOUT,
            **({'start_new_session': True} if os.name != 'nt' else {}))
        if os.name != 'nt':
            with _LIVE_LOCK:
                _LIVE.add(process.pid)
            if _STOPPING.is_set():
                _kill_group(process.pid)
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            issue = 'timed out after {:.2f}s'.format(timeout)
        finally:
            # Also clean up descendants left by a crashing worker.
            if os.name != 'nt':
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            elif process.poll() is None:
                process.kill()
            process.wait()
            with _LIVE_LOCK:
                _LIVE.discard(process.pid)
        output.seek(0)
        captured = output.read()
    try:
        record = json.loads(result_path.read_text(encoding='utf-8'))
        if process.returncode != (0 if record['successful'] else 1):
            issue = issue or 'worker crashed (exit {})'.format(process.returncode)
    except (OSError, ValueError, KeyError):
        record = dict(module=module, tests=0, failures=0, errors=0, skips=0, skipped=[],
                      successful=False, tracebacks=[])
        issue = issue or 'worker crashed (exit {})'.format(process.returncode)
    record.update(duration=time.monotonic() - started, output=captured, issue=issue)
    return record


def _failure_lines(records):
    for record in records:
        for label, names in (('FAIL', record.get('failed_tests', ())),
                             ('ERROR', record.get('error_tests', ()))):
            for name in names:
                yield label + ': ' + name
        if record['issue']:
            yield 'ERROR: ' + record['module']


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('-j', '--jobs', type=int, default=os.cpu_count() or 1)
    parser.add_argument('-s', '--start-directory', default='.')
    parser.add_argument('-p', '--pattern', default='test*.py')
    parser.add_argument('-t', '--top-level-directory', default='.')
    parser.add_argument('--timeout', type=float,
                        help='per-module seconds (default 300; slow mode 1800), multiplied by ORCEXE_TEST_TIME_SCALE')
    parser.add_argument('--slow', action='store_true',
                        help='include extended end-to-end/stress tests (ORCEXE_SLOW_TESTS=1)')
    parser.add_argument('--worker', help=argparse.SUPPRESS)
    parser.add_argument('--result', help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.slow:
        os.environ['ORCEXE_SLOW_TESTS'] = '1'
    if args.timeout is None:
        args.timeout = 1800 if os.environ.get('ORCEXE_SLOW_TESTS') == '1' else 300
    top = str(Path(args.top_level_directory).resolve())
    if args.worker:
        return worker(args.worker, args.result, top)
    _install_stop_handlers()
    try:
        scale = float(os.environ.get('ORCEXE_TEST_TIME_SCALE', '1'))
    except ValueError:
        parser.error('ORCEXE_TEST_TIME_SCALE must be finite and > 0')
    if args.jobs <= 0 or not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error('--jobs and --timeout must be > 0 (timeout finite)')
    if not math.isfinite(scale) or scale <= 0:
        parser.error('ORCEXE_TEST_TIME_SCALE must be finite and > 0')
    # Discovery imports tests too: prevent bytecode writes in the parent.
    sys.dont_write_bytecode = True
    started = time.monotonic()
    loader = Discovery()
    loader.discover(str(Path(args.start_directory).resolve()),
                    pattern=args.pattern, top_level_dir=top)
    if loader.errors:
        print('\n'.join(loader.errors), file=sys.stderr)
        return 1
    try:
        previous = json.loads(CACHE.read_text(encoding='utf-8'))
        previous = {name: value for name, value in previous.items()
                    if isinstance(value, (int, float)) and math.isfinite(value) and value >= 0}
    except (OSError, ValueError, AttributeError):
        previous = {}
    modules = sorted(loader.modules, key=lambda name: (-previous.get(name, 0), name))
    directory = tempfile.mkdtemp(prefix='.runner-', dir=str(ROOT / 'tests'))
    try:
        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            futures = [pool.submit(run_module, name, top, args.timeout * scale, directory)
                       for name in modules]
            records = []
            for name, future in zip(modules, futures):
                try:
                    records.append(future.result())
                except Exception as error:
                    records.append(dict(module=name, tests=0, failures=0, errors=1,
                                        skips=0, skipped=[], duration=0, successful=False,
                                        issue=repr(error), tracebacks=[], output=''))
    finally:
        _remove_tree(directory)
    records.sort(key=lambda item: item['module'])
    print('Module results (name order):')
    for record in records:
        print('{module}: tests={tests} failures={failures} errors={errors} skips={skips} '
              'duration={duration:.2f}s{issue}'.format(
                  **dict(record, issue='; ' + record['issue'] if record['issue'] else '')))
        if os.environ.get('CI'):
            for test, reason in record.get('skipped') or []:
                print('  {}: {} skipped: {}'.format(record['module'], test, reason))
        if record['output']:
            print(record['output'].rstrip())
        for test, trace in record['tracebacks']:
            # unittest output already contains the traceback; retain structured
            # results above and print it here only if the stream was lost.
            if trace not in record['output']:
                print('{}\n{}'.format(test, trace))
    print('10 slowest modules:')
    for record in sorted(records, key=lambda item: (-item['duration'], item['module']))[:10]:
        print('  {duration:.2f}s {module}'.format(**record))
    # Reserve room for totals in the gate's 4096-byte tail, including UTF-8 IDs.
    for line in islice(_failure_lines(records), 20):
        printable = ''.join(character for character in line if character.isprintable())
        print(printable.encode('utf-8')[:160].decode('utf-8', errors='ignore'))
    failed = sum(not r['successful'] or bool(r['issue']) for r in records)
    print('Ran {} tests in {} modules in {:.2f}s; failures={} errors={} skips={}; '
          'failed modules={}'.format(
              sum(r['tests'] for r in records), len(records), time.monotonic() - started,
              sum(r['failures'] for r in records), sum(r['errors'] for r in records),
              sum(r['skips'] for r in records), failed))
    # Atomic replacement also tolerates two independent developer runs.
    with tempfile.NamedTemporaryFile(mode='w', dir=str(CACHE.parent),
                                     prefix='.durations-', delete=False) as cache:
        json.dump({r['module']: r['duration'] for r in records if not r['issue']}, cache,
                  indent=2, sort_keys=True)
        cache.write('\n')
    os.replace(cache.name, CACHE)
    return int(bool(failed))


if __name__ == '__main__':
    sys.exit(main())
