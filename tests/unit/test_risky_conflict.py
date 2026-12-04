"""Allowed task scopes that overlap project do-not-touch areas."""

import copy
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from orcexe import risky


class DoNotTouchConflictTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.main = Path(temporary.name)
        self.git('init', '--quiet')

    def git(self, *arguments):
        return subprocess.run(['git', '-C', str(self.main), *arguments], check=True,
                              capture_output=True, text=True).stdout

    def project(self, patterns, risk_map=()):
        directory = self.main / '.orcexe'
        directory.mkdir(exist_ok=True)
        (directory / 'project-map.json').write_text(json.dumps(dict(
            do_not_touch=[dict(path_glob=pattern) for pattern in patterns],
            risk_map=list(risk_map))), encoding='utf-8')

    def conflicts(self, allowed):
        return risky.do_not_touch_conflicts(self.main, dict(files=dict(allow=allowed)))

    def test_allowed_file_under_single_do_not_touch_entry(self):
        self.project(['private/**'])
        self.assertEqual(self.conflicts(['private/nested/file.py']), ['private/nested/file.py'])

    def test_returns_sorted_unique_allow_globs(self):
        self.project(['private/**', 'private/nested/**'])
        allowed = ['private/z*.py', 'public/**', 'private/nested/**', 'private/z*.py']
        self.assertEqual(self.conflicts(allowed), ['private/nested/**', 'private/z*.py'])

    def test_unrelated_allow_ignores_other_risk_areas(self):
        self.project(['private/**'], [dict(path_glob='public/**', **{'class': 'data'})])
        self.assertEqual(self.conflicts(['public/file.py', 'src/auth/flow.py']), [])

    def test_missing_project_map_returns_no_conflicts(self):
        self.assertEqual(self.conflicts(['private/**', 'src/auth/flow.py']), [])

    def test_broad_allow_glob_finds_tracked_any_depth_area(self):
        self.project(['**/private/**'])
        path = self.main / 'src/private/file.py'
        path.parent.mkdir(parents=True)
        path.write_text('pass\n', encoding='utf-8')
        self.git('add', 'src/private/file.py')
        self.assertEqual(self.conflicts(['src/**']), ['src/**'])

    def test_literal_directory_scope_overlaps_nested_area(self):
        self.project(['src/private/**'])
        (self.main / 'src').mkdir()
        self.assertEqual(self.conflicts(['src']), ['src'])

    def test_call_preserves_task_and_repository_files(self):
        self.project(['private/**'])
        task = dict(files=dict(allow=['private/**', 'public/**']))
        original = copy.deepcopy(task)

        def snapshot():
            return {path.relative_to(self.main): path.read_bytes()
                    for path in self.main.rglob('*') if path.is_file()}

        before = snapshot()
        self.assertEqual(risky.do_not_touch_conflicts(self.main, task), ['private/**'])
        self.assertEqual(task, original)
        self.assertEqual(snapshot(), before)
