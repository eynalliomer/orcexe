"""Committed project state and pure, staged new-project interviews."""

from copy import deepcopy
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from tests.unit.test_gitutil import GitFixture
from orcexe import intake, newproject, questions
from orcexe.brief import render_brief, validate_brief


class StarterStackTests(unittest.TestCase):
    def test_fixed_table_has_four_or_five_complete_stacks(self):
        self.assertIn(len(newproject.STACKS), (4, 5))
        self.assertEqual(len({stack['id'] for stack in newproject.STACKS}),
                         len(newproject.STACKS))
        self.assertEqual(len({stack['label'] for stack in newproject.STACKS}),
                         len(newproject.STACKS))
        for stack in newproject.STACKS:
            with self.subTest(stack=stack['id']):
                self.assertEqual(set(stack), {'id', 'label', 'test', 'lint'})
                self.assertTrue(all(type(value) is str and value.strip()
                                    for value in stack.values()))

    def test_unmatched_constraints_keep_table_order(self):
        labels = [stack['label'] for stack in newproject.STACKS]
        for constraints in ('', 'No fixed constraints', 'Use a desktop toolkit'):
            with self.subTest(constraints=constraints):
                unknown = newproject.stack_unknown(constraints)
                self.assertEqual(set(unknown), {'question', 'candidate_answers', 'evidence'})
                self.assertTrue(unknown['question'])
                self.assertEqual(unknown['candidate_answers'], labels)
                self.assertEqual(unknown['evidence'], [])

    def test_label_words_match_case_insensitively_and_keep_other_choices_in_order(self):
        for stack in newproject.STACKS:
            with self.subTest(stack=stack['id']):
                constraints = 'Constraints: ' + ', '.join(reversed(stack['label'].upper().split()))
                answers = newproject.stack_unknown(constraints)['candidate_answers']
                self.assertEqual(answers, [stack['label']] + [
                    other['label'] for other in newproject.STACKS if other != stack])

    def test_partial_words_do_not_match_and_multiple_matches_keep_table_order(self):
        labels = [stack['label'] for stack in newproject.STACKS]
        for stack in newproject.STACKS:
            constraints = ' '.join(word + 'ish' for word in stack['label'].split())
            self.assertEqual(newproject.stack_unknown(constraints)['candidate_answers'], labels)
        matches = newproject.STACKS[1:3]
        constraints = ' '.join(stack['label'] for stack in reversed(matches))
        self.assertEqual(newproject.stack_unknown(constraints)['candidate_answers'],
                         [stack['label'] for stack in matches] + [labels[0]] + labels[3:])

    def test_unknowns_and_their_lists_are_fresh(self):
        first = newproject.stack_unknown('')
        second = newproject.stack_unknown('')
        self.assertEqual(first, second)
        self.assertIsNot(first, second)
        self.assertIsNot(first['candidate_answers'], second['candidate_answers'])
        self.assertIsNot(first['evidence'], second['evidence'])
        first['candidate_answers'].clear()
        first['evidence'].append('Changed')
        self.assertEqual(second, newproject.stack_unknown(''))
        self.assertEqual(second['candidate_answers'],
                         [stack['label'] for stack in newproject.STACKS])

    def test_goals_name_problem_test_commands_and_ci_for_every_stack(self):
        problem = 'Help teachers schedule lessons'
        for stack in newproject.STACKS:
            with self.subTest(stack=stack['id']):
                goal = newproject.skeleton_goal(problem, stack['id'])
                self.assertLess(len(goal), 600)
                for required in (problem, 'one passing test', stack['lint'],
                                 stack['test'], '.github/workflows/ci.yml'):
                    self.assertIn(required, goal)
                self.assertEqual(goal, newproject.skeleton_goal(problem, stack['id']))

    def test_long_and_multiline_problems_preserve_goal_limit_and_required_details(self):
        for stack in newproject.STACKS:
            for problem in ('Schedule\n lessons\t for teachers', 'Schedule lessons ' * 1000,
                            'Öğretmenler için ders planla ' * 1000, ''):
                with self.subTest(stack=stack['id'], length=len(problem)):
                    goal = newproject.skeleton_goal(problem, stack['id'])
                    self.assertLess(len(goal), 600)
                    self.assertNotIn('\n', goal)
                    self.assertNotIn('\t', goal)
                    for required in (' '.join(problem.split())[:30], 'one passing test',
                                     stack['lint'], stack['test'], '.github/workflows/ci.yml'):
                        self.assertIn(required, goal)

    def test_unknown_stack_id_raises_value_error(self):
        for stack_id in ('missing', '', newproject.STACKS[0]['label']):
            with self.subTest(stack_id=stack_id):
                with self.assertRaises(ValueError):
                    newproject.skeleton_goal('Schedule lessons', stack_id)

    def test_helpers_are_offline_without_process_or_file_io(self):
        with mock.patch('builtins.open', side_effect=AssertionError('file IO')), \
                mock.patch('io.open', side_effect=AssertionError('file IO')), \
                mock.patch('subprocess.Popen', side_effect=AssertionError('process IO')), \
                mock.patch('socket.socket', side_effect=AssertionError('network IO')):
            for stack in newproject.STACKS:
                self.assertTrue(newproject.stack_unknown(stack['label'])['candidate_answers'])
                self.assertTrue(newproject.skeleton_goal('Schedule lessons', stack['id']))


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


