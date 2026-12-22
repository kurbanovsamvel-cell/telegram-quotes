"""TASK-004 deterministic schedule, v2 CAS, mocked transport, no network."""
from __future__ import annotations

import copy
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import hashlib
from pathlib import Path
import socket
import sys
import tempfile
from threading import Barrier, Lock
import unittest
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from telegram_bot import content, state, scheduler as scheduler_module
from telegram_bot.scheduler import Scheduler, build_day_plan, ScheduleError, profile_defaults
from telegram_bot import schedule_rules as rules
from telegram_bot.service import PublisherService, PublishError
from telegram_bot.state_store import LocalGitStateStore, StateStoreError
from telegram_bot.telegram_client import TelegramClient, HttpResponse
import json

COMMIT = "a" * 40
# Local MSK midnight 2026-12-22.
BASE = datetime(2026, 12, 21, 21, 0, tzinfo=timezone.utc)
TOKEN = "1:" + "invalid_fixture_" * 3
TARGET = -123456


def uid():
    return str(uuid4())


def ts(at):
    return at.isoformat().replace("+00:00", "Z")


class FakeTransport:
    def __init__(self):
        self.calls = []
        self.lock = Lock()
        self.value = None
        self.before = None

    def send(self, request):
        with self.lock:
            self.calls.append(request)
            msg_id = len(self.calls) + 10
        if self.before:
            self.before()
        if isinstance(self.value, BaseException):
            raise self.value
        if self.value is not None:
            return self.value
        return HttpResponse(200, json.dumps({"ok": True, "result": {
            "message_id": msg_id, "chat": {"id": TARGET}}}).encode())


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "images").mkdir()
        self.catalog = content.load_catalog(ROOT / "content/posts.json", ROOT)
        # Controlled fixtures with valid lengths, no real media approval.
        for n, post in enumerate(self.catalog["posts"]):
            post["text"] = f"Тестовая цитата {n}"
            post["author"] = None
        self.catalog["posts"] = self.catalog["posts"][:60]
        self.variants = []
        for n, post in enumerate(self.catalog["posts"]):
            for kind, ext, raw in (("card", ".png", b"\x89PNG\r\n\x1a\nfixture"),
                                   ("video", ".mp4", b"\x00\x00\x00\x0cftypabcd")):
                path = f"images/{n}-{kind}{ext}"
                (self.root / path).write_bytes(raw)
                self.variants.append({"variant_id": uid(), "post_id": post["id"],
                    "variant_type": kind, "media": path,
                    "media_sha256": hashlib.sha256(raw).hexdigest(),
                    "status": "approved", "editorial_approved": True,
                    "rights_approved": True, "logo_approved": True,
                    "duration_seconds": 6 if kind == "video" else None,
                    "audio_approved": kind == "video"})
        self.cycle, self.run = uid(), uid()
        self.genesis = state.initial_state(self.cycle)
        self.upgraded = state.upgrade_schedule(self.genesis, owner_approved=True,
                                               at=ts(BASE), run_id=self.run)
        self.now = BASE
        self.profile = profile_defaults()
        self.transport = FakeTransport()
        self.net = patch.object(socket, "socket", side_effect=AssertionError("network forbidden"))
        self.net.start()
        self.addCleanup(self.net.stop)

    def plan(self, current=None, profile=None, variants=None, seed=7, at=BASE):
        return build_day_plan(self.upgraded if current is None else current,
                              self.catalog, self.variants if variants is None else variants,
                              self.root, content_commit=COMMIT,
                              profile=self.profile if profile is None else profile,
                              seed=seed, at=at, run_id=self.run)

    def reserve(self, current, slot, at=None, assignment=None):
        return state.reserve_scheduled(current, slot_id=slot["slot_id"], attempt_id=uid(),
            assignment=slot["assignment"] if assignment is None else assignment,
            at=ts(rules.parse_at(slot["planned_at"]) if at is None else at), run_id=self.run)

    def resolve(self, current, slot, message, receipt=None):
        attempt = next(s for s in current["plan_slots"] if s["slot_id"] == slot["slot_id"])["attempts"][-1]
        at = receipt or rules.parse_at(attempt["reserved_at"])
        return state.confirm(current, slot_id=slot["slot_id"], attempt_id=attempt["attempt_id"],
                             message_id=message, confirmed_at=ts(at), at=ts(at), run_id=self.run)


