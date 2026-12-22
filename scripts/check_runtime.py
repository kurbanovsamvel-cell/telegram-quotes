#!/usr/bin/env python3
"""Read-only validation of disabled descriptor; no runtime construction."""
import json
from pathlib import Path
import sys

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from telegram_bot.release_gate import review_report, ReleaseGateError


def main():
    if len(sys.argv) != 1:
        print("unsupported argument; HOLD", file=sys.stderr)
        return 2
    try:
        print(json.dumps(review_report(ROOT), ensure_ascii=False, sort_keys=True))
    except ReleaseGateError:
        print("disabled runtime descriptor not verified; HOLD", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
