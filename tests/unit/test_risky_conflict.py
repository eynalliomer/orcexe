"""Allowed task scopes that overlap project do-not-touch areas."""

import copy
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from orcexe import ledger, risky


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

    def gate_inputs(self, allowed):
        task = dict(id='T1', goal='Return two and update its test', lane='risky',
                    files=dict(allow=allowed), done=['app returns 2 and its test passes'],
                    lane_basis=['manager:risky', 'cli:classify:risky'],
                    route=dict(tool='codex', model='gpt-6.1-sol'))
        plan = dict(plan_id='plan-conflict', head='a' * 40, tasks=[task])
        log = ledger.Ledger(ledger.default_path(self.main))
        return plan, task, log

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

    def test_contract_gate_refuses_first_conflict_before_proposal_or_writes(self):
        self.project(['private/**'])
        plan, task, log = self.gate_inputs(['private/z.py', 'public/**', 'private/a.py'])
        path = risky.proposal_path(self.main, plan['plan_id'], task['id'])
        with mock.patch.object(risky, 'proposal_fields', wraps=risky.proposal_fields) as proposal_fields, \
                mock.patch.object(risky, '_auditor_bound', return_value=dict(
                    tool='claude-code', model='claude-opus-5-5')) as auditor_bound:
            with self.assertRaises(ValueError) as caught:
                risky.contract_gate(self.main, plan, task, log, 'pending')
        self.assertEqual(str(caught.exception), 'contract_unapproved')
        self.assertEqual(caught.exception.detail, 'do_not_touch_conflict')
        self.assertEqual(caught.exception.path, 'private/a.py')
        proposal_fields.assert_not_called()
        auditor_bound.assert_not_called()
        self.assertFalse(path.exists())
        self.assertFalse(path.parent.exists())
        self.assertEqual(list(log.records(event='contract.proposed')), [])
        self.assertFalse(ledger.default_path(self.main).exists())

    def test_contract_gate_without_conflict_still_proposes_unapproved(self):
        self.project(['private/**'])
        plan, task, log = self.gate_inputs(['src/*.py', 'tests/**'])
        auditor = dict(tool='claude-code', model='claude-opus-5-5')
        with mock.patch.object(risky, '_auditor_bound', return_value=auditor):
            result = risky.contract_gate(self.main, plan, task, log, 'pending')
        self.assertEqual(result['status'], 'unapproved')
        path = risky.proposal_path(self.main, plan['plan_id'], task['id'])
        proposal = json.loads(path.read_text(encoding='utf-8'))
        self.assertEqual(proposal['schema'], risky.PROPOSAL_SCHEMA)
        self.assertEqual(proposal['fields'], result['fields'])
        self.assertEqual(proposal['fields']['auditor'], auditor)
        self.assertEqual(proposal['approval_sha256'], result['approval_sha256'])
        self.assertEqual(risky.approval_sha256(proposal['fields']), result['approval_sha256'])
        records = list(log.records(event='contract.proposed'))
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]['task'], task['id'])
        self.assertEqual(records[0]['data'], dict(plan_id=plan['plan_id'],
                                                approval_sha256=result['approval_sha256'],
                                                path=path.relative_to(self.main).as_posix()))

    def test_contract_gate_checks_head_policy_before_conflicts(self):
        self.project(['private/**'])
        plan, task, log = self.gate_inputs(['private/**'])
        with mock.patch.object(risky, 'do_not_touch_conflicts') as conflicts:
            with self.assertRaisesRegex(ValueError, '^contract_tampered$'):
                risky.contract_gate(self.main, plan, task, log, 'pending', head_policy='other')
        conflicts.assert_not_called()
        self.assertFalse(risky.proposal_path(self.main, plan['plan_id'], task['id']).exists())
        self.assertEqual(list(log.records()), [])
