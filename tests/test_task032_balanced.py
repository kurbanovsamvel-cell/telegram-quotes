"""TASK-032 isolated 30/30 policy tests. Synthetic mock data only, no sends."""
from collections import Counter
import copy
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile

from telegram_bot import (regular_text as rt, regular_media as media,
    regular_github as gh, regular_checkpoint as cp, regular_release as rel,
    scheduler, schedule_rules as rules, state, telegram_client as tg,
    sharded_git_journal as journal, live_regular as live)
from test_regular_github import FakeGitHub, Transport
from test_regular_text import confirmed_pilot, ROOT, DAY0, uid, rows_bytes, mixed_rows

DAY1=DAY0+timedelta(days=1)


def sample_raw(*, fresh=True):
    rows=mixed_rows((ROOT/"content/trial/quotes.csv").read_bytes())
    # Synthetic text labels only; never attribute original project texts in public.
    if fresh:
        rows=[(text+" Тестовый пример.",author) for text,author in rows]
    return rows_bytes(rows)


def card_fixture(posts, *, png=False, per=15):
    selected=[]
    for authored in (False,True):
        selected += [p for p in posts if bool(p["author"])==authored][:per]
    cards=[];assets={}
    for i,p in enumerate(selected):
        if png:
            from PIL import Image
            out=io.BytesIO()
            Image.new("RGB",(1080,1080),(i+1,60,90)).save(out,format="PNG")
            data=out.getvalue()
        else:
            data=b"\x89PNG\r\n\x1a\nfixture-"+str(i).encode()
        v={"variant_id":uid(),"post_id":p["id"],"variant_type":"card","media_sha256":rt.digest(data),
           "status":"approved","editorial_approved":True,"rights_approved":True,
           "logo_approved":True,"audio_approved":False,"duration_seconds":None}
        v["media"]=media.media_path(v);assets[v["media"]]=data;cards.append(v)
    return cards,assets


class BalancedSlots(TestCase):
    def test_exact_60_many_seeds_and_minimum_interval_even_partial_hour(self):
        current=state.initial_state(str(uuid4()))
        profile=rt.balanced_profile()
        patterns=set()
        for seed in range(1000):
            slots=scheduler._day_slots(current,profile,DAY1,Random(seed))
            self.assertEqual(len(slots),60)
            self.assertEqual(slots,scheduler._day_slots(current,profile,DAY1,Random(seed)))
            counts=Counter(rules.local_hour(d)[1] for d in slots)
            for hour in range(24):
                lo,hi=rules.hourly_bounds(profile,hour)
                self.assertTrue(lo<=counts[hour]<=hi)
            self.assertTrue(all(b-a>=timedelta(minutes=12) for a,b in zip(slots,slots[1:])))
            patterns.add(tuple(counts[h] for h in range(24)))
            # The first scheduled run may start late, still 60 are feasible.
            if seed<100:
                late=DAY1+timedelta(minutes=7)
                later=scheduler._day_slots(current,profile,late,Random(seed))
                self.assertEqual(len(later),60)
                self.assertGreaterEqual(later[0],late)
                self.assertTrue(all(b-a>=timedelta(minutes=12) for a,b in zip(later,later[1:])))
        self.assertGreater(len(patterns),100)

    def test_too_late_holds_and_legacy_profile_caps_preserved(self):
        current=state.initial_state(uid())
        with self.assertRaises(rules.ScheduleError):
            scheduler._day_slots(current,rt.balanced_profile(),DAY1+timedelta(hours=19),Random(2))
        for bad in (dict(rt.day_night_profile(media_enabled=True),max_branded_cards_per_day=30),
                    dict(rt.balanced_profile(),max_branded_videos_per_day=1),
                    dict(rt.balanced_profile(),max_branded_cards_per_day=29),
                    dict(rt.balanced_profile(),allowed_hours=[1]),dict(rt.balanced_profile(),cta_percent=1)):
            with self.assertRaises(rules.ScheduleError):rules.validate_profile(bad)

    def test_new_profile_reservation_remains_inside_original_moscow_hour(self):
        # 08:50 MSK today; ten-minute lateness would otherwise reach 09:00.
        due=DAY1+timedelta(hours=8,minutes=50)
        slot={"assigned_at":due.isoformat(),"planned_at":due.isoformat().replace("+00:00","Z"),
              "date":rules.local_day(due),"profile":rt.balanced_profile(),
              "assignment":{"variant_type":"plain"}}
        with self.assertRaisesRegex(rules.ScheduleError,"inside its Moscow hour"):
            rules.reservation_allowed(state.initial_state(uid()),slot,due+timedelta(minutes=10))


