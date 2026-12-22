#!/usr/bin/env python3
"""TASK-009 integrated *local* fixture CLI for the pinned text-only catalog.

No real transport, no remote state, no production activation. Explicit time and
owner-only local root; default plan/tick are read-only.
"""
import argparse
import json
from pathlib import Path
import sys
from uuid import uuid4

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"src"))
from telegram_bot.release_gate import load_descriptor, verified_catalog
from telegram_bot.runtime_preview import RuntimePreview, MODES
from telegram_bot.operations import _parse, HOLD_REASONS


def main():
    parser = argparse.ArgumentParser(description="Local fixture ONLY; real publication disabled")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("init","status","plan","tick","hold"):
        command = sub.add_parser(name)
        command.add_argument("--fixture-root",required=True,type=Path)
        command.add_argument("--at",required=True,help="Explicit UTC timestamp, ending in Z")
        if name in ("init","plan","tick","hold"):
            command.add_argument("--confirm-fixture-write",action="store_true",required=name in ("init","hold"))
        if name=="plan":
            command.add_argument("--seed",type=int,required=True)
        if name=="tick":
            command.add_argument("--scenario",choices=sorted(MODES),default="confirmed")
        if name=="hold":
            command.add_argument("--reason",choices=sorted(HOLD_REASONS),required=True)
    args = parser.parse_args()
    try:
        descriptor = load_descriptor(ROOT)
        catalog = verified_catalog(descriptor, ROOT)
        # No unapproved owner media. Mixed media uses isolated synthetic test
        # snapshots via RuntimePreview directly, never this pinned checkout CLI.
        inputs = dict(repo_root=ROOT,catalog=catalog,variants=[],
                      content_commit=descriptor["content_baseline"]["commit"],
                      profile=descriptor["schedule_profile"])
        at = _parse(args.at)
        if args.command=="init":
            engine = RuntimePreview.initialize(args.fixture_root,**inputs,cycle_id=str(uuid4()),
                                               at=at,confirm=args.confirm_fixture_write)
            result = engine.status(at=at)
        else:
            engine = RuntimePreview(args.fixture_root,**inputs)
            if args.command=="status":
                result = engine.status(at=at)
            elif args.command=="plan":
                result = engine.plan_day(at=at,seed=args.seed,run_id=str(uuid4()),confirm=args.confirm_fixture_write)
            elif args.command=="tick":
                if args.scenario!="confirmed" and not args.confirm_fixture_write:
                    parser.error("synthetic scenario requires fixture-write confirmation")
                result = engine.tick(at=at,run_id=str(uuid4()),outcome=args.scenario,
                                     confirm=args.confirm_fixture_write)
            else:
                result = engine.hold(at=at,reason=args.reason,confirm=args.confirm_fixture_write)
        print(json.dumps(result,ensure_ascii=False,sort_keys=True))
        return 2 if result["status"]=="blocked" else 0
    except Exception:
        print("fixture operation stopped; HOLD; no real publication",file=sys.stderr)
        return 1


if __name__=="__main__":
    raise SystemExit(main())
