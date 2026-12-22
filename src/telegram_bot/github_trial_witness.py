"""Separate protected Git ref for owner-approved GitHub-only one-shot pilot.

Independence is from bot-state ref, not from GitHub/admin compromise. Pending
is persisted before the state CAS. Never reconstruct from state, reset, retry
or resolve automatically. Only a fixed branch and anchor.json can be written.
"""
from __future__ import annotations
import base64
from uuid import uuid4

from . import remote_state as remote, remote_sharded_trial as trial, sharded_git_journal as journal, state
from .state_store import StateStoreError

REF = "refs/heads/bot-witness"
BRANCH = "bot-witness"
HEAD = "anchor.json"
HEADLINE = "Append trial witness transition"
VARS = {"owner": remote.OWNER, "name": remote.REPO, "ref": REF}
READ = """query ReadTrialWitness($owner: String!, $name: String!, $ref: String!) {
 repository(owner: $owner, name: $name) { nameWithOwner ref(qualifiedName: $ref) {
 name prefix target { __typename ... on Commit {
 oid repository { nameWithOwner } parents(first: 2) { totalCount nodes { oid } }
 tree { oid entries { name mode type oid object {
 __typename ... on Blob { oid byteSize isBinary isTruncated text } } } }
 } } } } }"""
CAS = remote.CAS_MUTATION.replace("AppendPublicationState", "AppendTrialWitness")
obj, sha, repository, parents = remote._object, remote._sha, remote._repository, remote._parents


def _check(ok):
    if not ok:
        raise StateStoreError("GitHub trial witness invalid or pending; HOLD")


def _anchor_dict(a):
    trial._anchor(a)
    w = a.witness
    return {"commit": a.commit, "store_id": w.store_id, "revision": w.revision, "chain": w.chain}


def _anchor(raw):
    a = obj(raw, "commit", "store_id", "revision", "chain")
    return trial._anchor(trial.Anchor(a["commit"], journal.Witness(a["store_id"], a["revision"], a["chain"])))


def _next(raw):
    o = obj(raw, "store_id", "revision", "chain")
    state._uuid(o["store_id"])
    state._sha(o["chain"], state.HEX64)
    _check(type(o["revision"]) is int and 1 <= o["revision"] <= trial.MAX_REVISION)
    return journal.Witness(**o)


def _decode(raw):
    r = journal._decode(raw, 4096)
    _check(type(r) is dict and r.get("phase") in ("ready", "pending"))
    if r["phase"] == "ready":
        obj(r, "phase", "anchor")
        _anchor(r["anchor"])
    else:
        obj(r, "phase", "anchor", "ticket", "next")
        a, n = _anchor(r["anchor"]), _next(r["next"])
        state._uuid(r["ticket"])
        _check(n.store_id == a.witness.store_id and n.revision == a.witness.revision + 1)
    return r


def allowed(query, variables):
    try:
        if query == READ:
            return variables == VARS
        _check(query == CAS)
        v = obj(obj(variables, "input")["input"], "branch", "expectedHeadOid", "message", "fileChanges")
        _check(v["branch"] == {"repositoryNameWithOwner": remote.REPOSITORY, "branchName": BRANCH}
               and v["message"] == {"headline": HEADLINE})
        sha(v["expectedHeadOid"])
        a = obj(v["fileChanges"], "additions")["additions"]
        _check(type(a) is list and len(a) == 1)
        item = obj(a[0], "path", "contents")
        b = item["contents"]
        _check(item["path"] == HEAD and type(b) is str and 0 < len(b) <= 5464)
        raw = base64.b64decode(b, validate=True)
        _check(base64.b64encode(raw).decode() == b)
        _decode(raw)
        return True
    except Exception:
        return False