class BalancedPackTests(TestCase):
    def setUp(self):
        for target in ("socket.socket","socket.create_connection","http.client.HTTPSConnection"):
            x=patch(target,side_effect=AssertionError("network forbidden"));x.start();self.addCleanup(x.stop)
        t=TemporaryDirectory();self.addCleanup(t.cleanup);self.root=Path(t.name)
        self.raw=sample_raw()
        self.base=rt.ApprovedTextBundle(rules.local_day(DAY1),"a"*40,rt.digest(self.raw),self.raw)
        self.posts=self.base.catalog(self.root)["posts"]
        self.variants,self.assets=card_fixture(self.posts)
        pilot,witness=confirmed_pilot();record=cp.commission(pilot,witness)
        self.fake=FakeGitHub()
        sh=self.fake.put(gh.STATE,{**pilot,cp.CHECKPOINT:cp.encode(record)})
        self.fake.put(gh.WITNESS,{gh.ANCHOR:journal._encode({"phase":"ready","commit":sh,"digest":cp.chain(cp.encode(record)),"revision":4})})
        self.reads=[]
        def reader(commit,path):
            self.assertEqual(commit,self.oid);self.reads.append(path)
            return self.assets[path]
        self.files=gh.GitHubFiles(self.fake.execute,media_reader=reader)
        self.store=gh.RegularStore(self.files)
        self.bundle=self.install(self.raw,self.variants)
        self.transport=Transport(self.store)
        self.requests=[]
        def send(req):
            method=req.url.rsplit("/",1)[1]
            self.requests.append((method,req.body))
            if method=="sendPhoto": self.assertNotIn(b'name="caption"',req.body)
            self.assertIn(method,("sendPhoto","sendMessage"))
            return self.transport.send(req)
        self.client=tg.TelegramClient(token="1:"+"fixture_only_"*3,target=-123,
                    transport=live.ApprovedTransport(type("T",(),{"send":lambda _,r:send(r)})()))

    def make_bundle(self,raw,variants):
        data=journal._encode(variants)
        return media.ApprovedCardBundle(rules.local_day(DAY1),"a"*40,rt.digest(raw),raw,rt.digest(data),data)

    def install(self,raw,variants):
        bundle=self.make_bundle(raw,variants)
        approval=gh.make_approval(bundle,self.root,owner_approved=True)
        self.oid=self.fake.put(gh.CONTENT,{gh.CSV:raw,gh.APPROVAL:approval,media.VARIANTS:bundle.variants_raw})
        return rel.daily_ready(self.files,bundle.day,self.root,balanced_required=True)

    def test_v3_30_30_rollover_pinned_payloads_and_no_public_video(self):
        self.assertIsInstance(self.bundle,media.ApprovedCardBundle)
        approval=json.loads(self.files.blob(self.oid,gh.APPROVAL))
        self.assertEqual(approval["format"],3)
        posts={p["id"]:p for p in self.bundle.catalog(self.root)["posts"]}
        plan=self.store.rotate(self.bundle,self.root,at=DAY1+timedelta(minutes=7),run_id=uid(),footer_enabled=False).state
        assignments=plan["journal"][-1]["assignments"]
        self.assertEqual(len(assignments),60)
        self.assertEqual(Counter((a["variant_type"],bool(posts[a["post_id"]]["author"])) for a in assignments),
                         {("card",True):15,("card",False):15,("plain",True):15,("plain",False):15})
        self.assertEqual({a["post_id"] for a in assignments if a["variant_type"]=="card"},
                         {v["post_id"] for v in self.variants})
        self.assertEqual(len({a["post_id"] for a in assignments}),60)
        self.assertEqual(len(self.reads),30)
        self.assertEqual(plan["journal"][-1]["profile"],rt.balanced_profile())
        picked=sorted([next(a for a in assignments if a["variant_type"]==kind
                            and bool(posts[a["post_id"]]["author"])==attributed)
                       for kind in ("card","plain") for attributed in (False,True)],
                      key=lambda a:a["planned_at"])
        for a in picked:
            with TemporaryDirectory() as d:
                now=rules.parse_at(a["planned_at"])
                pinned=self.store.pinned_bundle(Path(d))
                self.assertEqual(pinned,self.bundle)
                result=gh.day_tick(self.store,pinned,Path(d),clock=lambda:now,client=self.client,run_id=uid())
                self.assertEqual(result.status,"confirmed")
        self.assertEqual(Counter(m for m,_ in self.requests),{"sendPhoto":2,"sendMessage":2})
        for a,(method,body) in zip(picked,self.requests):
            if a["variant_type"]=="plain":
                p=posts[a["post_id"]]
                self.assertEqual(json.loads(body)["text"],p["text"]+("\n– "+p["author"] if p["author"] else ""))
            else:self.assertEqual(method,"sendPhoto")
        self.assertEqual(self.store._read().record["last_message_id"],127)
        self.assertEqual(self.store._read().record["pilot"],plan["journal"][:4])

    def test_pack_rejects_missing_card_duplicate_media_and_invalid_format_ratios(self):
        def rejected(raw,values):
            with self.assertRaises(Exception):self.make_bundle(raw,values).variants(self.root)
        rejected(self.raw,self.variants[:-1])
        values=copy.deepcopy(self.variants);values[0]["media_sha256"]=values[1]["media_sha256"]
        rejected(self.raw,values)
        values=copy.deepcopy(self.variants)
        extra=next(p for p in self.posts if p["author"] is not None and
                   p["id"] not in {v["post_id"] for v in self.variants})
        values[0]["post_id"]=extra["id"]
        rejected(self.raw,values)
        values=copy.deepcopy(self.variants)
        values[0].update(variant_type="video",duration_seconds=15.0,audio_approved=True)
        values[0]["media"]=media.media_path(values[0])
        rejected(self.raw,values)
        orig=rows_bytes([(text,"") for text,_ in mixed_rows(self.raw)])
        rejected(orig,self.variants)

    def test_legacy_manifest_still_reads_but_not_approved_for_new_live_day(self):
        base=rt.ApprovedTextBundle(rules.local_day(DAY1),"a"*40,rt.digest(self.raw),self.raw)
        approval=gh.make_approval(base,self.root,owner_approved=True)
        self.fake.put(gh.CONTENT,{gh.CSV:self.raw,gh.APPROVAL:approval})
        self.assertIsNotNone(rel.daily_ready(self.files,base.day,self.root))
        self.assertIsNone(rel.daily_ready(self.files,base.day,self.root,balanced_required=True))
        self.assertEqual(self.fake.writes,[])

    def test_late_or_insufficient_after_history_filter_hold_without_state_write(self):
        # Late in the day the full target is not feasible, so no fake CAS.
        with self.assertRaises(Exception):self.store.rotate(self.bundle,self.root,
                         at=DAY1+timedelta(hours=19),run_id=uid())
        self.assertEqual(self.fake.writes,[])
        # Reuse a prior-day text ID in a card: historical index exclusion must
        # prevent that post being sent under a different author/media format.
        oldraw=rows_bytes([(p["text"],"") for p in self.posts])
        old=rt.ApprovedTextBundle(rules.local_day(DAY0),"a"*40,rt.digest(oldraw),oldraw)
        self.fake.put(gh.CONTENT,{gh.CSV:oldraw,gh.APPROVAL:gh.make_approval(old,self.root,owner_approved=True)})
        old=gh.approved_bundle(self.files,old.day,self.root)
        first=self.store.rotate(old,self.root,at=DAY0,run_id=uid()).state
        used={a["post_id"] for a in first["journal"][-1]["assignments"]}
        self.assertTrue(used & {v["post_id"] for v in self.variants})
        new=self.install(self.raw,self.variants)
        before=self.store._read();writes=self.fake.writes.copy()
        with self.assertRaises(Exception):self.store.rotate(new,self.root,at=DAY1,run_id=uid())
        self.assertEqual(self.store._read(),before)
        self.assertEqual(self.fake.writes,writes)

    def test_insufficient_plain_category_never_converts_card_posts(self):
        cards={v["post_id"] for v in self.variants}
        original=[p for p in self.posts if p["id"] not in cards and p["author"] is None]
        authored=[p for p in self.posts if p["id"] not in cards and p["author"] is not None]
        remaining=[p for p in self.posts if p["id"] in cards]+original[:14]+authored
        variants={v["post_id"]:[v] for v in self.variants}
        with self.assertRaisesRegex(rules.ScheduleError,"insufficient unique standalone posts"):
            scheduler._balanced_posts(remaining,variants,[None]*60,Random(1))

    def test_tampered_balanced_state_assignment_count_rejected(self):
        self.store.rotate(self.bundle,self.root,at=DAY1,run_id=uid())
        record=copy.deepcopy(self.store._read().record)
        record["events"][0]["assignments"].pop()
        with self.assertRaises(Exception):cp.projection(record)


