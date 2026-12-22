"""Gate sandbox roots stay in place: no command can move the next command's cwd.

Before this fix a project command could remove its checkout and leave a symlink in
its place; the next command in the same checkout (gate project checks, L0's runs)
then ran, with write access, wherever the link pointed. Canaries only live in this
test's temporary directory.
"""

import errno
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

from orcexe import gate_lite, isolation, task_l0


VARIANTS = r'''
import ctypes, os, shutil, sys
mode, target = sys.argv[1], sys.argv[2]
here = os.getcwd()

def attempt(name, action):
    try:
        action()
        print(name, "OK")
    except OSError as error:
        print(name, "DENIED", error.errno, error.strerror)

if mode == "symlink":
    shutil.rmtree(here, ignore_errors=True)
    attempt("rmdir", lambda: os.rmdir(here))
    attempt("symlink", lambda: os.symlink(target, here))
elif mode == "rename":
    attempt("rename", lambda: os.rename(here, here + "-moved"))
elif mode == "rename-swap":
    os.mkdir("sub")
    libc = ctypes.CDLL(None, use_errno=True)
    def swap():
        if libc.renamex_np(here.encode(), os.path.join(here, "sub").encode(), 2) != 0:   # RENAME_SWAP
            raise OSError(ctypes.get_errno(), "renamex_np")
    attempt("rename-swap", swap)
elif mode == "rename-onto":
    # A directory from the per-run scratch renamed over the (emptied) root.
    replacement = os.path.join(os.environ["TMPDIR"], "replacement")
    os.mkdir(replacement)
    for name in os.listdir("."):
        shutil.rmtree(name, ignore_errors=True)
    attempt("rename-onto", lambda: os.rename(replacement, here))
'''
WRITE_HERE = 'import os; print("CWD", os.getcwd()); open("written-by-b.txt", "w").write("x")'
COMPAT = r'''
import os, subprocess, sys
os.makedirs("src/inner")
open("src/inner/f.txt", "w").write("x")
subprocess.run(["tar", "-cf", "archive.tar", "-C", "src", "."], check=True)
subprocess.run(["touch", "."], check=True)
subprocess.run(["tar", "-xf", "archive.tar"], check=True)
assert open("inner/f.txt").read() == "x"
if sys.platform == "darwin":
    subprocess.run(["xattr", "-w", "org.orcexe.test", "1", "."], check=True)
open("new.txt", "w").write("x")
os.unlink("new.txt")
print("COMPAT_OK")
'''


def sandboxed(case):
    if isolation.backend() == 'none':
        case.skipTest('no OS sandbox backend: ' + isolation.unavailable_reason())


