"""TASK-023 fixed-scope GitHub CAS and daily approved content reader.
Injected GraphQL executor only, no credential acquisition, network factory,
branch creation or live activation. Ready witness pins exact state commit and
full checkpoint digest. Only durable exact confirmation proofs allow recovery.
"""
from __future__ import annotations

import base64
import re
from dataclasses import dataclass
from . import remote_state as remote, regular_checkpoint as cp, regular_text as rt, regular_media as media
from . import sharded_git_journal as journal
from .state_store import Snapshot, StateStoreError, StateConflict

STATE="bot-state"
WITNESS="bot-witness"
CONTENT="bot-content"
ANCHOR="regular/anchor.json"
APPROVAL="approval.json"
CSV="quotes.csv"
MAX_CHANGES=102
HEADLINE="Append regular publication checkpoint"
PREFIX={"owner":remote.OWNER,"name":remote.REPO}
HEAD_QUERY="""query RegularHead($owner:String!,$name:String!,$ref:String!) {
 repository(owner:$owner,name:$name) { nameWithOwner ref(qualifiedName:$ref) {
 name prefix target { __typename ... on Commit { oid repository { nameWithOwner } } } } } }"""
BLOB_QUERY="""query RegularBlob($owner:String!,$name:String!,$expression:String!) {
 repository(owner:$owner,name:$name) { nameWithOwner object(expression:$expression) {
 __typename ... on Blob { oid byteSize isBinary isTruncated text } } } }"""
COMMIT_QUERY="""query RegularCommit($owner:String!,$name:String!,$expression:String!) {
 repository(owner:$owner,name:$name) { nameWithOwner object(expression:$expression) {
 __typename ... on Commit { oid repository { nameWithOwner } changedFilesIfAvailable
 parents(first:2) { totalCount nodes { oid } } } } } }"""
RATE_QUERY="query RegularRate { rateLimit { limit remaining resetAt cost } }"
CAS=remote.CAS_MUTATION.replace("AppendPublicationState","AppendRegularCheckpoint")
obj,sha,repo=remote._object,remote._sha,remote._repository
require=cp.require

def _path(path):
    return type(path) is str and (path in {cp.CHECKPOINT,ANCHOR,CSV,APPROVAL,media.VARIANTS,media.SELECTION} or
        re.fullmatch(r"regular/(?:index/[0-9a-f]{2}|archive/\d{4}-\d{2}-\d{2})\.json",path) is not None)

def _write_path(branch,path):
    return path==ANCHOR if branch==WITNESS else branch==STATE and _path(path) and path not in {ANCHOR,CSV,APPROVAL,media.VARIANTS,media.SELECTION}

def _validate_anchor(raw):
    a=journal._decode(raw,4096)
    require(type(a) is dict and a.get("phase") in {"ready","pending"})
    expected={"phase","commit","digest","revision"}
    if a["phase"]=="ready":
        require(set(a)==expected)
    else:
        expected|={"next_digest","next_revision"}
        require(set(a) in (expected,expected|{"confirm_event"}))
    sha(a["commit"]);cp.state._sha(a["digest"],cp.state.HEX64)
    require(type(a["revision"]) is int and 4<=a["revision"]<=cp.MAX_GLOBAL_REVISION)
    if a["phase"]=="pending":
        cp.state._sha(a["next_digest"],cp.state.HEX64)
        require(type(a["next_revision"]) is int and a["next_revision"]==a["revision"]+1)
        if "confirm_event" in a:
            e=a["confirm_event"]
            require(type(e) is dict and set(e)=={"revision","action","at","run_id","cycle_id",
                    "slot_id","attempt_id","message_id","confirmed_at"} and e["action"]=="confirm")
            require(type(e["revision"]) is int and 1<=e["revision"]<=cp.MAX_LOCAL_EVENTS
                    and type(e["message_id"]) is int and 0<e["message_id"]<=2**63-1)
            for key in ("run_id","cycle_id","slot_id","attempt_id"): cp.state._uuid(e[key])
            require(cp.state._at(e["confirmed_at"])<=cp.state._at(e["at"]))
    return a

