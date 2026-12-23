"""Plan and explicitly apply cleanup of owned, inactive task artifacts."""

import json
from pathlib import Path
import re
import shutil
import time
from types import SimpleNamespace

from . import fsio, gitutil, ledger, lease, worktree


ledger._SHAPES.setdefault('clean.removed', dict(kind='text', path='text'))


_FINAL = frozenset(('accepted', 'exhausted', 'rejected', 'gate_passed',
                    'blocked', 'diagnosing', 'deferred'))
_RUN_AGE_S = 7 * 24 * 60 * 60


def clean_plan(main, clock=None):
    """Return candidate dicts with kind, path or id, and reason; change nothing.

    clock() returns epoch seconds, like lease.active's clock. Run directories
    must be immediate, non-symlink children of .orcexe/runs, with an mtime
    strictly more than seven days old. Unknown ownership/state is retained.
    """
    main = Path(main)
    now = (clock or time.time)()
    log = ledger.Ledger(ledger.default_path(main))
    records = list(log.records())
    states, owners, names, branches, runs, pending = {}, {}, {}, {}, {}, {}
    open_runs = {}
    plans = set()

    def name(identifier, key):
        names.setdefault(identifier, set()).add(key)

    for record in records:
        event, task, data = record['event'], record['task'], record['data']
        plan = data.get('plan_id')
        plans.add(plan)
        if event == 'contract.frozen':
            owners[task] = plan
        task_identity = (data.get('plan_id', owners.get(task)), task)
        if event == 'attempt.ended':
            task_identity = runs.get(data['run_id'], task_identity)
        if event == 'task.state':
            states[task_identity] = data['to']
            name(task, task_identity)
        if event == 'contract.frozen':
            path = Path(data['path'])
            if path.parts[:2] == ('.orcexe', 'runs') and len(path.parts) >= 4:
                name(path.parts[2], task_identity)
        if event == 'task.dispatched':
            branches.setdefault(data['branch'], set()).add(task_identity)
        if 'run_id' in data:
            identifier = data['run_id']
            runs[identifier] = task_identity
            name(identifier, task_identity)
            # Executor attempt IDs are <dispatch>-r<number>.
            name(re.sub(r'-r[0-9]+$', '', identifier), task_identity)
        if event == 'attempt.started':
            open_runs[data['run_id']] = task_identity
        elif event == 'attempt.ended':
            open_runs.pop(data['run_id'], None)
        elif event == 'lease.acquired':
            pending[(plan, data['lease_id'])] = record
            name(data['holder'], task_identity)
        elif event in ('lease.released', 'lease.expired'):
            pending.pop((plan, data['lease_id']), None)

    busy = set(open_runs.values())
    for plan in plans:
        for record in lease.active(log, plan_id=plan, clock=lambda: now):
            busy.add((plan, record['task']))

    def finished(keys):
        return bool(keys) and all(states.get(key) in _FINAL and key not in busy
                                  for key in keys)

    candidates = []
    for wt in worktree.list_managed(main):
        # Direct task IDs belong to their plan. Dispatch aliases and explicit
        # branch mappings identify worktrees whose spec uses a dispatch ID.
        keys = {key for key in names.get(wt.spec.task, set())
                if key[1] != wt.spec.task or key[0] in (None, wt.spec.plan)}
        keys |= branches.get(wt.branch, set())
        scoped = (wt.spec.plan, wt.spec.task)
        if scoped in states:
            keys = {scoped}
        if finished(keys):
            candidates.append(dict(kind='worktree', path=wt.path,
                                   reason='Task is final with no live lease or running attempt.'))

    root = main / '.orcexe' / 'runs'
    if root.is_dir() and not root.is_symlink():
        for path in sorted(root.iterdir()):
            if (not path.is_symlink() and path.is_dir()
                    and finished(names.get(path.name, set()))
                    and now - path.stat().st_mtime > _RUN_AGE_S):
                candidates.append(dict(kind='run_dir', path=str(path),
                                       reason='Task is final and run directory is older than 7 days.'))

    for record in pending.values():
        data = record['data']
        if data['expires_s'] < int(now):
            candidates.append(dict(kind='lease', id=data['lease_id'], plan_id=data.get('plan_id'),
                                   reason='Lease expired without a release or expiry record.'))
    return candidates


