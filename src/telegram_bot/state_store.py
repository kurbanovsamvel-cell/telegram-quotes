"""Local-only Git state CAS prototype; no remote transport or production adapter."""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import subprocess
from typing import Protocol

from .state import StateError, decode_state, encode_state, initial_state, validate_transition

REF = "refs/heads/bot-state"
ZERO_SHA = "0" * 40
SHA = re.compile(r"[0-9a-f]{40}")
MARKER = ".task002-local-state"
MARKER_CONTENT = b"telegram-quotes TASK-002 local-only prototype\n"


class StateStoreError(StateError):
    """Persistence failure/uncertain result. Callers must fail closed."""


class StateConflict(StateStoreError):
    """Expected state SHA lost. No permission to send; reread for diagnosis."""


@dataclass(frozen=True)
class Snapshot:
    sha: str
    state: dict


class StateStore(Protocol):
    def read(self) -> Snapshot: ...
    def compare_and_swap(self, expected_sha: str, candidate: dict) -> Snapshot: ...


def _checked_sha(value):
    if not isinstance(value, str) or not SHA.fullmatch(value) or value == ZERO_SHA:
        raise StateStoreError("invalid state commit SHA")
    return value


def _git_env():
    # Construct minimal local Git environment; do not inherit credentials, Git
    # overrides, remotes, hooks, global/system config, or prompts.
    return {"PATH": os.defpath if "PATH" not in os.environ else os.environ["PATH"],
            "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0", "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": "",
            "GIT_AUTHOR_NAME": "TASK-002 local prototype", "GIT_AUTHOR_EMAIL": "local@example.invalid",
            "GIT_COMMITTER_NAME": "TASK-002 local prototype", "GIT_COMMITTER_EMAIL": "local@example.invalid"}


def _run_local(args, data=None):
    try:
        return subprocess.run(["git", "-c", f"core.hooksPath={os.devnull}",
                               "-c", "core.fsync=committed", *args], input=data,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              env=_git_env(), timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        raise StateStoreError("local Git unavailable or command outcome uncertain") from None


class LocalGitStateStore:
    """Only a self-created isolated bare repository, never a production checkout.

    Tests use TemporaryDirectory. The marker is a guardrail, not an access-control
    boundary against a hostile local filesystem or someone invoking Git directly.
    No reset/recovery method and no network commands exist in this adapter.
    """

    def __init__(self, path: Path):
        path = Path(path)
        if path.is_symlink():
            raise StateStoreError("local state repo must not be a symlink")
        self.path = path.resolve()
        try:
            marker = self.path / MARKER
            if marker.is_symlink() or marker.read_bytes() != MARKER_CONTENT:
                raise StateStoreError("not an explicitly initialized local state fixture")
        except OSError:
            raise StateStoreError("not an explicitly initialized local state fixture") from None
        if self._git("rev-parse", "--is-bare-repository") != b"true\n" or self._git("remote").strip():
            raise StateStoreError("local state repo must be bare and have no remotes")

    @classmethod
    def initialize(cls, path: Path, *, cycle_id: str) -> LocalGitStateStore:
        """Explicit genesis fixture. Existing/missing/corrupt stores never reset."""
        genesis = initial_state(cycle_id)
        path = Path(path)
        if path.exists() or path.is_symlink():
            raise StateStoreError("initialization requires an absent path; no overwrite")
        try:
            path.mkdir(mode=0o700)
        except OSError:
            raise StateStoreError("cannot create isolated local repo") from None
        path = path.resolve()
        result = _run_local(["init", "--bare", "--object-format=sha1", "--template=", str(path)])
        if result.returncode:
            raise StateStoreError("local init failed; do not silently retry/reset")
        try:
            (path / MARKER).write_bytes(MARKER_CONTENT)
        except OSError:
            raise StateStoreError("local marker write failed") from None
        store = cls(path)
        commit = store._commit(genesis, None)
        store._git("update-ref", REF, commit, ZERO_SHA)
        snapshot = store.read()
        if snapshot.sha != commit:
            raise StateStoreError("genesis ref verification failed")
        return store

    def _invoke(self, *args, data=None):
        return _run_local([f"--git-dir={self.path}", *args], data)

    def _git(self, *args, data=None):
        result = self._invoke(*args, data=data)
        if result.returncode:
            # Never include raw Git stderr, arguments, or user values in errors.
            raise StateStoreError("local Git state operation failed")
        return result.stdout

    def _head(self):
        result = self._invoke("show-ref", "--verify", "--hash", REF)
        if result.returncode:
            raise StateStoreError("state ref missing or unreadable; explicit release recovery required")
        try:
            return _checked_sha(result.stdout.decode("ascii").strip())
        except UnicodeError:
            raise StateStoreError("invalid state ref output") from None

    def _read_commit(self, head):
        if self._git("cat-file", "-t", head) != b"commit\n":
            raise StateStoreError("state ref is not a commit")
        tree = self._git("ls-tree", head)
        if not re.fullmatch(rb"100644 blob [0-9a-f]{40}\tstate\.json\n", tree):
            raise StateStoreError("state commit tree must contain only regular state.json")
        data = self._git("cat-file", "blob", f"{head}:state.json")
        return decode_state(data)

    def read(self) -> Snapshot:
        head = self._head()
        current = self._read_commit(head)
        try:
            parents = self._git("rev-list", "--parents", "-n", "1", head).decode("ascii").split()
        except UnicodeError:
            raise StateStoreError("invalid state parent output") from None
        if not parents or parents[0] != head or len(parents) > 2:
            raise StateStoreError("state history must be a linear commit chain")
        if len(parents) == 1:
            if current["revision"] != 0:
                raise StateStoreError("non-genesis state commit lacks parent")
        else:
            parent = self._read_commit(_checked_sha(parents[1]))
            validate_transition(parent, current)
        return Snapshot(head, current)

    def _object_sha(self, output):
        try:
            return _checked_sha(output.decode("ascii").strip())
        except UnicodeError:
            raise StateStoreError("invalid local Git object SHA") from None

    def _commit(self, candidate, parent):
        blob = self._object_sha(self._git("hash-object", "-w", "--stdin", data=encode_state(candidate)))
        tree = self._object_sha(self._git("mktree", data=f"100644 blob {blob}\tstate.json\n".encode("ascii")))
        args = ["commit-tree", tree]
        if parent is not None:
            args += ["-p", _checked_sha(parent)]
        return self._object_sha(self._git(*args, data=b"TASK-002 state journal append\n"))

    def compare_and_swap(self, expected_sha: str, candidate: dict) -> Snapshot:
        _checked_sha(expected_sha)
        current = self.read()
        if current.sha != expected_sha:
            raise StateConflict("expected state SHA lost before CAS")
        validate_transition(current.state, candidate)
        # Freeze the candidate before object creation; caller must not mutate it.
        frozen = decode_state(encode_state(candidate))
        validate_transition(current.state, frozen)
        commit = self._commit(frozen, expected_sha)
        result = self._invoke("update-ref", REF, commit, expected_sha)
        if result.returncode:
            # Another writer could have won, or outcome may be uncertain. Never
            # retry automatically or return success even when this commit is read.
            if self._head() != expected_sha:
                raise StateConflict("expected state SHA lost or CAS outcome uncertain")
            raise StateStoreError("state CAS failed; no permission to send")
        # Successful update + readback of exact resulting ref are both required.
        readback = self.read()
        if readback.sha != commit or encode_state(readback.state) != encode_state(frozen):
            raise StateStoreError("state CAS readback changed/uncertain; no permission to send")
        return readback
