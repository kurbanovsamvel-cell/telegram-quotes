"""TASK-011: local DEV-only SQLite event journal, no publisher or live storage.

One canonical event per row; the in-memory StateStore projection is reconstructed
on every operation for compatibility with the existing state machine. A separate
durable high-water anchor detects an independently reverted/truncated database.
DB commit then anchor replacement is deliberately *not* an atomic pair: any
mismatch or exception is HOLD, never automatically repaired. A coherent rollback
of both files cannot be detected locally; an external monotonic witness is a
production requirement. No secrets, network, startup reset or restore path.
"""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
from uuid import uuid4

from . import state
from .state_store import Snapshot, StateConflict, StateStoreError, _checked_sha


DB_NAME = "state.sqlite3"
ANCHOR_NAME = "state.anchor.json"
LOCK_NAME = ".state.lock"
FORMAT = "telegram-quotes-task011-fixture-v1"
DEFAULT_MAX_EVENTS = 100_000
DEFAULT_MAX_JOURNAL_BYTES = 128 * 1024 * 1024
MAX_EVENT_BYTES = 256 * 1024
OUTCOME_EVENTS = 3  # unknown + manual resolution + optional quarantine
OUTCOME_BYTES = 3 * 4096
MAX_ANCHOR_BYTES = 8192
PAGE_SIZE = 4096
APPLICATION_ID = 0x54515331
LOCK_SECONDS = 5
HEX64 = re.compile(r"[0-9a-f]{64}")
HEADER_FIELDS = {"format", "store_id", "cycle_id", "max_events", "max_journal_bytes"}
PIN_FIELDS = HEADER_FIELDS | {"genesis_sha256", "revision", "head_sha256", "journal_bytes"}
SCHEMA = {
    "metadata": """CREATE TABLE metadata(
singleton INTEGER PRIMARY KEY CHECK(singleton=1),
format TEXT NOT NULL, store_id TEXT NOT NULL, cycle_id TEXT NOT NULL,
max_events INTEGER NOT NULL, max_journal_bytes INTEGER NOT NULL,
genesis_sha256 TEXT NOT NULL, revision INTEGER NOT NULL CHECK(revision>=0),
head_sha256 TEXT NOT NULL, journal_bytes INTEGER NOT NULL CHECK(journal_bytes>=0))""",
    "journal": """CREATE TABLE journal(
revision INTEGER PRIMARY KEY CHECK(revision>0), previous_sha256 TEXT NOT NULL,
event_sha256 TEXT NOT NULL UNIQUE, event BLOB NOT NULL)""",
    "journal_no_update": """CREATE TRIGGER journal_no_update BEFORE UPDATE ON journal
BEGIN SELECT RAISE(ABORT,'append only'); END""",
    "journal_no_delete": """CREATE TRIGGER journal_no_delete BEFORE DELETE ON journal
BEGIN SELECT RAISE(ABORT,'append only'); END""",
}
META_KEYS = ("format", "store_id", "cycle_id", "max_events", "max_journal_bytes",
             "genesis_sha256", "revision", "head_sha256", "journal_bytes")
RESOLUTION_ACTIONS = {"confirm", "reject", "unknown", "reconcile_confirmed", "reconcile_rejected"}


def _fail(reason="SQLite fixture invalid or uncertain; HOLD"):
    raise StateStoreError(reason)


def _canonical(value):
    return state._json(value)


def _decode(raw):
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=state._object,
                           parse_constant=state._constant)
    except (ValueError, UnicodeError, RecursionError):
        _fail("invalid SQLite fixture JSON; HOLD")
    if _canonical(value) != raw:
        _fail("noncanonical SQLite fixture data; HOLD")
    return value


def _digest(value):
    if not isinstance(value, str) or not HEX64.fullmatch(value) or value == "0" * 64:
        _fail("invalid SQLite fixture digest; HOLD")
    return value


