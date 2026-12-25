"""Offline P1–P3 and approval contract, using only fake CLI wrappers."""
from contextlib import redirect_stderr, redirect_stdout
import copy
import hashlib
import io
import json
import os
import re
from pathlib import Path
import signal
import sys
import unittest
from unittest import mock

from tests.unit.test_gitutil import GitFixture, ROOT
from tests.unit import test_mapping
from tests.unit.test_questions import project, unknown
from orcexe import cli, exitcodes, fsio, mapping, planning, questions, route


def task(identifier='T1', **changes):
    result = dict(id=identifier, goal='Fix the typo in README.md', files={'allow': ['README.md']},
                  done=['The spelling is corrected.'], depends_on=[], lane='fast', size='S', parallel=False)
    result.update(changes)
    return result


def manager(tasks=None):
    return dict(schema='orcexe.manager.plan.v1', tasks=[task()] if tasks is None else tasks)


class PlanChecks(unittest.TestCase):
    def test_plan_cleaner_keeps_ordinary_lines_and_fails_closed_for_split_values(self):
        resolver = mock.Mock(head='head')
        resolver.git.return_value = (0, b'')
        clean = planning._plan_cleaner(resolver)
        label = ''.join(('pass', 'word'))
        value = ''.join(('Example', 'Value', '42'))
        provider = ''.join(('gh', 'p_', 'aB7c' * 9))
        separators = ('\r\n', '\r', '\n', '\v', '\f', '\x1c', '\x1d', '\x1e',
                      '\x85', '\u2028', '\u2029')
        for separator in separators:
            with self.subTest(separator=repr(separator)):
                ordinary = 'First sentence' + separator + 'Second sentence'
                self.assertEqual(clean(ordinary), 'First sentence\nSecond sentence')
                self.assertEqual(clean(clean(ordinary)), clean(ordinary))
                for text in (label + ':' + separator + value,
                             label + '=' + value[:7] + separator + value[7:],
                             provider[:12] + separator + provider[12:]):
                    self.assertEqual(clean(text), '[REDACTED:secret]')
                    self.assertEqual(clean(clean(text)), '[REDACTED:secret]')
        for separator in ('\t', '\x1f'):
            with self.subTest(separator=repr(separator)):
                self.assertEqual(clean('First' + separator + 'second'), 'First second')
                self.assertEqual(clean(provider[:12] + separator + provider[12:]), '[REDACTED:secret]')
        identity = ' '.join(('Casey', 'Example'))
        resolver.git.return_value = (0, identity.encode())
        clean = planning._plan_cleaner(resolver)
        self.assertEqual(clean(identity), '[REDACTED:pii]')
        split_identity = '\n'.join(identity.split())
        self.assertEqual(clean(split_identity), '[REDACTED:secret]')
        self.assertEqual(clean(split_identity), clean(clean(split_identity)))

    def test_clean_tasks_trims_only_glob_controls_and_goal_edge_newlines(self):
        resolver = mock.Mock(head='head')
        resolver.git.return_value = (0, b'')
        clean = planning._plan_cleaner(resolver)
        edges = '\r\n\v\f\x1c\x1d\x1e\x85\u2028\u2029\t\x1f'
        original = task(goal='\nFirst\nSecond\n', done=['First\nSecond'], notes='First\nSecond',
                        files={'allow': [edges + 'README.md' + edges, ' README.md ']})
        cleaned = planning.clean_tasks([copy.deepcopy(original)], clean)
        self.assertEqual(cleaned[0]['goal'], 'First\nSecond')
        self.assertEqual(cleaned[0]['done'], ['First\nSecond'])
        self.assertEqual(cleaned[0]['notes'], 'First\nSecond')
        self.assertEqual(cleaned[0]['files']['allow'], ['README.md', ' README.md '])
        self.assertEqual(planning.clean_tasks(copy.deepcopy(cleaned), clean), cleaned)

    def test_every_p3_violation(self):
        cases = [([task(goal='ㅤ')], 'empty_goal'), ([task(files={'allow': []})], 'empty_allow'),
                 ([task(done=[])], 'empty_done'), ([task(done=[' '])], 'empty_done'),
                 ([task(), task()], 'duplicate_id'), ([task(depends_on=['T2'])], 'unknown_dependency'),
                 ([task(depends_on=['T1'])], 'cycle'), ([task(size='L')], 'size_l'),
                 ([task('T' + str(n)) for n in range(1, 14)], 'too_many_tasks'),
                 ([], 'no_tasks'), ([task(files={'allow': ['../outside']})], 'invalid_glob'),
                 ([task(parallel=True), task('T2', parallel=True)], 'parallel_overlap'),
                 ([task(lane='standard', files={'allow': ['src/app.py']})], 'no_test_path')]
        self.assertEqual({code for _, code in cases}, set(planning.VIOLATION_CODES))
        for tasks, expected in cases:
            with self.subTest(expected=expected):
                parsed = planning.parse_manager(json.dumps(manager(tasks)))
                self.assertIn(expected, [code for code, _ in planning.checks(parsed['tasks'])])
        cycle = [task(depends_on=['T2']), task('T2', depends_on=['T3']), task('T3', depends_on=['T1'])]
        self.assertEqual(planning.checks(cycle), [('cycle', 'T1'), ('cycle', 'T2'), ('cycle', 'T3')])

    def test_test_path_uses_l0_rules_on_literals_and_covered_tracked_files(self):
        cases = [(['src/*.py'], (), True),
                 (['src/*.py', 'tests/**'], (), True),
                 (['src/*.py', 'tests/**'], ('tests/test_app.py',), False),
                 (['src/*.py', 'tests/test_new.py'], (), False),
                 (['src/*.ts', 'src/*.spec.ts'], (), False),
                 (['docs/*.md', 'LICENSE'], (), False),
                 (['src'], ('src/app.py', 'src/app.test.js'), False),
                 (['*'], ('src/test_app.py',), True)]
        for lane in ('standard', 'risky', 'fast'):
            for allowed, tracked, missing in cases:
                with self.subTest(lane=lane, allowed=allowed, tracked=tracked):
                    violations = planning.checks([task(lane=lane, files={'allow': allowed})], tracked=tracked)
                    self.assertEqual(('no_test_path', 'T1') in violations, missing and lane != 'fast')

    def test_strict_schema(self):
        text = json.dumps(manager())
        self.assertEqual(planning.parse_manager(' \n' + text), manager())
        invalid = ['prose ' + text, text + text, 'null', '[]', text + ' tail',
                   text[:-1] + ',"schema":"orcexe.manager.plan.v1"}',
                   ' ' * mapping.OUTPUT_CAP + text]
        for change in ({'extra': 1}, {'schema': 'wrong'}, {'tasks': {}}, {'tasks': [True]}):
            invalid.append(json.dumps(dict(manager(), **change)))
        for key in task():
            changed = task()
            del changed[key]
            invalid.append(json.dumps(manager([changed])))
        for change in ({'id': 'X1'}, {'goal': True}, {'files': []},
                       {'files': {'allow': ['x'], 'deny': []}}, {'done': [1]},
                       {'depends_on': 'T2'}, {'lane': 'any'}, {'lane': {}}, {'size': 'XL'},
                       {'parallel': 1}, {'route': {}}, {'files': {'allow': [1]}}):
            invalid.append(json.dumps(manager([task(**change)])))
        for value in invalid:
            with self.subTest(value=value[:120]), self.assertRaisesRegex(ValueError, 'manager_output_invalid'):
                planning.parse_manager(value)

    def test_field_caps_and_content_free_first_failure(self):
        valid = task(goal='界' * 300, done=['x' * 300] * 8,
                     files={'allow': ['x' * 200]}, notes='n' * 2000)
        self.assertEqual(planning.parse_manager(json.dumps(manager([valid])))['tasks'], [valid])
        for change, detail in [({'goal': 'PRIVATE' + 'x' * 1378}, 'tasks[0].goal too_long (1385 > 300)'),
                               ({'done': ['x' * 301]}, 'tasks[0].done[0] too_long (301 > 300)'),
                               ({'done': ['x'] * 9}, 'tasks[0].done too_many (9 > 8)'),
                               ({'files': {'allow': ['x' * 201]}},
                                'tasks[0].files.allow[0] too_long (201 > 200)'),
                               ({'notes': 'x' * 2001}, 'tasks[0].notes too_long (2001 > 2000)')]:
            with self.subTest(change=detail), self.assertRaises(mapping.ManagerOutputInvalid) as caught:
                planning.parse_manager(json.dumps(manager([task(**change)])))
            self.assertEqual(caught.exception.detail, detail)
            self.assertEqual(str(caught.exception), 'manager_output_invalid')
        with self.assertRaises(mapping.ManagerOutputInvalid) as caught:
            planning.parse_manager(json.dumps(manager([task(goal='x' * 301, notes='x' * 2001)])))
        self.assertEqual(caught.exception.detail, 'tasks[0].goal too_long (301 > 300)')

    def test_brief_forbids_git_history_done_criteria(self):
        brief = planning.build_brief('goal', project(), {'assumptions': []}, [])
        self.assertIn('never require commits, commit messages, branches, pushes or tags', brief)

    def test_plan_brief_defines_lanes_and_keeps_notes_free_of_risky_wording(self):
        brief = planning.build_brief('goal', project(), {'assumptions': []}, [])
        self.assertIn('Lanes: fast = one small edit', brief)
        self.assertIn('Touching a file that stores data is not risky by itself.', brief)
        self.assertIn('do not describe file deletion, cleanup commands, git operations or network calls', brief)

    def test_plan_brief_declares_all_caps_and_optional_notes(self):
        brief = planning.build_brief('goal', project(), {'assumptions': []}, [])
        for expected in ('<=262144 UTF-8 bytes', 'Strings <=4000', 'lists <=100',
                         'one sentence <=300', 'done item <=300', 'done <=8 items',
                         'glob <=200', 'Optional task notes <=2000', 'at most 12 tasks',
                         '<=256 alternatives', '<=4096 total characters', 'no_test_path', 'documentation-only'):
            self.assertIn(expected, brief)

    def test_plan_brief_uses_validator_caps(self):
        with mock.patch.multiple(planning, GOAL_CAP=317, DONE_CAP=9, NOTES_CAP=2017), \
                mock.patch.multiple(mapping, OUTPUT_CAP=262161, TEXT_CAP=4017, LIST_CAP=117, GLOB_CAP=217), \
                mock.patch.multiple(planning.globs, EXPANSION_CAP=273, EXPANDED_TEXT_CAP=4113):
            brief = planning.build_brief('goal', project(), {'assumptions': []}, [])
            for expected in (
                    'Output <={} UTF-8 bytes'.format(mapping.OUTPUT_CAP),
                    'Strings <={} characters'.format(mapping.TEXT_CAP),
                    'lists <={} items'.format(mapping.LIST_CAP),
                    'one sentence <={} characters'.format(planning.GOAL_CAP),
                    'each done item <={} characters'.format(planning.GOAL_CAP),
                    'done <={} items'.format(planning.DONE_CAP),
                    'glob <={} characters'.format(mapping.GLOB_CAP),
                    'Optional task notes <={} characters'.format(planning.NOTES_CAP),
                    '<={} alternatives'.format(planning.globs.EXPANSION_CAP),
                    '<={} total characters'.format(planning.globs.EXPANDED_TEXT_CAP)):
                with self.subTest(expected=expected):
                    self.assertIn(expected, brief)

    def test_manager_accepts_caps_and_rejects_one_over(self):
        cases = [
            (planning.GOAL_CAP, lambda n: task(goal='界' * n), 'goal', 'too_long'),
            (planning.GOAL_CAP, lambda n: task(done=['界' * n]), 'done[0]', 'too_long'),
            (planning.DONE_CAP, lambda n: task(done=['done'] * n), 'done', 'too_many'),
            (planning.NOTES_CAP, lambda n: task(notes='界' * n), 'notes', 'too_long'),
            (mapping.GLOB_CAP, lambda n: task(files={'allow': ['x' * n]}), 'files.allow[0]', 'too_long'),
            (mapping.TEXT_CAP, lambda n: task(id='T' + '1' * (n - 1)), 'id', 'too_long'),
            (mapping.LIST_CAP, lambda n: task(files={'allow': ['x'] * n}), 'files.allow', 'too_many'),
        ]
        for cap, make_task, field, reason in cases:
            with self.subTest(field=field):
                value = manager([make_task(cap)])
                self.assertEqual(planning.parse_manager(json.dumps(value)), value)
                with self.assertRaises(mapping.ManagerOutputInvalid) as caught:
                    planning.parse_manager(json.dumps(manager([make_task(cap + 1)])))
                self.assertEqual(caught.exception.detail,
                                 'tasks[0].{} {} ({} > {})'.format(field, reason, cap + 1, cap))

        value = manager([task(goal='界')])
        text = json.dumps(value, ensure_ascii=False)
        text += ' ' * (mapping.OUTPUT_CAP - len(text.encode('utf-8')))
        self.assertEqual(len(text.encode('utf-8')), mapping.OUTPUT_CAP)
        self.assertEqual(planning.parse_manager(text), value)
        with self.assertRaises(mapping.ManagerOutputInvalid) as caught:
            planning.parse_manager(text + ' ')
        self.assertEqual(caught.exception.detail,
                         'output too_long ({} > {})'.format(mapping.OUTPUT_CAP + 1, mapping.OUTPUT_CAP))

    def test_glob_intersections_include_future_paths(self):
        for left, right, expected in [
            ('src/*.py', 'src/new.py', True), ('src/*.py', 'src/sub/new.py', False),
            ('src/**', 'src/new/deep.py', True), ('**/*.py', 'new.py', True),
            ('src/{app,test}/*.py', 'src/test/f*.py', True),
            ('src/a*.py', 'src/b*.py', False), ('a?.py', 'ab.*', True),
            ('[a-c].py', '[d-z].py', False), ('[!a-c].py', 'z.py', True),
            ('[!a-c].py', 'a.py', False), ('**/x/**', '**/y/**', True),
            ('[!]].py', 'a.py', True), ('[!]].py', '[]].py', False),
            ('a/**/z', 'a/z', True), ('*', '*', True), ('**', 'future/path', True),
            ('a/**/x', 'b/**/x', False), ('a[0-9].py', 'a[5-8].*', True)]:
            with self.subTest(left=left, right=right):
                self.assertEqual(planning.overlaps(left, right), expected)
                self.assertEqual(planning.overlaps(right, left), expected)
        for pattern in ('', '/root', 'a/../b', 'a//b', './x', 'a\\b',
                        'C:/x', 'x\n', '{a,../b}', '{a,b', 'a}', '[x', '[z-a]', 'a**b'):
            with self.subTest(pattern=pattern), self.assertRaises(ValueError):
                planning.expand(pattern)

    def test_unusable_risk_globs_raise_lane_with_auditable_basis(self):
        for section in ('risk_map', 'do_not_touch'):
            for pattern in ('src/{broken', '{a,b}' * 9, '{a,b}' * 8):
                value = project()
                value[section] = [dict(path_glob=pattern, **{'class': 'data'})]
                lane, basis = planning.task_lane(task(files={'allow': ['z' * 200]}), value)
                self.assertEqual(lane, 'risky')
                self.assertIn('cli:risk_glob_unusable:' + pattern, basis)

    def test_excluded_protective_globs_raise_only_on_overlap(self):
        value = project()
        value['do_not_touch'] = [dict(path_glob=p) for p in ('.orcexe/**', 'vendor/**', '.env*')]
        lane, basis = planning.task_lane(task(files={'allow': ['src/cli.py']}, lane='standard'), value)
        self.assertEqual(lane, 'standard')
        self.assertFalse(any('risk_glob_unusable' in b for b in basis))
        for path, pattern in (('.env.example', '.env*'), ('.orcexe/cache.json', '.orcexe/**'),
                              ('vendor/lib.py', 'vendor/**')):
            with self.subTest(path=path):
                lane, basis = planning.task_lane(task(files={'allow': [path]}), value)
                self.assertEqual(lane, 'risky')
                self.assertIn('cli:do_not_touch:' + pattern, basis)

    def test_transitive_dependencies_allow_parallel_overlap(self):
        tasks = [task(parallel=True), task('T2', depends_on=['T1']),
                 task('T3', parallel=True, depends_on=['T2'])]
        self.assertEqual(planning.checks(tasks), [])
        tasks[-1]['depends_on'] = []
        self.assertEqual(planning.checks(tasks), [('parallel_overlap', 'T1')])
        tasks[-1]['files']['allow'] = ['src/new.py']
        self.assertEqual(planning.checks(tasks), [])

    def test_data_area_is_standard_floor_and_not_a_dispatch_risk_path(self):
        import json, tempfile
        from orcexe import risk_areas
        with tempfile.TemporaryDirectory() as raw:
            repo = Path(raw)
            (repo / '.orcexe').mkdir()
            (repo / '.orcexe/project-map.json').write_text(json.dumps(dict(
                risk_map=[dict(path_glob='store.py', **{'class': 'data'}),
                          dict(path_glob='auth.py', **{'class': 'auth'})], do_not_touch=[])))
            lanes = {a.pattern: a.lane for a in risk_areas.repository_areas(repo) if a.pattern in ('store.py', 'auth.py')}
            self.assertEqual(lanes, {'store.py': 'standard', 'auth.py': 'risky'})
            self.assertEqual(risk_areas.touched_paths(repo, ['store.py', 'auth.py']), ['auth.py'])

    def test_lane_raise_never_lower_and_basis(self):
        for manager_lane in planning.LANES:
            for goal, expected in [('Fix the typo in README.md', manager_lane),
                                   ('Implement a helper', max(manager_lane, 'standard', key=planning.LANES.index)),
                                   ('Change authentication', 'risky')]:
                lane, basis = planning.task_lane(task(goal=goal, lane=manager_lane), project())
                self.assertEqual(lane, expected)
                self.assertIn('manager:' + manager_lane, basis)
                self.assertTrue(any(v.startswith('cli:classify:') for v in basis))
        for risk in ('auth', 'payment', 'data', 'migration'):
            p = project()
            p['risk_map'] = [{'path_glob': 'shop/pay.py', 'class': risk}]
            lane, basis = planning.task_lane(task(files={'allow': ['shop/*.py']}), p)
            self.assertEqual(lane, 'standard' if risk == 'data' else 'risky')
            self.assertIn('cli:risk_map:' + risk + ':shop/pay.py', basis)
        p = project()
        p['do_not_touch'] = [{'path_glob': 'README.md'}]
        lane, basis = planning.task_lane(task(), p)
        self.assertEqual(lane, 'risky')
        self.assertIn('cli:do_not_touch:README.md', basis)
        p['do_not_touch'] = []
        p['risk_map'] = [{'path_glob': 'README.md', 'class': 'infra'}]
        self.assertEqual(planning.task_lane(task(), p)[0], 'fast')
        self.assertEqual(planning.task_lane(task(files={'allow': ['src/auth/new.py']}), project())[0], 'risky')

    def test_lane_v2_done_and_notes_raise_with_field_basis(self):
        # T58: every task's lane comes from goal + done + notes (lane.v2, now lane.v3).
        lane, basis = planning.task_lane(task(done=['The spelling is corrected.',
                                                    'The branch is pushed to origin.']), project())
        self.assertEqual(lane, 'risky')
        self.assertIn('cli:done[1]:A8:pushed', basis)
        lane, basis = planning.task_lane(task(notes='Cleanup uses shutil.rmtree(path).'), project())
        self.assertEqual(lane, 'risky')
        self.assertIn('cli:notes:A2:shutil.rmtree', basis)
        lane, basis = planning.task_lane(task(goal='Count fixes in fix_commits'), project())
        self.assertEqual(lane, 'risky')
        self.assertIn('cli:goal:outward_action:commit', basis)
        self.assertEqual(planning.task_lane(task(), project())[0], 'fast')
        self.assertEqual(planning.task_lane(task(notes='Remove the stale draft.'), project())[0], 'standard')

    def test_documented_p3_violations_match_constants(self):
        tables = []
        for path in (ROOT / 'README.md', ROOT / 'plugins/orcexe/skills/orcexe/SKILL.md'):
            table = path.read_text().split('<!-- plan-violation-reasons -->\n')[1].split('<!-- /plan-violation-reasons -->')[0]
            self.assertEqual({code for line in table.splitlines() if line.startswith('| `')
                              for code in re.findall(r'`([^`]+)`', line.split('|')[1])},
                             set(planning.VIOLATION_CODES))
            tables.append(table)
        self.assertEqual(*tables)

    def test_documented_exit_reasons_match_constants(self):
        docs = [ROOT / 'README.md', ROOT / 'plugins/orcexe/skills/orcexe/SKILL.md']
        tables = []
        for path in docs:
            text = path.read_text()
            table = text.split('<!-- plan-exit-reasons -->\n')[1].split('<!-- /plan-exit-reasons -->')[0]
            rows = [line for line in table.splitlines() if line.startswith('| `')]
            actual = {line.split('`')[1]: int(line.split('|')[2].strip()) for line in rows}
            self.assertEqual(actual, planning.EXIT_REASONS)
            tables.append(table)
        self.assertEqual(*tables)


