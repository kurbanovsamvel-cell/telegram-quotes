"""Offline GraphQL fake + real independent disk witness + actual publisher."""
import base64
import copy
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from telegram_bot import content, remote_sharded_trial as trial, remote_state as remote
from telegram_bot import scheduler, schedule_rules as rules, sharded_git_journal as journal, state
from telegram_bot.https_adapters import _allowed_graphql
from telegram_bot.service import PublisherService, PublishError
from telegram_bot.state_store import StateStoreError
from telegram_bot.telegram_client import TelegramClient, HttpResponse
from telegram_bot.trial_witness import LocalTrialWitness

BASE = datetime(2026, 12, 22, 21, tzinfo=timezone.utc)
def uid(): return str(uuid4())
def ts(at): return at.isoformat().replace('+00:00', 'Z')
def oid(kind, raw): return remote._object_oid(kind, raw)

def tree(files):
    parts = {}
    for path, data in files.items():
        name, sep, rest = path.partition('/')
        if sep:
            parts.setdefault(name, {})[rest] = data
        else:
            parts[name] = data
    entries, records = [], []
    for name, value in parts.items():
        if isinstance(value, dict):
            t = tree(value)
            kind, mode, digest, body = 'tree', 0o40000, t['oid'], {'__typename':'Tree', **t}
        else:
            kind, mode, digest = 'blob', 0o100644, oid(b'blob', value)
            body = {'__typename':'Blob','oid':digest,'byteSize':len(value),'isBinary':False,
                    'isTruncated':False,'text':value.decode()}
        entries.append({'name':name,'mode':mode,'type':kind,'oid':digest,'object':body})
        records.append((name+('/' if kind=='tree' else ''), f'{mode:o} {name}'.encode()+b'\0'+bytes.fromhex(digest)))
    digest = oid(b'tree', b''.join(raw for _,raw in sorted(records)))
    return {'oid':digest,'entries':entries}

class FakeGitHub:
    def __init__(self, files):
        self.files, self.head, self.parent = files, 'a'*40, None
        self.calls, self.mutations = [], 0
        self.lose_response = self.bad_readback = self.reject = False
    def __call__(self, query, variables):
        self.calls.append(query)
        assert _allowed_graphql(query, variables)
        repo = {'nameWithOwner':remote.REPOSITORY}
        if query == trial.READ:
            t = tree(self.files)
            if self.bad_readback and self.mutations:
                t['oid'] = 'f'*40
            return {'data':{'repository':{**repo,'ref':{'name':'bot-state','prefix':'refs/heads/',
                'target':{'__typename':'Commit','oid':self.head,'repository':repo,'tree':t,
                          'parents':{'totalCount':int(self.parent is not None),
                                     'nodes':[] if self.parent is None else [{'oid':self.parent}]}}}}}}
        x = variables['input']
        # Check the documented schema independently from the production whitelist.
        expected = "bot-state" if query == trial.CAS else "bot-witness"
        assert x["branch"] == {"repositoryNameWithOwner":"kurbanovsamvel-cell/telegram-quotes",
                               "branchName":expected}, "invalid CommittableBranch input"
        self.mutations += 1
        if self.reject or x['expectedHeadOid'] != self.head:
            return {'errors':[{'message':'fixture conflict'}]}
        self.parent = self.head
        self.files.update({a['path']:base64.b64decode(a['contents']) for a in x['fileChanges']['additions']})
        self.head = hashlib.sha1((self.parent+tree(self.files)['oid']).encode()).hexdigest()
        if self.lose_response:
            raise TimeoutError('fake')
        return {'data':{'createCommitOnBranch':{'commit':{'oid':self.head,'repository':repo,
                                  'parents':{'totalCount':1,'nodes':[{'oid':self.parent}]}}}}}