class PlanTests(Fixture):
    def test_captionless_media_exact_payload_and_plain_text_unchanged(self):
        self.profile["cta_percent"] = 100
        for post in self.catalog["posts"]:
            post["author"] = "Автор"
            post["cta_policy"] = "inherit"
        before = copy.deepcopy(self.catalog)
        current = self.plan()
        client = TelegramClient(token=TOKEN, target=TARGET, transport=self.transport)
        kinds = set()
        for slot in current["plan_slots"]:
            a = slot["assignment"]
            kinds.add(a["variant_type"])
            effective = scheduler_module._verify_assignment(slot, self.catalog,
                        self.variants, self.root, COMMIT)
            prepared = client.prepare(effective, self.root, post_id=a["post_id"],
                                      cta_planned=a["cta_planned"])
            self.assertEqual(prepared.payload_digest, a["payload_digest"])
            post = next(p for p in before["posts"] if p["id"] == a["post_id"])
            self.assertEqual(a["base_digest"], content.content_digest(post))
            if a["variant_type"] == "plain":
                self.assertIn(post["text"], json.loads(prepared.body)["text"])
                self.assertIn("– Автор", json.loads(prepared.body)["text"])
                self.assertTrue(a["cta_planned"])
            else:
                self.assertFalse(a["cta_planned"])
                self.assertNotIn(b'name="caption"', prepared.body)
                self.assertNotIn(post["text"].encode(), prepared.body)
                self.assertNotIn("Автор".encode(), prepared.body)
                self.assertIn(b'name="'+(b'photo' if a["variant_type"] == "card" else b'video')+b'"', prepared.body)
        self.assertEqual(kinds, {"plain", "card", "video"})
        self.assertEqual(before, self.catalog)
        self.assertFalse(self.transport.calls)

    def test_legacy_caption_reconstructs_only_historical_exact_assignment(self):
        original = scheduler_module._assignment
        self.profile["cta_percent"] = 100
        def old(*args, **kwargs):
            return original(*args, **kwargs, legacy_caption=True)
        with patch.object(scheduler_module, "_assignment", old):
            prior = self.plan()
            future = self.plan(at=BASE + timedelta(days=2))
        client = TelegramClient(token=TOKEN, target=TARGET, transport=self.transport)
        slot = next(s for s in prior["plan_slots"] if s["assignment"]["variant_type"] == "card")
        a = slot["assignment"]
        effective = scheduler_module._verify_assignment(slot, self.catalog, self.variants,
                                                        self.root, COMMIT)
        prepared = client.prepare(effective, self.root, post_id=a["post_id"], cta_planned=a["cta_planned"])
        self.assertIn(b'name="caption"', prepared.body)
        self.assertEqual(prepared.payload_digest, a["payload_digest"])
        tampered = copy.deepcopy(slot)
        tampered["assignment"]["payload_digest"] = "b"*64
        with self.assertRaises(ScheduleError):
            scheduler_module._verify_assignment(tampered, self.catalog, self.variants, self.root, COMMIT)
        late = next(s for s in future["plan_slots"] if s["assignment"]["variant_type"] == "card")
        with self.assertRaises(ScheduleError):
            scheduler_module._verify_assignment(late, self.catalog, self.variants, self.root, COMMIT)
        self.assertFalse(self.transport.calls)

    def test_explicit_v2_roundtrip_and_v1_bypass_denied(self):
        self.assertEqual(self.genesis["schema_version"], 1)
        self.assertEqual(self.upgraded["schema_version"], 2)
        self.assertEqual(state.decode_state(state.encode_state(self.upgraded)), self.upgraded)
        with self.assertRaises(state.StateError):
            state.upgrade_schedule(self.genesis, owner_approved=False, at=ts(BASE), run_id=self.run)
        with self.assertRaises(ScheduleError):
            self.plan(current=self.genesis)
        with self.assertRaises(state.StateError):
            state.plan_slot(self.upgraded, slot_id=uid(), planned_at=ts(BASE), at=ts(BASE), run_id=self.run)
        current = self.plan()
        slot = current["plan_slots"][0]
        with self.assertRaises(state.StateError):
            state.reserve_catalog_post(current, self.catalog, self.root,
                slot_id=slot["slot_id"], attempt_id=uid(), content_commit=COMMIT,
                post_id=slot["post_id"], at=slot["planned_at"], run_id=self.run)

    def test_deterministic_mixed_caps_no_extra_slots(self):
        current = self.plan()
        self.assertEqual(current, self.plan())
        slots = current["plan_slots"]
        kinds = [s["assignment"]["variant_type"] for s in slots]
        self.assertEqual(kinds.count("card"), 15)
        self.assertEqual(kinds.count("video"), 5)
        self.assertLessEqual(len(slots), 60)
        self.assertGreater(len(slots), 20)
        self.assertEqual(len(slots), len({s["post_id"] for s in slots}))
        self.assertEqual(len(slots), len(self.plan(variants=[])["plan_slots"]))
        times = [rules.parse_at(s["planned_at"]) for s in slots]
        self.assertTrue(all(b-a >= timedelta(minutes=15) for a,b in zip(times,times[1:])))
        with self.assertRaises(ScheduleError):
            self.plan(current=current, seed=99)

    def test_owner_daily_ceiling_exact_and_legacy_profile_replay(self):
        profile = {**self.profile, "min_per_hour": 3, "max_per_hour": 3}
        self.assertEqual(profile["daily_limit"], 60)
        plan = self.plan(profile=profile)
        slots = plan["plan_slots"]
        self.assertEqual(len(slots), 60)
        kinds = [s["assignment"]["variant_type"] for s in slots]
        self.assertEqual((kinds.count("plain"), kinds.count("card"), kinds.count("video")),
                         (40, 15, 5))
        old = {**profile, "daily_limit": 72}
        rules.validate_profile(old)
        with self.assertRaises(ScheduleError):
            rules.validate_new_profile(old)
        with self.assertRaises(ScheduleError):
            self.plan(profile=old)

    def test_limited_slots_and_unapproved_variants(self):
        profile = {**self.profile, "daily_limit": 3}
        for v in self.variants:
            if v["variant_type"] == "card":
                v["rights_approved"] = False
            else:
                v["duration_seconds"] = 8
        slots = self.plan(profile=profile)["plan_slots"]
        self.assertEqual(len(slots), 3)
        self.assertEqual([s["assignment"]["variant_type"] for s in slots], ["plain"]*3)
        for v in self.variants:
            if v["variant_type"] == "video":
                v["duration_seconds"] = 6
                v["audio_approved"] = False
        self.assertTrue(all(s["assignment"]["variant_type"] == "plain"
                            for s in self.plan(profile=profile)["plan_slots"]))

    def test_profile_bounds_and_no_live_enable(self):
        for key, value in (("publication_enabled", True), ("max_branded_cards_per_day", 16),
                           ("max_branded_videos_per_day", 6), ("daily_limit", 61), ("daily_limit", 72), ("daily_limit", 73),
                           ("min_per_hour", 0), ("allowed_hours", [1,1]), ("repeat_policy", "repeat"),
                           ("cta_percent", True)):
            with self.subTest(key=key), self.assertRaises(ScheduleError):
                self.plan(profile={**self.profile, key:value})

    def test_v2_state_refuses_changed_payload_cta_variant_and_commit(self):
        current = self.plan()
        slot = current["plan_slots"][0]
        for key, value in (("variant_id", uid()), ("content_commit", "b"*40),
                           ("payload_digest", "b"*64), ("cta_planned", not slot["assignment"]["cta_planned"]),
                           ("media_sha256", "b"*64)):
            with self.subTest(key=key), self.assertRaises(state.StateError):
                self.reserve(current, slot, assignment={**slot["assignment"], key:value})
        reserved = self.reserve(current, slot)
        self.assertEqual(reserved["plan_slots"][0]["attempts"][0]["assignment"], slot["assignment"])

    def test_actual_gap_hour_and_date_guards(self):
        profile = {**self.profile, "min_per_hour": 3, "max_per_hour": 3}
        current = self.plan(profile=profile)
        a,b = current["plan_slots"][:2]
        due_b = rules.parse_at(b["planned_at"])
        reserved = self.reserve(current, a, at=due_b-timedelta(minutes=1))
        confirmed = self.resolve(reserved,a,1,receipt=due_b-timedelta(minutes=1))
        with self.assertRaises(state.StateError):
            self.reserve(confirmed,b,at=due_b)
        with self.assertRaises(state.StateError):
            self.reserve(current,a,at=BASE+timedelta(days=1))
        with self.assertRaises(state.StateError):
            self.reserve(current,a,at=BASE+timedelta(minutes=58,seconds=1))

    def test_actual_hour_cap_after_late_receipt_crosses_hour(self):
        profile = {**self.profile, "allowed_hours":[0,1], "min_per_hour":1,
                   "max_per_hour":1,"min_interval_seconds":60,"planned_interval_seconds":60}
        current = self.plan(profile=profile)
        a,b = current["plan_slots"]
        reserved = self.reserve(current,a)
        receipt = BASE+timedelta(hours=1)
        confirmed = self.resolve(reserved,a,1,receipt=receipt)
        self.assertEqual(rules.confirmed_counts(confirmed,receipt)["hour"],1)
        with self.assertRaises(state.StateError):
            self.reserve(confirmed,b)

    def test_state_boundary_rejects_plan_above_brand_or_total_quota(self):
        candidate = self.plan()
        event = candidate["journal"][-1]
        for profile in ({**self.profile,"max_branded_cards_per_day":14},
                        {**self.profile,"max_branded_videos_per_day":4},
                        {**self.profile,"daily_limit":1}):
            with self.assertRaises(state.StateError):
                state.schedule_day(self.upgraded,date=event["date"],profile=profile,
                    seed=event["seed"],assignments=event["assignments"],at=event["at"],run_id=self.run)

    def test_cross_day_conservative_confirmation_counts(self):
        profile = {**self.profile, "allowed_hours": [23], "daily_limit": 1,
                   "max_branded_cards_per_day": 1, "max_branded_videos_per_day": 0}
        current = self.plan(profile=profile)
        slot = current["plan_slots"][0]
        reserved = self.reserve(current, slot)
        confirmed = self.resolve(reserved, slot, 1, receipt=BASE+timedelta(days=1,minutes=1))
        self.assertEqual(rules.confirmed_counts(confirmed, BASE)["card"], 1)
        self.assertEqual(rules.confirmed_counts(confirmed, BASE+timedelta(days=1))["card"], 1)
        next_plan = self.plan(current=confirmed, profile=profile, at=BASE+timedelta(days=1, minutes=1))
        self.assertEqual(next_plan["journal"][-1]["assignments"], [])

    def test_legacy_history_preserved_and_quota_conservative(self):
        slot_id, attempt_id = uid(), uid()
        old = state.plan_slot(self.genesis, slot_id=slot_id, planned_at=ts(BASE),
                              at=ts(BASE), run_id=self.run)
        old = state.reserve_catalog_post(old, self.catalog, self.root, slot_id=slot_id,
                 attempt_id=attempt_id, post_id=self.catalog["posts"][0]["id"],
                 content_commit=COMMIT, at=ts(BASE), run_id=self.run)
        with self.assertRaises(state.StateError):
            state.upgrade_schedule(old, owner_approved=True, at=ts(BASE), run_id=self.run)
        old = state.confirm(old, slot_id=slot_id, attempt_id=attempt_id, message_id=1,
                            confirmed_at=ts(BASE), at=ts(BASE), run_id=self.run)
        new = state.upgrade_schedule(old, owner_approved=True, at=ts(BASE), run_id=self.run)
        self.assertEqual(new["journal"][:-1], old["journal"])
        self.assertEqual(new["plan_slots"], old["plan_slots"])
        self.assertEqual(rules.confirmed_counts(new,BASE), {"total":1,"card":1,"video":1,"hour":1})
        profile = {**self.profile,"max_branded_cards_per_day":1,"max_branded_videos_per_day":1}
        planned = self.plan(current=new,profile=profile)
        self.assertTrue(all(s["assignment"]["variant_type"] == "plain" for s in planned["plan_slots"][1:]))

    def test_cycle_cannot_bypass_unknown_or_uncompleted_schedule(self):
        planned = self.plan()
        slot = planned["plan_slots"][0]
        reserved = self.reserve(planned,slot)
        attempt = reserved["plan_slots"][0]["attempts"][0]
        unknown = state.mark_unknown(reserved,slot_id=slot["slot_id"],attempt_id=attempt["attempt_id"],
                                     reason="timeout",at=attempt["reserved_at"],run_id=self.run)
        with self.assertRaises(state.StateError):
            state.start_new_cycle(unknown,cycle_id=uid(),owner_approved=True,
                                  at=attempt["reserved_at"],run_id=self.run)
        with self.assertRaises(state.StateError):
            state.expire_slot(unknown,slot_id=slot["slot_id"],at=attempt["reserved_at"],run_id=self.run)


