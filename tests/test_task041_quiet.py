"""TASK-041: 20 daytime assignments and immutable old-plan cutoff."""
from collections import Counter
import copy
from datetime import datetime,timedelta,timezone
from random import Random
from unittest import TestCase
from unittest.mock import patch
from telegram_bot import (regular_text as rt,regular_media as media,regular_github as gh,
    regular_checkpoint as cp,regular_release as rel,schedule_rules as rules,state,
    regular_session as sess,scheduler)
import test_task039_card_medium as medium_tests
DAY3=medium_tests.DAY3
from test_regular_text import uid

DAY4=DAY3+timedelta(days=1)
class QuietIntegration(TestCase):
    setUp=medium_tests.MediumTests.setUp
    install_medium=medium_tests.MediumTests.install_medium

    def test_rollover_and_no_legacy_night_send(self):
        old=self.install_medium(DAY3," Previous frozen day.")
        before_plan=self.store.rotate(old,self.root,at=DAY3,run_id=uid()).state["journal"][-1]
        oldrecord=self.store._read().record
        night=next(a for a in before_plan["assignments"] if rules.local_hour(rules.parse_at(a["planned_at"]))[1]==23)
        at=rules.parse_at(night["planned_at"])
        self.assertTrue(rules.live_quiet(at))
        # Live scheduler exits before preparing or calling a client and never edits frozen plan.
        client=object()
        tick=scheduler.Scheduler(store=self.store,client=client,clock=lambda:at,live_quiet=True)
        self.assertEqual(tick.tick(old.catalog(self.root),old.variants(self.root),self.root,content_commit=old.commit,run_id=uid()).status,"idle")
        self.assertEqual(self.store._read().record,oldrecord)
        # 08:07 Moscow recurring cron fallback; the actual first tick may be a little later.
        self.assertIsNone(self.install_medium(DAY4," New quiet day.",media.ApprovedCardQuietBundle,4))
        # TASK-042 changes new-day admission, not decoding/rotation of historical v7.
        b=rel.daily_ready(self.files,rules.local_day(DAY4),self.root)
        start=DAY4+timedelta(hours=8,minutes=7)
        plan=self.store.rotate(b,self.root,at=start,run_id=uid()).state["journal"][-1]
        record=self.store._read().record
        self.assertEqual(plan["profile"]["hourly_policy"],rules.QUIET_HOURLY_POLICY)
        self.assertEqual(len(plan["assignments"]),20)
        counts=Counter(rules.local_hour(rules.parse_at(a["planned_at"]))[1] for a in plan["assignments"])
        self.assertEqual(set(counts),set(range(8,23)))
        self.assertEqual(Counter(counts.values()),{1:10,2:5})
        posts={p["id"]:p for p in b.catalog(self.root)["posts"]}
        self.assertEqual(Counter((a["variant_type"],bool(posts[a["post_id"]]["author"])) for a in plan["assignments"]),
                         {("card",True):4,("card",False):4,("plain",True):6,("plain",False):6})
        self.assertEqual(cp.check_bundle(record,b,self.root),b.catalog(self.root))
        self.assertEqual(self.store.pinned_bundle(self.root),b)
        self.assertEqual(self.files.blob(self.files.head(gh.STATE),cp.archive_path(oldrecord["day"])),cp.encode(oldrecord))
        self.assertFalse({a["post_id"] for a in before_plan["assignments"]}&{a["post_id"] for a in plan["assignments"]})
        positions=[i for i,a in enumerate(before_plan["assignments"]+plan["assignments"]) if a["cta_planned"]]
        self.assertTrue(all(10<=b-a<=15 for a,b in zip(positions,positions[1:])))
        self.assertEqual(cp.decode(cp.encode(record)),record)

    def test_date_gate_and_format(self):
        self.assertIsNone(self.install_medium(DAY4," Previous-format package."))
        self.assertIsInstance(rel.daily_ready(self.files,rules.local_day(DAY4),self.root),media.ApprovedCardMediumBundle)
        with self.assertRaises(Exception): self.install_medium(DAY3," Too early.",media.ApprovedCardQuietBundle,4)
        with self.assertRaises(Exception): self.install_medium(DAY4," Wrong count.",media.ApprovedCardQuietBundle,5)
        self.assertIsNone(self.install_medium(DAY4," Valid.",media.ApprovedCardQuietBundle,4))
        self.assertIsInstance(rel.daily_ready(self.files,rules.local_day(DAY4),self.root),media.ApprovedCardQuietBundle)

