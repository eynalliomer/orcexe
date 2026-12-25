"""Approved-plan execution with ordered acceptance and ledger-derived status."""

from contextlib import ExitStack
import json
import math
import multiprocessing
from multiprocessing.connection import wait as wait_connections
import os
from pathlib import Path
import shlex
import signal
import sys
import threading
import time
import weakref
from types import SimpleNamespace

from orcexe import do, fsio, gitutil, globs, intake, isolation, lease, ledger, redact, runguard
from orcexe.task_events import _OptionalShape


ledger._SHAPES.setdefault('plan.paired', _OptionalShape(dict(paired_with='text'), plan_id='text'))
ledger._SHAPES.setdefault('plan.parallel_unavailable', _OptionalShape(dict(reason='text'), plan_id='text'))
ledger._SHAPES.setdefault('plan.tampered', _OptionalShape(dict(detail='text'), plan_id='text'))


FINAL = frozenset(('accepted', 'exhausted', 'rejected', 'gate_passed', 'blocked', 'diagnosing'))
UNFINISHED = frozenset(('interrupted', 'running', 'contract.frozen'))
# T60 (T57 §3.6): parked, not final: a risky task waiting for the user's contract approval.
PARKED = frozenset(('awaiting_approval',))
EXIT_REASONS = {'completed': 0, 'partial': 1, 'interrupted': 130,
                'dependency_failed': 1, 'lane_not_supported': 1,
                'run_interrupted': 2, 'task_running': 2, 'internal_error': 70,
                'ledger_corrupt': 2, 'ledger_head_mismatch': 2}


def load_threshold(load_max=None):
    """Default to 5; explicit 0 disables waiting, and an invalid env value means 5."""
    value = os.environ.get('ORCEXE_LOAD_MAX') if load_max is None else load_max
    if value is None:
        return 5.0
    try:
        threshold = float(value)
        if math.isfinite(threshold) and threshold >= 0:
            return threshold
    except (TypeError, ValueError):
        pass
    return 5.0


_LAZY_LOADAVG = object()
_PROBE_UNAVAILABLE_SEEN = weakref.WeakKeyDictionary()


def wait(threshold, phase, log, task_id, plan_id=None, *, loadavg=_LAZY_LOADAVG,
         sleep=None, clock=None, poll_s=60, cap_s=1800):
    """Wait at most cap_s for the 15-minute load; record waits or missing probes.

    Hooks are resolved only when enabled. Explicit loadavg=None models platforms
    without getloadavg. The caller's _load_probe mapping supplies these hooks.
    Missing probes are recorded once per log, task, plan and phase when the log
    supports weak references, without consulting sleep or clock.
    """
    if threshold <= 0:
        return
    if loadavg is _LAZY_LOADAVG:
        loadavg = getattr(os, 'getloadavg', None)
    if loadavg is None:
        marker = (task_id, plan_id, phase)
        try:
            seen = _PROBE_UNAVAILABLE_SEEN.setdefault(log, set())
        except TypeError:
            seen = None
        if seen is None or marker not in seen:
            data = dict(phase=phase)
            if plan_id is not None:
                data['plan_id'] = plan_id
            log.append('load_probe_unavailable', task_id, data)
            if seen is not None:
                seen.add(marker)
        return
    sleep = time.sleep if sleep is None else sleep
    clock = time.monotonic if clock is None else clock
    load = loadavg()[2]
    if load < threshold:
        return
    started = clock()
    waited = False
    try:
        while load >= threshold:
            remaining = cap_s - max(0, clock() - started)
            if remaining <= 0:
                break
            waited = True
            sleep(min(poll_s, remaining))
            if clock() - started >= cap_s:
                break
            next_load = loadavg()[2]
            if next_load < threshold:
                break
            load = next_load
    finally:
        if waited:
            data = dict(phase=phase, load='%.2f' % load, threshold='%g' % threshold,
                        waited_s=max(0, int(clock() - started)))
            if plan_id is not None:
                data['plan_id'] = plan_id
            log.append('load_wait', task_id, data)


