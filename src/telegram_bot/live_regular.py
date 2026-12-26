"""TASK-024 release candidate. GitHub only, approved text and media, exact confirmation-only recovery.
The schedule is inert without an exact owner-set release/date variable.
"""
from __future__ import annotations

import http.client
import json
import os
import re
import ssl
import subprocess
from tempfile import TemporaryDirectory
from contextlib import nullcontext
from datetime import date, datetime, timezone
from pathlib import Path
from uuid import uuid4

from . import live_text_trial as pilot, regular_github as gh, regular_release as release
from . import regular_checkpoint as cp, schedule_rules as rules, content, regular_media as media
from .https_adapters import TelegramHttpsTransport
from .telegram_client import TelegramClient
from . import regular_mtproto as mtproto

REPO=pilot.REPO
RULESET=pilot.RULESET
LEGACY=460348097
TRIAL=463725996
WORKFLOW=".github/workflows/post-regular.yml"
CONFIRM="COMMISSION REGULAR"
MANUAL_CONFIRM="RUN REGULAR TICK"
SESSION_CONFIRM="START REGULAR SESSION"
CONTINUE_CONFIRM="CONTINUE REGULAR SESSION"
BOT_ACTOR="github-actions[bot]"
OWNER="kurbanovsamvel-cell"
REPO_PATH="/repos/"+REPO
STATUSES=("in_progress","queued","waiting","pending","requested")
require=cp.require

def guard(env,checkout):
    require(env.get("GITHUB_ACTIONS")=="true" and env.get("GITHUB_REPOSITORY")==REPO
            and env.get("GITHUB_REF")=="refs/heads/main" and env.get("GITHUB_RUN_ATTEMPT")=="1"
            and env.get("GITHUB_WORKFLOW_REF")==REPO+"/"+WORKFLOW+"@refs/heads/main"
            and env.get("GITHUB_SHA")==checkout)
    gh.sha(checkout)
    mode=env.get("REG_MODE")
    require(mode in {"inspect","commission","tick"})
    if mode=="tick":
        mtproto.transport_mode(env)
        event=env.get("GITHUB_EVENT_NAME")
        require(event in {"schedule","workflow_dispatch"})
        pin=env.get("REGULAR_RELEASE","")
        require(re.fullmatch(r"[0-9a-f]{40}:\d{4}-\d{2}-\d{2}:.+",pin) is not None)
        commit,start,updated=pin.split(":",2)
        if event=="workflow_dispatch":
            # Manual recovery is a normal tick, never a forced send or replay.
            # Only the owner may invoke it, and all exact pins must match.
            kind=env.get("REG_SESSION_KIND", "tick")
            actor,phrase={"tick":(OWNER,MANUAL_CONFIRM),"session":(OWNER,SESSION_CONFIRM),
                          "continue":(BOT_ACTOR,CONTINUE_CONFIRM)}.get(kind,(None,None))
            require(actor is not None and env.get("GITHUB_ACTOR")==actor and env.get("GITHUB_TRIGGERING_ACTOR")==actor
                    and env.get("REG_CONFIRM")==phrase
                    and (env.get("REG_RELEASE_SHA"),env.get("REG_START_DAY"),env.get("REG_RULESET_UPDATED"))
                        ==(commit,start,updated))
            if kind=="continue":
                require(env.get("REG_SESSION_HOUR")==datetime.now(timezone.utc).strftime("%Y-%m-%dT%H"))
    else:
        require(env.get("GITHUB_EVENT_NAME")=="workflow_dispatch")
        commit,start,updated=env.get("REG_RELEASE_SHA"),env.get("REG_START_DAY"),env.get("REG_RULESET_UPDATED")
        if mode=="commission": require(env.get("REG_CONFIRM")==CONFIRM)
    require(commit==checkout)
    cp._date(start);start=date.fromisoformat(start);require(start>=release.MIN_DATE)
    updated=datetime.fromisoformat(updated.replace("Z","+00:00"));require(updated.tzinfo is not None)
    return mode,start,updated

def allowed_rest(path):
    return path in {REPO_PATH,REPO_PATH+"/rulesets/"+str(RULESET),REPO_PATH+"/rules/branches/main",
                    REPO_PATH+"/rules/branches/bot-content",REPO_PATH+"/git/ref/heads/main",
                    *(REPO_PATH+f"/actions/workflows/{w}" for w in (LEGACY,TRIAL)),
                    *(REPO_PATH+f"/actions/workflows/{w}/runs?status={s}&per_page=1"
                      for w in (LEGACY,TRIAL) for s in STATUSES)}

