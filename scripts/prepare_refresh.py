#!/usr/bin/env python3
"""Explicit TASK-006 local preview/preparation. Never publishes or edits the catalog."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).absolute().parents[1] / "src"))
from telegram_bot import media_library, refresh
from telegram_bot.media_render import MediaError


def main():
    parser = argparse.ArgumentParser(description="Offline replenishment; default is read-only preview.")
    for name in ("repo-root", "asset-root", "draft-root", "refresh-root", "request"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--prepare", action="store_true")
    parser.add_argument("--confirm-private-draft", action="store_true")
    args = parser.parse_args()
    if args.prepare != args.confirm_private_draft:
        parser.error("writes require both --prepare and --confirm-private-draft")
    try:
        catalog = media_library.read_local_json(args.repo_root / "content/posts.json", 10_000_000)
        request = media_library.read_local_json(args.request, refresh.MAX_REQUEST)
        common = (catalog, args.repo_root, args.asset_root, args.draft_root, args.refresh_root, request)
        now = datetime.now(timezone.utc)
        record = (refresh.prepare(*common, at=now, confirm=True) if args.prepare
                  else refresh.preview(*common, at=now))
        # Deliberately omit the text, source, paths and rights evidence from logs.
        summary = {k: record[k] for k in ("status", "day_msk", "catalog_sha256", "request_sha256",
                    "new_media", "reused_media", "used_today", "remaining_after")}
        summary["candidates"] = [{k: candidate[k] for k in ("candidate_id", "kind", "status", "target_post_id")}
                                 for candidate in record["candidates"]]
        print(json.dumps(summary, ensure_ascii=False))
        return 0
    except MediaError as exc:
        print(f"replenishment stopped: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
