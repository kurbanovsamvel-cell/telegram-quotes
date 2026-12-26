"""TASK-023 compact daily checkpoint and immutable archive policy.
No network entrypoint or commissioning on real refs. Global revision and chain
are distinct from the daily projection's local event numbers.
"""
from __future__ import annotations

import copy
import random
from datetime import date, timedelta
from dataclasses import dataclass
from . import state, scheduler, regular_text as rt, regular_media as media, schedule_rules as rules
from . import sharded_git_journal as journal
from .state_store import StateStoreError, Snapshot, StateConflict

CHECKPOINT = "regular/checkpoint.json"
MAX_CHECKPOINT = 512 * 1024
MAX_INDEX = 256 * 1024  # per bucket; ~1.8 million UUIDs across buckets at maximum
MAX_LOCAL_EVENTS = 4 + 1 + 4 * 60  # reserve, unknown, owner-reconcile, expire per slot
MAX_GLOBAL_REVISION = 100_000_000
FIELDS = {"format","revision","previous","pilot","day","commit","csv_sha256",
          "events","index","last_confirmed","last_message_id","previous_archive"}

def require(ok):
    if not ok:
        raise StateStoreError("regular checkpoint not verified; HOLD")

def encode(value):
    raw = journal._encode(value)
    require(len(raw) <= MAX_CHECKPOINT)
    return raw

def chain(raw): return rt.digest(raw)

def bucket(post_id): return state._uuid(post_id).replace("-", "")[:2]

def index_path(key): return "regular/index/" + key + ".json"

def archive_path(day): return "regular/archive/" + day + ".json"

def _date(value):
    require(type(value) is str and date.fromisoformat(value).isoformat()==value)

def projection(record):
    require(type(record) is dict and set(record)==FIELDS and type(record["format"]) is int and record["format"]==1)
    require(type(record["revision"]) is int and 4<=record["revision"]<=MAX_GLOBAL_REVISION)
    state._sha(record["previous"],state.HEX64)
    _date(record["day"])
    require(type(record["pilot"]) is list and len(record["pilot"])==4)
    require(type(record["events"]) is list and len(record["events"])<=MAX_LOCAL_EVENTS-4)
    require(type(record["index"]) is dict and len(record["index"])<=256)
    for k,v in record["index"].items():
        require(type(k) is str and len(k)==2 and all(c in "0123456789abcdef" for c in k))
        state._sha(v,state.HEX64)
    if record["previous_archive"] is not None:
        a=record["previous_archive"]
        require(type(a) is dict and set(a)=={"day","sha256"})
        _date(a["day"]); require(a["day"]<record["day"]);state._sha(a["sha256"],state.HEX64)
    current=state.initial_state(record["pilot"][0]["cycle_id"])
    for event in record["pilot"]+record["events"]:
        state._apply(current,event)
    pilot_day=rt._check_regular_history(current)
    require(record["revision"]>=current["revision"])
    require(record["day"]>=pilot_day)
    if record["events"]:
        require(record["events"][0]["action"]=="schedule_day" and record["events"][0]["date"]==record["day"])
        require(sum(e["action"]=="schedule_day" for e in record["events"])==1)
        state._sha(record["commit"],state.HEX40);state._sha(record["csv_sha256"],state.HEX64)
        require(all(a["content_commit"]==record["commit"] and bucket(a["post_id"]) in record["index"] for a in record["events"][0]["assignments"]))
    else:
        require(record["day"]==pilot_day and record["commit"] is None and record["csv_sha256"] is None)
    state._at(record["last_confirmed"])
    require(type(record["last_message_id"]) is int and record["last_message_id"]>0)
    require(state._at(record["last_confirmed"])>=state._at(current["last_confirmed_at"]))
    require(record["last_message_id"]>=max(a["message_id"] for s in current["plan_slots"] for a in s["attempts"] if a["message_id"] is not None))
    return current

def decode(raw):
    record=journal._decode(raw,MAX_CHECKPOINT)
    projection(record)
    return record

def commission(pilot_files, witness):
    """Pure conversion, not an automatic recovery or real migration."""
    current=journal.read(pilot_files,witness=witness)
    day=rt.pilot_prefix(current)
    require(current["revision"]==4)
    record={"format":1,"revision":4,"previous":witness.chain,"pilot":current["journal"],
            "day":day,"commit":None,"csv_sha256":None,"events":[],"index":{},
            "last_confirmed":current["last_confirmed_at"],
            "last_message_id":current["plan_slots"][0]["attempts"][-1]["message_id"],
            "previous_archive":None}
    projection(record)
    return record

def read_index(record,key,raw):
    if key not in record["index"]:
        require(raw is None)
        return set()
    require(type(raw) is bytes and chain(raw)==record["index"][key])
    ids=journal._decode(raw,MAX_INDEX)
    require(type(ids) is list and all(bucket(i)==key for i in ids) and ids==sorted(set(ids)))
    return set(ids)