class PlanCLI(GitFixture):
    def setUp(self):
        super().setUp()
        (self.main / 'README.md').write_text('Example\n')
        (self.main / 'src').mkdir()
        (self.main / 'src/app.py').write_text('def run():\n    pass\n')
        self.git_run(self.main, 'add', '.')
        self.git_run(self.main, 'commit', '-qm', 'seed')
        self.head = self.git_run(self.main, 'rev-parse', 'HEAD').strip()
        self.state = self.main / '.orcexe'
        self.value = project(self.head)
        self.write_map()
        self.final = self.directory / 'final-input'
        self.calls = self.directory / 'calls.jsonl'
        self.final.write_text(json.dumps(manager()))
        self.env['ORCEXE_STATE_DIR'] = str(self.home / 'state')
        for tool, executable in (('claude-code', 'claude'), ('codex', 'codex'), ('cursor', 'agent')):
            wrapper = self.directory / ('fake-' + executable)
            settings = dict(ORCEXE_FAKE_FINAL_TEXT_FILE=str(self.final), ORCEXE_FAKE_CALLS=str(self.calls))
            wrapper.write_text('#!' + sys.executable + '\nimport os,sys,runpy\n'
                               'from pathlib import Path\nos.environ.update(' + repr(settings) + ')\n'
                               'if "exec" in sys.argv or "-p" in sys.argv:\n'
                               '    assert (Path.cwd()/"README.md").read_text() == "Example\\n"\n'
                               '    assert not (Path.cwd()/".orcexe").exists()\n'
                               'sys.path.insert(0, ' + repr(str(test_mapping.FAKES)) + ')\n'
                               'runpy.run_path(' + repr(str(test_mapping.FAKES / executable)) + ', run_name="__main__")\n')
            wrapper.chmod(0o700)
            self.env['ORCEXE_BIN_' + tool.upper().replace('-', '_')] = str(wrapper)

    def write_map(self):
        fsio.atomic_write_json(self.state / 'project-map.json', self.value)

    def invoke(self, *options, command='plan', repo=None):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, self.env, clear=True), redirect_stdout(out), redirect_stderr(err):
            code = cli.main([command, '--repo', str(repo or self.main), '--json'] + list(options))
        return code, out.getvalue(), err.getvalue()

    def proposed(self):
        code, out, err = self.invoke('--goal', 'Fix 1 typo in README.md')
        result = json.loads(out)
        # T91: re-proposing an identical goal reuses the saved plan and says so.
        self.assertIn((code, err), ((0, ''), (0, 'already_proposed: ' + result['plan_id'] + '\n')), out)
        return result

    def model_calls(self):
        return [v for v in fsio.read_jsonl(self.calls) if v['model_call']] if self.calls.exists() else []

    def snapshot(self):
        return {name: (self.state / name).read_bytes() if (self.state / name).exists() else None
                for name in ('plan.json', 'plan.md', 'decisions.jsonl', 'project-map.json', 'form.json')}

    def test_second_line_risk_and_multiline_fields_survive_proposal_and_approval(self):
        goal = 'Fix the typo in README.md\nPush the branch to origin'
        done = 'The spelling is corrected\nPush the branch to origin'
        notes = 'Keep the wording\nPush the branch to origin'
        label = ''.join(('pass', 'word'))
        value = ''.join(('Example', 'Value', '42'))
        tasks = [task(goal=goal, done=[done], notes=notes),
                 task('T2', notes=label + ':\n' + value)]
        self.final.write_text(json.dumps(manager(tasks)))
        proposed = self.proposed()
        self.assertEqual(proposed['tasks'][0]['goal'], goal)
        self.assertEqual(proposed['tasks'][0]['done'], [done])
        self.assertEqual(proposed['tasks'][0]['notes'], notes)
        self.assertEqual(proposed['tasks'][1]['notes'], '[REDACTED:secret]')
        self.assertEqual([t['lane'] for t in proposed['tasks']], ['risky', 'risky'])
        for field in ('goal', 'done[0]', 'notes'):
            self.assertIn('cli:' + field + ':A8:push', proposed['tasks'][0]['lane_basis'])
        markdown = (self.state / 'plan.md').read_text()
        self.assertIn(goal.replace('\n', ' '), markdown)
        self.assertIn(done.replace('\n', ' '), markdown)
        self.assertIn(notes.replace('\n', ' '), markdown)
        self.assertNotIn('\nPush the branch', markdown)
        with mock.patch('orcexe.risky.auditor_gaps', return_value={}), \
                mock.patch.object(mapping, 'manager_run') as run:
            code, out, err = self.invoke('--approve', proposed['plan_id'])
            self.assertEqual((code, err), (0, ''), out)
            approved = json.loads(out)
            self.assertEqual(approved['status'], 'approved')
            self.assertEqual(approved['tasks'], proposed['tasks'])
            run.assert_not_called()
        self.assertNotIn('\nPush the branch', (self.state / 'plan.md').read_text())

    def test_goal_over_cleaned_cap_refused_before_questions_or_manager(self):
        cases = [('界' * (mapping.TEXT_CAP + 1), mapping.TEXT_CAP + 1),
                 (' ' * (mapping.TEXT_CAP + 1) + 'fix x', mapping.TEXT_CAP + 6),
                 ('\u3000' * (mapping.TEXT_CAP + 1) + 'fix x', mapping.TEXT_CAP + 6),
                 ('\u00a0' * (mapping.TEXT_CAP + 1) + 'fix x', mapping.TEXT_CAP + 6),
                 (' ' * (mapping.TEXT_CAP + 1), mapping.TEXT_CAP + 1),
                 ('Fixture ' + '界' * (mapping.TEXT_CAP - 10),
                  len('[REDACTED:pii] ') + mapping.TEXT_CAP - 10),
                 ('\u200b' * 20 + '界' * (mapping.TEXT_CAP + 2), mapping.TEXT_CAP + 2)]
        for goal, length in cases:
            with self.subTest(length=length), \
                    mock.patch.object(questions, 'select', wraps=questions.select) as select, \
                    mock.patch.object(route, 'gather_access') as access, \
                    mock.patch.object(mapping, 'manager_run') as run:
                before = self.snapshot()
                result = self.invoke('--goal', goal)
                self.assertEqual(result, (exitcodes.USAGE, '',
                                         'not_seen: questions_invalid\n'
                                         'goal_too_long: {} characters (limit {})\n'.format(
                                             length, mapping.TEXT_CAP)))
                select.assert_not_called()
                access.assert_not_called()
                run.assert_not_called()
                self.assertEqual(self.model_calls(), [])
                self.assertFalse((self.state / 'form.json').exists())
                self.assertFalse((self.state / 'plan.json').exists())
                self.assertEqual(self.snapshot(), before)

    def test_goal_exactly_cleaned_cap_reaches_manager_without_truncation(self):
        prefix = 'Fix 1 typo in README.md '
        plain = prefix + '界' * (mapping.TEXT_CAP - len(prefix))
        cleaned = '[REDACTED:pii] ' + prefix
        cleaned += '界' * (mapping.TEXT_CAP - len(cleaned))
        cases = [(plain, plain),
                 ('\u200b' * 20 + 'Fixture ' + cleaned[len('[REDACTED:pii] '):], cleaned)]
        for count, (goal, expected) in enumerate(cases, 1):
            with self.subTest(count=count):
                code, out, err = self.invoke('--goal', goal)
                self.assertEqual((code, err), (exitcodes.OK, ''), out)
                result = json.loads(out)
                self.assertEqual(result['status'], 'proposed')
                self.assertEqual(len(result['goal']), mapping.TEXT_CAP)
                self.assertEqual(result['goal'], expected)
                self.assertEqual(fsio.read_json(self.state / 'plan.json')['goal'], expected)
                self.assertEqual(len(self.model_calls()), count)
                briefs = [(path / 'brief-source.md').read_text()
                          for path in (self.home / 'state/runs').iterdir()]
                self.assertTrue(any(expected in brief for brief in briefs))

    def test_goal_at_cleaned_cap_is_complete_in_pending_question(self):
        expected = '[REDACTED:pii] ' + '界' * (mapping.TEXT_CAP - len('[REDACTED:pii] '))
        goal = '\u200b' * 20 + 'Fixture ' + expected[len('[REDACTED:pii] '):]
        with mock.patch.object(route, 'gather_access') as access, \
                mock.patch.object(mapping, 'manager_run') as run:
            self.assertEqual(self.invoke('--goal', goal),
                             (exitcodes.USAGE, '', 'not_seen: questions_pending\n'))
        access.assert_not_called()
        run.assert_not_called()
        form = fsio.read_json(self.state / 'form.json')
        self.assertEqual(form['goal'], expected)
        self.assertEqual([item['text'] for item in form['questions']],
                         ['What is the completion criterion for: ' + expected + '?'])
        self.assertFalse((self.state / 'plan.json').exists())

    def test_empty_cleaned_goal_still_refused_before_questions_or_manager(self):
        for goal in ('', ' ', '\u200b' * 20, '\u3000' * mapping.TEXT_CAP):
            with self.subTest(goal=repr(goal[:20])), \
                    mock.patch.object(questions, 'select') as select, \
                    mock.patch.object(mapping, 'manager_run') as run:
                before = self.snapshot()
                self.assertEqual(self.invoke('--goal', goal),
                                 (exitcodes.USAGE, '', 'not_seen: questions_invalid\n'))
                select.assert_not_called()
                run.assert_not_called()
                self.assertEqual(self.snapshot(), before)

    def test_prose_preamble_around_one_json_fence_plans_and_brief_forbids_prose(self):
        self.final.write_text("I've read the brief; here is the plan.\n\n```json\n" +
                              json.dumps(manager(), indent=2) + '\n```\nThat is all.\n')
        result = self.proposed()
        self.assertEqual(result['status'], 'proposed')
        self.assertEqual([t['id'] for t in result['tasks']], ['T1'])
        self.assertEqual(len(self.model_calls()), 1)
        published = ''.join((self.state / name).read_text() for name in ('plan.json', 'plan.md'))
        self.assertNotIn('read the brief', published)
        self.assertNotIn('That is all', published)
        brief = next((self.home / 'state/runs').glob('*/brief-source.md')).read_text()
        self.assertIn('no text before or after it', brief)

    def test_plan_records_classifier_version_bound_by_digest(self):
        from orcexe import classify
        result = self.proposed()
        self.assertEqual(result['classifier'], classify.CLASSIFIER_VERSION)
        self.assertEqual(result['classifier'], 'lane.v3')
        self.assertEqual(fsio.read_json(self.state / 'plan.json')['classifier'], 'lane.v3')
        changed = dict(result, classifier='lane.v2')
        self.assertNotEqual(planning.content_sha256(changed), result['content_sha256'])

    def test_state_dir_inside_repository_is_reported_without_model_call_or_plan(self):
        for inside in (self.main / 'state-inside', self.main / 'deep/er/state', self.main):
            with self.subTest(state=inside.relative_to(self.main).as_posix() or '.'):
                self.env['ORCEXE_STATE_DIR'] = str(inside)
                before = self.snapshot()
                result = self.invoke('--goal', 'Fix 1 typo in README.md')
                self.assertEqual(result, (2, '', 'not_seen: state_dir_in_repository\n'))
                self.assertEqual(self.model_calls(), [])
                self.assertFalse((self.state / 'plan.json').exists())
                self.assertEqual(self.snapshot(), before)
        self.assertFalse((self.main / 'state-inside').exists())
        self.assertFalse((self.main / 'deep').exists())
        self.assertEqual(planning.EXIT_REASONS['state_dir_in_repository'], exitcodes.USAGE)

    def test_manager_tools_are_claude_only_unless_set_in_process(self):
        # Security review 2026-12-11: an environment variable must not widen the plan
        # manager; only route.set_evaluation_manager (eval/manager_entry.py) may.
        captured = []
        real = route.route

        def spy(stage, lane, access, roles, *, constraints=None):
            if stage == 'manager':
                captured.append(list((constraints or {}).get('tools', [])))
            return real(stage, lane, access, roles, constraints=constraints)

        self.env['ORCEXE_MANAGER'] = 'codex/gpt-6.1-sol'
        with mock.patch.object(route, 'route', side_effect=spy):
            self.invoke('--goal', 'Fix 1 typo in README.md')
            route.set_evaluation_manager('codex/gpt-6.1-sol')
            self.addCleanup(route.set_evaluation_manager, None)
            # A new goal: an identical one reuses the saved plan without routing (T91).
            self.invoke('--goal', 'Fix 2 typos in README.md')
        self.assertEqual(captured, [['claude-code'], ['claude-code', 'codex']])

    def test_fake_manager_single_call_and_access_snapshot_routes_and_determinism(self):
        (self.main / 'README.md').write_text('DIRTY')
        gather = route.gather_access
        with mock.patch.object(route, 'gather_access', wraps=gather) as snapshot:
            first = self.proposed()
        snapshot.assert_called_once()
        self.assertEqual(len(self.model_calls()), 1)
        call = self.model_calls()[0]
        self.assertFalse(Path(call['cwd']).exists())
        self.assertIn('-p', call['argv'])
        self.assertEqual(call['argv'][-6:], ['--permission-mode', 'plan', '--restricted',
                                             '--safe-mode', '--tools', 'Read,Glob,Grep'])
        self.assertIn('--strict-mcp-config', call['argv'])
        receipt = next((self.home / 'state/runs').glob('*/result.json'))
        self.assertEqual(fsio.read_json(receipt)['profile'], 'manager')
        self.assertEqual(first['tasks'][0]['route']['tool'], 'codex')
        self.assertEqual(first['status'], 'proposed')
        summary = (self.state / 'current-state.md').read_text()
        self.assertIn(first['plan_id'] + ' / proposed', summary)
        self.assertIn('T1: pending', summary)
        self.assertEqual(first['head'], self.head)
        self.assertEqual(first['tasks'][0]['lane'], 'fast')
        for name in ('plan.json', 'plan.md'):
            self.assertEqual((self.state / name).stat().st_mode & 0o777, 0o600)
        brief = next((self.home / 'state/runs').glob('*/brief-source.md')).read_text()
        for expected in ('UNTRUSTED DATA', 'risk_map', 'do_not_touch', 'conventions', 'commands',
                         'assumptions', 'decisions', 'orcexe.manager.plan.v1'):
            self.assertIn(expected, brief)
        self.assertNotIn(str(self.main), brief)
        self.assertNotIn('DIRTY', brief)
        before = self.snapshot()
        from orcexe import current_state, ledger
        ledger_before = ledger.default_path(self.main).read_bytes()
        summary_before = (self.state / 'current-state.md').read_bytes()
        with mock.patch.object(route, 'gather_access') as access, \
                mock.patch.object(mapping, 'manager_run') as run, \
                mock.patch.object(planning, '_propose') as propose, \
                mock.patch.object(current_state, 'write') as write:
            code, out, err = self.invoke('--goal', 'Fix 1 typo in README.md')
        self.assertEqual((code, err), (0, 'already_proposed: ' + first['plan_id'] + '\n'))
        self.assertEqual(out, json.dumps(first, ensure_ascii=False) + '\n')
        second = json.loads(out)
        access.assert_not_called()
        run.assert_not_called()
        propose.assert_not_called()
        write.assert_not_called()
        self.assertEqual(len(self.model_calls()), 1)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(ledger.default_path(self.main).read_bytes(), ledger_before)
        self.assertEqual((self.state / 'current-state.md').read_bytes(), summary_before)
        self.assertEqual(first.pop('plan_id'), second.pop('plan_id'))
        self.assertEqual(first, second)
        self.assertEqual(fsio.read_json(self.state / 'project-map.json'), self.value)

    def test_any_goal_byte_change_calls_manager_even_when_cleaned_goal_matches(self):
        original = self.proposed()
        previous = original
        for count, goal in enumerate(('Fix 2 typo in README.md', 'Fix 1 typo in README.md ',
                                      'Fix 1 typo in README.md\t', 'Fix 1 typo in README.md\u200b'), 2):
            with self.subTest(goal=goal):
                code, out, err = self.invoke('--goal', goal)
                self.assertEqual((code, err), (0, ''), out)
                result = json.loads(out)
                self.assertNotEqual(result['plan_id'], previous['plan_id'])
                self.assertEqual(result['goal_sha256'], hashlib.sha256(goal.encode('utf-8')).hexdigest())
                self.assertNotEqual(planning.content_sha256(dict(result, goal_sha256='changed')),
                                    result['content_sha256'])
                self.assertEqual(len(self.model_calls()), count)
                if goal.endswith(('\t', '\u200b')):
                    self.assertEqual(result['goal'], original['goal'] + (' ' if goal.endswith('\t') else ''))
                previous = result

    def test_map_byte_changes_call_manager_and_digest_is_bound(self):
        result = self.proposed()
        path = self.state / 'project-map.json'
        for count, change in enumerate(('formatting', 'content'), 2):
            with self.subTest(change=change):
                if change == 'formatting':
                    path.write_bytes(path.read_bytes() + b'\n')
                else:
                    self.value['conventions'].append(dict(rule='Use clear names.', evidence=[]))
                    self.write_map()
                previous = result
                result = self.proposed()
                self.assertNotEqual(result['plan_id'], previous['plan_id'])
                self.assertEqual(result['map_sha256'], hashlib.sha256(path.read_bytes()).hexdigest())
                self.assertNotEqual(planning.content_sha256(dict(result, map_sha256='changed')),
                                    result['content_sha256'])
                self.assertEqual(len(self.model_calls()), count)

    def test_moved_head_with_fresh_map_calls_manager(self):
        original = self.proposed()
        self.git_run(self.main, 'commit', '--allow-empty', '-qm', 'moved')
        self.head = self.git_run(self.main, 'rev-parse', 'HEAD').strip()
        self.value['intake_sha'] = self.head
        self.write_map()
        result = self.proposed()
        self.assertEqual(result['head'], self.head)
        self.assertNotEqual(result['head'], original['head'])
        self.assertNotEqual(result['plan_id'], original['plan_id'])
        self.assertEqual(len(self.model_calls()), 2)

    def test_approved_plan_is_reproposed_through_manager(self):
        from orcexe import ledger
        original = self.proposed()
        self.assertEqual(self.invoke('--approve', original['plan_id'])[0], 0)
        before = ledger.default_path(self.main).read_bytes()
        result = self.proposed()
        self.assertEqual(result, original)
        self.assertEqual(result['status'], 'proposed')
        self.assertNotIn('approval', result)
        self.assertNotEqual(ledger.default_path(self.main).read_bytes(), before)
        self.assertEqual(len(self.model_calls()), 2)

    def test_answering_shared_question_refreshes_assumptions_and_manager_brief(self):
        self.value['risk_map'] = [dict(path_glob='data/*', **{'class': 'data'})]
        self.write_map()
        original = self.proposed()
        self.assertEqual(original['assumptions'][0]['reason'], 'deferred_to_plan')
        code, out, err = self.invoke(command='questions')
        self.assertEqual((code, err), (0, ''), out)
        form = json.loads(out)
        qid = form['questions'][0]['id']
        answer = 'Keep the historical data intact'
        self.assertEqual(self.invoke('--form', form['form_id'], '--text', qid + '=' + answer,
                                     command='answer')[0], 0)
        result = self.proposed()
        self.assertNotEqual(result['plan_id'], original['plan_id'])
        self.assertEqual(result['decisions'], [qid])
        self.assertEqual(result['assumptions'][0]['reason'], 'decided')
        self.assertEqual(result['assumptions'][0]['assumed'], answer)
        self.assertEqual(len(self.model_calls()), 2)
        briefs = [(p / 'brief-source.md').read_text() for p in (self.home / 'state/runs').iterdir()]
        self.assertEqual(sum(answer in brief for brief in briefs), 1)
        code, out, err = self.invoke('--goal', 'Fix 1 typo in README.md')
        self.assertEqual((code, err), (0, 'already_proposed: ' + result['plan_id'] + '\n'))
        self.assertEqual(json.loads(out), result)
        self.assertEqual(len(self.model_calls()), 2)

    def test_changed_saved_assumptions_or_decision_ids_are_not_reused(self):
        original = self.proposed()
        for count, change in enumerate(({'assumptions': [dict(id='old', assumed='old')]},
                                        {'decisions': ['old-question']}), 2):
            with self.subTest(change=change):
                changed = dict(original, **change)
                changed['content_sha256'] = planning.content_sha256(changed)
                changed['plan_id'] = planning.plan_id(changed['content_sha256'])
                (self.state / 'plan.json').resolve().write_text(json.dumps(changed))
                self.assertEqual(self.proposed(), original)
                self.assertEqual(len(self.model_calls()), count)

    def test_classifier_change_allows_fresh_proposal_after_stale_approval(self):
        with mock.patch.object(planning.classify, 'CLASSIFIER_VERSION', 'lane.old'):
            original = self.proposed()
        self.assertIn('not_seen: plan_stale\n', self.invoke('--approve', original['plan_id'])[2])
        result = self.proposed()
        self.assertEqual(result['classifier'], planning.classify.CLASSIFIER_VERSION)
        self.assertNotEqual(result['plan_id'], original['plan_id'])
        self.assertEqual(len(self.model_calls()), 2)
        self.assertEqual(self.invoke('--approve', result['plan_id'])[0], 0)

    def test_supported_lane_changes_refresh_notes_in_both_directions(self):
        original = self.unsupported_plan()
        for count, supported in enumerate((('fast', 'standard'), planning.SUPPORTED_LANES), 2):
            with self.subTest(supported=supported), mock.patch.object(planning, 'SUPPORTED_LANES', supported):
                result = self.proposed()
                self.assertNotEqual(result['plan_id'], original['plan_id'])
                self.assertEqual('lane_note' in result['tasks'][1], 'risky' not in supported)
                self.assertEqual(len(self.model_calls()), count)
                original = result

    def test_changed_deterministic_lane_evidence_is_not_reused(self):
        original = self.proposed()
        for count, change in enumerate(({'lane': 'risky'}, {'lane_basis': ['old']},
                                        {'route': dict(original['tasks'][0]['route'], lane='risky')}), 2):
            with self.subTest(change=change):
                changed = copy.deepcopy(original)
                changed['tasks'][0].update(change)
                changed['content_sha256'] = planning.content_sha256(changed)
                changed['plan_id'] = planning.plan_id(changed['content_sha256'])
                (self.state / 'plan.json').resolve().write_text(json.dumps(changed))
                self.assertEqual(self.proposed(), original)
                self.assertEqual(len(self.model_calls()), count)

    def test_unreadable_or_legacy_plan_is_not_reused(self):
        original = self.proposed()
        target = (self.state / 'plan.json').resolve()
        invalid = [b'{', b'\xff', b'[]', b'{"status":"proposed","status":"proposed"}',
                   json.dumps({k: v for k, v in original.items() if k != 'map_sha256'}).encode(),
                   json.dumps({k: v for k, v in original.items() if k != 'goal_sha256'}).encode()]
        for count, content in enumerate(invalid, 2):
            with self.subTest(content=content[:80]):
                target.write_bytes(content)
                # Test the fallback to a fresh proposal independently of the publisher,
                # which preserves existing files and requires readable UTF-8 there.
                with mock.patch.object(planning, '_propose') as propose:
                    self.assertEqual(self.proposed(), original)
                propose.assert_called_once()
                self.assertEqual(len(self.model_calls()), count)
        read_text = Path.read_text
        def denied(path, *args, **kwargs):
            if path == self.state / 'plan.json':
                raise PermissionError('unreadable plan')
            return read_text(path, *args, **kwargs)
        # Only the optional proposal read fails; the normal proposal path still runs.
        with mock.patch.object(Path, 'read_text', autospec=True, side_effect=denied), \
                mock.patch.object(planning, '_propose') as propose:
            self.assertEqual(self.proposed(), original)
        propose.assert_called_once()
        self.assertEqual(len(self.model_calls()), len(invalid) + 2)


    def test_questions_pending_no_model_or_probes_and_answer_recomputed_for_goal(self):
        with mock.patch.object(route, 'gather_access') as access, mock.patch.object(mapping, 'manager_run') as run:
            code, out, err = self.invoke('--goal', 'Improve things')
        self.assertEqual((code, out, err), (2, '', 'not_seen: questions_pending\n'))
        access.assert_not_called()
        run.assert_not_called()
        form = fsio.read_json(self.state / 'form.json')
        self.assertEqual((self.state / 'form.json').stat().st_mode & 0o777, 0o600)
        qid = form['questions'][0]['id']
        self.assertEqual(self.invoke('--form', form['form_id'], '--text', qid + '=One corrected typo', command='answer')[0], 0)
        code, out, err = self.invoke('--goal', 'Improve things')
        self.assertEqual((code, err), (0, ''))
        self.assertEqual(json.loads(out)['decisions'], [qid])
        self.assertEqual(json.loads(out)['assumptions'][0]['assumed'], 'One corrected typo')
        before = len(self.model_calls())
        self.assertEqual(self.invoke('--goal', 'Different goal')[2], 'not_seen: questions_pending\n')
        self.assertEqual(len(self.model_calls()), before)

    def test_missing_stale_map_without_model(self):
        with mock.patch.object(mapping, 'manager_run') as run:
            (self.state / 'project-map.json').unlink()
            self.assertEqual(self.invoke('--goal', 'tests pass')[2], 'not_seen: map_missing\n')
            self.value['intake_sha'] = 'old'
            self.write_map()
            self.assertEqual(self.invoke('--goal', 'tests pass')[2], 'not_seen: map_stale\n')
        run.assert_not_called()



    def test_real_plan_replayed_with_brace_map_succeeds(self):
        fixture = ROOT / 'tests/fixtures/planning'
        self.value = json.loads((fixture / 'T40c-project-map.json').read_text())
        # Track a realistic package census, not just the map's four risk rows.
        for name in ('cli.py', 'ledger.py', 'redact.py', 'worktree.py', 'gitutil.py', 'trust.py',
                     'envfilter.py', 'adapters/base.py', 'mapping.py', 'planning.py'):
            path = self.main / 'plugins/orcexe/src/orcexe' / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('# fixture\n')
        self.git_run(self.main, 'add', 'plugins')
        self.git_run(self.main, 'commit', '-qm', 'package census')
        self.head = self.git_run(self.main, 'rev-parse', 'HEAD').strip()
        self.value['intake_sha'] = self.head
        self.write_map()
        self.final.write_bytes((fixture / 'T40c-real-plan-final.md').read_bytes())
        expected = json.loads(self.final.read_text())['tasks'][0]
        goal = expected['goal'] + ' so that tests pass'
        code, out, err = self.invoke('--goal', goal, command='questions')
        self.assertEqual((code, err), (0, ''))
        form = json.loads(out)
        self.assertEqual(form['questions'], [])
        self.assertEqual({a['reason'] for a in form['assumptions']}, {'deferred_to_plan'})
        self.assertEqual(len(form['assumptions']), len(self.value['risk_map']) + len(self.value['do_not_touch']))
        self.assertEqual(self.model_calls(), [])
        code, out, err = self.invoke('--goal', goal)
        self.assertEqual((code, err), (0, ''), out)
        result = json.loads(out)
        self.assertEqual(result['status'], 'proposed')
        self.assertEqual(len(result['tasks']), 1)
        self.assertEqual(result['tasks'][0]['lane'], 'standard')
        self.assertEqual(result['tasks'][0]['route']['lane'], 'standard')
        self.assertEqual(result['tasks'][0]['route']['tool'], 'codex')
        self.assertEqual(result['tasks'][0]['notes'], expected['notes'])
        self.assertEqual(len(self.model_calls()), 1)
        self.assertEqual(fsio.read_json(self.state / 'plan.json'), result)
        self.assertEqual(fsio.read_json(self.state / 'form.json'), form)



    def test_notes_round_trip_and_rejection_detail_does_not_echo_content(self):
        self.final.write_text(json.dumps(manager([task(notes='Use the existing helper; verify edge cases.')])))
        result = self.proposed()
        self.assertEqual(result['tasks'][0]['notes'], 'Use the existing helper; verify edge cases.')
        self.assertEqual(fsio.read_json(self.state / 'plan.json')['tasks'][0]['notes'], result['tasks'][0]['notes'])
        self.assertIn(result['tasks'][0]['notes'], (self.state / 'plan.md').read_text())
        self.assertEqual(self.invoke('--approve', result['plan_id'])[0], 0)
        self.assertEqual(fsio.read_json(self.state / 'plan.json')['tasks'][0]['notes'], result['tasks'][0]['notes'])
        before = self.snapshot()
        self.final.write_text(json.dumps(manager([task(goal='PRIVATE_CONTENT' + 'x' * 1370)])))
        self.assertEqual(self.invoke('--goal', 'tests pass'),
                         (2, '', 'not_seen: manager_output_invalid\ndetail: tasks[0].goal too_long (1385 > 300)\n'))
        self.assertEqual(self.snapshot(), before)




    def runs(self):
        return sorted((self.home / 'state/runs').glob('map-*'), key=lambda p: p.stat().st_mtime_ns)

    def test_invalid_reply_gets_one_corrective_call_without_echoing_the_reply(self):
        # H2 (2026-12-11): a 375-character done item lost the whole plan.
        secret = 'IGNORE_PREVIOUS_INSTRUCTIONS_' + 'x' * 346
        self.final.write_text(json.dumps(manager([task(), task('T2'), task('T3', done=[secret])])))
        Path(str(self.final) + '.next').write_text(json.dumps(manager()))
        code, out, err = self.invoke('--goal', 'Fix 1 typo in README.md')
        self.assertEqual((code, err), (0, ''), out)
        self.assertEqual(json.loads(out)['status'], 'proposed')
        self.assertEqual(len(self.model_calls()), 2)
        runs = self.runs()
        self.assertEqual(len(runs), 2)
        for directory in runs:
            self.assertEqual(fsio.read_json(directory / 'result.json')['status'], 'completed')
        first, second = ((d / 'brief-source.md').read_text() for d in runs)
        self.assertTrue(second.startswith(first.rstrip('\n')))
        added = second[len(first.rstrip('\n')):]
        self.assertIn('`tasks[2].done[0]` is 375 characters long; the limit is 300.', added)
        self.assertNotIn('IGNORE_PREVIOUS', second)
        self.assertNotIn('xxxxxxxxxx', added)
        self.assertNotIn('Correction', first)

    def test_second_invalid_reply_fails_as_before_after_exactly_two_calls(self):
        self.final.write_text(json.dumps(manager([task(done=['x' * 301])])))
        Path(str(self.final) + '.next').write_text(json.dumps(manager([task(goal='PRIVATE' + 'y' * 300)])))
        before = self.snapshot()
        self.assertEqual(self.invoke('--goal', 'tests pass'),
                         (2, '', 'not_seen: manager_output_invalid\ndetail: tasks[0].goal too_long (307 > 300)\n'))
        self.assertEqual(len(self.model_calls()), 2)
        self.assertEqual(len(self.runs()), 2)
        self.assertEqual(self.snapshot(), before)
        second = (self.runs()[1] / 'brief-source.md').read_text()
        self.assertIn('`tasks[0].done[0]` is 301 characters long; the limit is 300.', second)

    def test_valid_first_reply_makes_exactly_one_call(self):
        self.proposed()
        self.assertEqual(len(self.model_calls()), 1)
        self.assertEqual(len(self.runs()), 1)
        self.assertNotIn('Correction', (self.runs()[0] / 'brief-source.md').read_text())

    def test_corrective_call_unavailable_reports_manager_unavailable(self):
        self.final.write_text(json.dumps(manager([task(done=['x' * 301])])))
        real = mapping.manager_run
        calls = []

        def second_fails(*args):
            calls.append(args[4])
            if len(calls) == 2:
                raise mapping.ManagerUnavailable('quota')
            return real(*args)

        with mock.patch.object(mapping, 'manager_run', side_effect=second_fails):
            self.assertEqual(self.invoke('--goal', 'tests pass'), (2, '', 'not_seen: manager_unavailable: quota\n'))
        self.assertEqual(len(calls), 2)

    def test_approval_paths_and_no_model(self):
        with mock.patch.object(mapping, 'manager_run') as run:
            self.assertEqual(self.invoke('--approve', 'missing')[2], 'not_seen: plan_missing\n')
            run.assert_not_called()
        result = self.proposed()
        before = self.snapshot()
        with mock.patch.object(route, 'gather_access') as access, mock.patch.object(mapping, 'manager_run') as run:
            self.assertEqual(self.invoke('--approve', 'wrong')[2], 'not_seen: plan_mismatch\n')
            self.assertEqual(self.snapshot(), before)
            code, out, err = self.invoke('--approve', result['plan_id'])
            self.assertEqual((code, err), (0, ''))
            approved = json.loads(out)
            self.assertEqual(approved['status'], 'approved')
            self.assertIn('approved_at', approved)
            access.assert_not_called()
            run.assert_not_called()
            saved = self.snapshot()
            self.assertEqual(self.invoke('--approve', result['plan_id'])[2], 'not_seen: plan_not_proposed\n')
            self.assertEqual(self.snapshot(), saved)
        records = fsio.read_jsonl(self.state / 'decisions.jsonl')
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]['kind'], 'plan_approval')
        self.assertEqual(records[0]['plan_id'], result['plan_id'])
        self.assertEqual(records[0]['schema'], 'orcexe.decision.v1')
        self.assertEqual((self.state / 'decisions.jsonl').stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.invoke('--goal', 'tests pass', command='questions')[0], 0)
        fresh = self.proposed()
        self.git_run(self.main, 'commit', '--allow-empty', '-qm', 'new head')
        saved = self.snapshot()
        self.assertEqual(self.invoke('--approve', fresh['plan_id'])[2], 'not_seen: plan_stale\n')
        self.assertEqual(self.snapshot(), saved)







    def unsupported_plan(self):
        self.final.write_text(json.dumps(manager([
            task(), task('T2', lane='risky'), task('T3', depends_on=['T2'])])))
        return self.proposed()

    # T60: risky is runnable (K18 a); this T59 test keeps lane_not_supported via the K18 (b) fallback.
    @mock.patch.object(planning, 'SUPPORTED_LANES', ('fast', 'standard'))
    def test_unsupported_lane_is_marked_in_json_and_markdown(self):
        result = self.unsupported_plan()
        self.assertEqual([t['lane'] for t in result['tasks']], ['fast', 'risky', 'fast'])
        self.assertEqual([t.get('lane_note') for t in result['tasks']], [None, 'lane_not_supported', None])
        self.assertEqual(result['status'], 'proposed')
        saved = fsio.read_json(self.state / 'plan.json')
        self.assertEqual(saved['tasks'][1]['lane_note'], 'lane_not_supported')
        markdown = (self.state / 'plan.md').read_text()
        row = next(line for line in markdown.splitlines() if line.startswith('| T2 |'))
        self.assertIn('| risky (lane_not_supported) |', row)
        self.assertNotIn('lane_not_supported', next(line for line in markdown.splitlines()
                                                     if line.startswith('| T1 |')))
        # T59 §2.6: the form shows what an approval runs and what it defers (was a refusal note).
        self.assertIn('## Will run after approval\n\nT1 (fast)\n', markdown)
        self.assertIn('## Will be deferred\n\n- T2 (risky): lane_not_supported — lane: risky', markdown)
        self.assertIn('- T3: dependency_deferred (depends on T2)', markdown)
        self.assertIn('Approve: `orcexe plan --approve ' + result['plan_id'] + '`', markdown)
        code, human, error = self.invoke('--goal', 'Fix 1 typo in README.md')
        self.assertEqual((code, error), (0, 'already_proposed: ' + result['plan_id'] + '\n'))
        self.assertEqual(json.loads(human), result)
        self.assertEqual(json.loads(human)['tasks'][1]['lane_note'], 'lane_not_supported')
        plain, error = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, self.env, clear=True), redirect_stdout(plain), redirect_stderr(error):
            self.assertEqual(cli.main(['plan', '--repo', str(self.main), '--goal', 'Fix 1 typo in README.md']), 0)
        self.assertEqual(error.getvalue(), 'already_proposed: ' + result['plan_id'] + '\n')
        self.assertEqual(plain.getvalue(), planning.render(result) + '\n')
        self.assertEqual(len(self.model_calls()), 1)
        self.assertIn('risky (lane_not_supported)', plain.getvalue())
        # A supported-only plan carries no note anywhere.
        self.final.write_text(json.dumps(manager()))
        code, out, error = self.invoke('--goal', 'Fix 2 typos in README.md')
        self.assertEqual((code, error), (0, ''), out)
        plain_plan = json.loads(out)
        self.assertNotIn('lane_note', plain_plan['tasks'][0])
        self.assertNotIn('lane_not_supported', (self.state / 'plan.md').read_text())

    # T60: risky is runnable (K18 a); this T59 test keeps lane_not_supported via the K18 (b) fallback.
    @mock.patch.object(planning, 'SUPPORTED_LANES', ('fast', 'standard'))
    def test_approve_defers_unsupported_lane_and_refuses_only_when_nothing_runs(self):
        # T59 (was: approval refused the whole plan with lane_not_supported).
        from orcexe import ledger, task as task_module
        result = self.unsupported_plan()
        with mock.patch.object(mapping, 'manager_run') as run:
            code, out, error = self.invoke('--approve', result['plan_id'])
            run.assert_not_called()
        self.assertEqual((code, error), (0, ''))
        approved = json.loads(out)
        self.assertEqual((approved['plan_id'], approved['content_sha256']), (result['plan_id'], result['content_sha256']))
        self.assertEqual(approved['approval']['approved'], ['T1'])
        self.assertEqual(approved['approval']['deferred'], [
            dict(id='T2', reason='lane_not_supported', cause=None, evidence='lane: risky (this version runs fast and standard)'),
            dict(id='T3', reason='dependency_deferred', cause='T2', evidence='depends on T2')])
        self.assertIn('Status: approved (1 of 3; 2 deferred)', (self.state / 'plan.md').read_text())
        # Nothing runnable: plan_rejected names every task, writes nothing, plan stays proposed.
        self.final.write_text(json.dumps(manager([task('T1', lane='risky'), task('T2', depends_on=['T1']),
                                                  task('T3', lane='risky')])))
        second = self.proposed()
        before = self.snapshot()
        log_before = ledger.default_path(self.main).read_bytes()
        self.assertEqual(self.invoke('--approve', second['plan_id']), (2, '', 'not_seen: plan_rejected\n'
            'deferred: T1 lane_not_supported (lane: risky (this version runs fast and standard))\n'
            'deferred: T2 dependency_deferred (depends on T1)\n'
            'deferred: T3 lane_not_supported (lane: risky (this version runs fast and standard))\n'))
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(ledger.default_path(self.main).read_bytes(), log_before)
        self.assertEqual(fsio.read_json(self.state / 'plan.json')['status'], 'proposed')
        with mock.patch.object(task_module, 'run_task') as dispatch:
            code, out, error = self.invoke('--run', second['plan_id'])
            dispatch.assert_not_called()
        self.assertEqual(code, 2, (out, error))
        self.assertIn('not_seen: plan_not_approved', error)
        self.assertEqual(self.snapshot(), before)

    # T60: risky is runnable (K18 a); this T59 test keeps lane_not_supported via the K18 (b) fallback.
    @mock.patch.object(planning, 'SUPPORTED_LANES', ('fast', 'standard'))
    def test_lane_note_is_bound_and_legacy_unmarked_plans_still_refuse(self):
        original = self.unsupported_plan()
        for change, expected in [(lambda p: p['tasks'][0].update(lane_note='lane_not_supported'), 'plan_tampered'),
                                 (lambda p: p['tasks'][1].update(lane_note='other'), 'plan_tampered'),
                                 (lambda p: p['tasks'][1].pop('lane_note'), None)]:
            plan = copy.deepcopy(original)
            change(plan)
            plan['content_sha256'] = planning.content_sha256(plan)
            plan['plan_id'] = planning.plan_id(plan['content_sha256'])
            (self.state / 'plan.json').write_text(json.dumps(plan))
            before = self.snapshot()
            code, out, error = self.invoke('--approve', plan['plan_id'])
            if expected is None:
                # T59: an unmarked legacy risky task is still never approved to run; it is deferred.
                self.assertEqual((code, error), (0, ''))
                self.assertEqual([d['id'] for d in json.loads(out)['approval']['deferred']], ['T2', 'T3'])
                continue
            self.assertEqual((code, error.splitlines()[0]), (2, 'not_seen: ' + expected))
            self.assertEqual(self.snapshot(), before)

    def test_signal_uses_map_cleanup(self):
        for sig in (signal.SIGINT, signal.SIGTERM):
            handlers = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)}
            def cancel(*args):
                os.kill(os.getpid(), sig)
            with mock.patch.object(mapping, 'manager_run', side_effect=cancel):
                self.assertEqual(self.invoke('--goal', 'tests pass')[0], 128 + sig)
            self.assertEqual({s: signal.getsignal(s) for s in handlers}, handlers)
            self.assertFalse((self.state / 'plan.json').exists())

    def test_head_movement_refuses_publication(self):
        def move(*args):
            self.git_run(self.main, 'commit', '--allow-empty', '-qm', 'moved')
            return json.dumps(manager()), {}
        with mock.patch.object(mapping, 'manager_run', side_effect=move):
            self.assertEqual(self.invoke('--goal', 'tests pass'), (2, '', 'not_seen: head_moved\n'))
        self.assertFalse((self.state / 'plan.json').exists())


    def test_symlink_guards_preserve_foreign_targets(self):
        foreign = self.directory / 'foreign'
        foreign.write_text('do not change')
        (self.state / 'plan.md').symlink_to(foreign)
        self.assertEqual(self.invoke('--goal', 'tests pass'), (2, '', 'not_seen: output_symlink\n'))
        self.assertEqual(foreign.read_text(), 'do not change')
        self.assertFalse((self.state / 'plan.json').exists())


    def test_reused_publisher_rolls_back_at_each_replace(self):
        old = dict(schema='orcexe.plan.v1', plan_id='old', head=self.head, goal='old goal',
                   status='proposed', decisions=[], assumptions=[], tasks=[])
        new = dict(old, plan_id='new')
        replace = os.replace
        for existing in (False, True):
            for approve in (False, True):
                for fail_at in range(1, 11 + int(approve)):
                    directory = self.directory / ('publish-{}-{}-{}'.format(existing, approve, fail_at))
                    directory.mkdir()
                    if existing:
                        planning.publish(directory, old)
                    if approve:
                        fsio.append_jsonl(directory / 'decisions.jsonl', {'keep': True})
                    names = ['plan.json', 'plan.md', 'decisions.jsonl']
                    before = {name: (directory / name).read_bytes() if (directory / name).exists() else None for name in names}
                    count = 0
                    def fail(source, target):
                        nonlocal count
                        count += 1
                        if count == fail_at:
                            raise OSError('injected')
                        replace(source, target)
                    with self.subTest(existing=existing, approve=approve, fail_at=fail_at):
                        with mock.patch.object(mapping.os, 'replace', side_effect=fail):
                            try:
                                planning.publish(directory, new, {'new': True} if approve else None)
                            except OSError:
                                after = {name: (directory / name).read_bytes() if (directory / name).exists() else None for name in names}
                                self.assertEqual(after, before)
                                continue
                        self.assertGreater(fail_at, count)







