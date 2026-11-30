"""T90: lease decisions and their ledger writes share one exclusive lock."""

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SOURCE = Path(__file__).resolve().parents[2] / 'plugins' / 'orcexe' / 'src'
sys.path.insert(0, str(SOURCE))
from orcexe import ledger, lease


class LeaseFixture(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / 'ledger.jsonl'
        self.now = 1000
        self.log = ledger.Ledger(self.path, anchor=False,
                                 clock=lambda: datetime.fromtimestamp(self.now, timezone.utc))

    def acquire(self, task='T1', globs=None, plan_id='p', ttl_s=10, **kwargs):
        return lease.acquire(self.log, task, ['src/a.py'] if globs is None else globs,
                             plan_id=plan_id, holder='worker', ttl_s=ttl_s,
                             clock=lambda: self.now, **kwargs)

    def active(self, plan_id='p'):
        return lease.active(self.log, plan_id=plan_id, clock=lambda: self.now)

    def release(self, identifier, plan_id='p'):
        return lease.release(self.log, identifier, plan_id=plan_id, clock=lambda: self.now)

    def records(self, event=None):
        return list(self.log.records(event=event))

    def tearDown(self):
        self.assertTrue(self.log.verify()['ok'])


class LeaseTests(LeaseFixture):
    def test_disjoint_two_writers_then_capacity_refuses_third(self):
        self.assertEqual(lease.MAX_WRITERS, 2)
        first = self.acquire()
        second = self.acquire('T2', ['docs/**'])
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        self.assertNotEqual(first, second)
        before = self.path.read_bytes()
        self.assertIsNone(self.acquire('T3', ['tests/**']))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual([r['data']['lease_id'] for r in self.active()], [first, second])

    def test_overlap_refused_with_planning_glob_semantics(self):
        cases = [('src/**', 'src/a.py'), ('SRC/{a,b}.py', 'src/[ab].py'),
                 ('src', 'src/nested/a.py'), ('src/', 'src/a.py')]
        for left, right in cases:
            with self.subTest(left=left, right=right):
                first = self.acquire(globs=[left])
                before = self.path.read_bytes()
                self.assertIsNone(self.acquire('T2', [right]))
                self.assertEqual(self.path.read_bytes(), before)
                self.assertTrue(self.release(first))

    def test_overlap_errors_fail_closed(self):
        self.acquire()
        for error in (ValueError('glob_work_limit'), RecursionError()):
            with self.subTest(error=type(error).__name__):
                before = self.path.read_bytes()
                with mock.patch.object(lease.glob_rules, 'overlaps', side_effect=error):
                    self.assertIsNone(self.acquire('T2', ['docs/**']))
                self.assertEqual(self.path.read_bytes(), before)
        self.assertIsNone(self.acquire('T2', ['[invalid']))

    def test_release_is_idempotent_and_frees_slot(self):
        first = self.acquire()
        self.acquire('T2', ['docs/**'])
        self.assertTrue(self.release(first))
        before = self.path.read_bytes()
        self.assertFalse(self.release(first))
        self.assertFalse(self.release('missing'))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertIsNotNone(self.acquire('T3'))
        self.assertEqual(len(self.records('lease.released')), 1)

    def test_expiry_boundary_read_only_active_then_recorded_and_slot_freed(self):
        first = self.acquire(ttl_s=1)
        self.acquire('T2', ['docs/**'], ttl_s=20)
        self.now = 1001.9
        self.assertEqual(len(self.active()), 2)  # Equality with int(now) is still live.
        self.now = 1002
        before = self.path.read_bytes()
        self.assertEqual([r['task'] for r in self.active()], ['T2'])
        self.assertEqual(self.path.read_bytes(), before)
        third = self.acquire('T3')
        self.assertIsNotNone(third)
        tail = self.records()[-2:]
        self.assertEqual([r['event'] for r in tail], ['lease.expired', 'lease.acquired'])
        self.assertEqual(tail[0]['data'], dict(plan_id='p', lease_id=first))
        self.assertEqual(tail[1]['data']['expires_s'], 1012)
        self.assertEqual(len(self.active()), 2)

    def test_refusal_still_records_expiry_once(self):
        expired = self.acquire(ttl_s=1)
        self.acquire('T2', ['docs/**'], ttl_s=20)
        self.now += 2
        self.assertIsNone(self.acquire('T3', ['docs/a.md']))
        self.assertEqual(self.records()[-1]['event'], 'lease.expired')
        self.assertEqual(self.records()[-1]['data']['lease_id'], expired)
        before = self.path.read_bytes()
        self.assertIsNone(self.acquire('T3', ['docs/a.md']))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(len(self.records('lease.acquired')), 2)

    def test_release_expired_lease_records_expiry_without_release(self):
        identifier = self.acquire(ttl_s=1)
        self.now += 2
        self.assertFalse(self.release(identifier))
        self.assertFalse(self.release(identifier))
        self.assertEqual(len(self.records('lease.expired')), 1)
        self.assertEqual(self.records('lease.released'), [])

    def test_same_task_reacquires_but_own_leases_count_toward_limit(self):
        first = self.acquire()
        second = self.acquire()
        self.assertNotEqual(first, second)
        self.assertEqual(len(self.active()), 2)
        self.assertIsNone(self.acquire())
        self.assertTrue(self.release(first))
        third = self.acquire()
        self.assertNotIn(third, (None, first, second))

    def test_plans_and_unscoped_events_are_isolated(self):
        for plan in ('p', 'q', None):
            first = self.acquire(plan_id=plan)
            self.assertIsNotNone(first)
            self.assertIsNotNone(self.acquire('T2', ['docs/**'], plan_id=plan))
            self.assertIsNone(self.acquire('T3', ['tests/**'], plan_id=plan))
            self.assertEqual(len(self.active(plan)), 2)
            self.assertTrue(self.release(first, plan))
        self.assertEqual(len(self.active('q')), 1)
        self.assertEqual(len(self.active(None)), 1)
        self.assertTrue(all('plan_id' not in r['data'] for r in self.records() if r['data'].get('plan_id') is None))

    def test_invalid_or_altered_scope_rejected_before_open(self):
        email_scope = 'user' + chr(64) + 'example.com'
        for patterns in ([], [''], ['x' * 201], [1], 'src/**', [email_scope]):
            with self.subTest(patterns=patterns):
                with self.assertRaises(ValueError):
                    self.acquire(globs=patterns)
                self.assertFalse(self.path.exists())
        for ttl in (0, -1, True, 1.5, 2**53):
            with self.subTest(ttl=ttl), self.assertRaises(ValueError):
                self.acquire(ttl_s=ttl)
        with self.assertRaises(ValueError):
            self.acquire(plan_id='p' * 201)
        self.assertFalse(self.path.exists())
        self.assertIsNotNone(self.acquire(globs=['a' * 200]))

    def test_lease_ids_are_stored_redaction_safe_and_unique_per_plan(self):
        identifiers = []
        for task_id in ('T1', 'A._-9', 'T1'):
            identifier = self.acquire(task_id)
            self.assertEqual(identifier, self.records()[-1]['data']['lease_id'])
            identifiers.append(identifier)
            self.assertTrue(self.release(identifier))
        self.assertEqual(len(set(identifiers)), 3)
        self.assertEqual(identifiers, ['L1-T1', 'L2-A._-9', 'L3-T1'])

    def test_new_event_shapes_with_and_without_optional_plan(self):
        examples = {'lease.acquired': dict(holder='worker', globs=['src/**'], expires_s=10, lease_id='L1-T1'),
                    'lease.released': dict(lease_id='L1-T1'), 'lease.expired': dict(lease_id='L1-T1')}
        for event, data in examples.items():
            for scope in ({}, dict(plan_id='p')):
                fields = dict(data, **scope)
                self.assertEqual(self.log.append(event, 'T1', fields)['data'], fields)
            for key in data:
                fields = dict(data)
                del fields[key]
                with self.assertRaises(ValueError):
                    self.log.append(event, 'T1', fields)
        for expiry in (-1, True, 1.5, 2**53):
            with self.assertRaises(ValueError):
                self.log.append('lease.acquired', 'T1', dict(examples['lease.acquired'], expires_s=expiry))
        with self.assertRaises(ValueError):
            self.log.append('lease.released', 'T1', dict(lease_id='x', plan_id=1))

    def test_two_process_overlap_race_has_one_winner(self):
        script = '''
from datetime import datetime, timezone
import json
import sys
from orcexe import ledger, lease
log = ledger.Ledger(sys.argv[1], anchor=False,
                    clock=lambda: datetime.fromtimestamp(1000, timezone.utc))
print('ready', flush=True)
sys.stdin.readline()
result = lease.acquire(log, sys.argv[2], ['src/**'], holder='worker', ttl_s=10,
                       plan_id='p', clock=lambda: 1000)
print(json.dumps(result), flush=True)
'''
        env = dict(os.environ, PYTHONPATH=str(SOURCE), ORCEXE_LOAD_MAX='0')
        children = []
        try:
            for task_id in ('T1', 'T2'):
                children.append(subprocess.Popen([sys.executable, '-B', '-c', script, str(self.path), task_id],
                                                 env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                                 stderr=subprocess.PIPE, text=True))
            for child in children:
                self.assertEqual(child.stdout.readline().strip(), 'ready')
            for child in children:
                child.stdin.write('go\n')
                child.stdin.flush()
            results = []
            for child in children:
                out, err = child.communicate(timeout=30)
                self.assertEqual(child.returncode, 0, err)
                results.append(json.loads(out))
            self.assertEqual(sum(result is not None for result in results), 1)
            self.assertEqual(len(self.records('lease.acquired')), 1)
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                child.communicate()


class TransactionTests(LeaseFixture):
    def test_callback_scan_and_append_use_one_exclusively_locked_fd(self):
        self.acquire()
        real_lock, real_lines, real_write = ledger._lock, ledger._lines, self.log._write
        locked, scanned, written = [], [], []

        @contextmanager
        def lock(fd, exclusive=True):
            self.assertTrue(exclusive)
            with real_lock(fd, exclusive=exclusive):
                locked.append(fd)
                try:
                    yield
                finally:
                    locked.pop()

        def lines(handle):
            self.assertEqual(locked, [handle.fileno()])
            scanned.append(handle.fileno())
            yield from real_lines(handle)

        def write(fd, lines, size):
            self.assertEqual(locked, [fd])
            written.append(fd)
            return real_write(fd, lines, size)

        def callback(records):
            self.assertEqual(len(locked), 1)
            self.assertEqual(records, self.records_before)
            return [('lease.released', 'T1', dict(lease_id=records[0]['data']['lease_id'], plan_id='p'))]

        self.records_before = self.records()
        with mock.patch.object(ledger, '_lock', lock), mock.patch.object(ledger, '_lines', lines), \
                mock.patch.object(self.log, '_write', write), \
                mock.patch.object(self.log, 'records', side_effect=AssertionError('second descriptor')):
            result = self.log.transact(callback)
        self.assertEqual(scanned, written)
        self.assertEqual(result[0]['event'], 'lease.released')

    def test_batch_validation_and_callback_failure_write_nothing(self):
        self.acquire()
        before = self.path.read_bytes()
        with self.assertRaises(ValueError):
            self.log.transact(lambda records: [('lease.released', 'T1', dict(lease_id='L1-T1')),
                                               ('lease.acquired', 'T2', {})])
        self.assertEqual(self.path.read_bytes(), before)

        def broken(records):
            raise RuntimeError('callback failed')

        with self.assertRaises(RuntimeError):
            self.log.transact(broken)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.log.transact(lambda records: []), [])
        self.assertEqual(self.path.read_bytes(), before)

    def test_batch_sanitizes_all_events_and_preserves_chain(self):
        result = self.log.transact(lambda records: [
            ('lease.acquired', 'T1', dict(holder='worker', globs=['src/**'], expires_s=1010,
                                        lease_id='L1-T1', extra='dropped')),
            ('lease.released', 'T1', dict(lease_id='L1-T1'))])
        self.assertEqual(result, self.records())
        self.assertEqual(result[0]['data']['_dropped'], ['extra'])
        self.assertEqual([r['seq'] for r in result], [1, 2])

    def test_batch_reuses_anchor_cas_and_rolls_back_all_lines(self):
        self.acquire()
        before = self.path.read_bytes()
        # Use a fake anchor to exercise the real append path without Git state writes.
        digest = hashlib.sha256(before.splitlines()[-1]).hexdigest()
        anchor = mock.Mock()
        anchor.read.return_value = ('old', (1, digest))
        anchor.write.side_effect = ledger.HeadMismatch('head_moved')
        events = [('lease.expired', 'T1', dict(lease_id='L1-T1')),
                  ('lease.acquired', 'T2', dict(holder='worker', globs=['src/**'], expires_s=1010,
                                              lease_id='L2-T2'))]
        with mock.patch.object(self.log, '_anchor', return_value=anchor):
            with self.assertRaises(ledger.HeadMismatch):
                self.log.transact(lambda records: events)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(anchor.write.call_args.args[0][0], 3)
        self.assertEqual(anchor.write.call_args.args[1], 'old')

    def test_transaction_checks_session_trust_before_callback(self):
        self.acquire()
        with ledger.session():
            self.log.append('lease.released', 'T1', dict(lease_id='L1-T1'))
            other = ledger.Ledger(self.path, anchor=False, clock=self.log.clock)
            with mock.patch.object(ledger, '_SESSIONS', []):
                other.append('lease.expired', 'T1', dict(lease_id='L1-T1'))
            callback = mock.Mock(return_value=[])
            with self.assertRaises(ledger.ForeignRecord):
                self.log.transact(callback)
            callback.assert_not_called()


if __name__ == '__main__':
    unittest.main()
