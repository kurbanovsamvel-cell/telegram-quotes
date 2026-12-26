"""Offline publication state machine. No network, publisher, or implicit clock.

The append-only event journal is authoritative; derived fields are replayed and
checked, including at the persistence boundary. Nothing here submits messages.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import copy
import json
from pathlib import Path
import re
from uuid import UUID
from zoneinfo import ZoneInfo

from .content import content_digest, validate_catalog

from . import schedule_rules as rules

SCHEMA_VERSION = 1
SCHEDULE_SCHEMA_VERSION = 2
MAX_ATTEMPTS = 3  # proposed conservative bound; production policy not activated
MSK = ZoneInfo("Europe/Moscow")
HEX40 = re.compile(r"[0-9a-f]{40}")
HEX64 = re.compile(r"[0-9a-f]{64}")
UTC_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z", re.ASCII)
UNKNOWN_REASONS = frozenset({"timeout", "connection_lost", "ambiguous_response", "persistence_unconfirmed"})
REJECTION_REASONS = frozenset({"rate_limited", "temporary_rejected", "media_invalid", "auth_invalid", "target_invalid", "permanent_rejected"})
RETRYABLE = frozenset({"rate_limited", "temporary_rejected", "owner_verified_not_delivered"})
QUARANTINE_REASONS = frozenset({"media_invalid", "content_invalid", "permanent_rejected"})
COMMON = frozenset({"revision", "action", "at", "cycle_id", "run_id"})
ACTION_FIELDS = {
    "plan": {"slot_id", "planned_at"},
    "upgrade_schedule": {"owner_approved"},
    "schedule_day": {"date", "profile", "seed", "assignments"},
    "reserve_scheduled": {"slot_id", "attempt_id", "post_id", "content_commit", "content_digest", "assignment"},
    "reserve": {"slot_id", "attempt_id", "post_id", "content_commit", "content_digest"},
    "confirm": {"slot_id", "attempt_id", "message_id", "confirmed_at"},
    "reject": {"slot_id", "attempt_id", "reason", "retry_after"},
    "unknown": {"slot_id", "attempt_id", "reason"},
    "reconcile_confirmed": {"slot_id", "attempt_id", "message_id", "confirmed_at", "owner_approved"},
    "reconcile_rejected": {"slot_id", "attempt_id", "retry_after", "owner_approved"},
    "expire": {"slot_id"},
    "quarantine": {"slot_id", "post_id", "content_commit", "content_digest", "reason"},
    "new_cycle": {"owner_approved"},
}
ROOT_FIELDS = frozenset({"schema_version", "initial_cycle_id", "cycle_id", "revision",
                         "plan_slots", "journal", "confirmed_ids", "last_confirmed_at", "daily_counts_msk"})


class StateError(ValueError):
    """Invalid/corrupt state or illegal transition; fail closed, no raw values."""


def _fail(reason: str):
    raise StateError(reason)


def _uuid(value):
    if not isinstance(value, str):
        _fail("invalid UUID")
    try:
        parsed = UUID(value)
    except ValueError:
        _fail("invalid UUID")
    if str(parsed) != value or parsed.version not in (4, 5):
        _fail("expected canonical UUIDv4/v5")
    return value


def _sha(value, pattern):
    if not isinstance(value, str) or not pattern.fullmatch(value) or set(value) == {"0"}:
        _fail("invalid pinned hash")
    return value


def _at(value):
    if not isinstance(value, str) or not UTC_TIME.fullmatch(value):
        _fail("timestamp must be UTC ISO-8601 ending in Z")
    try:
        return datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError:
        _fail("invalid UTC timestamp")


def _utc(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _enum(value, allowed):
    if not isinstance(value, str) or value not in allowed:
        _fail("unsupported reason/status")
    return value


def _json(value) -> bytes:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                          allow_nan=False).encode("utf-8")
    except (ValueError, TypeError, UnicodeError, RecursionError):
        _fail("invalid state JSON value")


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            _fail("duplicate state JSON key")
        result[key] = value
    return result


def _constant(_value):
    _fail("non-finite state JSON number")


def decode_state(raw: bytes) -> dict:
    try:
        state = json.loads(raw.decode("utf-8"), object_pairs_hook=_object, parse_constant=_constant)
    except StateError:
        raise
    except (ValueError, UnicodeError, RecursionError):
        _fail("invalid state JSON")
    validate_state(state)
    return state


def encode_state(state: dict) -> bytes:
    validate_state(state)
    return _json(state) + b"\n"


def initial_state(cycle_id: str) -> dict:
    """Create a fresh in-memory genesis only by explicit call; never repair state."""
    _uuid(cycle_id)
    return {"schema_version": SCHEMA_VERSION, "initial_cycle_id": cycle_id,
            "cycle_id": cycle_id, "revision": 0, "plan_slots": [], "journal": [],
            "confirmed_ids": [], "last_confirmed_at": None, "daily_counts_msk": {}}


def _slot(state, slot_id):
    _uuid(slot_id)
    for slot in state["plan_slots"]:
        if slot["slot_id"] == slot_id and slot["cycle_id"] == state["cycle_id"]:
            return slot
    _fail("slot missing in active cycle")


def _blocked(state):
    return any(slot["status"] in {"reserved", "unknown"} for slot in state["plan_slots"])


def _pin(event):
    return {"post_id": _uuid(event["post_id"]),
            "content_commit": _sha(event["content_commit"], HEX40),
            "content_digest": _sha(event["content_digest"], HEX64)}


def _set_pin(state, slot, event):
    pin = _pin(event)
    if slot["post_id"] is not None:
        if any(slot[key] != value for key, value in pin.items()):
            _fail("cannot replace pinned content on existing slot")
    elif any(other["cycle_id"] == state["cycle_id"] and other["post_id"] == pin["post_id"]
             for other in state["plan_slots"] if other is not slot):
        _fail("post ID already assigned in cycle")
    slot.update(pin)
    return pin


def _attempt(slot, attempt_id, statuses):
    _uuid(attempt_id)
    if slot["status"] not in statuses or not slot["attempts"]:
        _fail("attempt is not in required state")
    attempt = slot["attempts"][-1]
    if attempt["attempt_id"] != attempt_id or attempt["status"] != slot["status"]:
        _fail("attempt ID/status mismatch")
    return attempt


def _refresh(state):
    confirmed_ids, counts, latest = [], {}, None
    for slot in state["plan_slots"]:
        if slot["status"] != "confirmed":
            continue
        actual = _at(slot["attempts"][-1]["confirmed_at"])
        try:
            day = actual.astimezone(MSK).date().isoformat()
        except OverflowError:
            _fail("confirmation timestamp outside MSK representable range")
        counts[day] = counts.get(day, 0) + 1
        latest = actual if latest is None else max(latest, actual)
        if slot["cycle_id"] == state["cycle_id"]:
            confirmed_ids.append(slot["post_id"])
    state["confirmed_ids"] = sorted(confirmed_ids)
    state["daily_counts_msk"] = counts
    state["last_confirmed_at"] = None if latest is None else _utc(latest)


ASSIGNMENT_FIELDS = frozenset({"slot_id", "planned_at", "post_id", "content_commit",
    "content_digest", "base_digest", "variant_id", "variant_type", "variant_digest",
    "media_sha256", "cta_planned", "payload_digest"})


def _apply_schedule_day(state, event, at, cycle_id):
    profile = event["profile"]
    try:
        rules.validate_profile(profile)
    except rules.ScheduleError:
        _fail("invalid scheduler profile")
    if (_blocked(state) or event["date"] != rules.local_day(at)
            or type(event["seed"]) is not int or not 0 <= event["seed"] < 2**63
            or any(e["action"] == "schedule_day" and e["date"] == event["date"]
                   for e in state["journal"])):
        _fail("invalid or already persisted schedule day")
    assignments = event["assignments"]
    if type(assignments) is not list or len(assignments) > profile["daily_limit"]:
        _fail("invalid day schedule size")
    # Plan within remaining daily quotas, including previously confirmed v1 slots.
    counts = rules.confirmed_counts(state, at)
    if len(assignments) + counts["total"] > profile["daily_limit"]:
        _fail("daily plan exceeds remaining quota")
    post_ids = {slot["post_id"] for slot in state["plan_slots"] if slot["cycle_id"] == cycle_id}
    slot_ids = {slot["slot_id"] for slot in state["plan_slots"]}
    times = {_at(slot["planned_at"]) for slot in state["plan_slots"]}
    hours = {}
    variant_ids = set()
    kinds = {"card": counts["card"], "video": counts["video"]}
    previous = None
    for assignment in assignments:
        if type(assignment) is not dict or set(assignment) != ASSIGNMENT_FIELDS:
            _fail("invalid scheduled assignment")
        slot_id = _uuid(assignment["slot_id"])
        post_id = _uuid(assignment["post_id"])
        variant_id = _uuid(assignment["variant_id"])
        if variant_id in variant_ids:
            _fail("duplicate scheduled variant ID")
        variant_ids.add(variant_id)
        _pin(assignment)
        for key in ("base_digest", "variant_digest", "payload_digest"):
            _sha(assignment[key], HEX64)
        kind = _enum(assignment["variant_type"], {"plain", "card", "video"})
        if kind == "plain":
            if assignment["media_sha256"] is not None:
                _fail("plain variant has media")
        else:
            _sha(assignment["media_sha256"], HEX64)
            kinds[kind] += 1
        if type(assignment["cta_planned"]) is not bool:
            _fail("invalid scheduled CTA")
        due = _at(assignment["planned_at"])
        if (due < at or rules.local_day(due) != event["date"] or not rules.allowed(profile, due)
                or slot_id in slot_ids or post_id in post_ids or due in times
                or any(abs(due - other) < timedelta(seconds=profile["planned_interval_seconds"])
                       for other in times)
                or previous is not None and due - previous < timedelta(seconds=profile["planned_interval_seconds"])):
            _fail("invalid, duplicate or overlapping planned slot")
        hour = rules.local_hour(due)
        hours[hour] = hours.get(hour, 0) + 1
        if hours[hour] + rules.confirmed_counts(state, due)["hour"] > rules.hourly_bounds(profile, hour[1])[1]:
            _fail("hourly plan exceeds quota")
        if (kinds["card"] > profile["max_branded_cards_per_day"]
                and kind == "card" or kinds["video"] > profile["max_branded_videos_per_day"]
                and kind == "video"):
            _fail("branded day plan exceeds quota")
        previous = due
        post_ids.add(post_id)
        slot_ids.add(slot_id)
        times.add(due)
        state["plan_slots"].append({"slot_id": slot_id, "cycle_id": cycle_id,
            "planned_at": assignment["planned_at"], "status": "planned",
            **_pin(assignment), "attempts": [], "assignment": copy.deepcopy(assignment),
            "date": event["date"], "profile": copy.deepcopy(profile)})

    if rules.balanced_policy(profile):
        if rules.quiet_policy(profile) and (event["date"]<rules.QUIET_START_DAY or any(hours.get((event["date"],h),0) not in (1,2) for h in rules.QUIET_HOURS)):
            _fail("invalid quiet day distribution")
        if rules.medium_policy(profile) and event["date"]<rules.MEDIUM_START_DAY:
            _fail("card-medium policy not yet effective")
        if rules.heavy_policy(profile) and event["date"]<rules.HEAVY_START_DAY:
            _fail("card-heavy policy not yet effective")
        # The immutable distribution is part of the v2 profile contract, not
        # merely a planning hint. Historical profiles retain their old caps.
        if (len(assignments) != profile["daily_limit"]
                or kinds["card"] - counts["card"] != rules.balanced_cards(profile)
                or kinds["video"] - counts["video"] != 0):
            _fail("balanced plan requires exact versioned card and plain counts")
        flags=[a["cta_planned"] for a in assignments]
        if rules.footer_policy(profile):
            if flags!=rules.footer_flags(profile,event["seed"],len(assignments)):
                _fail("invalid planned footer intervals")
            previous=next((e for e in reversed(state["journal"]) if e["action"]=="schedule_day"),None)
            # Compact checkpoints retain only the pilot + current day; their
            # carry is derived and checked by regular_checkpoint at rollover.
            if (previous is not None and rules.footer_policy(previous["profile"])
                    and profile["footer_carry"]!=rules.footer_tail(previous)):
                _fail("inconsistent footer carry")
        elif any(flags):
            _fail("legacy balanced plan cannot include footer")


def upgrade_schedule(state, *, owner_approved, at, run_id):
    """Explicit append-only upgrade; no automatic migration or reset."""
    return _append(state, "upgrade_schedule", at, run_id, owner_approved=owner_approved)


def schedule_day(state, *, date, profile, seed, assignments, at, run_id):
    return _append(state, "schedule_day", at, run_id, date=date, profile=profile,
                   seed=seed, assignments=assignments)


def reserve_scheduled(state, *, assignment, slot_id, attempt_id, at, run_id):
    return _append(state, "reserve_scheduled", at, run_id, slot_id=slot_id,
                   attempt_id=attempt_id, **_pin(assignment), assignment=assignment)


def _apply(state, event):
    if not isinstance(event, dict) or not isinstance(event.get("action"), str):
        _fail("invalid event")
    action = event["action"]
    if action not in ACTION_FIELDS or set(event) != COMMON | ACTION_FIELDS[action]:
        _fail("unsupported event or event fields")
    if type(event["revision"]) is not int or event["revision"] != state["revision"] + 1:
        _fail("non-monotonic event revision")
    at = _at(event["at"])
    if state["journal"] and at < _at(state["journal"][-1]["at"]):
        _fail("event time went backwards")
    _uuid(event["run_id"])
    cycle_id = _uuid(event["cycle_id"])
    if action != "new_cycle" and cycle_id != state["cycle_id"]:
        _fail("event on inactive cycle")
    if action.startswith("reconcile_") or action in {"new_cycle", "upgrade_schedule"}:
        if event["owner_approved"] is not True:
            _fail("explicit owner approval required")

    if action == "upgrade_schedule":
        if state["schema_version"] != SCHEMA_VERSION or _blocked(state) or any(
                slot["status"] in {"planned", "rejected"} for slot in state["plan_slots"]):
            _fail("upgrade requires closed v1 slots and explicit approval")
        state["schema_version"] = SCHEDULE_SCHEMA_VERSION
    elif action == "schedule_day":
        if state["schema_version"] != SCHEDULE_SCHEMA_VERSION:
            _fail("scheduler state upgrade required")
        _apply_schedule_day(state, event, at, cycle_id)
    elif action == "new_cycle":
        if _blocked(state) or any(slot["status"] in {"planned", "rejected"}
                                  for slot in state["plan_slots"]
                                  if slot["cycle_id"] == state["cycle_id"]):
            _fail("cycle has unresolved or nonterminal slots")
        used_cycles = {state["initial_cycle_id"]} | {e["cycle_id"] for e in state["journal"]}
        if cycle_id in used_cycles:
            _fail("cycle ID already used")
        state["cycle_id"] = cycle_id
    elif action == "plan":
        if state["schema_version"] != SCHEMA_VERSION:
            _fail("legacy planning disabled in v2")
        slot_id = _uuid(event["slot_id"])
        planned_at = _at(event["planned_at"])
        if planned_at < at:
            _fail("cannot create a past plan slot")
        if any(slot["slot_id"] == slot_id for slot in state["plan_slots"]):
            _fail("slot ID already used")
        if any(_at(slot["planned_at"]) == planned_at for slot in state["plan_slots"]):
            _fail("plan timestamp already used")
        state["plan_slots"].append({"slot_id": slot_id, "cycle_id": cycle_id,
                                    "planned_at": event["planned_at"], "status": "planned",
                                    "post_id": None, "content_commit": None, "content_digest": None,
                                    "attempts": []})
    else:
        slot = _slot(state, event["slot_id"])
        if action in {"reserve", "reserve_scheduled"}:
            scheduled = state["schema_version"] == SCHEDULE_SCHEMA_VERSION
            if scheduled != (action == "reserve_scheduled"):
                _fail("reservation requires matching schema")
            if scheduled:
                if ("assignment" not in slot or _json(event["assignment"]) != _json(slot["assignment"])):
                    _fail("cannot replace scheduled assignment")
                try:
                    rules.reservation_allowed(state, slot, at)
                except rules.ScheduleError:
                    _fail("scheduled reservation outside safe profile")
            if _blocked(state):
                _fail("unresolved reservation/unknown blocks all new reservations")
            if at < _at(slot["planned_at"]) or slot["status"] not in {"planned", "rejected"}:
                _fail("slot not eligible for reservation")
            if len(slot["attempts"]) >= MAX_ATTEMPTS:
                _fail("maximum attempts reached")
            if slot["status"] == "rejected":
                previous = slot["attempts"][-1]
                if previous["reason"] not in RETRYABLE or previous["retry_after"] is None:
                    _fail("rejection does not permit retry")
                if at < _at(previous["retry_after"]):
                    _fail("retry_after not reached")
            attempt_id = _uuid(event["attempt_id"])
            if any(a["attempt_id"] == attempt_id for s in state["plan_slots"] for a in s["attempts"]):
                _fail("attempt ID already used")
            pin = _set_pin(state, slot, event)
            slot["attempts"].append({**pin, "attempt_id": attempt_id, "reserved_at": event["at"],
                                     "status": "reserved", "resolved_at": None, "message_id": None,
                                     "confirmed_at": None, "reason": None, "retry_after": None,
                                     "resolution": None})
            if scheduled:
                slot["attempts"][-1]["assignment"] = copy.deepcopy(slot["assignment"])
            slot["status"] = "reserved"
        elif action in {"confirm", "reconcile_confirmed"}:
            manual = action == "reconcile_confirmed"
            attempt = _attempt(slot, event["attempt_id"], {"reserved", "unknown"} if manual else {"reserved"})
            actual = _at(event["confirmed_at"])
            if not _at(attempt["reserved_at"]) <= actual <= at:
                _fail("confirmation time outside reservation and event")
            message = event["message_id"]
            if type(message) is not int or not 0 < message <= 2**63 - 1:
                _fail("confirmation requires positive message_id")
            if any(a["message_id"] == message for s in state["plan_slots"] for a in s["attempts"]):
                _fail("message_id already confirmed")
            attempt.update(status="confirmed", resolved_at=event["at"], message_id=message,
                           confirmed_at=event["confirmed_at"], reason=None, retry_after=None,
                           resolution="owner_reconciled" if manual else "api_confirmed")
            slot["status"] = "confirmed"
        elif action in {"reject", "reconcile_rejected"}:
            manual = action == "reconcile_rejected"
            attempt = _attempt(slot, event["attempt_id"], {"reserved", "unknown"} if manual else {"reserved"})
            reason = "owner_verified_not_delivered" if manual else _enum(event["reason"], REJECTION_REASONS)
            retry = event["retry_after"]
            if retry is not None:
                if reason not in RETRYABLE or _at(retry) <= at:
                    _fail("invalid retry_after for rejection")
            elif reason in {"rate_limited", "temporary_rejected"}:
                _fail("retryable rejection requires retry_after")
            attempt.update(status="rejected", resolved_at=event["at"], reason=reason,
                           retry_after=retry, resolution="owner_reconciled" if manual else "api_rejected")
            slot["status"] = "rejected"
        elif action == "unknown":
            attempt = _attempt(slot, event["attempt_id"], {"reserved"})
            attempt.update(status="unknown", reason=_enum(event["reason"], UNKNOWN_REASONS))
            slot["status"] = "unknown"
        elif action == "expire":
            if slot["status"] not in {"planned", "rejected"} or at < _at(slot["planned_at"]):
                _fail("cannot expire an active/unknown/terminal or future slot")
            slot["status"] = "expired"
        elif action == "quarantine":
            if slot["status"] not in {"planned", "rejected"}:
                _fail("cannot quarantine an active/unknown/terminal slot")
            _set_pin(state, slot, event)
            _enum(event["reason"], QUARANTINE_REASONS)
            slot["status"] = "quarantined"
    state["journal"].append(copy.deepcopy(event))
    state["revision"] = event["revision"]
    _refresh(state)


def validate_state(state) -> None:
    if not isinstance(state, dict) or set(state) != ROOT_FIELDS:
        _fail("invalid state root fields")
    if type(state["schema_version"]) is not int or state["schema_version"] not in (SCHEMA_VERSION, SCHEDULE_SCHEMA_VERSION):
        _fail("unsupported state schema_version")
    if type(state["revision"]) is not int or not isinstance(state["journal"], list):
        _fail("invalid revision/journal")
    replay = initial_state(state["initial_cycle_id"])
    for event in state["journal"]:
        _apply(replay, event)
    # Compare canonical JSON, not Python equality (bool == int).
    if _json(state) != _json(replay):
        _fail("state projection does not match append-only journal")


def validate_transition(current: dict, candidate: dict) -> None:
    """CAS boundary: exactly one legal append, never replace/rewrite history."""
    validate_state(current)
    validate_state(candidate)
    if (candidate["initial_cycle_id"] != current["initial_cycle_id"]
            or candidate["revision"] != current["revision"] + 1
            or _json(candidate["journal"][:-1]) != _json(current["journal"])):
        _fail("candidate is not exactly one legal journal append")


def _append(state, action, at, run_id, *, new_cycle_id=None, **fields):
    validate_state(state)
    new = copy.deepcopy(state)
    event = {"revision": state["revision"] + 1, "action": action, "at": at,
             "run_id": run_id, "cycle_id": state["cycle_id"] if new_cycle_id is None else new_cycle_id,
             **fields}
    _apply(new, event)
    return new


def plan_slot(state, *, slot_id, planned_at, at, run_id):
    return _append(state, "plan", at, run_id, slot_id=slot_id, planned_at=planned_at)


def eligible_catalog_posts(state, catalog: dict, repo_root: Path):
    """Pure selection from approved catalog by stable IDs; blocked is not noop."""
    validate_state(state)
    validate_catalog(catalog, repo_root)
    if _blocked(state):
        _fail("unresolved reservation/unknown blocks selection")
    assigned = {slot["post_id"] for slot in state["plan_slots"]
                if slot["cycle_id"] == state["cycle_id"]}
    return [post for post in catalog["posts"] if post["status"] == "approved" and post["id"] not in assigned]


def reserve_catalog_post(state, catalog: dict, repo_root: Path, *, slot_id, attempt_id,
                         post_id, content_commit, at, run_id):
    """Prepare reservation candidate; it is NOT durable until CAS succeeds.

    Catalog is supplied from an already pinned checkout; future integration must
    verify that content_commit identifies its exact immutable snapshot.
    """
    validate_state(state)
    validate_catalog(catalog, repo_root)
    post = next((p for p in catalog["posts"] if p["id"] == post_id and p["status"] == "approved"), None)
    if post is None:
        _fail("post is not approved in the supplied snapshot")
    return _append(state, "reserve", at, run_id, slot_id=slot_id, attempt_id=attempt_id,
                   post_id=post_id, content_commit=content_commit, content_digest=content_digest(post))


def confirm(state, *, slot_id, attempt_id, message_id, confirmed_at, at, run_id):
    return _append(state, "confirm", at, run_id, slot_id=slot_id, attempt_id=attempt_id,
                   message_id=message_id, confirmed_at=confirmed_at)


def reject(state, *, slot_id, attempt_id, reason, retry_after, at, run_id):
    """Call only when external rejection is explicit and proven by future adapter."""
    return _append(state, "reject", at, run_id, slot_id=slot_id, attempt_id=attempt_id,
                   reason=reason, retry_after=retry_after)


def mark_unknown(state, *, slot_id, attempt_id, reason, at, run_id):
    return _append(state, "unknown", at, run_id, slot_id=slot_id, attempt_id=attempt_id, reason=reason)


def reconcile_confirmed(state, *, slot_id, attempt_id, message_id, confirmed_at, owner_approved, at, run_id):
    """Manual-only proposal. Future integration must authenticate owner and proof."""
    return _append(state, "reconcile_confirmed", at, run_id, slot_id=slot_id, attempt_id=attempt_id,
                   message_id=message_id, confirmed_at=confirmed_at, owner_approved=owner_approved)


def reconcile_rejected(state, *, slot_id, attempt_id, retry_after, owner_approved, at, run_id):
    """Manual-only proposal after owner proves no delivery; no automatic recovery."""
    return _append(state, "reconcile_rejected", at, run_id, slot_id=slot_id, attempt_id=attempt_id,
                   retry_after=retry_after, owner_approved=owner_approved)


def expire_slot(state, *, slot_id, at, run_id):
    return _append(state, "expire", at, run_id, slot_id=slot_id)


def quarantine_post(state, *, slot_id, post_id, content_commit, content_digest, reason, at, run_id):
    return _append(state, "quarantine", at, run_id, slot_id=slot_id, post_id=post_id,
                   content_commit=content_commit, content_digest=content_digest, reason=reason)


def start_new_cycle(state, *, cycle_id, owner_approved, at, run_id):
    """Explicit manual proposal; automated repeat policy deliberately absent."""
    return _append(state, "new_cycle", at, run_id, new_cycle_id=cycle_id, owner_approved=owner_approved)
