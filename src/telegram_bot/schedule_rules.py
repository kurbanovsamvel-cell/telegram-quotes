"""Pure TASK-004 profile, date and quota checks; no I/O."""
from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import copy
from random import Random

MSK = ZoneInfo("Europe/Moscow")
BOUNDARY_GUARD = 120  # conservative guard; transport still absent
HOURLY_POLICY = "msk-day-night-v1"
BALANCED_HOURLY_POLICY = "msk-day-night-balanced-30-v2"
FOOTER_HOURLY_POLICY = "msk-day-night-balanced-30-footer-v3"
HEAVY_FOOTER_HOURLY_POLICY = "msk-day-night-balanced-48-footer-v4"
MEDIUM_FOOTER_HOURLY_POLICY = "msk-day-night-balanced-36-footer-v5"
SHORT_FOOTER_HOURLY_POLICY = "msk-day-night-balanced-36-short-footer-v6"
QUIET_HOURLY_POLICY = "msk-day-quiet-balanced-8-short-footer-v7"
THEMED_HOURLY_POLICY = "msk-day-quiet-themed-8-short-footer-v8"
THEMED_START_DAY = "2026-12-27"
QUIET_CARD_COUNT = 8
QUIET_PLAIN_COUNT = 12
QUIET_START_DAY = "2026-12-27"
QUIET_HOURS = list(range(8,23))
MEDIUM_CARD_COUNT = 36
MEDIUM_PLAIN_COUNT = 24
MEDIUM_START_DAY = "2026-12-26"
HEAVY_CARD_COUNT = 48
HEAVY_PLAIN_COUNT = 12
HEAVY_START_DAY = "2026-12-25"
BALANCED_CARD_COUNT = 30
BALANCED_PLAIN_COUNT = 30
BALANCED_PER_CATEGORY = 15
OWNER_DAILY_LIMIT = 60  # owner decision 2026-12-22, new plans only
DEFAULT_PROFILE = {
    "publication_enabled": False, "allowed_hours": list(range(24)),
    "allowed_weekdays": list(range(7)), "min_per_hour": 1, "max_per_hour": 3,
    "daily_limit": OWNER_DAILY_LIMIT, "min_interval_seconds": 720, "planned_interval_seconds": 900,
    "max_lateness_seconds": 1200, "cta_percent": 10, "repeat_policy": "pause",
    "max_branded_cards_per_day": 15, "max_branded_videos_per_day": 5,
}


class ScheduleError(ValueError):
    """Fixed scheduler diagnostic."""


def profile_defaults():
    return copy.deepcopy(DEFAULT_PROFILE)


def day_night_policy(profile):
    return profile.get("hourly_policy") in (HOURLY_POLICY, BALANCED_HOURLY_POLICY, FOOTER_HOURLY_POLICY, HEAVY_FOOTER_HOURLY_POLICY, MEDIUM_FOOTER_HOURLY_POLICY, SHORT_FOOTER_HOURLY_POLICY, QUIET_HOURLY_POLICY, THEMED_HOURLY_POLICY)


def balanced_policy(profile):
    return profile.get("hourly_policy") in (BALANCED_HOURLY_POLICY, FOOTER_HOURLY_POLICY, HEAVY_FOOTER_HOURLY_POLICY, MEDIUM_FOOTER_HOURLY_POLICY, SHORT_FOOTER_HOURLY_POLICY, QUIET_HOURLY_POLICY, THEMED_HOURLY_POLICY)


def footer_policy(profile):
    return profile.get("hourly_policy") in (FOOTER_HOURLY_POLICY, HEAVY_FOOTER_HOURLY_POLICY, MEDIUM_FOOTER_HOURLY_POLICY, SHORT_FOOTER_HOURLY_POLICY, QUIET_HOURLY_POLICY, THEMED_HOURLY_POLICY)


def heavy_policy(profile):
    return profile.get("hourly_policy")==HEAVY_FOOTER_HOURLY_POLICY


def medium_policy(profile):
    return profile.get("hourly_policy") in (MEDIUM_FOOTER_HOURLY_POLICY, SHORT_FOOTER_HOURLY_POLICY)


def quiet_policy(profile):
    return profile.get("hourly_policy") in (QUIET_HOURLY_POLICY, THEMED_HOURLY_POLICY)

def themed_policy(profile):
    return profile.get("hourly_policy")==THEMED_HOURLY_POLICY

def live_quiet(at):
    """Night silence begins 26 Dec 23 Moscow time, independent of stored plan."""
    local=at.astimezone(MSK)
    day=local.date().isoformat()
    return (day=="2026-12-26" and local.hour==23) or (day>=QUIET_START_DAY and local.hour not in QUIET_HOURS)

