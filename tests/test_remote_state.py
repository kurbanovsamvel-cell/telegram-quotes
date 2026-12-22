"""TASK-008 GitHub CAS contract tests; in-memory executor, never GitHub/Telegram."""
from __future__ import annotations

import base64
import copy
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from telegram_bot import content, state
from telegram_bot.service import PublisherService, PublishError
from telegram_bot.telegram_client import HttpResponse, TelegramClient
from telegram_bot.remote_state import (
    CAS_MUTATION, COMMIT_HEADLINE, MAX_STATE_BYTES, OWNER, READ_QUERY,
    REF, REPO, REPOSITORY, STATE_PATH, RemoteGitStateStore,
)
from telegram_bot.state_store import StateConflict, StateStoreError


def uid():
    return str(uuid4())


def oid(kind, data):
    return hashlib.sha1(f"{kind} {len(data)}\0".encode("ascii") + data).hexdigest()


def tree(raw):
    blob_id = oid("blob", raw)
    return {"oid": oid("tree", b"100644 state.json\0" + bytes.fromhex(blob_id)), "entries": [{
        "name": "state.json", "mode": 33188, "type": "blob", "oid": blob_id,
        "object": {"__typename": "Blob", "oid": blob_id, "byteSize": len(raw),
                   "isBinary": False, "isTruncated": False, "text": raw.decode("utf-8")},
    }]}


def commit(raw, parent=None):
    root = tree(raw)
    header = f"tree {root['oid']}\n"
    if parent is not None:
        header += f"parent {parent}\n"
    commit_id = oid("commit", (header + "\nsynthetic fixture\n").encode("ascii"))
    return {"oid": commit_id, "repository": {"nameWithOwner": REPOSITORY}, "tree": root}


class FakeGraphQL:
    """Strictly in-memory fake of fixed read and atomic expected-head CAS."""

    def __init__(self, genesis):
        self.calls = []
        self.head = commit(state.encode_state(genesis))
        self.parent = None
        self.before_mutation = None
        self.after_mutation = None
        self.transform_read = None
        self.transform_mutation = None

    def advance(self, candidate):
        prior = self.head
        self.head = commit(state.encode_state(candidate), prior["oid"])
        self.parent = prior

    def read_response(self):
        parents = [] if self.parent is None else [self.parent]
        head = {**self.head, "__typename": "Commit", "parents": {"totalCount": len(parents), "nodes": parents}}
        return copy.deepcopy({"data": {"repository": {"nameWithOwner": REPOSITORY,
            "ref": {"name": "bot-state", "prefix": "refs/heads/", "target": head},
        }}})

    def execute(self, query, variables):
        self.calls.append((query, copy.deepcopy(variables)))
        if query == READ_QUERY:
            if variables != {"owner": OWNER, "name": REPO, "ref": REF}:
                raise AssertionError("wrong read variables")
            value = self.read_response()
            return self.transform_read(value) if self.transform_read else value
        if query != CAS_MUTATION:
            raise AssertionError("unexpected query")
        args = variables["input"]
        if set(variables) != {"input"} or set(args) != {"branch", "expectedHeadOid", "message", "fileChanges"}:
            raise AssertionError("unexpected mutation fields")
        if args["branch"] != {"repositoryNameWithOwner": REPOSITORY, "branchName": "bot-state"}:
            raise AssertionError("unexpected mutation branch")
        if args["message"] != {"headline": COMMIT_HEADLINE}:
            raise AssertionError("unexpected mutation headline")
        changes = args["fileChanges"]
        if set(changes) != {"additions"} or len(changes["additions"]) != 1:
            raise AssertionError("unexpected file changes")
        addition = changes["additions"][0]
        if set(addition) != {"path", "contents"} or addition["path"] != STATE_PATH:
            raise AssertionError("unexpected mutation path")
        if self.before_mutation:
            failure = self.before_mutation()
            if failure is not None:
                return failure
        if args["expectedHeadOid"] != self.head["oid"]:
            return {"data": {"createCommitOnBranch": None}, "errors": [{"message": "synthetic stale head"}]}
        parent = self.head["oid"]
        raw = base64.b64decode(addition["contents"], validate=True)
        candidate = state.decode_state(raw)
        if state.encode_state(candidate) != raw:
            raise AssertionError("mutation bytes not canonical")
        self.advance(candidate)
        result = {"data": {"createCommitOnBranch": {"commit": {
            "oid": self.head["oid"], "repository": {"nameWithOwner": REPOSITORY},
            "parents": {"totalCount": 1, "nodes": [{"oid": parent}]},
        }}}}
        if self.after_mutation:
            self.after_mutation()
        return self.transform_mutation(result) if self.transform_mutation else result