class BudgetStop(Exception):
    """T61: the plan run's budget refuses the next model call (reason max_calls|max_minutes)."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class Budget:
    """T61: calls the orchestrator starts in one ``plan --run`` and its wall clock.

    Every model call is counted when it starts (executor, each L1 candidate, each auditor
    call; failed, unavailable and invalid ones included). A call that would make the count
    exceed ``max_calls``, or any call after ``max_minutes`` of wall-clock time since the run
    began, is refused: nothing new starts. A resumed run gets a fresh budget.
    """

    def __init__(self, max_calls=None, max_minutes=None, clock=time.monotonic):
        self.max_calls, self.max_minutes, self.clock = max_calls, max_minutes, clock
        self.calls, self.reason, self.started = 0, None, clock()

    def elapsed_ms(self):
        return max(0, int((self.clock() - self.started) * 1000))

    def refusal(self):
        """The reason the next call would be refused, or None."""
        if self.max_calls is not None and self.calls + 1 > self.max_calls:
            return 'max_calls'
        if self.max_minutes is not None and self.clock() - self.started > self.max_minutes * 60:
            return 'max_minutes'
        return None

    def take(self):
        reason = self.refusal()
        if reason is not None:
            self.reason = reason
            raise BudgetStop(reason)
        self.calls += 1

    def event(self, plan_id):
        return dict(plan_id=plan_id, max_calls=self.max_calls, calls=self.calls,
                    max_minutes=None if self.max_minutes is None else repr(float(self.max_minutes)),
                    elapsed_ms=self.elapsed_ms(), reason=self.reason)


def task_records(plan, log):
    """Project CLI records only, scoped to this plan and latest frozen contract."""
    identifier = plan['plan_id']
    result = {t['id']: dict(task_id=t['id'], state='pending', reason=None,
                           attempts=0, contract=None, l1_basis=None, l1_pass=None,
                           proposal=None, audit_pass=None, auditor=None,
                           attempt_run_id=None, gate_failure=None) for t in plan['tasks']}
    owners = {}
    for record in log.records():
        key, event, data = record['task'], record['event'], record['data']
        if event == 'contract.frozen':
            owners[key] = data['plan_id']
        if key not in result or data.get('plan_id', owners.get(key, identifier)) != identifier:
            continue
        item = result[key]
        if event == 'contract.frozen':
            item.update(state='contract.frozen', reason=None, attempts=0, contract=data,
                        l1_basis=None, l1_pass=None, proposal=None, auditor=None,
                        attempt_run_id=None, gate_failure=None)
        elif event == 'contract.proposed':
            item['proposal'] = data['approval_sha256']
        elif event == 'attempt.started':
            item.update(state='running', reason=None, attempts=data['attempt'], l1_pass=None, audit_pass=None,
                        attempt_run_id=data['run_id'], gate_failure=None)
        elif event in ('gate.failed', 'gate.passed') and data['run_id'] == item['attempt_run_id']:
            item['gate_failure'] = data['reason'] if event == 'gate.failed' else None
        elif event == 'audit.started':
            item['audit_pass'] = dict(model=data['model'], same_model_as_l1=data.get('same_model_as_l1') is True)
        elif event == 'audit.verdict':
            if data.get('verdict') != 'pass':
                item['audit_pass'] = None
        elif event == 'l1.verdict':
            # The passing verdict (asked or reused) of the attempt that is accepted next.
            passed = (data.get('reason') is None and data['criteria']
                      and all(c.endswith(':pass') for c in data['criteria']))
            item['l1_pass'] = (data.get('basis') if data.get('basis') in L1_BASES[:3] else 'unknown') if passed else None
        elif event == 'task.state':
            item.update(state=data['to'], reason=data['reason'],
                        l1_basis=(item['l1_pass'] or 'none') if data['to'] == 'accepted' else None,
                        auditor=item['audit_pass'] if data['to'] == 'accepted' else None)
    # T59: the latest decision, not the ledger, says which tasks are deferred.
    for key, entry in deferred_tasks(plan).items():
        if key in result and result[key]['state'] == 'pending':
            result[key].update(state='deferred', reason=entry.get('reason'))
    for key, item in result.items():
        if item['state'] == 'deferred' and key not in deferred_tasks(plan):
            item.update(state='pending', reason=None)
    return result


def deferred_tasks(plan):
    """{id: entry} of the latest decision's deferred list (empty for an unapproved plan)."""
    approval = plan.get('approval')
    if plan.get('status') != 'approved' or not isinstance(approval, dict) or not isinstance(approval.get('deferred'), list):
        return {}
    return {d['id']: d for d in approval['deferred'] if isinstance(d, dict) and isinstance(d.get('id'), str)}


# Strongest first. 'unknown': a passing verdict recorded before T51 (no basis);
# 'none': accepted without any L1 verdict (fast lane). Neither is ever cross_family.
L1_BASES = ('cross_family', 'cursor_read_only', 'same_family', 'unknown', 'none')


def l1_basis(plan, records, extra=None):
    """Per accepted task basis behind the chain, and the weakest of them."""
    tasks = [dict(task_id=t['id'], basis=records[t['id']]['l1_basis']) for t in plan['tasks']
             if records[t['id']]['state'] == 'accepted']
    if extra is not None:
        tasks.append(dict(task_id=extra[0], basis=extra[1] if extra[1] in L1_BASES else 'none'))
    weakest = max((t['basis'] for t in tasks), key=L1_BASES.index, default=None)
    return dict(tasks=tasks, weakest=weakest)


def chain_ref(plan):
    return 'refs/orcexe/plans/' + plan['plan_id']


def chain_tip(main, plan):
    _, output = do._git(main, 'for-each-ref', '--format=%(refname) %(objectname) %(symref)', chain_ref(plan))
    for line in output.decode().splitlines():
        ref, tip, symbolic = line.split(' ', 2)
        if ref == chain_ref(plan):
            if symbolic:
                raise ValueError('state_corrupt')
            return tip
    return None


def ensure_chain(main, plan, log):
    """Create only under the dispatch lock; bind the tip to CLI acceptance records."""
    expected = plan['head']
    for record in log.records(event='task.state'):
        data = record['data']
        if data.get('plan_id') == plan['plan_id'] and data['to'] == 'accepted' and data.get('commit'):
            expected = data['commit']
    tip = chain_tip(main, plan)
    if tip is None:
        if expected != plan['head']:
            raise ValueError('state_corrupt')
        do._git(main, 'update-ref', chain_ref(plan), expected, '0' * len(expected))
    elif tip != expected:
        raise ValueError('state_corrupt')
    return expected


def advance(main, plan, commit, base):
    # Compare-and-swap refuses interference without moving HEAD or any branch.
    do._git(main, 'update-ref', chain_ref(plan), commit, base)


def land(main, plan, log):
    tip = chain_tip(main, plan)
    if tip is None or tip == plan['head']:
        return None
    action = 'merge --ff-only ' if gitutil.head(main) == plan['head'] else 'cherry-pick '
    ref = chain_ref(plan)
    form = dict(ref=ref, command='git -C ' + shlex.quote(str(main)) + ' ' + action + shlex.quote(ref),
                l1_basis=l1_basis(plan, task_records(plan, log)))
    records = task_records(plan, log)
    same = [key + ' (' + item['auditor']['model'] + ')' for key, item in records.items()
            if item['state'] == 'accepted' and item['auditor'] and item['auditor']['same_model_as_l1']]
    if same:
        # Decision 027 Ş3: no other eligible cross-family model, so the auditor was the L1 model.
        form['same_model_as_l1'] = same
    parked = deferred_tasks(plan)
    deferred = [t['id'] for t in plan['tasks'] if t['id'] in parked]
    if deferred:
        # T59 / decision 027 Ş4: landing moves HEAD, so these can never be opened for this plan.
        form['deferred'] = deferred
    return form


