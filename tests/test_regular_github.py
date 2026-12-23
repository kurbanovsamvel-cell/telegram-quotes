"""TASK-023 — GitHub protocol simulation, never network."""
import base64
import hashlib
import json
from datetime import date, timedelta
from unittest import TestCase
from unittest.mock import patch
from contextlib import ExitStack
from telegram_bot import live_regular as live
from telegram_bot import regular_checkpoint as cp, regular_github as gh, regular_text as rt
from telegram_bot import remote_state as remote, state, schedule_rules as rules, telegram_client as tg
from telegram_bot import sharded_git_journal as journal
from test_regular_text import confirmed_pilot, ROOT, DAY0, uid, ts, mixed_rows, rows_bytes

class FakeGitHub:
    def __init__(self):
        self.refs={};self.trees={};self.parents={};self.calls=0;self.writes=[];self.fail=None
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
        elif q==gh.COMMIT_QUERY:
            oid=v["expression"];parent=self.parents[oid]
            old=self.trees[parent];new=self.trees[oid]
            count=sum(old.get(p)!=new.get(p) for p in set(old)|set(new))
            result={**repo,"object":{"__typename":"Commit","oid":oid,"repository":repo,
                    "changedFilesIfAvailable":count,"parents":{"totalCount":1,"nodes":[{"oid":parent}]}}}
        elif q==gh.BLOB_QUERY:
            oid,path=v["expression"].split(":",1);raw=self.trees[oid].get(path)
            b=None if raw is None else {"__typename":"Blob","oid":remote._object_oid(b"blob",raw),"byteSize":len(raw),"isBinary":False,"isTruncated":False,"text":raw.decode()}
            result={**repo,"object":b}
        else:
            x=v["input"];branch=x["branch"]["branchName"];before=x["expectedHeadOid"]
            if self.refs[branch]!=before: return {"errors":[{"message":"CAS conflict"}]}
            files=dict(self.trees[before])
            adds={i["path"]:base64.b64decode(i["contents"]) for i in x["fileChanges"]["additions"]}
            files.update(adds);oid=self.put(branch,files);self.parents[oid]=before;self.writes.append(branch)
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
    def test_owner_reconcile_unknown_and_expire_preserves_history(self):
        plan=self.first();self.transport.timeout=True
        self.assertEqual(self.tick().status,"unknown")
        v=self.store._read();old=v.record;event=old["events"][-1]
        args=dict(slot_id=event["slot_id"],attempt_id=event["attempt_id"],at=event["at"],run_id=uid())
        for wrong in (dict(owner_approved=False),dict(owner_approved=True,attempt_id=uid()),dict(owner_approved=True,slot_id=uid())):
            with self.assertRaises(Exception):
                self.store.reconcile_unknown_not_sent(v.state_head,**{**args,**wrong})
        candidate=state.reconcile_rejected(cp.projection(old),retry_after=None,owner_approved=True,**args)
        with self.assertRaises(Exception):self.store.compare_and_swap(v.state_head,candidate)
        self.store.reconcile_unknown_not_sent(v.state_head,owner_approved=True,**args)
        mid=self.store._read()
        self.assertEqual(mid.record["events"][:-1],old["events"])
        self.assertEqual(mid.record["events"][-1]["action"],"reconcile_rejected")
        self.assertEqual(self.transport.sends,1)
        with self.assertRaises(Exception):
            self.store.compare_and_swap(mid.state_head,state.expire_slot(cp.projection(mid.record),slot_id=args["slot_id"],at=args["at"],run_id=uid()))
        with self.assertRaises(Exception):self.store.expire_reconciled(v.state_head,owner_approved=True,**args)
        self.store.expire_reconciled(mid.state_head,owner_approved=True,**args)
        done=self.store._read()
        self.assertEqual(done.record["events"][:-2],old["events"])
        self.assertEqual(done.record["last_message_id"],old["last_message_id"])
        self.assertEqual(done.record["last_confirmed"],old["last_confirmed"])
        self.assertEqual(done.record["events"][0],old["events"][0])
        self.assertEqual(self.tick().status,"idle")
        self.transport.timeout=False
        self.now=rules.parse_at(plan["journal"][-1]["assignments"][1]["planned_at"])
        self.assertEqual(self.tick().status,"confirmed")
        self.assertEqual(self.transport.sends,2)
        self.now=DAY0+timedelta(days=1);self.bundle=self.publish_content(self.now)
        archived=self.store._read().record
        self.rotate()
        got=self.store._read()
        self.assertEqual(cp.decode(self.files.blob(got.state_head,cp.archive_path(rules.local_day(DAY0)))),archived)

    def test_interrupted_owner_reconciliation_no_repeat(self):
        self.first();self.transport.timeout=True;self.assertEqual(self.tick().status,"unknown")
        v=self.store._read();event=v.record["events"][-1]
        args=dict(slot_id=event["slot_id"],attempt_id=event["attempt_id"],at=event["at"],run_id=uid(),owner_approved=True)
        self.fake.fail=gh.STATE
        with self.assertRaises(Exception):self.store.reconcile_unknown_not_sent(v.state_head,**args)
        with self.assertRaises(Exception):self.store.read()
        with self.assertRaises(Exception):self.store.recover_confirmation()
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
    def interrupt_confirmation(self,point):
        self.first()
        original=self.files.cas
        def cas(branch,before,additions):
            if self.transport.sends:
                if point=="before_witness" and branch==gh.WITNESS:
                    raise TimeoutError()
                if point=="before_state" and branch==gh.STATE:
                    raise TimeoutError()
                if point=="after_state" and branch==gh.STATE:
                    original(branch,before,additions);raise TimeoutError()
                if point=="after_pending" and branch==gh.WITNESS:
                    original(branch,before,additions);raise TimeoutError()
                if point=="after_ready" and branch==gh.WITNESS and b'"phase":"ready"' in additions[gh.ANCHOR]:
                    original(branch,before,additions);raise TimeoutError()
                if point=="before_ready" and branch==gh.WITNESS and b'"phase":"ready"' in additions[gh.ANCHOR]:
                    raise TimeoutError()
            return original(branch,before,additions)
        with patch.object(self.files,"cas",side_effect=cas):
            with self.assertRaises(Exception):self.tick()
        self.assertEqual(self.transport.sends,1)

    def verify_recovery(self):
        # A fresh runner has no process-local Telegram outcome.
        fresh=gh.RegularStore(gh.GitHubFiles(self.fake.execute))
        self.assertTrue(fresh.recover_confirmation())
        v=fresh._read()
        self.assertEqual(v.record["last_message_id"],124)
        self.assertEqual(v.record["revision"],7)
        self.assertFalse(fresh.recover_confirmation())
        self.assertEqual(self.tick().status,"idle")
        self.assertEqual(self.transport.sends,1)

    def test_confirm_before_state_recovers(self):
        self.interrupt_confirmation("before_state")
        self.verify_recovery()
    def test_confirm_state_ack_lost_recovers(self):
        self.interrupt_confirmation("after_state")
        self.verify_recovery()
    def test_confirm_pending_ack_lost_recovers(self):
        self.interrupt_confirmation("after_pending")
        self.verify_recovery()
    def test_confirm_ready_write_lost_recovers(self):
        self.interrupt_confirmation("before_ready")
        self.verify_recovery()
    def test_confirm_ready_ack_lost_already_ready(self):
        self.interrupt_confirmation("after_ready")
        self.assertFalse(self.store.recover_confirmation())
        self.assertEqual(self.store._read().record["last_message_id"],124)
        self.assertEqual(self.tick().status,"idle")
        self.assertEqual(self.transport.sends,1)

    def test_pending_reserve_no_repair(self):
        self.first();self.fake.fail=gh.STATE
        with self.assertRaises(Exception):self.tick()
        before=len(self.fake.writes)
        with self.assertRaises(Exception):self.store.recover_confirmation()
        self.assertEqual(len(self.fake.writes),before)
        self.assertEqual(self.transport.sends,0)

    def test_pending_unknown_no_repair(self):
        self.first();self.transport.timeout=True
        original=self.files.cas
        def cas(branch,before,additions):
            if self.transport.sends and branch==gh.STATE:raise TimeoutError()
            return original(branch,before,additions)
        with patch.object(self.files,"cas",side_effect=cas):
            with self.assertRaises(Exception):self.tick()
        before=len(self.fake.writes)
        with self.assertRaises(Exception):self.store.recover_confirmation()
        self.assertEqual(len(self.fake.writes),before)
        self.assertEqual(self.transport.sends,1)

    def run_live(self,*,mode="tick",preflight_error=False):
        # Actual production entrypoint, simulated GitHub transport, and explicit
        # assertion that recovery cannot instantiate a Telegram client.
        with ExitStack() as stack:
            stack.enter_context(patch.object(live,"guard",return_value=(mode,date(2026,1,1),None)))
            stack.enter_context(patch.object(live,"preflight",side_effect=RuntimeError() if preflight_error else None))
            stack.enter_context(patch.object(live,"rate_guard"))
            factory=stack.enter_context(patch.object(gh,"RegularGraphQLExecutor"))
            factory.return_value.execute=self.fake.execute
            stack.enter_context(patch.object(live,"TelegramClient",side_effect=AssertionError("Telegram forbidden")))
            return live.main()

    def test_live_entrypoint_repairs_only_confirm(self):
        self.interrupt_confirmation("before_state")
        self.assertEqual(self.run_live(),0)
        self.assertEqual(self.store._read().record["last_message_id"],124)
        self.assertEqual(self.transport.sends,1)

    def test_live_entrypoint_preflight_hold_no_repair(self):
        self.interrupt_confirmation("before_state")
        before=len(self.fake.writes)
        self.assertEqual(self.run_live(preflight_error=True),1)
        self.assertEqual(len(self.fake.writes),before)

    def test_live_inspect_pending_never_repairs(self):
        self.interrupt_confirmation("before_state")
        before=len(self.fake.writes)
        self.assertEqual(self.run_live(mode="inspect"),1)
        self.assertEqual(len(self.fake.writes),before)

    def test_confirm_before_proof_holds(self):
        self.interrupt_confirmation("before_witness")
        self.assertFalse(self.store.recover_confirmation())
        self.assertEqual(self.tick().status,"blocked")
        self.assertEqual(self.transport.sends,1)
    def test_legacy_or_tampered_proof_holds(self):
        self.interrupt_confirmation("before_state")
        wh=self.fake.refs[gh.WITNESS]
        a=gh._validate_anchor(self.files.blob(wh,gh.ANCHOR))
        for mode in ("missing","digest","event"):
            with self.subTest(mode=mode):
                b=json.loads(json.dumps(a))
                if mode=="missing":del b["confirm_event"]
                if mode=="digest":b["next_digest"]="f"*64
                if mode=="event":b["confirm_event"]["message_id"]+=1
                self.fake.trees[wh][gh.ANCHOR]=journal._encode(b)
                before=len(self.fake.writes)
                with self.assertRaises(Exception):self.store.recover_confirmation()
                self.assertEqual(len(self.fake.writes),before)
        self.assertEqual(self.transport.sends,1)
    def test_confirm_wrong_state_head_holds(self):
        self.interrupt_confirmation("before_state")
        sh=self.fake.refs[gh.STATE]
        self.fake.put(gh.STATE,self.fake.trees[sh])
        before=len(self.fake.writes)
        with self.assertRaises(Exception):self.store.recover_confirmation()
        self.assertEqual(len(self.fake.writes),before)
    def test_confirm_extra_state_change_holds(self):
        self.interrupt_confirmation("after_state")
        sh=self.fake.refs[gh.STATE]
        self.fake.trees[sh]["unexpected.txt"]=b"x"
        before=len(self.fake.writes)
        with self.assertRaises(Exception):self.store.recover_confirmation()
        self.assertEqual(len(self.fake.writes),before)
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
