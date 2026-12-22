"""Offline v1 sharded journal codec and append planner. No external I/O.

The caller must supply a separately durable, independently trusted Witness and
perform a CAS of the complete additions at the expected Git head. An uncertain
CAS or witness write requires HOLD: never auto-reconstruct the witness from Git.
No production backend, checkpoint or release activation is provided here.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from typing import Mapping

from . import state

HEAD = "head.json"
FORMAT = 1
MAX_EVENTS = 100_000
MAX_EVENT_BYTES = 256 * 1024
MAX_JOURNAL_BYTES = 128 * 1024 * 1024
HEAD_FIELDS = {"format", "store_id", "initial_cycle_id", "revision", "chain", "event_bytes"}
EVENT_FIELDS = {"revision", "previous", "event"}


class JournalError(state.StateError):
    """Fail closed. No payload or secrets in diagnostics."""


def _check(condition, message):
    if not condition:
        raise JournalError(message)


def _encode(value):
    return state._json(value)


def _decode(raw, limit):
    _check(type(raw) is bytes and 0 < len(raw) <= limit, "journal file size invalid")
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=state._object,
                           parse_constant=state._constant)
    except (ValueError, UnicodeError, RecursionError):
        raise JournalError("journal JSON invalid") from None
    _check(_encode(value) == raw, "noncanonical journal record")
    return value


def _digest(raw):
    return hashlib.sha256(raw).hexdigest()


def event_path(revision):
    _check(type(revision) is int and 1 <= revision <= MAX_EVENTS, "invalid event revision")
    return f"events/{(revision-1)//1000:06d}/{revision:012d}.json"


@dataclass(frozen=True)
class Witness:
    store_id: str
    revision: int
    chain: str


@dataclass(frozen=True)
class AppendPlan:
    additions: dict[str, bytes]
    next_witness: Witness


def _genesis(store_id, cycle_id):
    return _digest(_encode({"format": FORMAT, "store_id": store_id,
                            "initial_cycle_id": cycle_id}))


def initialize(*, store_id, initial_cycle_id):
    """Explicit commissioning only; never use this to repair missing state."""
    state._uuid(store_id)
    state.initial_state(initial_cycle_id)
    chain = _genesis(store_id, initial_cycle_id)
    head = {"format": FORMAT, "store_id": store_id, "initial_cycle_id": initial_cycle_id,
            "revision": 0, "chain": chain, "event_bytes": 0}
    return {HEAD: _encode(head)}, Witness(store_id, 0, chain)


def read(files: Mapping[str, bytes], *, witness: Witness):
    """Verify exact tree, exact external witness and complete state-machine replay."""
    _check(type(witness) is Witness and type(witness.revision) is int, "trusted witness required")
    state._uuid(witness.store_id)
    state._sha(witness.chain, state.HEX64)
    _check(HEAD in files, "journal head missing")
    head = _decode(files[HEAD], 4096)
    _check(type(head) is dict and set(head) == HEAD_FIELDS, "journal head fields invalid")
    _check(type(head["format"]) is int and head["format"] == FORMAT, "journal format invalid")
    revision = head["revision"]
    _check(type(revision) is int and 0 <= revision <= MAX_EVENTS, "journal revision invalid")
    _check(type(head["event_bytes"]) is int and 0 <= head["event_bytes"] <= MAX_JOURNAL_BYTES,
           "journal byte count invalid")
    _check(len(files) == revision + 1, "journal tree incomplete or unexpected files")
    _check(Witness(head["store_id"], revision, head["chain"]) == witness,
           "independent witness mismatch; HOLD")
    current = state.initial_state(head["initial_cycle_id"])
    previous = _genesis(witness.store_id, head["initial_cycle_id"])
    total = 0
    for number in range(1, revision + 1):
        path = event_path(number)
        _check(path in files, "journal event missing")
        raw = files[path]
        wrapped = _decode(raw, MAX_EVENT_BYTES)
        total += len(raw)
        _check(total <= MAX_JOURNAL_BYTES, "journal storage cap exceeded")
        _check(type(wrapped) is dict and set(wrapped) == EVENT_FIELDS,
               "journal event fields invalid")
        _check(type(wrapped["revision"]) is int and wrapped["revision"] == number
               and wrapped["previous"] == previous, "journal chain discontinuity")
        event = wrapped["event"]
        _check(type(event) is dict, "journal event invalid")
        state._apply(current, event)
        previous = _digest(raw)
    _check(previous == witness.chain and total == head["event_bytes"], "journal digest/size mismatch")
    state.validate_state(current)
    return current


def plan_append(files: Mapping[str, bytes], *, witness: Witness, candidate: dict) -> AppendPlan:
    """Return only the head update and one new immutable event for an atomic CAS.

    The next witness is a candidate, not an acknowledgement of durable storage.
    Actual send must wait for confirmed CAS, readback and separate witness update.
    Capacity exhaustion causes HOLD. Reserve leaves space for one terminal outcome.
    """
    current = read(files, witness=witness)
    state.validate_transition(current, candidate)
    revision = candidate["revision"]
    path = event_path(revision)
    _check(path not in files, "immutable event already exists")
    event = candidate["journal"][-1]
    raw = _encode({"revision": revision, "previous": witness.chain, "event": event})
    _check(len(raw) <= MAX_EVENT_BYTES, "event exceeds file cap")
    head = _decode(files[HEAD], 4096)
    total = head["event_bytes"] + len(raw)
    margin = MAX_EVENT_BYTES if event["action"] in {"reserve", "reserve_scheduled"} else 0
    _check(total + margin <= MAX_JOURNAL_BYTES and revision + bool(margin) <= MAX_EVENTS,
           "journal capacity exhausted; HOLD")
    chain = _digest(raw)
    head.update(revision=revision, chain=chain, event_bytes=total)
    return AppendPlan({HEAD: _encode(head), path: raw}, Witness(witness.store_id, revision, chain))
