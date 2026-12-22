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
    def test_real_wire_full_pilot_matches_documented_schema(self):
        import json
        from telegram_bot import https_adapters as wire
        token = "ghs_12345_fixture-header." + "x-"*900 + ".fixture_signature"
        writes=[]
        def graphql_post(host,path,headers,body,limit):
            self.assertEqual((host,path),("api.github.com","/graphql"))
            self.assertEqual(headers["Authorization"],"Bearer "+token)
            obj=json.loads(body)
            query, values=obj["query"],obj["variables"]
            if query in (w.CAS,trial.CAS):
                branch = "bot-witness" if query == w.CAS else "bot-state"
                self.assertEqual(values["input"]["branch"],
                                 {"repositoryNameWithOwner":"kurbanovsamvel-cell/telegram-quotes",
                                  "branchName":branch})
                writes.append(branch)
            return 200,json.dumps(self.dual(query,values)).encode()
        with patch.object(wire._Wire,"_post",side_effect=graphql_post):
            executor=wire.GitHubGraphQLExecutor(token=token,factory=__import__("http.client",fromlist=["HTTPSConnection"]).HTTPSConnection,live_release=True)
            self.watch=w.GitHubTrialWitness(executor.execute)
            self.store=trial.GitHubShardedTrialStore(execute=executor.execute,witness_store=self.watch,live_release=True)
            result=live.run_trial(self.store,self.client(),ROOT,now=lambda:self.at)
            self.assertEqual(result.status,"confirmed")
            self.assertEqual(self.store.read().state["revision"],4)
        self.assertEqual(writes,["bot-witness","bot-state","bot-witness"]*4)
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