@dataclass(frozen=True)
class Change:
    before_digest: str
    record: dict
    additions: dict[str,bytes]

def _change(old,new,extra):
    new["revision"]=old["revision"]+1
    new["previous"]=chain(encode(old))
    projection(new)
    return Change(chain(encode(old)),new,{CHECKPOINT:encode(new),**extra})

def rollover(record,bundle,root,*,at,run_id,read_blob,footer_enabled=True):
    """Archive old checkpoint + update only touched index buckets atomically.
    Existing planned-but-unsent slots are retired without reuse on rollover.
    Uncertain attempts and rejections demand operator reconciliation.
    """
    current=projection(record)
    at=scheduler._utc(at)
    require(bundle.day==rules.local_day(at) and bundle.day>record["day"])
    require(not any(s["status"] in {"reserved","unknown","rejected"} for s in current["plan_slots"]))
    require(not any(e["action"]=="reject" for e in record["events"]))
    # Cross-midnight receipt means skip that entire next day rather than lose
    # conservative hourly/daily counts in the compact projection.
    require(bundle.day>rules.local_day(state._at(record["last_confirmed"])))
    catalog=bundle.catalog(root)
    excluded={rt.text_key(rt.PILOT_TEXT),rt.text_key(rt.KNOWN_LEGACY_LAST)}
    keys={bucket(p["id"]) for p in catalog["posts"]}
    prior={k:read_index(record,k,read_blob(index_path(k))) for k in sorted(keys)}
    used=set().union(*prior.values())
    posts=[p for p in catalog["posts"] if p["id"] not in used and rt.text_key(p["text"]) not in excluded]
    themed=isinstance(bundle,media.ApprovedCardThemedBundle)
    if themed:
        selected_ids={row["post_id"] for row in bundle.selection(root)}
        posts=[p for p in posts if p["id"] in selected_ids]
        require({p["id"] for p in posts}==selected_ids)
    seed=rt.bundle_seed(bundle)
    random.Random(seed).shuffle(posts)
    base=state.initial_state(record["pilot"][0]["cycle_id"])
    for e in record["pilot"]: state._apply(base,e)
    earliest=state._at(record["last_confirmed"])+timedelta(seconds=rt.profile()["min_interval_seconds"])
    # Do not silently schedule from a future timestamp; wait for guard to pass.
    require(at>=earliest)
    variants=media.variant_list(bundle,root)
    variants=[v for v in variants if v["post_id"] in {p["id"] for p in posts}]
    balanced=isinstance(bundle,media.ApprovedCardBundle)
    heavy=isinstance(bundle,media.ApprovedCardHeavyBundle)
    medium=isinstance(bundle,media.ApprovedCardMediumBundle)
    quiet=isinstance(bundle,media.ApprovedCardQuietBundle)
    require(type(footer_enabled) is bool and (not (heavy or medium or quiet) or footer_enabled))
    if balanced and footer_enabled:
        carry=rules.footer_tail(record["events"][0]) if record["events"] else 0
        profile=rt.footer_profile(carry,card_heavy=heavy,card_medium=medium,short_footer=medium or quiet,card_quiet=quiet and not themed,card_themed=themed)
    else:
        # Legacy profile is retained for isolated verification of old plans.
        # The live path always uses the default footer-enabled behavior.
        profile=rt.balanced_profile() if balanced else rt.day_night_profile(
            media_enabled=isinstance(bundle,media.ApprovedMediaBundle))
    if variants and not balanced:
        # Maximize use of approved media without exceeding available slots.
        # Shuffle the chosen posts again so branded formats are not clustered.
        slots=len(scheduler._day_slots(base,profile,at,random.Random(seed)))
        branded={v["post_id"] for v in variants}
        chosen=([p for p in posts if p["id"] in branded]+
                [p for p in posts if p["id"] not in branded])[:slots]
        random.Random(seed ^ 0x4D45444941).shuffle(chosen)
        posts=chosen
        variants=[v for v in variants if v["post_id"] in {p["id"] for p in posts}]

    planned=scheduler.build_day_plan(base,{"schema_version":1,"posts":posts},variants,root,
                                    content_commit=bundle.commit,profile=profile,seed=seed,at=at,run_id=run_id)
    event=planned["journal"][-1]
    require(bool(event["assignments"]))
    require(record["revision"]+1+4*len(event["assignments"])<=MAX_GLOBAL_REVISION)
    old_raw=encode(record)
    extra={archive_path(record["day"]):old_raw}
    require(read_blob(archive_path(record["day"])) is None)
    new=copy.deepcopy(record)
    new.update(day=bundle.day,commit=bundle.commit,csv_sha256=bundle.sha256,
               events=[event],previous_archive={"day":record["day"],"sha256":chain(old_raw)})
    touched=set()
    for a in event["assignments"]:
        k=bucket(a["post_id"]); require(a["post_id"] not in prior[k]);prior[k].add(a["post_id"]);touched.add(k)
    for k in touched:
        raw=journal._encode(sorted(prior[k]));require(len(raw)<=MAX_INDEX)
        new["index"][k]=chain(raw);extra[index_path(k)]=raw
    return _change(record,new,extra)

