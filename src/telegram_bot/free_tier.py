"""TASK-013A: offline zero-cost capacity/admission contract.

No credentials, provider client, billing changes, scheduling, deletion or
publication. A fixture verdict is not authorization, measured provider usage,
or a replacement for durable CAS/receipt recovery.
"""
from __future__ import annotations

from dataclasses import dataclass, fields
from datetime import datetime, timedelta

GB = 1_000_000_000
MB = 1_000_000
CU_HOUR = 3_600_000  # milli-CU * seconds
# Documented Neon Free allowances checked 2026-12-22; reverify at deployment.
MAX_BUNDLE_BYTES = 32 * MB
MAX_METADATA_BYTES_PER_TICK = 250_000
RETENTION_DAYS = 7
MAX_EVIDENCE_AGE = timedelta(minutes=15)
PROPOSED_CU_MILLI = 250
WAKE_SECONDS = 360  # 60 s bounded DB activity + five-minute idle tail
FIXTURE_ONLY = True


class BudgetError(ValueError):
    """Fixed diagnostic without input values or sensitive information."""


def _integer(value, low=0, high=10**15):
    if type(value) is not int or not low <= value <= high:
        raise BudgetError("invalid bounded allocation")
    return value


def _utc(value):
    if type(value) is not datetime or value.utcoffset() != timedelta(0):
        raise BudgetError("invalid UTC evidence time")
    return value


@dataclass(frozen=True)
class Units:
    """Continuous bytes and billing-period cumulative milli-CU-seconds/egress."""
    database_bytes: int = 0
    object_bytes: int = 0
    egress_bytes: int = 0
    compute_mcu_seconds: int = 0

    def __post_init__(self):
        for f in fields(self):
            _integer(getattr(self, f.name))

    def plus(self, other):
        if type(other) is not Units:
            raise BudgetError("invalid allocation vector")
        return Units(*(getattr(self, f.name) + getattr(other, f.name)
                       for f in fields(self)))

    def over(self, limit):
        if type(limit) is not Units:
            raise BudgetError("invalid allocation limit")
        return tuple(f.name for f in fields(self)
                     if getattr(self, f.name) > getattr(limit, f.name))


FREE_LIMIT = Units(GB, 5*GB, 5*GB, 100*CU_HOUR)
# Reserve a fifth of every published quota for uncertainty; no automatic upgrade.
SOFT_LIMIT = Units(800*MB, 4*GB, 4*GB, 80*CU_HOUR)
# Never consume the last space needed to record an already started attempt.
RECEIPT_RESERVE = Units(10*MB, 0, 10*MB, CU_HOUR)


@dataclass(frozen=True)
class Estimate:
    days: int
    polls: int
    total: Units
    over: tuple[str, ...]