def resumable_timeout(main, item):
    """Only the current attempt's timeout can reopen a task's frozen budget."""
    if (item['gate_failure'] != 'timeout' or item['contract'] is None
            or item['state'] not in UNFINISHED | {'gate.failed', 'rejected'}
            or (item['state'] == 'rejected' and item['reason'] != 'timeout')):
        return False
    from orcexe import task
    saved = item['contract']
    try:
        contract = task.read_contract(main / saved['path'], saved['contract_sha256'])
        return (contract['task_id'] == item['task_id'] and contract['plan_id'] == saved['plan_id']
                and 0 < item['attempts'] < contract['budget']['attempts'])
    except (ValueError, KeyError):
        return False


def public_tasks(records, main, details=None):
    tasks = []
    for item in records.values():
        public = {k: item[k] for k in ('task_id', 'state', 'reason', 'attempts', 'l1_basis')}
        if resumable_timeout(main, item):
            public.update(state='pending', reason='timeout')
        elif details and details.get(item['task_id']) and item['state'] not in ('accepted', 'pending'):
            public['detail'] = details[item['task_id']]
        tasks.append(public)
    return tasks


def outcome_detail(outcome):
    """This run's specific cause behind a broad reason (not in the ledger)."""
    detail = outcome.get('detail') if isinstance(outcome, dict) else None
    if not isinstance(detail, str) or not detail:
        return None
    path = outcome.get('path')
    return detail + ': ' + path if isinstance(path, str) and path else detail


def run_state(records):
    states = [item['state'] for item in records.values()]
    if any(s in UNFINISHED for s in states):
        return 'interrupted'
    return 'completed' if all(s == 'accepted' for s in states) else 'partial'


def contract_approvals(plan, records):
    """T57 §3.2 item 4: the exact command the user types for each parked risky task."""
    from orcexe import risky
    return [dict(task_id=key, approval_sha256=item['proposal'],
                 command=risky.approve_command(plan['plan_id'], key, item['proposal']))
            for key, item in records.items() if item['state'] in PARKED and item['proposal']]


def _probe_unavailable(plan, log):
    """Find a missing load probe using the same plan ownership as task_records."""
    identifier = plan['plan_id']
    tasks = {t['id'] for t in plan['tasks']}
    owners = {}
    for record in log.records():
        key, event, data = record['task'], record['event'], record['data']
        if event == 'contract.frozen':
            owners[key] = data['plan_id']
        if (key in tasks and event == 'load_probe_unavailable'
                and data.get('plan_id', owners.get(key, identifier)) == identifier):
            return True
    return False


def status(main, plan, log):
    from orcexe import planning
    records = task_records(plan, log)
    # P3-2: the ledger's approval.revoked wins over a plan file that still says approved.
    revoked = plan.get('status') == 'approved' and planning.revoked(plan['plan_id'], log)
    result = dict(schema='orcexe.status.v1', plan_id=plan['plan_id'],
                  plan_status='revoked' if revoked else plan['status'], tasks=public_tasks(records, main),
                  land=land(main, plan, log), load_probe_unavailable=_probe_unavailable(plan, log))
    approvals = contract_approvals(plan, records)
    if approvals:
        result['contract_approvals'] = approvals
    return result


def _approval_lines(result):
    lines = []
    for item in result.get('contract_approvals') or []:
        lines.append('Awaiting your contract approval (' + item['task_id'] + '; only you run this, never a host '
                     'agent): ' + item['command'])
    return lines


def render(plan, result):
    lines = ['# Plan ' + plan['plan_id'], '', 'Status: ' + result['plan_status'], '',
             '| ID | Lane | State | Attempts | Reason | L1 basis |', '| --- | --- | --- | --- | --- | --- |']
    lanes = {t['id']: t['lane'] for t in plan['tasks']}
    for item in result['tasks']:
        values = (item['task_id'], lanes[item['task_id']], item['state'], item['attempts'], item['reason'] or '-',
                  item.get('l1_basis') or '-')
        lines.append('| ' + ' | '.join(str(v).replace('|', '&#124;').replace('\n', ' ') for v in values) + ' |')
    if result.get('load_probe_unavailable'):
        lines += ['', 'Load probe unavailable on this host: the load wait was skipped (no os.getloadavg).']
    approvals = _approval_lines(result)
    if approvals:
        lines += [''] + approvals
    if result['land']:
        lines += ['', 'Human landing command (review the integration chain):', '', result['land']['command']]
        lines += _basis_lines(result['land'])
    return '\n'.join(lines) + '\n'


def _basis_lines(land_form):
    basis = (land_form or {}).get('l1_basis')
    lines = []
    if basis and basis['tasks']:
        lines += ['', 'L1 basis behind this ref (weakest: ' + str(basis['weakest']) + '): '
                  + ', '.join(t['task_id'] + '=' + str(t['basis']) for t in basis['tasks'])]
    same = (land_form or {}).get('same_model_as_l1')
    if same:
        lines += ['', 'Auditor same model as L1: same_model_as_l1 (' + ', '.join(same)
                  + '; no other eligible cross-family model)']
    deferred = (land_form or {}).get('deferred')
    if deferred:
        lines += ['', deferred_warning(deferred)]
    return lines


def deferred_warning(deferred):
    names = '/'.join(deferred)
    return ('Warning: landing closes deferred ' + names + ' for this plan for good (HEAD moves, so '
            '`--open` refuses with plan_stale); open them before landing, or run a new `orcexe plan --goal`.')


def write_status(main, plan, log):
    path = main / '.orcexe/status.md'
    from orcexe import current_state, published
    published.report(published.write_text(path.parent, path.name, render(plan, redact.redact_obj(status(main, plan, log)))))
    published.report(current_state.write(main, plan=plan, log=log))


def _main(repo):
    explicit_repo = repo is not None
    try:
        repo_path = gitutil.resolve_repo_path(repo) if explicit_repo else Path.cwd().resolve()
        if not gitutil.is_repo(repo_path):
            raise ValueError('not_a_repository')
        main = Path(gitutil.main_worktree(repo_path))
    except gitutil.GitError as error:
        raise ValueError('not_a_repository') from error
    try:
        fsio.require_main_orcexe(main)
    except fsio.OrcexeDirError as error:
        raise ValueError('orcexe_invalid') from error
    return main


