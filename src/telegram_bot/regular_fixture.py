"""TASK-022 bounded in-memory rehearsal of sharded journal, no external I/O.

This is NOT a durable GitHub adapter. A separate witness object imitates the
two-ref ordering; a failure leaves pending and blocks continuation. No external
clients can be passed; the only transport is a synthetic Telegram response.
"""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from uuid import uuid4

from . import sharded_git_journal as journal, regular_text as policy, state, scheduler
from .state_store import Snapshot, StateStoreError, StateConflict
from .telegram_client import TelegramClient, HttpResponse

MAX_REVISION = 512
MAX_BYTES = 4 * 1024 * 1024
FIXTURE_TARGET = -123456


class FixtureStore:
    def __init__(self, *, files, anchor, commit):
        self._files = copy.deepcopy(files)
        self._anchor = copy.deepcopy(anchor)
        scheduler._sha(commit,40)
        self._commit = commit
        self.pending = False
        self.fail_stage = None
        self._revision = anchor.revision
        policy._check_regular_history(self.read().state)

    def read(self):
        if self.pending:
            raise StateStoreError("fixture witness pending; HOLD")
        if self._anchor.revision != self._revision:
            raise StateStoreError("fixture anchor mismatch; HOLD")
        if self._revision > MAX_REVISION or sum(map(len,self._files.values())) > MAX_BYTES:
            raise StateStoreError("regular fixture capacity exhausted; HOLD")
        projection = journal.read(self._files,witness=self._anchor)
        return Snapshot(self._commit,projection)

    def compare_and_swap(self, expected_sha, candidate):
        prior = self.read()
        if prior.sha != expected_sha:
            raise StateConflict("fixture head changed")
        policy._check_regular_history(candidate)
        planned = journal.plan_append(self._files,witness=self._anchor,candidate=candidate)
        combined = self._files | planned.additions
        revision = planned.next_witness.revision
        event = candidate["journal"][-1]
        reserve = event["action"] == "reserve_scheduled"
        if event["action"] == "schedule_day":
            # Never begin a day with too few revision slots for its entire plan.
            previous_open = sum(s["status"] in {"planned","rejected"} for s in prior.state["plan_slots"])
            if revision + previous_open + 2*len(event["assignments"]) > MAX_REVISION:
                raise StateStoreError("regular fixture cannot fit entire daily plan; HOLD")
        # Leave room for the terminal outcome BEFORE any reservation.
        if revision + int(reserve) > MAX_REVISION or sum(map(len,combined.values())) + (journal.MAX_EVENT_BYTES if reserve else 0) > MAX_BYTES:
            raise StateStoreError("regular fixture capacity exhausted; HOLD")
        # No mutation of fixture state if pending write did not happen.
        if self.fail_stage == "before_pending":
            raise StateStoreError("fixture pending write refused; HOLD")
        self.pending = True
        if self.fail_stage == "after_pending":
            raise StateStoreError("fixture uncertain after pending; HOLD")
        self._files = combined
        self._revision = revision
        self._commit = hashlib.sha1((prior.sha+planned.next_witness.chain).encode()).hexdigest()
        if self.fail_stage == "after_state":
            raise StateStoreError("fixture uncertain after state; HOLD")
        verified = journal.read(self._files,witness=planned.next_witness)
        if state.encode_state(verified) != state.encode_state(candidate):
            raise StateStoreError("fixture readback mismatch; HOLD")
        self._anchor = planned.next_witness
        self.pending = False
        return self.read()


class _SyntheticTransport:
    def __init__(self, store):
        self.store = store
        self.calls = []
        self.timeout = False

    def send(self, request):
        current = self.store.read().state
        reserved = [s for s in current["plan_slots"] if s["status"] == "reserved"]
        if len(reserved) != 1 or not request.url.endswith("/sendMessage"):
            raise AssertionError("fixture requires verified one-text reservation")
        self.calls.append(reserved[0]["post_id"])
        if self.timeout:
            raise TimeoutError("synthetic transport loss")
        return HttpResponse(200,json.dumps({"ok":True,"result":{
            "message_id":10000+len(self.calls),"chat":{"id":FIXTURE_TARGET}}}).encode())


class Rehearsal:
    """Only for FixtureStore; no real client injection or runtime activation."""
    def __init__(self, store, clock):
        if type(store) is not FixtureStore:
            raise TypeError("explicit fixture store required")
        self.store = store
        self.clock = clock
        self.transport = _SyntheticTransport(store)
        self._scheduler = scheduler.Scheduler(store=store,clock=clock,client=TelegramClient(
            token="1:"+"fixture_only_"*3,target=FIXTURE_TARGET,transport=self.transport))

    def plan(self,bundle, root: Path):
        snapshot = self.store.read()
        candidate = policy.plan_day(snapshot.state,bundle,root,at=self.clock(),run_id=str(uuid4()))
        return self.store.compare_and_swap(snapshot.sha,candidate)

    def tick(self,bundle,root: Path):
        now = scheduler._utc(self.clock())
        snapshot = self.store.read()
        policy._check_regular_history(snapshot.state)
        # Only the persisted, approved day/commit may be used. No retry.
        from . import schedule_rules as rules
        if bundle.day != rules.local_day(now):
            raise policy.RegularError("stale daily bundle")
        today = [s for s in snapshot.state["plan_slots"] if s.get("date")==bundle.day]
        plans=[e for e in snapshot.state["journal"] if e["action"]=="schedule_day" and e["date"]==bundle.day]
        if (len(plans)!=1 or plans[0]["seed"]!=policy.bundle_seed(bundle)
                or not today or any(s["content_commit"]!=bundle.commit for s in today)):
            raise policy.RegularError("no matching pinned day plan")
        if any(s["status"]=="rejected" for s in today):
            return scheduler.TickResult("blocked")
        return self._scheduler.tick(bundle.catalog(root),[],root,content_commit=bundle.commit,run_id=str(uuid4()))
