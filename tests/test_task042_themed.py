"""TASK-042 editorial approval tests, synthetic content only."""
from collections import Counter
import copy
from dataclasses import replace
from datetime import timedelta
import importlib.util
import json
from unittest import TestCase
from zipfile import ZipFile
from telegram_bot import (regular_text as rt,regular_media as media,regular_github as gh,
    regular_checkpoint as cp,regular_release as rel,schedule_rules as rules,
    sharded_git_journal as journal,regular_mtproto as mt)
import test_task039_card_medium as medtests
DAY3=medtests.DAY3
from test_task032_balanced import card_fixture
from test_regular_text import ROOT,uid,rows_bytes
from test_task037_mtproto import FakeBackend

DAY4=DAY3+timedelta(days=1)
START=DAY4+timedelta(hours=8,minutes=7)

class ThemedIntegration(TestCase):
    setUp=medtests.MediumTests.setUp
    install_medium=medtests.MediumTests.install_medium

    def bundle(self,png=False):
        rows=[(f"Синтетический тест тематического плана номер {i}", "-Тест Автор" if i<2 else "") for i in range(20)]
        raw=rows_bytes(rows)
        base=rt.ApprovedTextBundle(rules.local_day(DAY4),"a"*40,rt.digest(raw),raw)
        catalog=base._catalog(self.root,attributed_counts=(2,),post_count=20)
        posts=catalog["posts"]
        picks=[posts[0]]+posts[2:9]+[posts[1]]+posts[9:]
        # card_fixture uses one from each attribution pool; create one original per call and substitute ID,
        # preserving distinct fixture bytes and UUIDs.
        cards,assets=card_fixture([dict(p,author=None if i<4 else "Fixture") for i,p in enumerate(posts[:8])],png=png,per=4)
        for v,p in zip(cards,picks[:8]): v["post_id"]=p["id"]
        selected=[{"post_id":p["id"],"theme":("gestalt" if i<10 else "motivation" if i<16 else "deep"),
                   "humor":i in (1,2,3,4,9,10,11,12,13,14)} for i,p in enumerate(picks)]
        vr=journal._encode(cards);sel=journal._encode(selected)
        b=media.ApprovedCardThemedBundle(base.day,base.commit,base.sha256,raw,rt.digest(vr),vr,rt.digest(sel),sel)
        return b,catalog,cards,assets,selected

    def install(self):
        b,catalog,cards,assets,selected=self.bundle()
        oid=self.fake.put(gh.CONTENT,{gh.CSV:b.raw,gh.APPROVAL:gh.make_approval(b,self.root,owner_approved=True),
                         media.VARIANTS:b.variants_raw,media.SELECTION:b.selection_raw})
        self.assets[oid]=assets
        return rel.daily_ready(self.files,b.day,self.root,balanced_required=True)

    def test_exact_selected_rollover_and_delivery(self):
        old=self.install_medium(DAY3," Previous frozen day.")
        self.store.rotate(old,self.root,at=DAY3,run_id=uid())
        previous=self.store._read().record
        b=self.install()
        plan=self.store.rotate(b,self.root,at=START,run_id=uid()).state["journal"][-1]
        record=self.store._read().record
        self.assertEqual(plan["profile"]["hourly_policy"],rules.THEMED_HOURLY_POLICY)
        rows=b.selection(self.root); selected={r["post_id"]:r for r in rows}
        self.assertEqual(set(selected),{a["post_id"] for a in plan["assignments"]})
        posts={p["id"]:p for p in b.catalog(self.root)["posts"]}
        self.assertEqual(Counter((a["variant_type"],bool(posts[a["post_id"]]["author"])) for a in plan["assignments"]),
                         {("card",True):1,("card",False):7,("plain",True):1,("plain",False):11})
        self.assertEqual(Counter(selected[a["post_id"]]["theme"] for a in plan["assignments"]),{"gestalt":10,"motivation":6,"deep":4})
        self.assertEqual(Counter(a["variant_type"] for a in plan["assignments"] if selected[a["post_id"]]["humor"]),{"card":4,"plain":6})
        self.assertEqual(Counter(Counter(rules.local_hour(rules.parse_at(a["planned_at"]))[1] for a in plan["assignments"]).values()),{1:10,2:5})
        self.assertEqual(self.store.files.blob(self.store.files.head(gh.STATE),cp.archive_path(previous["day"])),cp.encode(previous))
        self.assertEqual(cp.decode(cp.encode(record)),record)
        self.assertEqual(self.store.pinned_bundle(self.root),b)
        self.assertEqual(cp.check_bundle(record,b,self.root),b.catalog(self.root))
        first=plan["assignments"][0]
        at=rules.parse_at(first["planned_at"])
        f=FakeBackend(store=self.store,ident=124)
        with mt.MTProtoPublisher(backend=f) as client:
            self.assertEqual(gh.day_tick(self.store,b,self.root,clock=lambda:at,client=client,run_id=uid()).status,"confirmed")
        self.assertEqual(f.sends[0].payload_digest,first["payload_digest"])

    def test_invalid_selection_fails_closed(self):
        b,catalog,cards,assets,selected=self.bundle()
        b.variants(self.root)
        mutations=[lambda r:r.pop(),lambda r:r.append(copy.deepcopy(r[0])),
                   lambda r:r[0].update(post_id=r[1]["post_id"]),lambda r:r[0].update(theme="other"),
                   lambda r:r[0].update(theme="deep"),lambda r:r[0].update(humor=1),
                   lambda r:r[0].update(humor=True),lambda r:r[1].update(post_id=uid()),
                   lambda r:r[8].update(post_id=r[-1]["post_id"])]
        for mutate in mutations:
            rows=copy.deepcopy(selected);mutate(rows);raw=journal._encode(rows)
            with self.assertRaises(Exception):replace(b,selection_raw=raw,selection_sha256=rt.digest(raw)).variants(self.root)
        with self.assertRaises(Exception):replace(b,selection_sha256="0"*64).variants(self.root)
        oversized=rows_bytes([(f"Тест номер {i}","-Автор" if i<10 else "") for i in range(100)])
        with self.assertRaises(Exception):replace(b,raw=oversized,sha256=rt.digest(oversized)).catalog(self.root)

    def test_selected_id_in_history_holds(self):
        b=self.install()
        record=self.store._read().record
        chosen=b.selection(self.root)[0]["post_id"]
        key=cp.bucket(chosen);raw=journal._encode([chosen])
        record["index"][key]=cp.chain(raw)
        with self.assertRaises(Exception):
            cp.rollover(record,b,self.root,at=START,run_id=uid(),read_blob=lambda p:raw if p==cp.index_path(key) else None)

    def test_converter(self):
        b,catalog,cards,assets,selected=self.bundle(png=True)
        spec=importlib.util.spec_from_file_location("themed_pack",ROOT/"scripts/prepare_approved_media_pack.py")
        pack=importlib.util.module_from_spec(spec);spec.loader.exec_module(pack)
        csv=self.root/"quotes.csv";csv.write_bytes(b.raw)
        selection=self.root/"selection.json";selection.write_bytes(b.selection_raw)
        archive=self.root/"draft.zip"
        with ZipFile(archive,"w") as z:
            z.writestr("content/posts.json",journal._encode(catalog));z.writestr("variants.json",journal._encode(cards))
            for path,data in assets.items():z.writestr(path,data)
        out=self.root/"public"
        args=dict(day=b.day,expected_sha=b.sha256,archive_sha=rt.digest(archive.read_bytes()),
                  card_themed=True,selection=selection,selection_sha256=b.selection_sha256)
        with self.assertRaises(Exception):pack.prepare_balanced(archive,csv,out,owner_approved=False,**args)
        pack.prepare_balanced(archive,csv,out,owner_approved=True,**args)
        a=json.loads((out/"approval.json").read_bytes())
        self.assertEqual(a["format"],7)
        self.assertEqual(a["selection_sha256"],b.selection_sha256)
        self.assertEqual((out/"selection.json").read_bytes(),b.selection_raw)
        self.assertEqual(len(list((out/"images").glob("*.png"))),8)
