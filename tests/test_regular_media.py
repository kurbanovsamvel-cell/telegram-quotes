"""TASK-025: media delivery through real checkpoint logic, all I/O mocked."""
from collections import Counter
from datetime import timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from telegram_bot import regular_media as m, regular_github as gh, regular_checkpoint as cp
from telegram_bot import regular_text as rt, regular_release as rel, schedule_rules as rules
from telegram_bot import live_regular as live, telegram_client as tg, sharded_git_journal as j
from test_regular_github import FakeGitHub, Transport
from test_regular_text import confirmed_pilot, ROOT, DAY0, uid, mixed_rows, rows_bytes

class MediaTests(TestCase):
    def setUp(self):
        for target in ("socket.socket","socket.create_connection","http.client.HTTPSConnection"):
            x=patch(target,side_effect=AssertionError("network forbidden"));x.start();self.addCleanup(x.stop)
        t=TemporaryDirectory();self.addCleanup(t.cleanup);self.root=Path(t.name)
        pilot,witness=confirmed_pilot();record=cp.commission(pilot,witness)
        self.fake=FakeGitHub()
        sh=self.fake.put(gh.STATE,{**pilot,cp.CHECKPOINT:cp.encode(record)})
        self.fake.put(gh.WITNESS,{gh.ANCHOR:j._encode({"phase":"ready","commit":sh,"digest":cp.chain(cp.encode(record)),"revision":4})})
        self.assets={}; self.reads=[]
        def reader(commit,path):
            self.assertEqual(commit,self.oid);self.reads.append(path)
            return self.assets[path]
        self.files=gh.GitHubFiles(self.fake.execute,media_reader=reader)
        self.store=gh.RegularStore(self.files)
        self.raw=(ROOT/"content/trial/quotes.csv").read_bytes()
        base=rt.ApprovedTextBundle(rules.local_day(DAY0),"a"*40,rt.digest(self.raw),self.raw)
        posts=[p for p in base.catalog(self.root)["posts"] if rt.text_key(p["text"]) not in {rt.text_key(rt.PILOT_TEXT),rt.text_key(rt.KNOWN_LEGACY_LAST)}]
        variants=[]
        for i,p in enumerate(posts[:20]):
            kind="card" if i<15 else "video"
            data=b"\x89PNG\r\n\x1a\nfixture" if i<15 else b"\x00\x00\x00\x0cftypabcd"
            v={"variant_id":uid(),"post_id":p["id"],"variant_type":kind,
               "media_sha256":rt.digest(data),"status":"approved","editorial_approved":True,
               "rights_approved":True,"logo_approved":True,"audio_approved":i>=15,
               "duration_seconds":None if i<15 else 6.0}
            v["media"]=m.media_path(v);self.assets[v["media"]]=data;variants.append(v)
        self.variants=variants
        self.bundle=self.install(variants)
        self.transport=Transport(self.store)
        self.requests=[];self.text_payloads=[]
        def send(req):
            self.requests.append(req.url.rsplit("/",1)[1])
            if self.requests[-1] in ("sendPhoto", "sendVideo"):
                self.assertNotIn(b'name="caption"', req.body)
            else:
                self.text_payloads.append(json.loads(req.body)["text"])
            return self.transport.send(req)
        self.client=tg.TelegramClient(token="1:"+"fixture_only_"*3,target=-123,
                    transport=live.ApprovedTransport(type("T",(),{"send":lambda _,r:send(r)})()))
    def install(self,variants,at=DAY0):
        data=j._encode(variants)
        bundle=m.ApprovedMediaBundle(rules.local_day(at),"a"*40,rt.digest(self.raw),self.raw,rt.digest(data),data)
        approval=gh.make_approval(bundle,self.root,owner_approved=True)
        self.oid=self.fake.put(gh.CONTENT,{gh.CSV:self.raw,gh.APPROVAL:approval,m.VARIANTS:data})
        return rel.daily_ready(self.files,bundle.day,self.root)
    def rotate(self):
        return self.store.rotate(self.bundle,self.root,at=DAY0,run_id=uid()).state
    def test_all_formats_confirm_and_persist_without_duplicates(self):
        plan=self.rotate();assignments=plan["journal"][-1]["assignments"]
        counts=Counter(a["variant_type"] for a in assignments)
        self.assertEqual((counts["card"],counts["video"]),(15,5))
        self.assertLessEqual(len(assignments),60)
        self.assertEqual(len(self.reads),20)
        self.assertEqual(len(set(a["post_id"] for a in assignments)),len(assignments))
        # Simulate fresh runner for every scheduled job, downloading only due media.
        for a in assignments:
            with TemporaryDirectory() as d:
                now=rules.parse_at(a["planned_at"])
                b=self.store.pinned_bundle(Path(d))
                result=gh.day_tick(self.store,b,Path(d),clock=lambda:now,client=self.client,run_id=uid())
                self.assertEqual(result.status,"confirmed")
        self.assertEqual(Counter(self.requests),{"sendPhoto":15,"sendVideo":5,"sendMessage":counts["plain"]})
        v=self.store._read()
        self.assertEqual(v.record["last_message_id"],123+len(assignments))
        self.assertEqual(v.record["pilot"],plan["journal"][:4])
    def test_mixed_media_bundle_through_pinned_rollover_and_captionless_ticks(self):
        day=DAY0+timedelta(days=1)
        self.raw=rows_bytes(mixed_rows(self.raw))
        self.bundle=self.install(self.variants,at=day)
        posts={p["id"]:p for p in self.bundle.catalog(self.root)["posts"]}
        self.assertEqual(sum(p["author"] is not None for p in posts.values()),50)
        plan=self.store.rotate(self.bundle,self.root,at=day,run_id=uid()).state
        assignments=plan["journal"][-1]["assignments"]
        self.assertGreater(sum(bool(posts[a["post_id"]]["author"]) for a in assignments if a["variant_type"]=="card"),0)
        self.assertGreater(sum(bool(posts[a["post_id"]]["author"]) for a in assignments if a["variant_type"]=="video"),0)
        # Exercise attributed cards/video plus both plain text variants;
        # the exhaustive all-original fixture remains in the previous test.
        picked=sorted([next(a for a in assignments if a["variant_type"]==kind
                            and bool(posts[a["post_id"]]["author"])==attributed)
                       for kind,attributed in (("card",True),("video",True),("plain",True),("plain",False))],
                      key=lambda a:a["planned_at"])
        expected=[]
        for a in picked:
            if a["variant_type"]=="plain":
                p=posts[a["post_id"]]
                expected.append(p["text"]+("\n– "+p["author"] if p["author"] else ""))
            with TemporaryDirectory() as d:
                now=rules.parse_at(a["planned_at"])
                b=self.store.pinned_bundle(Path(d))
                result=gh.day_tick(self.store,b,Path(d),clock=lambda:now,client=self.client,run_id=uid())
                self.assertEqual(result.status,"confirmed")
        self.assertEqual(self.text_payloads,expected)
        self.assertTrue(any("– Тестовый Автор" in t for t in expected))
        self.assertEqual(Counter(self.requests),{"sendPhoto":1,"sendVideo":1,"sendMessage":2})
        self.assertEqual(self.store._read().record["pilot"],plan["journal"][:4])

    def test_tampered_bytes_no_plan_no_send(self):
        self.assets[self.variants[0]["media"]]=b"bad"
        with self.assertRaises(Exception):self.rotate()
        self.assertEqual(self.fake.writes,[])
        self.assertEqual(self.requests,[])
    def test_variant_manifest_tamper_no_send(self):
        self.fake.trees[self.oid][m.VARIANTS]=b"[]"
        with self.assertRaises(Exception):self.rotate()
        self.assertEqual(self.fake.writes,[])
    def test_reject_unapproved_metadata_and_path(self):
        for bad in ({"rights_approved":False},{"media":"images/../evil.png"},{"media_sha256":"0"*64}):
            values=[dict(self.variants[0],**bad)]
            with self.assertRaises(Exception):self.install(values)
    def test_media_changes_after_plan_block_before_reserve(self):
        plan=self.rotate()
        a=next(x for x in plan["journal"][-1]["assignments"] if x["variant_type"] in ("card","video"))
        v=next(x for x in self.variants if x["variant_id"]==a["variant_id"])
        self.assets[v["media"]]=b"bad"
        with TemporaryDirectory() as d:
            now=rules.parse_at(a["planned_at"])
            with self.assertRaises(Exception):gh.day_tick(self.store,self.bundle,Path(d),clock=lambda:now,client=self.client,run_id=uid())
        self.assertEqual(self.requests,[])
        self.assertFalse(any(s["status"]=="reserved" for s in self.store.read().state["plan_slots"]))
    def test_runtime_cannot_write_variants(self):
        self.assertFalse(gh._write_path(gh.STATE,m.VARIANTS))
        self.assertFalse(gh._write_path(gh.CONTENT,m.VARIANTS))

