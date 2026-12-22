"""TASK-011: independent durable marker. Synthetic state only, no network."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from telegram_bot import durable_gate as gate, state
from telegram_bot.sqlite_state_store import SQLiteStateStore


def uid():
    return str(uuid4())


BASE = '2026-12-22T01:00:00Z'
DUE = '2026-12-22T01:10:00Z'
RESULT = '2026-12-22T01:11:00Z'
class DurableGateTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        self.gate_dir = self.root / 'gate'
        self.gate_dir.mkdir(mode=0o700)
        self.run_id, self.slot_id, self.attempt_id = uid(), uid(), uid()
        self.post_id = uid()
        self.new_store()
        for target in ('socket.socket', 'socket.create_connection', 'http.client.HTTPSConnection'):
            guard = patch(target, side_effect=AssertionError('network forbidden'))
            guard.start(); self.addCleanup(guard.stop)

    def new_store(self):
        d = self.root / ('state-' + uid()); d.mkdir(mode=0o700)
        self.store = SQLiteStateStore.initialize(d, cycle_id=uid(), confirm=True)
        self.plan = state.plan_slot(self.store.read().state, slot_id=self.slot_id,
                    planned_at=DUE, at=BASE, run_id=self.run_id)
        self.append_state(self.plan)
        self.prior_sha = self.store.read().sha
        self.store_identity = self.store.identity

    def append_state(self, result):
        self.store.compare_and_swap(self.store.read().sha, result)

    def init(self, arm=True):
        g = gate.DurableGate.initialize(self.gate_dir, store_identity=self.store_identity, confirm_offline=True)
        if arm:
            g.arm(confirm_fixture=True)
        return g

    def acquire(self, g, **changes):
        fields = dict(run_id=self.run_id, slot_id=self.slot_id, attempt_id=self.attempt_id,
                      expected_state_sha=self.prior_sha, expected_revision=self.plan['revision'])
        fields.update(changes)
        return g.acquire(**fields)

    def reserve(self, **changes):
        fields = dict(slot_id=self.slot_id, attempt_id=self.attempt_id, post_id=self.post_id,
                      content_commit='b'*40, content_digest='c'*64)
        run = changes.pop('run_id', self.run_id)
        fields.update(changes)
        result = state._append(self.store.read().state, 'reserve', DUE, run, **fields)
        self.append_state(result)
        return result

    def confirm(self, **changes):
        values = dict(slot_id=self.slot_id, attempt_id=self.attempt_id, message_id=1,
                      confirmed_at=RESULT, at=RESULT, run_id=self.run_id)
        values.update(changes)
        result = state.confirm(self.store.read().state, **values)
        self.append_state(result)
        return result

    def reject(self, reason='permanent_rejected'):
        retry = '2026-12-22T01:12:00Z' if reason == 'rate_limited' else None
        result = state.reject(self.store.read().state, slot_id=self.slot_id, attempt_id=self.attempt_id,
                      reason=reason, retry_after=retry, at=RESULT, run_id=self.run_id)
        self.append_state(result)
        return result

    def resolve(self, g, lease, **changes):
        fields = dict(store=self.store)
        fields.update(changes)
        if 'expected_result_sha' not in fields:
            fields['expected_result_sha'] = self.store.read().sha
        return g.resolve(lease, **fields)

    def test_explicit_init_and_fixture_arm_once_only(self):
        with self.assertRaises(gate.GateError):
            gate.DurableGate.initialize(self.gate_dir, store_identity=self.store_identity, confirm_offline=False)
        self.assertEqual(list(self.gate_dir.iterdir()), [])
        g = self.init(arm=False)
        self.assertTrue(g.status().held)
        self.assertTrue(g.status().blocked)
        with self.assertRaises(gate.GateError): self.acquire(g)
        with self.assertRaises(gate.GateError): g.arm(confirm_fixture=1)
        self.assertEqual(g.status().revision, 0)
        self.assertFalse(g.arm(confirm_fixture=True).blocked)
        with self.assertRaises(gate.GateError): g.arm(confirm_fixture=True)
        with self.assertRaises(gate.GateError): self.init()
        self.assertEqual({p.name for p in self.gate_dir.iterdir()}, {gate.DB_NAME, gate.ANCHOR_NAME})
        for p in self.gate_dir.iterdir(): self.assertEqual(p.stat().st_mode & 0o777, 0o600)

    def test_persistent_marker_and_duplicate_attempt_not_reused(self):
        g = self.init()
        marker = self.acquire(g)
        self.assertEqual(marker.store_identity, self.store_identity)
        restarted = gate.DurableGate(self.gate_dir)
        self.assertEqual(restarted.verify_active(marker).outstanding, marker)
        self.assertTrue(restarted.status().blocked)
        with self.assertRaises(gate.GateError): self.acquire(restarted, attempt_id=uid())
        self.reserve(); self.confirm()
        result = self.resolve(restarted, marker)
        self.assertFalse(result.blocked)
        self.assertIsNone(gate.DurableGate(self.gate_dir).status().outstanding)
        with self.assertRaises(gate.GateError): self.acquire(restarted)
        with self.assertRaises(gate.GateError): restarted.verify_active(marker)

    def test_confirm_or_explicit_permanent_reject_can_release(self):
        g = self.init()
        lease = self.acquire(g)
        self.reserve(); self.reject()
        result = self.resolve(g, lease)
        self.assertFalse(result.blocked)
        self.assertEqual(result.revision, 3)

    def test_retry_after_rejection_can_release_but_state_enforces_retry(self):
        g = self.init()
        lease = self.acquire(g)
        self.reserve(); self.reject('rate_limited')
        self.assertFalse(self.resolve(g, lease).blocked)
        self.assertEqual(self.store.read().state['plan_slots'][0]['attempts'][-1]['retry_after'],
                         '2026-12-22T01:12:00Z')

    def test_medium_rejection_requires_matching_quarantine(self):
        g = self.init(); lease = self.acquire(g)
        self.reserve(); self.reject('media_invalid')
        with self.assertRaises(gate.GateError): self.resolve(g, lease)
        result = state.quarantine_post(self.store.read().state, slot_id=self.slot_id,
                     post_id=self.post_id, content_commit='b'*40, content_digest='c'*64,
                     reason='media_invalid', at=RESULT, run_id=self.run_id)
        self.append_state(result)
        self.assertFalse(self.resolve(g, lease).blocked)

    def test_unknown_and_owner_reconciled_cannot_auto_release_marker(self):
        g = self.init(); lease = self.acquire(g)
        self.reserve()
        result = state.mark_unknown(self.store.read().state, slot_id=self.slot_id,
                    attempt_id=self.attempt_id, reason='timeout', at=RESULT, run_id=self.run_id)
        self.append_state(result)
        with self.assertRaises(gate.GateError): self.resolve(g, lease)
        self.assertEqual(gate.DurableGate(self.gate_dir).status().outstanding,lease)
        # Even a state operator's later reconciliation is NOT an auto-release.
        revised = state._append(result, 'reconcile_confirmed', RESULT, self.run_id,
                    slot_id=self.slot_id, attempt_id=self.attempt_id,
                    message_id=1, confirmed_at=RESULT, owner_approved=True)
        self.append_state(revised)
        with self.assertRaises(gate.GateError): self.resolve(g, lease)
        self.assertTrue(g.status().blocked)

    def test_auth_failure_and_target_failure_hold_even_definitive_result(self):
        for index, reason in enumerate(('auth_invalid','target_invalid')):
            with self.subTest(reason=reason):
                self.new_store()
                d = self.root / f'gate-{index}'; d.mkdir(mode=0o700)
                g = gate.DurableGate.initialize(d, store_identity=self.store_identity, confirm_offline=True)
                g.arm(confirm_fixture=True)
                lease = self.acquire(g)
                self.reserve(); self.reject(reason)
                with self.assertRaises(gate.GateError): self.resolve(g, lease)
                self.assertEqual(gate.DurableGate(d).status().outstanding, lease)

    def test_manual_hold_sticky_while_marker_active(self):
        g = self.init(); lease = self.acquire(g)
        held = g.hold()
        self.assertTrue(held.held)
        self.assertTrue(held.blocked)
        self.assertEqual(held.outstanding, lease)
        r = gate.DurableGate(self.gate_dir)
        with self.assertRaises(gate.GateError): r.verify_active(lease)
        with self.assertRaises(gate.GateError): r.arm(confirm_fixture=True)
        self.reserve(); self.confirm()
        with self.assertRaises(gate.GateError): self.resolve(r, lease)
        self.assertEqual(r.hold(), held)

    def test_manual_hold_before_arm_never_opens(self):
        g = self.init(arm=False)
        held = g.hold()
        self.assertTrue(held.blocked)
        with self.assertRaises(gate.GateError): g.arm(confirm_fixture=True)

    def test_invalid_identity_shape_and_stale_or_forged_lease(self):
        g = self.init()
        before = g.status()
        for fields in ({'run_id':'not-uuid'},{'slot_id':uid().upper()}, {'attempt_id':False},
                       {'expected_state_sha':'0'*40},{'expected_revision':True}, {'expected_revision':-1}):
            with self.subTest(fields=fields), self.assertRaises(gate.GateError): self.acquire(g, **fields)
        self.assertEqual(g.status(), before)
        lease = self.acquire(g)
        bad = replace(lease, run_id=uid())
        with self.assertRaises(gate.GateError): g.verify_active(bad)
        self.reserve(); self.confirm()
        with self.assertRaises(gate.GateError): self.resolve(g, bad)
        self.assertEqual(g.status().outstanding, lease)

    def test_exact_verified_start_and_result_sha_and_store_identity(self):
        g = self.init(); lease = self.acquire(g)
        self.reserve(); self.confirm()
        with self.assertRaises(gate.GateError): self.resolve(g, lease, expected_result_sha='d'*40)
        other = self.root / 'foreign-state'; other.mkdir(mode=0o700)
        foreign = SQLiteStateStore.initialize(other, cycle_id=uid(), confirm=True)
        with self.assertRaises(gate.GateError): self.resolve(g, lease, store=foreign)
        with self.assertRaises(gate.GateError): self.resolve(g, lease, store=object())
        with patch.object(SQLiteStateStore, 'head_at', return_value='f'*40):
            with self.assertRaises(gate.GateError): self.resolve(g, lease)
        self.assertEqual(g.status().outstanding, lease)
        self.assertFalse(self.resolve(g, lease).blocked)

    def test_result_from_wrong_run_and_unrelated_advance_rejected(self):
        g = self.init(); lease = self.acquire(g)
        self.reserve(run_id=uid()); self.confirm()
        with self.assertRaises(gate.GateError): self.resolve(g, lease)
        self.assertEqual(g.status().outstanding, lease)

    def test_unrelated_event_after_definitive_result_rejected(self):
        g = self.init(); lease = self.acquire(g)
        # Correct reserve + confirm but an unrelated journal append after it.
        self.reserve(); result = self.confirm()
        self.append_state(state.plan_slot(result, slot_id=uid(), planned_at='2026-12-22T01:20:00Z',
                                         at=RESULT, run_id=self.run_id))
        with self.assertRaises(gate.GateError): self.resolve(g, lease)
        self.assertEqual(g.status().outstanding, lease)

    def test_result_readback_uncertain_after_known_commit_marker_stays(self):
        g = self.init(); lease = self.acquire(g)
        self.reserve(); self.confirm()
        actual = self.store.read()
        with patch.object(SQLiteStateStore, 'read', side_effect=OSError('synthetic readback failure')):
            with self.assertRaises(gate.GateError): self.resolve(g, lease, expected_result_sha=actual.sha)
        self.assertEqual(gate.DurableGate(self.gate_dir).status().outstanding, lease)
        with self.assertRaises(gate.GateError): self.acquire(g, attempt_id=uid())

    def test_acquire_readback_failure_committed_marker_blocks_restart(self):
        g = self.init()
        original = g._read_verified
        seen = 0
        def fail_second(db, fd):
            nonlocal seen
            seen += 1
            if seen == 2: raise OSError('synthetic readback failure')
            return original(db, fd)
        with patch.object(g, '_read_verified', side_effect=fail_second):
            with self.assertRaises(gate.GateError): self.acquire(g)
        restarted = gate.DurableGate(self.gate_dir)
        self.assertTrue(restarted.status().blocked)
        self.assertEqual(restarted.status().outstanding.attempt_id, self.attempt_id)
        with self.assertRaises(gate.GateError): self.acquire(restarted, attempt_id=uid())

    def test_anchor_write_uncertain_and_database_rollback_fail_closed(self):
        g = self.init()
        # Failure AFTER committed marker but BEFORE high-water write.
        with patch('telegram_bot.durable_gate._write_anchor', side_effect=OSError('synthetic fsync failure')):
            with self.assertRaises(gate.GateError): self.acquire(g)
        with self.assertRaises(gate.GateError): gate.DurableGate(self.gate_dir)
        with self.assertRaises(gate.GateError): g.status()

    def test_old_database_or_anchor_corruption_rejected(self):
        g = self.init()
        backup = self.root / 'stale-db'
        shutil.copyfile(g.path, backup)
        lease = self.acquire(g)
        shutil.copyfile(backup, g.path)
        with self.assertRaises(gate.GateError): gate.DurableGate(self.gate_dir)
        # Independent gate, tampered projection/high-water metadata.
        d = self.root / 'other'; d.mkdir(mode=0o700)
        h = gate.DurableGate.initialize(d, store_identity=self.store_identity, confirm_offline=True)
        h.arm(confirm_fixture=True)
        anchor = d / gate.ANCHOR_NAME
        record = json.loads(anchor.read_bytes()); record['revision'] = True
        anchor.write_bytes(gate._canonical(record))
        with self.assertRaises(gate.GateError): h.status()

    def test_corrupt_database_schema_or_missing_file_rejected(self):
        g = self.init()
        with sqlite3.connect(g.path) as db:
            with self.assertRaises(sqlite3.DatabaseError): db.execute('DELETE FROM gate_events')
            db.execute('DROP TRIGGER gate_no_delete')
        with self.assertRaises(gate.GateError): g.status()
        with self.assertRaises(gate.GateError): gate.DurableGate(self.gate_dir)
        d = self.root / 'empty'; d.mkdir(mode=0o700)
        with self.assertRaises(gate.GateError): gate.DurableGate(d)
        self.assertEqual(list(d.iterdir()), [])

    def test_capacity_reserved_before_acquire(self):
        g = self.init()
        with patch('telegram_bot.durable_gate._MAX_EVENTS', 4):
            with self.assertRaises(gate.GateError): self.acquire(g)
        self.assertIsNone(g.status().outstanding)

    def test_concurrent_acquisitions_one_winner(self):
        g = self.init()
        left = gate.DurableGate(self.gate_dir); right = gate.DurableGate(self.gate_dir)
        barrier = Barrier(2)
        def attempt(obj):
            barrier.wait(timeout=3)
            try:
                return self.acquire(obj, attempt_id=uid())
            except gate.GateError:
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            a = pool.submit(attempt,left); b = pool.submit(attempt,right)
            results = [a.result(timeout=5), b.result(timeout=5)]
        winners = [r for r in results if r is not None]
        self.assertEqual(len(winners),1)
        self.assertEqual(g.status().outstanding,winners[0])

    def test_unsafe_root_or_database_permissions(self):
        g = self.init()
        g.path.chmod(0o644)
        with self.assertRaises(gate.GateError): g.status()
        unsafe = self.root / 'bad'; unsafe.mkdir(mode=0o755)
        with self.assertRaises(gate.GateError):
            gate.DurableGate.initialize(unsafe, store_identity=self.store_identity, confirm_offline=True)
        self.assertEqual(list(unsafe.iterdir()), [])
        link = self.root/'link'; link.symlink_to(self.gate_dir, target_is_directory=True)
        with self.assertRaises(gate.GateError): gate.DurableGate(link)


if __name__ == '__main__':
    unittest.main()
