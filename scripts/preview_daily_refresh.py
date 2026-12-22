#!/usr/bin/env python3
"""Explicit local daily brief; disabled, no provider or publication."""
import argparse
import json
from pathlib import Path
import sys

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from telegram_bot.daily_refresh_preview import daily_brief, retain_daily_brief
from telegram_bot.media_library import _parse_utc, MediaError


def main():
    parser = argparse.ArgumentParser(description="Offline daily draft preview; no real service.")
    for name in ("asset-root", "draft-root", "refresh-root"):
        parser.add_argument("--"+name, required=True, type=Path)
    parser.add_argument("--at", required=True, help="Explicit UTC ISO timestamp ending in Z")
    parser.add_argument("--seed", required=True, type=int)
    parser.add_argument("--output-root", type=Path, help="Existing separate owner-only local directory")
    parser.add_argument("--confirm-private-write", action="store_true")
    args = parser.parse_args()
    if (args.output_root is not None) != args.confirm_private_write:
        parser.error("private output root requires explicit confirmation")
    try:
        common = ROOT, args.asset_root, args.draft_root, args.refresh_root
        at = _parse_utc(args.at)
        if args.output_root:
            result = retain_daily_brief(*common, args.output_root, at=at, seed=args.seed, confirm=True)
        else:
            brief = daily_brief(*common, at=at, seed=args.seed)
            result = {"status":"daily_preview", "day_msk":brief["day_msk"],
                      "brief_sha256":brief["brief_sha256"],"publication_enabled":False,
                      "schedule_active":False,"provider_calls":0,"text_candidates":brief["text_limit"],
                      "card_targets":sum(t["kind"]=="card" for t in brief["media_targets"]),
                      "video_targets":sum(t["kind"]=="video" for t in brief["media_targets"])}
        print(json.dumps(result,ensure_ascii=False,sort_keys=True))
    except Exception:
        print("daily preview stopped; HOLD",file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