class GitHubTrialWitness:
    def __init__(self, execute):
        _check(callable(execute))
        self._execute = execute

    def _call(self, query, variables, field):
        try:
            _check(allowed(query, variables))
            r = self._execute(query, variables)
            _check(type(r) is dict and set(r) in ({"data"}, {"data", "extensions"})
                   and ("extensions" not in r or type(r["extensions"]) is dict))
            return obj(r["data"], field)[field]
        except Exception:
            raise StateStoreError("GitHub witness result uncertain; HOLD") from None

    def _remote(self):
        r = obj(self._call(READ, dict(VARS), "repository"), "nameWithOwner", "ref")
        repository({"nameWithOwner": r["nameWithOwner"]})
        ref = obj(r["ref"], "name", "prefix", "target")
        _check(ref["name"] == "bot-witness" and ref["prefix"] == "refs/heads/")
        c = obj(ref["target"], "__typename", "oid", "repository", "parents", "tree")
        _check(c["__typename"] == "Commit")
        repository(c["repository"])
        oid = sha(c["oid"])
        p = parents(c["parents"])
        parent = sha(obj(p[0], "oid")["oid"]) if p else None
        _check(oid != parent)
        t = obj(c["tree"], "oid", "entries")
        _check(type(t["entries"]) is list and len(t["entries"]) == 1)
        e = obj(t["entries"][0], "name", "mode", "type", "oid", "object")
        _check(e["name"] == HEAD and type(e["mode"]) is int and e["mode"] == 0o100644 and e["type"] == "blob")
        b = obj(e["object"], "__typename", "oid", "byteSize", "isBinary", "isTruncated", "text")
        blob = sha(e["oid"])
        _check(b["__typename"] == "Blob" and b["oid"] == blob and b["isBinary"] is False
               and b["isTruncated"] is False and type(b["byteSize"]) is int and 0 < b["byteSize"] <= 4096
               and type(b["text"]) is str and len(b["text"]) <= 4096)
        raw = b["text"].encode("utf-8")
        _check(len(raw) == b["byteSize"] and remote._object_oid(b"blob", raw) == blob
               and remote._object_oid(b"tree", b"100644 anchor.json\0" + bytes.fromhex(blob)) == sha(t["oid"]))
        return oid, parent, _decode(raw)

    def _cas(self, before, record):
        raw = journal._encode(record)
        _decode(raw)
        variables = {"input": {"branch": {"repositoryNameWithOwner": remote.REPOSITORY, "branchName": BRANCH},
                    "expectedHeadOid": before, "message": {"headline": HEADLINE},
                    "fileChanges": {"additions": [{"path": HEAD, "contents": base64.b64encode(raw).decode()}]}}}
        r = obj(obj(self._call(CAS, variables, "createCommitOnBranch"), "commit")["commit"],
                "oid", "repository", "parents")
        repository(r["repository"])
        oid = sha(r["oid"])
        p = parents(r["parents"])
        _check(oid != before and len(p) == 1 and obj(p[0], "oid")["oid"] == before)
        actual, parent, actual_record = self._remote()
        _check(actual == oid and parent == before and journal._encode(actual_record) == raw)

    def read(self):
        _, _, r = self._remote()
        _check(r["phase"] == "ready")
        return _anchor(r["anchor"])

    def begin(self, old, target):
        oid, _, r = self._remote()
        _check(r["phase"] == "ready" and _anchor(r["anchor"]) == old)
        ticket = str(uuid4())
        record = {"phase": "pending", "anchor": _anchor_dict(old), "ticket": ticket,
                  "next": {"store_id": target.store_id, "revision": target.revision, "chain": target.chain}}
        self._cas(oid, record)
        return ticket

    def finish(self, ticket, updated):
        oid, _, r = self._remote()
        _check(r["phase"] == "pending" and r["ticket"] == ticket
               and _next(r["next"]) == updated.witness and updated.commit != _anchor(r["anchor"]).commit)
        self._cas(oid, {"phase": "ready", "anchor": _anchor_dict(updated)})