def _token(digest):
    # StateStore protocol is a 40-hex CAS identity (not a Git SHA here). Store
    # and validate the full 256-bit chain, and reject even prefix collisions.
    return _checked_sha(_digest(digest)[:40])


def _header(pin):
    return {k: pin[k] for k in HEADER_FIELDS}


def _genesis(header):
    return hashlib.sha256(b"telegram-quotes/sqlite-fixture/genesis/v1\0" +
                          _canonical(header)).hexdigest()


def _next_hash(previous, raw):
    return hashlib.sha256(b"telegram-quotes/sqlite-fixture/event/v1\0" +
                          bytes.fromhex(_digest(previous)) + raw).hexdigest()


def _limits(events, size):
    if (type(events) is not int or not OUTCOME_EVENTS + 2 <= events <= DEFAULT_MAX_EVENTS
            or type(size) is not int or not OUTCOME_BYTES + 4096 <= size <= DEFAULT_MAX_JOURNAL_BYTES):
        _fail("invalid fixture capacity limits")


def _pin_validate(pin):
    if type(pin) is not dict or set(pin) != PIN_FIELDS or pin["format"] != FORMAT:
        _fail("unexpected SQLite fixture format; HOLD")
    state._uuid(pin["store_id"])
    state._uuid(pin["cycle_id"])
    _limits(pin["max_events"], pin["max_journal_bytes"])
    if (type(pin["revision"]) is not int or not 0 <= pin["revision"] <= pin["max_events"]
            or type(pin["journal_bytes"]) is not int
            or not 0 <= pin["journal_bytes"] <= pin["max_journal_bytes"]):
        _fail("invalid SQLite fixture capacity; HOLD")
    if _digest(pin["genesis_sha256"]) != _genesis(_header(pin)):
        _fail("SQLite fixture genesis pin mismatch; HOLD")
    _token(pin["head_sha256"])
    return pin


def _db_limit(pin):
    # Logical events budget plus generous, bounded SQLite row/index overhead;
    # rollback journal transient space and actual disk availability are separate.
    return (pin["max_journal_bytes"] * 4 + pin["max_events"] * PAGE_SIZE
            + 16 * 1024 * 1024) // PAGE_SIZE * PAGE_SIZE


def _directory(path):
    path = Path(path).absolute()
    if path != path.resolve(strict=True):
        _fail("fixture directory must not traverse symlinks")
    repo = Path(__file__).resolve().parents[2]
    if path == repo or repo in path.parents or path in repo.parents:
        _fail("fixture directory must be outside checkout")
    if any((item / ".git").exists() or (item / ".git").is_symlink()
           for item in (path, *path.parents)):
        _fail("fixture directory must be outside worktrees")
    st = path.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o700:
        _fail("fixture directory must be pre-existing, owned and mode 0700")
    return path, (st.st_dev, st.st_ino)


def _regular(path):
    st = path.lstat()
    if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid()
            or stat.S_IMODE(st.st_mode) != 0o600 or st.st_nlink != 1):
        _fail("fixture file must be owned, regular, unlinked and mode 0600; HOLD")
    return st


def _create(path):
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_RDWR, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _read_anchor(path):
    before = _regular(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        after = os.fstat(fd)
        if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino) or after.st_size > MAX_ANCHOR_BYTES:
            _fail("invalid or replaced anchor; HOLD")
        raw = os.read(fd, MAX_ANCHOR_BYTES + 1)
        if len(raw) != after.st_size or len(raw) > MAX_ANCHOR_BYTES:
            _fail("incomplete anchor; HOLD")
    finally:
        os.close(fd)
    return _pin_validate(_decode(raw))