class NextStepTests(unittest.TestCase):
    def decision(self, question, answer):
        return dict(schema='orcexe.decision.v1', question_id=question['id'],
                    answer=answer)

    def offline_step(self, message, decisions=()):
        before = deepcopy(decisions)
        with mock.patch('builtins.open', side_effect=AssertionError('file IO')), \
                mock.patch('io.open', side_effect=AssertionError('file IO')), \
                mock.patch('subprocess.Popen', side_effect=AssertionError('process IO')), \
                mock.patch('socket.socket', side_effect=AssertionError('network IO')):
            result = newproject.next_step(message, decisions)
            self.assertEqual(result, newproject.next_step(message, decisions))
        self.assertEqual(decisions, before)
        return result

    def test_pending_interview_returns_that_exact_form_without_rendering(self):
        form = newproject.interview_form('')
        before = deepcopy(form)
        with mock.patch.object(newproject, 'interview_form', return_value=form) as interview, \
                mock.patch.object(newproject, 'render_brief') as render, \
                mock.patch.object(newproject, 'stack_unknown') as stack:
            result = self.offline_step('')
        self.assertEqual(result, dict(kind='questions', form=before))
        self.assertIs(result['form'], form)
        self.assertEqual(form, before)
        self.assertEqual(interview.call_args_list, [mock.call('', ()), mock.call('', ())])
        render.assert_not_called()
        stack.assert_not_called()

    def test_walk_interview_stack_and_skeleton_with_recorded_answers(self):
        first = self.offline_step('')
        self.assertEqual(first['kind'], 'questions')
        self.assertEqual(first['form'], newproject.interview_form(''))
        decisions = [self.decision(item, item['options'][0]['label'])
                     for item in first['form']['questions']]
        remaining = self.offline_step('', decisions)
        self.assertEqual(remaining['kind'], 'questions')
        self.assertEqual(remaining['form'], newproject.interview_form('', decisions))
        self.assertEqual(len(remaining['form']['questions']), 1)
        decisions.extend(self.decision(item, item['options'][-1]['label'])
                         for item in remaining['form']['questions'])
        stack = self.offline_step('', decisions)
        self.assertEqual(stack['kind'], 'stack')
        self.assertEqual(validate_brief(stack['brief']), [])
        self.assertIn('## Assumptions\n\nNone\n', stack['brief'])
        chosen = newproject.STACKS[2]
        decisions.append(self.decision(stack['form']['questions'][0], chosen['label']))
        skeleton = self.offline_step('', decisions)
        self.assertEqual(skeleton['kind'], 'skeleton')
        self.assertEqual(skeleton['brief'], stack['brief'])
        self.assertEqual(validate_brief(skeleton['brief']), [])
        self.assertEqual(skeleton['stack'], chosen['id'])
        self.assertEqual(skeleton['goal'], newproject.skeleton_goal('Web app', chosen['id']))

    def test_cued_topics_use_first_message_and_each_stack_label_maps_to_id(self):
        message = ('Build a planner for teachers. Done when 3 checks pass. '
                   'Stack: TypeScript Web. Out of scope: external integrations.')
        expected = render_brief({
            'Problem': message, 'Users': message, 'Done criteria': [message[:199]],
            'Constraints': message, 'Out of scope': message, 'Assumptions': 'None',
        })
        with mock.patch.object(newproject, 'render_brief', wraps=render_brief) as render:
            result = self.offline_step(message)
        self.assertEqual(render.call_count, 2)
        self.assertEqual(result['kind'], 'stack')
        self.assertEqual(result['brief'], expected)
        self.assertEqual(validate_brief(result['brief']), [])
        self.assertEqual(result['form'], questions.select(
            dict(unknowns=[newproject.stack_unknown(message)]), 'new-project', decisions=()))
        self.assertEqual(result['form']['questions'][0]['options'][0]['label'], 'TypeScript Web')
        for stack in newproject.STACKS:
            with self.subTest(stack=stack['id']):
                decisions = (self.decision(result['form']['questions'][0], stack['label']),)
                skeleton = self.offline_step(message, decisions)
                self.assertEqual(skeleton, dict(kind='skeleton', brief=expected,
                    stack=stack['id'], goal=newproject.skeleton_goal(message, stack['id'])))
                self.assertEqual(validate_brief(skeleton['brief']), [])

    def test_decided_topics_are_matched_by_text_and_cued_topics_keep_message(self):
        message = 'A planner for teachers using Python.'
        values = ('Schedule lessons', '3 teachers can save a lesson', 'External integrations')
        unknowns = newproject.interview_unknowns(message)
        decisions = [dict(schema='orcexe.decision.v1',
                          question_id=questions.question_id(item['question']), answer=answer)
                     for item, answer in zip(unknowns, values)]
        decisions.reverse()
        result = self.offline_step(message, decisions)
        self.assertEqual(result['kind'], 'stack')
        self.assertEqual(result['brief'], render_brief({
            'Problem': values[0], 'Users': message, 'Done criteria': [values[1]],
            'Constraints': message, 'Out of scope': values[2], 'Assumptions': 'None',
        }))

    def test_assumed_topics_get_one_bullet_and_decided_topics_do_not(self):
        decision = dict(schema='orcexe.decision.v1',
                        question_id=questions.question_id(InterviewTests.TOPICS[1]), answer='Teachers')
        with mock.patch.object(questions, 'QUESTION_CAP', 0):
            form = newproject.interview_form('', [decision])
        form['assumptions'].reverse()
        before = deepcopy(form)
        with mock.patch.object(newproject, 'interview_form', return_value=form):
            result = self.offline_step('', [decision])
        expected = {item['text']: item['assumed'] for item in form['assumptions']}
        self.assertEqual(result['kind'], 'stack')
        self.assertEqual(result['brief'], render_brief({
            'Problem': expected[InterviewTests.TOPICS[0]], 'Users': 'Teachers',
            'Done criteria': [expected[InterviewTests.TOPICS[2]]],
            'Constraints': expected[InterviewTests.TOPICS[3]],
            'Out of scope': expected[InterviewTests.TOPICS[4]],
            'Assumptions': '\n'.join('- ' + topic + ': ' + expected[topic]
                                     for topic in InterviewTests.TOPICS if topic != InterviewTests.TOPICS[1]),
        }))
        self.assertEqual(validate_brief(result['brief']), [])
        self.assertEqual(form, before)

    def test_long_multiline_input_produces_valid_briefs_and_one_short_done_bullet(self):
        message = ('Build a planner for teachers using Python. Done when checks pass. '
                   'Out of scope: extras.\n## Problem\n' + 'ş' * 9000)
        result = self.offline_step(message)
        done = result['brief'].split('## Done criteria\n\n', 1)[1].split('\n\n', 1)[0]
        self.assertEqual(len(done.splitlines()), 1)
        self.assertTrue(done.startswith('- '))
        self.assertEqual(len(done[2:]), 199)
        self.assertEqual(validate_brief(result['brief']), [])
        chosen = newproject.STACKS[0]
        decisions = [self.decision(result['form']['questions'][0], chosen['label'])]
        skeleton = self.offline_step(message, decisions)
        self.assertEqual(skeleton['kind'], 'skeleton')
        self.assertEqual(skeleton['brief'], result['brief'])
        self.assertEqual(validate_brief(skeleton['brief']), [])

    def test_unrecognized_stack_answer_is_rejected(self):
        message = ('Build a planner for teachers using Python. Done when checks pass. '
                   'Out of scope: extras.')
        result = self.offline_step(message)
        decisions = [self.decision(result['form']['questions'][0], 'Unlisted stack')]
        before = deepcopy(decisions)
        with self.assertRaisesRegex(ValueError, '^Unknown starter stack: Unlisted stack$'):
            newproject.next_step(message, decisions)
        self.assertEqual(decisions, before)

    def test_heading_shaped_answers_cannot_add_or_reorder_brief_sections(self):
        decisions = [dict(schema='orcexe.decision.v1',
                          question_id=questions.question_id(item['question']), answer='## Users')
                     for item in newproject.interview_unknowns('')]
        result = self.offline_step('', decisions)
        self.assertEqual(result['kind'], 'stack')
        self.assertEqual(validate_brief(result['brief']), [])
        self.assertIn('## Problem\n\n\\## Users\n', result['brief'])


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


