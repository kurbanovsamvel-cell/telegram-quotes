"""Sharded encoding, fail-closed witness and synthetic CAS fixture."""
import copy
from pathlib import Path
import sys
import subprocess
import tempfile
import unittest
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from telegram_bot import content, sharded_git_journal as journal, state

AT = '2026-12-22T21:00:00Z'

def uid():
    return str(uuid4())


class JournalTests(unittest.TestCase):
    def setUp(self):
        self.files, self.witness = journal.initialize(store_id=uid(), initial_cycle_id=uid())
        self.run = uid()
        self.slot = uid()
        self.attempt = uid()
        self.catalog = content.load_catalog(ROOT / 'content/trial/posts.json', ROOT)

    def read(self):
        return journal.read(self.files, witness=self.witness)

    def append(self, candidate):
        prior = dict(self.files)
        change = journal.plan_append(self.files, witness=self.witness, candidate=candidate)
        self.assertEqual(set(change.additions), {'head.json', journal.event_path(candidate['revision'])})
        self.assertNotIn(journal.event_path(candidate['revision']), prior)
        self.files.update(change.additions)
        for path, raw in prior.items():
            if path != 'head.json':
                self.assertEqual(self.files[path], raw)
        self.witness = change.next_witness
        self.assertEqual(self.read(), candidate)

    def plan(self):
        return state.plan_slot(self.read(), slot_id=self.slot, planned_at=AT, at=AT, run_id=self.run)

    def reserve(self):
        return state.reserve_catalog_post(self.read(), self.catalog, ROOT, slot_id=self.slot,
                    attempt_id=self.attempt, post_id=self.catalog['posts'][0]['id'],
                    content_commit='a'*40, at=AT, run_id=self.run)

    def test_replay_reserve_confirm(self):
        self.append(self.plan())
        self.append(self.reserve())
        self.assertEqual(self.read()['plan_slots'][0]['status'], 'reserved')
        self.append(state.confirm(self.read(), slot_id=self.slot, attempt_id=self.attempt,
                    message_id=123, confirmed_at=AT, at=AT, run_id=self.run))
        self.assertEqual(self.read()['plan_slots'][0]['status'], 'confirmed')
        self.assertEqual(len(self.files), 4)

    def test_tamper_missing_extra_rollback_and_missing_witness_fail(self):
        genesis, stale = dict(self.files), self.witness
        self.append(self.plan())
        for corrupt in (genesis, self.files | {journal.event_path(2): b'{}'},
                        self.files | {journal.event_path(1): b'{}'}, {'head.json': self.files['head.json']}):
            with self.assertRaises(state.StateError):
                journal.read(corrupt, witness=self.witness)
        with self.assertRaises(state.StateError):
            journal.read(self.files, witness=stale)
        with self.assertRaises(state.StateError):
            journal.read(self.files, witness=None)

    def test_unconfirmed_witness_blocks_and_no_history_rewrite(self):
        self.append(self.plan())
        plan = journal.plan_append(self.files, witness=self.witness, candidate=self.reserve())
        new = self.files | plan.additions
        # A CAS may have actually committed, while its acknowledgement was lost.
        with self.assertRaises(state.StateError):
            journal.read(new, witness=self.witness)
        candidate = copy.deepcopy(self.read())
        candidate['journal'][0]['slot_id'] = uid()
        with self.assertRaises(state.StateError):
            journal.plan_append(self.files, witness=self.witness, candidate=candidate)

    def test_unknown_stays_unresolved(self):
        self.append(self.plan())
        self.append(self.reserve())
        self.append(state.mark_unknown(self.read(), slot_id=self.slot, attempt_id=self.attempt,
                                      reason='timeout', at=AT, run_id=self.run))
        with self.assertRaises(state.StateError):
            state.eligible_catalog_posts(self.read(), self.catalog, ROOT)

    def test_competing_plans_start_from_same_head_only_one_git_cas(self):
        # Actual local Git ref CAS, in an isolated bare repository. No remote.
        snapshot = dict(self.files)
        first = journal.plan_append(snapshot, witness=self.witness, candidate=self.plan())
        other = state.plan_slot(self.read(), slot_id=uid(), planned_at=AT, at=AT, run_id=self.run)
        second = journal.plan_append(snapshot, witness=self.witness, candidate=other)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(['git', 'init', '--bare', str(root)], check=True, capture_output=True)
            def git(*args, raw=None, check=True):
                return subprocess.run(['git', '--git-dir', str(root), '-c', 'user.name=Fixture',
                                       '-c', 'user.email=fixture@example.invalid', *args],
                                      input=raw, check=check, capture_output=True)
            def commit(files, parent=None):
                # Write exact staged blobs into an initially empty temporary index.
                git('read-tree', '--empty')
                for path, data in sorted(files.items()):
                    blob = git('hash-object', '-w', '--stdin', raw=data).stdout.decode().strip()
                    git('update-index', '--add', '--cacheinfo', '100644', blob, path)
                tree = git('write-tree').stdout.decode().strip()
                args = ['commit-tree', tree, '-m', 'offline fixture']
                if parent:
                    args.extend(['-p', parent])
                return git(*args).stdout.decode().strip()
            base = commit(snapshot)
            ref = 'refs/heads/bot-state-fixture'
            git('update-ref', ref, base)
            winner = commit(snapshot | first.additions, base)
            loser = commit(snapshot | second.additions, base)
            self.assertEqual(git('update-ref', ref, winner, base).returncode, 0)
            self.assertNotEqual(git('update-ref', ref, loser, base, check=False).returncode, 0)
            self.assertEqual(git('rev-parse', ref).stdout.decode().strip(), winner)
            paths = git('ls-tree', '-r', '--name-only', winner).stdout.decode().splitlines()
            readback = {path: git('show', f'{winner}:{path}').stdout for path in paths}
            self.assertEqual(journal.read(readback, witness=first.next_witness)
                             ['plan_slots'][0]['slot_id'], self.slot)
            with self.assertRaises(state.StateError):
                journal.read(readback, witness=second.next_witness)