def live_quiet_reservation(at):
    """Practical pre-CAS margin ahead of the strict 120s send cutoff.

    Multiple bounded GitHub requests do not have a combined deadline;
    a very slow CAS still fails closed before transport.
    """
    local=at.astimezone(MSK)
    return live_quiet(at) or (local.date().isoformat()>="2026-12-26"
                              and local.hour==22 and local.minute>=55)

def short_footer_policy(profile):
    return profile.get("hourly_policy") in (SHORT_FOOTER_HOURLY_POLICY, QUIET_HOURLY_POLICY, THEMED_HOURLY_POLICY)


def balanced_cards(profile):
    return QUIET_CARD_COUNT if quiet_policy(profile) else MEDIUM_CARD_COUNT if medium_policy(profile) else HEAVY_CARD_COUNT if heavy_policy(profile) else BALANCED_CARD_COUNT


def balanced_plain(profile):
    return QUIET_PLAIN_COUNT if quiet_policy(profile) else MEDIUM_PLAIN_COUNT if medium_policy(profile) else HEAVY_PLAIN_COUNT if heavy_policy(profile) else BALANCED_PLAIN_COUNT


def footer_flags(profile, seed, count):
    """Deterministic links every 10..15 planned slots, across plan boundaries."""
    if (not footer_policy(profile) or type(seed) is not int or not 0 <= seed < 2**63 or
            type(count) is not int or not 0 <= count <= OWNER_DAILY_LIMIT):
        raise ScheduleError("invalid footer plan")
    carry=profile.get("footer_carry")
    if type(carry) is not int or not 0 <= carry < 15:
        raise ScheduleError("invalid footer carry")
    rng=Random(seed ^ 0x464F4F544552)
    flags=[False]*count
    index=rng.randint(max(10,carry+1),15)-carry
    while index<=count:
        flags[index-1]=True
        index+=rng.randint(10,15)
    return flags


def footer_tail(event):
    """Count immutable planned slots after the previous footer (not sends)."""
    if not footer_policy(event["profile"]):
        return 0
    flags=[a["cta_planned"] for a in event["assignments"]]
    if flags!=footer_flags(event["profile"],event["seed"],len(flags)) or not any(flags):
        raise ScheduleError("invalid prior footer plan")
    return len(flags)-1-max(i for i,flag in enumerate(flags) if flag)


def validate_profile(profile):
    if type(profile) is not dict or set(profile) not in (
            set(DEFAULT_PROFILE), set(DEFAULT_PROFILE) | {"hourly_policy"},
            set(DEFAULT_PROFILE) | {"hourly_policy","footer_carry"}):
        raise ScheduleError("invalid scheduler profile")
    if footer_policy(profile):
        carry=profile.get("footer_carry")
        if type(carry) is not int or not 0<=carry<15:
            raise ScheduleError("invalid footer carry")
    elif "footer_carry" in profile:
        raise ScheduleError("footer carry requires its versioned policy")
    modern = "hourly_policy" in profile
    if modern and (not day_night_policy(profile) or
                   profile["min_per_hour"] != 1 or profile["max_per_hour"] != (2 if quiet_policy(profile) else 4) or
                   profile["daily_limit"] != (20 if quiet_policy(profile) else OWNER_DAILY_LIMIT) or
                   profile["planned_interval_seconds"] != 720 or profile["min_interval_seconds"] != 720):
        raise ScheduleError("invalid day/night policy")
    balanced = balanced_policy(profile)
    if balanced and (profile["allowed_hours"] != (QUIET_HOURS if quiet_policy(profile) else list(range(24))) or
                     profile["allowed_weekdays"] != list(range(7)) or
                     profile["max_branded_cards_per_day"] != balanced_cards(profile) or
                     profile["max_branded_videos_per_day"] != 0 or profile["cta_percent"] != 0):
        raise ScheduleError("invalid balanced picture/text profile")
    if profile["publication_enabled"] is not False or profile["repeat_policy"] != "pause":
        raise ScheduleError("offline profile only; cycle repetition requires approval")
    for key, maximum in (("allowed_hours", 23), ("allowed_weekdays", 6)):
        values = profile[key]
        if (type(values) is not list or any(type(x) is not int or not 0 <= x <= maximum for x in values)
                or values != sorted(set(values))):
            raise ScheduleError("invalid allowed window")
    for key, lo, hi in (("min_per_hour", 1, 3), ("max_per_hour", 1, 4 if modern else 3),
                        ("daily_limit", 0, 72), ("min_interval_seconds", 60, 86400),
                        ("planned_interval_seconds", 60, 86400), ("max_lateness_seconds", 0, 3600),
                        ("cta_percent", 0, 100), ("max_branded_cards_per_day", 0, balanced_cards(profile) if balanced else 15),
                        ("max_branded_videos_per_day", 0, 5)):
        value = profile[key]
        if type(value) is not int or not lo <= value <= hi:
            raise ScheduleError("scheduler profile limit invalid")
    if (profile["min_per_hour"] > profile["max_per_hour"]
            or profile["planned_interval_seconds"] < profile["min_interval_seconds"]):
        raise ScheduleError("inconsistent scheduler profile")