def get(path,token):
    require(allowed_rest(path))
    conn=None
    try:
        ctx=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT);ctx.load_default_certs(ssl.Purpose.SERVER_AUTH)
        conn=http.client.HTTPSConnection("api.github.com",timeout=15,context=ctx)
        conn.request("GET",path,headers={"Authorization":"Bearer "+token,
            "Accept":"application/vnd.github+json","User-Agent":"telegram-quotes-regular",
            "X-GitHub-Api-Version":"2022-11-28","Connection":"close","Accept-Encoding":"identity"})
        r=conn.getresponse()
        require(r.status==200 and r.getheader("Content-Encoding") in (None,"identity"))
        data=r.read(256*1024+1);require(0<len(data)<=256*1024)
        return content.parse_json(data)
    except Exception:raise cp.StateStoreError("regular preflight REST failed; HOLD") from None
    finally:
        if conn:
            try:conn.close()
            except Exception:pass

def validate_protection(rule,updated):
    require(rule.get("id")==RULESET and rule.get("source")==REPO and rule.get("enforcement")=="active"
            and rule.get("target")=="branch" and rule.get("bypass_actors",[])==[])
    # Metadata-only GITHUB_TOKEN may not see bypass_actors. The owner checks
    # the complete ruleset and supplies its exact updated_at pin after setup.
    require(datetime.fromisoformat(rule["updated_at"].replace("Z","+00:00"))==updated)
    names=rule.get("conditions",{}).get("ref_name",{})
    require(names.get("exclude")==[] and set(names.get("include",[]))==
            {"refs/heads/bot-state","refs/heads/bot-witness","refs/heads/bot-content"})
    require({x.get("type") for x in rule.get("rules",[])}=={"deletion","non_fast_forward","required_linear_history"})

def preflight(checkout,mode,updated,read):
    r=read(REPO_PATH)
    require(r.get("full_name")==REPO and r.get("private") is False and r.get("visibility")=="public"
            and r.get("default_branch")=="main")
    validate_protection(read(REPO_PATH+"/rulesets/"+str(RULESET)),updated)
    require({"pull_request","deletion","non_fast_forward"}<={r["type"] for r in read(REPO_PATH+"/rules/branches/main")})
    cr={r["type"] for r in read(REPO_PATH+"/rules/branches/bot-content")}
    require({"deletion","non_fast_forward","required_linear_history"}<=cr and not cr&{"update","pull_request"})
    for w in (LEGACY,TRIAL):
        status=read(REPO_PATH+f"/actions/workflows/{w}").get("state")
        require(status=="disabled_manually")
        for s in STATUSES:
            require(read(REPO_PATH+f"/actions/workflows/{w}/runs?status={s}&per_page=1").get("total_count")==0)
    require(read(REPO_PATH+"/git/ref/heads/main")["object"]["sha"]==checkout)