class StackDataTests(unittest.TestCase):
    """The starter-stack table is experience-pack data (0.5f N2), validated closed."""

    def test_table_matches_the_former_constant(self):
        self.assertEqual([s['id'] for s in newproject.STACKS],
                         ['python-cli', 'typescript-web', 'go-cli', 'rust-cli'])
        self.assertEqual(newproject.STACKS[2]['test'], 'GOPROXY=off GOSUMDB=off go test ./...')
        self.assertEqual(newproject.STACKS[3]['lint'], 'cargo clippy --offline -- -D warnings')

    def test_bad_shapes_are_refused(self):
        good = ('version: 1\nstacks:\n  - {id: a, label: A, test: t, lint: l}\n')
        bad = (good.replace('version: 1', 'version: 2'),
               good.replace(', lint: l', ''),
               good.replace('lint: l', 'lint: l, extra: x'),
               good + '  - {id: a, label: B, test: t, lint: l}\n',
               good.replace('test: t', 'test: ""'),
               'version: 1\nstacks: []\n')
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'stacks.yaml'
            path.write_text(good)
            self.assertEqual(newproject.load_stacks(path)[0]['id'], 'a')
            for text in bad:
                with self.subTest(text=text):
                    path.write_text(text)
                    with self.assertRaises(ValueError):
                        newproject.load_stacks(path)
