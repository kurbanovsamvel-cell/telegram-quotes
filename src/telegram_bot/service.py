"""TASK-003 reservation-first one-send service; no scheduling or live entrypoint."""
from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
from typing import Callable

from . import state
from .state_store import Snapshot, StateStore
from .telegram_client import Outcome, TelegramClient

_SHA = re.compile(r"[0-9a-f]{40}")
_SYSTEM_REASONS = frozenset({"auth_invalid", "target_invalid"})


class PublishError(RuntimeError):
    """Fixed diagnostic; caller must stop, never automatically retry."""


def system_failure_blocked(current: dict) -> bool:
    """Durable stop across restarts/cycles. No recovery bypass in this task."""
    state.validate_state(current)
    return any(event["action"] == "reject" and event["reason"] in _SYSTEM_REASONS
               for event in current["journal"])


def _verified(snapshot, expected=None):
    if (type(snapshot) is not Snapshot or not isinstance(snapshot.sha, str)
            or not _SHA.fullmatch(snapshot.sha) or snapshot.sha == "0" * 40):
        raise PublishError("invalid state snapshot")
    state.validate_state(snapshot.state)
    if expected is not None and state.encode_state(snapshot.state) != expected:
        raise PublishError("state CAS verification failed")
    return snapshot


class PublisherService:
    """Offline assembly point. Requires a preplanned slot and explicit CTA flag.

    The caller is responsible for a verified immutable content checkout, global
    scheduling and live permission gates (not provided by this prototype).
    """
    def __init__(self, *, store: StateStore, client: TelegramClient,
                 clock: Callable[[], datetime],live_quiet=False):
        self._store = store
        self._client = client
        self._clock = clock
        self._live_quiet=live_quiet

    def _now(self):
        value = self._clock()
        if (not isinstance(value, datetime) or value.tzinfo is None
                or value.utcoffset() != timedelta(0)):
            raise PublishError("invalid UTC clock")
        return value.astimezone(timezone.utc)

    @staticmethod
    def _ts(value):
        return value.isoformat().replace("+00:00", "Z")

    def _commit(self, previous, candidate):
        encoded = state.encode_state(candidate)
        result = _verified(self._store.compare_and_swap(previous.sha, candidate), encoded)
        if result.sha == previous.sha:
            raise PublishError("state CAS did not advance")
        return result

    def send_once(self, catalog: dict, repo_root: Path, *, slot_id: str, attempt_id: str,
                  post_id: str, content_commit: str, run_id: str, cta_planned: bool,
                  schedule_assignment: dict | None = None) -> Outcome:
        # Everything through CAS acknowledgement must succeed before sending.
        try:
            catalog = copy.deepcopy(catalog)
            snapshot = _verified(self._store.read())
            if system_failure_blocked(snapshot.state):
                raise PublishError("publisher blocked by configuration failure")
            options={}
            if schedule_assignment is not None:
                from . import schedule_rules
                pinned_slot=next(s for s in snapshot.state["plan_slots"] if s["slot_id"]==slot_id)
                if schedule_rules.footer_policy(pinned_slot["profile"]):
                    options["footer_mode"]=True
                    if schedule_rules.short_footer_policy(pinned_slot["profile"]):
                        options["short_footer"]=True
            prepared = self._client.prepare(catalog, repo_root, post_id=post_id,
                                            cta_planned=cta_planned,**options)
            # Fresh UTC read after all payload/bytes preparation, immediately
            # before building candidate and attempting CAS.
            current_time = self._now()
            if self._live_quiet:
                from . import schedule_rules
                if schedule_rules.live_quiet_reservation(current_time):
                    raise PublishError("night quiet window")
            for event in snapshot.state["journal"]:
                if event["action"] == "reject" and event["reason"] == "rate_limited":
                    deadline = datetime.fromisoformat(event["retry_after"][:-1] + "+00:00")
                    if current_time < deadline:
                        raise PublishError("publisher rate limited")
            now = self._ts(current_time)
            if schedule_assignment is None:
                candidate = state.reserve_catalog_post(snapshot.state, catalog, repo_root,
                                                       slot_id=slot_id, attempt_id=attempt_id,
                                                       post_id=post_id, content_commit=content_commit,
                                                       at=now, run_id=run_id)
            else:
                assignment = copy.deepcopy(schedule_assignment)
                if (assignment["slot_id"] != slot_id or assignment["post_id"] != post_id
                        or assignment["content_commit"] != content_commit
                        or assignment["content_digest"] != prepared.digest
                        or assignment["media_sha256"] != prepared.media_sha256
                        or assignment["payload_digest"] != prepared.payload_digest
                        or assignment["cta_planned"] is not prepared.cta_planned
                        or prepared.method != {"plain": "sendMessage", "card": "sendPhoto",
                                               "video": "sendVideo"}[assignment["variant_type"]]):
                    raise PublishError("prepared payload does not match scheduled assignment")
                candidate = state.reserve_scheduled(snapshot.state, assignment=assignment,
                                                     slot_id=slot_id, attempt_id=attempt_id,
                                                     at=now, run_id=run_id)
            event = candidate["journal"][-1]
            if event["post_id"] != prepared.post_id or event["content_digest"] != prepared.digest:
                raise PublishError("prepared content does not match reservation")
            reserved = self._commit(snapshot, candidate)
        except Exception:
            raise PublishError("reservation not verified; no transport call") from None

        # A crash (including process termination) leaves reserved; no resumption.
        try:
            if schedule_assignment is not None:
                # A slow CAS may consume the allowed window. Never send late;
                # leave the durable reservation for manual reconciliation.
                from . import schedule_rules
                after_cas = self._now()
                if self._live_quiet and schedule_rules.live_quiet(after_cas):
                    raise PublishError("night quiet window")
                scheduled_slot = next(s for s in snapshot.state["plan_slots"]
                                      if s["slot_id"] == slot_id)
                schedule_rules.reservation_allowed(snapshot.state, scheduled_slot, after_cas)
            outcome = self._client.send(prepared)
            received = self._now()
            at = self._ts(received)
            common = dict(slot_id=slot_id, attempt_id=attempt_id, at=at, run_id=run_id)
            if outcome.status == "confirmed":
                candidate = state.confirm(reserved.state, message_id=outcome.message_id,
                                          confirmed_at=at, **common)
            elif outcome.status == "rejected":
                retry = (self._ts(received + timedelta(seconds=outcome.retry_after_seconds))
                         if outcome.retry_after_seconds is not None else None)
                candidate = state.reject(reserved.state, reason=outcome.reason,
                                         retry_after=retry, **common)
            elif outcome.status == "unknown":
                candidate = state.mark_unknown(reserved.state, reason=outcome.reason, **common)
            else:
                raise PublishError("unexpected outcome")
            resolved = self._commit(reserved, candidate)
            if outcome.reason == "media_invalid":
                # First persist explicit rejection, then quarantine without another send.
                # Failure to quarantine leaves non-retryable media_invalid durable.
                quarantined = state.quarantine_post(
                    resolved.state, slot_id=slot_id, post_id=post_id,
                    content_commit=content_commit, content_digest=prepared.digest,
                    reason="media_invalid", at=at, run_id=run_id)
                self._commit(resolved, quarantined)
            return outcome
        except Exception:
            # Could have delivered, even if CAS failed or the receipt clock failed.
            # Reserved/unknown stays blocked; never send again to recover.
            raise PublishError("send outcome not fully verified; stop and reconcile") from None
