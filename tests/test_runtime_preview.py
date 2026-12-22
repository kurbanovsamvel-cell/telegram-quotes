"""TASK-009 integrated offline fixture runtime; sockets and real APIs forbidden."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import copy
import hashlib
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'src'))
from telegram_bot import operations, runtime_preview as runtime, schedule_rules as rules, state
from telegram_bot.state_store import LocalGitStateStore, StateStoreError

BASE=datetime(2026,12,21,21,0,tzinfo=timezone.utc)  # MSK midnight
COMMIT='a'*40


def uid():
    return str(uuid4())


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.source=self.root/'source'; self.source.mkdir()
        (self.source/'images').mkdir()
        self.fixture=self.root/'fixture';self.fixture.mkdir(mode=0o700)
        self.catalog={'schema_version':1,'posts':[]}
        self.variants=[]
        for n in range(60):
            post={'id':uid(),'type':'text','text':f'Синтетическое сообщение {n}',
                  'author':None,'source':None,'attribution_status':'unverified',
                  'media':None,'status':'approved','tags':[],'cta_policy':'never'}
            self.catalog['posts'].append(post)
            for kind,ext,raw in (('card','.png',b'\x89PNG\r\n\x1a\nfixture'),
                                 ('video','.mp4',b'\x00\x00\x00\x0cftypabcd')):
                path=f'images/{n}-{kind}{ext}'
                (self.source/path).write_bytes(raw)
                self.variants.append({'variant_id':uid(),'post_id':post['id'],
                      'variant_type':kind,'media':path,'media_sha256':hashlib.sha256(raw).hexdigest(),
                      'status':'approved','editorial_approved':True,'rights_approved':True,
                      'logo_approved':True,'duration_seconds':6 if kind=='video' else None,
                      'audio_approved':kind=='video'})
        self.profile=rules.profile_defaults(); self.cycle,self.run=uid(),uid()
        for target in ('socket.socket','socket.create_connection','http.client.HTTPSConnection'):
            guard=patch(target,side_effect=AssertionError('network forbidden'))
            guard.start();self.addCleanup(guard.stop)

    def args(self,**changes):
        return dict(repo_root=self.source,catalog=self.catalog,variants=self.variants,
                    content_commit=COMMIT,profile=self.profile)|changes

    def init(self,confirm=True,**changes):
        return runtime.RuntimePreview.initialize(self.fixture,**self.args(**changes),
                            cycle_id=self.cycle,at=BASE,confirm=confirm)

    def restart(self,**changes):
        return runtime.RuntimePreview(self.fixture,**self.args(**changes))

    def read(self):
        return LocalGitStateStore(self.fixture/runtime.STATE_DIR).read()

    def plan(self,bot=None,at=BASE,seed=7):
        return (bot or self.restart()).plan_day(at=at,seed=seed,run_id=self.run,confirm=True)

    def first(self):
        return self.read().state['plan_slots'][0]

    def tick(self,bot,slot=None,**kwargs):
        return bot.tick(at=rules.parse_at((slot or self.first())['planned_at']),run_id=self.run,
                        **kwargs)

    def test_explicit_init_and_disabled_default_no_mock_or_mutation(self):
        with self.assertRaises(runtime.RuntimePreviewError): self.init(confirm=False)
        self.assertEqual(list(self.fixture.iterdir()),[])
        with self.assertRaises(runtime.RuntimePreviewError):
            self.init(profile={**self.profile,'publication_enabled':True})
        self.assertEqual(list(self.fixture.iterdir()),[])
        bot=self.init()
        revision=self.read().state['revision']
        with patch.object(runtime._SyntheticTransport,'send',side_effect=AssertionError('no mock calls')):
            preview=bot.plan_day(at=BASE,seed=7,run_id=self.run)
            self.assertEqual(preview['status'],'plan_preview')
            self.assertEqual(self.read().state['revision'],revision)
            self.plan(bot)
            snapshot=self.read()
            result=self.tick(bot)
            self.assertEqual(result['status'],'would_send')
            self.assertFalse(result['state_changed'])
            self.assertEqual(self.read().sha,snapshot.sha)
            self.assertEqual(result['simulated_transport_calls'],0)
            self.assertEqual(result['real_transport_calls'],0)
            self.assertFalse(result['publication_enabled'])
            self.assertEqual(result['heartbeat_source'],'synthetic_fixture')

    def test_mixed_plan_persisted_across_restart_and_no_extra_slots(self):
        bot=self.init(); plan=self.plan(bot)
        self.assertEqual(plan['status'],'planned_fixture')
        self.assertEqual(plan['planned_counts']['card'],15)
        self.assertEqual(plan['planned_counts']['video'],5)
        self.assertEqual(len(plan['slots']),sum(plan['planned_counts'].values()))
        self.assertLessEqual(len(plan['slots']),60)
        self.assertEqual(len({s['post_id'] for s in plan['slots']}),len(plan['slots']))
        baseline=self.read().sha
        result=self.plan(self.restart(),seed=999)
        self.assertEqual(result['status'],'existing_plan')
        self.assertEqual(result['slots'],plan['slots'])
        self.assertEqual(self.read().sha,baseline)
        # Same catalog and seed, no eligible media -> exact same total slots.
        other=self.root/'other';other.mkdir(mode=0o700)
        plain=runtime.RuntimePreview.initialize(other,**self.args(variants=[]),
                              cycle_id=self.cycle,at=BASE,confirm=True)
        unbranded=self.plan(plain)
        self.assertEqual(len(unbranded['slots']),len(plan['slots']))
        self.assertEqual(unbranded['planned_counts']['card'],0)
        self.assertEqual(unbranded['planned_counts']['video'],0)

    def test_full_mixed_day_uses_exact_quotas_and_next_day_does_not_carry(self):
        self.profile.update(allowed_hours=list(range(7)),min_per_hour=3,max_per_hour=3,daily_limit=21)
        bot=self.init();plan=self.plan(bot)
        self.assertEqual(len(plan['slots']),21)
        self.assertEqual(plan['planned_counts'],{'plain':1,'card':15,'video':5})
        slots=self.read().state['plan_slots']
        for slot in slots:
            result=self.tick(bot,slot,confirm=True)
            self.assertEqual(result['status'],'simulated_confirmed')
            self.assertEqual(result['simulated_transport_calls'],1)
            self.assertEqual(result['real_transport_calls'],0)
        end=rules.parse_at(slots[-1]['planned_at'])
        counts=bot.status(at=end)['counts']
        self.assertEqual((counts['total'],counts['card'],counts['video']),(21,15,5))
        self.assertEqual(bot.status(at=BASE+timedelta(days=1))['counts'],{'total':0,'hour':0,'card':0,'video':0})
        new=self.plan(self.restart(),at=BASE+timedelta(days=1))
        self.assertEqual(new['planned_counts'],{'plain':1,'card':15,'video':5})
        self.assertFalse({a['post_id'] for a in plan['slots']} & {a['post_id'] for a in new['slots']})

    def test_real_scheduler_publisher_confirmation_and_restart(self):
        bot=self.init();self.plan(bot)
        slot=self.first(); result=self.tick(bot,confirm=True)
        self.assertEqual(result['status'],'simulated_confirmed')
        self.assertEqual(result['simulated_transport_calls'],1)
        self.assertEqual(result['real_transport_calls'],0)
        self.assertEqual(self.first()['status'],'confirmed')
        self.assertEqual(self.first()['assignment'],slot['assignment'])
        self.assertEqual(self.read().state['journal'][-2]['action'],'reserve_scheduled')
        self.assertEqual(self.read().state['journal'][-1]['action'],'confirm')
        prior=self.read().sha
        again=self.tick(self.restart(),confirm=True)
        self.assertEqual(again['status'],'idle')
        self.assertEqual(again['simulated_transport_calls'],0)
        self.assertEqual(self.read().sha,prior)

    def test_timeout_creates_unknown_and_sticky_hold_no_resend(self):
        bot=self.init();self.plan(bot)
        result=self.tick(bot,confirm=True,outcome='timeout')
        self.assertEqual(result['status'],'simulated_unknown')
        self.assertEqual(result['outcome_reason'],'timeout')
        self.assertEqual(result['simulated_transport_calls'],1)
        self.assertEqual(self.first()['status'],'unknown')
        self.assertTrue(result['held'])
        prior=self.read().sha
        again=self.tick(self.restart(),confirm=True)
        self.assertEqual(again['status'],'blocked')
        self.assertIn('unresolved_attempt',again['blocks'])
        self.assertIn('manual_hold',again['blocks'])
        self.assertEqual(again['simulated_transport_calls'],0)
        self.assertEqual(self.read().sha,prior)

    def test_manual_hold_blocks_plan_and_tick_without_state_write(self):
        bot=self.init();self.plan(bot)
        held_at=BASE+timedelta(seconds=30)
        result=bot.hold(at=held_at,reason='operator_stop',confirm=True)
        self.assertEqual(result['status'],'blocked')
        self.assertTrue(result['held'])
        prior=self.read().sha
        with patch.object(runtime._SyntheticTransport,'send',side_effect=AssertionError('held')):
            result=self.tick(self.restart(),confirm=True)
            self.assertEqual(result['simulated_transport_calls'],0)
            self.assertEqual(self.plan(self.restart(),at=BASE+timedelta(days=1))['status'],'blocked')
        self.assertEqual(self.read().sha,prior)

    def test_strict_pin_rejects_catalog_profile_variant_or_sha_changes(self):
        bot=self.init();self.plan(bot)
        original=self.read().sha
        changes=[{'content_commit':'b'*40}, {'profile':{**self.profile,'daily_limit':1}},
                 {'profile':{**self.profile,'publication_enabled':True}},
                 {'variants':self.variants[::-1]}, {'catalog':copy.deepcopy(self.catalog)}]
        changes[-1]['catalog']['posts'][0]['text']='Changed text'
        for change in changes:
            with self.subTest(fields=tuple(change)),self.assertRaises(runtime.RuntimePreviewError):
                self.restart(**change)
        self.assertEqual(self.read().sha,original)

    def test_selected_media_change_blocks_tick_and_sticks_hold(self):
        # Select a short plan of exclusively branded slots to avoid the
        # intentionally conservative confirmation-gap diagnostic.
        self.profile.update(daily_limit=3,max_branded_cards_per_day=3,max_branded_videos_per_day=3)
        bot=self.init()
        # First slot may be text, so find earliest branded slot and run at its time.
        self.plan(bot)
        target=next(s for s in self.read().state['plan_slots'] if s['assignment']['variant_type']!='plain')
        variant=next(v for v in self.variants if v['variant_id']==target['assignment']['variant_id'])
        media=self.source/variant['media'];media.write_bytes(media.read_bytes()+b'changed')
        with patch.object(runtime._SyntheticTransport,'send',side_effect=AssertionError('no mock')):
            with self.assertRaises(runtime.RuntimePreviewError): self.tick(bot,target,confirm=True)
        result=self.restart().status(at=rules.parse_at(target['planned_at']))
        self.assertTrue(result['held'])
        self.assertIn('manual_hold',result['blocks'])

    def test_known_rejection_rate_limit_and_config_block(self):
        bot=self.init();self.plan(bot)
        first=self.first();due=rules.parse_at(first['planned_at'])
        rejected=bot.tick(at=due,run_id=self.run,confirm=True,outcome='rate_limited')
        self.assertEqual(rejected['status'],'simulated_rejected')
        self.assertEqual(rejected['outcome_reason'],'rate_limited')
        deferred=bot.tick(at=due+timedelta(seconds=30),run_id=self.run,confirm=True)
        self.assertEqual(deferred['status'],'deferred')
        self.assertEqual(deferred['simulated_transport_calls'],0)
        auth=bot.tick(at=due+timedelta(seconds=60),run_id=self.run,confirm=True,outcome='auth_invalid')
        self.assertEqual(auth['outcome_reason'],'auth_invalid')
        self.assertEqual(self.restart().status(at=due+timedelta(seconds=60))['status'],'blocked')
        self.assertIn('configuration_failure',self.restart().status(at=due+timedelta(seconds=60))['blocks'])

    def test_no_reset_no_repo_write_no_symlink_no_wrong_permissions(self):
        bot=self.init();original=self.read().sha
        with self.assertRaises(runtime.RuntimePreviewError): self.init()
        self.assertEqual(self.read().sha,original)
        nested=self.source/'nested';nested.mkdir(mode=0o700)
        with self.assertRaises(runtime.RuntimePreviewError):
            runtime.RuntimePreview.initialize(nested,**self.args(),cycle_id=self.cycle,at=BASE,confirm=True)
        self.assertEqual(list(nested.iterdir()),[])
        shared=self.root/'shared';shared.mkdir(mode=0o755)
        with self.assertRaises(runtime.RuntimePreviewError):
            runtime.RuntimePreview.initialize(shared,**self.args(),cycle_id=self.cycle,at=BASE,confirm=True)
        symlink=self.root/'symlink';symlink.symlink_to(self.fixture,target_is_directory=True)
        with self.assertRaises(runtime.RuntimePreviewError): runtime.RuntimePreview(symlink,**self.args())
        self.assertEqual(bot.status(at=BASE)['state_sha'],original)

    def test_persistence_uncertain_blocks_without_synthetic_transport(self):
        bot=self.init();self.plan(bot)
        with patch.object(LocalGitStateStore,'compare_and_swap',side_effect=StateStoreError('fixture failure')), \
             patch.object(runtime._SyntheticTransport,'send',side_effect=AssertionError('no mock')):
            with self.assertRaises(runtime.RuntimePreviewError): self.tick(bot,confirm=True)
        self.assertTrue(self.restart().status(at=rules.parse_at(self.first()['planned_at']))['held'])
        self.assertEqual(self.first()['status'],'planned')


if __name__=='__main__': unittest.main()
