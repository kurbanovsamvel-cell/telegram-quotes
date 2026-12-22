"""TASK-011 local fixture gate. Never enables live runtime or network transport.

Persist an outstanding marker before reservation in a DIFFERENT private database
from publication state. Only a pinned, independently verified definitive state
result permits a release. Unknown/uncertain operations stop without TTL/reset.

The fsynced high-water anchor detects an incomplete database/anchor update or
rollback of either file alone. It is not a trusted external witness against a
malicious owner restoring BOTH files or the entire filesystem. Such a production
anti-rollback witness and durable hosting require separate approval.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
from uuid import UUID, uuid4

from . import state
from .state_store import Snapshot
from .sqlite_state_store import SQLiteStateStore


DB_NAME = 'gate.sqlite3'
ANCHOR_NAME = 'gate-anchor.json'
_STAGE_NAME = 'gate-anchor.next'
_FORMAT = 'TASK011_LOCAL_FIXTURE_GATE_V1'
_MAX_EVENTS = 100_000
_MAX_EVENT_BYTES = 4096
_MAX_FILE_BYTES = 256 * 1024 * 1024
_RESERVE_BYTES = 128 * 1024
_ZERO = '0' * 64
_SHA40 = re.compile(r'[0-9a-f]{40}')
_SHA64 = re.compile(r'[0-9a-f]{64}')
_SYSTEM_REASONS = frozenset({'auth_invalid', 'target_invalid'})
_TABLE_SQL = '''CREATE TABLE gate_events (
    revision INTEGER PRIMARY KEY CHECK (revision >= 0),
    previous TEXT NOT NULL,
    digest TEXT NOT NULL UNIQUE,
    payload BLOB NOT NULL CHECK (length(payload) <= 4096)
)'''
_NO_UPDATE = "CREATE TRIGGER gate_no_update BEFORE UPDATE ON gate_events BEGIN SELECT RAISE(ABORT, 'append only'); END"
_NO_DELETE = "CREATE TRIGGER gate_no_delete BEFORE DELETE ON gate_events BEGIN SELECT RAISE(ABORT, 'append only'); END"
_SCHEMA = {('table', 'gate_events'): _TABLE_SQL,
           ('trigger', 'gate_no_update'): _NO_UPDATE,
           ('trigger', 'gate_no_delete'): _NO_DELETE}


class GateError(RuntimeError):
    """Fixed safe diagnostic. Do not retry an uncertain gate operation."""


class GateBlocked(GateError):
    """Gate cannot grant or release a fixture marker."""


def _fail(message='fixture gate unavailable or inconsistent; HOLD'):
    raise GateError(message)


def _blocked(message='fixture gate blocked; no transport'):
    raise GateBlocked(message)


def _canonical(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True,
                      separators=(',', ':'), allow_nan=False).encode('ascii')


def _object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            _fail('invalid gate document')
        obj[key] = value
    return obj


def _decode(raw, limit=_MAX_EVENT_BYTES):
    if type(raw) is not bytes or not 0 < len(raw) <= limit:
        _fail('invalid gate document')
    try:
        value = json.loads(raw.decode('ascii'), object_pairs_hook=_object)
        if _canonical(value) != raw:
            _fail('invalid canonical gate document')
        return value
    except GateError:
        raise
    except Exception:
        _fail('invalid gate document')


def _uuid(value):
    try:
        if type(value) is not str:
            _fail('invalid fixture identity')
        parsed = UUID(value)
        if str(parsed) != value or parsed.version not in (4, 5):
            _fail('invalid fixture identity')
        return value
    except (ValueError, AttributeError):
        _fail('invalid fixture identity')


def _hex(value, pattern):
    if type(value) is not str or pattern.fullmatch(value) is None or set(value) == {'0'}:
        _fail('invalid fixture state hash')
    return value


def _revision(value):
    if type(value) is not int or not 0 <= value <= 2**63 - 4:
        _fail('invalid fixture revision')
    return value


def _shape(value, fields):
    if type(value) is not dict or set(value) != set(fields):
        _fail('invalid gate event shape')


@dataclass(frozen=True)
class Lease:
    run_id: str
    slot_id: str
    attempt_id: str
    expected_state_sha: str
    expected_revision: int
    store_identity: str

    def __post_init__(self):
        _uuid(self.run_id)
        _uuid(self.slot_id)
        _uuid(self.attempt_id)
        _hex(self.expected_state_sha, _SHA40)
        _revision(self.expected_revision)
        _hex(self.store_identity, _SHA64)


@dataclass(frozen=True)
class GateStatus:
    gate_id: str
    store_identity: str
    revision: int
    head: str
    armed: bool
    held: bool
    outstanding: Lease | None

    @property
    def blocked(self) -> bool:
        return self.held or self.outstanding is not None


def _lease(value):
    _shape(value, {'run_id', 'slot_id', 'attempt_id', 'expected_state_sha', 'expected_revision', 'store_identity'})
    return Lease(**value)


def _digest(previous, payload):
    return hashlib.sha256(_FORMAT.encode('ascii') + b'\0' + previous.encode('ascii') + b'\0' + payload).hexdigest()


def _fold(rows):
    """Revalidate the whole tiny audit chain, including transition semantics."""
    previous = _ZERO
    result = None
    manual_hold = False
    used_attempts = set()
    count = 0
    for revision, prev, digest, raw in rows:
        if count >= _MAX_EVENTS or type(revision) is not int or revision != count or prev != previous:
            _fail('gate journal discontinuity')
        event = _decode(raw)
        if digest != _digest(previous, raw):
            _fail('gate journal digest mismatch')
        if type(event) is not dict or type(event.get('revision')) is not int or event['revision'] != revision:
            _fail('gate revision mismatch')
        action = event.get('action')
        if revision == 0:
            _shape(event, {'action', 'revision', 'gate_id', 'store_identity'})
            if action != 'initialize':
                _fail('gate genesis missing')
            result = GateStatus(_uuid(event['gate_id']), _hex(event['store_identity'], _SHA64),
                                revision, digest, False, True, None)
        else:
            if result is None:
                _fail('gate genesis missing')
            armed, held, outstanding = result.armed, result.held, result.outstanding
            if action == 'arm':
                _shape(event, {'action', 'revision'})
                if armed or manual_hold or revision != 1 or outstanding is not None:
                    _fail('invalid arm transition')
                armed, held = True, False
            elif action == 'hold':
                _shape(event, {'action', 'revision'})
                if manual_hold:
                    _fail('invalid repeated manual hold transition')
                manual_hold, held = True, True
            elif action == 'acquire':
                _shape(event, {'action', 'revision', 'lease'})
                lease = _lease(event['lease'])
                if (not armed or held or outstanding is not None or lease.attempt_id in used_attempts
                        or lease.store_identity != result.store_identity):
                    _fail('invalid acquire transition')
                outstanding = lease
                used_attempts.add(lease.attempt_id)
            elif action == 'release':
                _shape(event, {'action', 'revision', 'lease', 'result_sha', 'result_revision', 'outcome'})
                leased = _lease(event['lease'])
                if not armed or held or leased != outstanding:
                    _fail('invalid release transition')
                _hex(event['result_sha'], _SHA40)
                if (_revision(event['result_revision']) not in {leased.expected_revision + 2, leased.expected_revision + 3}
                        or event['result_sha'] == leased.expected_state_sha
                        or event['outcome'] not in {'confirmed', 'rejected'}):
                    _fail('invalid release evidence')
                outstanding = None
            else:
                _fail('invalid gate action')
            result = GateStatus(result.gate_id, result.store_identity, revision,
                                digest, armed, held, outstanding)
        previous = digest
        count += 1
    if result is None:
        _fail('gate genesis missing')
    return result, used_attempts, manual_hold


def _anchor(status):
    return {'format': _FORMAT, 'gate_id': status.gate_id, 'store_identity': status.store_identity,
            'revision': status.revision, 'head': status.head}


def _checked_root(root):
    try:
        path = Path(os.path.abspath(os.fspath(root)))
        if path.resolve(strict=True) != path:
            _fail('gate directory must not contain symlink components')
        source = Path(__file__).resolve().parents[2]
        if path.is_relative_to(source) or source.is_relative_to(path):
            _fail('gate directory must be outside repository')
        for ancestor in (path, *path.parents):
            if (ancestor / '.git').exists() or (ancestor / '.git').is_symlink():
                _fail('gate directory must not be in a worktree')
            if ancestor.is_symlink():
                _fail('unsafe gate directory')
        info = path.stat(follow_symlinks=False)
        if (not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700
                or info.st_uid != os.getuid()):
            _fail('gate directory must be existing owner-only 0700')
        return path
    except GateError:
        raise
    except Exception:
        _fail('gate directory unavailable')


def _safe_stat(fd, name):
    info = os.stat(name, dir_fd=fd, follow_symlinks=False)
    if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_uid != os.getuid() or info.st_nlink != 1 or info.st_size > _MAX_FILE_BYTES):
        _fail('unsafe or oversized gate file')
    return info


def _read_anchor(fd):
    _safe_stat(fd, ANCHOR_NAME)
    with os.fdopen(os.open(ANCHOR_NAME, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd), 'rb') as handle:
        return _decode(handle.read(_MAX_EVENT_BYTES + 1))


def _write_anchor(fd, status):
    # Do NOT remove a partial stage on error. Unexpected stage => fail closed.
    raw = _canonical(_anchor(status))
    with os.fdopen(os.open(_STAGE_NAME, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                          0o600, dir_fd=fd), 'wb') as handle:
        handle.write(raw)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(_STAGE_NAME, ANCHOR_NAME, src_dir_fd=fd, dst_dir_fd=fd)
    os.fsync(fd)


class DurableGate:
    """Independent durable fixture gate. No production transport or reset API."""

    def __init__(self, root: Path):
        self.root = _checked_root(root)
        self.path = self.root / DB_NAME
        info = self.root.stat()
        self._directory_inode = (info.st_dev, info.st_ino)
        self._pinned_gate = None
        self.status()  # constructor cannot silently recreate damaged state

    @classmethod
    def initialize(cls, root: Path, *, store_identity: str, confirm_offline: bool):
        if confirm_offline is not True:
            _blocked('explicit local fixture initialization required')
        identity = _hex(store_identity, _SHA64)
        instance = object.__new__(cls)
        instance.root = _checked_root(root)
        instance.path = instance.root / DB_NAME
        info = instance.root.stat()
        instance._directory_inode = (info.st_dev, info.st_ino)
        instance._pinned_gate = None
        with instance._locked(write=True, init=True) as fd:
            # SQLite never creates the file; exclusive owner-only allocation is
            # done before connecting in mode=rw. Partial init is not repairable.
            created = os.open(DB_NAME, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                              0o600, dir_fd=fd)
            os.close(created)
            with instance._connection() as db:
                db.execute('BEGIN IMMEDIATE')
                db.execute(_TABLE_SQL)
                db.execute(_NO_UPDATE)
                db.execute(_NO_DELETE)
                raw = _canonical({'action': 'initialize', 'revision': 0,
                                  'gate_id': str(uuid4()), 'store_identity': identity})
                digest = _digest(_ZERO, raw)
                db.execute('INSERT INTO gate_events VALUES (?,?,?,?)', (0, _ZERO, digest, raw))
                current, _, _ = _fold(db.execute('SELECT revision,previous,digest,payload FROM gate_events ORDER BY revision'))
                db.execute('COMMIT')
                _write_anchor(fd, current)
                checked, _, _ = instance._read_verified(db, fd)
                if checked != current:
                    _fail('gate genesis verification failed')
        return cls(root)

    @contextmanager
    def _locked(self, *, write=False, init=False):
        fd = None
        try:
            if _checked_root(self.root) != self.root:
                _fail('gate root changed')
            fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            info = os.fstat(fd)
            if (stat.S_IMODE(info.st_mode) != 0o700 or info.st_uid != os.getuid()
                    or (info.st_dev, info.st_ino) != self._directory_inode):
                _fail('gate directory permissions changed')
            fcntl.flock(fd, (fcntl.LOCK_EX if write else fcntl.LOCK_SH) | fcntl.LOCK_NB)
            names = set(os.listdir(fd))
            if init:
                if names:
                    _blocked('gate initialization requires empty fixture directory')
            else:
                if not {DB_NAME, ANCHOR_NAME} <= names or not names <= {DB_NAME, ANCHOR_NAME, DB_NAME + '-journal'}:
                    _fail('gate files missing or unexpected; HOLD')
                for name in names:
                    _safe_stat(fd, name)
            yield fd
        except GateError:
            raise
        except Exception:
            _fail()
        finally:
            if fd is not None:
                os.close(fd)

    @contextmanager
    def _connection(self):
        db = None
        try:
            db = sqlite3.connect(self.path.as_uri() + '?mode=rw', uri=True,
                                 isolation_level=None, timeout=1.0)
            if db.execute('PRAGMA journal_mode').fetchone() != ('delete',):
                _fail('unexpected fixture database journal mode')
            db.execute('PRAGMA synchronous=EXTRA')
            if db.execute('PRAGMA synchronous').fetchone() != (3,):
                _fail('fixture database sync unavailable')
            db.execute('PRAGMA trusted_schema=OFF')
            yield db
        except GateError:
            raise
        except Exception:
            _fail()
        finally:
            if db is not None:
                db.close()

    def _read_verified(self, db, fd):
        _safe_stat(fd, DB_NAME)
        schema = {(kind, name): sql for kind, name, sql in
                  db.execute("SELECT type,name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'")}
        if schema != _SCHEMA or db.execute('PRAGMA quick_check(1)').fetchone() != ('ok',):
            _fail('invalid fixture database schema or integrity')
        current, attempts, manual_hold = _fold(db.execute(
            'SELECT revision,previous,digest,payload FROM gate_events ORDER BY revision'))
        if _canonical(_anchor(current)) != _canonical(_read_anchor(fd)):
            _fail('gate high-water anchor mismatch; HOLD')
        identity = (current.gate_id, current.store_identity)
        if self._pinned_gate is not None and identity != self._pinned_gate:
            _fail('fixture gate identity changed; HOLD')
        self._pinned_gate = identity
        return current, attempts, manual_hold

    def status(self) -> GateStatus:
        with self._locked() as fd, self._connection() as db:
            current, _, _ = self._read_verified(db, fd)
            return current

    def _append(self, db, fd, current, action, **fields):
        if current.revision + 1 >= _MAX_EVENTS:
            _fail('gate audit capacity exhausted; HOLD')
        raw = _canonical({'action': action, 'revision': current.revision + 1, **fields})
        if len(raw) > _MAX_EVENT_BYTES:
            _fail('gate event capacity exceeded')
        digest = _digest(current.head, raw)
        db.execute('INSERT INTO gate_events VALUES (?,?,?,?)',
                   (current.revision + 1, current.head, digest, raw))
        expected, _, _ = _fold(db.execute('SELECT revision,previous,digest,payload FROM gate_events ORDER BY revision'))
        db.execute('COMMIT')
        _write_anchor(fd, expected)
        verified, _, _ = self._read_verified(db, fd)
        if verified != expected:
            _fail('gate commit verification failed')
        return verified

    def arm(self, *, confirm_fixture: bool = False) -> GateStatus:
        """One initial fixture-only arm; no rearm after manual/uncertain HOLD."""
        if confirm_fixture is not True:
            _blocked('explicit fixture-only arm confirmation required')
        with self._locked(write=True) as fd, self._connection() as db:
            db.execute('BEGIN IMMEDIATE')
            current, _, manual = self._read_verified(db, fd)
            if current.armed or manual or current.revision != 0:
                _blocked('fixture gate cannot be rearmed')
            return self._append(db, fd, current, 'arm')

    def acquire(self, *, run_id: str, slot_id: str, attempt_id: str,
                expected_state_sha: str, expected_revision: int) -> Lease:
        """Persist marker before reservation. No lease TTL or duplicate attempt."""
        with self._locked(write=True) as fd, self._connection() as db:
            db.execute('BEGIN IMMEDIATE')
            current, attempts, _ = self._read_verified(db, fd)
            lease = Lease(run_id, slot_id, attempt_id, expected_state_sha, expected_revision, current.store_identity)
            if current.blocked or not current.armed or attempt_id in attempts:
                _blocked()
            # Leave two audit records and physical headroom for resolution/HOLD.
            if (current.revision + 3 >= _MAX_EVENTS
                    or _safe_stat(fd, DB_NAME).st_size > _MAX_FILE_BYTES - _RESERVE_BYTES):
                _blocked('gate audit capacity insufficient; HOLD')
            verified = self._append(db, fd, current, 'acquire', lease=asdict(lease))
            if verified.outstanding != lease:
                _fail('gate acquisition not verified')
            return lease

    def verify_active(self, lease: Lease) -> GateStatus:
        """Check exact verified marker before reserve and immediately before send."""
        if type(lease) is not Lease:
            _blocked('invalid fixture lease')
        current = self.status()
        if not current.armed or current.held or current.outstanding != lease:
            _blocked('fixture marker is not active')
        return current

    def hold(self) -> GateStatus:
        """Sticky operator stop; does not discard an outstanding marker."""
        with self._locked(write=True) as fd, self._connection() as db:
            db.execute('BEGIN IMMEDIATE')
            current, _, manual = self._read_verified(db, fd)
            if manual:
                db.execute('ROLLBACK')
                return current
            return self._append(db, fd, current, 'hold')

    @staticmethod
    def _definitive_result(lease, store, expected_result_sha, identity):
        """Read exact anchored result; only reserve→definitive result (+ quarantine)."""
        try:
            if store.identity != identity or store.head_at(lease.expected_revision) != lease.expected_state_sha:
                _blocked('fixture state identity or prior head mismatch')
            snap = store.read()
            if type(snap) is not Snapshot or snap.sha != expected_result_sha:
                _blocked('result readback not exact')
            state.validate_state(snap.state)
            end = snap.state['revision']
            events = snap.state['journal'][lease.expected_revision:]
            if end not in {lease.expected_revision + 2, lease.expected_revision + 3} or len(events) not in {2, 3}:
                _blocked('unexpected state revision progression')
            reserve, terminal = events[:2]
            if reserve['action'] not in {'reserve', 'reserve_scheduled'} or terminal['action'] not in {'confirm', 'reject'}:
                _blocked('state outcome is not definitive')
            for event in (reserve, terminal):
                if any(event.get(name) != getattr(lease, name) for name in ('run_id', 'slot_id', 'attempt_id')):
                    _blocked('result belongs to another fixture attempt')
            if terminal['action'] == 'reject' and terminal.get('reason') in _SYSTEM_REASONS:
                _blocked('configuration failure requires persistent HOLD')
            if terminal['action'] == 'reject' and terminal.get('reason') == 'media_invalid':
                if (len(events) != 3 or events[2]['action'] != 'quarantine'
                        or events[2]['slot_id'] != lease.slot_id or events[2]['run_id'] != lease.run_id
                        or events[2]['reason'] != 'media_invalid'):
                    _blocked('media quarantine not definitively verified')
            elif len(events) != 2:
                _blocked('unrelated state event follows result')
            if any(slot['status'] in {'reserved', 'unknown'} for slot in snap.state['plan_slots']):
                _blocked('unresolved state blocks fixture release')
            if store.head_at(end) != expected_result_sha:
                _blocked('result state changed during verification')
            reread = store.read()
            if (type(reread) is not Snapshot or reread.sha != expected_result_sha
                    or state.encode_state(reread.state) != state.encode_state(snap.state)):
                _blocked('result state changed during verification')
            return end, 'confirmed' if terminal['action'] == 'confirm' else 'rejected'
        except GateError:
            raise
        except Exception:
            _blocked('unverified fixture state result; marker retained')

    def resolve(self, lease: Lease, *, store: SQLiteStateStore, expected_result_sha: str) -> GateStatus:
        """Release only after verified exact definitive result; never unknown/manual hold."""
        if type(lease) is not Lease:
            _blocked('invalid fixture lease')
        if type(store) is not SQLiteStateStore:
            _blocked('verified local SQLite fixture required')
        _hex(expected_result_sha, _SHA40)
        if expected_result_sha == lease.expected_state_sha:
            _blocked('result head did not advance')
        with self._locked(write=True) as fd, self._connection() as db:
            db.execute('BEGIN IMMEDIATE')
            current, _, _ = self._read_verified(db, fd)
            if current.held or not current.armed or current.outstanding != lease:
                _blocked('fixture marker cannot be released')
            revision, outcome = self._definitive_result(lease, store, expected_result_sha, current.store_identity)
            return self._append(db, fd, current, 'release', lease=asdict(lease),
                                result_sha=expected_result_sha, result_revision=revision, outcome=outcome)
