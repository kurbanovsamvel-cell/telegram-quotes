"""TASK-008 GitHub CAS adapter, exposed only by explicit injected DEV executor.

No network/credential/CLI implementation, branch creation, reset, deletion, or
retry exists here. The executor is a trust boundary: it must return the strict,
bounded, decoded GraphQL envelope, not follow redirects or perform retries.
The offline flag is a guardrail, not an access-control boundary against someone
who deliberately injects a real transport. Release authorization is separate.
"""
from __future__ import annotations

import base64
import hashlib
from typing import Callable

from .state import decode_state, encode_state, validate_transition
from .state_store import REF, SHA, ZERO_SHA, Snapshot, StateConflict, StateStoreError

OWNER = "kurbanovsamvel-cell"
REPO = "telegram-quotes"
REPOSITORY = f"{OWNER}/{REPO}"
BRANCH = "bot-state"  # GraphQL CommittableBranch.branchName; REF is for reads
STATE_PATH = "state.json"
MAX_STATE_BYTES = 1_048_576  # conservative DEV cap; never truncate/compact automatically
COMMIT_HEADLINE = "Append publication state journal"

# One GraphQL response pins the ref target and resolves its immutable parent and
# tree objects, rather than making separate requests for mutable branch contents.
# GitHub Git SHA-1 object checks bind returned UTF-8 bytes to reported blob/tree IDs.
READ_QUERY = """
query ReadPublicationState($owner: String!, $name: String!, $ref: String!) {
  repository(owner: $owner, name: $name) {
    nameWithOwner
    ref(qualifiedName: $ref) {
      name
      prefix
      target {
        __typename
        ... on Commit {
          ...StateCommit
          parents(first: 2) { totalCount nodes { ...StateCommit } }
        }
      }
    }
  }
}
fragment StateCommit on Commit {
  oid
  repository { nameWithOwner }
  tree {
    oid
    entries {
      name mode type oid
      object {
        __typename
        ... on Blob { oid byteSize isBinary isTruncated text }
      }
    }
  }
}
"""

# expectedHeadOid is GitHub's atomic branch-head compare-and-swap precondition.
# There is intentionally no createRef/updateRef/deleteRef nor force/push fallback.
CAS_MUTATION = """
mutation AppendPublicationState($input: CreateCommitOnBranchInput!) {
  createCommitOnBranch(input: $input) {
    commit {
      oid
      repository { nameWithOwner }
      parents(first: 2) { totalCount nodes { oid } }
    }
  }
}
"""


GraphQLExecutor = Callable[[str, dict], dict]


def _object(value, *keys):
    if type(value) is not dict or set(value) != set(keys):
        raise StateStoreError("invalid GitHub state response structure")
    return value


def _sha(value):
    if type(value) is not str or not SHA.fullmatch(value) or value == ZERO_SHA:
        raise StateStoreError("invalid GitHub state object SHA")
    return value


def _repository(value):
    if _object(value, "nameWithOwner")["nameWithOwner"] != REPOSITORY:
        raise StateStoreError("unexpected GitHub state repository")


def _object_oid(kind: bytes, raw: bytes) -> str:
    # SHA-1 here is the Git object format, not a new secret/hash scheme.
    return hashlib.sha1(kind + b" " + str(len(raw)).encode("ascii") + b"\x00" + raw,
                        usedforsecurity=False).hexdigest()


def _parents(value):
    connection = _object(value, "totalCount", "nodes")
    count, nodes = connection["totalCount"], connection["nodes"]
    if type(count) is not int or count not in (0, 1) or type(nodes) is not list or len(nodes) != count:
        raise StateStoreError("GitHub state history must be a linear commit chain")
    return nodes


def _bounded_decode(raw: bytes) -> dict:
    if not raw or len(raw) > MAX_STATE_BYTES:
        raise StateStoreError("GitHub state outside DEV size limit")
    try:
        state = decode_state(raw)
        # CAS uses exact canonical bytes; reject normalization of altered blobs.
        canonical = encode_state(state)
    except Exception:
        raise StateStoreError("invalid GitHub state journal") from None
    if canonical != raw:
        raise StateStoreError("GitHub state bytes are not canonical")
    return state


def _read_commit(value, *, head=False):
    fields = ("oid", "repository", "tree", "__typename", "parents") if head else ("oid", "repository", "tree")
    commit = _object(value, *fields)
    if head and commit["__typename"] != "Commit":
        raise StateStoreError("GitHub state ref is not a commit")
    oid = _sha(commit["oid"])
    _repository(commit["repository"])
    tree = _object(commit["tree"], "oid", "entries")
    tree_oid = _sha(tree["oid"])
    entries = tree["entries"]
    if type(entries) is not list or len(entries) != 1:
        raise StateStoreError("GitHub state tree must contain only regular state.json")
    entry = _object(entries[0], "name", "mode", "type", "oid", "object")
    if (entry["name"] != STATE_PATH or type(entry["mode"]) is not int
            or entry["mode"] != 0o100644 or entry["type"] != "blob"):
        raise StateStoreError("GitHub state tree must contain only regular state.json")
    blob_oid = _sha(entry["oid"])
    blob = _object(entry["object"], "__typename", "oid", "byteSize", "isBinary", "isTruncated", "text")
    if (blob["__typename"] != "Blob" or _sha(blob["oid"]) != blob_oid
            or blob["isBinary"] is not False or blob["isTruncated"] is not False
            or type(blob["byteSize"]) is not int or not 0 < blob["byteSize"] <= MAX_STATE_BYTES
            or type(blob["text"]) is not str or len(blob["text"]) > MAX_STATE_BYTES):
        raise StateStoreError("invalid, truncated, binary or oversized GitHub state blob")
    try:
        raw = blob["text"].encode("utf-8")
    except UnicodeError:
        raise StateStoreError("invalid GitHub state UTF-8") from None
    if (len(raw) != blob["byteSize"] or _object_oid(b"blob", raw) != blob_oid
            or _object_oid(b"tree", b"100644 state.json\x00" + bytes.fromhex(blob_oid)) != tree_oid):
        raise StateStoreError("GitHub state blob/tree identity mismatch")
    return Snapshot(oid, _bounded_decode(raw))