def _release(path, info):
    if info is not None:
        try:
            current = path.stat()
            if (current.st_dev, current.st_ino) == (info.st_dev, info.st_ino):
                path.unlink()
        except FileNotFoundError:
            pass


def _order(plan):
    remaining, ordered = list(plan['tasks']), []
    seen = set()
    while remaining:
        ready = next(t for t in remaining if set(t['depends_on']) <= seen)
        ordered.append(ready)
        seen.add(ready['id'])
        remaining.remove(ready)
    return ordered


def pair_candidates(plan, records, load):
    """Return the earliest ready id, plus a safe independent partner if possible.

    This decision is pure: directory inference uses only the declared paths, and
    unknown load, head policy or overlap safety never grants a pairing.
    """
    ordered = _order(plan)
    ready = [t for t in ordered if t['id'] in plan['approval']['approved']
             and records[t['id']]['state'] == 'pending'
             and all(records[d]['state'] == 'accepted' for d in t['depends_on'])]
    if not ready:
        return []
    first = ready[0]
    result = [first['id']]
    if (type(load) not in (int, float) or not load < 5
            or first['lane'] not in ('fast', 'standard') or first.get('head_policy') != 'descendant'):
        return result
    ancestors = {}
    for item in ordered:
        ancestors[item['id']] = set(item['depends_on'])
        for dep in item['depends_on']:
            ancestors[item['id']].update(ancestors[dep])
    for other in ready[1:]:
        if (other['lane'] not in ('fast', 'standard') or other.get('head_policy') != 'descendant'
                or first['id'] in ancestors[other['id']] or other['id'] in ancestors[first['id']]):
            continue
        left, right = first['files']['allow'], other['files']['allow']
        if not left or not right:
            continue
        try:
            # A literal scope can admit descendants via globs.matches, even for
            # future directories. Treat every literal expansion as a possible
            # directory so wildcard scopes cannot hide an intersection. No I/O.
            literals = [value + '/' for pattern in left + right for value in globs.expand(pattern)
                        if not any(c in value for c in '*?[')]
            directories = globs.directory_keys(left + right + literals)
            if any(globs.overlaps(a, b, directories) for a in left for b in right):
                continue
        except (ValueError, RecursionError):
            continue
        return result + [other['id']]
    return result


def _parallel_supported():
    """Pair only where forked executors can own signalable process groups."""
    return (os.name == 'posix'
            and all(callable(getattr(os, name, None)) for name in ('fork', 'setpgid', 'killpg'))
            and 'fork' in multiprocessing.get_all_start_methods())


def _record_parallel_unavailable(log, seen, plan_id=None):
    """Record the sequential fallback once per plan, including across resumes."""
    if plan_id in seen:
        return
    data = dict(reason='fork_or_process_groups_unavailable')
    if plan_id is not None:
        data['plan_id'] = plan_id
    log.append('plan.parallel_unavailable', 'plan', data)
    seen.add(plan_id)


def _pair_load(probe):
    """Resolve wait's loadavg hook without waiting or recording probe events."""
    loadavg = (probe or {}).get('loadavg', _LAZY_LOADAVG)
    if loadavg is _LAZY_LOADAVG:
        loadavg = getattr(os, 'getloadavg', None)
    if loadavg is None:
        return None
    try:
        return loadavg()[2]
    except OSError:
        return None


def _record_pair(log, candidates, seen, plan_id=None):
    """Append one advisory event per unordered pair, only remembering successful writes."""
    if len(candidates) != 2:
        return
    marker = (plan_id, frozenset(candidates))
    if marker in seen:
        return
    data = dict(paired_with=candidates[1])
    if plan_id is not None:
        data['plan_id'] = plan_id
    log.append('plan.paired', candidates[0], data)
    seen.add(marker)


def _sibling_guard(ctx, sibling):
    """The sole production boundary permitting one paired executor's changes."""
    from orcexe import task
    ctx.main_snapshot = lambda: task._main_snapshot(
        ctx.main, ctx.wt, ctx.dispatch_id, chain=ctx.chain, sibling_ref=sibling.branch_ref)
    ctx.guard = runguard.Guard(ctx.main, ctx.main / '.orcexe/runs', ctx.log,
                              main_snapshot=ctx.main_snapshot, sibling=sibling)
    ctx.main_before = ctx.main_snapshot()


_EXECUTOR_STATE = ('summary', 'state', 'attempt_open', 'current_request', 'run_id', 'active_run_id',
                   'attempt_dir', 'contract', 'result', 'actuals', 'tip', 'observed')


class _ExecutorLog:
    """Children observe the real ledger; the lock-owning parent alone appends."""

    def __init__(self, log, connection, ctx):
        self.log, self.connection, self.ctx = log, connection, ctx

    def __getattr__(self, name):
        return getattr(self.log, name)

    def append(self, event, task_id, data):
        self.connection.send(('append', event, task_id, dict(data, plan_id=self.ctx.plan_id),
                              self.ctx.current_request))
        record, trusted = self.connection.recv()
        ledger._remember(self.path, trusted)
        return record

    def records(self, **options):
        self.connection.send(('records', options))
        records, trusted = self.connection.recv()
        ledger._remember(self.path, trusted)
        return iter(records)


