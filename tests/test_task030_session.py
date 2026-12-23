from collections import Counter
from datetime import datetime, timedelta, timezone
from random import Random
from unittest import TestCase
from uuid import uuid4
from telegram_bot import scheduler, state, schedule_rules as rules, regular_text as rt, regular_session as sess

class Task030(TestCase):
    def test_1000_seeds_full_day_exact_ranges_and_spacing(self):
        at=datetime(2026,12,23,21,tzinfo=timezone.utc)
        current=state.initial_state(str(uuid4()))
        p=rt.day_night_profile(media_enabled=True)
        patterns=set()
        for seed in range(1000):
            slots=scheduler._day_slots(current,p,at,Random(seed))
            self.assertEqual(slots,scheduler._day_slots(current,p,at,Random(seed)))
            counts=Counter(rules.local_hour(d)[1] for d in slots)
            self.assertLessEqual(len(slots),60)
            self.assertGreaterEqual(len(slots),39)
            for hour in range(24):
                lo,hi=rules.hourly_bounds(p,hour)
                self.assertTrue(lo<=counts[hour]<=hi)
            self.assertTrue(all(b-a>=timedelta(minutes=12) for a,b in zip(slots,slots[1:])))
            patterns.add(tuple(counts.values()))
        self.assertGreater(len(patterns),100)
    def test_session_runs_twelve_checks_and_one_successor(self):
        now=[datetime(2026,12,23,5,tzinfo=timezone.utc)]
        seen=[]
        def sleep(seconds): now[0]+=timedelta(seconds=seconds)
        def tick(): seen.append(now[0]);return 0
        self.assertEqual(sess.session(clock=lambda:now[0],sleep=sleep,tick=tick), (0,'2026-12-23T06'))
        self.assertEqual(len(seen),12)
        self.assertTrue(all(b-a==timedelta(minutes=5) for a,b in zip(seen,seen[1:])))
    def test_hold_and_no_approval_never_relaunch(self):
        for status,expected in [(1,1),(2,2),(3,0)]:
            now=datetime(2026,12,23,5,tzinfo=timezone.utc)
            self.assertEqual(sess.session(clock=lambda:now,sleep=lambda _:self.fail('slept'),tick=lambda:status), (expected,None))
    def test_stale_successor_never_ticks(self):
        now=datetime(2026,12,23,5,tzinfo=timezone.utc)
        self.assertEqual(sess.session(clock=lambda:now,sleep=lambda _:self.fail('slept'),tick=lambda:self.fail('tick'),expected_hour='2026-12-23T04'),(2,None))