class TickTests(Fixture):
    def setUp(self):
        super().setUp()
        self.store_path = self.root / "state.git"
        self.store = LocalGitStateStore.initialize(self.store_path, cycle_id=self.cycle)
        snap = self.store.read()
        self.store.compare_and_swap(snap.sha,self.upgraded)
        self.profile.update(daily_limit=3,allowed_hours=[0],min_per_hour=3,max_per_hour=3,
                            max_branded_cards_per_day=1,max_branded_videos_per_day=1)
        self.client = TelegramClient(token=TOKEN,target=TARGET,transport=self.transport)
        self.scheduler = self.make()
        self.planned = self.scheduler.plan_day(self.catalog,self.variants,self.root,
                         content_commit=COMMIT,profile=self.profile,seed=7,run_id=self.run)
        self.slots = self.planned.state["plan_slots"]
        self.now = rules.parse_at(self.slots[0]["planned_at"])

    def make(self,store=None):
        return Scheduler(store=self.store if store is None else store,client=self.client,clock=lambda:self.now)

    def tick(self,scheduler=None,commit=COMMIT):
        return (self.scheduler if scheduler is None else scheduler).tick(
            self.catalog,self.variants,self.root,content_commit=commit,run_id=self.run)

    def test_restart_day_seed_and_profile_changes_do_not_replace_plan(self):
        restarted = self.make(LocalGitStateStore(self.store_path))
        saved = restarted.plan_day(self.catalog,[],self.root,content_commit="b"*40,
                      profile={},seed=0,run_id=uid())
        self.assertEqual(saved,self.planned)
        self.assertEqual(self.tick(restarted).status,"confirmed")
        self.assertEqual(self.tick(restarted).status,"idle")
        self.assertEqual(len(self.transport.calls),1)

    def test_payload_or_approvals_changed_no_transport(self):
        slot = self.slots[0]
        a = slot["assignment"]
        with self.assertRaises(ScheduleError):
            self.tick(commit="b"*40)
        post = next(p for p in self.catalog["posts"] if p["id"]==slot["post_id"])
        original = post["text"]
        post["text"] += " changed"
        with self.assertRaises(ScheduleError):
            self.tick()
        post["text"] = original
        if a["variant_type"] != "plain":
            v = next(v for v in self.variants if v["variant_id"]==a["variant_id"])
            v["rights_approved"] = False
            with self.assertRaises(ScheduleError):
                self.tick()
            v["rights_approved"] = True
            path = self.root / v["media"]
            data = path.read_bytes()
            path.write_bytes(data+b"changed")
            with self.assertRaises(ScheduleError):
                self.tick()
            path.write_bytes(data)
        self.assertFalse(self.transport.calls)
        self.assertEqual(self.store.read(), self.planned)
        self.assertEqual(self.tick().status,"confirmed")

    def test_tick_late_skip_no_catchup_and_expired_ids_retained(self):
        self.now = rules.parse_at(self.slots[-1]["planned_at"])
        self.assertEqual(self.tick().status,"confirmed")
        saved = self.store.read().state
        self.assertEqual([s["status"] for s in saved["plan_slots"]],["expired","expired","confirmed"])
        self.assertEqual(len(self.transport.calls),1)
        self.assertEqual(self.tick().status,"idle")
        self.assertEqual(len(self.transport.calls),1)

    def test_full_day_missed_no_send(self):
        self.now = BASE+timedelta(days=2)
        self.assertEqual(self.tick().status,"idle")
        self.assertEqual([s["status"] for s in self.store.read().state["plan_slots"]],["expired"]*3)
        self.assertFalse(self.transport.calls)

    def test_unknown_restart_global_stop(self):
        self.transport.value = TimeoutError("fixture")
        self.assertEqual(self.tick().status,"unknown")
        self.now = rules.parse_at(self.slots[1]["planned_at"])
        self.assertEqual(self.tick(self.make(LocalGitStateStore(self.store_path))).status,"blocked")
        self.assertEqual(len(self.transport.calls),1)

    def test_429_retry_original_pin_cta_and_bytes(self):
        self.transport.value = HttpResponse(429,b'{"ok":false,"error_code":429,"description":"fixture","parameters":{"retry_after":60}}')
        self.assertEqual(self.tick().status,"rejected")
        self.assertEqual(self.tick().status,"deferred")
        self.now += timedelta(seconds=60)
        self.transport.value = None
        self.assertEqual(self.tick().status,"confirmed")
        attempts = self.store.read().state["plan_slots"][0]["attempts"]
        self.assertEqual(attempts[0]["assignment"],attempts[1]["assignment"])
        self.assertEqual(self.transport.calls[0].body,self.transport.calls[1].body)

    def test_concurrent_ticks_local_CAS_only_one_send(self):
        barrier = Barrier(2)
        original = self.store
        class RacingStore:
            def read(self):
                return original.read()
            def compare_and_swap(self,expected,candidate):
                if candidate["journal"][-1]["action"]=="reserve_scheduled":
                    barrier.wait(timeout=10)
                return original.compare_and_swap(expected,candidate)
        scheduler = self.make(RacingStore())
        def worker(_):
            try:
                return self.tick(scheduler).status
            except ScheduleError:
                return "blocked"
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = sorted(pool.map(worker,range(2)))
        self.assertEqual(outcomes,["blocked","confirmed"])
        self.assertEqual(len(self.transport.calls),1)

    def test_CAS_failure_before_reservation_zero_send(self):
        with patch.object(self.store,"compare_and_swap",side_effect=StateStoreError("fixture")):
            with self.assertRaises(ScheduleError):
                self.tick()
        self.assertFalse(self.transport.calls)

    def test_after_preparation_clock_checked_again(self):
        real_prepare=self.client.prepare
        def prepare(*a,**kw):
            result=real_prepare(*a,**kw)
            self.now+=timedelta(hours=1)
            return result
        with patch.object(self.client,"prepare",side_effect=prepare):
            with self.assertRaises(ScheduleError):
                self.tick()
        self.assertFalse(self.transport.calls)
        self.assertEqual(self.store.read(),self.planned)

    def test_slow_reservation_CAS_leaves_reserved_without_late_send(self):
        original = self.store.compare_and_swap
        def delayed(*args, **kwargs):
            result = original(*args, **kwargs)
            if args[1]["journal"][-1]["action"] == "reserve_scheduled":
                self.now += timedelta(hours=1)
            return result
        with patch.object(self.store,"compare_and_swap",side_effect=delayed):
            with self.assertRaises(ScheduleError):
                self.tick()
        self.assertEqual(self.store.read().state["plan_slots"][0]["status"],"reserved")
        self.assertEqual(self.tick().status,"blocked")
        self.assertFalse(self.transport.calls)

    def test_mutated_prepared_media_bytes_fail_before_cas(self):
        # If selected first slot is plain, advance to first branded variant.
        slot=next(s for s in self.slots if s["assignment"]["variant_type"]!="plain")
        self.now=rules.parse_at(slot["planned_at"])
        a=slot["assignment"]
        v=next(v for v in self.variants if v["variant_id"]==a["variant_id"])
        real_prepare=self.client.prepare
        path=self.root/v["media"]
        def prepare(*args,**kwargs):
            path.write_bytes(path.read_bytes()+b"changed")
            return real_prepare(*args,**kwargs)
        with patch.object(self.client,"prepare",side_effect=prepare):
            with self.assertRaises(ScheduleError):
                self.tick()
        self.assertFalse(self.transport.calls)
        self.assertFalse(any(s["status"]=="reserved" for s in self.store.read().state["plan_slots"]))


if __name__ == "__main__":
    unittest.main()
