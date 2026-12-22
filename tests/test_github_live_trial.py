"""Full one-shot orchestration, simulated APIs only; no external I/O."""
import copy
from datetime import datetime, timezone
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'src'))
from telegram_bot import github_trial_witness as w, live_text_trial as live, remote_sharded_trial as trial
from telegram_bot import remote_state as remote, sharded_git_journal as journal
from telegram_bot.telegram_client import TelegramClient, HttpResponse
from telegram_bot.state_store import StateStoreError
from test_remote_sharded_trial import FakeGitHub, tree

class Dual:
    def __init__(self):
        files, initial = journal.initialize(store_id=str(uuid4()), initial_cycle_id=str(uuid4()))
        self.state = FakeGitHub(files)
        self.state.head = live.STATE_GENESIS
        ready = {"phase":"ready","anchor":w._anchor_dict(trial.Anchor(self.state.head,initial))}
        self.witness = FakeGitHub({w.HEAD:journal._encode(ready)})
        self.witness.head = live.WITNESS_GENESIS
    def __call__(self, query, variables):
        if query == w.READ:
            p = self.witness.parent
            repo = {'nameWithOwner':remote.REPOSITORY}
            target = {'__typename':'Commit','oid':self.witness.head,'repository':repo,
                      'tree':tree(self.witness.files),'parents':{'totalCount':int(p is not None),
                                'nodes':[] if p is None else [{'oid':p}]}}
            return {'data':{'repository':{**repo,'ref':{'name':'bot-witness','prefix':'refs/heads/','target':target}}}}
        if query == w.CAS:
            return self.witness(query, variables)
        return self.state(query, variables)

