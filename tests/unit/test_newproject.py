"""Project state depends only on committed HEAD paths."""

import os
import unittest
from unittest import mock

from tests.unit.test_gitutil import GitFixture
from orcexe import intake, newproject, questions


class InterviewTests(unittest.TestCase):
    TOPICS = (
        'What is being built?',
        'Who will use it?',
        'What are up to 3 measurable done criteria?',
        'What constraints apply to stack, platform, budget, and time?',
        'What is out of scope?',
    )

    def test_empty_message_has_five_ordered_unknowns(self):
        unknowns = newproject.interview_unknowns('')
        self.assertEqual([item['question'] for item in unknowns], list(self.TOPICS))
        for item in unknowns:
            self.assertEqual(set(item), {'question', 'candidate_answers', 'evidence'})
            self.assertEqual(item['evidence'], [])
            self.assertIsInstance(item['candidate_answers'], list)
            self.assertTrue(all(isinstance(answer, str) for answer in item['candidate_answers']))

    def test_keyword_cues_skip_only_the_answered_topic_ignoring_case(self):
        examples = (
            ('Build a planner', 'Building a planner', 'Create a planner'),
            ('For teachers', 'Users are teachers', 'Audience: teachers'),
            ('Done when 3 checks pass', 'Success criteria: 3 checks', 'Acceptance criteria: 3 checks'),
            ('Using Python', 'In Swift', 'Stack: Python', 'Platform: Linux',
             'Budget: 100', 'Deadline: Friday'),
            ('Out of scope: billing', 'Non-goals: billing', 'Will not include billing'),
        )
        for index, messages in enumerate(examples):
            for message in messages:
                for variant in (message, message.upper(), message.lower()):
                    with self.subTest(message=variant):
                        self.assertEqual(
                            [item['question'] for item in newproject.interview_unknowns(variant)],
                            [topic for i, topic in enumerate(self.TOPICS) if i != index])

    def test_users_and_stack_leave_other_topics_in_order(self):
        message = 'A planner FOR TEACHERS USING PYTHON.'
        expected = [self.TOPICS[i] for i in (0, 2, 4)]
        self.assertEqual([item['question'] for item in newproject.interview_unknowns(message)], expected)
        form = newproject.interview_form(message)
        self.assertEqual({item['text'] for item in form['questions']}, set(expected))
        self.assertEqual(form['assumptions'], [])

    def test_all_cues_can_resolve_the_interview(self):
        message = ('Build a planner for teachers using Python. Done when 3 checks pass. '
                   'Out of scope: billing.')
        self.assertEqual(newproject.interview_unknowns(message), [])
        form = newproject.interview_form(message)
        self.assertEqual(form['questions'], [])
        self.assertEqual(form['assumptions'], [])

    def test_empty_form_uses_selector_cap_and_over_limit_assumption(self):
        form = newproject.interview_form('')
        self.assertEqual(form['schema'], 'orcexe.form.v1')
        self.assertEqual(form['head'], 'new-project')
        self.assertIsNone(form['goal'])
        self.assertIsNone(form['goal_hash'])
        self.assertEqual(len(form['questions']), 4)
        self.assertEqual(len(form['assumptions']), 1)
        self.assertEqual(form['assumptions'][0]['reason'], 'over_limit')
        self.assertEqual(form['assumptions'][0]['evidence'], [])
        asked = {item['text'] for item in form['questions']}
        self.assertEqual(asked | {form['assumptions'][0]['text']}, set(self.TOPICS))
        self.assertNotIn(form['assumptions'][0]['text'], asked)
        self.assertTrue(all(item['kind'] == 'unknown' for item in form['questions']))

    def test_decisions_leave_only_the_previous_over_limit_topic(self):
        first = newproject.interview_form('')
        decisions = tuple(dict(schema='orcexe.decision.v1', question_id=item['id'],
                               answer='Chosen answer ' + str(i))
                          for i, item in enumerate(first['questions']))
        second = newproject.interview_form('', decisions)
        self.assertEqual([item['id'] for item in second['questions']],
                         [first['assumptions'][0]['id']])
        self.assertEqual(len(second['assumptions']), 4)
        self.assertEqual({item['reason'] for item in second['assumptions']}, {'decided'})
        self.assertEqual({item['id']: item['assumed'] for item in second['assumptions']},
                         {item['question_id']: item['answer'] for item in decisions})

    def test_form_delegates_to_select_without_a_goal(self):
        decisions = ()
        expected = object()
        with mock.patch.object(questions, 'select', return_value=expected) as select:
            self.assertIs(newproject.interview_form('', decisions), expected)
        select.assert_called_once_with(dict(unknowns=newproject.interview_unknowns('')),
                                       'new-project', decisions=decisions)

    def test_results_are_deterministic_and_return_fresh_unknowns(self):
        for message in ('', 'A planner for teachers using Python.'):
            first = newproject.interview_form(message)
            decisions = [dict(schema='orcexe.decision.v1', question_id=item['id'], answer='Chosen')
                         for item in first['questions']]
            for recorded in ((), decisions):
                with self.subTest(message=message, decisions=recorded):
                    form = newproject.interview_form(message, recorded)
                    self.assertEqual(form, newproject.interview_form(message, recorded))
                    self.assertEqual(form['form_id'], questions.form_hash(form))
            unknowns = newproject.interview_unknowns(message)
            self.assertEqual(unknowns, newproject.interview_unknowns(message))
            unknowns[0]['candidate_answers'].append('Changed')
            unknowns[0]['evidence'].append('Changed')
            self.assertNotEqual(unknowns, newproject.interview_unknowns(message))

    def test_interview_is_offline_without_git_or_file_io(self):
        with mock.patch('builtins.open', side_effect=AssertionError('file IO')), \
                mock.patch('io.open', side_effect=AssertionError('file IO')), \
                mock.patch('subprocess.Popen', side_effect=AssertionError('process IO')), \
                mock.patch('socket.socket', side_effect=AssertionError('network IO')):
            self.assertEqual(len(newproject.interview_unknowns('')), 5)
            self.assertEqual(len(newproject.interview_form('')['questions']), 4)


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
