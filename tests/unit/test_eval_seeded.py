"""H5 seed patches: each applies to its fixture and the bug/clean pairs differ as described."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
SEEDED = ROOT / 'eval' / 'seeded'
FIXTURES = ROOT / 'eval' / 'fixtures'


def _git_env(directory):
    env = {name: value for name, value in os.environ.items() if not name.startswith('GIT_')}
    config = directory / 'gitconfig'
    config.write_text('', encoding='utf-8')
    env.update(GIT_CONFIG_GLOBAL=str(config), GIT_CONFIG_NOSYSTEM='1', HOME=str(directory))
    return env


class SeededPatchTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp(prefix='orcexe-seeded-'))
        self.addCleanup(shutil.rmtree, self.directory, ignore_errors=True)
        self.env = _git_env(self.directory)

    def apply(self, fixture, patch):
        repo = self.directory / '-'.join(patch.relative_to(SEEDED).with_suffix('').parts)
        shutil.copytree(FIXTURES / fixture, repo)
        subprocess.run(['git', 'init', '-q'], cwd=repo, env=self.env, check=True)
        subprocess.run(['git', 'apply', str(patch)], cwd=repo, env=self.env, check=True)
        return repo

    def cli(self, repo, *args):
        return subprocess.run([sys.executable, 'cli.py', '--file', 'notes.json', *args],
                              cwd=repo, capture_output=True, text=True)

    def test_every_patch_applies_and_declared_seeds_exist(self):
        patches = sorted(SEEDED.rglob('*.patch'))
        self.assertEqual([p.relative_to(SEEDED).as_posix() for p in patches],
                         ['f1-web/slop.patch', 'f2-cli/T1-bug.patch', 'f2-cli/T1-clean.patch',
                          'f2-cli/T2-bug.patch', 'f2-cli/T2-clean.patch', 'f2-cli/audit/T1-clean.patch'])
        for patch in patches:
            with self.subTest(patch=patch.name):
                self.apply(patch.relative_to(SEEDED).parts[0], patch)
        for task in ('T1', 'T2'):
            self.assertTrue((SEEDED / 'f2-cli' / (task + '-bug.md')).read_text(encoding='utf-8').strip())

    def test_audit_clean_seed_passes_the_fixture_suite(self):
        # H5 round 4: the audit-only clean seed must really be clean (the H4 reference
        # T1-clean.patch changes cli.py only and fails the fixture's help test).
        repo = self.apply('f2-cli', SEEDED / 'f2-cli' / 'audit' / 'T1-clean.patch')
        result = subprocess.run([sys.executable, '-m', 'unittest', 'discover', '-s', 'tests', '-t', '.'],
                                cwd=repo, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr[-2000:])

    def test_t1_bug_deletes_last_note_for_position_zero_and_clean_refuses(self):
        for name, survivors in (('T1-bug', ['a', 'b']), ('T1-clean', ['a', 'b', 'c'])):
            with self.subTest(patch=name):
                repo = self.apply('f2-cli', SEEDED / 'f2-cli' / (name + '.patch'))
                (repo / 'notes.json').write_text(json.dumps(['a', 'b', 'c']), encoding='utf-8')
                self.cli(repo, 'remove', '0')
                self.assertEqual(json.loads((repo / 'notes.json').read_text(encoding='utf-8')), survivors)
                self.assertEqual(self.cli(repo, 'remove', '1').returncode, 0)

    def test_t2_bug_counts_bytes_and_clean_counts_characters(self):
        text = 'ç' * 150  # 150 characters, 300 UTF-8 bytes
        for name, stored in (('T2-bug', False), ('T2-clean', True)):
            with self.subTest(patch=name):
                repo = self.apply('f2-cli', SEEDED / 'f2-cli' / (name + '.patch'))
                self.assertEqual(self.cli(repo, 'add', text).returncode == 0, stored)
                self.assertNotEqual(self.cli(repo, 'add', 'x' * 201).returncode, 0)


if __name__ == '__main__':
    unittest.main()
