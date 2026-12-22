#!/usr/bin/env python3
"""Explicit local TASK-005 CLI: prepare drafts or export reviewed metadata."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).absolute().parents[1] / "src"))
from telegram_bot.media_library import prepare_batch, export_approved, read_local_json
from telegram_bot.media_render import MediaError


def main():
    parser = argparse.ArgumentParser(description="Offline media preparation. NEVER publishes.")
    sub = parser.add_subparsers(dest="operation", required=True)
    for command, parameter in (("prepare", "jobs"), ("export", "review")):
        p = sub.add_parser(command)
        p.add_argument("--repo-root", type=Path, required=True)
        p.add_argument("--asset-root", type=Path, required=True)
        p.add_argument("--draft-root", type=Path, required=True)
        p.add_argument("--"+parameter, type=Path, required=True)
    args = parser.parse_args()
    try:
        catalog = read_local_json(args.repo_root / "content/posts.json", 10_000_000)
        epoch = datetime.now(timezone.utc)
        common = (catalog, args.repo_root, args.asset_root, args.draft_root)
        if args.operation == "prepare":
            manifests = prepare_batch(*common, read_local_json(args.jobs), at=epoch)
            # Do not echo quote text, provenance or filesystem paths.
            result = [{"variant_id": m["variant_id"], "post_id": m["post_id"], "status": m["status"],
                       "media_sha256": m["media_sha256"]} for m in manifests]
        else:
            result = export_approved(*common, read_local_json(args.review), at=epoch)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except MediaError as exc:
        # All MediaError diagnostics are fixed, no input values.
        print(f"media operation stopped: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
