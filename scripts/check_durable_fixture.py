#!/usr/bin/env python3
"""TASK-011 local storage sizing rehearsal, *planning only*, no delivered messages.

Uses a new temporary directory and synthetic texts to exercise the old 1 MiB
projection boundary without involving any real state or client. No live switch.
"""
from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import tempfile
import time
from uuid import NAMESPACE_URL, uuid5

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"src"))
from telegram_bot import scheduler,state,schedule_rules as rules
from telegram_bot.release_gate import load_descriptor,verified_catalog
from telegram_bot.sqlite_state_store import SQLiteStateStore,DB_NAME
from telegram_bot.durable_gate import DurableGate
from telegram_bot.remote_state import MAX_STATE_BYTES as OLD_GIT_CAP


def uid(label):
    return str(uuid5(NAMESPACE_URL,"telegram-quotes/TASK-011/capacity-fixture/"+label))


def stamp(at):
    return at.isoformat().replace("+00:00","Z")


def rehearsal():
    catalog = verified_catalog(load_descriptor(ROOT),ROOT)
    # Strictly separate synthetic test fixture. Never update/publish original 148.
    posts = []
    template = catalog["posts"][0]
    for index in range(600):
        p = copy.deepcopy(template)
        p.update(id=uid("post/"+str(index)),text=f"Синтетическое испытание журнала {index}.",
                 author=None,source=None,attribution_status="unverified",media=None,type="text")
        posts.append(p)
    sample = {"schema_version":1,"posts":posts}
    profile = rules.profile_defaults()
    profile.update(min_per_hour=3,max_per_hour=3,daily_limit=60,
                   max_branded_cards_per_day=0,max_branded_videos_per_day=0,cta_percent=0)
    base = datetime(2026,12,21,21,tzinfo=timezone.utc)
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="telegram-task011-local-capacity-") as d:
        root=Path(d)
        state_root=root/"state";gate_root=root/"gate"
        state_root.mkdir(mode=0o700);gate_root.mkdir(mode=0o700)
        store=SQLiteStateStore.initialize(state_root,cycle_id=uid("cycle"),confirm=True)
        gate=DurableGate.initialize(gate_root,store_identity=store.identity,confirm_offline=True)
        current=store.read()
        current=store.compare_and_swap(current.sha,state.upgrade_schedule(current.state,
                                  owner_approved=True,at=stamp(base),run_id=uid("upgrade")))
        # No reservations, fake or real sends. Ten days of plans only.
        for day in range(10):
            at=base+timedelta(days=day)
            candidate=scheduler.build_day_plan(current.state,sample,[],ROOT,content_commit="a"*40,
                      profile=profile,seed=7,at=at,run_id=uid("day/"+str(day)))
            current=store.compare_and_swap(current.sha,candidate)
        # Reopen both independent databases and verify exact identity/chain/anchor.
        reopened=SQLiteStateStore(state_root).read()
        assert reopened.sha==current.sha and state.encode_state(reopened.state)==state.encode_state(current.state)
        assert DurableGate(gate_root).status().blocked and gate.status().blocked
        encoded=len(state.encode_state(reopened.state))
        slots=len(reopened.state["plan_slots"])
        if encoded<=OLD_GIT_CAP or slots!=600 or any(s["status"]!="planned" for s in reopened.state["plan_slots"]):
            raise RuntimeError("capacity rehearsal did not meet intended fixture")
        result={"mode":"offline_plans_only","publication_enabled":False,"release_ready":False,
                "synthetic_calendar_days":10,"synthetic_planned_slots":slots,
                "real_transport_calls":0,"simulated_transport_calls":0,"remote_state_writes":0,
                "state_projection_bytes":encoded,"previous_git_blob_limit_bytes":OLD_GIT_CAP,
                "sqlite_file_bytes":(state_root/DB_NAME).stat().st_size,
                "logical_capacity":store.capacity(),"gate_blocked":True,
                "verified_reopen":True,
                "seconds":round(time.monotonic()-started,3),
                "caveat":"Local plan-only fixture. Does not benchmark years of actual receipt history or prove persistent hosting, backup or production throughput."}
        return result


def main():
    if len(sys.argv)!=1:
        print("unsupported fixture option; HOLD",file=sys.stderr)
        return 2
    try:
        print(json.dumps(rehearsal(),ensure_ascii=False,sort_keys=True))
    except Exception:
        print("durable fixture capacity rehearsal stopped; HOLD",file=sys.stderr)
        return 1
    return 0


if __name__=="__main__":
    raise SystemExit(main())
