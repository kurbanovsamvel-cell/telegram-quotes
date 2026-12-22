#!/usr/bin/env python3
"""Read gh run list JSON from stdin. Preview only; never deletes or calls GitHub."""
from datetime import datetime, timezone
from dataclasses import asdict
import json
from pathlib import Path
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"src"))
from telegram_bot.run_cleanup import preview_runs, CleanupError, REPO, WORKFLOW_NAME

MAX_INPUT=2_000_000

def main():
    try:
        raw=sys.stdin.buffer.read(MAX_INPUT+1)
        if len(raw)>MAX_INPUT:
            raise CleanupError("input too large")
        result=preview_runs(json.loads(raw),now=datetime.now(timezone.utc))
        print(json.dumps({"repository":REPO,"workflow":WORKFLOW_NAME,
                          "mode":"preview_only",**asdict(result)},ensure_ascii=False,indent=2))
        return 0
    except (ValueError,TypeError,OSError):
        print(json.dumps({"status":"hold","deletion_enabled":False,"reason":"invalid cleanup input"}))
        return 2

if __name__=="__main__":
    raise SystemExit(main())
