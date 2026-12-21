"""TASK-002: offline state invariants and local bare Git CAS, no publishing."""
from __future__ import annotations

import copy
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import socket
import sys
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from telegram_bot import content, state
from telegram_bot.state_store import LocalGitStateStore, StateConflict, StateStoreError, REF

COMMIT_A = "a" * 40
COMMIT_B = "b" * 40
BASE = datetime(2026, 12, 21, 20, 50, tzinfo=timezone.utc)


def uid():
    return str(uuid4())


def ts(minutes):
    return (BASE + timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")


class StateFixture(unittest.TestCase):
    def setUp(self):
        self.catalog = content.load_catalog(ROOT / "content/posts.json", ROOT)
        self.post1, self.post2 = [p["id"] for p in self.catalog["posts"][:2]]
        self.cycle, self.slot1, self.slot2, self.attempt, self.run = [uid() for _ in range(5)]
        self.genesis = state.initial_state(self.cycle)

    def plan(self, current, slot=None, due=10, now=0):
        return state.plan_slot(current, slot_id=slot or self.slot1, planned_at=ts(due), at=ts(now), run_id=self.run)

    def plans(self):
        return self.plan(self.plan(self.genesis), self.slot2, due=20)

    def reserve(self, current, slot=None, post=None, attempt=None, now=10, catalog=None, commit=COMMIT_A):
        return state.reserve_catalog_post(current, self.catalog if catalog is None else catalog, ROOT,
                                          slot_id=slot or self.slot1, post_id=post or self.post1,
                                          content_commit=commit, attempt_id=attempt or self.attempt,
                                          at=ts(now), run_id=self.run)

    def confirm(self, current, slot=None, attempt=None, now=11, actual=11, message=42):
        return state.confirm(current, slot_id=slot or self.slot1, attempt_id=attempt or self.attempt,
                             confirmed_at=ts(actual), message_id=message, at=ts(now), run_id=self.run)

    def reject(self, current, *, reason="rate_limited", retry=15, now=11, attempt=None):
        return state.reject(current, slot_id=self.slot1, attempt_id=attempt or self.attempt,
                            reason=reason, retry_after=ts(retry) if retry is not None else None,
                            at=ts(now), run_id=self.run)

    def unknown(self, current, now=11):
        return state.mark_unknown(current, slot_id=self.slot1, attempt_id=self.attempt,
                                  reason="timeout", at=ts(now), run_id=self.run)


class StateDomainTests(StateFixture):
    def test_strict_genesis_roundtrip_and_bad_schema(self):
        self.assertEqual(self.genesis, state.decode_state(state.encode_state(self.genesis)))
        for version in (True, 0, 2, "1"):
            bad = {**self.genesis, "schema_version": version}
            with self.subTest(version=version), self.assertRaises(state.StateError): state.validate_state(bad)
        for raw in (b'{"schema_version":1,"schema_version":1}', b"\xff", b"{", b'{"x":NaN}'):
            with self.subTest(raw=raw), self.assertRaises(state.StateError): state.decode_state(raw)

    def test_no_secret_or_unknown_fields_at_any_level(self):
        reserved = self.reserve(self.plan(self.genesis))
        for where in ("root", "event", "slot", "attempt"):
            bad = copy.deepcopy(reserved)
            target = {"root": bad, "event": bad["journal"][-1], "slot": bad["plan_slots"][0],
                      "attempt": bad["plan_slots"][0]["attempts"][0]}[where]
            target["chat_id"] = "synthetic-forbidden"
            with self.subTest(where=where), self.assertRaises(state.StateError): state.validate_state(bad)
        encoded = state.encode_state(reserved)
        for p in self.catalog["posts"][:2]:
            self.assertNotIn(p["text"].encode(), encoded)
        self.assertNotIn(b"chat_id", encoded)

    def test_revision_and_derived_projection_tampering(self):
        done = self.confirm(self.reserve(self.plan(self.genesis)))
        for key, value in (("revision", 0), ("confirmed_ids", []), ("last_confirmed_at", None),
                           ("daily_counts_msk", {}), ("plan_slots", []), ("cycle_id", uid())):
            with self.subTest(key=key), self.assertRaises(state.StateError): state.validate_state({**done, key: value})
        bad = copy.deepcopy(done); bad["journal"][-1]["revision"] = True
        with self.assertRaises(state.StateError): state.validate_state(bad)

    def test_plan_cannot_duplicate_slot_or_timestamp_or_be_past(self):
        planned = self.plan(self.genesis)
        for slot, due, at in ((self.slot1, 15, 0), (self.slot2, 10, 0), (self.slot2, 0, 1)):
            with self.subTest(slot=slot,due=due), self.assertRaises(state.StateError): self.plan(planned, slot, due, at)
        with self.assertRaises(state.StateError):
            state.plan_slot(self.genesis, slot_id=self.slot1, planned_at="2026-12-21T00:00:00+03:00", at=ts(0), run_id=self.run)
        with self.assertRaises(state.StateError):
            state.plan_slot(self.genesis, slot_id=self.slot1, planned_at="2026-02-31T00:00:00Z", at=ts(0), run_id=self.run)
        with self.assertRaises(state.StateError): self.reserve(planned, now=9)

    def test_reservation_pins_snapshot_and_no_mutation(self):
        planned = self.plan(self.genesis); before = copy.deepcopy(planned)
        reserved = self.reserve(planned); slot = reserved["plan_slots"][0]; attempt = slot["attempts"][0]
        self.assertEqual(before, planned)
        self.assertEqual((self.post1, COMMIT_A, content.content_digest(self.catalog["posts"][0])),
                         (attempt["post_id"], attempt["content_commit"], attempt["content_digest"]))
        self.assertEqual((self.attempt, ts(10), "reserved"),
                         (attempt["attempt_id"], attempt["reserved_at"], slot["status"]))
        state.validate_transition(planned, reserved)

    def test_reserved_and_unknown_block_globally_no_expiry_by_age(self):
        reserved = self.reserve(self.plans())
        for current in (reserved, self.unknown(reserved)):
            with self.subTest(status=current["plan_slots"][0]["status"]):
                with self.assertRaisesRegex(state.StateError,"unresolved"): self.reserve(current,self.slot2,self.post2,uid(),now=2000)
                with self.assertRaises(state.StateError): state.eligible_catalog_posts(current,self.catalog,ROOT)
                with self.assertRaises(state.StateError): state.expire_slot(current,slot_id=self.slot1,at=ts(2000),run_id=self.run)
                with self.assertRaises(state.StateError):
                    state.quarantine_post(current,slot_id=self.slot1,post_id=self.post1,
                                          content_commit=COMMIT_A,content_digest=content.content_digest(self.catalog["posts"][0]),
                                          reason="media_invalid",at=ts(2000),run_id=self.run)
                with self.assertRaises(state.StateError): state.start_new_cycle(current,cycle_id=uid(),owner_approved=True,at=ts(2000),run_id=self.run)

    def test_positive_confirmation_and_msk_daily_count_across_midnight(self):
        planned = self.plans()
        first = self.confirm(self.reserve(planned), now=10, actual=10)  # 00:00 Moscow next day
        second_attempt = uid()
        second = self.confirm(self.reserve(first,self.slot2,self.post2,second_attempt,now=20),
                              self.slot2,second_attempt,now=21,actual=21,message=43)
        self.assertEqual(sorted([self.post1,self.post2]), second["confirmed_ids"])
        self.assertEqual({"2026-12-22":2}, second["daily_counts_msk"])
        self.assertEqual(ts(21),second["last_confirmed_at"])
        # Independent event before midnight has a different local date.
        early = self.plan(self.genesis,due=1)
        earlier = self.confirm(self.reserve(early,now=1),now=2,actual=2)
        self.assertEqual({"2026-12-21":1},earlier["daily_counts_msk"])

    def test_invalid_confirmation_ids_and_times_and_duplicate_outcome(self):
        reserved = self.reserve(self.plans())
        for message in (None, True, 0, -1, "42"):
            with self.subTest(message=message), self.assertRaises(state.StateError): self.confirm(reserved,message=message)
        with self.assertRaises(state.StateError): self.confirm(reserved,actual=9)
        with self.assertRaises(state.StateError): self.confirm(reserved,actual=12,now=11)
        with self.assertRaises(state.StateError): self.confirm(reserved,attempt=uid())
        done = self.confirm(reserved)
        with self.assertRaises(state.StateError): self.confirm(done,now=12)
        second = uid(); reserved2 = self.reserve(done,self.slot2,self.post2,second,20)
        with self.assertRaises(state.StateError): self.confirm(reserved2,self.slot2,second,now=21,actual=21,message=42)

    def test_retry_explicit_rejection_waits_pins_and_bounds(self):
        reserved = self.reserve(self.plans()); rejected = self.reject(reserved)
        self.assertEqual("rejected",rejected["plan_slots"][0]["status"])
        with self.assertRaisesRegex(state.StateError,"retry_after"): self.reserve(rejected,attempt=uid(),now=14)
        with self.assertRaises(state.StateError): self.reserve(rejected,attempt=uid(),now=15,commit=COMMIT_B)
        with self.assertRaises(state.StateError): self.reserve(rejected,attempt=self.attempt,now=15)
        two = uid(); current = self.reserve(rejected,attempt=two,now=15)
        current = self.reject(current,now=16,retry=17,attempt=two)
        three = uid(); current = self.reserve(current,attempt=three,now=17)
        current = self.reject(current,now=18,retry=19,attempt=three)
        with self.assertRaisesRegex(state.StateError,"maximum attempts"): self.reserve(current,attempt=uid(),now=19)
        self.assertEqual(3,len(current["plan_slots"][0]["attempts"]))

    def test_known_rejection_codes_vs_unknown_and_quarantine(self):
        reserved = self.reserve(self.plans())
        for reason,retry in (("timeout",15),("rate_limited",None),("media_invalid",15),("temporary_rejected",10)):
            with self.subTest(reason=reason), self.assertRaises(state.StateError): self.reject(reserved,reason=reason,retry=retry)
        rejected = self.reject(reserved, reason="media_invalid",retry=None)
        with self.assertRaises(state.StateError): self.reserve(rejected,attempt=uid(),now=20)
        quarantined = state.quarantine_post(rejected,slot_id=self.slot1,post_id=self.post1,
                                            content_commit=COMMIT_A,content_digest=content.content_digest(self.catalog["posts"][0]),
                                            reason="media_invalid",at=ts(20),run_id=self.run)
        self.assertEqual("quarantined",quarantined["plan_slots"][0]["status"])
        with self.assertRaises(state.StateError): self.reserve(quarantined,attempt=uid(),now=21)
        # Other eligible content can be reserved after proven rejection.
        self.reserve(quarantined,self.slot2,self.post2,uid(),now=21)

    def test_unknown_automated_resolution_denied_owner_confirmed(self):
        unknown = self.unknown(self.reserve(self.plans()))
        with self.assertRaises(state.StateError): self.confirm(unknown,now=20)
        with self.assertRaises(state.StateError): self.reject(unknown,now=20,retry=21)
        with self.assertRaises(state.StateError):
            state.reconcile_confirmed(unknown,slot_id=self.slot1,attempt_id=self.attempt,message_id=42,
                                      confirmed_at=ts(12),owner_approved=False,at=ts(20),run_id=self.run)
        reconciled = state.reconcile_confirmed(unknown,slot_id=self.slot1,attempt_id=self.attempt,message_id=42,
                                               confirmed_at=ts(12),owner_approved=True,at=ts(20),run_id=self.run)
        self.assertEqual("owner_reconciled",reconciled["plan_slots"][0]["attempts"][0]["resolution"])
        self.assertEqual([self.post1],reconciled["confirmed_ids"])
        self.reserve(reconciled,self.slot2,self.post2,uid(),now=20)

    def test_owner_verified_not_delivered_can_allow_bounded_retry(self):
        reserved = self.reserve(self.plans())  # lost response/never called indistinguishable
        with self.assertRaises(state.StateError):
            state.reconcile_rejected(reserved,slot_id=self.slot1,attempt_id=self.attempt,retry_after=ts(25),
                                     owner_approved=1,at=ts(20),run_id=self.run)
        reconciled = state.reconcile_rejected(reserved,slot_id=self.slot1,attempt_id=self.attempt,retry_after=ts(25),
                                              owner_approved=True,at=ts(20),run_id=self.run)
        with self.assertRaises(state.StateError): self.reserve(reconciled,attempt=uid(),now=24)
        retry = self.reserve(reconciled,attempt=uid(),now=25)
        self.assertEqual(2,len(retry["plan_slots"][0]["attempts"]))

    def test_catalog_update_preserves_confirmed_and_pins_filters_by_id(self):
        done = self.confirm(self.reserve(self.plans()))
        catalog = copy.deepcopy(self.catalog); catalog["posts"].reverse()
        old = next(p for p in catalog["posts"] if p["id"] == self.post1); old["text"] += " Дополнение."
        added = copy.deepcopy(old); added.update(id=uid(), text="Новый материал, отдельная запись")
        catalog["posts"].append(added)
        eligible = state.eligible_catalog_posts(done,catalog,ROOT)
        self.assertNotIn(self.post1,{p["id"] for p in eligible})
        self.assertIn(added["id"],{p["id"] for p in eligible})
        self.assertEqual(content.content_digest(self.catalog["posts"][0]),done["plan_slots"][0]["content_digest"])
        with self.assertRaisesRegex(state.StateError,"already assigned"): self.reserve(done,self.slot2,self.post1,uid(),20,catalog,COMMIT_B)
        new = self.reserve(done,self.slot2,added["id"],uid(),20,catalog,COMMIT_B)
        self.assertEqual(COMMIT_B,new["plan_slots"][1]["content_commit"])
        draft = copy.deepcopy(catalog); next(p for p in draft["posts"] if p["id"]==added["id"])["status"]="draft"
        with self.assertRaises(state.StateError): self.reserve(done,self.slot2,added["id"],uid(),20,draft,COMMIT_B)

    def test_expired_and_cycle_change_preserve_history_and_daily_totals(self):
        done = self.confirm(self.reserve(self.plans()))
        with self.assertRaises(state.StateError): state.start_new_cycle(done,cycle_id=uid(),owner_approved=True,at=ts(22),run_id=self.run)
        closed = state.expire_slot(done,slot_id=self.slot2,at=ts(22),run_id=self.run)
        new_cycle = uid()
        with self.assertRaises(state.StateError): state.start_new_cycle(closed,cycle_id=self.cycle,owner_approved=True,at=ts(22),run_id=self.run)
        with self.assertRaises(state.StateError): state.start_new_cycle(closed,cycle_id=new_cycle,owner_approved=False,at=ts(22),run_id=self.run)
        next_cycle = state.start_new_cycle(closed,cycle_id=new_cycle,owner_approved=True,at=ts(22),run_id=self.run)
        self.assertEqual([],next_cycle["confirmed_ids"])
        self.assertEqual(closed["daily_counts_msk"],next_cycle["daily_counts_msk"])
        self.assertEqual(closed["journal"],next_cycle["journal"][:-1])
        self.assertEqual(closed["last_confirmed_at"],next_cycle["last_confirmed_at"])

    def test_cas_boundary_forbids_rewriting_or_skipping_history(self):
        one = self.plan(self.genesis); two = self.plan(one,self.slot2,20)
        state.validate_transition(one,two)
        for current,candidate in ((one,self.genesis),(self.genesis,two),(one,one),
                                  (one,self.plan(self.genesis,self.slot2,20))):
            with self.subTest(revisions=(current["revision"],candidate["revision"])), self.assertRaises(state.StateError):
                state.validate_transition(current,candidate)
        bad=copy.deepcopy(two); bad["journal"][0]["planned_at"]=ts(11); bad["plan_slots"][0]["planned_at"]=ts(11)
        state.validate_state(bad)  # internally valid forgery, but old event was rewritten
        with self.assertRaises(state.StateError): state.validate_transition(one,bad)


class LocalGitCASTests(StateFixture):
    def setUp(self):
        super().setUp()
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)/"state.git"
        self.store = LocalGitStateStore.initialize(self.path,cycle_id=self.cycle)

    def save(self, transform):
        current=self.store.read(); return self.store.compare_and_swap(current.sha,transform(current.state))

    def test_durable_genesis_and_restart_and_ref_parent(self):
        old = self.store.read(); saved = self.save(self.plan)
        restarted = LocalGitStateStore(self.path)
        self.assertEqual(saved, restarted.read())
        parent = restarted._git("rev-parse",saved.sha+"^1").decode().strip()
        self.assertEqual(old.sha,parent)
        self.assertEqual(saved.sha,restarted._git("show-ref","--verify","--hash",REF).decode().strip())

    def test_explicit_init_only_and_missing_ref_fails_closed(self):
        with self.assertRaises(StateStoreError): LocalGitStateStore.initialize(self.path,cycle_id=uid())
        with self.assertRaises(StateStoreError): LocalGitStateStore(Path(self.temp.name)/"missing.git")
        # Simulate externally deleted fixture ref, not a recovery/reset command.
        self.store._git("update-ref","-d",REF,self.store.read().sha)
        with self.assertRaises(StateStoreError): LocalGitStateStore(self.path).read()
        self.assertEqual(b"",self.store._git("for-each-ref","refs/heads/"))

    def test_corrupt_state_ref_fails_closed_without_reset(self):
        old = self.store.read(); blob=self.store._git("hash-object","-w","--stdin",data=b"not json").decode().strip()
        tree=self.store._git("mktree",data=f"100644 blob {blob}\tstate.json\n".encode()).decode().strip()
        new=self.store._git("commit-tree",tree,"-p",old.sha,data=b"corruption fixture\n").decode().strip()
        self.store._git("update-ref",REF,new,old.sha)
        with self.assertRaises(state.StateError): LocalGitStateStore(self.path).read()
        self.assertEqual(new,self.store._head())

    def test_structurally_valid_reset_commit_is_rejected_by_parent_validation(self):
        saved = self.save(self.plan)
        # Simulate out-of-band corruption: the payload is valid on its own,
        # but cannot legally be appended to the actual preceding commit.
        forged = self.store._commit(self.genesis,saved.sha)
        self.store._git("update-ref",REF,forged,saved.sha)
        with self.assertRaises(state.StateError): LocalGitStateStore(self.path).read()
        self.assertEqual(forged,self.store._head())

    def test_stale_cas_rollback_forgery_and_missing_revision_fail_unchanged(self):
        old=self.store.read(); saved=self.save(self.plan)
        with self.assertRaises(StateConflict): self.store.compare_and_swap(old.sha,self.plan(old.state,self.slot2,20))
        with self.assertRaises(state.StateError): self.store.compare_and_swap(saved.sha,old.state)
        candidate=self.plan(saved.state,self.slot2,20); candidate["journal"][0]["planned_at"]=ts(9); candidate["plan_slots"][0]["planned_at"]=ts(9)
        with self.assertRaises(state.StateError): self.store.compare_and_swap(saved.sha,candidate)
        self.assertEqual(saved,self.store.read())

    def test_two_competing_cas_writers_exactly_one_winner(self):
        snapshot=self.save(self.plan)
        # Force both past read/validation and commit-object creation before CAS.
        barrier=Barrier(2)
        class Competing(LocalGitStateStore):
            def _commit(inner,*args):
                sha=super(Competing,inner)._commit(*args)
                barrier.wait(timeout=5)
                return sha
        candidates=[self.reserve(snapshot.state,attempt=uid(),post=pid) for pid in (self.post1,self.post2)]
        def writer(candidate):
            try:
                return Competing(self.path).compare_and_swap(snapshot.sha,candidate)
            except StateConflict:
                return None
        with ThreadPoolExecutor(max_workers=2) as executor:
            results=list(executor.map(writer,candidates))
        winners=[r for r in results if r is not None]
        self.assertEqual(1,len(winners)); self.assertEqual(winners[0],self.store.read())
        self.assertEqual(1,len(winners[0].state["plan_slots"][0]["attempts"]))

    def test_failure_before_reservation_durable_write_does_not_authorize_send(self):
        planned=self.save(self.plan)
        with patch.object(self.store,"_commit",side_effect=StateStoreError("injected before write")):
            with self.assertRaises(StateStoreError): self.store.compare_and_swap(planned.sha,self.reserve(planned.state))
        self.assertEqual(planned,self.store.read())
        self.assertEqual("planned",self.store.read().state["plan_slots"][0]["status"])

    def test_crash_after_reservation_and_unknown_restart_block_new_attempts(self):
        self.save(self.plan); self.save(lambda s:self.plan(s,self.slot2,20)); reserved=self.save(self.reserve)
        after_crash=LocalGitStateStore(self.path).read()
        self.assertEqual(reserved,after_crash)
        with self.assertRaises(state.StateError): self.reserve(after_crash.state,self.slot2,self.post2,uid(),now=2000)
        unknown=self.save(self.unknown)
        self.assertEqual(unknown,LocalGitStateStore(self.path).read())
        with self.assertRaises(state.StateError): self.reserve(unknown.state,self.slot2,self.post2,uid(),now=2000)

    def test_confirm_cas_conflict_keeps_unresolved_reserved_after_restart(self):
        self.save(self.plan); reserved=self.save(self.reserve)
        confirmation=self.confirm(reserved.state)
        # Simulate unrelated new plan winning the CAS during a hypothetical API response.
        winner=self.save(lambda s:self.plan(s,self.slot2,due=20,now=10))
        with self.assertRaises(StateConflict): self.store.compare_and_swap(reserved.sha,confirmation)
        after=LocalGitStateStore(self.path).read(); self.assertEqual(winner,after)
        self.assertEqual("reserved",after.state["plan_slots"][0]["status"])
        with self.assertRaises(state.StateError): self.reserve(after.state,self.slot2,self.post2,uid(),now=20)

    def test_success_confirmed_persists_after_restart_and_no_repeat(self):
        self.save(self.plan); self.save(self.reserve); done=self.save(self.confirm)
        after=LocalGitStateStore(self.path).read(); self.assertEqual(done,after)
        self.assertEqual([self.post1],after.state["confirmed_ids"])
        with self.assertRaises(state.StateError): self.reserve(after.state,now=20,attempt=uid())

    def test_local_store_offline_under_python_network_guard(self):
        with patch.object(socket,"socket",side_effect=AssertionError("network prohibited")):
            self.save(self.plan); self.save(self.reserve); done=self.save(self.confirm)
        self.assertEqual("confirmed",done.state["plan_slots"][0]["status"])
        self.assertEqual(b"",self.store._git("remote"))


if __name__ == "__main__":
    unittest.main()