class Tests(unittest.TestCase):
    def setUp(self):
        for target in ('socket.socket','socket.create_connection','http.client.HTTPSConnection'):
            p = patch(target,side_effect=AssertionError("network forbidden"));p.start();self.addCleanup(p.stop)
        self.dual=Dual()
        self.watch=w.GitHubTrialWitness(self.dual)
        self.store=trial.GitHubShardedTrialStore(execute=self.dual,witness_store=self.watch,offline_simulation=True)
        self.at=datetime(2026,12,22,12,0,tzinfo=timezone.utc)
        self.calls=[]
    def client(self, timeout=False):
        outer=self
        class Transport:
            def send(self, req):
                outer.calls.append(req)
                assert outer.store.read().state['plan_slots'][0]['status']=='reserved'
                if timeout:
                    raise TimeoutError("fixture")
                return HttpResponse(200,b'{"ok":true,"result":{"message_id":456,"chat":{"id":-123456}}}')
        return TelegramClient(token="1:"+"fixture_token_only_"*3,target=-123456,transport=Transport())
    def test_exact_one_text(self):
        result=live.run_trial(self.store,self.client(),ROOT,now=lambda:self.at)
        self.assertEqual(result.status,'confirmed')
        self.assertEqual(len(self.calls),1)
        self.assertEqual(self.store.read().state['revision'],4)
        self.assertEqual(self.dual.witness.mutations,8)
        with self.assertRaises(live.TrialError):
            live.run_trial(self.store,self.client(),ROOT,now=lambda:self.at)
        self.assertEqual(len(self.calls),1)
    def test_unknown_no_retry(self):
        self.assertEqual(live.run_trial(self.store,self.client(True),ROOT,now=lambda:self.at).status,'unknown')
        with self.assertRaises(live.TrialError):
            live.run_trial(self.store,self.client(),ROOT,now=lambda:self.at)
        self.assertEqual(len(self.calls),1)
    def test_witness_pending_holds_if_state_mutation_lost(self):
        self.dual.state.lose_response=True
        with self.assertRaises(StateStoreError):
            live.run_trial(self.store,self.client(),ROOT,now=lambda:self.at)
        self.assertEqual(self.calls,[])
        with self.assertRaises(StateStoreError): self.watch.read()
    def test_witness_conflict_never_mutates_state(self):
        self.dual.witness.reject=True
        with self.assertRaises(StateStoreError):
            live.run_trial(self.store,self.client(),ROOT,now=lambda:self.at)
        self.assertEqual(self.dual.state.mutations,0)
        self.assertEqual(self.calls,[])
    def test_rollback_of_state_does_not_match_witness(self):
        old=copy.deepcopy(self.dual.state.files)
        live.run_trial(self.store,self.client(),ROOT,now=lambda:self.at)
        self.dual.state.files=old
        self.dual.state.head=live.STATE_GENESIS
        with self.assertRaises(StateStoreError): self.store.read()
    def test_guard(self):
        sha='a'*40
        env={'GITHUB_ACTIONS':'true','GITHUB_REPOSITORY':live.REPO,'GITHUB_REF':'refs/heads/main',
             'GITHUB_EVENT_NAME':'workflow_dispatch','GITHUB_RUN_ATTEMPT':'1',
             'GITHUB_WORKFLOW_REF':live.REPO+'/.github/workflows/post-trial.yml@refs/heads/main',
             'GITHUB_SHA':sha,'TRIAL_RELEASE_SHA':sha,'TRIAL_MODE':'inspect'}
        self.assertEqual(live.guard(env,sha),'inspect')
        for change in ({'GITHUB_RUN_ATTEMPT':'2'},{'GITHUB_REF':'refs/heads/dev'},
                       {'TRIAL_RELEASE_SHA':'b'*40},{'TRIAL_MODE':'publish'}):
            with self.assertRaises(live.TrialError):live.guard(env|change,sha)
        self.assertEqual(live.guard(env|{'TRIAL_MODE':'publish','TRIAL_CONFIRM':live.CONFIRM,
                                        'TRIAL_LEGACY_VERIFIED':'true'},sha),'publish')
    def test_protection(self):
        rule={'id':live.RULESET,'source':live.REPO,'target':'branch','enforcement':'active',
              'updated_at':live.RULESET_UPDATED.isoformat(),'conditions':{'ref_name':{'exclude':[],
                   'include':['refs/heads/bot-state','refs/heads/bot-witness']}},
              'rules':[{'type':t} for t in ('deletion','non_fast_forward','required_linear_history')]}
        live.validate_protection(rule)
        for change in ({'bypass_actors':[{}]},{'enforcement':'disabled'},{'updated_at':'2026-01-01T00:00:00Z'}):
            with self.assertRaises(live.TrialError):live.validate_protection(rule|change)
    def test_preflight_actual_guards(self):
        release='a'*40
        base='/repos/'+live.REPO
        record={'id':live.RULESET,'source':live.REPO,'target':'branch','enforcement':'active',
                'updated_at':live.RULESET_UPDATED.isoformat(),'conditions':{'ref_name':{'exclude':[],
                'include':['refs/heads/bot-state','refs/heads/bot-witness']}},
                'rules':[{'type':t} for t in ('deletion','non_fast_forward','required_linear_history')]}
        responses={base+f'/rulesets/{live.RULESET}':record,
                   base+'/rules/branches/main':[{'type':t} for t in ('pull_request','non_fast_forward','deletion')],
                   base+'/actions/workflows/460348097':{'state':'disabled_manually'},
                   base+'/git/ref/heads/main':{'object':{'sha':release}},
                   base+'/git/ref/heads/bot-state':{'object':{'sha':live.STATE_GENESIS}},
                   base+'/git/ref/heads/bot-witness':{'object':{'sha':live.WITNESS_GENESIS}}}
        for status in ('in_progress','queued','waiting','pending','requested'):
            responses[base+f'/actions/workflows/460348097/runs?status={status}&per_page=1']={'total_count':0}
        live.preflight(release,get=lambda path:responses[path])
        responses[base+'/actions/workflows/460348097/runs?status=queued&per_page=1']={'total_count':1}
        with self.assertRaises(live.TrialError):live.preflight(release,get=lambda path:responses[path])
        responses[base+'/actions/workflows/460348097/runs?status=queued&per_page=1']={'total_count':0}
        responses[base+'/rules/branches/main']=[]
        with self.assertRaises(live.TrialError):live.preflight(release,get=lambda path:responses[path])