def project_period(*, days=31, tick_minutes=15,
                   bundle_bytes=MAX_BUNDLE_BYTES, retained_days=RETENTION_DAYS,
                   compute_milli=PROPOSED_CU_MILLI, active_seconds=60,
                   database_bytes=500*MB, pinned_extra_bytes=0):
    """Conservative planned envelope, *not* telemetry or release acceptance.

    Up to 3 complete bundle-equivalents of egress/day: validation readback,
    selected media once, one independent backup; no full bundle per tick.
    2 staged/active bundles plus 7 days reserve, pinned bytes counted separately.
    3 CU-hours and 250 MB egress held for other activity. Overlapping idle
    tails deliberately counted separately (conservative, not billing model).
    """
    days = _integer(days, 28, 31)
    tick_minutes = _integer(tick_minutes, 1, 60)
    if 60 % tick_minutes:
        raise BudgetError("non-divisor tick interval")
    bundle_bytes = _integer(bundle_bytes, 1, MAX_BUNDLE_BYTES)
    retained_days = _integer(retained_days, RETENTION_DAYS, 366)
    compute_milli = _integer(compute_milli, 250, 2000)
    active_seconds = _integer(active_seconds, 1, 600)
    database_bytes = _integer(database_bytes)
    pinned_extra_bytes = _integer(pinned_extra_bytes)
    polls = days*24*(60//tick_minutes)
    total = Units(
        database_bytes,
        (retained_days + 2)*bundle_bytes + pinned_extra_bytes,
        days*3*bundle_bytes + polls*MAX_METADATA_BYTES_PER_TICK + 250*MB,
        polls*compute_milli*(active_seconds+300) + 3*CU_HOUR,
    )
    return Estimate(days, polls, total, total.plus(RECEIPT_RESERVE).over(SOFT_LIMIT))


@dataclass(frozen=True)
class Evidence:
    """Synthetic evidence inputs for the fixture; real trusted source pending."""
    observed_at: datetime
    period_start: datetime
    period_end: datetime
    used: Units
    pending: Units
    plan: str
    verified_free_only: bool
    no_payment_method: bool
    complete_project_usage: bool
    verified_project_identity: bool


@dataclass(frozen=True)
class Verdict:
    status: str
    reason: str
    dimensions: tuple[str, ...] = ()
    # This cannot authorize a production action even if every fixture check passes.
    publication_enabled: bool = False


def assess_fixture(*, now, evidence, demand, unresolved=False):
    """Admission for new fixture work only. Never block outcome reconciliation.

    All counters are upper bounds including concurrent pending work. A production
    adapter must obtain independent authenticated period/account/usage data and
    atomically reserve demand; this function alone cannot do either.
    """
    try:
        now = _utc(now)
        if type(unresolved) is not bool or unresolved:
            return Verdict("hold", "unresolved_or_unknown")
        if type(evidence) is not Evidence or type(demand) is not Units:
            return Verdict("hold", "evidence_missing")
        if (type(evidence.plan) is not str or evidence.plan != "Free"
                or any(x is not True for x in (
                    evidence.verified_free_only, evidence.no_payment_method,
                    evidence.complete_project_usage, evidence.verified_project_identity))):
            return Verdict("hold", "free_plan_not_verified")
        observed = _utc(evidence.observed_at)
        start, end = _utc(evidence.period_start), _utc(evidence.period_end)
        if not (timedelta(days=28) <= end-start <= timedelta(days=31)
                and start <= observed <= now < end
                and now-observed <= MAX_EVIDENCE_AGE):
            return Verdict("hold", "usage_stale_or_wrong_period")
        if type(evidence.used) is not Units or type(evidence.pending) is not Units:
            return Verdict("hold", "usage_incomplete")
        if demand == Units():
            return Verdict("hold", "demand_missing")
        projected = (evidence.used.plus(evidence.pending)
                     .plus(demand).plus(RECEIPT_RESERVE))
        over = projected.over(SOFT_LIMIT)
        if over:
            return Verdict("hold", "free_budget_headroom", over)
        return Verdict("fixture_capacity_ok", "offline_only")
    except (BudgetError, OverflowError, TypeError, ValueError):
        return Verdict("hold", "invalid_usage_evidence")


def stage_demand(bundle_bytes):
    """Upper bound for new package, independent of cleanup or dedup savings."""
    size = _integer(bundle_bytes, 1, MAX_BUNDLE_BYTES)
    return Units(database_bytes=MB, object_bytes=size,
                 egress_bytes=size+MAX_METADATA_BYTES_PER_TICK,
                 compute_mcu_seconds=PROPOSED_CU_MILLI*WAKE_SECONDS)


def tick_demand(selected_media_bytes=0):
    """Read one selected media only, not the entire daily bundle."""
    size = _integer(selected_media_bytes, 0, MAX_BUNDLE_BYTES)
    return Units(database_bytes=100_000,
                 egress_bytes=size+MAX_METADATA_BYTES_PER_TICK,
                 compute_mcu_seconds=PROPOSED_CU_MILLI*WAKE_SECONDS)