class RemoteGitStateStore:
    """Pinned GitHub StateStore using only injected GraphQL calls.

    This is not a production client. Explicit DEV simulation plus a trusted,
    bounded executor are required. No genesis/repair operations are provided.
    Head and its immediate parent are validated on every read; journal replay
    validates all embedded events, but is not a full remote history audit.
    """

    def __init__(self, *, execute: GraphQLExecutor, offline_simulation: bool = False):
        if offline_simulation is not True or not callable(execute):
            raise StateStoreError("explicit GitHub offline simulation executor required")
        self._execute = execute

    def _call(self, query, variables, field, *, mutation=False):
        # Reject any GraphQL errors (even with partial data), missing/null data,
        # exception and ill-defined result. No exception/response body is logged.
        failure = ("GitHub state CAS failed or outcome uncertain; no permission to send"
                   if mutation else "GitHub state read failed; no permission to send")
        try:
            envelope = self._execute(query, variables)
            if type(envelope) is not dict or set(envelope) not in ({"data"}, {"data", "extensions"}):
                raise StateStoreError(failure)
            if "extensions" in envelope and type(envelope["extensions"]) is not dict:
                raise StateStoreError(failure)
            data = _object(envelope["data"], field)
            if type(data[field]) is not dict:
                raise StateStoreError(failure)
            return data[field]
        except Exception:
            raise StateStoreError(failure) from None

    def _read_verified(self):
        repository = _object(self._call(READ_QUERY, {"owner": OWNER, "name": REPO, "ref": REF}, "repository"),
                             "nameWithOwner", "ref")
        _repository({"nameWithOwner": repository["nameWithOwner"]})
        ref = _object(repository["ref"], "name", "prefix", "target")
        if ref["name"] != "bot-state" or ref["prefix"] != "refs/heads/":
            raise StateStoreError("unexpected GitHub state ref")
        head = _read_commit(ref["target"], head=True)
        parents = _parents(ref["target"]["parents"])
        if not parents:
            if head.state["revision"] != 0:
                raise StateStoreError("non-genesis GitHub state commit lacks parent")
            return head, None
        parent = _read_commit(parents[0])
        if parent.sha == head.sha:
            raise StateStoreError("GitHub state parent must differ from head")
        try:
            validate_transition(parent.state, head.state)
        except Exception:
            raise StateStoreError("GitHub state history is not a single journal append") from None
        return head, parent.sha

    def read(self) -> Snapshot:
        return self._read_verified()[0]

    def compare_and_swap(self, expected_sha: str, candidate: dict) -> Snapshot:
        _sha(expected_sha)
        current = self.read()
        if current.sha != expected_sha:
            raise StateConflict("expected GitHub state SHA lost before CAS")
        try:
            validate_transition(current.state, candidate)
            raw = encode_state(candidate)
            frozen = _bounded_decode(raw)
            validate_transition(current.state, frozen)
        except Exception:
            raise StateStoreError("invalid or oversized GitHub state CAS candidate") from None

        # All target and path fields are adapter constants, never derived from
        # a response or caller input. Exactly one replacement and no deletions.
        result = self._call(CAS_MUTATION, {"input": {
            "branch": {"repositoryNameWithOwner": REPOSITORY, "branchName": BRANCH},
            "expectedHeadOid": expected_sha,
            "message": {"headline": COMMIT_HEADLINE},
            "fileChanges": {"additions": [{"path": STATE_PATH, "contents": base64.b64encode(raw).decode("ascii")}]},
        }}, "createCommitOnBranch", mutation=True)
        try:
            commit = _object(_object(result, "commit")["commit"], "oid", "repository", "parents")
            oid = _sha(commit["oid"])
            _repository(commit["repository"])
            if oid == expected_sha or len(parents := _parents(commit["parents"])) != 1:
                raise StateStoreError("invalid GitHub CAS result")
            if _sha(_object(parents[0], "oid")["oid"]) != expected_sha:
                raise StateStoreError("invalid GitHub CAS parent")
            # Successful mutation + fresh readback of its exact head, expected
            # parent and canonical bytes are all required before success.
            readback, parent_sha = self._read_verified()
            if readback.sha != oid or parent_sha != expected_sha or encode_state(readback.state) != raw:
                raise StateStoreError("invalid GitHub CAS readback")
        except Exception:
            # Any exception after the mutation is inherently uncertain; do not
            # probe repeatedly, retry the mutation, or return inferred success.
            raise StateStoreError("GitHub state CAS readback uncertain; no permission to send") from None
        return readback