class Trial(unittest.TestCase):
    def setUp(self):
        for target in ('socket.socket','socket.create_connection','http.client.HTTPSConnection'):
            guard=patch(target, side_effect=AssertionError('network forbidden'))
            guard.start(); self.addCleanup(guard.stop)
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)
        files,w=journal.initialize(store_id=uid(),initial_cycle_id=uid())
        self.fake=FakeGitHub(files)
        self.witness=LocalTrialWitness.initialize(self.path,anchor=trial.Anchor(self.fake.head,w),confirm=True)
        self.store=self.restart()
        self.catalog=content.load_catalog(ROOT/'content/trial/posts.json',ROOT)
        self.run=uid()
    def restart(self):
        return trial.GitHubShardedTrialStore(execute=self.fake,witness_store=LocalTrialWitness(self.path),
                                             offline_simulation=True)
    def upgrade(self):
        a=self.store.read()
        return self.store.compare_and_swap(a.sha,state.upgrade_schedule(a.state,owner_approved=True,at=ts(BASE),run_id=self.run))
    def plan(self):
        a=self.upgrade()
        profile=rules.profile_defaults()
        profile.update(allowed_hours=[0],min_per_hour=1,max_per_hour=1,daily_limit=1,
                       cta_percent=0,max_branded_cards_per_day=0,max_branded_videos_per_day=0)
        candidate=scheduler.build_day_plan(a.state,self.catalog,[],ROOT,content_commit=trial.PILOT_COMMIT,
                                           profile=profile,seed=7,at=BASE,run_id=self.run)
        return self.store.compare_and_swap(a.sha,candidate)
    def publisher(self, scenario='confirmed'):
        a=self.plan()
        assignment=a.state['plan_slots'][0]['assignment']
        at=rules.parse_at(assignment['planned_at'])
        calls=[]
        outer=self
        class Transport:
            def send(self, req):
                calls.append(req)
                current=outer.restart().read()
                assert current.state['plan_slots'][0]['status']=='reserved'
                if scenario=='timeout': raise TimeoutError('fixture')
                if scenario=='outcome_lost': outer.fake.lose_response=True
                return HttpResponse(200,json.dumps({'ok':True,'result':{'message_id':123,'chat':{'id':-123456}}}).encode())
        client=TelegramClient(token='1:'+'fixture_token_only_'*3,target=-123456,transport=Transport())
        opts=dict(slot_id=assignment['slot_id'],attempt_id=uid(),post_id=trial.PILOT_POST,
                  content_commit=trial.PILOT_COMMIT,run_id=self.run,cta_planned=False,
                  schedule_assignment=assignment)
        return PublisherService(store=self.store,client=client,clock=lambda:at),opts,calls
    def test_confirmed_restart_no_duplicate(self):
        pub,opts,calls=self.publisher()
        outcome=pub.send_once(self.catalog,ROOT,**opts)
        self.assertEqual(outcome.status,'confirmed')
        self.assertEqual(len(calls),1)
        self.assertEqual(self.restart().read().state['plan_slots'][0]['status'],'confirmed')
        with self.assertRaises(PublishError): pub.send_once(self.catalog,ROOT,**opts)
        self.assertEqual(len(calls),1)
    def test_timeout_unknown_never_retry(self):
        pub,opts,calls=self.publisher('timeout')
        self.assertEqual(pub.send_once(self.catalog,ROOT,**opts).status,'unknown')
        with self.assertRaises(PublishError): pub.send_once(self.catalog,ROOT,**opts)
        self.assertEqual(len(calls),1)
    def test_lost_reservation_response_blocks_transport_and_restart(self):
        pub,opts,calls=self.publisher()
        self.fake.lose_response=True
        with self.assertRaises(PublishError): pub.send_once(self.catalog,ROOT,**opts)
        self.assertEqual(calls,[])
        before=self.fake.mutations
        with self.assertRaises(StateStoreError): self.restart().read()
        self.assertEqual(self.fake.mutations,before)
        self.assertTrue((self.path/'pending.json').exists())
    def test_successful_send_but_outcome_cas_response_lost(self):
        pub,opts,calls=self.publisher('outcome_lost')
        with self.assertRaises(PublishError): pub.send_once(self.catalog,ROOT,**opts)
        self.assertEqual(len(calls),1)
        with self.assertRaises(StateStoreError): self.restart().read()
        with self.assertRaises(PublishError): pub.send_once(self.catalog,ROOT,**opts)
        self.assertEqual(len(calls),1)

    def test_witness_missing_never_reinitialized(self):
        (self.path/'anchor.json').unlink()
        with self.assertRaises(StateStoreError): self.restart().read()
        self.assertEqual(self.fake.mutations,0)

    def test_competing_witness_begin_is_exclusive(self):
        a=self.witness.read()
        target=journal.Witness(a.witness.store_id,1,'b'*64)
        self.witness.begin(a,target)
        with self.assertRaises((StateStoreError, OSError)):
            LocalTrialWitness(self.path).begin(a,target)
        with self.assertRaises(StateStoreError): self.witness.read()

    def test_readback_tamper_hold(self):
        self.fake.bad_readback=True
        with self.assertRaises(StateStoreError): self.upgrade()
        self.assertTrue((self.path/'pending.json').exists())
        with self.assertRaises(StateStoreError): self.restart().read()
    def test_conflict_hold(self):
        self.fake.reject=True
        with self.assertRaises(StateStoreError): self.upgrade()
        self.assertEqual(self.fake.mutations,1)
        with self.assertRaises(StateStoreError): self.restart().read()
    def test_rollback_even_same_content_new_commit(self):
        previous=(self.fake.head,copy.deepcopy(self.fake.files))
        self.upgrade()
        self.fake.head,self.fake.files=previous
        with self.assertRaises(StateStoreError): self.restart().read()
    def test_legacy_plan_refused_before_mutation(self):
        a=self.store.read()
        c=state.plan_slot(a.state,slot_id=uid(),planned_at=ts(BASE),at=ts(BASE),run_id=self.run)
        with self.assertRaises(StateStoreError): self.store.compare_and_swap(a.sha,c)
        self.assertEqual(self.fake.mutations,0)
        self.assertFalse((self.path/'pending.json').exists())
    def test_no_other_ref_or_path(self):
        self.assertFalse(_allowed_graphql(trial.READ,{**trial.VARS,'ref':'refs/heads/main'}))
        a=self.store.read()
        p=journal.plan_append(self.fake.files,witness=self.witness.read().witness,
                              candidate=state.upgrade_schedule(a.state,owner_approved=True,at=ts(BASE),run_id=self.run))
        variables={'input':{'branch':{'repositoryNameWithOwner':remote.REPOSITORY,'branchName':'bot-state'},
                    'expectedHeadOid':a.sha,'message':{'headline':trial.HEADLINE},
                    'fileChanges':{'additions':[{'path':k,'contents':base64.b64encode(v).decode()} for k,v in p.additions.items()]}}}
        self.assertTrue(_allowed_graphql(trial.CAS,variables))
        incorrect=copy.deepcopy(variables)
        incorrect["input"]["branch"]={"repositoryNameWithOwner":remote.REPOSITORY,"refName":"refs/heads/bot-state"}
        self.assertFalse(_allowed_graphql(trial.CAS,incorrect))
        variables['input']['fileChanges']['additions'][0]['path']='quotes.csv'
        self.assertFalse(_allowed_graphql(trial.CAS,variables))
