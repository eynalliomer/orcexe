"""Cleanup planning uses real temporary repos and never mutates their state."""

from datetime import datetime, timezone
import os
from pathlib import Path
from unittest import mock

from tests.unit.test_gitutil import GitFixture
from orcexe import clean, ledger, lease, worktree


class CleanPlanTests(GitFixture):
    def setUp(self):
        super().setUp()
        self.seed()
        environment = mock.patch.dict(os.environ, self.env, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        self.now = 2_000_000
        self.log = ledger.Ledger(ledger.default_path(self.main),
                                 clock=lambda: datetime.fromtimestamp(self.now, timezone.utc))

    def state(self, task, state, plan=None):
        data = {'from': 'running', 'to': state, 'reason': 'test'}
        if plan is not None:
            data['plan_id'] = plan
        self.log.append('task.state', task, data)

    def make(self, task='done', plan='p'):
        return worktree.create(self.main, worktree.Spec(plan, task, 'fake'))

    def run_dir(self, identifier, age):
        path = self.main / '.orcexe' / 'runs' / identifier
        path.mkdir(parents=True)
        (path / 'report.txt').write_text('preserve this report\n')
        os.utime(path, (self.now - age, self.now - age))
        return path

    def acquire(self, task, plan=None, ttl=100, holder='worker'):
        return lease.acquire(self.log, task, ['src/' + task], holder=holder,
                             plan_id=plan, ttl_s=ttl, clock=lambda: self.now)

    def plan(self):
        result = clean.clean_plan(self.main, clock=lambda: self.now)
        for candidate in result:
            self.assertIn(candidate['kind'], ('worktree', 'run_dir', 'lease'))
            self.assertTrue(candidate['reason'].strip())
            self.assertIn('id' if candidate['kind'] == 'lease' else 'path', candidate)
        return result

    def paths(self, kind):
        return {item['path'] for item in self.plan() if item['kind'] == kind}

    def start(self, task, run_id, plan='p'):
        self.log.append('attempt.started', task, dict(
            plan_id=plan, run_id=run_id, attempt=1, tool='fake', model='fake',
            effort='low', contract_sha256='a' * 64))

    def end(self, task, run_id):
        self.log.append('attempt.ended', task, dict(
            run_id=run_id, status='completed', exit_code=0, duration_ms=1,
            usage=dict.fromkeys(('input', 'cached_read', 'cache_write', 'output', 'reasoning')),
            warnings=[]))

    def test_latest_task_state_controls_managed_worktrees(self):
        done = self.make()
        running = self.make('running')
        unknown = self.make('unknown')
        self.state('done', 'running')
        self.state('done', 'accepted')
        self.state('running', 'accepted')
        self.state('running', 'running')
        self.assertEqual(self.paths('worktree'), {done.path})
        self.assertTrue(Path(running.path).is_dir())
        self.assertTrue(Path(unknown.path).is_dir())

    def test_all_final_states_and_nonfinal_states(self):
        wt = self.make()
        for state in ('accepted', 'exhausted', 'rejected', 'gate_passed',
                      'blocked', 'diagnosing', 'deferred'):
            with self.subTest(state=state):
                self.state('done', state)
                self.assertEqual(self.paths('worktree'), {wt.path})
        for state in ('pending', 'running', 'interrupted', 'failed', 'awaiting_approval'):
            with self.subTest(state=state):
                self.state('done', state)
                self.assertEqual(self.paths('worktree'), set())

    def test_live_lease_and_open_attempt_protect_final_task(self):
        wt = self.make()
        self.state('done', 'accepted', 'p')
        identifier = self.acquire('done', 'p')
        self.assertEqual(self.paths('worktree'), set())
        lease.release(self.log, identifier, plan_id='p', clock=lambda: self.now)
        self.assertEqual(self.paths('worktree'), {wt.path})
        self.start('done', 'dispatch-r1')
        self.assertEqual(self.paths('worktree'), set())
        self.end('done', 'dispatch-r1')
        self.assertEqual(self.paths('worktree'), {wt.path})

    def test_same_task_ids_in_different_plans_are_isolated(self):
        done = self.make(plan='p')
        self.make(plan='q')
        self.state('done', 'accepted', 'p')
        self.state('done', 'running', 'q')
        self.acquire('done', 'q')
        self.assertEqual(self.paths('worktree'), {done.path})

    def test_final_state_in_another_plan_does_not_own_unknown_worktree(self):
        done = self.make(plan='p')
        unknown = self.make(plan='q')
        self.state('done', 'accepted', 'p')
        self.assertEqual(self.paths('worktree'), {done.path})
        self.assertTrue(Path(unknown.path).is_dir())

    def test_run_age_uses_injected_clock_and_strict_seven_day_boundary(self):
        paths = {}
        for identifier, age in (('old', 604801), ('boundary', 604800),
                                ('new', 604799), ('future', -1)):
            paths[identifier] = self.run_dir(identifier, age)
            self.state(identifier, 'accepted')
        self.run_dir('running', 604801)
        self.state('running', 'accepted')
        self.state('running', 'running')
        self.run_dir('unknown', 604801)
        self.assertEqual(self.paths('run_dir'), {str(paths['old'])})
        self.now += 1
        self.assertEqual(self.paths('run_dir'), {str(paths['old']), str(paths['boundary'])})

    def test_dispatch_and_run_names_map_to_task_via_ledger(self):
        wt = self.make('dispatch', 'task')
        directory = self.run_dir('dispatch', 604801)
        attempt = self.run_dir('dispatch-r1', 604801)
        self.log.append('contract.frozen', 'T1', dict(
            plan_id='p', contract_sha256='a' * 64, head='b' * 40,
            path='.orcexe/runs/dispatch/contract.lite.json'))
        self.start('T1', 'dispatch-r1')
        self.end('T1', 'dispatch-r1')
        self.state('T1', 'accepted', 'p')
        self.assertEqual(self.paths('worktree'), {wt.path})
        self.assertEqual(self.paths('run_dir'), {str(directory), str(attempt)})
        self.state('T1', 'running', 'p')
        self.assertEqual(self.plan(), [])

    def test_dispatch_branch_maps_legacy_worktree_task_name(self):
        wt = self.make('t1', 'do')
        self.log.append('task.dispatched', 'T1', dict(
            tool='fake', model='fake', effort='low', route_basis='test',
            branch=wt.branch, attempt=1))
        self.end('T1', 'T1-r1')
        directory = self.run_dir('T1-r1', 604801)
        self.state('T1', 'accepted')
        self.assertEqual(self.paths('worktree'), {wt.path})
        self.assertEqual(self.paths('run_dir'), {str(directory)})

    def test_live_lease_and_every_open_attempt_protect_old_run_directory(self):
        directory = self.run_dir('dispatch', 604801)
        identifier = self.acquire('T1', 'p', holder='dispatch')
        self.state('T1', 'accepted', 'p')
        self.assertEqual(self.paths('run_dir'), set())
        lease.release(self.log, identifier, plan_id='p', clock=lambda: self.now)
        self.assertEqual(self.paths('run_dir'), {str(directory)})
        self.start('T1', 'dispatch-r1')
        self.start('T1', 'dispatch-r2')
        self.assertEqual(self.paths('run_dir'), set())
        self.end('T1', 'dispatch-r2')
        self.assertEqual(self.paths('run_dir'), set())
        self.end('T1', 'dispatch-r1')
        self.assertEqual(self.paths('run_dir'), {str(directory)})

    def test_only_unclosed_expired_leases_across_plans_are_candidates(self):
        expected = set()
        for plan in ('p', 'q', None):
            stale = self.acquire('stale', plan, ttl=1)
            expected.add(stale)
            released = self.acquire('released', plan)
            lease.release(self.log, released, plan_id=plan, clock=lambda: self.now)
            expired = self.acquire('expired', plan)
            data = dict(lease_id=expired)
            if plan is not None:
                data['plan_id'] = plan
            self.log.append('lease.expired', 'expired', data)
            self.acquire('live', plan)
        self.now += 2
        candidates = [item for item in self.plan() if item['kind'] == 'lease']
        self.assertEqual({item['id'] for item in candidates}, expected)
        self.assertEqual(len(candidates), 3)
        self.assertEqual(len(list(self.log.records(event='lease.expired'))), 3)

    def test_lease_expiry_equality_is_live_then_becomes_candidate(self):
        wt = self.make()
        self.state('done', 'accepted')
        identifier = self.acquire('done', ttl=1)
        self.now += 1
        self.assertEqual(self.plan(), [])
        self.now += 1
        result = self.plan()
        self.assertEqual({item['id'] for item in result if item['kind'] == 'lease'}, {identifier})
        self.assertEqual({item['path'] for item in result if item['kind'] == 'worktree'}, {wt.path})

    def test_user_files_unmanaged_trees_and_symlinks_are_never_candidates(self):
        wt = self.make()
        self.state('done', 'accepted')
        self.run_dir('done', 604801)
        root = self.main / '.orcexe' / 'runs'
        (root / 'notes.txt').write_text('user notes')
        self.state('notes.txt', 'accepted')
        (root / 'linked').symlink_to(root / 'done', target_is_directory=True)
        self.state('linked', 'accepted')
        neighbor = Path(wt.path).parent / 'user.txt'
        neighbor.write_text('keep me')
        self.state('user.txt', 'accepted')
        unmanaged = Path(wt.path).parent / 'unmanaged-fake'
        self.git_run(self.main, 'worktree', 'add', '--quiet', '-b',
                     'orcexe/p/unmanaged-fake', str(unmanaged))
        self.state('unmanaged', 'accepted')
        self.assertEqual(self.paths('worktree'), {wt.path})
        self.assertEqual(self.paths('run_dir'), {str(root / 'done')})

    def snapshot(self):
        result = {}
        for path in self.directory.rglob('*'):
            info = path.lstat()
            value = (os.readlink(path) if path.is_symlink() else
                     path.read_bytes() if path.is_file() else None)
            result[str(path)] = (info.st_mode, info.st_mtime_ns, value)
        return result

    def test_planning_preserves_all_files_refs_worktrees_and_ledger_bytes(self):
        self.make()
        self.state('done', 'accepted')
        self.run_dir('done', 604801)
        self.acquire('stale', ttl=1)
        self.now += 2
        before = self.snapshot()
        result = self.plan()
        self.assertEqual({item['kind'] for item in result}, {'worktree', 'run_dir', 'lease'})
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.plan(), result)
        self.assertEqual(self.snapshot(), before)

    def test_missing_ledger_and_runs_are_not_created(self):
        self.make()
        before = self.snapshot()
        self.assertEqual(self.plan(), [])
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(ledger.default_path(self.main).exists())
        self.assertFalse((self.main / '.orcexe' / 'runs').exists())

    def test_default_clock_is_seconds_based(self):
        directory = self.run_dir('done', 604801)
        self.state('done', 'accepted')
        with mock.patch.object(clean.time, 'time', return_value=self.now):
            result = clean.clean_plan(str(self.main))
        self.assertEqual([item['path'] for item in result], [str(directory)])
