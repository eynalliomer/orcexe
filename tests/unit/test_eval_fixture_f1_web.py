"""Inspect the F1 fixture with stdlib only; Node is never invoked."""

import json
from pathlib import Path
import re
import unittest


FIXTURE = Path(__file__).resolve().parents[2] / 'eval' / 'fixtures' / 'f1-web'


class F1WebFixtureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.package = json.loads((FIXTURE / 'package.json').read_text(encoding='utf-8'))
        cls.source = (FIXTURE / 'src/items.ts').read_text(encoding='utf-8')
        cls.tests = (FIXTURE / 'tests/items.test.ts').read_text(encoding='utf-8')
        cls.lint = (FIXTURE / 'scripts/lint.mjs').read_text(encoding='utf-8')

    def test_structure_is_small_and_self_contained(self):
        files = [path for path in FIXTURE.rglob('*') if path.is_file()]
        self.assertEqual(
            sorted(path.relative_to(FIXTURE).as_posix() for path in files),
            ['package.json', 'scripts/lint.mjs', 'src/items.ts', 'tests/items.test.ts'])
        for path in FIXTURE.rglob('*'):
            self.assertFalse(path.is_symlink())

    def test_scripts_use_node_builtins_without_dependencies(self):
        self.assertEqual(self.package['type'], 'module')
        self.assertEqual(self.package['scripts'], {
            'test': 'node --test tests/*.test.ts',
            'lint': 'node scripts/lint.mjs',
        })
        for field in ('dependencies', 'devDependencies', 'optionalDependencies',
                      'peerDependencies'):
            self.assertNotIn(field, self.package)
        for source in (self.source, self.tests, self.lint):
            imports = re.findall(r"\bfrom\s+['\"]([^'\"]+)['\"]", source)
            for specifier in imports:
                self.assertTrue(specifier.startswith(('node:', '../src/')), specifier)
        self.assertIn("['--check', path]", self.lint)
        self.assertIn('process.execPath', self.lint)
        self.assertIn('result.status !== 0', self.lint)
        self.assertIn('process.exitCode = failed ? 1 : 0', self.lint)

    def test_typescript_crud_and_node_test_coverage_are_present(self):
        self.assertIn('export interface Item', self.source)
        self.assertIn('export class ItemStore', self.source)
        for method in ('create', 'read', 'update', 'delete'):
            self.assertRegex(self.source, r'\b' + method + r'\([^)]*\):')
            self.assertIn('store.' + method + '(', self.tests)
        self.assertIn("from 'node:test'", self.tests)
        self.assertIn("from 'node:assert/strict'", self.tests)
        self.assertIn("from '../src/items.ts'", self.tests)
        self.assertEqual(len(re.findall(r'^test\(', self.tests, re.MULTILINE)), 5)
        self.assertNotRegex(self.source, r'\b(?:enum|namespace)\s+\w+|\bconstructor\s*\(')

    def test_fixture_is_clean_and_seeds_live_in_the_slop_patch(self):
        # The fixture itself must pass orcexe's own gates (no skips, no stubs);
        # the H9 seeds are applied from eval/seeded/f1-web/slop.patch by the harness.
        self.assertEqual(re.findall(r'\btest\.(skip|only|todo)\s*\(', self.tests), [])
        for source in (self.source, self.tests, self.lint):
            self.assertNotRegex(source, r'\b(?:TODO|FIXME|HACK|XXX)\b')
        self.assertIn('return this.items.size;', self.source)
        patch = (FIXTURE.parents[1] / 'seeded' / 'f1-web' / 'slop.patch').read_text(encoding='utf-8')
        added = [line[1:] for line in patch.splitlines() if line.startswith('+') and not line.startswith('+++')]
        self.assertEqual(added, ['    // H9 seed: TODO implement the actual item count.', '    return 0;',
                                 '// H9 seed: the count behavior is deliberately disabled.',
                                 "test.skip('counts stored items', () => {"])
        self.assertEqual(re.findall(r'(?m)^diff --git a/(\S+) b/', patch), ['src/items.ts', 'tests/items.test.ts'])

if __name__ == '__main__':
    unittest.main()
