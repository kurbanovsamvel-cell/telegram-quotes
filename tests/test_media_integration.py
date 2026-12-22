"""TASK-006: actual rendered fixtures -> reviewed variants -> persisted schedule.

All approvals, token, channel, content commit and Telegram receipts in these tests
are synthetic. No real channel, credentials, repository writes or transport.
"""
from __future__ import annotations

import copy
from datetime import datetime, timezone
import hashlib
from pathlib import Path
import socket
from unittest.mock import patch
import unittest
from uuid import uuid4

from test_media_library import Fixture as MediaFixture, AT, library, MediaError, ROOT
from test_scheduler import FakeTransport, TOKEN, TARGET
from telegram_bot import content, scheduler, state, schedule_rules as rules
from telegram_bot.state_store import LocalGitStateStore, StateStoreError
from telegram_bot.telegram_client import TelegramClient


COMMIT = 'a' * 40  # synthetic pinned snapshot identifier, never fetched remotely
NEXT_DAY = datetime(2026, 12, 21, 21, 0, tzinfo=timezone.utc)  # 22 Dec MSK


def uid():
    return str(uuid4())


def ts(at):
    return at.isoformat().replace('+00:00', 'Z')


class MediaToSchedulerTests(MediaFixture):
    def setUp(self):
        super().setUp()
        self.net = patch.object(socket, 'socket', side_effect=AssertionError('network prohibited'))
        self.net.start()
        self.addCleanup(self.net.stop)
        # Distinct text, photo and video slot. Keep 148-entry source immutable.
        self.original = copy.deepcopy(self.catalog)
        self.manifests = self.prepare([self.job(0, 'card'), self.job(1, 'video')])
        self.evidence_list = [self.evidence(m) for m in self.manifests]
        self.variants = self.export(self.evidence_list)
        self.checkout = self.root / 'offline-content-snapshot'
        self.checkout.mkdir()
        (self.checkout / 'images').mkdir()
        # This is explicitly simulated staging, NOT a repository change or
        # copying any owner assets. Only synthetic tests get simulated approval.
        for m in self.manifests:
            raw = (self.drafts / m['media']).read_bytes()
            self.assertEqual(hashlib.sha256(raw).hexdigest(), m['media_sha256'])
            (self.checkout / m['media']).write_bytes(raw)
        self.catalog = {'schema_version': 1, 'posts': copy.deepcopy(self.original['posts'][:3])}
        self.state_path = self.root / 'isolated-state.git'
        self.store = LocalGitStateStore.initialize(self.state_path, cycle_id=uid())
        self.now = NEXT_DAY
        self.run_id = uid()
        start = self.store.read()
        self.store.compare_and_swap(start.sha, state.upgrade_schedule(start.state, owner_approved=True,
                                                at=ts(self.now), run_id=self.run_id))
        self.profile = rules.profile_defaults()
        self.profile.update(allowed_hours=[0], min_per_hour=3, max_per_hour=3,
                            daily_limit=3, max_branded_cards_per_day=1,
                            max_branded_videos_per_day=1, cta_percent=0)
        self.transport = FakeTransport()
        self.client = TelegramClient(token=TOKEN, target=TARGET, transport=self.transport)
        self.scheduler = self.make_scheduler()
        self.reserved_at_send = []
        self.transport.before = self.capture_reservation

    def tearDown(self):
        self.assertEqual(content.load_catalog(ROOT / 'content/posts.json', ROOT), self.original)
        super().tearDown()

    def capture_reservation(self):
        # Inspect actual local durable state at the precise mock transport call.
        # Assertions below run outside the TelegramClient exception classifier.
        saved = self.store.read().state
        self.reserved_at_send.append([copy.deepcopy(s) for s in saved['plan_slots']
                                      if s['status'] == 'reserved'])

    def make_scheduler(self):
        return scheduler.Scheduler(store=LocalGitStateStore(self.state_path),
                                   client=self.client, clock=lambda: self.now)

    def plan(self, variants=None):
        return self.scheduler.plan_day(self.catalog, self.variants if variants is None else variants,
              self.checkout, content_commit=COMMIT, profile=self.profile, seed=161, run_id=self.run_id)

    def tick(self, plan_slot, variants=None, commit=COMMIT, engine=None):
        self.now = rules.parse_at(plan_slot['planned_at'])
        engine = self.make_scheduler() if engine is None else engine
        return engine.tick(self.catalog, self.variants if variants is None else variants,
                           self.checkout, content_commit=commit, run_id=self.run_id)

    def test_complete_real_fixture_chain_card_video_text_and_restart(self):
        planned = self.plan()
        slots = planned.state['plan_slots']
        self.assertEqual([s['assignment']['variant_type'] for s in slots], ['card','video','plain'])
        self.assertEqual(len(slots), len({s['post_id'] for s in slots}))
        # New seed/metadata cannot change today's already-persisted choices.
        restarted = self.make_scheduler()
        self.assertEqual(restarted.plan_day(self.catalog, [], self.checkout,
                    content_commit='b'*40, profile=self.profile, seed=142, run_id=uid()), planned)
        for index, slot in enumerate(slots):
            result = self.tick(slot)
            self.assertEqual(result.status, 'confirmed')
            req = self.transport.calls[index]
            self.assertTrue(req.url.endswith('/'+['sendPhoto','sendVideo','sendMessage'][index]))
            reserved = self.reserved_at_send[index]
            self.assertEqual(len(reserved), 1)
            self.assertEqual(reserved[0]['slot_id'], slot['slot_id'])
            self.assertEqual(reserved[0]['assignment'], slot['assignment'])
            self.assertEqual(reserved[0]['attempts'][-1]['assignment'], slot['assignment'])
            if index < 2:
                self.assertIn((self.drafts / self.manifests[index]['media']).read_bytes(), req.body)
                self.assertEqual(slot['assignment']['media_sha256'], self.manifests[index]['media_sha256'])
            self.assertEqual(self.tick(slot).status, 'idle')  # no duplicate call
        self.assertEqual(len(self.transport.calls), 3)
        result = self.store.read().state
        self.assertEqual([s['status'] for s in result['plan_slots']], ['confirmed']*3)
        counts = rules.confirmed_counts(result, self.now)
        self.assertEqual((counts['total'], counts['card'], counts['video']), (3,1,1))

    def test_draft_only_metadata_never_assigns_card_or_video(self):
        # Construct correct shape but model unapproved metadata; no real export
        # can produce such metadata as eligible. Existing media files alone
        # never grant approval, nor does the scheduler scan the workspace.
        pending = [dict(v, status='draft', editorial_approved=False,
                        rights_approved=False, logo_approved=False) for v in self.variants]
        with self.assertRaises(MediaError):
            self.export([])
        plan = self.plan(pending)
        self.assertEqual([s['assignment']['variant_type'] for s in plan.state['plan_slots']], ['plain']*3)
        self.assertEqual(len(plan.state['plan_slots']), 3)
        self.assertFalse(self.transport.calls)
        self.assertTrue(all(m['status']=='draft' for m in self.manifests))

    def test_changed_bytes_or_rights_or_commit_stop_before_transport(self):
        plan = self.plan()
        slot = plan.state['plan_slots'][0]
        visual = self.checkout / self.manifests[0]['media']
        raw = visual.read_bytes()
        visual.write_bytes(raw + b'changed')
        with self.assertRaises(scheduler.ScheduleError):
            self.tick(slot)
        visual.write_bytes(raw)
        changed = copy.deepcopy(self.variants)
        changed[0]['rights_approved'] = False
        with self.assertRaises(scheduler.ScheduleError):
            self.tick(slot, variants=changed)
        with self.assertRaises(scheduler.ScheduleError):
            self.tick(slot, commit='b'*40)
        self.assertEqual(self.store.read(), plan)
        self.assertFalse(self.transport.calls)
        self.assertEqual(self.tick(slot).status, 'confirmed')

    def test_unknown_video_blocks_following_slots_after_restart(self):
        plan = self.plan()
        slots = plan.state['plan_slots']
        self.assertEqual(self.tick(slots[0]).status, 'confirmed')
        self.transport.value = TimeoutError('synthetic ambiguous video result')
        self.assertEqual(self.tick(slots[1]).status, 'unknown')
        self.transport.value = None
        self.assertEqual(self.tick(slots[2]).status,'blocked')
        self.assertEqual(len(self.transport.calls),2)
        self.assertEqual([s['status'] for s in self.store.read().state['plan_slots']],
                         ['confirmed','unknown','planned'])

    def test_failed_reservation_CAS_no_mock_transport_or_fallback(self):
        plan = self.plan()
        slot = plan.state['plan_slots'][0]
        with patch.object(LocalGitStateStore, 'compare_and_swap',
                          side_effect=StateStoreError('synthetic CAS failure')):
            with self.assertRaises(scheduler.ScheduleError):
                self.tick(slot)
        self.assertEqual(self.store.read(), plan)
        self.assertFalse(self.transport.calls)


if __name__ == '__main__':
    unittest.main()
