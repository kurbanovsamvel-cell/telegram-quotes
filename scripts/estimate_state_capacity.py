#!/usr/bin/env python3
"""TASK-010: reproducible in-memory sizing only. No clients, I/O to state, or live gate."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from uuid import NAMESPACE_URL, uuid5

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from telegram_bot import scheduler, state
from telegram_bot.release_gate import load_descriptor, verified_catalog
from telegram_bot.remote_state import MAX_STATE_BYTES


def stamp(at):
    return at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def uid(label):
    return str(uuid5(NAMESPACE_URL, "telegram-quotes/TASK-010/sizing-fixture/" + label))


def forecast():
    # Fixed historic fixture date and seed: not an actual or future schedule.
    at = datetime(2026, 12, 21, 21, tzinfo=timezone.utc)  # 22 Dec MSK, 00:00
    config = load_descriptor(ROOT)
    catalog = verified_catalog(config, ROOT)
    initial = state.initial_state(uid("cycle"))
    run = uid("run")
    upgraded = state.upgrade_schedule(initial, owner_approved=True, at=stamp(at), run_id=run)
    profile = config["schedule_profile"]
    current = scheduler.build_day_plan(upgraded, catalog, [], ROOT,
                   content_commit=config["content_baseline"]["commit"], profile=profile,
                   seed=7, at=at, run_id=run)
    planned_bytes = len(state.encode_state(current))
    slots = list(current["plan_slots"])
    confirmed = 0
    peak = planned_bytes
    for slot in slots:
        stamp_at = slot["planned_at"]
        attempt = uid("attempt/" + slot["slot_id"])
        current = state.reserve_scheduled(current, assignment=slot["assignment"],
                       slot_id=slot["slot_id"], attempt_id=attempt, at=stamp_at, run_id=run)
        peak = max(peak,len(state.encode_state(current)))
        confirmed += 1
        # These are state transitions only; no TelegramClient, no transport.
        current = state.confirm(current,slot_id=slot["slot_id"],attempt_id=attempt,
                    message_id=confirmed,confirmed_at=stamp_at,at=stamp_at,run_id=run)
    final_bytes = len(state.encode_state(current))
    peak = max(peak, final_bytes)
    return {
        "mode": "synthetic_state_sizing_not_delivery",
        "publication_enabled": False,
        "real_transport_calls": 0,
        "state_writes": 0,
        "catalog_posts": len(catalog["posts"]),
        "date_msk_fixture": "2026-12-22",
        "seed": 7,
        "synthetic_confirmations": confirmed,
        "revision": current["revision"],
        "planned_state_bytes": planned_bytes,
        "final_state_bytes": final_bytes,
        "sample_peak_bytes": peak,
        "remote_state_cap_bytes": MAX_STATE_BYTES,
        "sample_percent_of_cap": round(100 * final_bytes / MAX_STATE_BYTES, 2),
        "approx_equivalent_sample_days_to_cap": round(MAX_STATE_BYTES / final_bytes, 2),
        "catalog_exhaustion_equivalent_days_at_sample_rate": round(len(catalog["posts"]) / confirmed, 2),
        "candidate_cap_per_day": config["daily_refresh"]["text_candidates"],
        "release_ready": False,
        "caveat": "One deterministic text-only success sample; extrapolation is not a storage guarantee. Retries, media, other seeds and profiles differ. Capacity and retention design must precede live."
    }


def main():
    if len(sys.argv) != 1:
        print("unsupported sizing option; HOLD", file=sys.stderr)
        return 2
    try:
        print(json.dumps(forecast(), ensure_ascii=False, sort_keys=True))
    except Exception:
        print("synthetic sizing stopped; HOLD", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
