"""Read-only cleanup candidates derived from managed ownership and task history."""

from pathlib import Path
import re
import time

from . import ledger, lease, worktree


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
            candidates.append(dict(kind='lease', id=data['lease_id'],
                                   reason='Lease expired without a release or expiry record.'))
    return candidates