class ConverterTests(TestCase):
    def test_public_converter_validates_30_png_and_never_exports_private_video(self):
        import importlib.util
        spec=importlib.util.spec_from_file_location("pack",ROOT/"scripts/prepare_approved_media_pack.py")
        pack=importlib.util.module_from_spec(spec);spec.loader.exec_module(pack)
        raw=sample_raw()
        with TemporaryDirectory() as d:
            root=Path(d);csv_path=root/"quotes.csv";csv_path.write_bytes(raw)
            base=rt.ApprovedTextBundle(rules.local_day(DAY1),"a"*40,rt.digest(raw),raw)
            catalog=base.catalog(root)
            cards,assets=card_fixture(catalog["posts"],png=True)
            vids=[{"variant_type":"video","media":"private/clip%d.mp4"%i} for i in range(5)]
            archive=root/"draft.zip"
            with ZipFile(archive,"w") as z:
                z.writestr("content/posts.json",journal._encode(catalog))
                z.writestr("variants.json",journal._encode(cards+vids))
                for path,body in assets.items():z.writestr(path,body)
                for v in vids:z.writestr(v["media"],b"private dummy - must not be copied")
            out=root/"public"
            kwargs=dict(day=base.day,expected_sha=rt.digest(raw),archive_sha=rt.digest(archive.read_bytes()))
            with self.assertRaises(Exception):pack.prepare_balanced(archive,csv_path,out,owner_approved=False,**kwargs)
            self.assertFalse(out.exists())
            pack.prepare_balanced(archive,csv_path,out,owner_approved=True,**kwargs)
            self.assertEqual(json.loads((out/"approval.json").read_bytes())["format"],3)
            values=json.loads((out/"variants.json").read_bytes())
            self.assertEqual(len(values),30)
            self.assertTrue(all(v["variant_type"]=="card" for v in values))
            self.assertEqual(len(list((out/"images").glob("*.png"))),30)
            self.assertEqual(list(out.rglob("*.mp4")),[])
            wrong=copy.deepcopy(catalog);wrong["posts"][0]["author"]="Неверный Тестовый Автор"
            mismatch=root/"mismatch.zip"
            with ZipFile(mismatch,"w") as z:
                z.writestr("content/posts.json",journal._encode(wrong))
                z.writestr("variants.json",journal._encode(cards))
                for path,body in assets.items():z.writestr(path,body)
            bad_out=root/"not-published"
            with self.assertRaisesRegex(rt.RegularError,"archive texts/authors differ"):
                pack.prepare_balanced(mismatch,csv_path,bad_out,day=base.day,expected_sha=rt.digest(raw),
                                     archive_sha=rt.digest(mismatch.read_bytes()),owner_approved=True)
            self.assertFalse(bad_out.exists())