class _ExecutorGuard:
    """Keep ledger appends outside the guard's multi-read observation windows."""

    def __init__(self, guard, lock):
        self.guard, self.lock = guard, lock

    def __getattr__(self, name):
        return getattr(self.guard, name)

    def run(self, call, own, with_main=False):
        original = self.guard.observe
        observations, retained = 0, False

        def snapshot(with_main):
            while True:
                try:
                    return original(with_main)
                except FileNotFoundError as error:
                    sibling = self.guard.sibling
                    if sibling is None or error.filename is None:
                        raise
                    missing = Path(os.path.abspath(error.filename))
                    boundary = Path(os.path.abspath(sibling.run_dir))
                    if boundary not in missing.parents:
                        raise
                    # A sibling may publish/replace its output while fingerprint
                    # walks that tree. Retry the whole observation under the
                    # same ledger lock; own files and boundary ancestors remain
                    # strict, and Guard still validates every completed snapshot.

        def observe(with_main=False):
            nonlocal observations, retained
            self.lock.acquire()
            observations += 1
            if observations == 1:
                try:
                    return snapshot(with_main)
                finally:
                    self.lock.release()
            # The closing observation and the existing sibling-prefix validation
            # must see the same tail. The executor call itself holds no lock.
            retained = True
            return snapshot(with_main)

        self.guard.observe = observe
        try:
            return self.guard.run(call, own, with_main)
        finally:
            self.guard.observe = original
            if retained:
                self.lock.release()


def _execute_child(state, sibling, connection, attempt, transition_lock):
    """Run just the executor phase; all decisions and lifecycle cleanup stay in the parent."""
    os.setpgid(0, 0)
    from orcexe import task
    ctx = SimpleNamespace(**state)
    ctx.log = _ExecutorLog(ledger.Ledger(ledger.default_path(ctx.main)), connection, ctx)
    ctx.adapter = ctx.executor_adapter = {
        'codex': task.CodexAdapter, 'claude-code': task.ClaudeCodeAdapter,
        'cursor': task.CursorAdapter}[ctx.selection['tool']]()
    finished = False

    def on_signal(signum, frame):
        if finished or ctx.received is not None:
            return
        ctx.received = signum
        if ctx.adapter is not None and ctx.run_id is not None and ctx.adapter.cancel(ctx.active_run_id or ctx.run_id):
            return
        raise do._Cancelled()

    def start_call():
        connection.send(('call',))
        if connection.recv() is not None:
            raise BudgetStop('budget')

    ctx.start_call = start_call
    ctx.finish = lambda final, reason=None, extra=None: (final, reason, extra)
    try:
        # The inherited parent handler cannot reach this child's active adapter.
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, on_signal)
        signal.pthread_sigmask(signal.SIG_UNBLOCK, (signal.SIGINT, signal.SIGTERM, signal.SIGHUP))
        before = ctx.main_before
        _sibling_guard(ctx, sibling)
        if ctx.main_before != before:
            raise ValueError('main_repository_changed')
        ctx.guard = _ExecutorGuard(ctx.guard, transition_lock)
        outcome = task._execute_attempt(ctx, attempt)
        connection.send(('done', outcome, {k: getattr(ctx, k) for k in _EXECUTOR_STATE if hasattr(ctx, k)}))
    except BaseException as error:
        reason = (ledger.reason(error) if isinstance(error, ledger.LedgerError) else
                  'state_tampered' if isinstance(error, isolation.StateTampered) else
                  'budget' if isinstance(error, BudgetStop) else
                  'cancelled' if isinstance(error, (KeyboardInterrupt, do._Cancelled)) else
                  str(error) if isinstance(error, ValueError) else 'internal_error')
        if reason == 'state_tampered':
            detail = (error.tamper_detail if isinstance(error, isolation.StateTampered) else
                      'ledger: .orcexe/ledger.jsonl' if isinstance(error, ledger.LedgerError) else None)
            connection.send(('error', reason, detail))
        else:
            connection.send(('error', reason))
    finally:
        finished = True
        connection.close()


