"""TASK-011: compose durable state + independent gate + actual publisher.

Local fixture only. No injected transport/client, credential, network call,
production enable switch, scheduling loop or real Telegram result. The public
entry point handles one explicitly planned eligible slot; the existing planner
selects assignments and the existing publisher enforces payload/reservation CAS.
"""
from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import scheduler, state, schedule_rules as rules
from .durable_gate import DurableGate
from .sqlite_state_store import SQLiteStateStore
from .service import PublisherService, system_failure_blocked
from .telegram_client import HttpRequest, HttpResponse, TelegramClient
from .media_library import _canonical

_FIXTURE_TOKEN = "1:offline_fixture_only_not_a_credential"
_FIXTURE_TARGET = -123456
SCENARIOS = frozenset({"confirmed", "timeout", "rate_limited", "auth_invalid",
                       "target_invalid", "rejected", "media_invalid"})


class GuardedFixtureError(RuntimeError):
    """Fixed diagnostic. Any uncertainty after the marker requires HOLD."""


def _fail():
    raise GuardedFixtureError("guarded fixture stopped; inspect durable state and gate; no retry")


def _utc(at):
    if not isinstance(at, datetime) or at.utcoffset() != timedelta(0):
        _fail()
    return at.astimezone(timezone.utc)


def _report(status, **fields):
    return {"status": status, "mode": "offline_durable_fixture",
            "publication_enabled": False, "real_transport_calls": 0,
            "simulated_transport_calls": 0, "state_changed": False, **fields}


class _BoundStore:
    """Ensure this publisher can reserve *only* for the acquired marker.

    Outcome CAS is intentionally allowed even if an operator places HOLD during
    a simulated in-flight request. It must not be lost just because new sends
    are now prohibited. DurableGate.resolve independently verifies the result.
    """
    def __init__(self, *, store, gate, lease, start, assignment):
        self._store, self._gate, self._lease = store, gate, lease
        self._start, self._assignment = start, copy.deepcopy(assignment)
        self._previous_sha = start.sha
        self.commits = 0

    def read(self):
        snapshot = self._store.read()
        if self.commits == 0 and snapshot.sha != self._start.sha:
            _fail()
        return snapshot

    def compare_and_swap(self, expected_sha, candidate):
        try:
            if expected_sha != self._previous_sha or self.commits not in (0, 1, 2):
                _fail()
            if candidate["revision"] != self._start.state["revision"] + self.commits + 1:
                _fail()
            event = candidate["journal"][-1]
            if event["run_id"] != self._lease.run_id or event["slot_id"] != self._lease.slot_id:
                _fail()
            if self.commits == 0:
                self._gate.verify_active(self._lease)
                if (event["action"] != "reserve_scheduled"
                        or event["attempt_id"] != self._lease.attempt_id
                        or event["assignment"] != self._assignment):
                    _fail()
            elif self.commits == 1:
                if event["action"] not in {"confirm", "reject", "unknown"} or event["attempt_id"] != self._lease.attempt_id:
                    _fail()
            elif (event["action"] != "quarantine" or event["reason"] != "media_invalid"
                  or candidate["journal"][-2]["action"] != "reject"
                  or candidate["journal"][-2]["reason"] != "media_invalid"):
                _fail()
            saved = self._store.compare_and_swap(expected_sha, candidate)
            if state.encode_state(saved.state) != state.encode_state(candidate) or saved.sha == expected_sha:
                _fail()
            self._previous_sha = saved.sha
            self.commits += 1
            return saved
        except Exception:
            _fail()


class _SyntheticTransport:
    """Only deterministic in-process fake receipts. No sockets or forwarding."""
    def __init__(self, *, store, gate, lease, assignment, scenario):
        self._store, self._gate, self._lease = store, gate, lease
        self._assignment, self._scenario = copy.deepcopy(assignment), scenario
        self.calls = 0

    def send(self, request):
        if self.calls != 0 or type(request) is not HttpRequest or request.method != "POST":
            _fail()
        expected_method = {"plain": "sendMessage", "card": "sendPhoto", "video": "sendVideo"}
        if request.url != ("https://api.telegram.org/bot" + _FIXTURE_TOKEN + "/" +
                           expected_method[self._assignment["variant_type"]]):
            _fail()
        # Independently inspect durable reservation at the last pre-send boundary.
        current = self._store.read()
        if (self._store.identity != self._lease.store_identity
                or current.state["revision"] != self._lease.expected_revision + 1):
            _fail()
        event = current.state["journal"][-1]
        if (event["action"] != "reserve_scheduled" or event["slot_id"] != self._lease.slot_id
                or event["attempt_id"] != self._lease.attempt_id or event["run_id"] != self._lease.run_id
                or event["assignment"] != self._assignment):
            _fail()
        self._gate.verify_active(self._lease)
        self.calls += 1
        if self._scenario == "timeout":
            raise TimeoutError("synthetic transport loss")
        if self._scenario == "confirmed":
            return HttpResponse(200, _canonical({"ok": True, "result": {
                "message_id": current.state["revision"], "chat": {"id": _FIXTURE_TARGET}}}))
        status, description = {
            "rate_limited": (429, "synthetic limit"), "auth_invalid": (401, "synthetic unauthorized"),
            "target_invalid": (400, "chat not found"), "rejected": (400, "synthetic invalid request"),
            "media_invalid": (400, "wrong file identifier")
        }[self._scenario]
        payload = {"ok": False, "error_code": status, "description": description}
        if status == 429:
            payload["parameters"] = {"retry_after": 60}
        return HttpResponse(status, _canonical(payload))


