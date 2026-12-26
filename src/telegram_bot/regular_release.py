"""TASK-024 guarded commissioning and individually approved daily content.

No paid AI, no automatic approval of generated text, no reset, no retry of
uncertain writes. Caller must pin the reviewed release and enforce runtime gates.
"""
from __future__ import annotations

from datetime import date
from . import regular_github as gh, regular_checkpoint as cp, regular_text as rt
from . import github_trial_witness as old_witness, remote_sharded_trial as old_trial
from . import sharded_git_journal as journal

STATE_HEAD="30d6b7e304caa710378a88073918a0a24d700a85"
WITNESS_HEAD="03884fded89872e2ee7283a655129eb5be7128b6"
PILOT_MESSAGE=123
PILOT_CHAIN="055236cf08546d9c8fcba18dff638999593d6777a00e6c76a55cdb052b24d3c5"
MIN_DATE=date(2026,12,23)
BALANCED_START_DAY="2026-12-24"
require=cp.require

def inspect_pilot(files,execute):
    """Read actual verified old journal; no writes or Telegram calls."""
    require(files.head(gh.STATE)==STATE_HEAD and files.head(gh.WITNESS)==WITNESS_HEAD)
    watch=old_witness.GitHubTrialWitness(execute)
    anchor=watch.read()
    require(anchor.commit==STATE_HEAD and anchor.witness.revision==4 and anchor.witness.chain==PILOT_CHAIN)
    store=old_trial.GitHubShardedTrialStore(execute=execute,witness_store=watch,live_release=True)
    snap,original=store._verified(anchor)
    require(snap.sha==STATE_HEAD and watch.read()==anchor)
    r=cp.commission(original,anchor.witness)
    require(r["last_message_id"]==PILOT_MESSAGE and r["revision"]==4)
    require(files.head(gh.STATE)==STATE_HEAD and files.head(gh.WITNESS)==WITNESS_HEAD)
    require(files.blob(STATE_HEAD,cp.CHECKPOINT) is None and files.blob(WITNESS_HEAD,gh.ANCHOR) is None)
    return r

def commission_verified(files,record,*,expected_state,expected_witness,owner_confirmed):
    """One explicit transition, pending -> checkpoint -> ready.
    Exact old heads and known pilot prefix; never retry after pending.
    """
    require(owner_confirmed is True and expected_state==STATE_HEAD and expected_witness==WITNESS_HEAD)
    require(files.head(gh.STATE)==expected_state and files.head(gh.WITNESS)==expected_witness)
    require(files.blob(expected_state,cp.CHECKPOINT) is None and files.blob(expected_witness,gh.ANCHOR) is None)
    require(record["revision"]==4 and record["previous"]==PILOT_CHAIN and record["last_message_id"]==PILOT_MESSAGE)
    cp.projection(record)
    new={**record,"revision":5};raw=cp.encode(new)
    pending={"phase":"pending","commit":expected_state,"digest":PILOT_CHAIN,"revision":4,
             "next_digest":cp.chain(raw),"next_revision":5}
    wh=files.cas(gh.WITNESS,expected_witness,{gh.ANCHOR:journal._encode(pending)})
    sh=files.cas(gh.STATE,expected_state,{cp.CHECKPOINT:raw})
    ready={"phase":"ready","commit":sh,"digest":cp.chain(raw),"revision":5}
    files.cas(gh.WITNESS,wh,{gh.ANCHOR:journal._encode(ready)})
    verified=gh.RegularStore(files)._read()
    require(verified.anchor==ready and cp.encode(verified.record)==raw)
    return verified

def daily_ready(files,day,root,*,balanced_required=False):
    """Only explicit approval of the current date on the protected content ref.
    Missing or previous-day manifest means a clean pause; malformed or future
    manifests are HOLD. Neither this function nor the runtime writes content.
    """
    cp._date(day)
    oid=files.head(gh.CONTENT)
    raw=files.blob(oid,gh.APPROVAL)
    if raw is None:
        return None
    a=journal._decode(raw,4096)
    gh.validate_approval(a)
    require(a["day"]<=day)
    if a["day"]<day:
        return None
    if balanced_required and day>=BALANCED_START_DAY and a["format"]!=(7 if day>=cp.rules.THEMED_START_DAY else 6 if day>=cp.rules.QUIET_START_DAY else 5 if day>=cp.rules.MEDIUM_START_DAY else 4 if day>=cp.rules.HEAVY_START_DAY else 3):
        # Legacy manifests remain read-compatible for immutable prior plans,
        # but are not an approval of the user’s current date-specific picture/text policy.
        return None
    b=gh._bundle_at(files,oid,day,root)
    require(files.head(gh.CONTENT)==oid)
    return b
