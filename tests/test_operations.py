"""TASK-007 offline operations and monitoring, no real provider or network."""
from __future__ import annotations

import copy
from datetime import timedelta
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_scheduler import Fixture, BASE, ROOT, COMMIT, uid, ts
from telegram_bot import operations as ops, state, schedule_rules as rules
from telegram_bot.state_store import LocalGitStateStore
from telegram_bot.telegram_client import TelegramClient


class OperationTests(Fixture):
    def setUp(self):
        super().setUp()
        self.private_tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.private_tmp.cleanup)
        self.private=Path(self.private_tmp.name)
        self.control=self.private/'control';self.control.mkdir(mode=0o700)
        self.backup=self.private/'backup';self.backup.mkdir(mode=0o700)
        self.profile.update(daily_limit=3,allowed_hours=[0],min_per_hour=3,max_per_hour=3,
                  max_branded_cards_per_day=1,max_branded_videos_per_day=1,cta_percent=0)
        ops.initialize_control(self.root,self.control,at=BASE,confirm=True)
        self.planned=self.plan()
        self.slots=self.planned['plan_slots']
        self.now=rules.parse_at(self.slots[0]['planned_at'])
        self.raw=state.encode_state(self.planned)

    def hb(self,current=None,at=None,result='idle'):
        return ops.heartbeat_fixture(self.planned if current is None else current,
                           at=self.now if at is None else at,result=result)

    def status(self,current=None,profile=None,heartbeat='fresh',at=None):
        current=self.planned if current is None else current; at=self.now if at is None else at
        if heartbeat=='fresh':heartbeat=self.hb(current,at)
        return ops.monitor(current,self.profile if profile is None else profile,heartbeat,self.root,self.control,at=at)

    def tick(self,current=None,variants=None,profile=None,heartbeat='fresh',at=None,commit=COMMIT):
        current=self.planned if current is None else current;at=self.now if at is None else at
        if heartbeat=='fresh':heartbeat=self.hb(current,at)
        return ops.tick_dry_run(current,self.catalog,self.variants if variants is None else variants,self.root,self.control,
                 profile=self.profile if profile is None else profile,heartbeat=heartbeat,content_commit=commit,at=at)

    def test_explicit_control_sticky_hold_restart_no_reset(self):
        blank=self.private/'new';blank.mkdir(mode=0o700)
        with self.assertRaises(ops.OperationError):ops.initialize_control(self.root,blank,at=BASE)
        self.assertFalse(list(blank.iterdir()))
        with self.assertRaises(ops.OperationError):ops.control_status(self.root,blank,at=BASE)
        self.assertFalse(ops.control_status(self.root,self.control,at=BASE)['held'])
        with self.assertRaises(ops.OperationError):ops.place_hold(self.root,self.control,at=self.now,reason='operator_stop')
        hold=ops.place_hold(self.root,self.control,at=self.now,reason='operator_stop',confirm=True)
        self.assertTrue(hold['held']); persisted={p.name:p.read_bytes() for p in self.control.iterdir()}
        again=ops.place_hold(self.root,self.control,at=self.now+timedelta(seconds=1),reason='quota_anomaly',confirm=True)
        self.assertEqual(again['reason'],'operator_stop')
        with self.assertRaises(ops.OperationError):ops.initialize_control(self.root,self.control,at=self.now,confirm=True)
        self.assertEqual(persisted,{p.name:p.read_bytes() for p in self.control.iterdir()})
        self.assertIn('manual_hold',self.tick()['blocks'])
        self.assertEqual(self.tick()['transport_calls'],0)
        with self.assertRaises(ops.OperationError):ops.plan_preview(self.upgraded,self.catalog,self.variants,self.root,self.control,
                profile=self.profile,content_commit=COMMIT,seed=7,at=self.now,run_id=uid())

    def test_control_missing_corrupt_symlink_inside_repo_or_insecure(self):
        linked=self.private/'symlink';linked.symlink_to(self.control,target_is_directory=True)
        insecure=self.private/'insecure';insecure.mkdir(mode=0o755)
        inside=self.root/'guard';inside.mkdir(mode=0o700)
        for path in (linked,insecure,inside,self.control/'absent'):
            with self.subTest(path=path.name),self.assertRaises(ops.OperationError):
                ops.control_status(self.root,path,at=BASE)
        (self.control/ops.HOLD_NAME).write_text('{}')
        with self.assertRaises(ops.OperationError):self.tick()
        self.assertEqual(state.encode_state(self.planned),self.raw)

    def test_heartbeat_fresh_missing_stale_future_wrong_hash_error(self):
        self.assertEqual(self.status()['heartbeat']['status'],'fresh')
        self.assertEqual(self.status()['status'],'ok')
        cases=[(None,'missing'),(self.hb(at=self.now-timedelta(minutes=1)),'fresh'),
               (self.hb(at=self.now+timedelta(seconds=1)),'invalid'),
               (dict(self.hb(),state_sha256='a'*64),'snapshot_mismatch'),
               (self.hb(result='error'),'error')]
        for hb,reason in cases:
            with self.subTest(reason=reason):
                result=self.status(heartbeat=hb)
                self.assertEqual(result['heartbeat']['status'],reason)
                if reason!='fresh':self.assertEqual(result['status'],'blocked')
        stale_at=self.now+timedelta(seconds=ops.HEARTBEAT_MAX_AGE_SECONDS+1)
        self.assertEqual(self.status(heartbeat=self.hb(),at=stale_at)['heartbeat']['status'],'stale')

    def test_real_state_counts_quota_and_safe_structured_output(self):
        slot=self.slots[0]; reserved=self.reserve(self.planned,slot); current=self.resolve(reserved,slot,1)
        result=self.status(current,at=self.now)
        self.assertEqual(result['counts']['total'],1)
        self.assertEqual(result['slot_counts']['confirmed'],1)
        self.assertEqual(result['remaining']['total'],2)
        self.assertEqual(result['state_revision'],current['revision'])
        log=json.dumps(result,ensure_ascii=False)
        self.assertNotIn(self.catalog['posts'][0]['text'],log)
        self.assertNotIn('chat_id',log)
        self.assertNotIn('BOT_TOKEN',log)
        self.assertEqual(result['publication_enabled'],False)

    def test_unknown_reserved_and_system_failure_stop_even_fresh_heartbeat(self):
        slot=self.slots[0];reserved=self.reserve(self.planned,slot)
        common=dict(slot_id=slot['slot_id'],attempt_id=reserved['plan_slots'][0]['attempts'][-1]['attempt_id'],at=ts(self.now),run_id=self.run)
        unknown=state.mark_unknown(reserved,reason='timeout',**common)
        rejected=state.reject(reserved,reason='auth_invalid',retry_after=None,**common)
        for current,reason in ((reserved,'unresolved_attempt'),(unknown,'unresolved_attempt'),(rejected,'configuration_failure')):
            with self.subTest(reason=reason):
                out=self.tick(current)
                self.assertEqual(out['status'],'blocked');self.assertIn(reason,out['blocks']);self.assertEqual(out['transport_calls'],0)

    def test_offline_would_send_checks_assignment_without_client_or_cas(self):
        with patch.object(TelegramClient,'__init__',side_effect=AssertionError('client forbidden')),\
             patch.object(LocalGitStateStore,'compare_and_swap',side_effect=AssertionError('CAS forbidden')):
            out=self.tick()
        self.assertEqual(out['status'],'would_send');self.assertEqual(out['transport_calls'],0)
        a=self.slots[0]['assignment']
        self.assertEqual(out['assignment']['payload_digest'],a['payload_digest'])
        self.assertEqual(out['assignment']['method'],{'plain':'sendMessage','card':'sendPhoto','video':'sendVideo'}[a['variant_type']])
        self.assertEqual(self.raw,state.encode_state(self.planned))
        self.assertFalse(self.transport.calls)

    def test_wrong_content_pin_and_changed_branded_bytes_stop(self):
        with self.assertRaises(ops.OperationError):self.tick(commit='b'*40)
        slot=next(s for s in self.slots if s['assignment']['variant_type']!='plain')
        v=next(v for v in self.variants if v['variant_id']==slot['assignment']['variant_id'])
        path=self.root/v['media'];raw=path.read_bytes();path.write_bytes(raw+b'changed')
        due=rules.parse_at(slot['planned_at'])
        with self.assertRaises(ops.OperationError):self.tick(at=due)
        path.write_bytes(raw)
        changed=copy.deepcopy(self.variants)
        next(x for x in changed if x['variant_id']==v['variant_id'])['rights_approved']=False
        with self.assertRaises(ops.OperationError):self.tick(variants=changed,at=due)
        self.assertEqual(self.raw,state.encode_state(self.planned))

    def test_plan_preview_does_not_change_or_replace_saved_day(self):
        first=ops.plan_preview(self.upgraded,self.catalog,self.variants,self.root,self.control,
             profile=self.profile,content_commit=COMMIT,seed=7,at=BASE,run_id=self.run)
        self.assertEqual(first['status'],'plan_preview');self.assertEqual(len(first['slots']),3)
        previous=ops.plan_preview(self.planned,self.catalog,[],self.root,self.control,
             profile=self.profile,content_commit=COMMIT,seed=999,at=BASE,run_id=uid())
        self.assertEqual(previous['status'],'existing_plan');self.assertEqual(previous['slots'],first['slots'])
        self.assertEqual(state.encode_state(self.planned),self.raw)
        self.assertFalse(self.upgraded['plan_slots'])

    def test_clock_profile_and_live_mode_rejected(self):
        changed={**self.profile,'daily_limit':2}
        out=self.tick(profile=changed);self.assertIn('profile_mismatch',out['blocks'])
        with self.assertRaises(ops.OperationError):self.tick(profile={**self.profile,'publication_enabled':True})
        with self.assertRaises(ops.OperationError):
            self.status(heartbeat=None,at=BASE-timedelta(seconds=1))
        reserved=self.reserve(self.planned,self.slots[0])
        out=self.status(reserved,heartbeat=None,at=BASE)
        self.assertIn('clock_moved_backwards',out['blocks'])

    def test_no_catchup_uses_newest_and_quiet_period_not_gap(self):
        later=rules.parse_at(self.slots[-1]['planned_at'])
        result=self.tick(at=later)
        self.assertEqual(result['status'],'would_send');self.assertEqual(result['would_expire'],2)
        self.assertEqual(result['assignment']['slot_id'],self.slots[-1]['slot_id'])
        quiet=BASE+timedelta(hours=3)
        status=self.status(at=quiet)
        self.assertFalse(status['active_window']);self.assertEqual(status['today_overdue'],3)
        self.assertNotIn('confirmation_gap',status['blocks'])
        self.assertEqual(self.tick(at=quiet)['status'],'idle')
        self.assertEqual(state.encode_state(self.planned),self.raw)

    def test_confirmation_gap_in_active_window_and_missing_plan(self):
        profile={**self.profile,'allowed_hours':[0,1,2], 'daily_limit':9}
        planned=self.plan(profile=profile)
        at=BASE+timedelta(hours=2,minutes=1)
        status=self.status(planned,profile,at=at)
        self.assertIn('confirmation_gap',status['blocks'])
        missing=self.status(self.upgraded,profile,at=BASE)
        self.assertIn('day_plan_missing',missing['warnings'])

    def test_durable_rate_limit_deferred(self):
        slot=self.slots[0];reserved=self.reserve(self.planned,slot)
        attempt=reserved['plan_slots'][0]['attempts'][-1]['attempt_id']
        current=state.reject(reserved,slot_id=slot['slot_id'],attempt_id=attempt,reason='rate_limited',
                    retry_after=ts(self.now+timedelta(minutes=1)),at=ts(self.now),run_id=self.run)
        out=self.tick(current)
        self.assertEqual(out['status'],'deferred');self.assertIn('rate_limit_wait',out['warnings'])

    def test_backup_copy_verifies_no_restore_and_tamper_no_overwrite(self):
        with self.assertRaises(ops.OperationError):ops.create_backup(self.planned,self.catalog,self.root,self.backup,
                                                           content_commit=COMMIT,at=self.now)
        self.assertFalse(list(self.backup.iterdir()))
        result=ops.create_backup(self.planned,self.catalog,self.root,self.backup,content_commit=COMMIT,at=self.now,confirm=True)
        path=self.backup/result['filename']; raw=path.read_bytes();bundle=json.loads(raw)
        self.assertEqual(result['status'],'backup_created');self.assertFalse(result['restored'])
        self.assertEqual(ops.verify_backup(bundle,self.root)['status'],'backup_verified')
        self.assertEqual(state.encode_state(bundle['state']),self.raw)
        self.assertEqual(bundle['catalog'],self.catalog)
        with self.assertRaises(ops.OperationError):ops.create_backup(self.planned,self.catalog,self.root,self.backup,
                                                            content_commit=COMMIT,at=self.now,confirm=True)
        self.assertEqual(path.read_bytes(),raw)
        bundle['content_commit']='b'*40
        with self.assertRaises(ops.OperationError):ops.verify_backup(bundle,self.root)
        self.assertEqual(state.encode_state(self.planned),self.raw)

    def test_validate_and_post_preview_omit_text(self):
        result=ops.validate_snapshot(self.planned,self.catalog,self.root)
        self.assertEqual(result['posts'],len(self.catalog['posts']))
        first=self.catalog['posts'][0]
        summary=ops.preview_post(self.catalog,self.root,post_id=first['id'])
        self.assertEqual(summary['method'],'sendMessage')
        self.assertNotIn(first['text'],json.dumps(summary,ensure_ascii=False))

    def test_cli_no_live_command_no_secret_or_state_change(self):
        (self.root/'content').mkdir();(self.root/'content/posts.json').write_text(json.dumps(self.catalog,ensure_ascii=False))
        statefile=self.private/'state.json';statefile.write_bytes(self.raw)
        profile=self.private/'profile.json';profile.write_text(json.dumps(self.profile))
        variants=self.private/'variants.json';variants.write_text(json.dumps(self.variants))
        heartbeat=self.private/'heartbeat.json';heartbeat.write_text(json.dumps(self.hb()))
        command=[sys.executable,'-B',str(ROOT/'scripts/bot_offline.py'),'tick','--repo-root',str(self.root),
              '--control-root',str(self.control),'--state-file',str(statefile),'--profile',str(profile),
              '--variants',str(variants),'--heartbeat',str(heartbeat),'--at',ts(self.now),'--content-commit',COMMIT]
        for args in ([],['--live']):
            bad=subprocess.run(command+args,capture_output=True,timeout=10)
            self.assertNotEqual(bad.returncode,0)
        ok=subprocess.run(command+['--dry-run'],capture_output=True,timeout=10)
        self.assertEqual(ok.returncode,0,ok.stderr.decode())
        self.assertEqual(json.loads(ok.stdout)['status'],'would_send')
        self.assertEqual(statefile.read_bytes(),self.raw)
        self.assertNotIn(self.catalog['posts'][0]['text'].encode(),ok.stdout)


if __name__=='__main__':unittest.main()