def allowed(query,variables):
    try:
        # Legacy reads are used only during exact-head commissioning; legacy
        # mutations remain forbidden in this executor.
        from . import github_trial_witness as old_witness, remote_sharded_trial as old_trial
        if query==old_witness.READ: return old_witness.allowed(query,variables)
        if query==old_trial.READ: return old_trial.allowed(query,variables)
        if query==RATE_QUERY: return variables=={}
        if query==HEAD_QUERY:
            return set(variables)==set(PREFIX)|{"ref"} and all(variables[k]==v for k,v in PREFIX.items()) and variables["ref"] in {"refs/heads/"+x for x in (STATE,WITNESS,CONTENT)}
        if query==COMMIT_QUERY:
            if set(variables)!=set(PREFIX)|{"expression"} or any(variables[k]!=v for k,v in PREFIX.items()): return False
            sha(variables["expression"]);return True
        if query==BLOB_QUERY:
            if set(variables)!=set(PREFIX)|{"expression"} or any(variables[k]!=v for k,v in PREFIX.items()): return False
            oid,path=variables["expression"].split(":",1);sha(oid)
            return _path(path)
        require(query==CAS)
        v=obj(obj(variables,"input")["input"],"branch","expectedHeadOid","message","fileChanges")
        branch=obj(v["branch"],"repositoryNameWithOwner","branchName")
        require(branch["repositoryNameWithOwner"]==remote.REPOSITORY and branch["branchName"] in {STATE,WITNESS})
        sha(v["expectedHeadOid"]);require(v["message"]=={"headline":HEADLINE})
        items=obj(v["fileChanges"],"additions")["additions"]
        require(type(items) is list and 1<=len(items)<=MAX_CHANGES)
        paths=set();total=0
        for item in items:
            p,b=item.get("path"),item.get("contents")
            obj(item,"path","contents")
            require(_write_path(branch["branchName"],p) and p not in paths and type(b) is str and len(b)<=4*((cp.MAX_CHECKPOINT+2)//3))
            raw=base64.b64decode(b,validate=True)
            require(base64.b64encode(raw).decode()==b and 0<len(raw)<=cp.MAX_CHECKPOINT)
            paths.add(p);total+=len(raw)
            if p==ANCHOR: _validate_anchor(raw)
            elif p==cp.CHECKPOINT or p.startswith("regular/archive/"): cp.decode(raw)
            else:
                ids=journal._decode(raw,cp.MAX_INDEX)
                require(type(ids) is list and ids==sorted(set(ids)) and all(cp.index_path(cp.bucket(i))==p for i in ids))
        require(total<=1_300_000)
        return paths=={ANCHOR} if branch["branchName"]==WITNESS else cp.CHECKPOINT in paths
    except Exception: return False

class GitHubFiles:
    def __init__(self,execute,media_reader=None):
        require(callable(execute));self._execute=execute;self.media_reader=media_reader

    def _call(self,q,v,field):
        require(allowed(q,v))
        try:
            r=self._execute(q,v)
            require(type(r) is dict and set(r) in ({"data"},{"data","extensions"}))
            return obj(r["data"],field)[field]
        except Exception: raise StateStoreError("regular GitHub exchange uncertain; HOLD") from None

    def _repository(self,q,v,field):
        a=obj(self._call(q,v,"repository"),"nameWithOwner",field)
        repo({"nameWithOwner":a["nameWithOwner"]});return a[field]

    def head(self,branch):
        r=obj(self._repository(HEAD_QUERY,{**PREFIX,"ref":"refs/heads/"+branch},"ref"),"name","prefix","target")
        require(r["name"]==branch and r["prefix"]=="refs/heads/")
        c=obj(r["target"],"__typename","oid","repository")
        require(c["__typename"]=="Commit");repo(c["repository"]);return sha(c["oid"])

    def blob(self,commit,path):
        data=self._repository(BLOB_QUERY,{**PREFIX,"expression":sha(commit)+":"+path},"object")
        if data is None: return None
        b=obj(data,"__typename","oid","byteSize","isBinary","isTruncated","text")
        require(b["__typename"]=="Blob" and b["isBinary"] is False and b["isTruncated"] is False and
                type(b["text"]) is str and type(b["byteSize"]) is int and 0<b["byteSize"]<=cp.MAX_CHECKPOINT)
        raw=b["text"].encode("utf-8")
        require(len(raw)==b["byteSize"] and remote._object_oid(b"blob",raw)==sha(b["oid"]))
        return raw

    def verify_single_change(self,commit,before):
        c=obj(self._repository(COMMIT_QUERY,{**PREFIX,"expression":sha(commit)},"object"),
              "__typename","oid","repository","changedFilesIfAvailable","parents")
        require(c["__typename"]=="Commit" and c["oid"]==commit)
        repo(c["repository"])
        parents=remote._parents(c["parents"])
        require(len(parents)==1 and obj(parents[0],"oid")["oid"]==before)
        require(type(c["changedFilesIfAvailable"]) is int and c["changedFilesIfAvailable"]==1)

    def cas(self,branch,before,additions):
        v={"input":{"branch":{"repositoryNameWithOwner":remote.REPOSITORY,"branchName":branch},
                    "expectedHeadOid":before,"message":{"headline":HEADLINE},
                    "fileChanges":{"additions":[{"path":p,"contents":base64.b64encode(b).decode()} for p,b in sorted(additions.items())]}}}
        c=obj(obj(self._call(CAS,v,"createCommitOnBranch"),"commit")["commit"],"oid","repository","parents")
        repo(c["repository"]);oid=sha(c["oid"])
        parents=remote._parents(c["parents"])
        require(oid!=before and len(parents)==1 and obj(parents[0],"oid")["oid"]==before)
        require(self.head(branch)==oid)
        for p,b in additions.items(): require(self.blob(oid,p)==b)
        require(self.head(branch)==oid)
        return oid

def validate_approval(a):
    require(type(a) is dict and type(a.get("format")) is int and a.get("approved") is True)
    common={"format","day","csv_sha256","approved","text_only"}
    if a["format"]==1:
        require(set(a)==common and a["text_only"] is True)
    else:
        require(a["format"] in (2,3,4,5,6,7) and set(a)==common|{"variants_sha256"}|({"selection_sha256"} if a["format"]==7 else set()) and a["text_only"] is False)
        cp.state._sha(a["variants_sha256"],cp.state.HEX64)
    cp._date(a["day"]);cp.state._sha(a["csv_sha256"],cp.state.HEX64)
    require(a["format"]!=4 or a["day"]>=cp.rules.HEAVY_START_DAY)
    require(a["format"]!=5 or a["day"]>=cp.rules.MEDIUM_START_DAY)
    require(a["format"]!=6 or a["day"]>=cp.rules.QUIET_START_DAY)
    if a["format"]==7:
        require(a["day"]>=cp.rules.THEMED_START_DAY)
        cp.state._sha(a["selection_sha256"],cp.state.HEX64)

def _bundle_at(files,oid,day,root):
    raw=files.blob(oid,CSV)
    approval=journal._decode(files.blob(oid,APPROVAL),4096)
    validate_approval(approval)
    require(approval["day"]==day)
    if approval["format"]==1:
        bundle=rt.ApprovedTextBundle(day,oid,approval["csv_sha256"],raw)
    else:
        kind={2:media.ApprovedMediaBundle,3:media.ApprovedCardBundle,4:media.ApprovedCardHeavyBundle,5:media.ApprovedCardMediumBundle,6:media.ApprovedCardQuietBundle,7:media.ApprovedCardThemedBundle}[approval["format"]]
        bundle=kind(day,oid,approval["csv_sha256"],raw,
            approval["variants_sha256"],files.blob(oid,media.VARIANTS),
            *([approval["selection_sha256"],files.blob(oid,media.SELECTION)] if approval["format"]==7 else []))
        bundle.variants(root)
    bundle.catalog(root)
    return bundle

def approved_bundle(files,day,root):
    """Owner-approved protected bot-content head is the trust boundary.
    No approval inference from generated text, no fallback to previous day.
    """
    oid=files.head(CONTENT)
    bundle=_bundle_at(files,oid,day,root)
    require(files.head(CONTENT)==oid)
    return bundle

@dataclass(frozen=True)
class Verified:
    witness_head:str
    state_head:str
    anchor:dict
    record:dict

class RegularStore:
    """No genesis; recover only witnessed exact confirmations."""
    def __init__(self,files):
        self.files=files
    def _read(self):
        wh=self.files.head(WITNESS)
        a=_validate_anchor(self.files.blob(wh,ANCHOR))
        require(a["phase"]=="ready")
        sh=self.files.head(STATE);require(sh==a["commit"])
        raw=self.files.blob(sh,cp.CHECKPOINT)
        require(type(raw) is bytes and cp.chain(raw)==a["digest"])
        record=cp.decode(raw);require(record["revision"]==a["revision"])
        require(self.files.head(WITNESS)==wh and self.files.head(STATE)==sh)
        return Verified(wh,sh,a,record)
    def read(self):
        v=self._read()
        return Snapshot(v.state_head,cp.projection(v.record))
    def _save(self,v,change):
        require(change.before_digest==v.anchor["digest"] and change.record["revision"]==v.anchor["revision"]+1)
        pending={**v.anchor,"phase":"pending","next_digest":cp.chain(change.additions[cp.CHECKPOINT]),"next_revision":change.record["revision"]}
        # Only a validated confirmation append has a replayable proof.
        events=change.record["events"]
        if events and events[-1]["action"]=="confirm" and set(change.additions)=={cp.CHECKPOINT}:
            pending["confirm_event"]=events[-1]
        encoded=journal._encode(pending)
        _validate_anchor(encoded)
        wh=self.files.cas(WITNESS,v.witness_head,{ANCHOR:encoded})
        sh=self.files.cas(STATE,v.state_head,change.additions)
        ready={"phase":"ready","commit":sh,"digest":pending["next_digest"],"revision":pending["next_revision"]}
        self.files.cas(WITNESS,wh,{ANCHOR:journal._encode(ready)})
        got=self._read()
        require(got.anchor==ready and cp.encode(got.record)==cp.encode(change.record))
        return Snapshot(got.state_head,cp.projection(got.record))
    def recover_confirmation(self):
        """One bounded repair; no Telegram access. Call only after live guards.
        A durable witness event authenticates the exact append under the same
        protected-writer trust model as normal confirmation. Never infer a send.
        """
        wh=self.files.head(WITNESS)
        a=_validate_anchor(self.files.blob(wh,ANCHOR))
        if a["phase"]=="ready":
            return False
        require("confirm_event" in a)
        before=self.files.blob(a["commit"],cp.CHECKPOINT)
        require(type(before) is bytes and cp.chain(before)==a["digest"])
        old=cp.decode(before);require(old["revision"]==a["revision"])
        candidate=cp.projection(old)
        cp.state._apply(candidate,a["confirm_event"])
        change=cp.append(old,candidate)
        expected=change.additions[cp.CHECKPOINT]
        require(set(change.additions)=={cp.CHECKPOINT} and change.record["revision"]==a["next_revision"]
                and cp.chain(expected)==a["next_digest"])
        sh=self.files.head(STATE)
        require(self.files.head(WITNESS)==wh and self.files.head(STATE)==sh)
        if sh==a["commit"]:
            sh=self.files.cas(STATE,sh,change.additions)
        else:
            require(self.files.blob(sh,cp.CHECKPOINT)==expected)
            self.files.verify_single_change(sh,a["commit"])
        require(self.files.head(WITNESS)==wh and self.files.head(STATE)==sh
                and self.files.blob(sh,cp.CHECKPOINT)==expected)
        ready={"phase":"ready","commit":sh,"digest":a["next_digest"],"revision":a["next_revision"]}
        self.files.cas(WITNESS,wh,{ANCHOR:journal._encode(ready)})
        got=self._read()
        require(got.anchor==ready and cp.encode(got.record)==expected)
        return True

    def reconcile_unknown_not_sent(self,expected_sha,*,slot_id,attempt_id,owner_approved,at,run_id):
        v=self._read()
        require(v.state_head==expected_sha)
        return self._save(v,cp.reconcile_unknown_not_sent(v.record,slot_id=slot_id,attempt_id=attempt_id,
                                                         owner_approved=owner_approved,at=at,run_id=run_id))

    def expire_reconciled(self,expected_sha,*,slot_id,attempt_id,owner_approved,at,run_id):
        v=self._read()
        require(v.state_head==expected_sha)
        return self._save(v,cp.expire_reconciled(v.record,slot_id=slot_id,attempt_id=attempt_id,
                                                owner_approved=owner_approved,at=at,run_id=run_id))

    def rotate(self,bundle,root,*,at,run_id,footer_enabled=True):
        v=self._read()
        require(self.files.head(CONTENT)==bundle.commit)
        verified=approved_bundle(self.files,bundle.day,root)
        require(verified==bundle)
        if isinstance(bundle,media.ApprovedMediaBundle):
            require(callable(self.files.media_reader))
            bundle.materialize(root,self.files.media_reader)
        change=cp.rollover(v.record,bundle,root,at=at,run_id=run_id,
                           read_blob=lambda p:self.files.blob(v.state_head,p),footer_enabled=footer_enabled)
        return self._save(v,change)
    def pinned_bundle(self,root):
        v=self._read()
        require(v.record["commit"] is not None)
        bundle=_bundle_at(self.files,v.record["commit"],v.record["day"],root)
        cp.check_bundle(v.record,bundle,root)
        return bundle
    def pinned_catalog(self,bundle,root):
        v=self._read()
        return cp.check_bundle(v.record,bundle,root)
    def compare_and_swap(self,expected_sha,candidate):
        v=self._read()
        if v.state_head!=expected_sha: raise StateConflict("regular checkpoint head changed")
        return self._save(v,cp.append(v.record,candidate))

def make_approval(bundle,root,*,owner_approved):
    """Produce canonical manifest only after caller separately confirms rights
    and editorial review. This does not publish or grant branch permissions."""
    require(owner_approved is True)
    bundle.catalog(root)
    a={"format":1,"day":bundle.day,"csv_sha256":bundle.sha256,"approved":True,"text_only":True}
    if isinstance(bundle,media.ApprovedMediaBundle):
        bundle.variants(root)
        a.update(format=7 if isinstance(bundle,media.ApprovedCardThemedBundle) else 6 if isinstance(bundle,media.ApprovedCardQuietBundle) else 5 if isinstance(bundle,media.ApprovedCardMediumBundle) else 4 if isinstance(bundle,media.ApprovedCardHeavyBundle) else 3 if isinstance(bundle,media.ApprovedCardBundle) else 2,
                 text_only=False,variants_sha256=bundle.variants_sha256)
    if isinstance(bundle,media.ApprovedCardThemedBundle):
        a["selection_sha256"]=bundle.selection_sha256
    validate_approval(a)
    return journal._encode(a)

def day_tick(store,bundle,root,*,clock,client,run_id,live_quiet=False):
    """Single scheduler tick with pinned bytes; injected client, no auto plan.
    Production caller still needs explicit release/auth/ruleset and time gates.
    """
    now=rt.scheduler._utc(clock())
    require(rt.rules.local_day(now)==bundle.day)
    catalog=store.pinned_catalog(bundle,root)
    # Bound maintenance but never let expired backlog starve a valid current slot.
    snapshot=store.read()
    variants=media.variant_list(bundle,root)
    if variants:
        from datetime import timedelta
        # Fetch only candidate media before any reservation; near-future slots
        # account for clock movement during the bounded fetch.
        ids={s["assignment"]["variant_id"] for s in snapshot.state["plan_slots"]
             if s["status"]=="planned" and s["assignment"]["variant_type"]!="plain"
             and rt.rules.parse_at(s["planned_at"])<=now+timedelta(minutes=8)
             and rt.rules.parse_at(s["planned_at"])+timedelta(seconds=s["profile"]["max_lateness_seconds"])>=now}
        require(callable(store.files.media_reader))
        bundle.materialize(root,store.files.media_reader,ids=ids)
    return rt.scheduler.Scheduler(store=store,client=client,clock=clock,live_quiet=live_quiet).tick(
        catalog,variants,root,content_commit=bundle.commit,run_id=run_id,expire_limit=3)

class RegularGraphQLExecutor:
    """Fixed HTTPS endpoint; real factory allowed only by explicit release gate."""
    def __init__(self,*,token,factory,live_release=False):
        from . import https_adapters as wire
        require(type(token) is str and wire._GITHUB_TOKEN.fullmatch(token) is not None)
        self._wire=wire._Wire(factory=factory,offline_simulation=not live_release,live_release=live_release)
        self._token=token
    def __repr__(self):
        return "RegularGraphQLExecutor(<redacted>)"
    def execute(self,query,variables):
        import json
        from . import content
        require(allowed(query,variables))
        body=json.dumps({"query":query,"variables":variables},ensure_ascii=False,separators=(",",":"),allow_nan=False).encode()
        require(len(body)<=2_000_000)
        try:
            status,data=self._wire._post("api.github.com","/graphql",
                {"Authorization":"Bearer "+self._token,"Content-Type":"application/json","Accept":"application/json"},body,8_000_000)
            require(status==200)
            return content.parse_json(data)
        except Exception:
            raise StateStoreError("regular wire uncertain; HOLD") from None