class DiagnosticTests(unittest.TestCase):
    """No socket, real credentials or writes: exercise the exact CLI entrypoint."""
    def setUp(self):
        import io
        from contextlib import redirect_stdout
        from types import SimpleNamespace
        self.out = io.StringIO()
        self.redirect = redirect_stdout(self.out)
        self.redirect.__enter__()
        self.addCleanup(self.redirect.__exit__, None, None, None)
        self.release = "a"*40
        self.secret = "NEVER_LOG_PRIVATE_FIXTURE_TOKEN"
        self.dual = Dual()
        self.env = {
            "GITHUB_ACTIONS":"true", "GITHUB_REPOSITORY":live.REPO,
            "GITHUB_REF":"refs/heads/main", "GITHUB_EVENT_NAME":"workflow_dispatch",
            "GITHUB_RUN_ATTEMPT":"1",
            "GITHUB_WORKFLOW_REF":live.REPO+"/.github/workflows/post-trial.yml@refs/heads/main",
            "GITHUB_SHA":self.release, "TRIAL_RELEASE_SHA":self.release,
            "TRIAL_MODE":"inspect", "GH_TOKEN":self.secret,
        }
        base = "/repos/"+live.REPO
        self.base = base
        self.responses = {
            base+f"/rulesets/{live.RULESET}":{
                "id":live.RULESET,"source":live.REPO,"target":"branch","enforcement":"active",
                "updated_at":live.RULESET_UPDATED.isoformat(),
                "conditions":{"ref_name":{"exclude":[],"include":["refs/heads/bot-state","refs/heads/bot-witness"]}},
                "rules":[{"type":t} for t in ("deletion","non_fast_forward","required_linear_history")]},
            base+"/rules/branches/main":[{"type":t} for t in ("deletion","non_fast_forward","pull_request")],
            base+"/actions/workflows/460348097":{"state":"disabled_manually"},
            base+"/git/ref/heads/main":{"object":{"sha":self.release}},
            base+"/git/ref/heads/bot-state":{"object":{"sha":live.STATE_GENESIS}},
            base+"/git/ref/heads/bot-witness":{"object":{"sha":live.WITNESS_GENESIS}},
        }
        for status in ("in_progress","queued","waiting","pending","requested"):
            self.responses[base+f"/actions/workflows/460348097/runs?status={status}&per_page=1"]={"total_count":0}
        def fetch(path, token=None):
            # Reproduce the actual runner's HTTP_403 on anonymous GET.
            if token != self.secret:
                raise live.RestFailure("HTTP_403")
            value = self.responses[path]
            if isinstance(value, Exception):
                raise value
            return value
        def start(target, **kw):
            p = patch(target, **kw); result = p.start(); self.addCleanup(p.stop); return result
        for target in ("socket.socket","socket.create_connection","http.client.HTTPSConnection"):
            start(target,side_effect=AssertionError("network forbidden"))
        start("os.environ", new=self.env)
        start("telegram_bot.live_text_trial.subprocess.run",return_value=SimpleNamespace(stdout=self.release+"\n"))
        start("telegram_bot.live_text_trial._get",side_effect=fetch)
        self.executor=start("telegram_bot.live_text_trial.GitHubGraphQLExecutor")
        self.executor.return_value.execute.side_effect=self.dual
        self.target=start("telegram_bot.live_text_trial.verify_target",side_effect=AssertionError("Telegram forbidden"))
        self.publish=start("telegram_bot.live_text_trial.run_trial",side_effect=AssertionError("publication forbidden"))

    def assert_hold(self, stage):
        self.assertEqual(live.main(),1)
        message=self.out.getvalue()
        self.assertIn("HOLD: pilot not verified at "+stage,message)
        self.assertNotIn(self.secret,message)
        self.target.assert_not_called()
        self.publish.assert_not_called()
        self.assertEqual(self.dual.state.mutations,0)
        self.assertEqual(self.dual.witness.mutations,0)

    def test_inspect_pass_no_writes_or_telegram(self):
        self.assertEqual(live.main(),0)
        self.assertIn("PASS: protections",self.out.getvalue())
        self.target.assert_not_called()
        self.publish.assert_not_called()
        self.assertEqual(self.dual.state.mutations+self.dual.witness.mutations,0)

    def test_inspect_uses_real_graphql_constructor_with_new_token(self):
        import json
        from telegram_bot import https_adapters as wire
        self.secret = "ghs_12345_fixture-header." + "x-"*900 + ".fixture_signature"
        self.env["GH_TOKEN"] = self.secret
        def graphql_post(host,path,headers,body,limit):
            self.assertEqual((host,path),("api.github.com","/graphql"))
            self.assertEqual(headers["Authorization"],"Bearer "+self.secret)
            obj=json.loads(body)
            self.assertIn(obj["query"],(w.READ,trial.READ))
            return 200,json.dumps(self.dual(obj["query"],obj["variables"])).encode()
        with patch("telegram_bot.live_text_trial.GitHubGraphQLExecutor",new=wire.GitHubGraphQLExecutor), patch.object(wire._Wire,"_post",side_effect=graphql_post) as post:
            self.assertEqual(live.main(),0)
            self.assertEqual(post.call_count,3)
        self.assertIn("PASS: protections",self.out.getvalue())
        self.assertNotIn(self.secret,self.out.getvalue())
        self.target.assert_not_called()
        self.publish.assert_not_called()
        self.assertEqual(self.dual.state.mutations+self.dual.witness.mutations,0)

    def test_missing_github_credential_holds_before_http(self):
        self.env.pop("GH_TOKEN")
        self.assert_hold("GITHUB_CREDENTIAL")
        self.executor.assert_not_called()

    def test_exact_timestamp_mismatch(self):
        self.responses[self.base+f"/rulesets/{live.RULESET}"]["updated_at"]="2026-12-22T09:56:09Z"
        self.assert_hold("STATE_RULESET_TIMESTAMP")
        self.executor.assert_not_called()

    def test_main_protection_missing(self):
        self.responses[self.base+"/rules/branches/main"]=[]
        self.assert_hold("MAIN_PROTECTION")

    def test_legacy_not_quiet(self):
        self.responses[self.base+"/actions/workflows/460348097/runs?status=pending&per_page=1"]={"total_count":1}
        self.assert_hold("LEGACY_RUNS_PENDING")

    def test_rest_error_status_and_no_response_body(self):
        self.responses[self.base+f"/rulesets/{live.RULESET}"]=live.RestFailure("HTTP_403")
        self.assert_hold("STATE_RULESET_GET / HTTP_403")

    def test_witness_graphql_error_without_payload(self):
        self.executor.return_value.execute.side_effect=lambda *a:{"errors":[{"message":self.secret}]}
        self.assert_hold("GRAPHQL_WITNESS_ERROR_RESPONSE")

    def test_state_graphql_invalid_shape(self):
        def execute(query, variables):
            return {"data":{}} if query==trial.READ else self.dual(query,variables)
        self.executor.return_value.execute.side_effect=execute
        self.assert_hold("GRAPHQL_STATE_VALIDATION")

    def test_transport_exception_is_not_printed(self):
        self.executor.return_value.execute.side_effect=RuntimeError(self.secret)
        self.assert_hold("GRAPHQL_WITNESS_REQUEST")

    def test_invalid_release_is_not_printed(self):
        self.env["TRIAL_RELEASE_SHA"]=self.secret
        self.assert_hold("RELEASE_SHA")

    def test_publish_requires_confirmation(self):
        self.env["TRIAL_MODE"]="publish"
        self.assert_hold("OWNER_CONFIRMATION")

    def test_unrecognized_diagnostic_code_is_not_printed(self):
        self.responses[self.base+f"/rulesets/{live.RULESET}"]=live.RestFailure(self.secret)
        self.assert_hold("STATE_RULESET_GET / REST_UNKNOWN")

