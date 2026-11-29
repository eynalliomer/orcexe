"""The fixed runner exclusion applies only to untracked paths under tests/."""

from dataclasses import replace
import unittest
from unittest import mock

from tests.unit.test_gate_ignore import IgnoreFixture
from orcexe import gate_lite, gitutil, task_gate


class RunnerPathTests(unittest.TestCase):
    def test_exact_components_and_nonempty_suffix(self):
        matching = (
            'tests/.runner-abc/x.py',
            'tests/.runner-abc/module-1/nested/x.py',
            'tests/nested/.runner-z/x.py',
            'tests/.runner-x',
            'tests/.runner-雪/line\nbreak.py',
        )
        visible = (
            'tests/runner_real.py', 'tests/.runnerx', 'tests/.runnerx/x.py',
            'tests/.runner-', 'tests/.runner-/x.py',
            'src/.runner-abc/x.py', 'src/tests/.runner-abc/x.py',
            'tests-other/.runner-abc/x.py', '.runner-abc/tests/x.py',
            './tests/.runner-abc/x.py', '/tests/.runner-abc/x.py', 'tests', '',
        )
        for name in matching + visible:
            with self.subTest(name=name):
                self.assertEqual(gitutil.is_runner_leftover(name), name in matching)


class RunnerSnapshotTests(IgnoreFixture):
    def test_leftovers_are_removed_before_ignore_and_cache_classification(self):
        leftovers = {'tests/.runner-abc/x.py',
                     'tests/.runner-abc/module-1/deep/x.py',
                     'tests/nested/.runner-def/module-2/x.py', 'tests/.runner-file'}
        visible = {'tests/runner_real.py', 'tests/.runnerx',
                   'tests/.runner-/x.py', 'src/.runner-abc/x.py'}
        for name in leftovers | visible | {'tests/.durations.json'}:
            self.write(self.path, name, 'generated\n')
        self.write(self.path, 'value.txt', 'after\n')
        with mock.patch.object(gate_lite, '_base_ignored', wraps=gate_lite._base_ignored) as ignored, \
                mock.patch.object(gate_lite, '_cache_file', wraps=gate_lite._cache_file) as cache:
            observed = self.observe()
        self.assertTrue(set(ignored.call_args.args[3]).isdisjoint(leftovers))
        self.assertTrue({call.args[0] for call in cache.call_args_list}.isdisjoint(leftovers))
        self.assertEqual(set(observed['outside']), visible)
        self.assertEqual({file['path'] for file in observed['files']}, visible | {'value.txt'})
        self.assertTrue(self.tree_names(observed['tree']).isdisjoint(
            leftovers | {'tests/.durations.json'}))

    def test_tracked_staged_renamed_and_base_tracked_paths_count_against_allow(self):
        modified = 'tests/.runner-abc/modified.py'
        removed = 'tests/.runner-abc/removed.py'
        source = 'tests/.runner-abc/source.py'
        deleted = 'tests/.runner-abc/deleted.py'
        destination = 'tests/nested/.runner-def/destination.py'
        staged = 'tests/.runner-new/staged.py'
        for name in (modified, removed, source, deleted):
            self.write(self.path, name, name + '\n')
        self.git_run(self.path, 'add', 'tests')
        self.git_run(self.path, 'commit', '-qm', 'tracked runner paths')
        self.wt = replace(self.wt, base_commit=gitutil.head(self.path))
        self.write(self.path, modified, 'modified\n')
        self.git_run(self.path, 'rm', '--cached', removed)
        self.write(self.path, removed, 'base tracked but absent from index\n')
        (self.path / destination).parent.mkdir(parents=True)
        self.git_run(self.path, 'mv', source, destination)
        (self.path / deleted).unlink()
        self.write(self.path, staged, 'newly staged\n')
        self.git_run(self.path, 'add', staged)
        observed = self.observe()
        expected = {modified, removed, source, deleted, destination, staged}
        self.assertEqual(set(observed['outside']), expected)
        names = {file[key] for file in observed['files']
                 for key in ('path', 'old_path') if file[key] is not None}
        self.assertEqual(names, expected)
        tree = self.tree_names(observed['tree'])
        self.assertTrue({modified, removed, destination, staged} <= tree)
        self.assertTrue({source, deleted}.isdisjoint(tree))
        allowed = task_gate.observe(self.main, self.wt, ['tests/**'])
        self.assertEqual(allowed['outside'], [])