def _write_anchor(directory, pin, *, initializing=False):
    data = _canonical(_pin_validate(pin))
    if len(data) > MAX_ANCHOR_BYTES:
        _fail("anchor capacity exceeded; HOLD")
    target = directory / ANCHOR_NAME
    stage = directory / (".anchor-stage-" + str(uuid4()))
    # Keep a staged file on an interrupted write; an unexpected leftover file
    # itself blocks reopening. Never silently clean/reset an uncertain store.
    fd = os.open(stage, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb", closefd=False) as stream:
            stream.write(data)
            stream.flush()
        os.fsync(fd)
    finally:
        os.close(fd)
    if initializing:
        if target.exists() or target.is_symlink():
            _fail("anchor already exists; no reset")
    else:
        _regular(target)
    os.replace(stage, target)
    _fsync_dir(directory)


class SQLiteStateStore:
    """A local fixture with explicit genesis, legal CAS and durable head anchor.

    Only this adapter is expected to access its private directory. File locks,
    permissions and append-only triggers guard cooperating processes, not the
    OS account owner/root or arbitrary direct database manipulation. Never use
    a shared network filesystem. There is no live enable switch.
    """

    def __init__(self, directory: Path):
        try:
            self.path, self._directory_inode = _directory(directory)
            self._identity = None
            self._seen_revision = None
            self._seen_sha = None
            self._read_checked()
        except StateStoreError:
            raise
        except (OSError, sqlite3.Error, state.StateError, ValueError, TypeError, UnicodeError, OverflowError):
            _fail()

    @classmethod
    def initialize(cls, directory: Path, *, cycle_id: str, confirm: bool,
                   max_events: int = DEFAULT_MAX_EVENTS,
                   max_journal_bytes: int = DEFAULT_MAX_JOURNAL_BYTES):
        if confirm is not True:
            _fail("explicit offline fixture initialization approval required")
        try:
            path, _ = _directory(directory)
            _limits(max_events, max_journal_bytes)
            state.initial_state(cycle_id)
            if any(path.iterdir()):
                _fail("fixture directory must be empty; never overwrite")
            # Exclusive first file serializes initialization; interruption leaves
            # an incomplete fixture that will not initialize or read again.
            _create(path / LOCK_NAME)
            _create(path / DB_NAME)
            header = {"format": FORMAT, "store_id": str(uuid4()), "cycle_id": cycle_id,
                      "max_events": max_events, "max_journal_bytes": max_journal_bytes}
            genesis = _genesis(header)
            pin = {**header, "genesis_sha256": genesis, "revision": 0,
                   "head_sha256": genesis, "journal_bytes": 0}
            _pin_validate(pin)
            with cls._connection(path, pin, initializing=True) as db:
                db.execute("BEGIN IMMEDIATE")
                for sql in SCHEMA.values():
                    db.execute(sql)
                db.execute(f"PRAGMA application_id={APPLICATION_ID}")
                db.execute("PRAGMA user_version=1")
                db.execute("INSERT INTO metadata VALUES(1,?,?,?,?,?,?,?,?,?)",
                           tuple(pin[key] for key in META_KEYS))
                db.execute("COMMIT")
            _fsync_dir(path)
            _write_anchor(path, pin, initializing=True)
            return cls(path)
        except StateStoreError:
            raise
        except (OSError, sqlite3.Error, state.StateError, ValueError, TypeError, UnicodeError, OverflowError):
            _fail("SQLite fixture initialization failed; do not retry/reset")

    @contextmanager
    def _locked(self):
        path, inode = _directory(self.path)
        if inode != self._directory_inode or path != self.path:
            _fail("fixture directory identity changed; HOLD")
        before = _regular(path / LOCK_NAME)
        fd = os.open(path / LOCK_NAME, os.O_RDWR | os.O_NOFOLLOW)
        try:
            got = os.fstat(fd)
            if (got.st_dev, got.st_ino) != (before.st_dev, before.st_ino):
                _fail("fixture lock changed; HOLD")
            deadline = time.monotonic() + LOCK_SECONDS
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        _fail("fixture lock busy; HOLD")
                    time.sleep(0.01)
            names = {p.name for p in path.iterdir()}
            base = {DB_NAME, ANCHOR_NAME, LOCK_NAME}
            if not base <= names or not names <= base | {DB_NAME + "-journal"}:
                _fail("SQLite fixture incomplete or contains unexpected files; HOLD")
            for name in names:
                _regular(path / name)
            yield
        finally:
            os.close(fd)  # releases flock even after exception/process exit

    @staticmethod
    @contextmanager
    def _connection(path, pin, *, initializing=False):
        db_path = path / DB_NAME
        before = _regular(db_path)
        limit = _db_limit(pin)
        if before.st_size > limit:
            _fail("SQLite physical fixture capacity exceeded; HOLD")
        db = sqlite3.connect(db_path.as_uri() + "?mode=rw", uri=True,
                             timeout=LOCK_SECONDS, isolation_level=None)
        try:
            got = _regular(db_path)
            if (got.st_dev, got.st_ino) != (before.st_dev, before.st_ino):
                _fail("SQLite fixture file changed; HOLD")
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("PRAGMA temp_store=MEMORY")
            db.execute("PRAGMA mmap_size=0")
            if initializing:
                db.execute(f"PRAGMA page_size={PAGE_SIZE}")
                db.execute("PRAGMA journal_mode=DELETE")
            if (db.execute("PRAGMA journal_mode").fetchone()[0] != "delete"
                    or db.execute("PRAGMA page_size").fetchone()[0] != PAGE_SIZE):
                _fail("unexpected SQLite journal/page settings; HOLD")
            pages = int(limit // PAGE_SIZE)
            if db.execute(f"PRAGMA max_page_count={pages}").fetchone()[0] != pages:
                _fail("SQLite page limit not enforced; HOLD")
            yield db
        finally:
            db.close()  # rolls back an uncommitted transaction, never user-state repair

    @staticmethod
    def _snapshot(db, pin):
        if (db.execute("PRAGMA application_id").fetchone()[0] != APPLICATION_ID
                or db.execute("PRAGMA user_version").fetchone()[0] != 1
                or db.execute("PRAGMA quick_check(1)").fetchall() != [("ok",)]):
            _fail("SQLite format/integrity check failed; HOLD")
        schema = dict(db.execute(
            "SELECT name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"))
        if schema != SCHEMA:
            _fail("SQLite fixture schema changed; HOLD")
        rows = db.execute("SELECT singleton," + ",".join(META_KEYS) + " FROM metadata").fetchall()
        if len(rows) != 1 or rows[0][0] != 1:
            _fail("missing SQLite fixture metadata; HOLD")
        recorded = _pin_validate(dict(zip(META_KEYS, rows[0][1:])))
        if _canonical(recorded) != _canonical(pin):
            _fail("SQLite/anchor head mismatch; no rollback repair or send")
        count, total = db.execute("SELECT count(*),coalesce(sum(length(event)),0) FROM journal").fetchone()
        if (type(count) is not int or count != pin["revision"]
                or type(total) is not int or total != pin["journal_bytes"]):
            _fail("SQLite journal count/size mismatch; HOLD")
        current = state.initial_state(pin["cycle_id"])
        previous = pin["genesis_sha256"]
        heads = [_token(previous)]
        seen = set(heads)
        for revision, prev, digest, raw in db.execute(
                "SELECT revision,previous_sha256,event_sha256,"
                "CASE WHEN length(event)<=? THEN event ELSE NULL END FROM journal ORDER BY revision",
                (MAX_EVENT_BYTES,)):
            if (type(revision) is not int or revision != len(heads)
                    or prev != previous or type(raw) is not bytes or _next_hash(previous, raw) != digest):
                _fail("SQLite event chain broken; HOLD")
            event = _decode(raw)
            if type(event) is not dict or event.get("revision") != revision:
                _fail("SQLite event revision mismatch; HOLD")
            state._apply(current, event)
            token = _token(digest)
            if token in seen:
                _fail("SQLite CAS identity collision; HOLD")
            heads.append(token)
            seen.add(token)
            previous = digest
        if previous != pin["head_sha256"] or current["revision"] != pin["revision"]:
            _fail("SQLite journal head mismatch; HOLD")
        state.validate_state(current)
        return Snapshot(heads[-1], current), heads

    def _observe(self, pin, heads, *, advance=False):
        # Protect a surviving process even when both on-disk files were
        # reverted coherently. A new process still needs an external witness.
        if self._seen_revision is not None and (
                self._seen_revision >= len(heads)
                or heads[self._seen_revision] != self._seen_sha):
            _fail("SQLite process observed rollback or divergent history; HOLD")
        if advance:
            self._seen_revision = pin["revision"]
            self._seen_sha = heads[-1]

    def _read_checked(self):
        try:
            with self._locked():
                pin = _read_anchor(self.path / ANCHOR_NAME)
                if self._identity is not None and self._identity != pin["genesis_sha256"]:
                    _fail("SQLite genesis identity changed; HOLD")
                with self._connection(self.path, pin) as db:
                    db.execute("BEGIN")
                    snapshot, heads = self._snapshot(db, pin)
                    self._observe(pin, heads)
                    db.execute("COMMIT")
                self._observe(pin, heads, advance=True)
                self._identity = pin["genesis_sha256"]
                return snapshot, heads, pin
        except StateStoreError:
            raise
        except (OSError, sqlite3.Error, state.StateError, ValueError, TypeError, UnicodeError, OverflowError):
            _fail()

    @property
    def identity(self):
        _, _, pin = self._read_checked()
        return pin["genesis_sha256"]

    def read(self) -> Snapshot:
        snapshot, _, _ = self._read_checked()
        return snapshot

    def head_at(self, revision: int) -> str:
        _, heads, _ = self._read_checked()
        if type(revision) is not int or not 0 <= revision < len(heads):
            _fail("requested revision is not in verified history; HOLD")
        return heads[revision]

    def verify_ancestor(self, expected_sha: str, revision: int) -> bool:
        _checked_sha(expected_sha)
        return self.head_at(revision) == expected_sha

    def capacity(self):
        _, _, pin = self._read_checked()
        events = pin["max_events"] - pin["revision"]
        size = pin["max_journal_bytes"] - pin["journal_bytes"]
        return {"used_events": pin["revision"], "max_events": pin["max_events"],
                "journal_bytes": pin["journal_bytes"], "max_journal_bytes": pin["max_journal_bytes"],
                "remaining_events": events, "remaining_journal_bytes": size,
                "ordinary_event_headroom": max(0, events - OUTCOME_EVENTS),
                "ordinary_byte_headroom": max(0, size - OUTCOME_BYTES),
                "reserved_outcome_events": OUTCOME_EVENTS, "reserved_outcome_bytes": OUTCOME_BYTES,
                "max_database_bytes": _db_limit(pin), "publication_enabled": False}

    @staticmethod
    def _capacity_check(pin, current, event, raw):
        if len(raw) > MAX_EVENT_BYTES:
            _fail("SQLite event too large; HOLD")
        action = event["action"]
        previous = current["journal"][-1] if current["journal"] else None
        # Resolve one outstanding attempt even near quota. Optionally quarantine
        # the exact media rejected immediately before. Arbitrary expiries/plans
        # cannot consume the outcome reserve while an attempt is unresolved.
        media_followup = (action == "quarantine" and previous is not None
                          and previous["action"] == "reject"
                          and previous["reason"] == "media_invalid"
                          and event["slot_id"] == previous["slot_id"]
                          and event["reason"] == "media_invalid")
        resolution = action in RESOLUTION_ACTIONS or media_followup
        if state._blocked(current) and not resolution:
            _fail("unresolved attempt blocks unrelated SQLite append")
        if resolution and len(raw) > 4096:
            _fail("SQLite outcome exceeds reserved per-event capacity; HOLD")
        reserve_events = 0 if resolution else OUTCOME_EVENTS
        reserve_bytes = 0 if resolution else OUTCOME_BYTES
        if (pin["revision"] + 1 + reserve_events > pin["max_events"]
                or pin["journal_bytes"] + len(raw) + reserve_bytes > pin["max_journal_bytes"]):
            _fail("SQLite logical capacity reserve reached; HOLD before any send")

    def compare_and_swap(self, expected_sha: str, candidate: dict) -> Snapshot:
        """Append exactly one legal event; all uncertain writes raise, never retry."""
        _checked_sha(expected_sha)
        try:
            with self._locked():
                pin = _read_anchor(self.path / ANCHOR_NAME)
                if self._identity != pin["genesis_sha256"]:
                    _fail("SQLite genesis identity changed; HOLD")
                with self._connection(self.path, pin) as db:
                    db.execute("BEGIN IMMEDIATE")
                    current, heads = self._snapshot(db, pin)
                    self._observe(pin, heads, advance=True)
                    if current.sha != expected_sha:
                        raise StateConflict("expected SQLite state SHA lost before CAS")
                    if (type(candidate) is not dict or not isinstance(candidate.get("journal"), list)
                            or len(candidate["journal"]) != pin["revision"] + 1):
                        _fail("SQLite CAS requires exactly one candidate append")
                    frozen = _decode(_canonical(candidate))
                    state.validate_transition(current.state, frozen)
                    event = frozen["journal"][-1]
                    raw = _canonical(event)
                    self._capacity_check(pin, current.state, event, raw)
                    digest = _next_hash(pin["head_sha256"], raw)
                    token = _token(digest)
                    if token in heads:
                        _fail("SQLite CAS identity collision; HOLD")
                    successor = {**pin, "revision": pin["revision"] + 1,
                                 "head_sha256": digest, "journal_bytes": pin["journal_bytes"] + len(raw)}
                    db.execute("INSERT INTO journal VALUES(?,?,?,?)",
                               (successor["revision"], pin["head_sha256"], digest, raw))
                    updated = db.execute("UPDATE metadata SET revision=?, head_sha256=?, journal_bytes=? "
                                         "WHERE singleton=1 AND revision=? AND head_sha256=?",
                                         (successor["revision"], digest, successor["journal_bytes"],
                                          pin["revision"], pin["head_sha256"]))
                    if updated.rowcount != 1:
                        raise StateConflict("expected SQLite metadata head lost")
                    # Replay inside the transaction before commit, then check
                    # actual committed durable bytes again after anchor update.
                    checked, _ = self._snapshot(db, successor)
                    if checked.sha != token or _canonical(checked.state) != _canonical(frozen):
                        _fail("SQLite precommit projection differs; HOLD")
                    db.execute("COMMIT")
                _write_anchor(self.path, successor)
                actual_pin = _read_anchor(self.path / ANCHOR_NAME)
                if _canonical(actual_pin) != _canonical(successor):
                    _fail("SQLite anchor write uncertain; HOLD")
                with self._connection(self.path, actual_pin) as db:
                    db.execute("BEGIN")
                    result, final_heads = self._snapshot(db, actual_pin)
                    self._observe(actual_pin, final_heads)
                    db.execute("COMMIT")
                if result.sha != token or _canonical(result.state) != _canonical(frozen):
                    _fail("SQLite CAS readback uncertain; HOLD")
                self._observe(actual_pin, final_heads, advance=True)
                return result
        except StateStoreError:
            raise
        except (OSError, sqlite3.Error, state.StateError, ValueError, TypeError, UnicodeError, OverflowError):
            _fail("SQLite CAS failed or uncertain; no permission to send; HOLD")
