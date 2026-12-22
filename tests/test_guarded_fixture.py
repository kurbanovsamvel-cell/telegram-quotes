"""TASK-011 integration: real local SQLite CAS + separate durable gate + mock publisher."""
from __future__ import annotations

import copy
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import hashlib
from pathlib import Path
import tempfile
from threading import Event
import unittest
from unittest.mock import patch
from uuid import uuid4

from telegram_bot import content, scheduler, state, schedule_rules as rules
from telegram_bot.durable_gate import DurableGate, GateError
from telegram_bot.sqlite_state_store import SQLiteStateStore
from telegram_bot.state_store import StateStoreError
from telegram_bot.guarded_fixture import GuardedFixturePublisher, GuardedFixtureError, _SyntheticTransport

ROOT = Path(__file__).resolve().parents[1]
BASE = datetime(2026,12,21,21,tzinfo=timezone.utc)  # 22 Dec MSK midnight
COMMIT = "a"*40


def uid():
    return str(uuid4())


def ts(at):
    return at.isoformat().replace("+00:00","Z")


class GuardedIntegrationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root/"source"
        self.source.mkdir()
        (self.source/"images").mkdir()
        self.state_root = self.root/"state"
        self.gate_root = self.root/"gate"
        self.state_root.mkdir(mode=0o700); self.gate_root.mkdir(mode=0o700)
        self.catalog = content.load_catalog(ROOT/"content/posts.json", ROOT)
        self.catalog["posts"] = copy.deepcopy(self.catalog["posts"][:3])
        self.profile = rules.profile_defaults()
        self.profile.update(allowed_hours=[0],min_per_hour=3,max_per_hour=3,daily_limit=3,
                             max_branded_cards_per_day=1,max_branded_videos_per_day=1,cta_percent=0)
        self.cycle,self.run = uid(),uid()
        self.store = SQLiteStateStore.initialize(self.state_root,cycle_id=self.cycle,confirm=True)
        s = self.store.read()
        self.store.compare_and_swap(s.sha,state.upgrade_schedule(s.state,owner_approved=True,at=ts(BASE),run_id=self.run))
        self.variants = []
        for method in ("socket.socket","socket.create_connection","http.client.HTTPSConnection","urllib.request.urlopen"):
            guard = patch(method,side_effect=AssertionError("network forbidden"))
            guard.start();self.addCleanup(guard.stop)
        self.gate = DurableGate.initialize(self.gate_root,store_identity=self.store.identity,confirm_offline=True)

    def plan(self, media=False):
        if media:
            # Only synthetic file header fixture, never owner artwork/license.
            p = self.catalog["posts"][0]
            raw = b"\x89PNG\r\n\x1a\nfixture"
            (self.source/"images/card.png").write_bytes(raw)
            self.variants = [{"variant_id":uid(),"post_id":p["id"],"variant_type":"card",
                              "media":"images/card.png","media_sha256":hashlib.sha256(raw).hexdigest(),
                              "status":"approved","editorial_approved":True,"rights_approved":True,
                              "logo_approved":True,"duration_seconds":None,"audio_approved":False}]
        self.gate.arm(confirm_fixture=True)
        # Actual existing scheduler planning logic, no client.
        planned = scheduler.Scheduler(store=self.store,client=None,clock=lambda:BASE).plan_day(
            self.catalog,self.variants,self.source,content_commit=COMMIT,
            profile=self.profile,seed=7,run_id=self.run)
        self.slots = planned.state["plan_slots"]
        return planned

    def engine(self):
        return GuardedFixturePublisher(store=SQLiteStateStore(self.state_root),gate=DurableGate(self.gate_root))

    def simulate(self, slot=None, *, at=None, scenario="confirmed", confirm=True, attempt=None):
        slot = self.slots[0] if slot is None else slot
        return self.engine().simulate_slot(self.catalog,self.variants,self.source,content_commit=COMMIT,
                slot_id=slot["slot_id"],attempt_id=attempt or uid(),run_id=self.run,
                at=rules.parse_at(slot["planned_at"]) if at is None else at,
                scenario=scenario,confirm_fixture=confirm)

    def assert_blocked(self):
        self.assertTrue(DurableGate(self.gate_root).status().blocked)
        result = self.simulate(self.slots[1])
        self.assertEqual(result["status"],"blocked")
        self.assertEqual(result["simulated_transport_calls"],0)
        self.assertEqual(result["real_transport_calls"],0)

    def test_explicit_arm_preview_confirmation_and_restart(self):
        self.assertTrue(self.gate.status().blocked)
        plan = self.plan()
        self.assertFalse(self.gate.status().blocked)
        result = self.simulate(confirm=False)
        self.assertEqual(result["status"],"would_simulate")
        self.assertEqual(self.store.read().sha,plan.sha)
        self.assertIsNone(self.gate.status().outstanding)
        result = self.simulate()
        self.assertEqual(result["status"],"simulated_confirmed")
        self.assertEqual(result["simulated_transport_calls"],1)
        self.assertFalse(result["gate_blocked"])
        self.assertEqual(self.store.read().state["plan_slots"][0]["status"],"confirmed")
        self.assertIsNone(DurableGate(self.gate_root).status().outstanding)
        self.assertEqual(self.simulate()["simulated_transport_calls"],0)
        self.assertEqual(self.simulate(self.slots[1])["status"],"simulated_confirmed")

    def test_unknown_sticks_on_restart(self):
        self.plan()
        result = self.simulate(scenario="timeout")
        self.assertEqual(result["status"],"simulated_unknown")
        self.assertTrue(result["gate_blocked"])
        self.assertEqual(self.store.read().state["plan_slots"][0]["status"],"unknown")
        self.assertIsNotNone(DurableGate(self.gate_root).status().outstanding)
        self.assert_blocked()

    def test_confirmed_state_but_lost_result_ack_still_blocks(self):
        self.plan()
        real = SQLiteStateStore.compare_and_swap
        def lose_after_commit(store, expected, candidate):
            result = real(store,expected,candidate)
            if candidate["journal"][-1]["action"]=="confirm":
                raise StateStoreError("synthetic lost confirmation readback")
            return result
        with patch.object(SQLiteStateStore,"compare_and_swap",lose_after_commit):
            with self.assertRaises(GuardedFixtureError):
                self.simulate()
        # The old state-only check would see confirmed, but independent marker
        # survives and prohibits next tick even if confirmation was committed.
        self.assertEqual(self.store.read().state["plan_slots"][0]["status"],"confirmed")
        self.assertIsNotNone(DurableGate(self.gate_root).status().outstanding)
        self.assert_blocked()

    def test_reservation_ack_loss_zero_transport(self):
        self.plan()
        real = SQLiteStateStore.compare_and_swap
        def lose_after_commit(store, expected, candidate):
            result = real(store,expected,candidate)
            if candidate["journal"][-1]["action"]=="reserve_scheduled":
                raise StateStoreError("synthetic lost reservation readback")
            return result
        with patch.object(SQLiteStateStore,"compare_and_swap",lose_after_commit), \
             patch.object(_SyntheticTransport,"send",side_effect=AssertionError("must not simulate")) as fake:
            with self.assertRaises(GuardedFixtureError):
                self.simulate()
            fake.assert_not_called()
        self.assertEqual(self.store.read().state["plan_slots"][0]["status"],"reserved")
        self.assert_blocked()

    def test_acquire_ack_loss_zero_reservation_or_transport(self):
        plan = self.plan()
        real = DurableGate.acquire
        def lose_after_acquire(gate, **kwargs):
            real(gate,**kwargs)
            raise RuntimeError("synthetic acquire response lost")
        with patch.object(DurableGate,"acquire",lose_after_acquire), \
             patch.object(_SyntheticTransport,"send",side_effect=AssertionError("must not simulate")) as fake:
            with self.assertRaises(GuardedFixtureError):
                self.simulate()
            fake.assert_not_called()
        self.assertEqual(self.store.read().sha,plan.sha)
        self.assert_blocked()

    def test_manual_hold_during_request_persists_receipt_without_reopening_gate(self):
        self.plan()
        real = _SyntheticTransport.send
        def hold_after_send(transport,request):
            response = real(transport,request)
            DurableGate(self.gate_root).hold()
            return response
        with patch.object(_SyntheticTransport,"send",hold_after_send):
            with self.assertRaises(GuardedFixtureError):
                self.simulate()
        self.assertEqual(self.store.read().state["plan_slots"][0]["status"],"confirmed")
        self.assertTrue(self.gate.status().held)
        self.assert_blocked()

    def test_rate_limit_retry_after_proven_rejection(self):
        self.plan()
        due = rules.parse_at(self.slots[0]["planned_at"])
        first = self.simulate(scenario="rate_limited")
        self.assertEqual(first["status"],"simulated_rejected")
        self.assertFalse(first["gate_blocked"])
        self.assertEqual(self.simulate(at=due+timedelta(seconds=30))["simulated_transport_calls"],0)
        result = self.simulate(at=due+timedelta(seconds=60))
        self.assertEqual(result["status"],"simulated_confirmed")
        self.assertFalse(result["gate_blocked"])

    def test_auth_failure_durable_hold(self):
        self.plan()
        result = self.simulate(scenario="auth_invalid")
        self.assertEqual(result["outcome_reason"],"auth_invalid")
        self.assertTrue(result["gate_blocked"])
        self.assert_blocked()

    def test_media_rejection_quarantine_then_release(self):
        self.plan(media=True)
        self.assertEqual(self.slots[0]["assignment"]["variant_type"],"card")
        result = self.simulate(scenario="media_invalid")
        self.assertEqual(result["outcome_reason"],"media_invalid")
        self.assertFalse(result["gate_blocked"])
        self.assertEqual(self.store.read().state["plan_slots"][0]["status"],"quarantined")

    def test_wrong_store_and_concurrent_attempts(self):
        self.plan()
        wrong = self.root/"other"
        wrong.mkdir(mode=0o700)
        other = SQLiteStateStore.initialize(wrong,cycle_id=self.cycle,confirm=True)
        with self.assertRaises(GuardedFixtureError):
            GuardedFixturePublisher(store=other,gate=self.gate)
        acquired = Event()
        continue_winner = Event()
        real_acquire = DurableGate.acquire
        def pause_after_marker(gate, **kwargs):
            lease = real_acquire(gate, **kwargs)
            # The lock has been released, but the durable marker is already
            # committed. Keep the winning run at this exact boundary while the
            # competing process tries to acquire its own marker.
            acquired.set()
            if not continue_winner.wait(timeout=5):
                raise AssertionError("fixture barrier timed out")
            return lease
        def run():
            try:
                return self.simulate()["simulated_transport_calls"]
            except (GuardedFixtureError, GateError, StateStoreError):
                return 0
        with patch.object(DurableGate,"acquire",pause_after_marker):
            with ThreadPoolExecutor(max_workers=2) as pool:
                winner = pool.submit(run)
                try:
                    self.assertTrue(acquired.wait(timeout=5))
                    contender = pool.submit(run)
                    self.assertEqual(contender.result(timeout=5),0)
                    self.assertIsNotNone(self.gate.status().outstanding)
                finally:
                    continue_winner.set()
                self.assertEqual(winner.result(timeout=5),1)
        saved = self.store.read().state
        self.assertEqual(saved["plan_slots"][0]["status"],"confirmed")
        self.assertEqual(len(saved["plan_slots"][0]["attempts"]),1)


if __name__=="__main__":
    unittest.main()