def _run_pair(main, plan, log, candidates, *, resume, budget, load_max, load_probe):
    """Prepare under do.lock, overlap executors, then gate and accept in plan order."""
    from orcexe import task
    contexts, leases, children, pipes, outcomes = [], [], [], [], {}
    handlers, active, stopping = {}, None, False
    controls_changed = False

    def interrupted(signum, frame):
        if stopping:
            return
        if active is not None:
            active.on_signal(signum, frame)
        else:
            raise do._Cancelled()

    process_context = multiprocessing.get_context('fork')
    transition_lock = process_context.RLock()
    try:
        if os.name == 'posix' and threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                handlers[sig] = signal.signal(sig, interrupted)
        for key in candidates:
            ctx = task._new_task_context(plan['plan_id'], key, main, _context=plan, _resume=resume,
                                         _budget=budget, load_max=load_max, _load_probe=load_probe,
                                         head_policy='descendant')
            ctx.parent_signals = True
            contexts.append(ctx)
            active = ctx
            outcome = task._prepare_task(ctx)
            active = None
            if outcome is not None:
                outcomes[key] = outcome
                continue
            active, ctx.deferred = ctx, True
            try:
                held = lease.acquire(log, key, ctx.contract['files']['allow'], holder=ctx.dispatch_id,
                                      ttl_s=math.ceil(ctx.timeout) + 60, plan_id=plan['plan_id'])
                if held is None:
                    raise ValueError('task_running')
                leases.append(held)
            finally:
                active, ctx.deferred = None, False
            if ctx.received is not None:
                raise do._Cancelled()
        if outcomes:
            # No paired executor was started: let the regular dispatcher handle
            # preflight refusals, preserving its state and result semantics.
            if not any(ctx.frozen for ctx in contexts):
                return None
            return outcomes
        siblings = [runguard.Sibling(ctx.task_id, ctx.plan_id, ctx.directory,
                                     'refs/heads/' + ctx.wt.branch) for ctx in contexts]
        # Recreate callbacks and adapters in the executor child.
        omitted = {'finish', 'on_signal', 'start_call', 'main_snapshot', 'guard', 'log',
                   'adapter', 'executor_adapter', '_budget'}
        for index, ctx in enumerate(contexts):
            # Both owned registrations/receipts now exist; freeze controls before
            # either executor can run, including the second preparation's files.
            ctx.controls = task.gate_lite.snapshot_controls(main, ctx.wt)
            _sibling_guard(ctx, siblings[1 - index])
        for index, ctx in enumerate(contexts):
            state = {k: v for k, v in vars(ctx).items() if k not in omitted}
            parent, child = process_context.Pipe()
            pipes.append(parent)
            process = process_context.Process(target=_execute_child,
                args=(state, siblings[1 - index], child, ctx.start + 1, transition_lock))
            children.append(process)
            try:
                # The child inherits this mask until its own handlers are installed.
                old_mask = signal.pthread_sigmask(
                    signal.SIG_BLOCK, (signal.SIGINT, signal.SIGTERM, signal.SIGHUP))
                try:
                    process.start()
                    try:
                        os.setpgid(process.pid, process.pid)
                    except OSError:
                        pass  # The child also establishes its group before executing.
                finally:
                    signal.pthread_sigmask(signal.SIG_SETMASK, old_mask)
            finally:
                child.close()
        pending = set(range(2))
        while pending:
            for connection in wait_connections([pipes[i] for i in pending], timeout=.05):
                index = pipes.index(connection)
                ctx = contexts[index]
                try:
                    message = connection.recv()
                except EOFError:
                    raise RuntimeError('executor_child_failed') from None
                if message[0] == 'append':
                    _, event, key, data, request = message
                    active, ctx.deferred = ctx, True
                    try:
                        # A crashed child may have died inside an observation.
                        if not transition_lock.acquire(timeout=5):
                            raise RuntimeError('executor_child_failed')
                        try:
                            record = log.append(event, key, data)
                        finally:
                            transition_lock.release()
                        if event == 'attempt.started':
                            ctx.current_request, ctx.run_id = request, data['run_id']
                            ctx.summary['attempts'], ctx.state, ctx.attempt_open = data['attempt'], 'running', True
                        elif event == 'attempt.ended':
                            ctx.attempt_open = False
                        connection.send((record, ledger.trusted(log.path)))
                    finally:
                        active, ctx.deferred = None, False
                    if ctx.received is not None:
                        raise do._Cancelled()
                elif message[0] == 'call':
                    reason = budget.refusal() if budget is not None else None
                    if reason is None and budget is not None:
                        budget.take()
                    elif budget is not None:
                        budget.reason = reason
                    connection.send(reason)
                elif message[0] == 'records':
                    records = list(log.records(**message[1]))
                    connection.send((records, ledger.trusted(log.path)))
                elif message[0] == 'error':
                    if message[1] == 'state_tampered':
                        raise isolation.StateTampered(message[2])
                    if message[1] == 'budget':
                        raise BudgetStop('budget')
                    raise RuntimeError('executor_child_failed')
                else:
                    _, outcome, state = message
                    vars(ctx).update(state)
                    if outcome is not None and outcome[1] == 'state_tampered':
                        raise isolation.StateTampered()
                    outcomes[ctx.task_id] = outcome
                    pending.remove(index)
            if any(children[i].exitcode is not None for i in pending):
                # Drain a final message before declaring an unexpected child exit.
                if any(not pipes[i].poll() and children[i].exitcode is not None for i in pending):
                    raise RuntimeError('executor_child_failed')
        for process in children:
            process.join(timeout=5)
            if process.is_alive() or process.exitcode != 0:
                raise RuntimeError('executor_child_failed')
        runguard.check_marker(main)
        if (any(outcome is not None and outcome[1] == 'git_controls_changed'
                for outcome in outcomes.values())
                or any(task.gate_lite.snapshot_controls(main, ctx.wt) != ctx.controls
                       for ctx in contexts)):
            controls_changed = True
            raise ValueError('git_controls_changed')
        for ctx in contexts:
            if ctx.main_snapshot() != ctx.main_before:
                raise ValueError('main_repository_changed')
        for index, ctx in enumerate(contexts):
            # Executor snapshots were checked in the children before any acceptance.
            # Judging is now exclusive and needs the normal, strict guard again.
            ctx.main_snapshot = lambda ctx=ctx: task._main_snapshot(
                ctx.main, ctx.wt, ctx.dispatch_id, chain=ctx.chain)
            ctx.main_before = ctx.main_snapshot()
            ctx.guard = runguard.Guard(main, main / '.orcexe/runs', log, main_snapshot=ctx.main_snapshot)
            attempt = ctx.start + 1
            outcome = outcomes[ctx.task_id]
            active = ctx
            try:
                if outcome is not None:
                    outcome = ctx.finish(*outcome)
                else:
                    ctx.tip = ensure_chain(main, plan, log)
                    outcome = task._judge_attempt(ctx, attempt)
                    while outcome is None and attempt < ctx.contract['budget']['attempts']:
                        attempt += 1
                        # Free the old writer slot before renewing for this round.
                        lease.release(log, leases[index], plan_id=plan['plan_id'])
                        held = lease.acquire(log, ctx.task_id, ctx.contract['files']['allow'],
                            holder=ctx.dispatch_id, ttl_s=math.ceil(ctx.timeout) + 60,
                            plan_id=plan['plan_id'])
                        if held is None:
                            raise ValueError('task_running')
                        leases[index] = held
                        outcome = task._execute_attempt(ctx, attempt)
                        if outcome is None:
                            outcome = task._judge_attempt(ctx, attempt)
                    if outcome is None:
                        outcome = ctx.finish('exhausted', 'exhausted')
            except ValueError as error:
                if str(error) == 'state_tampered':
                    raise
                outcome = ctx.finish('rejected', str(error) if str(error) in task.EXIT_REASONS
                                     else 'observation_unavailable')
            outcomes[ctx.task_id] = outcome
            active = None
            if outcome['reason'] == 'state_tampered':
                raise isolation.StateTampered()
            if ctx.received is not None:
                raise do._Cancelled()
            task._read_plan(main, plan['plan_id'], None, log)
        return outcomes
    finally:
        failure = sys.exc_info()[1]
        stopping = True
        # Stop both before touching their worktrees, leases, or task lifecycle.
        for process in children:
            if process.pid is not None:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except (ProcessLookupError, PermissionError):
                    pass
        for process in children:
            if process.pid is not None:
                process.join(timeout=5)
                # Descendants can remain even when the executor already exited.
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
                if process.is_alive():
                    process.join()
        for connection in pipes:
            connection.close()
        try:
            # Ledger writes and worktree cleanup invoke Git too. Preserve the
            # tasks and let their leases expire when execution controls changed.
            if not controls_changed:
                with ExitStack() as cleanup:
                    for token in leases:
                        cleanup.callback(lease.release, log, token, plan_id=plan['plan_id'])
                    for ctx in contexts:
                        cleanup.callback(task._close_task, ctx)
                    for ctx in contexts:
                        if ctx.frozen and ctx.state not in FINAL:
                            ctx.finish('interrupted', 'budget' if budget is not None and budget.reason else 'cancelled')
        except (OSError, ValueError, ledger.LedgerError):
            # Try every cleanup callback, but keep the original stop verdict,
            # especially state_tampered when the ledger itself is no longer writable.
            if failure is None:
                raise
        finally:
            for sig, handler in handlers.items():
                signal.signal(sig, handler)


