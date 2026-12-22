"""Owner selected the text-only trial; this test cannot send to Telegram."""
from datetime import datetime, timezone
import csv
import hashlib
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from telegram_bot import content, runtime_preview as runtime, schedule_rules as rules, state
from telegram_bot.state_store import LocalGitStateStore

TRIAL = ROOT / 'content' / 'trial'
BASE = datetime(2026, 12, 22, 21, 0, tzinfo=timezone.utc)  # synthetic 23 Dec MSK
COMMIT = 'a' * 40  # synthetic pin, no production identity


class TextTrial(unittest.TestCase):
    def setUp(self):
        for target in ('socket.socket', 'socket.create_connection', 'http.client.HTTPSConnection'):
            guard = patch(target, side_effect=AssertionError('network forbidden'))
            guard.start()
            self.addCleanup(guard.stop)
        self.catalog = content.load_catalog(TRIAL / 'posts.json', ROOT)

    def test_exact_batch_and_no_legacy_duplicate(self):
        posts = self.catalog['posts']
        self.assertEqual(len(posts), 100)
        self.assertEqual(len({p['id'] for p in posts}), 100)
        with (TRIAL / 'quotes.csv').open(encoding='utf-8', newline='') as f:
            self.assertEqual(list(csv.reader(f, delimiter=';')), [[p['text'], ''] for p in posts])
        for p in posts:
            self.assertEqual((p['type'], p['media'], p['author'], p['status'], p['cta_policy']),
                             ('text', None, None, 'approved', 'never'))
            self.assertNotIn('\u2014', p['text'])
        self.assertEqual(hashlib.sha256((TRIAL / 'posts.json').read_bytes()).hexdigest(),
                         '8cbd397fcb562e6aa510fd03977eabe9d3219064b43eb28bbabf10d435738b39')
        # Legacy catalog contains remote-only media, so parse rather than resolve media paths.
        old = content.parse_json((ROOT / 'content' / 'posts.json').read_bytes())['posts']
        norm = lambda s: content.normalized_text(s.replace('\u2014', '\u2013'))
        self.assertFalse({norm(p['text']) for p in posts} & {norm(p['text']) for p in old})

    def test_one_text_confirmed_and_restart_or_timeout(self):
        # Restrict the fixture to exactly the first prepared text, no random media or CTA.
        catalog = {'schema_version': 1, 'posts': [self.catalog['posts'][0]]}
        profile = rules.profile_defaults()
        profile.update(allowed_hours=[0], min_per_hour=1, max_per_hour=1, daily_limit=1,
                       cta_percent=0, max_branded_cards_per_day=0, max_branded_videos_per_day=0)
        args = dict(repo_root=ROOT, catalog=catalog, variants=[], content_commit=COMMIT, profile=profile)
        for outcome, expected, restarted in (('confirmed', 'simulated_confirmed', 'idle'),
                                              ('timeout', 'simulated_unknown', 'blocked')):
            with self.subTest(outcome=outcome), tempfile.TemporaryDirectory() as tmp:
                fixture = Path(tmp)
                run = str(uuid4())
                bot = runtime.RuntimePreview.initialize(fixture, **args, cycle_id=str(uuid4()),
                                                        at=BASE, confirm=True)
                plan = bot.plan_day(at=BASE, seed=7, run_id=run, confirm=True)
                self.assertEqual(plan['planned_counts'], {'plain': 1, 'card': 0, 'video': 0})
                store = LocalGitStateStore(fixture / runtime.STATE_DIR)
                at = rules.parse_at(store.read().state['plan_slots'][0]['planned_at'])
                kwargs = {} if outcome == 'confirmed' else {'outcome': outcome}
                result = bot.tick(at=at, run_id=run, confirm=True, **kwargs)
                self.assertEqual(result['status'], expected)
                self.assertEqual(result['simulated_transport_calls'], 1)
                self.assertEqual(result['real_transport_calls'], 0)
                snap = store.read()
                self.assertEqual(snap.state['plan_slots'][0]['post_id'], catalog['posts'][0]['id'])
                self.assertEqual(snap.state['journal'][-2]['action'], 'reserve_scheduled')
                again = runtime.RuntimePreview(fixture, **args).tick(at=at, run_id=str(uuid4()), confirm=True)
                self.assertEqual(again['status'], restarted)
                self.assertEqual(again['simulated_transport_calls'], 0)
                self.assertEqual(again['real_transport_calls'], 0)
                self.assertEqual(store.read().sha, snap.sha)
                state.validate_state(snap.state)
