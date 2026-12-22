"""Bounded GitHub sharded adapter for a one-message trial, DEV only.
No automatic genesis, repair, retry, real network factory or Telegram calls.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass
from . import remote_state as remote, sharded_git_journal as journal, state
from .state_store import Snapshot, StateConflict, StateStoreError

MAX_REVISION = 16
MAX_BYTES = 512 * 1024
HEADLINE = "Append sharded trial state"
PILOT_COMMIT = "cdf2f4b2d39cdaaa0cceeeff9b4b1b18d1eba9a2"
PILOT_POST = "de41129e-87e6-5f38-bfd5-c61fefaf21d4"
PILOT_DIGEST = "9ccd090aa423999524cc6241fbaad2c0c67da7077e011662b4a5cc2df28007be"
VARS = {"owner": remote.OWNER, "name": remote.REPO, "ref": remote.REF}
BLOB = "oid byteSize isBinary isTruncated text"
def _tree_selection(depth):
    nested = (" ... on Tree {" + _tree_selection(depth-1) + "}") if depth else ""
    return ("oid entries { name mode type oid object { __typename ... on Blob {" +
            BLOB + "}" + nested + " } }")

READ = """query ReadShardedTrial($owner: String!, $name: String!, $ref: String!) {
 repository(owner: $owner, name: $name) { nameWithOwner ref(qualifiedName: $ref) {
 name prefix target { __typename ... on Commit {
 oid repository { nameWithOwner } parents(first: 2) { totalCount nodes { oid } }
 tree {""" + _tree_selection(2) + """}
 } } } }
}"""
CAS = remote.CAS_MUTATION.replace("AppendPublicationState", "AppendShardedTrial")
obj, sha, repository, parents = remote._object, remote._sha, remote._repository, remote._parents


def _check(ok):
    if not ok:
        raise StateStoreError("sharded trial verification failed; HOLD")


def _tree(tree, prefix="", depth=0):
    tree = obj(tree, "oid", "entries")
    tree_oid = sha(tree["oid"])
    entries = tree["entries"]
    _check(type(entries) is list and 1 <= len(entries) <= MAX_REVISION + 1 and depth <= 2)
    files, records, seen = {}, [], set()
    for entry in entries:
        e = obj(entry, "name", "mode", "type", "oid", "object")
        name, mode, kind = e["name"], e["mode"], e["type"]
        _check(type(name) is str and name.isascii() and name not in seen and "/" not in name)
        seen.add(name)
        oid = sha(e["oid"])
        directory = kind == "tree"
        _check(type(mode) is int and mode == (0o40000 if directory else 0o100644))
        path = prefix + name
        if directory:
            _check((depth == 0 and name == "events") or (depth == 1 and name == "000000"))
            t = obj(e["object"], "__typename", "oid", "entries")
            _check(t["__typename"] == "Tree" and t["oid"] == oid)
            files.update(_tree({k: t[k] for k in ("oid", "entries")}, path+"/", depth+1))
        else:
            _check(kind == "blob" and ((depth == 0 and path == journal.HEAD) or
                   (depth == 2 and path in {journal.event_path(n) for n in range(1, MAX_REVISION+1)})))
            b = obj(e["object"], "__typename", "oid", "byteSize", "isBinary", "isTruncated", "text")
            limit = 4096 if depth == 0 else journal.MAX_EVENT_BYTES
            _check(b["__typename"] == "Blob" and b["oid"] == oid and b["isBinary"] is False
                   and b["isTruncated"] is False and type(b["byteSize"]) is int
                   and 0 < b["byteSize"] <= limit and type(b["text"]) is str and len(b["text"]) <= limit)
            raw = b["text"].encode("utf-8")
            _check(len(raw) == b["byteSize"] and remote._object_oid(b"blob", raw) == oid)
            files[path] = raw
        records.append((name + ("/" if directory else ""),
                        (b"40000 " if directory else b"100644 ") + name.encode("ascii") +
                        b"\0" + bytes.fromhex(oid)))
    raw_tree = b"".join(raw for _, raw in sorted(records))
    _check(remote._object_oid(b"tree", raw_tree) == tree_oid)
    _check(sum(map(len, files.values())) <= MAX_BYTES)
    return files


@dataclass(frozen=True)
class Anchor:
    commit: str
    witness: journal.Witness


def _anchor(value):
    _check(type(value) is Anchor and type(value.witness) is journal.Witness)
    sha(value.commit)
    state._uuid(value.witness.store_id)
    state._sha(value.witness.chain, state.HEX64)
    _check(type(value.witness.revision) is int and 0 <= value.witness.revision <= MAX_REVISION)
    return value


def allowed(query, variables):
    """Fixed transport whitelist: only bot-state and one pair of canonical additions."""
    try:
        if query == READ:
            return variables == VARS
        _check(query == CAS)
        v = obj(obj(variables, "input")["input"], "branch", "expectedHeadOid", "message", "fileChanges")
        _check(v["branch"] == {"repositoryNameWithOwner": remote.REPOSITORY, "branchName": remote.BRANCH}
               and v["message"] == {"headline": HEADLINE})
        sha(v["expectedHeadOid"])
        additions = obj(v["fileChanges"], "additions")["additions"]
        _check(type(additions) is list and len(additions) == 2)
        result = {}
        for a in additions:
            a = obj(a, "path", "contents")
            path, encoded = a["path"], a["contents"]
            _check(type(path) is str and path not in result and type(encoded) is str
                   and 0 < len(encoded) <= 4*((journal.MAX_EVENT_BYTES+2)//3))
            raw = base64.b64decode(encoded, validate=True)
            _check(base64.b64encode(raw).decode("ascii") == encoded)
            result[path] = raw
        h = journal._decode(result[journal.HEAD], 4096)
        _check(type(h) is dict and set(h) == journal.HEAD_FIELDS and type(h["revision"]) is int
               and 1 <= h["revision"] <= MAX_REVISION)
        path = journal.event_path(h["revision"])
        _check(set(result) == {journal.HEAD, path})
        e = journal._decode(result[path], journal.MAX_EVENT_BYTES)
        _check(type(e) is dict and set(e) == journal.EVENT_FIELDS and e["revision"] == h["revision"]
               and journal._digest(result[path]) == h["chain"])
        return True
    except Exception:
        return False


def _pilot(current):
    """Only one exact text, one slot, one attempt, terminal HOLD forever."""
    events = current["journal"]
    actions = [e["action"] for e in events]
    allowed_sequences = ([], ["upgrade_schedule"], ["upgrade_schedule", "schedule_day"],
                         ["upgrade_schedule", "schedule_day", "reserve_scheduled"],
                         ["upgrade_schedule", "schedule_day", "expire"])
    _check(actions in allowed_sequences or
           (len(actions) == 4 and actions[:3] == allowed_sequences[3]
            and actions[3] in {"confirm", "reject", "unknown"}))
    if len(events) >= 2:
        plan = events[1]
        profile = plan["profile"]
        _check(profile["daily_limit"] == 1 and profile["cta_percent"] == 0
               and profile["max_branded_cards_per_day"] == profile["max_branded_videos_per_day"] == 0
               and len(plan["assignments"]) == 1)
        assignment = plan["assignments"][0]
        _check(assignment["post_id"] == PILOT_POST and assignment["content_commit"] == PILOT_COMMIT
               and assignment["content_digest"] == PILOT_DIGEST
               and assignment["variant_type"] == "plain" and assignment["cta_planned"] is False
               and assignment["media_sha256"] is None)
    return current


class GitHubShardedTrialStore:
    """StateStore interface; independent witness transaction is mandatory.
    Refuse uncertainty, including mutation accepted but acknowledgement lost.
    Pilot capacity only, not a long-running schedule adapter.
    """
    def __init__(self, *, execute, witness_store, offline_simulation=False, live_release=False):
        _check(callable(execute) and ((offline_simulation is True and live_release is False) or
                                     (offline_simulation is False and live_release is True)))
        self._execute, self._witness = execute, witness_store

    def _call(self, query, variables, field):
        try:
            _check(allowed(query, variables))
            result = self._execute(query, variables)
            _check(type(result) is dict and set(result) in ({"data"}, {"data", "extensions"})
                   and ("extensions" not in result or type(result["extensions"]) is dict))
            return obj(result["data"], field)[field]
        except Exception:
            raise StateStoreError("GitHub trial request failed or uncertain; HOLD") from None

    def _remote(self):
        r = obj(self._call(READ, dict(VARS), "repository"), "nameWithOwner", "ref")
        repository({"nameWithOwner": r["nameWithOwner"]})
        ref = obj(r["ref"], "name", "prefix", "target")
        _check(ref["name"] == "bot-state" and ref["prefix"] == "refs/heads/")
        c = obj(ref["target"], "__typename", "oid", "repository", "parents", "tree")
        _check(c["__typename"] == "Commit")
        repository(c["repository"])
        oid = sha(c["oid"])
        p = parents(c["parents"])
        # Commissioning may use a parent commit from a dedicated genesis branch.
        parent = sha(obj(p[0], "oid")["oid"]) if p else None
        _check(parent != oid)
        return oid, parent, _tree(c["tree"])

    def _verified(self, anchor):
        _anchor(anchor)
        oid, parent, files = self._remote()
        _check(oid == anchor.commit and (anchor.witness.revision == 0 or parent is not None))
        current = _pilot(journal.read(files, witness=anchor.witness))
        return Snapshot(oid, current), files

    def read(self):
        a = self._witness.read()
        snapshot, _ = self._verified(a)
        _check(self._witness.read() == a)
        return snapshot

    def compare_and_swap(self, expected_sha, candidate):
        try:
            a = self._witness.read()
            if a.commit != sha(expected_sha):
                raise StateConflict("trial state expected head changed")
            current, files = self._verified(a)
            plan = journal.plan_append(files, witness=a.witness, candidate=candidate)
            rev = plan.next_witness.revision
            _check(rev <= MAX_REVISION)
            action = candidate["journal"][-1]["action"]
            margin = journal.MAX_EVENT_BYTES if action in {"reserve", "reserve_scheduled"} else 0
            combined = files | plan.additions
            _check(rev + bool(margin) <= MAX_REVISION and sum(map(len, combined.values())) + margin <= MAX_BYTES)
            frozen = _pilot(journal.read(combined, witness=plan.next_witness))
            # Durable pending marker FIRST; no automatic removal on exceptions.
            ticket = self._witness.begin(a, plan.next_witness)
            data = self._call(CAS, {"input": {
                "branch": {"repositoryNameWithOwner": remote.REPOSITORY, "branchName": remote.BRANCH},
                "expectedHeadOid": expected_sha, "message": {"headline": HEADLINE},
                "fileChanges": {"additions": [{"path": p, "contents": base64.b64encode(raw).decode("ascii")}
                                             for p, raw in sorted(plan.additions.items())]},
            }}, "createCommitOnBranch")
            c = obj(obj(data, "commit")["commit"], "oid", "repository", "parents")
            repository(c["repository"])
            oid = sha(c["oid"])
            p = parents(c["parents"])
            _check(oid != expected_sha and len(p) == 1 and obj(p[0], "oid")["oid"] == expected_sha)
            got, parent, readback = self._remote()
            _check(got == oid and parent == expected_sha and readback == combined)
            _check(state.encode_state(journal.read(readback, witness=plan.next_witness)) == state.encode_state(frozen))
            updated = Anchor(oid, plan.next_witness)
            self._witness.finish(ticket, updated)
            _check(self._witness.read() == updated)
            return Snapshot(oid, frozen)
        except StateConflict:
            raise
        except Exception:
            raise StateStoreError("sharded trial CAS not proven; HOLD; no retry") from None
