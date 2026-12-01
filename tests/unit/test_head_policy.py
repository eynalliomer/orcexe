"""Contract head policies over real commits, gates and the integration chain."""

import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests.unit.test_task import TaskFixture, APP, TEST
from tests.unit.test_planning import task as plan_task
from tests.unit.test_risky_lane import RiskyFixture
from tests.unit import test_task_l1
from orcexe import do, fsio, gitutil, isolation, planrun, risky, task, task_gate, task_l1


class HeadPolicyTests(TaskFixture):
    def setUp(self):
        super().setUp()
        self.saved = self.save([plan_task(), plan_task('T2')])
        self.actions.write_text(json.dumps([{'README.md': 'Task change\n'}]))
        self.moved = None

    def commit_on(self, parent, changes):
        index = self.directory / 'commit-index'
        identity = do._resolve_identity(self.main)
        do._git(self.main, 'read-tree', parent or self.head, index=index)
        for name, contents in changes.items():
            if contents is None:
                do._git(self.main, 'update-index', '--force-remove', name, index=index)
                continue
            blob_path = self.directory / 'blob'
            blob_path.write_text(contents)
            _, blob = do._git(self.main, 'hash-object', '-w', str(blob_path))
            do._git(self.main, 'update-index', '--add', '--cacheinfo',
                    '100644', blob.decode().strip(), name, index=index)
        _, tree = do._git(self.main, 'write-tree', index=index)
        parents = ['-p', parent] if parent else []
        _, commit = do._git(self.main, 'commit-tree', tree.decode().strip(), *parents,
                            '-m', 'Other accepted task', identity=identity)
        return commit.decode().strip()

    def move_tip(self, changes=None, parent=None):
        before = planrun.chain_tip(self.main, self.saved)
        self.moved = self.commit_on(before if parent is None else parent,
                                    changes or {'other.txt': 'Other task\n'})
        planrun.advance(self.main, self.saved, self.moved, before)
        self.log().append('task.state', 'T2', dict(plan_id=self.saved['plan_id'],
            reason='accepted', commit=self.moved, **{'from': 'running', 'to': 'accepted'}))
        self.assertEqual(planrun.ensure_chain(self.main, self.saved, self.log()), self.moved)

    def invoke_policy(self, policy='exact', move=False, resume=False, **kwargs):
        real_run, real_wait = task.run_task, planrun.wait
        def run(*args, **options):
            return real_run(*args, **dict(options, head_policy=policy, _resume=resume))
        def wait(threshold, phase, *args, **options):
            real_wait(threshold, phase, *args, **options)
            if phase == 'gate' and move and self.moved is None:
                move() if callable(move) else self.move_tip()
        with mock.patch.object(task, 'run_task', side_effect=run), \
                mock.patch.object(planrun, 'wait', side_effect=wait), \
                mock.patch.object(isolation, 'evidence', return_value='seatbelt'):
            return self.invoke(**kwargs)

    def frozen(self):
        data = list(self.log().records(event='contract.frozen'))[-1]['data']
        return self.main / data['path'], data

    def assert_stale(self, result):
        self.assertEqual((result['state'], result['reason']), ('rejected', 'plan_stale'), result)
        self.assertIsNone(result['land'])
        self.assertEqual(list(self.log().records(event='task.rebased')), [])
        self.assertFalse(any(r['task'] == 'T1' and r['data']['to'] == 'accepted'
                             for r in self.log().records(event='task.state')))

    def test_default_contract_is_exact_and_moved_tip_is_stale(self):
        _, result, _ = self.invoke_policy(move=True)
        self.assert_stale(result)
        path, _ = self.frozen()
        self.assertEqual(json.loads(path.read_text())['head_policy'], 'exact')
        self.assertEqual(planrun.chain_tip(self.main, self.saved), self.moved)

    def test_descendant_worktree_creation_accepts_tip_moved_after_freezing(self):
        real = planrun.ensure_chain
        calls, bases = [], []
        def ensure(*args):
            calls.append(None)
            if len(calls) == 2:
                self.move_tip()
            return real(*args)
        with mock.patch.object(planrun, 'ensure_chain', side_effect=ensure):
            _, result, _ = self.invoke_policy('descendant', before=lambda req:
                bases.append(self.git_run(req.workdir, 'rev-parse', 'HEAD').strip()))
        self.assertEqual(result['state'], 'accepted', result)
        self.assertEqual(bases, [self.moved])
        path, data = self.frozen()
        self.assertEqual(task.read_contract(path, data['contract_sha256'])['head'], self.head)

    def test_exact_worktree_creation_rejects_tip_moved_after_freezing(self):
        real = planrun.ensure_chain
        calls = []
        def ensure(*args):
            calls.append(None)
            if len(calls) == 2:
                self.move_tip()
            return real(*args)
        with mock.patch.object(planrun, 'ensure_chain', side_effect=ensure):
            _, result, _ = self.invoke_policy()
        self.assert_stale(result)
        self.assertEqual(self.requests, [])

    def test_missing_policy_keeps_exact_head_rule(self):
        write = task.safe_write_json
        def legacy(path, value, **kwargs):
            if Path(path).name == 'contract.lite.json':
                value = {k: v for k, v in value.items() if k != 'head_policy'}
            return write(path, value, **kwargs)
        with mock.patch.object(task, 'safe_write_json', side_effect=legacy):
            _, result, _ = self.invoke_policy(move=True)
        self.assert_stale(result)
        path, data = self.frozen()
        self.assertNotIn('head_policy', task.read_contract(path, data['contract_sha256']))

    def test_replay_gates_new_base_and_advances_from_tip_with_linear_history(self):
        real_gate = task.gate_lite.gate
        bases = []
        def gate(**kwargs):
            wt = kwargs['worktree']
            bases.append(wt.base_commit)
            self.assertEqual((Path(wt.path) / 'other.txt').read_text(), 'Other task\n')
            self.assertEqual((Path(wt.path) / 'README.md').read_text(), 'Task change\n')
            return real_gate(**kwargs)
        with mock.patch.object(task.gate_lite, 'gate', side_effect=gate), \
                mock.patch.object(planrun, 'advance', wraps=planrun.advance) as advance:
            _, result, error = self.invoke_policy('descendant', move=True)
        self.assertEqual((result['state'], error), ('accepted', ''), result)
        self.assertEqual(bases, [self.moved])
        tip = planrun.chain_tip(self.main, self.saved)
        self.assertEqual(advance.call_args.args[-1], self.moved)
        self.assertEqual(self.git_run(self.main, 'rev-parse', tip + '^').strip(), self.moved)
        self.assertEqual(self.git_run(self.main, 'rev-parse', tip + '~2').strip(), self.head)
        self.assertEqual(self.git_run(self.main, 'show', tip + ':other.txt'), 'Other task\n')
        self.assertEqual(self.git_run(self.main, 'show', tip + ':README.md'), 'Task change\n')
        self.assertEqual(self.git_run(self.main, 'rev-parse', 'HEAD').strip(), self.head)
        rebased = list(self.log().records(event='task.rebased'))
        self.assertEqual([r['data'] for r in rebased],
                         [dict(plan_id=self.saved['plan_id'], **{'from': self.head, 'to': self.moved})])
        path, data = self.frozen()
        self.assertEqual(task.read_contract(path, data['contract_sha256'])['head'], self.head)
        self.log().verify_head()
        self.assertTrue(self.log().verify()['ok'])
        planrun.ensure_chain(self.main, self.saved, self.log())

    def test_replay_conflict_keeps_chain_and_accepted_records(self):
        expected = []
        def move():
            self.move_tip({'README.md': 'Conflicting other task\n'})
            expected.extend(self.log().records(event='task.state'))
        with mock.patch.object(task.gate_lite, 'gate', wraps=task.gate_lite.gate) as gate:
            _, result, _ = self.invoke_policy('descendant', move=move)
        self.assert_stale(result)
        gate.assert_not_called()
        self.assertEqual(planrun.chain_tip(self.main, self.saved), self.moved)
        self.assertEqual([r for r in self.log().records(event='task.state') if r['data']['to'] == 'accepted'],
                         [r for r in expected if r['data']['to'] == 'accepted'])
        self.assertEqual(self.git_run(self.main, 'for-each-ref', 'refs/orcexe/accepted/'), '')
        self.log().verify_head()

    def test_replay_rechecks_scope_when_tip_renamed_the_task_file(self):
        _, result, _ = self.invoke_policy('descendant', move=lambda:
            self.move_tip({'README.md': None, 'other.txt': 'Example\n'}))
        self.assertEqual((result['state'], result['reason']), ('rejected', 'outside_allow'), result)
        self.assertEqual(planrun.chain_tip(self.main, self.saved), self.moved)
        self.assertIsNone(result['land'])

    def test_non_descendant_tip_is_stale(self):
        _, result, _ = self.invoke_policy('descendant', move=lambda: self.move_tip(parent=False))
        self.assert_stale(result)

    def test_ancestry_error_is_stale(self):
        with mock.patch.object(gitutil, 'is_ancestor', side_effect=gitutil.GitError('unavailable')):
            _, result, _ = self.invoke_policy('descendant', move=True)
        self.assert_stale(result)

    def interrupt(self, policy):
        class Stop:
            def take(self):
                raise planrun.BudgetStop('max_calls')
        real = task.run_task
        with mock.patch.object(task, 'run_task', side_effect=lambda *args, **kw:
                               real(*args, **dict(kw, head_policy=policy, _budget=Stop()))):
            _, result, _ = self.invoke()
        self.assertEqual(result['state'], 'interrupted', result)

    def test_resume_descendant_contract_creates_worktree_at_new_tip(self):
        self.interrupt('descendant')
        path, _ = self.frozen()
        original = path.read_bytes()
        with mock.patch.dict(os.environ, self.env, clear=True):
            self.move_tip()
        bases = []
        _, result, _ = self.invoke_policy(resume=True, before=lambda req:
            bases.append(self.git_run(req.workdir, 'rev-parse', 'HEAD').strip()))
        self.assertEqual(result['state'], 'accepted', result)
        self.assertEqual(bases, [self.moved])
        self.assertEqual(path.read_bytes(), original)

    def test_resume_exact_contract_rejects_moved_tip(self):
        self.interrupt('exact')
        with mock.patch.dict(os.environ, self.env, clear=True):
            self.move_tip()
        _, result, _ = self.invoke_policy(resume=True)
        self.assert_stale(result)
        self.assertEqual(self.requests, [])

    def test_resume_descendant_rejects_non_descendant_tip(self):
        self.interrupt('descendant')
        with mock.patch.dict(os.environ, self.env, clear=True):
            self.move_tip(parent=False)
        _, result, _ = self.invoke_policy(resume=True)
        self.assert_stale(result)
        self.assertEqual(self.requests, [])

    def test_standard_gate_and_l1_use_replayed_base(self):
        self.saved = self.save([plan_task(lane='standard', goal='Return two and update its test',
            files={'allow': ['src/*.py', 'tests/**']}, done=['app returns 2 and its test passes']),
            plan_task('T2')])
        self.actions.write_text(json.dumps([{'src/app.py': APP.replace('1', '2'),
                                            'tests/test_app.py': TEST.replace('1', '2')}]))
        test_task_l1.EvaluatorTests.evaluator(self, [test_task_l1.rubric()])
        real_gate, real_l1 = task_gate.standard_gate, task_l1.evaluate
        def gate(**kwargs):
            self.assertEqual(kwargs['worktree'].base_commit, self.moved)
            self.assertEqual(self.git_run(self.main, 'show', kwargs['observed']['tree'] + ':other.txt'),
                             'Other task\n')
            return real_gate(**kwargs)
        def evaluate(**kwargs):
            self.assertEqual(kwargs['contract']['head'], self.moved)
            return real_l1(**kwargs)
        with mock.patch.object(task_gate, 'standard_gate', side_effect=gate), \
                mock.patch.object(task_l1, 'evaluate', side_effect=evaluate) as l1:
            _, result, _ = self.invoke_policy('descendant', move=True)
        self.assertEqual(result['state'], 'accepted', result)
        self.assertEqual(l1.call_count, 1)
        path, data = self.frozen()
        self.assertEqual(task.read_contract(path, data['contract_sha256'])['head'], self.head)

    def test_editing_frozen_policy_is_tampering(self):
        def edit():
            path, _ = self.frozen()
            value = json.loads(path.read_text())
            value['head_policy'] = 'descendant'
            fsio.atomic_write_json(path, value, mode=0o600)
        _, result, _ = self.invoke_policy(move=edit)
        self.assertEqual(result['reason'], 'contract_tampered', result)

    def test_rebased_event_optional_plan_and_required_commits_verify(self):
        log = self.log()
        log.append('task.rebased', 'T1', {'from': self.head, 'to': self.head})
        log.verify_head()
        self.assertTrue(log.verify()['ok'])
        for data in ({'from': self.head}, {'to': self.head}):
            with self.assertRaises(ValueError):
                log.append('task.rebased', 'T1', data)