class GuardedFixturePublisher:
    """Explicit local fixture send simulation only.

    Use a separately initialized SQLiteStateStore and DurableGate bound to the
    same immutable identity. This is not a production entrypoint or a sandbox
    against a malicious local process. Source snapshot must remain immutable.
    """
    def __init__(self, *, store: SQLiteStateStore, gate: DurableGate):
        if type(store) is not SQLiteStateStore or type(gate) is not DurableGate:
            _fail()
        self._store, self._gate = store, gate
        self._check_gate()

    def _check_gate(self):
        try:
            status = self._gate.status()
            if status.store_identity != self._store.identity:
                _fail()
            return status
        except Exception:
            _fail()

    def simulate_slot(self, catalog, variants, repo_root: Path, *, content_commit: str,
                      slot_id: str, attempt_id: str, run_id: str, at: datetime,
                      scenario: str = "confirmed", confirm_fixture: bool = False):
        """Read-only preflight unless confirm_fixture=True; max one fake request.

        Refuse stale or earlier eligible slots. This entry point deliberately
        does not expire skipped slots or create plans; use the existing planner
        separately, not as a second competing publishing loop.
        """
        try:
            if type(confirm_fixture) is not bool or type(scenario) is not str or scenario not in SCENARIOS:
                _fail()
            at = _utc(at)
            for identity in (slot_id, attempt_id, run_id):
                state._uuid(identity)
            catalog, variants = copy.deepcopy(catalog), copy.deepcopy(variants)
            gate_status = self._check_gate()
            start = self._store.read()
            current = start.state
            if (gate_status.blocked or system_failure_blocked(current)
                    or any(s["status"] in {"reserved", "unknown"} for s in current["plan_slots"])):
                return _report("blocked", gate_blocked=True)
            if current["schema_version"] != state.SCHEDULE_SCHEMA_VERSION:
                _fail()
            timely = [s for s in current["plan_slots"]
                      if s["cycle_id"] == current["cycle_id"] and s["status"] in {"planned", "rejected"}
                      and "assignment" in s and s["date"] == rules.local_day(at)
                      and rules.parse_at(s["planned_at"]) <= at <= rules.parse_at(s["planned_at"]) +
                      timedelta(seconds=s["profile"]["max_lateness_seconds"])]
            newest = max(timely, key=lambda s: s["planned_at"], default=None)
            if newest is None:
                return _report("idle", gate_blocked=False)
            if newest["slot_id"] != slot_id:
                _fail()
            if newest["status"] == "rejected":
                last = newest["attempts"][-1]
                if (last["reason"] not in state.RETRYABLE
                        or len(newest["attempts"]) >= state.MAX_ATTEMPTS
                        or last["retry_after"] is None or at < rules.parse_at(last["retry_after"])):
                    return _report("deferred", gate_blocked=False)
            rules.reservation_allowed(current, newest, at)
            assignment = copy.deepcopy(newest["assignment"])
            effective = scheduler._verify_assignment(newest, catalog, variants, repo_root, content_commit)
            # Pure state transition test proves UUID/assignment/timestamps before
            # acquiring an outstanding marker. No client or store mutation.
            state.reserve_scheduled(current, assignment=assignment, slot_id=slot_id,
                                    attempt_id=attempt_id, at=PublisherService._ts(at), run_id=run_id)
            if not confirm_fixture:
                return _report("would_simulate", gate_blocked=False, state_revision=current["revision"])
        except Exception:
            _fail()

        # This is deliberately separate from state reservation. A process crash
        # or uncertain CAS here or later leaves the durable marker BLOCKED.
        try:
            lease = self._gate.acquire(run_id=run_id, slot_id=slot_id, attempt_id=attempt_id,
                                      expected_state_sha=start.sha, expected_revision=current["revision"])
            self._gate.verify_active(lease)
            bound = _BoundStore(store=self._store, gate=self._gate, lease=lease,
                                start=start, assignment=assignment)
            mock = _SyntheticTransport(store=self._store, gate=self._gate, lease=lease,
                                       assignment=assignment, scenario=scenario)
            client = TelegramClient(token=_FIXTURE_TOKEN, target=_FIXTURE_TARGET, transport=mock)
            service = PublisherService(store=bound, client=client, clock=lambda:at)
            outcome = service.send_once(effective, repo_root, slot_id=slot_id, attempt_id=attempt_id,
                                        post_id=assignment["post_id"], content_commit=content_commit,
                                        run_id=run_id, cta_planned=assignment["cta_planned"],
                                        schedule_assignment=assignment)
            final = self._store.read()
            if final.sha != bound._previous_sha:
                _fail()
            if outcome.status == "unknown" or outcome.reason in {"auth_invalid", "target_invalid"}:
                # The outstanding marker is retained indefinitely; separate
                # operator HOLD is sticky. Failure to set it still leaves marker.
                self._gate.hold()
            else:
                # Independent result proof with exact final SHA and ancestor.
                # If HOLD raced after send, resolve must not reopen that gate.
                self._gate.resolve(lease, store=self._store, expected_result_sha=final.sha)
            final_gate = self._check_gate()
            return _report("simulated_" + outcome.status, gate_blocked=final_gate.blocked,
                           simulated_transport_calls=mock.calls, state_changed=final.sha != start.sha,
                           state_revision=final.state["revision"], outcome_reason=outcome.reason)
        except Exception:
            # NEVER clear the marker on an exception. It may be a committed
            # reservation/result with lost acknowledgement, or an in-flight call.
            _fail()