def rate_guard(execute):
    r=execute(gh.RATE_QUERY,{})
    require(type(r) is dict and "errors" not in r)
    rate=gh.obj(gh.obj(r["data"],"rateLimit")["rateLimit"],"limit","remaining","resetAt","cost")
    # Keep 20% quota as emergency margin. Measured rotation ~161 reads plus
    # content write; reserve and outcome ~78 queries. 300 points for new work.
    require(type(rate["limit"]) is int and rate["limit"]>0
            and type(rate["remaining"]) is int and rate["remaining"]>=max(300,(rate["limit"]+4)//5+220)
            and rate["remaining"]<=rate["limit"])

class TextOnlyTransport:
    def __init__(self,transport):self.transport=transport
    def send(self,request):
        require(request.url.endswith("/sendMessage"))
        return self.transport.send(request)

class ApprovedTransport:
    def __init__(self,transport): self.transport=transport
    def send(self,request):
        require(request.url.endswith(("/sendMessage","/sendPhoto","/sendVideo")))
        return self.transport.send(request)

def main():
    workspace=None
    stage="CHECKOUT"
    try:
        root=Path(__file__).resolve().parents[2]
        checkout=subprocess.run(["git","rev-parse","HEAD"],cwd=root,check=True,capture_output=True,text=True,timeout=5).stdout.strip()
        stage="RELEASE_GUARD";mode,start,updated=guard(os.environ,checkout)
        if mode=="tick" and rules.live_quiet(datetime.now(timezone.utc)):
            print("IDLE: Moscow night quiet window.");return 3 if os.environ.get("REG_SESSION_KIND") in {"schedule","session","continue"} else 0
        token=os.environ.get("GH_TOKEN","")
        executor=gh.RegularGraphQLExecutor(token=token,factory=http.client.HTTPSConnection,live_release=True).execute
        stage="PREFLIGHT";preflight(checkout,mode,updated,lambda p:get(p,token))
        files=gh.GitHubFiles(executor,media_reader=lambda commit,path:media.raw_read(commit,path,factory=http.client.HTTPSConnection,live_release=True))
        workspace=TemporaryDirectory(prefix="telegram-approved-")
        root=Path(workspace.name)
        stage="CONTENT_REF";files.head(gh.CONTENT)
        if mode=="inspect":
            stage="READY_JOURNAL";v=gh.RegularStore(files)._read()
            require(v.record["last_message_id"]>=release.PILOT_MESSAGE)
            stage="INSPECT_CONTENT";bundle=release.daily_ready(files,start.isoformat(),root)
            require(bundle is not None)
            if isinstance(bundle,media.ApprovedMediaBundle):
                bundle.materialize(root,files.media_reader)
            print("PASS: ready journal and approved content verified; no writes.");return 0
        if mode=="commission":
            stage="PILOT_VERIFIED";record=release.inspect_pilot(files,executor)
            stage="COMMISSION_RATE";rate_guard(executor)
            stage="COMMISSION";release.commission_verified(files,record,expected_state=release.STATE_HEAD,
                  expected_witness=release.WITNESS_HEAD,owner_confirmed=True)
            print("PASS: regular checkpoint commissioned; no Telegram call.");return 0
        store=gh.RegularStore(files)
        now=lambda:datetime.now(timezone.utc)
        stage="READY_JOURNAL"
        day=rules.local_day(now())
        if date.fromisoformat(day)<start:
            print("IDLE: approved start date not reached.");return 3 if os.environ.get("REG_SESSION_KIND") in {"schedule","session","continue"} else 0
        if gh._validate_anchor(files.blob(files.head(gh.WITNESS),gh.ANCHOR))["phase"]=="pending":
            stage="CONFIRM_RECOVERY";rate_guard(executor)
            require(store.recover_confirmation())
            print("RECOVERED: exact witnessed confirmation; no Telegram call.");return 0
        v=store._read()
        current=cp.projection(v.record)
        if any(s["status"] in {"reserved","unknown","rejected"} for s in current["plan_slots"]) or any(e["action"]=="reject" for e in v.record["events"]):
            print("HOLD: unresolved or rejected attempt; owner review required.");return 2
        if day!=v.record["day"]:
            # Do not publish on the same invocation as daily rotation.
            stage="DAILY_APPROVAL";bundle=release.daily_ready(files,day,root,balanced_required=True)
            if bundle is None:
                print("IDLE: no individually approved pack for this Moscow date.");return 3 if os.environ.get("REG_SESSION_KIND") in {"schedule","session","continue"} else 0
            stage="DAILY_QUOTA";rate_guard(executor)
            stage="DAILY_PLAN";store.rotate(bundle,root,at=now(),run_id=str(uuid4()))
            print("PASS: individually approved daily plan committed; no Telegram call.");return 0
        stage="PINNED_CONTENT";bundle=store.pinned_bundle(root)
        # Skip any Telegram contact if no due slot. Existing scheduler still
        # expires stale slots and enforces actual spacing/quota.
        due=[s for s in current["plan_slots"] if s["status"] in {"planned","rejected"}
             and rules.parse_at(s["planned_at"])<=now()]
        if not due:
            print("IDLE: no due slot.");return 0
        stage="TICK_QUOTA";rate_guard(executor)
        stage="TARGET_VERIFIED";bot=os.environ.get("BOT_TOKEN","");target=os.environ.get("CHANNEL_ID","")
        transport=mtproto.transport_mode(os.environ)
        if transport=="mtproto":
            # No fallback to Bot API if MTProto configuration, identity,
            # channel mode, or send result is uncertain.
            context=mtproto.MTProtoPublisher(backend=mtproto.TelethonBackend(
                token=bot,target=target,api_id=os.environ.get("REG_MTPROTO_API_ID",""),
                api_hash=os.environ.get("REG_MTPROTO_API_HASH",""),live_release=True))
        else:
            pilot.verify_target(bot,target)
            context=nullcontext(TelegramClient(token=bot,target=target,transport=ApprovedTransport(
                TelegramHttpsTransport(factory=http.client.HTTPSConnection,live_release=True,regular_photo_timeout=True))))
        with context as client:
            stage="TICK";run_id=str(uuid4())
            result=gh.day_tick(store,bundle,root,clock=now,client=client,run_id=run_id,live_quiet=True)
        if result.status=="confirmed":
            print("CONFIRMED: regular publication, message_id =",result.outcome.message_id);return 0
        if result.status in {"idle","deferred"}:
            print("IDLE: no eligible slot.");return 0
        print("HOLD: no further sends without review.");return 2
    except Exception:
        if stage=="TICK":
            # Never repeat a Telegram call. Only finalize a persisted proof.
            try:
                guard(os.environ,checkout)
                preflight(checkout,mode,updated,lambda p:get(p,token))
                rate_guard(executor)
                if store.recover_confirmation():
                    print("RECOVERED: exact witnessed confirmation; no repeat Telegram call.");return 0
                # Last witness CAS/readback may have succeeded despite a lost
                # response. Only this tick's confirmed run ID is sufficient.
                verified=store._read()
                events=verified.record["events"]
                if events and events[-1]["action"]=="confirm" and events[-1]["run_id"]==run_id:
                    print("RECOVERED: already-ready confirmation for this tick; no repeat Telegram call.");return 0
            except Exception:
                pass
        print("HOLD: regular runtime at "+stage+"; inspect journal and witness; do not retry an uncertain send.")
        return 1
    finally:
        if workspace is not None: workspace.cleanup()

if __name__=="__main__":
    raise SystemExit(main())
