"""TASK-011 SQLite fixtures only: no sockets, live credentials or transport."""
from __future__ import annotations

import copy
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
import socket
import sqlite3
import sys
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from telegram_bot import content, schedule_rules, state
from telegram_bot import sqlite_state_store as dbs
from telegram_bot.state_store import StateConflict, StateStoreError

BASE = datetime(2026, 12, 21, 21, tzinfo=timezone.utc)  # 00:00 MSK, fixture
COMMIT = "a" * 40


def uid():
    return str(uuid4())


def ts(at=BASE, minutes=0):
    return (at + timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")


class SQLiteTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / "state"
        self.path.mkdir(mode=0o700)
        self.cycle, self.run = uid(), uid()
        self.catalog = content.load_catalog(ROOT / "content/posts.json", ROOT)
        self.post = self.catalog["posts"][0]["id"]
        self.socket = patch.object(socket, "socket", side_effect=AssertionError("network forbidden"))
        self.socket.start()
        self.addCleanup(self.socket.stop)

    def init(self, **kwargs):
        return dbs.SQLiteStateStore.initialize(self.path, cycle_id=self.cycle,
                                              confirm=True, **kwargs)

    def plan(self, snapshot, due=10):
        return state.plan_slot(snapshot.state, slot_id=uid(), planned_at=ts(minutes=due),
                               at=ts(), run_id=self.run)

    def reserve(self, snapshot):
        slot = snapshot.state["plan_slots"][0]["slot_id"]
        attempt = uid()
        reserved = state.reserve_catalog_post(snapshot.state, self.catalog, ROOT,
                slot_id=slot, attempt_id=attempt, post_id=self.post,
                content_commit=COMMIT, at=ts(minutes=10), run_id=self.run)
        return slot, attempt, reserved

    def test_explicit_init_and_fixture_boundary(self):
        with self.assertRaises(StateStoreError):
            dbs.SQLiteStateStore.initialize(self.path, cycle_id=self.cycle, confirm=False)
        self.assertEqual(list(self.path.iterdir()), [])
        with self.assertRaises(StateStoreError):
            dbs.SQLiteStateStore(self.path)
        self.path.chmod(0o755)
        with self.assertRaises(StateStoreError):
            self.init()
        self.path.chmod(0o700)
        link = self.root / "link"
        link.symlink_to(self.path, target_is_directory=True)
        with self.assertRaises(StateStoreError):
            dbs.SQLiteStateStore.initialize(link, cycle_id=self.cycle, confirm=True)
        fake_git = self.root / ".git"
        fake_git.mkdir()
        with self.assertRaises(StateStoreError):
            self.init()
        fake_git.rmdir()
        store = self.init()
        self.assertEqual(store.read().state["revision"], 0)
        for file in self.path.iterdir():
            self.assertEqual(file.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(StateStoreError):
            self.init()
        self.assertEqual(dbs.SQLiteStateStore(self.path).read(), store.read())

    def test_cas_replay_identity_and_conflict(self):
        store = self.init()
        initial = store.read()
        planned = self.plan(initial)
        now = store.compare_and_swap(initial.sha, planned)
        slot, attempt, candidate = self.reserve(now)
        reserved = store.compare_and_swap(now.sha, candidate)
        confirmed = state.confirm(reserved.state, slot_id=slot, attempt_id=attempt,
                message_id=1, at=ts(minutes=11), confirmed_at=ts(minutes=11), run_id=self.run)
        done = store.compare_and_swap(reserved.sha, confirmed)
        reopened = dbs.SQLiteStateStore(self.path)
        self.assertEqual(reopened.identity, store.identity)
        self.assertEqual(reopened.read(), done)
        self.assertEqual([reopened.head_at(i) for i in range(4)],
                         [initial.sha, now.sha, reserved.sha, done.sha])
        self.assertTrue(reopened.verify_ancestor(now.sha, 1))
        self.assertFalse(reopened.verify_ancestor(initial.sha, 1))
        with self.assertRaises(StateStoreError):
            reopened.head_at(4)
        with self.assertRaises(StateConflict):
            reopened.compare_and_swap(now.sha, candidate)
        with sqlite3.connect(self.path / dbs.DB_NAME) as db:
            rows = db.execute("SELECT event FROM journal ORDER BY revision").fetchall()
        self.assertEqual(len(rows), 3)
        self.assertEqual([state._json(e) for e in confirmed["journal"]], [x[0] for x in rows])
        self.assertEqual(reopened.capacity()["journal_bytes"], sum(len(x[0]) for x in rows))

    def test_invalid_candidate_not_persisted(self):
        store = self.init()
        first = store.read()
        valid = self.plan(first)
        fake = copy.deepcopy(valid)
        fake["plan_slots"][0]["status"] = "confirmed"
        with self.assertRaises(StateStoreError):
            store.compare_and_swap(first.sha, fake)
        two = state.plan_slot(valid, slot_id=uid(), planned_at=ts(minutes=20),
                              at=ts(), run_id=self.run)
        with self.assertRaises(StateStoreError):
            store.compare_and_swap(first.sha, two)
        self.assertEqual(first, store.read())
        self.assertEqual(store.compare_and_swap(first.sha, valid).state, valid)

    def test_two_independent_contenders_one_winner(self):
        store = self.init()
        initial = store.read()
        proposals = [self.plan(initial, due=10), self.plan(initial, due=20)]
        barrier = Barrier(2)

        def compete(candidate):
            worker = dbs.SQLiteStateStore(self.path)
            barrier.wait(timeout=5)
            try:
                return worker.compare_and_swap(initial.sha, candidate)
            except StateConflict:
                return "conflict"

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(compete, proposals))
        self.assertEqual(sum(r == "conflict" for r in outcomes), 1)
        self.assertEqual(store.read().state["revision"], 1)
        self.assertIn(store.read().state, proposals)

    def test_anchor_mismatch_rollback_is_hold_and_never_repaired(self):
        store = self.init()
        original = (self.path / dbs.DB_NAME).read_bytes()
        first = store.read()
        store.compare_and_swap(first.sha, self.plan(first))
        anchor = (self.path / dbs.ANCHOR_NAME).read_bytes()
        (self.path / dbs.DB_NAME).write_bytes(original)
        with self.assertRaises(StateStoreError):
            store.read()
        with self.assertRaises(StateStoreError):
            dbs.SQLiteStateStore(self.path)
        self.assertEqual((self.path / dbs.ANCHOR_NAME).read_bytes(), anchor)

    def test_surviving_process_rejects_joint_disk_rollback(self):
        store = self.init()
        original_db = (self.path / dbs.DB_NAME).read_bytes()
        original_anchor = (self.path / dbs.ANCHOR_NAME).read_bytes()
        first = store.read()
        store.compare_and_swap(first.sha, self.plan(first))
        (self.path / dbs.DB_NAME).write_bytes(original_db)
        (self.path / dbs.ANCHOR_NAME).write_bytes(original_anchor)
        with self.assertRaises(StateStoreError):
            store.read()
        # The documented limitation: a fresh process cannot prove that a
        # coherent old pair was restored without an external monotonic witness.
        self.assertEqual(dbs.SQLiteStateStore(self.path).read(), first)

    def test_commit_then_anchor_failure_blocks_after_restart(self):
        store = self.init()
        first = store.read()
        with patch.object(dbs, "_write_anchor", side_effect=OSError("lost anchor commit")):
            with self.assertRaises(StateStoreError):
                store.compare_and_swap(first.sha, self.plan(first))
        # SQLite transaction committed; anchor never advanced. Do not recover
        # to either stale or advanced head automatically.
        with sqlite3.connect(self.path / dbs.DB_NAME) as db:
            self.assertEqual(db.execute("SELECT revision FROM metadata").fetchone()[0], 1)
        with self.assertRaises(StateStoreError):
            dbs.SQLiteStateStore(self.path)
        with self.assertRaises(StateStoreError):
            store.compare_and_swap(first.sha, self.plan(first))

    def test_anchor_absence_or_tampered_chain_fails_closed(self):
        store = self.init()
        first = store.read()
        store.compare_and_swap(first.sha, self.plan(first))
        # Deliberately tamper with fixture DB outside the public adapter.
        with sqlite3.connect(self.path / dbs.DB_NAME) as db:
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("DELETE FROM journal")
            db.execute("DROP TRIGGER journal_no_update")
            db.execute("UPDATE journal SET event_sha256=? WHERE revision=1", ("f" * 64,))
            db.execute(dbs.SCHEMA["journal_no_update"])
        with self.assertRaises(StateStoreError):
            store.read()
        (self.path / dbs.ANCHOR_NAME).unlink()
        with self.assertRaises(StateStoreError):
            dbs.SQLiteStateStore(self.path)
        self.assertFalse((self.path / dbs.ANCHOR_NAME).exists())

    def test_bounded_admission_saves_unknown_and_manual_result_capacity(self):
        store = self.init(max_events=5)
        first = store.read()
        planned = store.compare_and_swap(first.sha, self.plan(first))
        slot, attempt, reserved_candidate = self.reserve(planned)
        reserved = store.compare_and_swap(planned.sha, reserved_candidate)
        cap = store.capacity()
        self.assertEqual(cap["remaining_events"], dbs.OUTCOME_EVENTS)
        self.assertEqual(cap["ordinary_event_headroom"], 0)
        unrelated = state.plan_slot(reserved.state, slot_id=uid(), planned_at=ts(minutes=25),
                                    at=ts(minutes=10), run_id=self.run)
        with self.assertRaises(StateStoreError):
            store.compare_and_swap(reserved.sha, unrelated)
        unknown = store.compare_and_swap(reserved.sha,
            state.mark_unknown(reserved.state, slot_id=slot, attempt_id=attempt, reason="timeout",
                               at=ts(minutes=11), run_id=self.run))
        reconciled = store.compare_and_swap(unknown.sha,
            state.reconcile_confirmed(unknown.state, slot_id=slot, attempt_id=attempt,
                message_id=2, confirmed_at=ts(minutes=11), owner_approved=True,
                at=ts(minutes=12), run_id=self.run))
        with self.assertRaises(StateStoreError):
            store.compare_and_swap(reconciled.sha,
                state.plan_slot(reconciled.state, slot_id=uid(), planned_at=ts(minutes=25),
                                at=ts(minutes=12), run_id=self.run))
        self.assertEqual(dbs.SQLiteStateStore(self.path).read(), reconciled)
        self.assertEqual(reconciled.state["plan_slots"][0]["status"], "confirmed")

    def assignments(self, day, count=72):
        at = BASE + timedelta(days=day)
        return [{"slot_id": uid(), "planned_at": ts(at, minutes=2 + n * 20),
                 "post_id": uid(), "content_commit": COMMIT, "content_digest": "1" * 64,
                 "base_digest": "2" * 64, "variant_id": uid(), "variant_type": "plain",
                 "variant_digest": "3" * 64, "media_sha256": None, "cta_planned": False,
                 "payload_digest": "4" * 64} for n in range(count)]

    def schedule(self, current, assignments, day=0):
        at = BASE + timedelta(days=day)
        return state.schedule_day(current, date=schedule_rules.local_day(at),
                profile={**schedule_rules.profile_defaults(), "daily_limit": 72}, seed=day, assignments=assignments,
                at=ts(at), run_id=self.run)

    def test_byte_capacity_reserves_resolution_and_rejects_larger_plan(self):
        assignments = self.assignments(0, 9)
        genesis = state.initial_state(self.cycle)
        upgraded = state.upgrade_schedule(genesis, owner_approved=True, at=ts(), run_id=self.run)
        planned = self.schedule(upgraded, assignments)
        # Exact journal size before reservation + expected same-length reservation
        # event + reserved bytes. The cap must keep a full outcome budget.
        assignment = assignments[0]
        attempt = uid()
        reserved = state.reserve_scheduled(planned, assignment=assignment,
            slot_id=assignment["slot_id"], attempt_id=attempt,
            at=assignment["planned_at"], run_id=self.run)
        bound = sum(len(state._json(e)) for e in reserved["journal"]) + dbs.OUTCOME_BYTES
        store = self.init(max_journal_bytes=bound)
        first = store.read()
        upgrade = store.compare_and_swap(first.sha, upgraded)
        too_many = self.schedule(upgraded, self.assignments(0, 72))
        with self.assertRaises(StateStoreError):
            store.compare_and_swap(upgrade.sha, too_many)
        planned_saved = store.compare_and_swap(upgrade.sha, planned)
        reserved_saved = store.compare_and_swap(planned_saved.sha, reserved)
        self.assertEqual(store.capacity()["remaining_journal_bytes"], dbs.OUTCOME_BYTES)
        self.assertEqual(store.capacity()["ordinary_byte_headroom"], 0)
        rejected = state.reject(reserved, slot_id=assignment["slot_id"], attempt_id=attempt,
                   reason="media_invalid", retry_after=None, at=ts(minutes=3), run_id=self.run)
        reject_saved = store.compare_and_swap(reserved_saved.sha, rejected)
        quarantine = state.quarantine_post(rejected, slot_id=assignment["slot_id"],
                     post_id=assignment["post_id"], content_commit=COMMIT,
                     content_digest=assignment["content_digest"], reason="media_invalid",
                     at=ts(minutes=4), run_id=self.run)
        self.assertEqual(store.compare_and_swap(reject_saved.sha, quarantine).state, quarantine)

    def test_over_legacy_one_mib_projection_stored_as_single_append_rows(self):
        store = self.init()
        head = store.read()
        head = store.compare_and_swap(head.sha, state.upgrade_schedule(head.state,
                    owner_approved=True, at=ts(), run_id=self.run))
        # Dense planned days only, no deliveries. Legacy remote adapter rejects
        # a >1MiB projection. Here the persisted rows are only individual events.
        for day in range(10):
            candidate = self.schedule(head.state, self.assignments(day), day)
            head = store.compare_and_swap(head.sha, candidate)
            if len(state.encode_state(head.state)) > 1_048_576:
                break
        projection_bytes = len(state.encode_state(head.state))
        self.assertGreater(projection_bytes, 1_048_576)
        self.assertEqual(dbs.SQLiteStateStore(self.path).read(), head)
        self.assertLess(store.capacity()["journal_bytes"], projection_bytes)
        self.assertEqual(store.capacity()["used_events"], head.state["revision"])


if __name__ == "__main__":
    unittest.main()
