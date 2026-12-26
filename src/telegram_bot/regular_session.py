"""Bounded one-hour runner. Same guarded tick, no Telegram retry and no dispatch here."""
from datetime import datetime, timedelta, timezone
import os
import time
from . import live_regular, schedule_rules as rules


def hour_key(at):
    return at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H")


def session(*, clock, sleep, tick, expected_hour=None):
    start = clock().astimezone(timezone.utc)
    if expected_hour is not None and expected_hour != hour_key(start):
        return 2, None
    if rules.live_quiet(start):
        return 0,None
    end = start.replace(minute=0,second=0,microsecond=0) + timedelta(hours=1)
    # No more than 12 scheduled ticks. Stop immediately on any HOLD or missing approved pack.
    for _ in range(12):
        if clock() >= end:
            break
        tick_started = clock()
        result = tick()
        if result == 3:
            return 0, None
        if result != 0:
            return result, None
        remaining = (end - clock()).total_seconds()
        if remaining <= 0:
            break
        sleep(min(max(0, 300-(clock()-tick_started).total_seconds()), remaining))
    remaining = (end - clock()).total_seconds()
    if remaining > 0:
        sleep(remaining)
    # If runner was suspended for more than one hour, fail closed, do not catch up.
    if hour_key(clock()) != hour_key(end):
        return 2, None
    return 0, None if rules.live_quiet(end) else hour_key(end)


def main():
    kind=os.environ.get("REG_SESSION_KIND")
    if kind=="tick":
        return live_regular.main()
    if kind not in {"schedule","session","continue"}:
        return 2
    expected=os.environ.get("REG_SESSION_HOUR") if kind=="continue" else None
    if kind=="continue" and not expected:
        return 2
    result, successor=session(clock=lambda:datetime.now(timezone.utc),sleep=time.sleep,
                             tick=live_regular.main,expected_hour=expected)
    if successor is not None:
        with open(os.environ["GITHUB_OUTPUT"],"a",encoding="utf-8") as out:
            out.write("next_hour="+successor+"\n")
    return result

if __name__=="__main__":
    raise SystemExit(main())