class RawReaderTests(TestCase):
    def test_fixed_endpoint_no_redirect_and_limit(self):
        from io import BytesIO
        path="images/"+uid()+".png"; calls=[]
        class Response:
            status=200
            def __init__(self):self.body=BytesIO(b"abc")
            def getheader(self,k):return "3" if k=="Content-Length" else None
            def read1(self,n):return self.body.read(n)
        class Conn:
            def __init__(self,host,**kwargs):calls.append(host)
            def request(self,method,path,headers):calls.extend([method,path,headers])
            def getresponse(self):return Response()
            def close(self):pass
        self.assertEqual(m.raw_read("a"*40,path,factory=Conn),b"abc")
        self.assertEqual(calls[:3],["raw.githubusercontent.com","GET","/"+m.REPO+"/"+"a"*40+"/"+path])
        self.assertNotIn("Authorization",calls[3])
        with self.assertRaises(Exception):m.raw_read("main",path,factory=Conn)
        with self.assertRaises(Exception):m.raw_read("a"*40,"images/../secrets.png",factory=Conn)
        Response.status=302
        with self.assertRaises(Exception):m.raw_read("a"*40,path,factory=Conn)
    def test_transport_rejects_animation(self):
        from types import SimpleNamespace
        with self.assertRaises(Exception):live.ApprovedTransport(None).send(SimpleNamespace(url="https://api.telegram.org/botX/sendAnimation"))