def _key(item):
    return (item['kind'], item.get('path'), item.get('id'), item.get('plan_id'))


def _unlinked(path):
    """Reject symlinks anywhere between a deletion/archive target and its root."""
    return path.resolve() == path and not path.is_symlink()


@ledger.in_session
def clean_apply(main, candidates, clock=None):
    """Apply only still-eligible listed candidates; return removed and skipped lists.

    The caller serializes lifecycle operations with the command lock. Replanning
    before each action protects tasks that have resumed since the initial plan.
    Filesystem deletion and the ledger append are not a crash-atomic transaction.
    """
    main = Path(main).resolve()
    fsio.require_main_orcexe(main)
    log = ledger.Ledger(ledger.default_path(main))
    if ledger.read_marker(main / '.orcexe')[0]:
        raise ValueError('state_tampered')
    if candidates:
        log.verify_head()
    removed, skipped, seen = [], [], set()
    for item in candidates:
        key = _key(item)
        if key in seen:
            continue
        seen.add(key)
        now = (clock or time.time)()
        if key not in {_key(current) for current in clean_plan(main, clock=lambda: now)}:
            skipped.append(item)
            continue
        if item['kind'] == 'lease':
            # release normally expires *all* stale leases in a plan. Keep its
            # locked state check and event generation, but admit only this ID.
            stored = []

            def selected(callback):
                events = log.transact(lambda records: [
                    event for event in callback(records)
                    if event[0] == 'lease.expired'
                    and event[2]['lease_id'] == item['id']
                    and event[2].get('plan_id') == item.get('plan_id')])
                stored.extend(events)
                return events
            lease.release(SimpleNamespace(transact=selected), item['id'],
                          plan_id=item.get('plan_id'), clock=lambda: now)
            if not stored:
                skipped.append(item)
                continue
        else:
            path = Path(item['path'])
            if not _unlinked(path):
                skipped.append(item)
                continue
            if item['kind'] == 'worktree':
                owned = next((wt for wt in worktree.list_managed(main)
                              if wt.path == str(path)), None)
                archive_root = main / '.orcexe' / 'archive'
                if owned is None or not _unlinked(archive_root / owned.spec.plan):
                    skipped.append(item)
                    continue
                try:
                    worktree.remove(main, owned, archive_root=archive_root)
                except worktree.InvalidWorktreeGitfile:
                    skipped.append(item)
                    continue
            else:
                root = main / '.orcexe' / 'runs'
                if path.parent != root or not path.is_dir():
                    skipped.append(item)
                    continue
                shutil.rmtree(path)
            log.append('clean.removed', 'clean', dict(kind=item['kind'], path=str(path)))
        removed.append(item)
    return dict(removed=removed, skipped=skipped)


def clean_command(args):
    """Preview by default; --apply serializes with other task lifecycle commands."""
    from . import do, planrun

    result = dict(plan=[], removed=[], skipped=[], apply=args.apply)
    lock_path = info = None
    try:
        repo = gitutil.resolve_repo_path(args.repo) if args.repo is not None else Path.cwd().resolve()
        main = Path(gitutil.main_worktree(repo))
        fsio.require_main_orcexe(main)
        if args.apply:
            lock_path = main / '.orcexe' / 'do.lock'
            info = do._acquire(lock_path, 'clean', lambda data: None)
            if info is None:
                raise ValueError('task_running')
        result['plan'] = clean_plan(main)
        if args.apply:
            result.update(clean_apply(main, result['plan']))
    except (OSError, ValueError, gitutil.GitError, worktree.WorktreeError, ledger.LedgerError) as error:
        result['error'] = str(error)
        print(json.dumps(result, ensure_ascii=False) if args.json else 'Clean failed: ' + str(error))
        return 2
    finally:
        if info is not None:
            planrun._release(lock_path, info)
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print('Cleanup plan:' if result['plan'] else 'Nothing to clean.')
        for item in result['plan']:
            print('  {} {}: {}'.format(item['kind'], item.get('path', item.get('id')), item['reason']))
        if args.apply:
            print('Removed: {}; skipped: {}.'.format(len(result['removed']), len(result['skipped'])))
        elif result['plan']:
            print('Dry run; use --apply to clean these items.')
    return 0
