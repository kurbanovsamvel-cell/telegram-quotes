"""TASK-023 — GitHub protocol simulation, never network."""
import base64
import hashlib
import json
from datetime import timedelta
from unittest import TestCase
from unittest.mock import patch
from telegram_bot import regular_checkpoint as cp, regular_github as gh, regular_text as rt
from telegram_bot import remote_state as remote, state, schedule_rules as rules, telegram_client as tg
from telegram_bot import sharded_git_journal as journal
from test_regular_text import confirmed_pilot, ROOT, DAY0, uid, ts, mixed_rows, rows_bytes

class FakeGitHub:
    def __init__(self):
        self.refs={};self.trees={};self.calls=0;self.writes=[];self.fail=None
    def put(self,branch,files):
        oid=hashlib.sha1((branch+str(len(self.trees))).encode()).hexdigest()
        self.refs[branch]=oid;self.trees[oid]=dict(files);return oid
    def execute(self,q,v):
        self.calls+=1
        assert gh.allowed(q,v)
        repo={"nameWithOwner":remote.REPOSITORY}
        if q==gh.HEAD_QUERY:
            branch=v["ref"].removeprefix("refs/heads/")
            result={**repo,"ref":{"name":branch,"prefix":"refs/heads/","target":{"__typename":"Commit","oid":self.refs[branch],"repository":repo}}}
        elif q==gh.BLOB_QUERY:
            oid,path=v["expression"].split(":",1);raw=self.trees[oid].get(path)
            b=None if raw is None else {"__typename":"Blob","oid":remote._object_oid(b"blob",raw),"byteSize":len(raw),"isBinary":False,"isTruncated":False,"text":raw.decode()}
            result={**repo,"object":b}
        else:
            x=v["input"];branch=x["branch"]["branchName"];before=x["expectedHeadOid"]
            if self.refs[branch]!=before: return {"errors":[{"message":"CAS conflict"}]}
            files=dict(self.trees[before])
            adds={i["path"]:base64.b64decode(i["contents"]) for i in x["fileChanges"]["additions"]}
            files.update(adds);oid=self.put(branch,files);self.writes.append(branch)
            if self.fail==branch:
                self.fail=None;raise TimeoutError("simulated lost ack")
            return {"data":{"createCommitOnBranch":{"commit":{"oid":oid,"repository":repo,"parents":{"totalCount":1,"nodes":[{"oid":before}]}}}}}
        return {"data":{"repository":result}}

class Transport:
    def __init__(self,store):self.store=store;self.sends=0;self.timeout=False
    def send(self,request):
        assert len([s for s in self.store.read().state["plan_slots"] if s["status"]=="reserved"])==1
        self.sends+=1
        if self.timeout:raise TimeoutError()
        return tg.HttpResponse(200,('{"ok":true,"result":{"message_id":%d,"chat":{"id":-123}}}'%(123+self.sends)).encode())

