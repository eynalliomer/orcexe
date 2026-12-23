"""Cleanup previews and bounded application in real temporary repositories."""

from contextlib import redirect_stdout
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest import mock

from tests.unit.test_gitutil import GitFixture
from tests.unit.test_worktree import swap_gitfile
from orcexe import clean, cli, ledger, lease, worktree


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

    def command(self, *options, repo=None):
        output = io.StringIO()
        with redirect_stdout(output), mock.patch.object(clean.time, 'time', return_value=self.now):
            code = cli.main(['clean', '--repo', str(repo or self.main), *options])
        return code, output.getvalue()

    def test_cli_dry_run_text_and_json_leave_complete_snapshot_unchanged(self):
        self.make()
        self.state('done', 'accepted')
        self.run_dir('done', 604801)
        self.acquire('stale', ttl=1)
        self.now += 2
        before = self.snapshot()
        code, output = self.command()
        self.assertEqual(code, 0)
        self.assertIn('Dry run', output)
        for kind in ('worktree', 'run_dir', 'lease'):
            self.assertIn(kind, output)
        self.assertEqual(self.snapshot(), before)
        code, output = self.command('--json')
        self.assertEqual(code, 0)
        result = json.loads(output)
        self.assertEqual(result['plan'], self.plan())
        self.assertFalse(result['apply'])
        self.assertEqual(result['removed'], [])
        self.assertEqual(self.snapshot(), before)

    def test_cli_empty_preview_does_not_create_state_and_supports_cwd(self):
        before = self.snapshot()
        with mock.patch.object(clean.Path, 'cwd', return_value=self.main):
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(cli.main(['clean', '--json']), 0)
        self.assertEqual(json.loads(output.getvalue())['plan'], [])
        self.assertEqual(self.snapshot(), before)

    def test_cli_apply_archives_owned_worktree_deletes_only_plan_and_logs_once(self):
        wt = self.make()
        (Path(wt.path) / 'untracked.txt').write_text('recover this')
        self.state('done', 'accepted', 'p')
        old = self.run_dir('done', 604801)
        recent = self.run_dir('recent', 1)
        self.state('recent', 'accepted')
        unknown = self.run_dir('unknown', 604801)
        user = self.main / 'user.txt'
        user.write_text('keep me')
        main_index = (self.main / '.git' / 'index').read_bytes()
        main_head = self.git_run(self.main, 'rev-parse', 'HEAD')
        identifier = self.acquire('stale', 'p', ttl=1)
        self.now += 2
        expected = self.plan()
        with mock.patch.object(worktree, 'remove', wraps=worktree.remove) as remove, \
                mock.patch.object(clean, 'shutil', wraps=clean.shutil) as deletion, \
                mock.patch.object(lease, 'release', wraps=lease.release) as release:
            # Resolve a linked --repo to main before removing that linked tree.
            code, output = self.command('--apply', '--json', repo=wt.path)
        self.assertEqual(code, 0, output)
        self.assertEqual(json.loads(output)['plan'], expected)
        self.assertEqual(json.loads(output)['removed'], expected)
        remove.assert_called_once_with(self.main, wt, archive_root=self.main / '.orcexe' / 'archive')
        deletion.rmtree.assert_called_once_with(old)
        self.assertEqual(release.call_count, 1)
        self.assertEqual(release.call_args.args[1], identifier)
        self.assertFalse(Path(wt.path).exists())
        self.assertFalse(old.exists())
        self.assertEqual(user.read_text(), 'keep me')
        self.assertEqual((self.main / 'tracked.txt').read_text(), 'before\n')
        self.assertTrue(recent.is_dir())
        self.assertTrue(unknown.is_dir())
        self.assertEqual((self.main / '.git' / 'index').read_bytes(), main_index)
        self.assertEqual(self.git_run(self.main, 'rev-parse', 'HEAD'), main_head)
        archives = list((self.main / '.orcexe' / 'archive').glob('p/*'))
        self.assertEqual(len(archives), 1)
        self.assertIn('recover this', (archives[0] / 'worktree.patch').read_text())
        actions = list(self.log.records(event='clean.removed'))
        self.assertEqual([(r['data']['kind'], r['data']['path']) for r in actions],
                         [('worktree', wt.path), ('run_dir', str(old))])
        self.assertEqual([r['data']['lease_id'] for r in self.log.records(event='lease.expired')],
                         [identifier])
        before = ledger.default_path(self.main).read_bytes()
        code, output = self.command('--apply', '--json')
        self.assertEqual(code, 0, output)
        self.assertEqual(json.loads(output)['removed'], [])
        self.assertEqual(ledger.default_path(self.main).read_bytes(), before)
        self.assertFalse((self.main / '.orcexe' / 'do.lock').exists())

    def test_apply_subset_and_duplicate_candidates_never_expand_deletions(self):
        listed = self.run_dir('listed', 604801)
        unlisted = self.run_dir('unlisted', 604801)
        for task in ('listed', 'unlisted'):
            self.state(task, 'accepted')
        candidate = next(i for i in self.plan() if i['path'] == str(listed))
        result = clean.clean_apply(self.main, [candidate, candidate], clock=lambda: self.now)
        self.assertEqual(result['removed'], [candidate])
        self.assertFalse(listed.exists())
        self.assertTrue(unlisted.exists())
        self.assertEqual(len(list(self.log.records(event='clean.removed'))), 1)

    def test_only_listed_expired_lease_is_closed_even_with_same_ids_across_plans(self):
        identifier = self.acquire('stale', 'p', ttl=1)
        same_id = self.acquire('stale', 'q', ttl=1)
        later = self.acquire('later', 'p', ttl=2)
        self.acquire('live', None, ttl=100)
        self.assertEqual(identifier, same_id)
        self.now += 2
        candidates = [i for i in self.plan() if i.get('plan_id') == 'p']
        self.now += 1  # Another lease expires after planning, but is unlisted.
        result = clean.clean_apply(self.main, candidates * 2, clock=lambda: self.now)
        self.assertEqual(result['removed'], candidates)
        expired = list(self.log.records(event='lease.expired'))
        self.assertEqual([(r['data']['lease_id'], r['data'].get('plan_id')) for r in expired],
                         [(identifier, 'p')])
        self.assertEqual({(i['id'], i['plan_id']) for i in self.plan()},
                         {(same_id, 'q'), (later, 'p')})
        self.assertEqual(len(lease.active(self.log, clock=lambda: self.now)), 1)
        self.assertEqual(list(self.log.records(event='clean.removed')), [])

    def test_apply_rechecks_resumed_tasks_and_released_leases(self):
        wt = self.make()
        self.state('done', 'accepted')
        directory = self.run_dir('done', 604801)
        identifier = self.acquire('stale', ttl=1)
        self.now += 2
        candidates = self.plan()
        self.state('done', 'running')
        lease.release(self.log, identifier, clock=lambda: self.now)
        before = self.snapshot()
        result = clean.clean_apply(self.main, candidates, clock=lambda: self.now)
        self.assertEqual(result['removed'], [])
        self.assertEqual(result['skipped'], candidates)
        self.assertTrue(Path(wt.path).is_dir())
        self.assertTrue(directory.is_dir())
        self.assertEqual(self.snapshot(), before)

    def test_apply_rechecks_each_item_and_stops_on_removal_failure(self):
        wt = self.make()
        self.state('done', 'accepted')
        directory = self.run_dir('done', 604801)
        candidates = self.plan()
        def fail(*args, **kwargs):
            raise worktree.WorktreeError('archive failed')
        with mock.patch.object(worktree, 'remove', side_effect=fail):
            code, output = self.command('--apply', '--json')
        self.assertEqual(code, 2)
        self.assertIn('archive failed', json.loads(output)['error'])
        self.assertTrue(Path(wt.path).is_dir())
        self.assertTrue(directory.is_dir())
        self.assertEqual(list(self.log.records(event='clean.removed')), [])
        self.assertFalse((self.main / '.orcexe' / 'do.lock').exists())
        real_remove = worktree.remove
        def resume_after_remove(*args, **kwargs):
            result = real_remove(*args, **kwargs)
            self.state('done', 'running')
            return result
        with mock.patch.object(worktree, 'remove', side_effect=resume_after_remove):
            result = clean.clean_apply(self.main, candidates, clock=lambda: self.now)
        self.assertEqual([i['kind'] for i in result['removed']], ['worktree'])
        self.assertEqual([i['kind'] for i in result['skipped']], ['run_dir'])
        self.assertTrue(directory.is_dir())

    def test_cli_apply_skips_swapped_gitfile_and_continues(self):
        swapped = []
        for kind in ('directory', 'symlink', 'symlink-file', 'other-location'):
            wt = self.make('bad-' + kind)
            self.state(wt.spec.task, 'accepted', 'p')
            swapped.append((wt, swap_gitfile(self, wt, kind)))
        good = self.make('zz-good')
        self.state(good.spec.task, 'accepted', 'p')
        following = self.run_dir('after', 604801)
        self.state(following.name, 'accepted')
        expected = self.plan()
        code, output = self.command('--apply', '--json')
        self.assertEqual(code, 0, output)
        result = json.loads(output)
        self.assertEqual(result['skipped'], [i for i in expected if i.get('path') in
                                            {wt.path for wt, _ in swapped}])
        self.assertEqual({i['path'] for i in result['removed']}, {good.path, str(following)})
        self.assertFalse(Path(good.path).exists())
        self.assertFalse(following.exists())
        for wt, marker in swapped:
            with self.subTest(path=wt.path):
                self.assertTrue(Path(wt.path).is_dir())
                self.assertFalse(marker.exists())
                self.assertNotIn(wt.path, [r['data']['path'] for r in
                                         self.log.records(event='clean.removed')])

    def test_apply_rejects_symlinked_runs_and_forged_paths(self):
        directory = self.run_dir('done', 604801)
        self.state('done', 'accepted')
        candidates = self.plan()
        moved = self.main / 'user-directory'
        directory.rename(moved)
        directory.symlink_to(moved, target_is_directory=True)
        candidates += [dict(kind='run_dir', path=str(self.main), reason='forged'),
                       dict(kind='worktree', path=str(self.main), reason='forged')]
        result = clean.clean_apply(self.main, candidates, clock=lambda: self.now)
        self.assertEqual(result['removed'], [])
        self.assertEqual(result['skipped'], candidates)
        self.assertEqual((moved / 'report.txt').read_text(), 'preserve this report\n')

    def test_apply_refuses_linked_archive_and_invalid_or_locked_repos(self):
        wt = self.make()
        self.state('done', 'accepted')
        archive = self.main / '.orcexe' / 'archive'
        outside = self.directory / 'outside'
        outside.mkdir()
        archive.symlink_to(outside, target_is_directory=True)
        code, output = self.command('--apply', '--json')
        self.assertEqual(code, 0, output)
        self.assertEqual(len(json.loads(output)['skipped']), 1)
        self.assertTrue(Path(wt.path).exists())
        self.assertEqual(list(outside.iterdir()), [])
        lock = self.main / '.orcexe' / 'do.lock'
        from orcexe import do, planrun
        info = do._acquire(lock, 'test', lambda data: None)
        try:
            code, output = self.command('--apply', '--json')
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(output)['error'], 'task_running')
            self.assertTrue(lock.exists())
        finally:
            planrun._release(lock, info)
        code, output = self.command('--json', repo=self.directory)
        self.assertEqual(code, 2)
        self.assertIn('error', json.loads(output))

    def test_cli_apply_checks_ledger_head_before_deleting(self):
        directory = self.run_dir('done', 604801)
        self.state('done', 'accepted')
        # A valid chain with its anchoring ref removed must never authorize deletion.
        self.git_run(self.main, 'update-ref', '-d', ledger.HEAD_REF)
        before = ledger.default_path(self.main).read_bytes()
        code, output = self.command('--apply', '--json')
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(output)['error'], 'ledger_head_mismatch')
        self.assertTrue(directory.is_dir())
        self.assertEqual(ledger.default_path(self.main).read_bytes(), before)
        self.assertFalse((self.main / '.orcexe' / 'do.lock').exists())

    def test_fresh_cli_process_reads_cleanup_events_for_other_commands(self):
        directory = self.run_dir('done', 604801)
        self.state('done', 'accepted')
        code, output = self.command('--apply', '--json')
        self.assertEqual(code, 0, output)
        self.assertFalse(directory.exists())
        environment = dict(self.env, PYTHONPATH=str(Path(clean.__file__).resolve().parents[1]))
        result = subprocess.run([sys.executable, '-m', 'orcexe', 'ledger', 'verify',
                                 '--repo', str(self.main), '--json'],
                                env=environment, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(json.loads(result.stdout)['ok'])