class QuietSchedule(TestCase):
    def test_1000_seeds_exact_daytime(self):
        current=state.initial_state(uid());p=rt.footer_profile(0,card_quiet=True,short_footer=True)
        at=DAY4+timedelta(hours=8,minutes=7)
        for seed in range(1000):
            slots=scheduler._day_slots(current,p,at,Random(seed))
            self.assertEqual(len(slots),20)
            counts=Counter(rules.local_hour(d)[1] for d in slots)
            self.assertEqual(set(counts),set(range(8,23)))
            self.assertEqual(Counter(counts.values()),{1:10,2:5})
            self.assertLessEqual(max(d.astimezone(rules.MSK).minute for d in slots if d.astimezone(rules.MSK).hour==22),50)
            self.assertTrue(all(b-a>=timedelta(minutes=12) for a,b in zip(slots,slots[1:])))
        with self.assertRaises(rules.ScheduleError):
            scheduler._day_slots(current,p,DAY4+timedelta(hours=9),Random(0))

    def test_session_no_night_tick_or_successor(self):
        for at in (DAY3+timedelta(hours=23),DAY4,DAY4+timedelta(hours=7)):
            self.assertEqual(sess.session(clock=lambda:at,sleep=lambda _:self.fail("night sleep"),
                                          tick=lambda:self.fail("night tick")),(0,None))
        now=[DAY3+timedelta(hours=22)]
        seen=[]
        def sleep(s):now[0]+=timedelta(seconds=s)
        def tick():seen.append(now[0]);return 0
        self.assertEqual(sess.session(clock=lambda:now[0],sleep=sleep,tick=tick),(0,None))
        self.assertEqual(len(seen),12)
        self.assertTrue(all(not rules.live_quiet(x) for x in seen))
        now[0]=DAY4+timedelta(hours=8)
        self.assertFalse(rules.live_quiet(now[0]))
        self.assertEqual(sess.session(clock=lambda:now[0],sleep=sleep,tick=tick),(0,"2026-12-27T06"))

    def test_converter_format6(self):
        import importlib.util,json
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from zipfile import ZipFile
        from test_regular_text import ROOT
        from test_task032_balanced import sample_raw,card_fixture
        from telegram_bot import sharded_git_journal as journal
        spec=importlib.util.spec_from_file_location("quiet_pack",ROOT/"scripts/prepare_approved_media_pack.py")
        pack=importlib.util.module_from_spec(spec);spec.loader.exec_module(pack)
        with TemporaryDirectory() as d:
            root=Path(d);raw=sample_raw()
            base=rt.ApprovedTextBundle(rules.local_day(DAY4),"a"*40,rt.digest(raw),raw)
            catalog=base.catalog(root)
            cards,assets=card_fixture(catalog["posts"],png=True,per=4)
            archive=root/"draft.zip";csv=root/"quotes.csv";csv.write_bytes(raw)
            with ZipFile(archive,"w") as z:
                z.writestr("content/posts.json",journal._encode(catalog))
                z.writestr("variants.json",journal._encode(cards))
                for path,data in assets.items():z.writestr(path,data)
            out=root/"public"
            args=dict(day=base.day,expected_sha=base.sha256,archive_sha=rt.digest(archive.read_bytes()),card_quiet=True)
            with self.assertRaises(Exception):pack.prepare_balanced(archive,csv,out,owner_approved=False,**args)
            pack.prepare_balanced(archive,csv,out,owner_approved=True,**args)
            self.assertEqual(json.loads((out/"approval.json").read_bytes())["format"],6)
            self.assertEqual(len(list((out/"images").glob("*.png"))),8)
            self.assertEqual(len(json.loads((out/"variants.json").read_bytes())),8)
            self.assertEqual(list(out.rglob("*.mp4")),[])

    def test_live_tick_stops_before_api_when_night(self):
        from telegram_bot import live_regular as live
        with patch.object(live.subprocess,"run") as git,patch.object(live,"guard",return_value=("tick",None,None)),patch.object(live,"datetime") as dt,patch.object(live.gh,"RegularGraphQLExecutor",side_effect=AssertionError("API forbidden")),patch.dict(live.os.environ,{"REG_SESSION_KIND":"tick"}):
            git.return_value.stdout="a"*40
            dt.now.return_value=DAY3+timedelta(hours=23)
            self.assertEqual(live.main(),0)

    def test_last_slot_lateness_and_transport_bound(self):
        from telegram_bot import regular_mtproto as mt
        # The owner's real final daytime slot is 22:50; old v6 profile is immutable.
        due=DAY3+timedelta(hours=22,minutes=50)
        slot={"profile":rt.footer_profile(0,card_medium=True,short_footer=True),
              "planned_at":due.isoformat().replace("+00:00","Z"),"date":rules.local_day(due),
              "assignment":{"variant_type":"card"}}
        current={"plan_slots":[],"journal":[],"last_confirmed_at":None}
        self.assertFalse(rules.live_quiet_reservation(due+timedelta(minutes=4,seconds=59)))
        self.assertTrue(rules.live_quiet_reservation(due+timedelta(minutes=5)))
        last=due+timedelta(minutes=7,seconds=59)
        rules.reservation_allowed(current,slot,last)
        self.assertLess(last+timedelta(seconds=max(mt.PHOTO_TIMEOUT,mt.TEXT_TIMEOUT)),DAY3+timedelta(hours=23))
        for at in (due+timedelta(minutes=8),due+timedelta(minutes=10)):
            with self.assertRaises(rules.ScheduleError):rules.reservation_allowed(current,slot,at)
