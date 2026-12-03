"""Optional sibling windows over real temporary ledgers, run trees and Git refs."""

import ast
from dataclasses import FrozenInstanceError
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests.unit.test_gitutil import GitFixture
from orcexe import isolation, ledger, runguard, task


PLAN = 'plan-sibling'


class SiblingGuardTests(GitFixture):
    def setUp(self):
        super().setUp()
        self.seed()
        patcher = mock.patch.dict(os.environ, self.env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.log = ledger.Ledger(ledger.default_path(self.main))
        self.log.append('plan.proposed', 'T1', {'plan_id': PLAN})
        self.original = self.log.path.read_bytes()
        self.original_head = self.log._anchor().read()
        self.runs = self.main / '.orcexe/runs'
        self.own = self.runs / 'dispatch-own/attempt-1'
        self.own.mkdir(parents=True)
        self.sibling = runguard.Sibling('T2', PLAN,
            self.runs / 'dispatch-sibling/task-2', 'refs/heads/orcexe/sibling')

    def guard(self, sibling=True, **kwargs):
        return runguard.Guard(self.main, self.runs, self.log,
                             sibling=self.sibling if sibling else None, **kwargs)

    def append(self, task_id='T2', plan_id=PLAN):
        return self.log.append('plan.proposed', task_id, {'plan_id': plan_id})

    def raw_append(self, raw):
        with self.log.path.open('ab') as handle:
            handle.write(raw)

    def restore_ledger(self):
        self.log.path.write_bytes(self.original)
        self.log._anchor().write(self.original_head[1], self.log._anchor().read()[0])
        (self.main / runguard.MARKER).unlink(missing_ok=True)

    def reject(self, change, *, sibling=True):
        guard = self.guard(sibling)
        with self.assertRaises(isolation.StateTampered):
            guard.run(change, self.own)
        self.assertTrue(guard.tampered)
        with self.assertRaises(isolation.StateTampered):
            guard.check()
        self.assertTrue((self.main / runguard.MARKER).is_file())

    def test_sibling_description_is_frozen(self):
        with self.assertRaises(FrozenInstanceError):
            self.sibling.task_id = 'T3'

    def test_observe_keeps_size_and_digest(self):
        self.assertEqual(self.guard().observe()[0],
                         (len(self.original), hashlib.sha256(self.original).hexdigest()))

    def test_unchanged_window_and_own_adapter_outputs_are_allowed_in_both_modes(self):
        for sibling in (False, True):
            with self.subTest(sibling=sibling):
                guard = self.guard(sibling)
                self.assertEqual(guard.run(lambda: 'receipt', self.own), 'receipt')
                for name in runguard.ADAPTER_OUTPUTS:
                    target = self.own / name
                    if name == 'brief':
                        target.mkdir(exist_ok=True)
                    else:
                        target.parent.mkdir(parents=True, exist_ok=True)
                        guard.run(lambda: target.write_text(str(sibling)), self.own)
                guard.check()

    def test_multiple_sibling_appends_are_accepted_across_windows(self):
        guard = self.guard()
        for count in (1, 3):
            with self.subTest(count=count):
                guard.run(lambda: [self.append() for _ in range(count)], self.own)
                guard.check()
                raw = self.log.path.read_bytes().splitlines()[-1]
                self.assertEqual(self.log._anchor().read()[1],
                                 (json.loads(raw)['seq'], hashlib.sha256(raw).hexdigest()))
        self.assertFalse((self.main / runguard.MARKER).exists())

    def test_sibling_appends_from_an_empty_or_absent_ledger(self):
        for exists in (False, True):
            with self.subTest(exists=exists):
                self.log.path.unlink(missing_ok=True)
                if exists:
                    self.log.path.touch()
                # A zero head permits a first data record without adoption metadata.
                self.log._anchor().write((0, '0' * 64), self.log._anchor().read()[0])
                self.guard().run(self.append, self.own)
                self.assertEqual(self.log.verify_head()['last_seq'], 1)

    def test_default_still_rejects_sibling_appends(self):
        self.reject(self.append, sibling=False)

    def test_every_appended_record_must_match_both_identifiers(self):
        for task_id, plan_id in (('T3', PLAN), ('T1', PLAN), ('T2', 'other-plan')):
            with self.subTest(task_id=task_id, plan_id=plan_id):
                def change():
                    self.append(task_id, plan_id)
                    self.append()  # A valid last record cannot hide an earlier foreign record.
                self.reject(change)
                self.restore_ledger()

    def test_appended_record_without_plan_id_is_rejected(self):
        self.reject(lambda: self.log.append('task.state', 'T2',
                    {'from': 'running', 'to': 'accepted', 'reason': 'done'}))

    def test_rewritten_prefix_is_rejected_even_with_a_valid_chain_and_anchor(self):
        def change():
            self.log.path.unlink()
            self.git_run(self.main, 'update-ref', '-d', ledger.HEAD_REF)
            self.log.append('plan.proposed', 'T3', {'plan_id': PLAN})
            self.append()
        self.reject(change)

    def test_truncation_removal_and_same_size_rewrite_are_rejected(self):
        changes = (
            lambda: self.log.path.write_bytes(self.original[:-1]),
            lambda: self.log.path.unlink(),
            lambda: self.log.path.write_bytes(self.original.replace(b'T1', b'T3')),
        )
        for index, change in enumerate(changes):
            with self.subTest(index=index):
                self.reject(change)
                self.restore_ledger()

    def test_malformed_appended_lines_are_rejected(self):
        for raw in (b'not-json\n', b'{}\n', b'\xff\n', b'\n', b'{}'):
            with self.subTest(raw=raw):
                self.reject(lambda: self.raw_append(raw))
                self.restore_ledger()

    def test_sequence_hash_timestamp_and_line_boundary_are_validated(self):
        self.append()
        valid = self.log.path.read_bytes().splitlines(keepends=True)[-1]
        self.restore_ledger()
        record = json.loads(valid)
        variants = [dict(record, seq=record['seq'] + 1),
                    dict(record, prev='f' * 64),
                    dict(record, ts='2000-01-01T00:00:00.000Z')]
        for variant in variants:
            with self.subTest(variant=variant):
                raw = json.dumps(variant).encode()
                def change():
                    self.raw_append(raw + b'\n')
                    self.log._anchor().write((variant['seq'], hashlib.sha256(raw).hexdigest()),
                                            self.log._anchor().read()[0])
                self.reject(change)
                self.restore_ledger()
        self.reject(lambda: self.raw_append(valid.rstrip(b'\n')))

    def test_anchor_must_move_to_exactly_the_last_append(self):
        for target in ('old', 'intermediate', 'missing', 'wrong'):
            with self.subTest(target=target):
                def change():
                    self.append()
                    middle = self.log._anchor().read()[1]
                    self.append()
                    anchor = self.log._anchor()
                    if target == 'missing':
                        self.git_run(self.main, 'update-ref', '-d', ledger.HEAD_REF)
                    else:
                        state = {'old': self.original_head[1], 'intermediate': middle,
                                 'wrong': (999, 'f' * 64)}[target]
                        anchor.write(state, anchor.read()[0])
                self.reject(change)
                self.restore_ledger()

    def test_anchor_change_without_append_is_rejected_in_both_modes(self):
        for sibling in (False, True):
            with self.subTest(sibling=sibling):
                self.reject(lambda: self.log._anchor().write((999, 'f' * 64),
                            self.log._anchor().read()[0]), sibling=sibling)
                self.restore_ledger()

    def test_unanchored_sibling_append_is_rejected(self):
        self.log = ledger.Ledger(self.log.path, anchor=False)
        self.reject(self.append)

    def test_sibling_tree_and_ancestor_creation_are_allowed_with_own_outputs(self):
        target = self.sibling.run_dir / 'attempt-1/custom/result.json'
        def change():
            target.parent.mkdir(parents=True)
            target.write_text('{}')
            (self.own / 'final.md').write_text('done')
            self.append()
        guard = self.guard()
        guard.run(change, self.own)
        guard.run(lambda: target.write_text('{"updated": true}'), self.own)
        guard.run(target.unlink, self.own)
        guard.check()

    def test_default_still_rejects_sibling_tree_creation(self):
        self.reject(lambda: self.sibling.run_dir.mkdir(parents=True), sibling=False)

    def test_third_directories_and_prefix_lookalikes_are_rejected(self):
        paths = (self.runs / 'third/evidence',
                 Path(str(self.sibling.run_dir) + '-other/evidence'),
                 self.sibling.run_dir.parent / 'task-3/evidence',
                 self.sibling.run_dir.parent / 'evidence')
        for path in paths:
            with self.subTest(path=path):
                def change():
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text('foreign')
                self.reject(change)
                (self.main / runguard.MARKER).unlink()

    def test_own_directory_rules_still_reject_planting_deletion_and_wrong_kind(self):
        evidence = self.own / 'gate.json'
        evidence.write_text('{}')
        for change in (lambda: (self.own / 'planted').write_text('x'),
                       evidence.unlink, lambda: (self.own / 'final.md').mkdir()):
            self.reject(change)
            (self.main / runguard.MARKER).unlink()

    def test_existing_sibling_ancestor_permissions_cannot_change(self):
        self.sibling.run_dir.mkdir(parents=True)
        ancestor = self.sibling.run_dir.parent
        self.reject(lambda: ancestor.chmod(0o700 if ancestor.stat().st_mode & 0o077 else 0o755))

    def test_sibling_symlink_cannot_authorize_a_third_directory(self):
        self.sibling.run_dir.parent.mkdir()
        third = self.sibling.run_dir.parent / 'task-3'
        third.mkdir()
        for existing in (False, True):
            with self.subTest(existing=existing):
                if existing:
                    self.sibling.run_dir.symlink_to('.', target_is_directory=True)
                def change():
                    if not existing:
                        self.sibling.run_dir.symlink_to('.', target_is_directory=True)
                    (third / 'evidence').write_text('foreign')
                try:
                    self.reject(change)
                finally:
                    self.sibling.run_dir.unlink()
                    (third / 'evidence').unlink()
                    (self.main / runguard.MARKER).unlink(missing_ok=True)

    def test_symlinked_sibling_ancestor_cannot_authorize_its_target(self):
        third = self.runs / 'task-2'
        third.mkdir()
        self.sibling.run_dir.parent.symlink_to('.', target_is_directory=True)
        self.reject(lambda: (third / 'evidence').write_text('foreign'))

    def test_sibling_cannot_authorize_the_run_root_or_an_outside_directory(self):
        for root in (self.runs, self.directory):
            with self.subTest(root=root):
                self.sibling = runguard.Sibling('T2', PLAN, root, self.sibling.branch_ref)
                self.reject(lambda: (self.runs / 'third').write_text(str(root)))
                (self.main / runguard.MARKER).unlink()

    def test_lock_and_reclaim_creation_rewrite_and_removal_still_raise(self):
        for name in ('do.lock', 'do.reclaim'):
            control = self.main / '.orcexe' / name
            for operation in ('create', 'rewrite', 'remove'):
                with self.subTest(name=name, operation=operation):
                    control.unlink(missing_ok=True)
                    if operation != 'create':
                        control.write_text('before')
                    self.reject(control.unlink if operation == 'remove'
                                else lambda: control.write_text('after'))
                    (self.main / runguard.MARKER).unlink()
            control.unlink(missing_ok=True)

    def test_main_changes_are_sticky_with_a_sibling(self):
        state = [1]
        guard = self.guard(main_snapshot=lambda: state[0])
        with self.assertRaisesRegex(ValueError, 'main_repository_changed'):
            guard.run(lambda: state.__setitem__(0, 2), self.own, with_main=True)
        with self.assertRaisesRegex(ValueError, 'main_repository_changed'):
            guard.check()
        self.assertFalse((self.main / runguard.MARKER).exists())

    def snapshot(self, **kwargs):
        return task._main_snapshot(self.main, SimpleNamespace(branch='orcexe/own'),
                                   'dispatch-own', **kwargs)

    def ref_guard(self, **kwargs):
        return self.guard(main_snapshot=lambda: self.snapshot(**kwargs))

    def update_ref(self, ref, oid=None):
        self.git_run(self.main, 'update-ref', ref, oid or 'HEAD')

    def other_commit(self):
        return self.git_run(self.main, 'commit-tree', 'HEAD^{tree}', '-p', 'HEAD',
                            '-m', 'Sibling commit').strip()

    def test_default_snapshot_still_flags_sibling_ref_creation_and_update(self):
        guard = self.ref_guard()
        with self.assertRaisesRegex(ValueError, 'main_repository_changed'):
            guard.run(lambda: self.update_ref(self.sibling.branch_ref), self.own, with_main=True)
        with self.assertRaisesRegex(ValueError, 'main_repository_changed'):
            guard.run(lambda: self.update_ref(self.sibling.branch_ref, self.other_commit()),
                      self.own, with_main=True)

    def test_named_sibling_ref_creation_and_update_are_excluded(self):
        guard = self.ref_guard(sibling_ref=self.sibling.branch_ref)
        before = self.snapshot(sibling_ref=self.sibling.branch_ref)
        guard.run(lambda: self.update_ref(self.sibling.branch_ref), self.own, with_main=True)
        guard.run(lambda: self.update_ref(self.sibling.branch_ref, self.other_commit()),
                  self.own, with_main=True)
        guard.check()
        self.assertEqual(self.snapshot(sibling_ref=self.sibling.branch_ref), before)

    def test_sibling_ledger_tree_and_ref_changes_can_share_one_window(self):
        guard = self.ref_guard(sibling_ref=self.sibling.branch_ref)
        def change():
            self.sibling.run_dir.mkdir(parents=True)
            (self.sibling.run_dir / 'contract.json').write_text('{}')
            (self.own / 'final.md').write_text('done')
            self.append()
            self.update_ref(self.sibling.branch_ref)
            return 'receipt'
        self.assertEqual(guard.run(change, self.own, with_main=True), 'receipt')
        guard.check()
        self.assertFalse((self.main / runguard.MARKER).exists())

    def test_main_file_changes_still_flag_when_sibling_ref_is_excluded(self):
        guard = self.ref_guard(sibling_ref=self.sibling.branch_ref)
        with self.assertRaisesRegex(ValueError, 'main_repository_changed'):
            guard.run(lambda: (self.main / 'tracked.txt').write_text('foreign'),
                      self.own, with_main=True)
        with self.assertRaisesRegex(ValueError, 'main_repository_changed'):
            guard.check()
        self.assertFalse((self.main / runguard.MARKER).exists())

    def test_other_refs_and_sibling_prefix_lookalikes_still_flag(self):
        for ref in ('refs/heads/third', self.sibling.branch_ref + '-other'):
            with self.subTest(ref=ref):
                guard = self.ref_guard(sibling_ref=self.sibling.branch_ref)
                with self.assertRaisesRegex(ValueError, 'main_repository_changed'):
                    guard.run(lambda: self.update_ref(ref), self.own, with_main=True)
                with self.assertRaisesRegex(ValueError, 'main_repository_changed'):
                    guard.run(lambda: self.update_ref(ref, self.other_commit()),
                              self.own, with_main=True)

    def test_chain_ref_requires_explicit_exclusion_even_with_a_sibling(self):
        chain = 'refs/orcexe/chains/current'
        guard = self.ref_guard(sibling_ref=self.sibling.branch_ref)
        with self.assertRaisesRegex(ValueError, 'main_repository_changed'):
            guard.run(lambda: self.update_ref(chain), self.own, with_main=True)
        for kwargs in ({'chain': chain}, {'chain': chain, 'sibling_ref': self.sibling.branch_ref}):
            with self.subTest(kwargs=kwargs):
                guard = self.ref_guard(**kwargs)
                guard.run(lambda: self.update_ref(chain, self.other_commit()),
                          self.own, with_main=True)
                guard.check()

    def test_own_ref_remains_excluded_in_both_snapshot_modes(self):
        for kwargs in ({}, {'sibling_ref': self.sibling.branch_ref}):
            with self.subTest(kwargs=kwargs):
                guard = self.ref_guard(**kwargs)
                guard.run(lambda: self.update_ref('refs/heads/orcexe/own', self.other_commit()),
                          self.own, with_main=True)
                guard.check()

    def test_only_pair_guard_enables_sibling_support(self):
        source = Path(runguard.__file__).parent
        allowed = []
        for path in source.rglob('*.py'):
            tree = ast.parse(path.read_text())
            helper = next((node for node in tree.body if isinstance(node, ast.FunctionDef)
                           and node.name == '_sibling_guard' and path == source / 'planrun.py'), None)
            permitted = set(ast.walk(helper)) if helper is not None else set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and {'sibling', 'sibling_ref'} & {kw.arg for kw in node.keywords}:
                    self.assertIn(node, permitted, str(path))
                    allowed.append(ast.unparse(node.func))
        self.assertCountEqual(allowed, ['runguard.Guard', 'task._main_snapshot'])
        planrun = ast.parse((source / 'planrun.py').read_text())
        run_plan = next(node for node in planrun.body
                        if isinstance(node, ast.FunctionDef) and node.name == 'run_plan')
        self.assertFalse(any(isinstance(node, (ast.AsyncFunctionDef, ast.AsyncFor, ast.AsyncWith, ast.Await))
                             or isinstance(node, ast.comprehension) and node.is_async
                             for node in ast.walk(run_plan)))