def target(envelope):
    return envelope["data"]["repository"]["ref"]["target"]


def changed(envelope, edit):
    edit(envelope)
    return envelope


class RemoteStateTests(unittest.TestCase):
    def setUp(self):
        self.genesis = state.initial_state(uid())
        self.run = uid()
        self.slot = uid()
        self.fake = FakeGraphQL(self.genesis)
        self.store = RemoteGitStateStore(execute=self.fake.execute, offline_simulation=True)
        self.sha = self.fake.head["oid"]
        self.at = "2026-12-22T01:00:00Z"
        self.due = "2026-12-22T02:00:00Z"
        self.candidate = self.plan(self.genesis)

    def plan(self, prior, slot=None, due=None):
        return state.plan_slot(prior, slot_id=slot or self.slot, planned_at=due or self.due,
                               at=self.at, run_id=self.run)

    def only_read(self):
        self.assertEqual([q for q, _ in self.fake.calls], [READ_QUERY])

    def mutation_attempts(self, n=1):
        self.assertEqual(sum(q == CAS_MUTATION for q, _ in self.fake.calls), n)

    def test_explicit_offline_executor_required(self):
        for kwargs in ({"execute": self.fake.execute}, {"execute": self.fake.execute, "offline_simulation": 1},
                       {"execute": None, "offline_simulation": True}):
            with self.subTest(kwargs=list(kwargs)), self.assertRaises(StateStoreError):
                RemoteGitStateStore(**kwargs)
        self.assertEqual(self.fake.calls, [])
        for forbidden in ("initialize", "delete", "reset", "create_branch", "push"):
            self.assertFalse(hasattr(self.store, forbidden))

    def test_genesis_and_cas_offline_canonical_bytes(self):
        with patch("socket.socket", side_effect=AssertionError("network forbidden")), \
             patch("subprocess.run", side_effect=AssertionError("CLI forbidden")), \
             patch("urllib.request.urlopen", side_effect=AssertionError("HTTP forbidden")):
            snapshot = self.store.read()
            self.assertEqual((snapshot.sha, snapshot.state), (self.sha, self.genesis))
            result = self.store.compare_and_swap(snapshot.sha, self.candidate)
            self.assertEqual(result.state, self.candidate)
            self.assertEqual(result.sha, self.fake.head["oid"])
            self.assertEqual(self.fake.parent["oid"], self.sha)
            self.assertEqual([q for q, _ in self.fake.calls], [READ_QUERY, READ_QUERY, CAS_MUTATION, READ_QUERY])
            self.assertEqual(self.fake.calls[2][1], {"input": {
                "branch": {"repositoryNameWithOwner": "kurbanovsamvel-cell/telegram-quotes", "branchName": "bot-state"},
                "expectedHeadOid": self.sha, "message": {"headline": COMMIT_HEADLINE},
                "fileChanges": {"additions": [{"path": "state.json", "contents": base64.b64encode(state.encode_state(self.candidate)).decode()}]},
            }})
            result.state["revision"] = 999  # caller cannot mutate fixture or later read
            self.assertEqual(self.store.read().state, self.candidate)
            self.assertEqual(self.genesis["revision"], 0)

    def test_two_valid_appends_preserve_history(self):
        result = self.store.compare_and_swap(self.sha, self.candidate)
        next_candidate = self.plan(self.candidate, uid(), "2026-12-22T03:00:00Z")
        next_result = self.store.compare_and_swap(result.sha, next_candidate)
        self.assertEqual(next_result.state["revision"], 2)
        self.assertEqual(next_result.state["journal"][0], self.candidate["journal"][0])
        self.assertEqual(self.fake.parent["oid"], result.sha)
        self.mutation_attempts(2)

    def test_pre_read_conflict_and_invalid_expected_sha_are_no_write(self):
        self.fake.advance(self.candidate)
        with self.assertRaises(StateConflict):
            self.store.compare_and_swap(self.sha, self.candidate)
        for bad in (None, True, "0" * 40, "A" * 40, "synthetic"):
            with self.subTest(bad=bad), self.assertRaises(StateStoreError):
                self.store.compare_and_swap(bad, self.candidate)
        self.only_read()

    def test_atomic_collision_after_read_fails_without_retry(self):
        winner = self.plan(self.genesis, uid())
        self.fake.before_mutation = lambda: self.fake.advance(winner)
        with self.assertRaisesRegex(StateStoreError, "outcome uncertain"):
            self.store.compare_and_swap(self.sha, self.candidate)
        self.assertEqual([q for q, _ in self.fake.calls], [READ_QUERY, CAS_MUTATION])
        self.assertEqual(self.store.read().state, winner)
        self.mutation_attempts()

    def test_candidate_rewrite_skip_and_tamper_no_write(self):
        skip = self.plan(self.candidate, uid(), "2026-12-22T03:00:00Z")
        tamper = copy.deepcopy(self.candidate)
        tamper["journal"][0]["extra"] = "synthetic-sensitive"
        for candidate in (self.genesis, skip, tamper, self.plan(state.initial_state(uid())), None):
            with self.subTest(candidate_type=type(candidate)), self.assertRaises(StateStoreError) as error:
                self.store.compare_and_swap(self.sha, candidate)
            self.assertNotIn("synthetic-sensitive", str(error.exception))
        self.mutation_attempts(0)

    def test_missing_and_error_response_fail_closed(self):
        for envelope in (None, {}, {"data": None}, {"errors": []},
                         {"data": {"repository": None}}, {"data": {"repository": {}}, "errors": []},
                         {"data": {"repository": {}}, "extensions": []},
                         {"data": {"repository": {"nameWithOwner": REPOSITORY, "ref": None}}}):
            self.fake.transform_read = lambda _response, envelope=envelope: envelope
            with self.subTest(envelope=envelope), self.assertRaises(StateStoreError):
                self.store.read()
        self.mutation_attempts(0)

    def test_read_extension_dict_allowed_without_consumption(self):
        self.fake.transform_read = lambda envelope: {**envelope, "extensions": {"synthetic": "ignored"}}
        self.assertEqual(self.store.read().state, self.genesis)

    def test_wrong_repository_branch_ref_and_non_commit(self):
        edits = [
            lambda e: e["data"]["repository"].update(nameWithOwner="wrong/repository"),
            lambda e: e["data"]["repository"]["ref"].update(name="main"),
            lambda e: e["data"]["repository"]["ref"].update(prefix="refs/tags/"),
            lambda e: target(e).update(__typename="Tag"),
            lambda e: target(e).update(repository={"nameWithOwner": "wrong/repository"}),
            lambda e: target(e).update(oid="0" * 40),
            lambda e: target(e).update(oid="not-a-sha"),
        ]
        for edit in edits:
            self.fake.transform_read = lambda envelope, edit=edit: changed(envelope, edit)
            with self.subTest(edit=edit), self.assertRaises(StateStoreError):
                self.store.read()
        self.mutation_attempts(0)

    def test_tree_and_blob_shape_identity_mode_size(self):
        def entry(e):
            return target(e)["tree"]["entries"][0]
        def blob(e):
            return entry(e)["object"]
        edits = [
            lambda e: target(e).update(tree=None),
            lambda e: target(e)["tree"].update(entries=None),
            lambda e: target(e)["tree"].update(entries=[]),
            lambda e: target(e)["tree"]["entries"].append(copy.deepcopy(entry(e))),
            lambda e: target(e)["tree"].update(oid="b" * 40),
            lambda e: entry(e).update(name="state.json/extra"),
            lambda e: entry(e).update(mode=0o120000),
            lambda e: entry(e).update(mode=0o100755),
            lambda e: entry(e).update(mode="100644"),
            lambda e: entry(e).update(type="tree"),
            lambda e: entry(e).update(object=None),
            lambda e: entry(e).update(oid="b" * 40),
            lambda e: blob(e).update(__typename="Tree"),
            lambda e: blob(e).update(oid="b" * 40),
            lambda e: blob(e).update(isTruncated=True),
            lambda e: blob(e).update(isBinary=True),
            lambda e: blob(e).update(isBinary=0),
            lambda e: blob(e).update(byteSize=True),
            lambda e: blob(e).update(byteSize=MAX_STATE_BYTES + 1),
            lambda e: blob(e).update(byteSize=1),
            lambda e: blob(e).update(text=None),
            lambda e: blob(e).update(text="x" * (MAX_STATE_BYTES+1)),
            lambda e: blob(e).update(text="\ud800"),
            lambda e: blob(e).update(text=" " + blob(e)["text"][1:]),
        ]
        for i, edit in enumerate(edits):
            self.fake.transform_read = lambda envelope, edit=edit: changed(envelope, edit)
            with self.subTest(case=i), self.assertRaises(StateStoreError):
                self.store.read()
        self.mutation_attempts(0)

    def test_blob_valid_git_ids_but_invalid_state(self):
        bad = {**self.genesis, "revision": 9}
        raws = [json.dumps(bad).encode(), b'{"x":1,"x":2}', b'{"x":NaN}',
                b'{"unexpected":"synthetic"}', b' ' + state.encode_state(self.genesis)]
        for raw in raws:
            self.fake.head = commit(raw)
            with self.subTest(raw_length=len(raw)), self.assertRaises(StateStoreError):
                self.store.read()
        self.mutation_attempts(0)

    def test_linear_history_parent_required_and_transition_enforced(self):
        self.fake.advance(self.candidate)
        valid = self.fake.read_response()
        other = self.plan(self.genesis, uid())
        edits = [
            lambda e: target(e).update(parents={"totalCount": 2, "nodes": [self.fake.parent, self.fake.parent]}),
            lambda e: target(e).update(parents={"totalCount": 0, "nodes": []}),
            lambda e: target(e).update(parents={"totalCount": 1, "nodes": []}),
            lambda e: target(e).update(parents={"totalCount": 1, "nodes": [None]}),
            lambda e: target(e).update(parents={"totalCount": True, "nodes": [self.fake.parent]}),
            lambda e: target(e)["parents"]["nodes"][0].update(oid=target(e)["oid"]),
            lambda e: target(e)["parents"]["nodes"][0].update(repository={"nameWithOwner": "wrong/repository"}),
            lambda e: target(e)["parents"]["nodes"][0].update(tree=tree(state.encode_state(state.initial_state(uid())))),
            lambda e: target(e)["parents"]["nodes"][0].update(tree=tree(b'{"invalid":0}')),
            lambda e: target(e)["parents"]["nodes"][0].update(tree=tree(state.encode_state(other))),
            lambda e: target(e)["parents"]["nodes"][0]["tree"]["entries"].append({}),
        ]
        for i, edit in enumerate(edits):
            self.fake.transform_read = lambda _: changed(copy.deepcopy(valid), edit)
            with self.subTest(case=i), self.assertRaises(StateStoreError):
                self.store.read()
        self.fake.transform_read = None
        self.assertEqual(self.store.read().state, self.candidate)

    def test_prior_journal_rewrite_with_valid_projection_is_rejected(self):
        self.fake.advance(self.candidate)
        valid = self.plan(self.candidate, uid(), "2026-12-22T03:00:00Z")
        self.fake.advance(valid)
        wrong_history = self.plan(self.genesis, uid())
        wrong_state = self.plan(wrong_history, uid(), "2026-12-22T03:00:00Z")
        self.fake.head = commit(state.encode_state(wrong_state), self.fake.parent["oid"])
        with self.assertRaisesRegex(StateStoreError, "single journal append"):
            self.store.read()

    def test_denied_mutation_sanitized_and_no_readback_or_retry(self):
        secret = "synthetic-sensitive-error-payload"
        self.fake.before_mutation = lambda: {"data": {"createCommitOnBranch": None}, "errors": [{"message": secret}]}
        with self.assertRaises(StateStoreError) as error:
            self.store.compare_and_swap(self.sha, self.candidate)
        self.assertNotIn(secret, str(error.exception))
        self.assertEqual([q for q, _ in self.fake.calls], [READ_QUERY, CAS_MUTATION])
        self.assertEqual(self.fake.head["oid"], self.sha)

    def test_transport_timeout_after_actual_fake_commit_is_not_success(self):
        def timeout():
            raise TimeoutError("synthetic-sensitive-timeout")
        self.fake.after_mutation = timeout
        with self.assertRaises(StateStoreError) as error:
            self.store.compare_and_swap(self.sha, self.candidate)
        self.assertNotIn("synthetic-sensitive", str(error.exception))
        self.assertEqual([q for q, _ in self.fake.calls], [READ_QUERY, CAS_MUTATION])
        self.assertNotEqual(self.fake.head["oid"], self.sha)
        self.assertEqual(self.store.read().state, self.candidate)  # diagnostic only, never automatic retry

    def test_invalid_mutation_receipt_is_not_success(self):
        def receipt(e):
            return e["data"]["createCommitOnBranch"]["commit"]
        transforms = [
            lambda _: None,
            lambda e: {**e, "errors": [{"message": "synthetic-sensitive"}]},
            lambda e: changed(e, lambda e: e["data"]["createCommitOnBranch"].update(commit=None)),
            lambda e: changed(e, lambda e: receipt(e).update(repository={"nameWithOwner": "wrong/repository"})),
            lambda e: changed(e, lambda e: receipt(e).update(oid=self.sha)),
            lambda e: changed(e, lambda e: receipt(e).update(oid="0" * 40)),
            lambda e: changed(e, lambda e: receipt(e)["parents"].update(totalCount=0, nodes=[])),
            lambda e: changed(e, lambda e: receipt(e)["parents"]["nodes"][0].update(oid="c" * 40)),
        ]
        for i, transform in enumerate(transforms):
            fake = FakeGraphQL(self.genesis)
            fake.transform_mutation = transform
            store = RemoteGitStateStore(execute=fake.execute, offline_simulation=True)
            with self.subTest(case=i), self.assertRaises(StateStoreError) as error:
                store.compare_and_swap(self.sha, self.candidate)
            self.assertNotIn("synthetic-sensitive", str(error.exception))
            self.assertEqual([q for q, _ in fake.calls], [READ_QUERY, CAS_MUTATION])

    def test_fresh_readback_unavailable_does_not_authorize_send(self):
        def fail(_):
            raise TimeoutError("synthetic-sensitive-fresh-read")
        def after():
            self.fake.transform_read = fail
        self.fake.after_mutation = after
        with self.assertRaisesRegex(StateStoreError, "readback uncertain") as error:
            self.store.compare_and_swap(self.sha, self.candidate)
        self.assertNotIn("synthetic-sensitive", str(error.exception))
        self.assertEqual([q for q, _ in self.fake.calls], [READ_QUERY, CAS_MUTATION, READ_QUERY])
        self.mutation_attempts()

    def test_readback_changed_head_conflicts_even_with_valid_state(self):
        next_candidate = self.plan(self.candidate, uid(), "2026-12-22T03:00:00Z")
        self.fake.after_mutation = lambda: self.fake.advance(next_candidate)
        with self.assertRaisesRegex(StateStoreError, "readback uncertain"):
            self.store.compare_and_swap(self.sha, self.candidate)
        self.assertEqual([q for q, _ in self.fake.calls], [READ_QUERY, CAS_MUTATION, READ_QUERY])
        self.assertEqual(self.store.read().state, next_candidate)

    def test_readback_same_claimed_commit_but_changed_parent_or_bytes(self):
        wrong = self.plan(self.genesis, uid())
        for edit in (lambda e: target(e)["parents"]["nodes"][0].update(oid="c" * 40),
                     lambda e: target(e).update(tree=tree(state.encode_state(wrong)))):
            fake = FakeGraphQL(self.genesis)
            store = RemoteGitStateStore(execute=fake.execute, offline_simulation=True)
            def after():
                fake.transform_read = lambda envelope: changed(envelope, edit)
            fake.after_mutation = after
            with self.subTest(edit=edit), self.assertRaisesRegex(StateStoreError, "readback uncertain"):
                store.compare_and_swap(self.sha, self.candidate)
            self.assertEqual([q for q, _ in fake.calls], [READ_QUERY, CAS_MUTATION, READ_QUERY])

    def test_size_cap_on_read_and_candidate_is_fail_closed(self):
        with patch("telegram_bot.remote_state.MAX_STATE_BYTES", len(state.encode_state(self.genesis))):
            with self.assertRaisesRegex(StateStoreError, "candidate"):
                self.store.compare_and_swap(self.sha, self.candidate)
        self.only_read()
        self.fake.advance(self.candidate)
        with patch("telegram_bot.remote_state.MAX_STATE_BYTES", len(state.encode_state(self.genesis))):
            with self.assertRaises(StateStoreError):
                self.store.read()
        self.mutation_attempts(0)