def validate_new_profile(profile):
    """New plans must obey the owner's ceiling; historical replay uses the
    original validated profile (up to 72) and must never rewrite history."""
    validate_profile(profile)
    if profile["daily_limit"] > OWNER_DAILY_LIMIT:
        raise ScheduleError("new profile exceeds owner daily limit")


def hourly_bounds(profile, hour):
    if quiet_policy(profile):
        return (1,2) if hour in QUIET_HOURS else (0,0)
    if day_night_policy(profile):
        return (2, 4) if 8 <= hour < 23 else (1, 2)
    return profile["min_per_hour"], profile["max_per_hour"]

def local_day(at):
    return at.astimezone(MSK).date().isoformat()


def local_hour(at):
    local = at.astimezone(MSK)
    return local.date().isoformat(), local.hour


def allowed(profile, at):
    local = at.astimezone(MSK)
    return local.weekday() in profile["allowed_weekdays"] and local.hour in profile["allowed_hours"]


def parse_at(value):
    # State validates canonical UTC timings before calling these projections.
    return datetime.fromisoformat(value[:-1] + "+00:00")


def confirmed_counts(current, at):
    """Conservative counts: charge every possible day/hour of confirmation interval.

    For legacy records without variant type, count against both branded quotas.
    For v2 results charge reservation through confirmation receipt inclusive.
    """
    day, hour = local_hour(at)
    totals = {"total": 0, "card": 0, "video": 0, "hour": 0}
    hour_start = at.astimezone(MSK).replace(minute=0, second=0, microsecond=0)
    hour_end = hour_start + timedelta(hours=1)
    for slot in current["plan_slots"]:
        if slot["status"] != "confirmed":
            continue
        attempt = slot["attempts"][-1]
        first, last = parse_at(attempt["reserved_at"]), parse_at(attempt["confirmed_at"])
        if local_day(first) <= day <= local_day(last):
            totals["total"] += 1
            kind = slot.get("assignment", {}).get("variant_type")
            if kind is None or kind == "card":
                totals["card"] += 1
            if kind is None or kind == "video":
                totals["video"] += 1
        if first < hour_end and last >= hour_start:
            totals["hour"] += 1
    return totals


def reservation_allowed(current, slot, at):
    profile = slot["profile"]
    validate_profile(profile)
    due = parse_at(slot["planned_at"])
    if (local_day(at) != slot["date"] or not allowed(profile, at)
            or not due <= at <= due + timedelta(seconds=profile["max_lateness_seconds"])):
        raise ScheduleError("slot outside scheduling window")
    if day_night_policy(profile) and local_hour(at) != local_hour(due):
        raise ScheduleError("slot must publish inside its Moscow hour")
    # Do not start close to a local hour/date boundary. A future real transport
    # must enforce a tighter end-to-end bound; actual receipt can still be later.
    local = at.astimezone(MSK)
    end_hour = local.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    if (end_hour - local).total_seconds() <= BOUNDARY_GUARD:
        raise ScheduleError("ambiguous hour or date boundary")
    if any(s["status"] in {"reserved", "unknown"} for s in current["plan_slots"]):
        raise ScheduleError("unresolved attempt blocks scheduler")
    for event in current["journal"]:
        if event["action"] == "reject":
            if event["reason"] in {"auth_invalid", "target_invalid"}:
                raise ScheduleError("system failure blocks scheduler")
            if event["reason"] == "rate_limited" and at < parse_at(event["retry_after"]):
                raise ScheduleError("publisher rate limited")
    if current["last_confirmed_at"] is not None:
        if at - parse_at(current["last_confirmed_at"]) < timedelta(seconds=profile["min_interval_seconds"]):
            raise ScheduleError("minimum interval not reached")
    counts = confirmed_counts(current, at)
    if counts["total"] >= profile["daily_limit"] or counts["hour"] >= hourly_bounds(profile, local_hour(at)[1])[1]:
        raise ScheduleError("publication quota reached")
    kind = slot["assignment"]["variant_type"]
    if (kind == "card" and counts["card"] >= profile["max_branded_cards_per_day"]
            or kind == "video" and counts["video"] >= profile["max_branded_videos_per_day"]
            or balanced_policy(profile) and kind == "plain" and
            counts["total"] - counts["card"] - counts["video"] >= balanced_plain(profile)):
        raise ScheduleError("branded media quota reached")
