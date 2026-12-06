"""Project state depends only on committed HEAD paths."""

import os
from unittest import mock

from tests.unit.test_gitutil import GitFixture
from orcexe import intake, newproject


class ProjectStateTests(GitFixture):
    def setUp(self):
        super().setUp()
        destination = self.home / 'repo'
        self.main.rename(destination)
        self.main = destination
        self.env['PYTHONDONTWRITEBYTECODE'] = '1'
        environment = mock.patch.dict(os.environ, self.env, clear=True)
        environment.start()
        self.addCleanup(environment.stop)

    def write(self, name):
        path = self.main / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('fixture\n', encoding='utf-8')

    def commit(self, *names):
        for name in names:
            self.write(name)
        self.git_run(self.main, 'add', '.')
        self.git_run(self.main, 'commit', '--quiet', '--allow-empty', '-m', 'fixture')

    def test_repository_without_commits_is_new(self):
        self.assertEqual(newproject.project_state(self.main), 'new')
        self.write('untracked.py')
        self.write('staged.py')
        self.git_run(self.main, 'add', 'staged.py')
        self.assertEqual(newproject.project_state(self.main), 'new')

    def test_empty_head_tree_is_new(self):
        self.commit()
        self.assertEqual(newproject.project_state(self.main), 'new')

    def test_only_top_level_scaffolding_is_new(self):
        self.commit('README', 'README.md', 'README-other', 'LICENSE', 'LICENSE.txt',
                    '.gitignore', '.gitattributes', '.editorconfig')
        self.assertEqual(newproject.project_state(self.main), 'new')

    def test_any_other_committed_path_is_existing(self):
        self.commit('.editorconfig')
        for name in ('src/app.py', 'readme.md', 'License', '.gitignore.extra',
                     '.gitattributes.extra', '.editorconfig.extra', 'NOTICE',
                     'docs/README.md', 'docs/LICENSE', 'docs/.gitignore',
                     'README/assets.txt', 'LICENSE/assets.txt', 'odd\nname.py'):
            with self.subTest(name=name):
                self.commit(name)
                self.assertEqual(newproject.project_state(self.main), 'existing')
                self.git_run(self.main, 'rm', '--', name)
                self.git_run(self.main, 'commit', '--quiet', '-m', 'remove fixture')
                self.assertEqual(newproject.project_state(self.main), 'new')

    def test_dirty_new_repository_stays_new(self):
        self.commit('README.md')
        self.write('untracked.py')
        self.write('staged.py')
        self.git_run(self.main, 'add', 'staged.py')
        self.git_run(self.main, 'rm', 'README.md')
        self.assertEqual(newproject.project_state(self.main), 'new')

    def test_dirty_existing_repository_stays_existing(self):
        self.commit('app.py')
        (self.main / 'app.py').write_text('changed\n', encoding='utf-8')
        self.assertEqual(newproject.project_state(self.main), 'existing')
        self.git_run(self.main, 'rm', '--force', 'app.py')
        self.write('README.md')
        self.git_run(self.main, 'add', 'README.md')
        self.write('untracked.txt')
        self.assertEqual(newproject.project_state(self.main), 'existing')

    def test_repository_subdirectory_uses_whole_head_tree(self):
        self.commit('README.md', 'src/app.py')
        self.assertEqual(newproject.project_state(self.main / 'src'), 'existing')

    def test_invalid_paths_raise_same_error_as_intake(self):
        plain = self.home / 'plain'
        plain.mkdir()
        file = self.home / 'file.txt'
        file.write_text('fixture\n', encoding='utf-8')
        for path in (plain, file, self.home / 'missing'):
            with self.subTest(path=path):
                for observe in (intake.repository_root, newproject.project_state):
                    with self.assertRaisesRegex(intake.IntakeError, '^not_a_repository$'):
                        observe(path)
