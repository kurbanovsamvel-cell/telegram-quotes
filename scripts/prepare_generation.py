#!/usr/bin/env python3
"""Offline generator handoff. No external connector or scheduled job."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).absolute().parents[1] / "src"))
from telegram_bot import generation_gateway as gateway, media_library as media
from telegram_bot.media_render import MediaError


def main():
    parser = argparse.ArgumentParser(description="Offline generation handoff; no network, no publisher.")
    sub = parser.add_subparsers(dest="operation", required=True)
    for operation in ("brief", "accept"):
        command = sub.add_parser(operation)
        for name in ("repo-root", "asset-root", "draft-root", "refresh-root"):
            command.add_argument("--"+name, type=Path, required=True)
        if operation == "brief":
            command.add_argument("--selection", type=Path, required=True)
        else:
            command.add_argument("--brief", type=Path, required=True)
            command.add_argument("--response", type=Path, required=True)
            command.add_argument("--prepare", action="store_true")
            command.add_argument("--confirm-private-draft", action="store_true")
    args = parser.parse_args()
    if args.operation == "accept" and args.prepare != args.confirm_private_draft:
        parser.error("writes require both --prepare and --confirm-private-draft")
    try:
        # Handoff input is explicitly private and local; no repo writes.
        def private_json(path, limit):
            if media._root_path(path).is_relative_to(media._root_path(args.repo_root)):
                raise MediaError("handoff files must be outside the repository")
            return media.read_local_json(path, limit)

        catalog = media.read_local_json(args.repo_root / "content/posts.json", 10_000_000)
        common = (catalog, args.repo_root, args.asset_root, args.draft_root, args.refresh_root)
        now = datetime.now(timezone.utc)
        if args.operation == "brief":
            # The operator may save stdout to a private handoff file.
            result = gateway.build_brief(*common, private_json(args.selection, gateway.MAX_BRIEF), at=now)
        else:
            brief = private_json(args.brief, gateway.MAX_BRIEF)
            response = private_json(args.response, gateway.MAX_RESPONSE)
            accepted = (gateway.prepare_response(*common, brief, response, at=now, confirm=True)
                        if args.prepare else gateway.preview_response(*common, brief, response, at=now))
            # Do not log supplied text, asset paths, origins/evidence or rights.
            result = {k: accepted[k] for k in ("status", "day_msk", "brief_sha256", "response_sha256")}
            record = accepted["prepared"]
            result["request_sha256"] = record["request_sha256"]
            result["candidate_count"] = len(record["candidates"])
            result["new_media"] = record["new_media"]
            result["reused_media"] = record["reused_media"]
            result["remaining_after"] = record["remaining_after"]
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except MediaError as exc:
        print(f"generation handoff stopped: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