class RestDiagnosticTests(unittest.TestCase):
    def test_rest_read_failure_codes_are_bounded(self):
        from unittest.mock import Mock
        path="/repos/"+live.REPO+f"/rulesets/{live.RULESET}"
        for status, encoding, body, expected in (
            (403,None,b"NEVER_LOG_PRIVATE_FIXTURE_TOKEN","HTTP_403"),
            (200,"gzip",b"fixture","REST_ENCODING"),
            (200,None,b"","REST_SIZE"),
            (200,None,b"not JSON","REST_JSON"),
            (200,None,b'{"id":42}',None),
        ):
            with self.subTest(expected=expected), patch("socket.socket",side_effect=AssertionError("network forbidden")), patch("http.client.HTTPSConnection") as factory:
                conn=factory.return_value
                response=Mock(status=status)
                response.getheader.return_value=encoding
                response.read.return_value=body
                conn.getresponse.return_value=response
                if expected is None:
                    self.assertEqual(live._get(path),{"id":42})
                else:
                    with self.assertRaises(live.RestFailure) as error:
                        live._get(path)
                    self.assertEqual(error.exception.code,expected)
                    if status!=200:
                        response.read.assert_not_called()
                conn.close.assert_called_once()

    def test_transport_failure_is_redacted(self):
        path="/repos/"+live.REPO+f"/rulesets/{live.RULESET}"
        with patch("socket.socket",side_effect=AssertionError("network forbidden")), patch("http.client.HTTPSConnection",side_effect=RuntimeError("NEVER_LOG_PRIVATE_FIXTURE_TOKEN")):
            with self.assertRaises(live.RestFailure) as error:
                live._get(path)
            self.assertEqual(error.exception.code,"REST_TRANSPORT")

    def test_rule_get_uses_authorization_header(self):
        path="/repos/"+live.REPO+f"/rulesets/{live.RULESET}"
        fixture="fixture_only_token_1234567890"
        with patch("socket.socket",side_effect=AssertionError("network forbidden")), patch("http.client.HTTPSConnection") as factory:
            from unittest.mock import Mock
            conn=factory.return_value
            response=Mock(status=403)
            conn.getresponse.return_value=response
            with self.assertRaises(live.RestFailure) as error:
                live._get(path, fixture)
            self.assertEqual(error.exception.code,"HTTP_403")
            conn.request.assert_called_once()
            self.assertEqual(conn.request.call_args.kwargs["headers"]["Authorization"],"Bearer "+fixture)
            factory.assert_called_once()