@ledger.in_session
def run_plan(identifier, repo=None, *, resume=False, max_calls=None, max_minutes=None, _clock=time.monotonic,
             load_max=None, _load_probe=None, parallel=False):
    from orcexe import task
    result = dict(schema='orcexe.planrun.v1', plan_id=identifier, state='partial', tasks=[], land=None)
    details = {}  # task id -> specific cause seen in this run
    # T61: without --max-calls/--max-minutes nothing is counted and the result is unchanged.
    budget = Budget(max_calls, max_minutes, _clock) if max_calls is not None or max_minutes is not None else None
    main = plan = log = lock_path = lock_info = None
    tamper_detail = None
    handlers = {}

    def interrupted(signum, frame):
        raise do._Cancelled()

    try:
        main = _main(repo)
        lock_path = main / '.orcexe/do.lock'
        lock_info = do._acquire(lock_path, identifier, lambda data: None)
        if lock_info is None:
            raise ValueError('task_running')
        log = ledger.Ledger(ledger.default_path(main))
        # T55: the whole chain and its external head ref before any state is read
        # (an earlier terminal tamper marker is reported first).
        runguard.check_marker(main)
        log.verify_head()
        # The same approval/hash/HEAD/tamper checks as task, once under the lock.
        plan = task._read_plan(main, identifier, None, log)
        records = task_records(plan, log)
        result.update(state=run_state(records), tasks=public_tasks(records, main), land=land(main, plan, log))
        if any(t['state'] in UNFINISHED for t in records.values()) and not resume:
            raise ValueError('run_interrupted')
        ensure_chain(main, plan, log)
        if parallel:
            paired = {(identifier, frozenset((r['task'], r['data']['paired_with'])))
                      for r in log.records(event='plan.paired') if r['data'].get('plan_id') == identifier}
            parallel_supported = _parallel_supported()
            if not parallel_supported:
                unavailable = {r['data'].get('plan_id')
                               for r in log.records(event='plan.parallel_unavailable')}
                _record_parallel_unavailable(log, unavailable, identifier)
        if os.name == 'posix' and threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                handlers[sig] = signal.signal(sig, interrupted)
        handled = set()
        for item in _order(plan):
            records = task_records(plan, log)
            result['tasks'] = public_tasks(records, main)
            key = item['id']
            if key in handled:
                continue
            if (key not in plan['approval']['approved'] or
                    (records[key]['state'] in FINAL and not (resume and resumable_timeout(main, records[key])))):
                continue  # T59: a deferred task is never dispatched; the run ends partial.
            states = [records[dep]['state'] for dep in item['depends_on']]
            if any(s in FINAL and s != 'accepted' for s in states):
                reason = 'dependency_failed'
            elif any(s in PARKED or s == 'pending' for s in states):
                continue  # T60: behind a contract awaiting approval: stays pending, never blocked.
            elif any(s != 'accepted' for s in states):
                reason = 'dependency_failed'
            else:
                reason = None
            if reason:
                log.append('task.state', key, dict(plan_id=identifier, **{'from': records[key]['state'],
                           'to': 'blocked'}, reason=reason))
            elif budget is not None and budget.refusal() is not None:
                # T61: no call can start, so this task (and every later one) stays pending.
                budget.reason = budget.refusal() or 'max_minutes'
                break
            else:
                if parallel and parallel_supported:
                    candidates = pair_candidates(plan, records, _pair_load(_load_probe))
                    if candidates and key == candidates[0]:
                        _record_pair(log, candidates, paired, identifier)
                        if len(candidates) == 2:
                            try:
                                outcomes = _run_pair(main, plan, log, candidates, resume=resume, budget=budget,
                                                     load_max=load_max, load_probe=_load_probe)
                            except isolation.StateTampered as error:
                                tamper_detail = error.tamper_detail
                                raise
                            except BudgetStop:
                                break
                            if outcomes is not None:
                                handled.update(candidates)
                                for candidate, paired_outcome in outcomes.items():
                                    if outcome_detail(paired_outcome):
                                        details[candidate] = outcome_detail(paired_outcome)
                                    if task_records(plan, log)[candidate]['state'] == 'pending':
                                        log.append('task.state', candidate, dict(plan_id=identifier,
                                            **{'from': 'pending', 'to': paired_outcome['state']},
                                            reason=paired_outcome['reason'] or paired_outcome['state']))
                                write_status(main, plan, log)
                                if budget is not None and budget.reason is not None:
                                    break
                                continue
                outcome = task.run_task(identifier, key, main, _context=plan, _resume=resume, _budget=budget,
                                        load_max=load_max, _load_probe=_load_probe)
                if outcome_detail(outcome):
                    details[key] = outcome_detail(outcome)
                if outcome['reason'] == 'state_tampered':
                    # P2-2: never read (or dispatch dependants from) a ledger written during a run.
                    raise isolation.StateTampered()
                # Pre-dispatch refusals do not freeze contracts, but must be final
                # ledger states for a plan run, so they cannot silently re-run.
                if task_records(plan, log)[key]['state'] == 'pending':
                    log.append('task.state', key, dict(plan_id=identifier, **{'from': 'pending',
                               'to': outcome['state']}, reason=outcome['reason'] or outcome['state']))
                if outcome['exit_code'] == 130:
                    raise do._Cancelled()
                # P3-1 (§4): a decision forged during that task's executor window stops the run
                # here (and revokes the approval), before any later task is dispatched.
                task._read_plan(main, identifier, None, log)
                if budget is not None and budget.reason is not None:
                    break  # T61: the task was left interrupted (resumable); later tasks stay pending.
            write_status(main, plan, log)
        records = task_records(plan, log)
        result.update(state=run_state(records), tasks=public_tasks(records, main, details),
                      land=land(main, plan, log))
        if budget is not None:
            result['calls'] = budget.calls
            if budget.reason is not None:
                log.append('plan.budget', 'plan', budget.event(identifier))
                # A budget stop is partial (exit 1), even with a task left interrupted for --resume.
                result.update(state='partial', stop_reason='budget')
        approvals = contract_approvals(plan, records)
        if approvals:
            result['contract_approvals'] = approvals
        write_status(main, plan, log)
        return result, 0 if result['state'] == 'completed' else 1
    except (KeyboardInterrupt, do._Cancelled):
        if plan is not None:
            result.update(tasks=public_tasks(task_records(plan, log), main), land=land(main, plan, log))
            write_status(main, plan, log)
        result['state'] = 'interrupted'
        return result, 130
    except (ValueError, ledger.LedgerError) as error:
        reason = str(error) if isinstance(error, ValueError) else ledger.reason(error)
        result['reason'] = reason
        if isinstance(error, isolation.StateTampered) and tamper_detail is not None:
            result['tamper_detail'] = tamper_detail
            if log is not None:
                try:
                    log.append('plan.tampered', 'plan', dict(plan_id=identifier, detail=tamper_detail))
                except (OSError, ValueError, ledger.LedgerError):
                    pass  # A damaged ledger must not hide the original tamper detail.
        elif isinstance(getattr(error, 'detail', None), str):
            result['detail'] = error.detail
        return result, 2
    except Exception:
        result['reason'] = 'internal_error'
        if parallel and plan is not None and log is not None:
            try:
                records = task_records(plan, log)
                result.update(state=run_state(records), tasks=public_tasks(records, main),
                              land=land(main, plan, log))
            except (ValueError, OSError, ledger.LedgerError):
                pass
        return result, 70
    finally:
        for sig, handler in handlers.items():
            signal.signal(sig, handler)
        _release(lock_path, lock_info)