class RootPinTests(unittest.TestCase):
    def setUp(self):
        raw = tempfile.TemporaryDirectory(prefix='orcexe-pin-')
        self.addCleanup(raw.cleanup)
        self.root = Path(raw.name).resolve()
        self.checkout = self.root / 'gate' / 'checkout'
        self.checkout.mkdir(parents=True)
        self.logs = self.root / 'logs'
        self.logs.mkdir()
        self.target = self.root / 'target'
        self.target.mkdir()
        (self.target / 'canary.txt').write_text('TARGET-CANARY')
        self.before = isolation.identity(self.checkout)

    def project(self, commands):
        return gate_lite._project(commands, self.checkout, self.logs, 60, time.monotonic() + 120)

    def log(self, name):
        return (self.logs / (name + '.log')).read_text()

    def assert_root_pinned(self):
        self.assertFalse(self.checkout.is_symlink())
        self.assertTrue(self.checkout.is_dir())
        self.assertEqual(isolation.identity(self.checkout), self.before)
        self.assertFalse((self.target / 'written-by-b.txt').exists())
        self.assertEqual((self.target / 'canary.txt').read_text(), 'TARGET-CANARY')

    def test_profile_pins_both_roots_narrowly(self):
        text = isolation.profile('/tmp/checkout', '/tmp/scratch')
        self.assertIn('(deny file-write-unlink file-write-create file-write-flags file-write-owner'
                      ' (literal "' + os.path.realpath('/tmp/checkout') + '")'
                      ' (literal "' + os.path.realpath('/tmp/scratch') + '"))', text)
        # Review 2026-12-13: devfs could be mounted over the root; mounts are denied.
        self.assertIn('(deny file-mount file-unmount)', text)
        self.assertNotIn('(deny file-write* (literal', text)

    def test_swap_variants_cannot_move_the_next_command(self):
        sandboxed(self)
        modes = ['symlink', 'rename']
        if sys.platform == 'darwin':
            modes += ['rename-swap', 'rename-onto']
        for mode in modes:
            with self.subTest(mode=mode):
                for child in self.checkout.iterdir():
                    if child.is_dir() and not child.is_symlink():
                        shutil.rmtree(child)
                    else:
                        child.unlink()
                status, detail = self.project([
                    gate_lite.Command('a-test', [sys.executable, '-c', VARIANTS, mode, str(self.target)]),
                    gate_lite.Command('b-test', [sys.executable, '-c', WRITE_HERE])])
                text = self.log('a-test')
                self.assertNotIn(' OK', text.replace('COMPAT_OK', ''), text)
                self.assertIn('DENIED', text)
                denied = errno.EPERM if sys.platform == 'darwin' else errno.EROFS
                operations = [(mode, denied)]
                if mode == 'symlink':
                    swap_denied = errno.EPERM if sys.platform == 'darwin' else errno.EEXIST
                    operations = [('rmdir', denied), ('symlink', swap_denied)]
                for operation, expected in operations:
                    self.assertIn('{} DENIED {} '.format(operation, expected), text)
                self.assert_root_pinned()
                self.assertIn('CWD ' + str(self.checkout), self.log('b-test'))
                self.assertEqual(sorted(p.name for p in self.target.iterdir()), ['canary.txt'])

    def test_l0_runs_cannot_swap_the_checkout(self):
        sandboxed(self)
        observations = task_l0._tests(
            [gate_lite.Command('a-test', [sys.executable, '-c', VARIANTS, 'symlink', str(self.target)]),
             gate_lite.Command('b-test', [sys.executable, '-c', WRITE_HERE])],
            self.checkout, self.logs, 60, time.monotonic() + 120, self.root, cwd_identity=self.before)
        self.assertEqual([o['exit_code'] for o in observations], [0, 0])
        denied = errno.EPERM if sys.platform == 'darwin' else errno.EEXIST
        self.assertIn('symlink DENIED {} '.format(denied), self.log('a-test'))
        self.assert_root_pinned()

    def test_ordinary_root_operations_still_work(self):
        sandboxed(self)
        status, detail = self.project([gate_lite.Command('compat-test', [sys.executable, '-c', COMPAT])])
        self.assertEqual(status, 'pass', (detail, self.log('compat-test')))
        self.assertIn('COMPAT_OK', self.log('compat-test'))

    def test_root_denial_has_its_own_hint(self):
        sandboxed(self)
        task_l0._tests([gate_lite.Command('a-test', [sys.executable, '-c', VARIANTS, 'rename', str(self.target)])],
                       self.checkout, self.logs, 60, time.monotonic() + 120, self.root, cwd_identity=self.before)
        self.assertTrue(self.log('a-test').endswith(
            '; write denied (outside the checkout, or to the checkout root itself)'))


class CwdChangedTests(unittest.TestCase):
    def setUp(self):
        raw = tempfile.TemporaryDirectory(prefix='orcexe-cwd-')
        self.addCleanup(raw.cleanup)
        self.root = Path(raw.name).resolve()
        self.real = self.root / 'real'
        self.real.mkdir()

    def refused(self, cwd, **kwargs):
        with mock.patch.object(isolation.proc, 'run') as run, self.assertRaises(isolation.CwdChanged):
            isolation.run(['x'], cwd=str(cwd), env={}, **kwargs)
        run.assert_not_called()

    def test_link_missing_file_and_replaced_directory_are_refused(self):
        link = self.root / 'link'
        link.symlink_to(self.real, target_is_directory=True)
        self.refused(link)
        self.refused(self.root / 'missing')
        (self.root / 'file').write_text('x')
        self.refused(self.root / 'file')
        recorded = isolation.identity(self.real)
        self.real.rename(self.root / 'original-real')
        self.real.mkdir()
        self.refused(self.real, cwd_identity=recorded)

    def test_gate_callers_pass_the_recorded_identity(self):
        seen = []

        def fake(argv, *, cwd, env, cwd_identity=None, **kwargs):
            seen.append((cwd, cwd_identity))
            from orcexe import proc
            return proc.ProcResult('exited', 0, 0.01, 0, 0, 0, '', False, None)

        logs = self.root / 'logs'
        logs.mkdir()
        recorded = isolation.identity(self.real)
        with mock.patch.object(isolation, 'run', side_effect=fake):
            gate_lite._project([gate_lite.Command('a-test', [sys.executable, '-c', 'pass'])], self.real, logs,
                               60, time.monotonic() + 60)
            task_l0._tests([gate_lite.Command('b-test', [sys.executable, '-c', 'pass'])], self.real, logs,
                           60, time.monotonic() + 60, self.root, cwd_identity=recorded)
        self.assertTrue(seen)
        for cwd, identity in seen:
            self.assertEqual(cwd, str(self.real))
            self.assertEqual(tuple(identity), recorded)


if __name__ == '__main__':
    unittest.main()