def check_bundle(record,bundle,root):
    require((record["day"],record["commit"],record["csv_sha256"])==(bundle.day,bundle.commit,bundle.sha256))
    catalog=bundle.catalog(root)
    if record["events"] and rules.balanced_policy(record["events"][0]["profile"]):
        require(isinstance(bundle,media.ApprovedCardBundle))
        profile=record["events"][0]["profile"]
        require(rules.heavy_policy(profile)==isinstance(bundle,media.ApprovedCardHeavyBundle))
        require(rules.medium_policy(profile)==isinstance(bundle,media.ApprovedCardMediumBundle))
        require(rules.quiet_policy(profile)==isinstance(bundle,media.ApprovedCardQuietBundle))
        require(rules.themed_policy(profile)==isinstance(bundle,media.ApprovedCardThemedBundle))
        posts={p["id"]:p for p in catalog["posts"]}
        cards={v["post_id"] for v in bundle.variants(root)}
        assignments=record["events"][0]["assignments"]
        if rules.themed_policy(profile):
            require({a["post_id"] for a in assignments}=={row["post_id"] for row in bundle.selection(root)})
        for kind in ("plain","card"):
            group=[a for a in assignments if a["variant_type"]==kind]
            count=rules.balanced_cards(profile) if kind=="card" else rules.balanced_plain(profile)
            require(len(group)==count)
            require(all(a["post_id"] in posts and (a["post_id"] in cards)==(kind=="card") for a in group))
            require(sum(bool(posts[a["post_id"]]["author"]) for a in group)==(1 if rules.themed_policy(profile) else count//2))
    return catalog

def append(record,candidate,*,owner_reconciliation=False):
    current=projection(record)
    state.validate_transition(current,candidate)
    event=candidate["journal"][-1]
    require(event["action"] in {"reserve_scheduled","confirm","reject","unknown","expire","reconcile_rejected"})
    if event["action"]=="reconcile_rejected":
        require(owner_reconciliation is True and event["owner_approved"] is True and event["retry_after"] is None)
        prior=record["events"][-1]
        require(prior["action"]=="unknown" and event["slot_id"]==prior["slot_id"]
                and event["attempt_id"]==prior["attempt_id"])
    if record["events"] and record["events"][-1]["action"]=="reconcile_rejected":
        require(owner_reconciliation is True and event["action"]=="expire"
                and event["slot_id"]==record["events"][-1]["slot_id"])
    require(len(candidate["journal"])<=MAX_LOCAL_EVENTS)
    require(not any(s["status"]=="rejected" for s in current["plan_slots"]) or event["action"]=="expire")
    require(all(len(s["attempts"])<=1 for s in candidate["plan_slots"]))
    new=copy.deepcopy(record)
    if event["action"]=="reserve_scheduled":
        require(not any(e["action"]=="reject" for e in record["events"]))
        require(rules.local_day(state._at(event["at"]))==record["day"])
        require(state._at(event["at"])-state._at(record["last_confirmed"])>=timedelta(seconds=rt.profile()["min_interval_seconds"]))
        require(len(candidate["journal"])+3<=MAX_LOCAL_EVENTS and record["revision"]+4<=MAX_GLOBAL_REVISION)
    if event["action"]=="confirm":
        require(event["message_id"]>record["last_message_id"])
        new.update(last_confirmed=event["confirmed_at"],last_message_id=event["message_id"])
    new["events"].append(event)
    return _change(record,new,{})

def reconcile_unknown_not_sent(record,*,slot_id,attempt_id,owner_approved,at,run_id):
    """Pure operator-only reconciliation of one exact unknown; never sends."""
    require(owner_approved is True and bool(record["events"]))
    prior=record["events"][-1]
    require(prior["action"]=="unknown" and prior["slot_id"]==slot_id and prior["attempt_id"]==attempt_id)
    candidate=state.reconcile_rejected(projection(record),slot_id=slot_id,attempt_id=attempt_id,
                                      retry_after=None,owner_approved=True,at=at,run_id=run_id)
    return append(record,candidate,owner_reconciliation=True)

def expire_reconciled(record,*,slot_id,attempt_id,owner_approved,at,run_id):
    """Pure second operator step, only after durable matching reconciliation."""
    require(owner_approved is True and bool(record["events"]))
    prior=record["events"][-1]
    require(prior["action"]=="reconcile_rejected" and prior["slot_id"]==slot_id and prior["attempt_id"]==attempt_id)
    return append(record,state.expire_slot(projection(record),slot_id=slot_id,at=at,run_id=run_id),owner_reconciliation=True)
