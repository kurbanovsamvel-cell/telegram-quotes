"""TASK-024 no network: exact pilot migration, per-day approval and live gates."""
from datetime import datetime, timezone, timedelta
from unittest import TestCase
from unittest.mock import patch
from telegram_bot import regular_release as rel, regular_github as gh, regular_checkpoint as cp
from telegram_bot import live_regular as live, remote_sharded_trial as trial, github_trial_witness as witness
from telegram_bot import remote_state as remote, regular_text as rt, sharded_git_journal as j, schedule_rules as rules
from test_regular_github import FakeGitHub, Transport
from test_regular_text import confirmed_pilot, ROOT, DAY0, uid
from test_remote_sharded_trial import tree
from telegram_bot.telegram_client import TelegramClient

SHA="a"*40
UPDATED="2026-12-22T13:00:00Z"

class CommissionTests(TestCase):
    def setUp(self):
        for target in ("socket.socket","socket.create_connection","http.client.HTTPSConnection"):
            x=patch(target,side_effect=AssertionError("network forbidden"));x.start();self.addCleanup(x.stop)
        files,w=confirmed_pilot()
        self.record=cp.commission(files,w);self.fake=FakeGitHub()
        self.sh=self.fake.put(gh.STATE,files)
        raw=j._encode({"phase":"ready","anchor":{"commit":self.sh,"store_id":w.store_id,"revision":w.revision,"chain":w.chain}})
        self.wh=self.fake.put(gh.WITNESS,{"anchor.json":raw})
        self.fake.put(gh.CONTENT,{"quotes.csv":b"old"})
        for name,value in (("STATE_HEAD",self.sh),("WITNESS_HEAD",self.wh),("PILOT_CHAIN",w.chain)):
            x=patch.object(rel,name,value);x.start();self.addCleanup(x.stop)
        def execute(q,v):
            if q in (trial.READ,witness.READ):
                self.assertTrue(gh.allowed(q,v))
                branch=gh.STATE if q==trial.READ else gh.WITNESS
                oid=self.fake.refs[branch];repo={"nameWithOwner":remote.REPOSITORY}
                return {"data":{"repository":{**repo,"ref":{"name":branch,"prefix":"refs/heads/","target":{
                    "__typename":"Commit","oid":oid,"repository":repo,"tree":tree(self.fake.trees[oid]),
                    "parents":{"totalCount":1,"nodes":[{"oid":"f"*40}]}}}}}}
            return self.fake.execute(q,v)
        self.execute=execute;self.files=gh.GitHubFiles(execute)
        self.raw=(ROOT/"content/trial/quotes.csv").read_bytes()
    def commission(self):
        record=rel.inspect_pilot(self.files,self.execute)
        self.assertEqual(self.fake.writes,[])
        return rel.commission_verified(self.files,record,expected_state=self.sh,expected_witness=self.wh,owner_confirmed=True)
    def test_exact_pilot_migration_and_reentry_denied(self):
        v=self.commission()
        self.assertEqual(v.record["revision"],5)
        self.assertEqual(v.record["last_message_id"],123)
        self.assertEqual(v.record["pilot"],self.record["pilot"])
        self.assertEqual(self.fake.writes,[gh.WITNESS,gh.STATE,gh.WITNESS])
        self.assertEqual(self.fake.trees[v.state_head]["head.json"],self.fake.trees[self.sh]["head.json"])
        self.assertIn("anchor.json",self.fake.trees[v.witness_head])
        with self.assertRaises(Exception):rel.inspect_pilot(self.files,self.execute)
    def test_pending_commission_failure_holds(self):
        self.fake.fail=gh.STATE
        with self.assertRaises(Exception):self.commission()
        with self.assertRaises(Exception):gh.RegularStore(self.files).read()
        with self.assertRaises(Exception):rel.inspect_pilot(self.files,self.execute)
    def test_no_owner_permission(self):
        with self.assertRaises(Exception):rel.commission_verified(self.files,self.record,expected_state=self.sh,expected_witness=self.wh,owner_confirmed=False)
        self.assertEqual(self.fake.writes,[])
    def approve(self,day):
        bundle=rt.ApprovedTextBundle(day,SHA,rt.digest(self.raw),self.raw)
        self.fake.put(gh.CONTENT,{"quotes.csv":self.raw,"approval.json":gh.make_approval(bundle,ROOT,owner_approved=True)})
    def test_missing_stale_and_future_approval(self):
        d=rules.local_day(DAY0)
        self.assertIsNone(rel.daily_ready(self.files,d,ROOT))
        self.approve(d)
        self.assertIsNone(rel.daily_ready(self.files,rules.local_day(DAY0+timedelta(days=1)),ROOT))
        with self.assertRaises(Exception):rel.daily_ready(self.files,rules.local_day(DAY0-timedelta(days=1)),ROOT)
    def test_end_to_end_approved_day(self):
        self.commission()
        d=rules.local_day(DAY0);self.approve(d)
        bundle=rel.daily_ready(self.files,d,ROOT)
        store=gh.RegularStore(self.files)
        p=store.rotate(bundle,ROOT,at=DAY0,run_id=uid()).state
        t=Transport(store)
        c=TelegramClient(token="1:"+"fixture_only_"*3,target=-123,transport=t)
        now=rules.parse_at(p["journal"][-1]["assignments"][0]["planned_at"])
        r=gh.day_tick(store,store.pinned_bundle(ROOT),ROOT,clock=lambda:now,client=c,run_id=uid())
        self.assertEqual(r.status,"confirmed")
        self.assertEqual(t.sends,1)
        self.assertEqual(store._read().record["revision"],8)
        self.assertIsNone(rel.daily_ready(self.files,rules.local_day(DAY0+timedelta(days=1)),ROOT))
    def test_runtime_cannot_write_content_or_old_state(self):
        self.assertFalse(gh.allowed(trial.CAS,{}))
        with self.assertRaises(Exception):self.files.cas(gh.CONTENT,self.files.head(gh.CONTENT),{"quotes.csv":self.raw})
        self.assertEqual(self.fake.writes,[])