class CheckpointTests(TestCase):
    def setUp(self):
        for target in ("socket.socket","socket.create_connection","http.client.HTTPSConnection"):
            x=patch(target,side_effect=AssertionError("network forbidden"));x.start();self.addCleanup(x.stop)
        pilot,witness=confirmed_pilot()
        record=cp.commission(pilot,witness)
        self.fake=FakeGitHub()
        sh=self.fake.put(gh.STATE,{**pilot,cp.CHECKPOINT:cp.encode(record)})
        anchor={"phase":"ready","commit":sh,"digest":cp.chain(cp.encode(record)),"revision":4}
        self.fake.put(gh.WITNESS,{gh.ANCHOR:journal._encode(anchor)})
        self.files=gh.GitHubFiles(self.fake.execute);self.store=gh.RegularStore(self.files)
        self.raw=(ROOT/"content/trial/quotes.csv").read_bytes()
        self.now=DAY0;self.bundle=self.publish_content(self.now)
        self.transport=Transport(self.store)
        self.client=tg.TelegramClient(token="1:"+"fixture_only_"*3,target=-123,transport=self.transport)
    def publish_content(self,at,raw=None):
        raw=raw or self.raw
        bundle=rt.ApprovedTextBundle(rules.local_day(at),"a"*40,rt.digest(raw),raw)
        self.fake.put(gh.CONTENT,{gh.CSV:raw,gh.APPROVAL:gh.make_approval(bundle,ROOT,owner_approved=True)})
        return gh.approved_bundle(self.files,bundle.day,ROOT)
    def rotate(self):
        return self.store.rotate(self.bundle,ROOT,at=self.now,run_id=uid())
    def tick(self):
        return gh.day_tick(self.store,self.bundle,ROOT,clock=lambda:self.now,client=self.client,run_id=uid())
    def first(self):
        plan=self.rotate().state
        self.now=rules.parse_at(plan["journal"][-1]["assignments"][0]["planned_at"])
        return plan
    def test_pilot_and_rotate_and_confirm(self):
        plan=self.first()
        self.assertEqual(self.tick().status,"confirmed")
        self.assertEqual(self.tick().status,"idle")
        self.assertEqual(self.transport.sends,1)
        v=self.store._read()
        self.assertEqual(v.record["revision"],7)
        self.assertEqual(v.record["last_message_id"],124)
        self.assertEqual(v.record["pilot"],plan["journal"][:4])
        self.assertEqual(self.fake.writes,[gh.WITNESS,gh.STATE,gh.WITNESS]*3)
    def test_approved_mixed_text_bundle_through_rollover_tick_and_transport(self):
        self.now=DAY0+timedelta(days=1)
        self.bundle=self.publish_content(self.now,rows_bytes(mixed_rows(self.raw)))
        posts={p["id"]:p for p in self.bundle.catalog(ROOT)["posts"]}
        plan=self.rotate().state
        assignments=plan["journal"][-1]["assignments"]
        # Sample both forms at their pinned slots. The regular regression suite
        # already covers exhaustive replay, including maintenance of missed slots.
        picked=sorted([next(a for a in assignments if bool(posts[a["post_id"]]["author"])==kind)
                       for kind in (False,True)],key=lambda a:a["planned_at"])
        seen=set(); attributed=0
        original_send=self.transport.send
        def send(req):
            nonlocal attributed
            payload=json.loads(req.body)
            post=posts[assignment["post_id"]]
            expected=post["text"]+("\n– "+post["author"] if post["author"] else "")
            self.assertEqual(payload["text"],expected)
            self.assertTrue(req.url.endswith("/sendMessage"))
            self.assertNotIn(post["id"],seen);seen.add(post["id"])
            attributed+=bool(post["author"])
            return original_send(req)
        with patch.object(self.transport,"send",side_effect=send):
            for assignment in picked:
                self.now=rules.parse_at(assignment["planned_at"])
                self.assertEqual(self.tick().status,"confirmed")
        self.assertEqual(attributed,1)
        self.assertEqual(len(seen),2)
        self.assertEqual(self.store._read().record["last_message_id"],123+len(picked))
        self.assertEqual(self.store._read().record["pilot"],plan["journal"][:4])

    def test_next_day_archives_and_dedups(self):
        first=self.first()
        self.tick()
        self.now=DAY0+timedelta(days=1)
        self.bundle=self.publish_content(self.now)
        second=self.rotate().state
        self.assertFalse({a["post_id"] for a in first["journal"][-1]["assignments"]}&{a["post_id"] for a in second["journal"][-1]["assignments"]})
        v=self.store._read()
        archived=self.files.blob(v.state_head,cp.archive_path(rules.local_day(DAY0)))
        self.assertEqual(cp.chain(archived),v.record["previous_archive"]["sha256"])
        self.assertEqual(cp.decode(archived)["last_message_id"],124)
        self.assertEqual(v.record["last_message_id"],124)
        self.assertEqual(len(v.record["events"]),1)
    def test_lost_state_ack_blocks_no_send(self):
        self.first();self.fake.fail=gh.STATE
        with self.assertRaises(Exception):self.tick()
        self.assertEqual(self.transport.sends,0)
        with self.assertRaises(Exception):self.store.read()
    def test_uncertain_telegram_blocks_rotation(self):
        self.first();self.transport.timeout=True
        self.assertEqual(self.tick().status,"unknown")
        self.now=DAY0+timedelta(days=1);self.bundle=self.publish_content(self.now)
        with self.assertRaises(Exception):self.rotate()
        self.assertEqual(self.transport.sends,1)
    def test_full_hash_and_wrong_day(self):
        self.first()
        stale=rt.ApprovedTextBundle(self.bundle.day,self.bundle.commit,"1"*64,self.bundle.raw)
        with self.assertRaises(Exception):self.store.pinned_catalog(stale,ROOT)
        with self.assertRaises(Exception):gh.approved_bundle(self.files,"2026-12-24",ROOT)
    def test_rollback_of_state_detected(self):
        old=self.fake.refs[gh.STATE];self.rotate();self.fake.refs[gh.STATE]=old
        with self.assertRaises(Exception):self.store.read()
    def test_index_corruption_detected(self):
        self.rotate();v=self.store._read()
        key=next(iter(v.record["index"]))
        self.fake.trees[v.state_head][cp.index_path(key)]=b"[]"
        self.now=DAY0+timedelta(days=1);self.bundle=self.publish_content(self.now)
        with self.assertRaises(Exception):self.rotate()
    def test_write_allowlist(self):
        v={"input":{"branch":{"repositoryNameWithOwner":remote.REPOSITORY,"branchName":"main"},"expectedHeadOid":"a"*40,"message":{"headline":gh.HEADLINE},"fileChanges":{"additions":[]}}}
        self.assertFalse(gh.allowed(gh.CAS,v))
        self.assertFalse(gh.allowed(gh.BLOB_QUERY,{**gh.PREFIX,"expression":"a"*40+":.github/workflows/post.yml"}))
    def test_owner_approval_is_explicit(self):
        with self.assertRaises(Exception):gh.make_approval(self.bundle,ROOT,owner_approved=False)
    def test_pending_witness_lost_ack_blocks(self):
        self.first();self.fake.fail=gh.WITNESS
        with self.assertRaises(Exception):self.tick()
        self.assertEqual(self.transport.sends,0)
        with self.assertRaises(Exception):self.store.read()
    def test_stale_content_head_cannot_rotate(self):
        old=self.bundle
        self.publish_content(self.now)
        with self.assertRaises(Exception):self.store.rotate(old,ROOT,at=self.now,run_id=uid())
        self.assertEqual(self.fake.writes,[])
    def test_compact_checkpoint_size_does_not_accumulate_old_events(self):
        self.rotate()
        for i in range(1,5):
            self.now=DAY0+timedelta(days=i)
            # Unique, synthetic test-only suffix; never publish this text.
            raw=self.raw.replace(b";\n",(" "+str(i)+";\n").encode())
            self.bundle=self.publish_content(self.now,raw)
            self.rotate()
            v=self.store._read()
            self.assertEqual(len(v.record["events"]),1)
            self.assertEqual(v.record["revision"],5+i)
            self.assertLess(len(cp.encode(v.record)),100000)
        v=self.store._read()
        self.assertEqual(len([p for p in self.fake.trees[v.state_head] if p.startswith("regular/archive/")]),5)
    def test_pinned_bundle_survives_content_head_change(self):
        self.rotate()
        old=self.bundle
        self.publish_content(self.now)
        self.assertEqual(self.store.pinned_bundle(ROOT),old)
    def test_delayed_tick_expires_at_most_three_and_sends_current(self):
        plan=self.rotate().state
        assignments=plan["journal"][-1]["assignments"]
        self.now=rules.parse_at(assignments[6]["planned_at"])
        self.assertEqual(self.tick().status,"confirmed")
        v=self.store._read()
        self.assertEqual(sum(s["status"]=="expired" for s in cp.projection(v.record)["plan_slots"]),3)
        self.assertEqual(self.transport.sends,1)