class RemotePublisherTests(unittest.TestCase):
    """Existing publication service with injected fake GitHub and Telegram."""

    def setUp(self):
        self.genesis = state.initial_state(uid())
        self.slot, self.attempt, self.run = uid(), uid(), uid()
        self.plan = state.plan_slot(self.genesis, slot_id=self.slot, planned_at="2026-12-22T02:00:00Z",
                                    at="2026-12-22T01:00:00Z", run_id=self.run)
        self.fake = FakeGraphQL(self.genesis)
        self.fake.advance(self.plan)
        self.store = RemoteGitStateStore(execute=self.fake.execute, offline_simulation=True)
        self.catalog = content.load_catalog(ROOT / "content/posts.json", ROOT)
        self.post = self.catalog["posts"][0]["id"]
        self.calls = []
        self.no_socket = patch("socket.socket", side_effect=AssertionError("real network prohibited"))
        self.no_socket.start()
        self.addCleanup(self.no_socket.stop)
        self.client = TelegramClient(token="1:" + "invalid_fixture_" * 3, target=-123456, transport=self)
        self.publisher = PublisherService(store=self.store, client=self.client,
                                          clock=lambda: datetime(2026, 12, 22, 2, 0, tzinfo=timezone.utc))

    def send(self, request):
        # The fake sees the persisted reservation before synthetic acceptance.
        self.calls.append(request)
        snapshot = self.store.read()
        self.assertEqual(snapshot.state["plan_slots"][0]["status"], "reserved")
        self.assertEqual(snapshot.state["plan_slots"][0]["attempts"][0]["attempt_id"], self.attempt)
        return HttpResponse(200, b'{"ok":true,"result":{"message_id":123,"chat":{"id":-123456}}}')

    def publish(self):
        return self.publisher.send_once(self.catalog, ROOT, slot_id=self.slot, attempt_id=self.attempt,
                                        post_id=self.post, content_commit="a" * 40, run_id=self.run,
                                        cta_planned=False)

    def test_remote_reserve_before_fake_send_and_durable_confirmation(self):
        outcome = self.publish()
        self.assertEqual(outcome.status, "confirmed")
        self.assertEqual(len(self.calls), 1)
        current = self.store.read().state
        self.assertEqual(current["plan_slots"][0]["status"], "confirmed")
        self.assertEqual(current["plan_slots"][0]["attempts"][0]["message_id"], 123)
        self.assertEqual([e["action"] for e in current["journal"]], ["plan", "reserve", "confirm"])
        self.assertEqual(sum(q == CAS_MUTATION for q, _ in self.fake.calls), 2)

    def test_remote_reservation_unknown_means_no_transport(self):
        def uncertain():
            raise TimeoutError("synthetic outcome uncertain")
        self.fake.after_mutation = uncertain
        with self.assertRaisesRegex(PublishError, "reservation not verified"):
            self.publish()
        self.assertEqual(self.calls, [])
        self.assertEqual(self.store.read().state["plan_slots"][0]["status"], "reserved")
        self.assertEqual(sum(q == CAS_MUTATION for q, _ in self.fake.calls), 1)
        self.fake.after_mutation = None
        with self.assertRaises(PublishError):
            self.publish()
        self.assertEqual(self.calls, [])
        self.assertEqual(sum(q == CAS_MUTATION for q, _ in self.fake.calls), 1)

    def test_remote_confirmation_denied_never_resends(self):
        count = 0
        def deny_confirmation():
            nonlocal count
            count += 1
            if count > 1:
                return {"data": {"createCommitOnBranch": None}, "errors": [{"message": "denied fixture"}]}
        self.fake.before_mutation = deny_confirmation
        with self.assertRaisesRegex(PublishError, "stop and reconcile"):
            self.publish()
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.store.read().state["plan_slots"][0]["status"], "reserved")
        self.assertEqual(count, 2)
        self.fake.before_mutation = None
        with self.assertRaisesRegex(PublishError, "reservation not verified"):
            self.publish()
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(sum(q == CAS_MUTATION for q, _ in self.fake.calls), 2)


if __name__ == "__main__":
    unittest.main()