def _print(result, code, json_output):
    detail = result.pop('detail', None)
    clean = redact.redact_obj(result)
    if json_output:
        print(json.dumps(clean, ensure_ascii=False))
    else:
        print('Plan: ' + str(clean['plan_id']))
        print('Status: ' + clean.get('state', clean.get('plan_status', 'unknown')))
        from orcexe.risky import one_line
        for item in clean['tasks']:
            print(one_line('{}: {} ({} attempts) {}{}'.format(
                item['task_id'], item['state'], item['attempts'], item['reason'] or '',
                ' (' + item['detail'] + ')' if item.get('detail') else '')))
        for line in _approval_lines(clean):
            print(one_line(line))
        if clean.get('stop_reason'):
            print('Stopped: budget ({} model calls); continue with `orcexe plan --run {} --resume` and a new '
                  'budget.'.format(clean.get('calls'), clean['plan_id']))
        if clean['land']:
            print('Human landing command:\n' + clean['land']['command'])
            for line in _basis_lines(clean['land'])[1:]:
                print(line)
    if clean.get('reason'):
        print('not_seen: ' + clean['reason'], file=sys.stderr)
    if detail:
        print('detail: ' + detail, file=sys.stderr)
    if clean.get('reason') in ('ledger_corrupt', 'ledger_head_mismatch'):
        print(ledger.REPAIR_HINT, file=sys.stderr)
    elif clean.get('reason') == 'state_tampered':
        from orcexe import planning
        print(planning.UNANCHORED_HINT if detail else ledger.TAMPER_HINT, file=sys.stderr)
    elif detail == 'approval_revoked':
        from orcexe import planning
        print(planning.REVOKED_HINT, file=sys.stderr)
    return code


def run_command(args):
    result, code = run_plan(args.run, args.repo, resume=args.resume, max_calls=getattr(args, 'max_calls', None),
                            max_minutes=getattr(args, 'max_minutes', None), load_max=getattr(args, 'load_max', None),
                            parallel=getattr(args, 'parallel', False))
    return _print(result, code, args.json)


@ledger.in_session
def status_command(args):
    from orcexe import task
    try:
        main = _main(args.repo)
        path = task._plan_path(main / '.orcexe')
        try:
            plan = intake._json(path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            raise ValueError('plan_missing') from None
        if not isinstance(plan, dict) or plan.get('schema') != 'orcexe.plan.v1':
            raise ValueError('plan_tampered')
        if os.path.lexists(main / runguard.MARKER):
            # T55: never report state recorded around a terminal tamper as fact.
            raise ValueError('state_tampered')
        log = ledger.Ledger(ledger.default_path(main))
        # T55: status decides nothing from a ledger whose tail is not the anchored head.
        log.verify_head()
        result = status(main, plan, log)
        return _print(result, 0, args.json)
    except (ValueError, OSError, KeyError, ledger.LedgerError) as error:
        reason = (str(error) if isinstance(error, ValueError) else
                  'ledger_head_mismatch' if isinstance(error, ledger.HeadMismatch) else
                  'ledger_corrupt' if isinstance(error, ledger.LedgerError) else 'state_corrupt')
        print('not_seen: ' + reason, file=sys.stderr)
        if reason in ('ledger_corrupt', 'ledger_head_mismatch'):
            print(ledger.REPAIR_HINT, file=sys.stderr)
        elif reason == 'state_tampered':
            print(ledger.TAMPER_HINT, file=sys.stderr)
        return 2
