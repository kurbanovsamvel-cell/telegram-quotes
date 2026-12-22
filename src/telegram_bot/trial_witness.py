"""Independent, persistent owner-disk witness for the bounded manual pilot.
POSIX only. A trusted private directory on a separate persistent disk is required.
No recovery, unlock or auto-initialization from Git; uncertainty leaves HOLD.
"""
from __future__ import annotations

import os
from pathlib import Path
import stat
from uuid import uuid4

from . import sharded_git_journal as journal
from .remote_sharded_trial import Anchor, _anchor, MAX_REVISION
from .state_store import StateStoreError

MAX_FILE = 4096


def _check(ok):
    if not ok:
        raise StateStoreError("independent trial witness unavailable or pending; HOLD")


def _encode(anchor):
    _anchor(anchor)
    w = anchor.witness
    return journal._encode({"commit": anchor.commit, "store_id": w.store_id,
                            "revision": w.revision, "chain": w.chain})


def _decode(raw):
    a = journal._decode(raw, MAX_FILE)
    _check(type(a) is dict and set(a) == {"commit", "store_id", "revision", "chain"})
    return _anchor(Anchor(a["commit"], journal.Witness(a["store_id"], a["revision"], a["chain"])))


class LocalTrialWitness:
    """Atomic anchor with a synced exclusive pending marker across process restarts."""
    def __init__(self, path):
        p = Path(path)
        _check(os.name == "posix" and p.is_absolute() and p == p.resolve())
        info = p.lstat()
        _check(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and info.st_mode & 0o077 == 0)
        self.path = p

    def _dir(self):
        fd = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        info = os.fstat(fd)
        if not (info.st_uid == os.getuid() and info.st_mode & 0o077 == 0):
            os.close(fd)
            _check(False)
        return fd

    def _read(self, d, name):
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=d)
        try:
            s = os.fstat(fd)
            _check(stat.S_ISREG(s.st_mode) and s.st_uid == os.getuid() and s.st_nlink == 1
                   and s.st_mode & 0o077 == 0 and 0 < s.st_size <= MAX_FILE)
            with os.fdopen(fd, "rb", closefd=False) as f:
                raw = f.read(MAX_FILE+1)
            _check(len(raw) == s.st_size)
            return raw
        finally:
            os.close(fd)

    def _new(self, d, name, raw):
        _check(0 < len(raw) <= MAX_FILE)
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=d)
        try:
            with os.fdopen(fd, "wb", closefd=False) as f:
                f.write(raw)
                f.flush()
                os.fsync(fd)
        finally:
            os.close(fd)
        os.fsync(d)

    def _only_anchor(self, d):
        _check(set(os.listdir(d)) == {"anchor.json"})

    @classmethod
    def initialize(cls, path, *, anchor, confirm=False):
        _check(confirm is True and _anchor(anchor).witness.revision == 0)
        obj = cls(path)
        d = obj._dir()
        try:
            _check(not os.listdir(d))
            obj._new(d, "anchor.json", _encode(anchor))
        finally:
            os.close(d)
        _check(obj.read() == anchor)
        return obj

    def read(self):
        try:
            d = self._dir()
            try:
                self._only_anchor(d)
                a = _decode(self._read(d, "anchor.json"))
                self._only_anchor(d)
                return a
            finally:
                os.close(d)
        except Exception:
            raise StateStoreError("independent trial witness unavailable or pending; HOLD") from None

    def begin(self, old, target):
        _anchor(old)
        _check(type(target) is journal.Witness and target.store_id == old.witness.store_id
               and target.revision == old.witness.revision + 1 <= MAX_REVISION)
        ticket = str(uuid4())
        # Candidate chain is pinned BEFORE the remote mutation, even across a crash.
        marker = journal._encode({"ticket": ticket, "before": _encode(old).decode(),
                                 "next": {"store_id": target.store_id, "revision": target.revision,
                                          "chain": target.chain}})
        d = self._dir()
        try:
            self._only_anchor(d)
            _check(_decode(self._read(d, "anchor.json")) == old)
            self._new(d, "pending.json", marker)
            _check(set(os.listdir(d)) == {"anchor.json", "pending.json"})
            _check(_decode(self._read(d, "anchor.json")) == old)
            return ticket
        finally:
            os.close(d)

    def finish(self, ticket, updated):
        _anchor(updated)
        d = self._dir()
        try:
            _check(set(os.listdir(d)) == {"anchor.json", "pending.json"})
            p = journal._decode(self._read(d, "pending.json"), MAX_FILE)
            _check(type(p) is dict and set(p) == {"ticket", "before", "next"}
                   and p["ticket"] == ticket)
            old = _decode(p["before"].encode())
            w = updated.witness
            _check(_decode(self._read(d, "anchor.json")) == old and updated.commit != old.commit
                   and p["next"] == {"store_id": w.store_id, "revision": w.revision, "chain": w.chain})
            self._new(d, "next.json", _encode(updated))
            os.replace("next.json", "anchor.json", src_dir_fd=d, dst_dir_fd=d)
            os.fsync(d)
            _check(_decode(self._read(d, "anchor.json")) == updated)
            os.unlink("pending.json", dir_fd=d)
            os.fsync(d)
        finally:
            os.close(d)