class GuardTests(TestCase):
    def env(self):
        return {"GITHUB_ACTIONS":"true","GITHUB_REPOSITORY":live.REPO,"GITHUB_REF":"refs/heads/main",
         "GITHUB_RUN_ATTEMPT":"1","GITHUB_WORKFLOW_REF":live.REPO+"/"+live.WORKFLOW+"@refs/heads/main",
         "GITHUB_SHA":SHA,"GITHUB_EVENT_NAME":"schedule","REG_MODE":"tick",
         "REGULAR_RELEASE":SHA+":2026-12-23:"+UPDATED}
    def test_guard_pinned_schedule(self):
        mode,start,updated=live.guard(self.env(),SHA)
        self.assertEqual((mode,start.isoformat(),updated.isoformat()),("tick","2026-12-23","2026-12-22T13:00:00+00:00"))
        for k,bad in (("REGULAR_RELEASE",""),("GITHUB_RUN_ATTEMPT","2"),("GITHUB_EVENT_NAME","workflow_dispatch"),("GITHUB_REF","refs/heads/dev/telegram-modernization")):
            with self.subTest(k=k),self.assertRaises(Exception):live.guard({**self.env(),k:bad},SHA)
    def test_manual_tick_exact_owner_pin_and_confirmation(self):
        e={**self.env(),"GITHUB_EVENT_NAME":"workflow_dispatch",
           "GITHUB_ACTOR":live.OWNER,"GITHUB_TRIGGERING_ACTOR":live.OWNER,
           "REG_RELEASE_SHA":SHA,"REG_START_DAY":"2026-12-23",
           "REG_RULESET_UPDATED":UPDATED,"REG_CONFIRM":live.MANUAL_CONFIRM}
        self.assertEqual(live.guard(e,SHA)[0],"tick")
        for key,bad in (("GITHUB_ACTOR","other"),("GITHUB_TRIGGERING_ACTOR","other"),
                        ("REG_CONFIRM",""),("REG_RELEASE_SHA","b"*40),
                        ("REG_START_DAY","2026-12-24"),("REG_RULESET_UPDATED","wrong"),
                        ("REGULAR_RELEASE",""),("GITHUB_RUN_ATTEMPT","2"),
                        ("GITHUB_REF","refs/heads/dev/telegram-schedule")):
            with self.subTest(key=key),self.assertRaises(Exception):
                live.guard({**e,key:bad},SHA)
    def test_manual_tick_and_limited_successor(self):
        s=(ROOT/".github/workflows/post-regular.yml").read_text()
        self.assertIn("cron: '7 5-19 * * *'",s)
        self.assertIn("inputs.mode == 'tick'",s)
        self.assertIn("inputs.confirmation == 'RUN REGULAR TICK'",s)
        self.assertIn("github.triggering_actor == 'kurbanovsamvel-cell'",s)
        self.assertIn("vars.TELEGRAM_REGULAR_RELEASE_024 == format('{0}:{1}:{2}'",s)
        self.assertEqual(s.count("actions: write"),1)
        self.assertIn("needs.tick.result == 'success'",s)
        self.assertIn("steps.session.outputs.next_hour",s)
        self.assertIn("inputs.mode == 'continue'",s)
        self.assertEqual(s.count("REG_MODE: tick"),1)
        self.assertIn("group: post-quote",s)
    def test_commission_requires_phrase(self):
        e={**self.env(),"REG_MODE":"commission","GITHUB_EVENT_NAME":"workflow_dispatch","REG_RELEASE_SHA":SHA,"REG_START_DAY":"2026-12-23","REG_RULESET_UPDATED":UPDATED}
        with self.assertRaises(Exception):live.guard(e,SHA)
        self.assertEqual(live.guard({**e,"REG_CONFIRM":live.CONFIRM},SHA)[0],"commission")
    def test_rule_timestamp_pinned_even_if_bypass_hidden(self):
        r={"id":live.RULESET,"source":live.REPO,"enforcement":"active","target":"branch","updated_at":UPDATED,
           "conditions":{"ref_name":{"exclude":[],"include":["refs/heads/bot-state","refs/heads/bot-witness","refs/heads/bot-content"]}},
           "rules":[{"type":v} for v in ("deletion","non_fast_forward","required_linear_history")]}
        dt=datetime.fromisoformat(UPDATED.replace("Z","+00:00"))
        live.validate_protection(r,dt)
        with self.assertRaises(Exception):live.validate_protection({**r,"bypass_actors":[{}]},dt)
        with self.assertRaises(Exception):live.validate_protection(r,dt+timedelta(seconds=1))
    def test_rate_guard(self):
        def fake(remaining):
            return lambda q,v:{"data":{"rateLimit":{"limit":1000,"remaining":remaining,"cost":1,"resetAt":UPDATED}}}
        live.rate_guard(fake(700))
        with self.assertRaises(Exception):live.rate_guard(fake(399))
    def test_workflow_no_push_or_pr_and_exact_pin(self):
        s=(ROOT/".github/workflows/post-regular.yml").read_text()
        self.assertNotIn("pull_request:",s);self.assertNotIn("push:",s)
        self.assertIn("startsWith(vars.TELEGRAM_REGULAR_RELEASE_024, format('{0}:', github.sha))",s)
        self.assertEqual(s.count("secrets.BOT_TOKEN"),1)
        self.assertIn("cancel-in-progress: false",s)
