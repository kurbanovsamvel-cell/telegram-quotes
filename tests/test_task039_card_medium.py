"""TASK-039: format-5 36/24 plan, day rollover and fail-closed regression."""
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
from telegram_bot import (regular_text as rt,regular_media as media,regular_github as gh,
    regular_checkpoint as cp,regular_release as rel,schedule_rules as rules,state,
    sharded_git_journal as journal,regular_mtproto as mt)
from test_regular_text import ROOT,uid,rows_bytes,mixed_rows,confirmed_pilot
from test_task032_balanced import DAY1,card_fixture,sample_raw
import test_task033_footer as footer_tests
from test_task037_mtproto import FakeBackend
from test_regular_github import FakeGitHub

DAY2=DAY1+timedelta(days=1)
DAY3=DAY2+timedelta(days=1)

class MediumTests(TestCase):
    def setUp(self):
        for target in ("socket.create_connection","http.client.HTTPSConnection"):
            x=patch(target,side_effect=AssertionError("network forbidden"));x.start();self.addCleanup(x.stop)
        t=TemporaryDirectory();self.addCleanup(t.cleanup);self.root=Path(t.name)
        pilot,witness=confirmed_pilot();record=cp.commission(pilot,witness)
        self.fake=FakeGitHub()
        sh=self.fake.put(gh.STATE,{**pilot,cp.CHECKPOINT:cp.encode(record)})
        self.fake.put(gh.WITNESS,{gh.ANCHOR:journal._encode({"phase":"ready","commit":sh,"digest":cp.chain(cp.encode(record)),"revision":4})})
        self.assets={}
        self.files=gh.GitHubFiles(self.fake.execute,media_reader=lambda c,p:self.assets[c][p])
        self.store=gh.RegularStore(self.files)
    def install_medium(self,at,suffix,kind=media.ApprovedCardMediumBundle,per=18):
        raw=rows_bytes([(text+suffix,author) for text,author in mixed_rows((ROOT/"content/trial/quotes.csv").read_bytes())])
        day=rules.local_day(at)
        base=rt.ApprovedTextBundle(day,"a"*40,rt.digest(raw),raw)
        cards,assets=card_fixture(base.catalog(self.root)["posts"],per=per)
        data=journal._encode(cards)
        bundle=kind(day,"a"*40,base.sha256,raw,rt.digest(data),data)
        approval=gh.make_approval(bundle,self.root,owner_approved=True)
        oid=self.fake.put(gh.CONTENT,{gh.CSV:raw,gh.APPROVAL:approval,media.VARIANTS:data})
        self.assets[oid]=assets
        return rel.daily_ready(self.files,day,self.root,balanced_required=True)

    def test_exact_v6_rollover_retains_v4_and_sends_through_mtproto(self):
        old=footer_tests.FooterRolloverTests.install(self,DAY2," Старый тестовый день.")
        plan=self.store.rotate(old,self.root,at=DAY2,run_id=uid()).state["journal"][-1]
        before=self.store._read().record
        self.assertEqual(len([a for a in plan["assignments"] if a["variant_type"]=="card"]),48)
        b=self.install_medium(DAY3," Новый тестовый день.")
        self.assertIsInstance(b,media.ApprovedCardMediumBundle)
        new=self.store.rotate(b,self.root,at=DAY3,run_id=uid()).state["journal"][-1]
        record=self.store._read().record
        self.assertEqual(new["profile"],rt.footer_profile(rules.footer_tail(plan),card_medium=True,short_footer=True))
        posts={p["id"]:p for p in b.catalog(self.root)["posts"]}
        self.assertEqual(Counter((a["variant_type"],bool(posts[a["post_id"]]["author"])) for a in new["assignments"]),
                         {("card",True):18,("card",False):18,("plain",True):12,("plain",False):12})
        self.assertEqual(cp.check_bundle(record,b,self.root),b.catalog(self.root))
        self.assertEqual(self.store.pinned_bundle(self.root),b)
        self.assertEqual(self.files.blob(self.files.head(gh.STATE),cp.archive_path(before["day"])),cp.encode(before))
        self.assertEqual(cp.decode(cp.encode(before)),before)
        self.assertFalse({a["post_id"] for a in plan["assignments"]}&{a["post_id"] for a in new["assignments"]})
        positions=[i for i,a in enumerate(plan["assignments"]+new["assignments"]) if a["cta_planned"]]
        self.assertTrue(all(10<=b-a<=15 for a,b in zip(positions,positions[1:])))
        selected=sorted([next(a for a in new["assignments"] if a["variant_type"]=="card" and a["cta_planned"]),
                         next(a for a in new["assignments"] if a["variant_type"]=="plain")],key=lambda a:a["planned_at"])
        for n,a in enumerate(selected,124):
            f=FakeBackend(store=self.store,ident=n)
            at=rules.parse_at(a["planned_at"])
            with mt.MTProtoPublisher(backend=f) as client:
                self.assertEqual(gh.day_tick(self.store,b,self.root,clock=lambda:at,client=client,run_id=uid()).status,"confirmed")
            self.assertEqual(f.sends[0].payload_digest,a["payload_digest"])
            if a["cta_planned"]:
                self.assertTrue(f.sends[0].text.endswith("Ссылка на канал | Сайт автора"))
        self.assertEqual(self.store._read().record["last_message_id"],125)
        self.assertEqual(self.store._read().record["events"][0]["assignments"],new["assignments"])

    def test_new_date_requires_v5_legacy_remains_readable(self):
        old=self.install_medium(DAY3," Older compatible format.",media.ApprovedCardHeavyBundle,24)
        self.assertIsNone(old)
        self.assertIsInstance(rel.daily_ready(self.files,rules.local_day(DAY3),self.root),media.ApprovedCardHeavyBundle)
        with self.assertRaises(Exception):self.install_medium(DAY2," Too soon.")
        self.assertIsInstance(self.install_medium(DAY3," New medium bundle."),media.ApprovedCardMediumBundle)

    def test_wrong_count_split_and_profile_fail_closed(self):
        for per in (17,19,24):
            with self.assertRaises(Exception): self.install_medium(DAY3," Wrong number.",per=per)
        self.assertEqual(rules.balanced_plain(rt.footer_profile(0,card_medium=True)),24)
        self.assertEqual(rules.balanced_plain(rt.footer_profile(0,card_heavy=True)),12)
        self.assertEqual(rules.balanced_plain(rt.footer_profile(0)),30)
        with self.assertRaises(Exception):rt.footer_profile(0,card_medium=True,card_heavy=True)
        with self.assertRaises(Exception):rules.validate_profile(dict(rt.footer_profile(0,card_medium=True),max_branded_cards_per_day=48))
        b=self.install_medium(DAY3," Valid medium.")
        self.store.rotate(b,self.root,at=DAY3,run_id=uid())
        bad=copy.deepcopy(self.store._read().record)
        bad["events"][0]["profile"]=rt.footer_profile(0,card_heavy=True)
        with self.assertRaises(Exception): cp.projection(bad)

    def test_converter_format5_exact(self):
        spec=importlib.util.spec_from_file_location("media_pack",ROOT/"scripts/prepare_approved_media_pack.py")
        pack=importlib.util.module_from_spec(spec);spec.loader.exec_module(pack)
        raw=sample_raw()
        base=rt.ApprovedTextBundle(rules.local_day(DAY3),"a"*40,rt.digest(raw),raw)
        catalog=base.catalog(self.root)
        cards,assets=card_fixture(catalog["posts"],png=True,per=18)
        archive=self.root/"draft.zip";csv=self.root/"quotes.csv";csv.write_bytes(raw)
        with ZipFile(archive,"w") as z:
            z.writestr("content/posts.json",journal._encode(catalog))
            z.writestr("variants.json",journal._encode(cards))
            for path,data in assets.items():z.writestr(path,data)
        out=self.root/"public"
        args=dict(day=base.day,expected_sha=base.sha256,archive_sha=rt.digest(archive.read_bytes()),card_medium=True)
        with self.assertRaises(Exception):pack.prepare_balanced(archive,csv,out,owner_approved=False,**args)
        pack.prepare_balanced(archive,csv,out,owner_approved=True,**args)
        self.assertEqual(json.loads((out/"approval.json").read_bytes())["format"],5)
        self.assertEqual(len(list((out/"images").glob("*.png"))),36)
        self.assertEqual(len(json.loads((out/"variants.json").read_bytes())),36)
        self.assertEqual(list(out.rglob("*.mp4")),[])
