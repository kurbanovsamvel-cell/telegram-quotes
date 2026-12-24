"""Versioned format-4 tests; synthetic fixture, no network/real Telegram."""
from collections import Counter
import copy
from datetime import timedelta
import importlib.util
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from zipfile import ZipFile
from telegram_bot import (regular_text as rt, regular_media as media, regular_github as gh,
    regular_checkpoint as cp, regular_release as rel, schedule_rules as rules, scheduler, state,
    sharded_git_journal as journal, telegram_client as tg)
from test_task032_balanced import DAY1, sample_raw, card_fixture
from test_regular_github import FakeGitHub, Transport
from test_regular_text import confirmed_pilot, ROOT, uid
from test_task033_footer import multipart_fields, assert_links, FOOTER

DAY2=DAY1+timedelta(days=1)

class HeavyTests(TestCase):
    def setUp(self):
        for target in ("socket.socket","socket.create_connection","http.client.HTTPSConnection"):
            x=patch(target,side_effect=AssertionError("network forbidden"));x.start();self.addCleanup(x.stop)
        t=TemporaryDirectory();self.addCleanup(t.cleanup);self.root=Path(t.name)
        self.raw=sample_raw()
        self.base=rt.ApprovedTextBundle(rules.local_day(DAY2),"a"*40,rt.digest(self.raw),self.raw)
        self.catalog=self.base.catalog(self.root)
        self.cards,self.assets=card_fixture(self.catalog["posts"],per=24)
        self.fake=FakeGitHub()
        pilot,witness=confirmed_pilot();record=cp.commission(pilot,witness)
        sh=self.fake.put(gh.STATE,{**pilot,cp.CHECKPOINT:cp.encode(record)})
        self.fake.put(gh.WITNESS,{gh.ANCHOR:journal._encode({"phase":"ready","commit":sh,"digest":cp.chain(cp.encode(record)),"revision":4})})
        self.files=gh.GitHubFiles(self.fake.execute,media_reader=lambda _,p:self.assets[p])
        self.store=gh.RegularStore(self.files)

    def bundle(self,cards=None,kind=media.ApprovedCardHeavyBundle,day=None):
        data=journal._encode(self.cards if cards is None else cards)
        return kind(day or self.base.day,"a"*40,self.base.sha256,self.raw,rt.digest(data),data)

    def install(self,b):
        approval=gh.make_approval(b,self.root,owner_approved=True)
        self.fake.put(gh.CONTENT,{gh.CSV:b.raw,gh.APPROVAL:approval,media.VARIANTS:b.variants_raw})
        return rel.daily_ready(self.files,b.day,self.root,balanced_required=True)

    def test_exact_48_12_assigned_with_split_and_footer(self):
        b=self.install(self.bundle())
        self.assertIsInstance(b,media.ApprovedCardHeavyBundle)
        plan=self.store.rotate(b,self.root,at=DAY2+timedelta(minutes=5),run_id=uid()).state["journal"][-1]
        a=plan["assignments"]
        posts={p["id"]:p for p in self.catalog["posts"]}
        self.assertEqual(len({x["post_id"] for x in a}),60)
        self.assertEqual(Counter((x["variant_type"],bool(posts[x["post_id"]]["author"])) for x in a),
                         {("card",False):24,("card",True):24,("plain",False):6,("plain",True):6})
        self.assertEqual({x["post_id"] for x in a if x["variant_type"]=="card"},{v["post_id"] for v in self.cards})
        self.assertEqual(plan["profile"],rt.footer_profile(0,card_heavy=True))
        self.assertEqual([x["cta_planned"] for x in a],rules.footer_flags(plan["profile"],plan["seed"],60))
        self.assertEqual(cp.check_bundle(self.store._read().record,b,self.root),self.catalog)
        self.assertEqual(self.store.pinned_bundle(self.root),b)
        with self.assertRaises(Exception):cp.check_bundle(self.store._read().record,self.bundle(kind=media.ApprovedCardBundle),self.root)

    def test_exact_card_footer_only_and_plain_through_live_tick(self):
        b=self.install(self.bundle())
        plan=self.store.rotate(b,self.root,at=DAY2,run_id=uid()).state["journal"][-1]
        a=plan["assignments"]
        card=next(x for x in a if x["variant_type"]=="card" and x["cta_planned"])
        plain=next(x for x in a if x["variant_type"]=="plain")
        transport=Transport(self.store);requests=[]
        original=transport.send
        def send(req):
            requests.append(req)
            return original(req)
        client=tg.TelegramClient(token="1:"+"fixture_only_"*3,target=-123,
                                 transport=type("T",(),{"send":lambda _,r:send(r)})())
        picked=sorted([card,plain],key=lambda x:x["planned_at"])
        for x in picked:
            at=rules.parse_at(x["planned_at"])
            self.assertEqual(gh.day_tick(self.store,b,self.root,clock=lambda:at,client=client,run_id=uid()).status,"confirmed")
        self.assertEqual(transport.sends,2)
        for x,req in zip(picked,requests):
            if x["variant_type"]=="card":
                fields=multipart_fields(req)
                self.assertEqual(fields["caption"].decode(),FOOTER)
                assert_links(self,FOOTER,json.loads(fields["caption_entities"]))
                self.assertTrue(req.url.endswith("/sendPhoto"))
            else:
                self.assertTrue(req.url.endswith("/sendMessage"))
                post=next(p for p in self.catalog["posts"] if p["id"]==x["post_id"])
                expected=post["text"]+("\n– "+post["author"] if post["author"] else "")
                if x["cta_planned"]:expected+="\n\n"+FOOTER
                self.assertEqual(json.loads(req.body)["text"],expected)
        self.assertEqual(self.store._read().record["last_message_id"],125)

    def test_approval_and_legacy_gate_and_wrong_cards(self):
        for cards in (self.cards[:-1],self.cards+[self.cards[0]],self.cards[:24]+self.cards[:24]):
            with self.assertRaises(Exception):gh.make_approval(self.bundle(cards),self.root,owner_approved=True)
        with self.assertRaises(Exception):gh.make_approval(self.bundle(day=rules.local_day(DAY1)),self.root,owner_approved=True)
        with self.assertRaises(Exception):gh.make_approval(self.bundle(),self.root,owner_approved=False)
        old_cards,_=card_fixture(self.catalog["posts"])
        old=self.bundle(old_cards,kind=media.ApprovedCardBundle)
        self.assertIsNone(self.install(old))
        self.assertIsInstance(rel.daily_ready(self.files,old.day,self.root),media.ApprovedCardBundle)
        self.assertNotIsInstance(rel.daily_ready(self.files,old.day,self.root),media.ApprovedCardHeavyBundle)
        v=gh.make_approval(self.bundle(),self.root,owner_approved=True)
        self.assertEqual(json.loads(v)["format"],4)
        bad=dict(rt.footer_profile(0),max_branded_cards_per_day=48)
        with self.assertRaises(rules.ScheduleError):rules.validate_profile(bad)

    def test_plain_quota_is_12_and_old_profile_30(self):
        at=DAY2+timedelta(hours=12)
        for profile,maximum in ((rt.footer_profile(0,card_heavy=True),12),(rt.footer_profile(0),30)):
            self.assertEqual(rules.balanced_plain(profile),maximum)
            slot={"assigned_at":rules.local_day(at),"planned_at":at.isoformat().replace("+00:00","Z"),
                  "date":rules.local_day(at),"profile":profile,"assignment":{"variant_type":"plain"}}
            cur=state.initial_state(uid())
            with patch.object(rules,"confirmed_counts",return_value={"total":maximum,"hour":0,"card":0,"video":0}):
                with self.assertRaisesRegex(rules.ScheduleError,"quota"):rules.reservation_allowed(cur,slot,at)

    def test_converter_format4(self):
        spec=importlib.util.spec_from_file_location("media_pack",ROOT/"scripts/prepare_approved_media_pack.py")
        pack=importlib.util.module_from_spec(spec);spec.loader.exec_module(pack)
        cards,assets=card_fixture(self.catalog["posts"],png=True,per=24)
        archive=self.root/"draft.zip";csv=self.root/"quotes.csv";csv.write_bytes(self.raw)
        with ZipFile(archive,"w") as z:
            z.writestr("content/posts.json",journal._encode(self.catalog))
            z.writestr("variants.json",journal._encode(cards+[{"variant_type":"video"}]*5))
            for path,data in assets.items():z.writestr(path,data)
        out=self.root/"public"
        pack.prepare_balanced(archive,csv,out,day=self.base.day,expected_sha=self.base.sha256,
                              archive_sha=rt.digest(archive.read_bytes()),owner_approved=True,card_heavy=True)
        self.assertEqual(json.loads((out/"approval.json").read_bytes())["format"],4)
        self.assertEqual(len(list((out/"images").glob("*.png"))),48)
        self.assertEqual(len(json.loads((out/"variants.json").read_bytes())),48)
        self.assertEqual(list(out.rglob("*.mp4")),[])
