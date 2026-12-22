#!/usr/bin/env python3
"""Offline capacity arithmetic; this script never connects to a provider."""
from dataclasses import asdict
import json
from pathlib import Path
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"src"))
from telegram_bot.free_tier import project_period, FREE_LIMIT, SOFT_LIMIT, RECEIPT_RESERVE

if __name__=="__main__":
    examples={
        "proposal_31_days": project_period(),
        "pilot_size_31_days": project_period(bundle_bytes=17_253_673),
        "unsafe_5min_poll": project_period(tick_minutes=5),
        "unsafe_autoscale_half_cu": project_period(compute_milli=500),
    }
    assert not examples["proposal_31_days"].over and not examples["pilot_size_31_days"].over
    assert "compute_mcu_seconds" in examples["unsafe_5min_poll"].over
    assert "compute_mcu_seconds" in examples["unsafe_autoscale_half_cu"].over
    print(json.dumps({"mode":"offline_estimate","publication_enabled":False,
                      "provider_requests":0,"charges_authorized":False,
                      "free_limit":asdict(FREE_LIMIT),"soft_limit":asdict(SOFT_LIMIT),
                      "receipt_reserve":asdict(RECEIPT_RESERVE),
                      "examples":{k:asdict(v) for k,v in examples.items()}},indent=2))
