"""TASK-004 deterministic and durable offline scheduler, injected store/client."""
from __future__ import annotations

import copy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import random
from uuid import UUID, uuid4, uuid5

from . import content, state, video_policy
from . import schedule_rules as rules
from .schedule_rules import ScheduleError, profile_defaults
from .service import PublisherService, PublishError, _verified, system_failure_blocked
from .telegram_client import Outcome, prepare_publication

VARIANT_FIELDS = frozenset({"variant_id", "post_id", "variant_type", "media", "media_sha256",
    "status", "editorial_approved", "rights_approved", "logo_approved",
    "duration_seconds", "audio_approved"})


def _digest(obj):
    return hashlib.sha256(json.dumps(obj, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _utc(value):
    if (not isinstance(value, datetime) or value.tzinfo is None
            or value.utcoffset() != timedelta(0)):
        raise ScheduleError("expected injected UTC time")
    return value.astimezone(timezone.utc)


def _ts(at):
    return _utc(at).isoformat().replace("+00:00", "Z")


def _uuid(value):
    try:
        parsed = UUID(value)
        if str(parsed) != value or parsed.version not in (4, 5):
            raise ValueError
        return value
    except (ValueError, TypeError, AttributeError):
        raise ScheduleError("invalid variant identity") from None


def _sha(value, length):
    if (not isinstance(value, str) or len(value) != length or value == "0" * length
            or any(c not in "0123456789abcdef" for c in value)):
        raise ScheduleError("invalid snapshot hash")
    return value


def validate_variants(variants, catalog):
    """Metadata contract only. Actual decode, rights proof and approval external."""
    if type(variants) is not list:
        raise ScheduleError("variant metadata must be a list")
    ids, post_ids, by_post = set(), {p["id"] for p in catalog["posts"]}, {}
    plain_ids = {_plain_id(post_id) for post_id in post_ids}
    for value in variants:
        if type(value) is not dict or set(value) != VARIANT_FIELDS:
            raise ScheduleError("invalid variant metadata fields")
        variant_id, post_id = _uuid(value["variant_id"]), _uuid(value["post_id"])
        if variant_id in ids or post_id not in post_ids or variant_id in post_ids or variant_id in plain_ids:
            raise ScheduleError("duplicate or orphan variant")
        ids.add(variant_id)
        kind = value["variant_type"]
        if kind not in ("card", "video") or value["status"] not in content.STATUSES:
            raise ScheduleError("invalid variant type or status")
        _sha(value["media_sha256"], 64)
        if not isinstance(value["media"], str):
            raise ScheduleError("invalid media path")
        for key in ("editorial_approved", "rights_approved", "logo_approved", "audio_approved"):
            if type(value[key]) is not bool:
                raise ScheduleError("invalid approval metadata")
        duration = value["duration_seconds"]
        if kind == "card":
            if duration is not None or value["audio_approved"]:
                raise ScheduleError("card cannot have video metadata")
        elif not video_policy.valid_duration(duration):
            # Bad duration is not eligible regardless of status.
            continue
        if (value["status"] != "approved" or not all(value[k] for k in (
                "editorial_approved", "rights_approved", "logo_approved"))
                or kind == "video" and not value["audio_approved"]):
            continue
        by_post.setdefault(post_id, []).append(value)
    return {key: sorted(items, key=lambda x: x["variant_id"]) for key, items in by_post.items()}


def _plain_id(post_id):
    return str(uuid5(UUID(post_id), "TASK-004/plain"))


# The 23 Dec 2026 production plan was already committed with captioned media.
# Its immutable digests must remain replayable; no later day accepts that format.
_LAST_CAPTIONED_PLAN_DAY = "2026-12-23"


def _materialize(post, variant, *, legacy_caption=False):
    if post["type"] != "text" or post["status"] != "approved":
        raise ScheduleError("scheduler requires an approved base text post")
    effective = copy.deepcopy(post)
    if variant is None:
        kind, variant_id = "plain", _plain_id(post["id"])
        variant_digest = _digest({"variant_id": variant_id, "post_id": post["id"], "variant_type": kind})
    else:
        kind, variant_id = variant["variant_type"], variant["variant_id"]
        effective["type"] = {"card": "photo", "video": "video"}[kind]
        effective["media"] = variant["media"]
        if not legacy_caption:
            # The quote is already on the editorially approved media. Keep the
            # original base post/ID/digest for deduplication; alter only delivery.
            effective.update(text="", author=None, cta_policy="never")
        variant_digest = _digest(variant)
    return {"schema_version": 1, "posts": [effective]}, kind, variant_id, variant_digest


def _assignment(post, variant, root, *, content_commit, cta, slot_id, due,
                legacy_caption=False, footer_mode=False, short_footer=False):
    effective, kind, variant_id, variant_digest = _materialize(post, variant,
                                                             legacy_caption=legacy_caption)
    if variant is not None and not legacy_caption and not footer_mode:
        cta = False
    prepared = prepare_publication(effective, root, post_id=post["id"], cta_planned=cta,
                                   footer_mode=footer_mode,short_footer=short_footer)
    if variant is not None and prepared.media_sha256 != variant["media_sha256"]:
        raise ScheduleError("media bytes do not match approved variant hash")
    return {
        "slot_id": slot_id, "planned_at": _ts(due), "post_id": post["id"],
        "content_commit": content_commit, "content_digest": prepared.digest,
        "base_digest": content.content_digest(post), "variant_id": variant_id,
        "variant_type": kind, "variant_digest": variant_digest,
        "media_sha256": prepared.media_sha256, "cta_planned": cta,
        "payload_digest": prepared.payload_digest,
    }


def _day_slots(current, profile, at, rng):
    """Deterministic count per hour; prune partial hour, spacing and quotas."""
    local = at.astimezone(rules.MSK)
    if local.weekday() not in profile["allowed_weekdays"]:
        return []
    counts = rules.confirmed_counts(current, at)
    remaining = max(0, profile["daily_limit"] - counts["total"])
    if rules.balanced_policy(profile):
        return _balanced_hour_slots(current, profile, at, rng, remaining)
    if profile.get("hourly_policy") == rules.HOURLY_POLICY:
        return _random_hour_slots(current, profile, at, rng, remaining)
    fixed = [rules.parse_at(s["planned_at"]) for s in current["plan_slots"]]
    result = []
    spacing = timedelta(seconds=profile["planned_interval_seconds"])
    for hour in profile["allowed_hours"]:
        count = rng.randint(profile["min_per_hour"], profile["max_per_hour"])
        start = local.replace(hour=hour, minute=0, second=0, microsecond=0)
        known = rules.confirmed_counts(current, start)["hour"]
        count = min(count, max(0, profile["max_per_hour"] - known))
        # Cron-aligned 2,7,...,57 minute positions; actual lateness checked later.
        selected = 0
        for minute in range(2, 58, 5):
            if selected >= count or len(result) >= remaining:
                break
            due = (start + timedelta(minutes=minute)).astimezone(timezone.utc)
            if due < at or any(abs(due - prev) < spacing for prev in fixed):
                continue
            result.append(due)
            fixed.append(due)
            selected += 1
    return result


def _random_hour_slots(current, profile, at, rng, remaining):
    """Draw counts first; trim random extras, never a full late hour to zero.
    15-minute windows with independent 0..3 minute offsets guarantee 12-minute
    planned spacing even across hours. Partial hours/content scarcity may prune.
    """
    local = at.astimezone(rules.MSK)
    groups = []
    for hour in profile["allowed_hours"]:
        start = local.replace(hour=hour, minute=0, second=0, microsecond=0)
        lo, hi = rules.hourly_bounds(profile, hour)
        known = rules.confirmed_counts(current, start)["hour"]
        candidates = [(start + timedelta(minutes=m+rng.randrange(4))).astimezone(timezone.utc)
                      for m in (2,17,32,47)]
        fixed = [rules.parse_at(s["planned_at"]) for s in current["plan_slots"]]
        candidates = [d for d in candidates if d >= at and all(abs(d-f) >= timedelta(seconds=720) for f in fixed)]
        minimum = min(len(candidates), max(0, lo-known))
        count = min(len(candidates), max(0, rng.randint(lo,hi)-known))
        rng.shuffle(candidates)
        groups.append([minimum, candidates[:count]])
    while sum(len(g[1]) for g in groups) > remaining:
        extras = [g for g in groups if len(g[1]) > g[0]]
        nonempty = [g for g in groups if g[1]]
        rng.choice(extras or nonempty)[1].pop()
    return sorted(d for _, slots in groups for d in slots)


def _balanced_hour_slots(current, profile, at, rng, remaining):
    """Versioned v2 distribution. Fit exactly the target if still feasible.

    Reuse the proven 15-minute windows and 0..3 minute offsets. Each hour
    contributes only its permitted number of remaining slots. A partial hour
    may offer less than its normal minimum; filling later feasible hours is
    allowed. If the full daily target cannot be reached, HOLD instead of
    silently creating a materially different plan.
    """
    local = at.astimezone(rules.MSK)
    fixed = [rules.parse_at(s["planned_at"]) for s in current["plan_slots"]]
    groups = []
    for hour in profile["allowed_hours"]:
        start = local.replace(hour=hour, minute=0, second=0, microsecond=0)
        lo, hi = rules.hourly_bounds(profile, hour)
        known = rules.confirmed_counts(current, start)["hour"]
        candidates = [(start + timedelta(minutes=m+rng.randrange(4))).astimezone(timezone.utc)
                      for m in (2,17,32,47)]
        candidates = [d for d in candidates if d >= at and
                      all(abs(d-f) >= timedelta(seconds=720) for f in fixed)]
        maximum = min(len(candidates), max(0, hi-known))
        minimum = min(maximum, max(0, lo-known))
        if rules.quiet_policy(profile) and minimum<max(0,lo-known):
            raise ScheduleError("quiet day needs every daytime hour; HOLD")
        rng.shuffle(candidates)
        groups.append([minimum, maximum, rng.randint(minimum,maximum), candidates])
    if not sum(g[0] for g in groups) <= remaining <= sum(g[1] for g in groups):
        raise ScheduleError("balanced daily slot target cannot be met; HOLD")
    count = sum(g[2] for g in groups)
    while count > remaining:
        rng.choice([g for g in groups if g[2] > g[0]])[2] -= 1
        count -= 1
    while count < remaining:
        rng.choice([g for g in groups if g[2] < g[1]])[2] += 1
        count += 1
    return sorted(d for _, _, n, candidates in groups for d in candidates[:n])


def _balanced_posts(posts, variants, due, rng, profile=None):
    """All approved card IDs are reserved for image posts, never plain."""
    profile=profile or {}
    card_count=rules.balanced_cards(profile)
    plain_per=rules.balanced_plain(profile)//2
    if len(due) != profile.get("daily_limit",rules.OWNER_DAILY_LIMIT):
        raise ScheduleError("balanced daily slot target cannot be met; HOLD")
    by_id = {p["id"]:p for p in posts}
    if (len(variants) != card_count
            or any(pid not in by_id or len(values) != 1 or values[0]["variant_type"] != "card"
                   for pid, values in variants.items())):
        raise ScheduleError("balanced day requires exact unique eligible cards; HOLD")
    cards = [by_id[pid] for pid in variants]
    if rules.themed_policy(profile):
        plain=[p for p in posts if p["id"] not in variants]
        if (len(plain)!=rules.balanced_plain(profile) or
                sum(bool(p["author"]) for p in cards)!=1 or
                sum(bool(p["author"]) for p in plain)!=1):
            raise ScheduleError("themed approved exact selection unavailable; HOLD")
        chosen=cards+plain
        rng.shuffle(chosen)
        return chosen,{pid: values[0] for pid,values in variants.items()}
    if sum(bool(p["author"]) for p in cards) != card_count//2:
        raise ScheduleError("balanced cards require equally attributed and original; HOLD")
    plain = []
    for attributed in (False,True):
        candidates = [p for p in posts if p["id"] not in variants and
                      bool(p["author"]) == attributed]
        if len(candidates) < plain_per:
            raise ScheduleError("insufficient unique standalone posts for equal ratio; HOLD")
        rng.shuffle(candidates)
        plain.extend(candidates[:plain_per])
    chosen = cards + plain
    rng.shuffle(chosen)
    return chosen, {pid: values[0] for pid, values in variants.items()}


def build_day_plan(current, catalog, variants, repo_root: Path, *, content_commit: str,
                   profile: dict, seed: int, at: datetime, run_id: str):
    """Return one candidate append; caller must verify CAS before using it."""
    state.validate_state(current)
    if current["schema_version"] != state.SCHEDULE_SCHEMA_VERSION:
        raise ScheduleError("explicit state upgrade required")
    at = _utc(at)
    day = rules.local_day(at)
    if any(e["action"] == "schedule_day" and e["date"] == day for e in current["journal"]):
        raise ScheduleError("day already planned; persisted assignment is authoritative")
    if system_failure_blocked(current) or any(
            s["status"] in {"reserved", "unknown"} for s in current["plan_slots"]):
        raise ScheduleError("unresolved or system failure")
    rules.validate_new_profile(profile)
    if type(seed) is not int or not 0 <= seed < 2**63:
        raise ScheduleError("invalid deterministic seed")
    _sha(content_commit, 40)
    content.validate_catalog(catalog, repo_root)
    eligible_variants = validate_variants(variants, catalog)
    rng = random.Random(seed)
    due = _day_slots(current, profile, at, rng)
    used = {s["post_id"] for s in current["plan_slots"] if s["cycle_id"] == current["cycle_id"]}
    posts = [p for p in catalog["posts"] if p["id"] not in used and p["status"] == "approved"
             and p["type"] == "text"]
    if rules.balanced_policy(profile):
        posts, selected = _balanced_posts(posts, eligible_variants, due, rng, profile)
    else:
        posts = posts[:len(due)]
        due = due[:len(posts)]
        # Select disjoint branded assignments only among already chosen posts.
        # Randomly order candidates and independently shuffle media-kind priority.
        counts = rules.confirmed_counts(current, at)
        caps = {"card": max(0, profile["max_branded_cards_per_day"] - counts["card"]),
                "video": max(0, profile["max_branded_videos_per_day"] - counts["video"])}
        selected = {}
        kinds = ["card", "video"]
        rng.shuffle(kinds)
        for kind in kinds:
            options = [p for p in posts if p["id"] not in selected
                       and content.utf16_units(content.render_text(p)) <= content.CAPTION_LIMIT
                       and any(v["variant_type"] == kind for v in eligible_variants.get(p["id"], []))]
            rng.shuffle(options)
            for post in options[:caps[kind]]:
                selected[post["id"]] = rng.choice([v for v in eligible_variants[post["id"]]
                                                  if v["variant_type"] == kind])
    assignments = []
    footer_mode=rules.footer_policy(profile)
    flags=rules.footer_flags(profile,seed,len(due)) if footer_mode else None
    for i, (post, planned_at) in enumerate(zip(posts, due)):
        cta = flags[i] if flags is not None else rng.randrange(100) < profile["cta_percent"]
        slot_id = str(uuid5(UUID(current["cycle_id"]), "TASK-004/" + _ts(planned_at)))
        assignments.append(_assignment(post, selected.get(post["id"]), repo_root,
                                       content_commit=content_commit, cta=cta,
                                       slot_id=slot_id, due=planned_at,footer_mode=footer_mode,short_footer=rules.short_footer_policy(profile)))
    return state.schedule_day(current, date=day, profile=profile, seed=seed,
                              assignments=assignments, at=_ts(at), run_id=run_id)


def _verify_assignment(slot, catalog, variants, repo_root, content_commit):
    """Reconstruct exact assignment from pinned metadata and prepared bytes."""
    assignment = slot["assignment"]
    if assignment["content_commit"] != content_commit:
        raise ScheduleError("wrong pinned commit")
    content.validate_catalog(catalog, repo_root)
    approved = validate_variants(variants, catalog)
    post = next((p for p in catalog["posts"] if p["id"] == assignment["post_id"]), None)
    if post is None:
        raise ScheduleError("scheduled post absent")
    variant = None
    if assignment["variant_type"] != "plain":
        variant = next((v for v in approved.get(post["id"], [])
                        if v["variant_id"] == assignment["variant_id"]), None)
        if variant is None:
            raise ScheduleError("scheduled variant no longer approved")
    due = rules.parse_at(slot["planned_at"])
    footer_mode=rules.footer_policy(slot["profile"])
    args = dict(content_commit=content_commit, cta=assignment["cta_planned"],
                slot_id=slot["slot_id"], due=due,footer_mode=footer_mode,short_footer=rules.short_footer_policy(slot["profile"]))
    actual = _assignment(post, variant, repo_root, **args)
    if actual == assignment:
        return _materialize(post, variant)[0]
    # Compatibility only for already-persisted historical plans, and only if
    # every field (including exact payload and media digests) matches the old
    # algorithm. Never rewrite a plan or relax the reservation check.
    if (variant is not None and not footer_mode and rules.local_day(due) <= _LAST_CAPTIONED_PLAN_DAY
            and _assignment(post, variant, repo_root, **args, legacy_caption=True) == assignment):
        return _materialize(post, variant, legacy_caption=True)[0]
    raise ScheduleError("scheduled payload or metadata changed")


@dataclass(frozen=True)
class TickResult:
    status: str
    outcome: Outcome | None = None


class Scheduler:
    """Offline orchestrator; injected local store and mock client only.

    No CLI, cron, network implementation, live enable switch or active config.
    """
    def __init__(self, *, store, client, clock,live_quiet=False):
        self._store, self._client, self._clock = store, client, clock
        self._live_quiet=live_quiet

    def _read(self):
        return _verified(self._store.read())

    def _commit(self, snapshot, candidate):
        saved = _verified(self._store.compare_and_swap(snapshot.sha, candidate), state.encode_state(candidate))
        if saved.sha == snapshot.sha:
            raise ScheduleError("state CAS did not advance")
        return saved

    def plan_day(self, catalog, variants, repo_root, *, content_commit, profile, seed, run_id):
        """Persist a single daily plan; existing day wins unchanged on restart."""
        try:
            snapshot = self._read()
            now = _utc(self._clock())
            if snapshot.state["schema_version"] != state.SCHEDULE_SCHEMA_VERSION:
                raise ScheduleError("explicit state upgrade required")
            if any(e["action"] == "schedule_day" and e["date"] == rules.local_day(now)
                   for e in snapshot.state["journal"]):
                return snapshot
            candidate = build_day_plan(snapshot.state, catalog, variants, repo_root,
                                       content_commit=content_commit, profile=profile,
                                       seed=seed, at=now, run_id=run_id)
            return self._commit(snapshot, candidate)
        except Exception:
            raise ScheduleError("day plan not verified; no publication") from None

    def tick(self, catalog, variants, repo_root, *, content_commit, run_id, expire_limit=None):
        """At most one send. No automatic cycle, plan regeneration or catch-up."""
        try:
            snapshot = self._read()
            now = _utc(self._clock())
            if snapshot.state["schema_version"] != state.SCHEDULE_SCHEMA_VERSION:
                raise ScheduleError("explicit state upgrade required")
            current = snapshot.state
            if self._live_quiet and rules.live_quiet(now):
                return TickResult("idle")
            if system_failure_blocked(current) or any(s["status"] in {"reserved", "unknown"}
                                                      for s in current["plan_slots"]):
                return TickResult("blocked")
            # Expire obsolete slots, never reassign their post IDs. If several
            # slots are due, newest wins; older ones are skipped, not caught up.
            pending = [s for s in current["plan_slots"]
                       if s["cycle_id"] == current["cycle_id"]
                       and s["status"] in {"planned", "rejected"} and "assignment" in s
                       and rules.parse_at(s["planned_at"]) <= now]
            timely = [s for s in pending if s["date"] == rules.local_day(now)
                      and (current["last_confirmed_at"] is None or rules.parse_at(s["planned_at"]) > rules.parse_at(current["last_confirmed_at"]))
                      and (not rules.day_night_policy(s["profile"]) or rules.local_hour(rules.parse_at(s["planned_at"])) == rules.local_hour(now))
                      and now <= rules.parse_at(s["planned_at"]) +
                      timedelta(seconds=s["profile"]["max_lateness_seconds"])]
            newest = max(timely, key=lambda s: s["planned_at"]) if timely else None
            obsolete = [s for s in pending if newest is None or s["slot_id"] != newest["slot_id"]]
            for slot in sorted(obsolete,key=lambda s:s["planned_at"])[:expire_limit]:
                candidate = state.expire_slot(snapshot.state, slot_id=slot["slot_id"],
                                              at=_ts(now), run_id=run_id)
                snapshot = self._commit(snapshot, candidate)
            if newest is None:
                return TickResult("idle")
            if newest["status"] == "rejected":
                previous = newest["attempts"][-1]
                if previous["reason"] not in state.RETRYABLE or len(newest["attempts"]) >= state.MAX_ATTEMPTS:
                    candidate = state.expire_slot(snapshot.state, slot_id=newest["slot_id"],
                                                  at=_ts(now), run_id=run_id)
                    self._commit(snapshot, candidate)
                    return TickResult("idle")
                if previous["retry_after"] is None or now < rules.parse_at(previous["retry_after"]):
                    return TickResult("deferred")
            try:
                rules.reservation_allowed(snapshot.state, newest, now)
            except ScheduleError:
                return TickResult("deferred")
            if self._live_quiet and rules.live_quiet_reservation(_utc(self._clock())):
                return TickResult("deferred")
            effective = _verify_assignment(newest, catalog, variants, repo_root, content_commit)
            a = newest["assignment"]
            service = PublisherService(store=self._store, client=self._client, clock=self._clock,live_quiet=self._live_quiet)
            outcome = service.send_once(effective, repo_root, slot_id=newest["slot_id"],
                                        attempt_id=str(uuid4()), post_id=a["post_id"],
                                        content_commit=a["content_commit"], run_id=run_id,
                                        cta_planned=a["cta_planned"], schedule_assignment=a)
            return TickResult(outcome.status, outcome)
        except Exception:
            raise ScheduleError("tick stopped; no automatic retry") from None
