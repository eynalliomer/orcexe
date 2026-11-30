"""File-set leases recorded in the ledger; groundwork only, with no scheduler wiring.

acquire(log, task_id, globs, holder=..., ttl_s=..., plan_id=None, clock=None)
returns a stored lease ID or None. release(log, lease_id, ...) is idempotent and
returns whether it released a live lease. active(log, ...) returns acquisition
records for live leases. All three accept a seconds clock (default time.time).
Limits and conflicts are per plan; an omitted plan_id selects unscoped events.
"""

import time

from . import globs as glob_rules
from . import ledger


MAX_WRITERS = 2


def _plan(data, plan_id):
    if plan_id is not None:
        data['plan_id'] = plan_id
    return data


def _live(records, plan_id):
    leases = {}
    for record in records:
        data = record['data']
        if data.get('plan_id') != plan_id:
            continue
        if record['event'] == 'lease.acquired':
            leases[data['lease_id']] = record
        elif record['event'] in ('lease.released', 'lease.expired'):
            leases.pop(data['lease_id'], None)
    return list(leases.values())


def _expire(records, plan_id, now):
    live, events = [], []
    for record in _live(records, plan_id):
        if record['data']['expires_s'] < now:
            events.append(('lease.expired', record['task'],
                           _plan(dict(lease_id=record['data']['lease_id']), plan_id)))
        else:
            live.append(record)
    return live, events


def acquire(log, task_id, globs, *, holder, ttl_s, plan_id=None, clock=None):
    """Atomically expire stale leases and acquire a slot if no other task overlaps.

    Same-task leases do not conflict, but each acquisition consumes a writer slot.
    Glob text must fit unchanged in the ledger's redacted, 200-character list items.
    """
    if (not isinstance(globs, list) or not globs or
            any(not isinstance(g, str) or not g or len(g) > 200 for g in globs)):
        raise ValueError('invalid lease globs')
    if type(ttl_s) is not int or not 1 <= ttl_s <= 2**53 - 1:
        raise ValueError('invalid lease ttl_s')
    data = _plan(dict(holder=holder, globs=list(globs), expires_s=0, lease_id='L0-{}'.format(task_id)), plan_id)
    # Reject altered scope/plan keys: redaction or truncation must not narrow a lease.
    _, _, clean = ledger._prepare('lease.acquired', task_id, data)
    if clean['globs'] != globs or clean.get('plan_id') != plan_id:
        raise ValueError('invalid lease scope')

    def check(records):
        now = int((clock or time.time)())
        data['expires_s'] = now + ttl_s
        # Validate the expiry even when capacity would refuse this acquisition.
        ledger._prepare('lease.acquired', task_id, data)
        live, events = _expire(records, plan_id, now)
        if len(live) >= MAX_WRITERS:
            return events
        try:
            directories = glob_rules.directory_keys(globs + [g for r in live for g in r['data']['globs']])
            if any(glob_rules.overlaps(a, b, directories)
                   for r in live if r['task'] != task_id
                   for a in globs for b in r['data']['globs']):
                return events
            # Validate grammar even when there are no other tasks to compare with.
            for pattern in globs:
                glob_rules.expand(pattern)
        except (ValueError, RecursionError):
            return events  # A bounded overlap/grammar failure cannot grant a lease.
        number = 1 + sum(r['event'] == 'lease.acquired' and r['data'].get('plan_id') == plan_id
                         for r in records)
        data['lease_id'] = 'L{}-{}'.format(number, task_id)
        events.append(('lease.acquired', task_id, data))
        return events

    stored = log.transact(check)
    return next((r['data']['lease_id'] for r in stored if r['event'] == 'lease.acquired'), None)


def release(log, lease_id, *, plan_id=None, clock=None):
    """Expire stale leases and release the named live lease once, under one lock."""
    def check(records):
        live, events = _expire(records, plan_id, int((clock or time.time)()))
        for record in live:
            if record['data']['lease_id'] == lease_id:
                events.append(('lease.released', record['task'], _plan(dict(lease_id=lease_id), plan_id)))
                break
        return events

    return any(r['event'] == 'lease.released' for r in log.transact(check))


def active(log, *, plan_id=None, clock=None):
    """Read live acquisition records without appending expiry events."""
    now = int((clock or time.time)())
    return [r for r in _live(log.records(), plan_id) if r['data']['expires_s'] >= now]