class RiskyHeadPolicyTests(RiskyFixture):
    def test_descendant_is_refused_before_contract_freeze_or_executor(self):
        with mock.patch.dict(os.environ, self.env, clear=True):
            result = task.run_task(self.plan_id, 'T1', self.main, head_policy='descendant')
        self.assertEqual(result['reason'], 'contract_tampered', result)
        self.assertEqual(list(self.log().records(event='contract.frozen')), [])
        self.assertFalse(self.counter.exists())
        with self.assertRaisesRegex(ValueError, 'contract_tampered'):
            risky.contract_gate(self.main, self.saved, self.saved['tasks'][0], self.log(),
                                'pending', head_policy='descendant')

    def test_policy_is_approved_and_cannot_change_before_freezing(self):
        proposed = self.propose_and_approve()
        path = self.main / proposed['contract']['path']
        value = json.loads(path.read_text())
        fields = value['fields']
        self.assertIn('head_policy', risky.APPROVAL_FIELDS)
        self.assertEqual(fields['head_policy'], 'exact')
        digest = risky.approval_sha256(fields)
        fields['head_policy'] = 'descendant'
        self.assertNotEqual(risky.approval_sha256(fields), digest)
        with self.assertRaisesRegex(ValueError, 'contract_tampered'):
            risky.frozen_contract(fields, self.head, digest)
        fsio.atomic_write_json(path, value, mode=0o600)
        _, result, _ = self.dispatch()
        self.assertEqual(result['reason'], 'contract_tampered', result)
        self.assertEqual(list(self.log().records(event='contract.frozen')), [])
        self.assertFalse(self.counter.exists())

    def test_policy_is_exact_in_frozen_risky_contract_and_edits_fail_closed(self):
        proposed = self.propose_and_approve()
        fields = json.loads((self.main / proposed['contract']['path']).read_text())['fields']
        contract = risky.frozen_contract(fields, self.head, proposed['contract']['approval_sha256'])
        self.assertEqual(contract['head_policy'], 'exact')
        contract['head_policy'] = 'descendant'
        path = self.directory / 'contract.json'
        fsio.atomic_write_json(path, contract, mode=0o600)
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        with self.assertRaisesRegex(ValueError, 'contract_tampered'):
            task.read_contract(path, digest)


class AncestryTests(TaskFixture):
    def test_git_ancestry_true_false_and_errors(self):
        root = self.head
        (self.main / 'other.txt').write_text('Next commit\n')
        self.git_run(self.main, 'add', 'other.txt')
        self.git_run(self.main, 'commit', '-qm', 'next')
        self.head = self.git_run(self.main, 'rev-parse', 'HEAD').strip()
        with mock.patch.dict(os.environ, self.env, clear=True):
            self.assertTrue(gitutil.is_ancestor(self.main, root, self.head))
            self.assertFalse(gitutil.is_ancestor(self.main, self.head, root))
            with self.assertRaises(gitutil.GitError):
                gitutil.is_ancestor(self.main, '0' * 40, self.head)
        for code, expected in ((0, True), (1, False)):
            with mock.patch.object(gitutil, '_git', return_value=(SimpleNamespace(returncode=code), '')):
                self.assertEqual(gitutil.is_ancestor(self.main, root, self.head), expected)
        with mock.patch.object(gitutil, '_git', return_value=(
                SimpleNamespace(returncode=128, stderr_tail='error'), '')):
            with self.assertRaises(gitutil.GitError):
                gitutil.is_ancestor(self.main, root, self.head)
