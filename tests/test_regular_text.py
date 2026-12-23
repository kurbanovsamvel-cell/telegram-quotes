"""TASK-022 no network: actual pilot logic and sharded regular rehearsal."""
from datetime import datetime, timedelta, timezone
import csv
import hashlib
import io
import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from telegram_bot import regular_text as rt, regular_fixture as rf, state, scheduler, content, telegram_client as tg
from telegram_bot import sharded_git_journal as journal, schedule_rules as rules
from telegram_bot import remote_sharded_trial as pilot, live_text_trial as live

ROOT=Path(__file__).resolve().parents[1]
PILOT_AT=datetime(2026,12,22,11,30,tzinfo=timezone.utc)
DAY0=datetime(2026,12,22,21,0,tzinfo=timezone.utc)  # 23 Dec 00:00 MSK


def uid(): return str(uuid4())
def ts(at): return state._utc(at)


# Synthetic fixture labels, not actual attributed quotations or production data.
def rows_bytes(rows):
    out=io.StringIO(newline="")
    csv.writer(out,delimiter=";",lineterminator="\n").writerows(rows)
    return out.getvalue().encode("utf-8")


def mixed_rows(raw):
    rows=list(csv.reader(io.StringIO(raw.decode("utf-8"),newline=""),delimiter=";"))
    return [(text, "-Тестовый Автор" if i%2==0 else "") for i,(text,_) in enumerate(rows)]


def confirmed_pilot():
    files, anchor=journal.initialize(store_id=uid(),initial_cycle_id=uid())
    current=journal.read(files,witness=anchor)
    run=uid()
    def append(candidate):
        nonlocal files,anchor,current
        planned=journal.plan_append(files,witness=anchor,candidate=candidate)
        files=files|planned.additions
        anchor=planned.next_witness
        current=candidate
    append(state.upgrade_schedule(current,owner_approved=True,at=ts(PILOT_AT),run_id=run))
    profile=rules.profile_defaults()
    profile.update(allowed_hours=[14],min_per_hour=1,max_per_hour=1,daily_limit=1,
                   cta_percent=0,max_branded_cards_per_day=0,max_branded_videos_per_day=0,max_lateness_seconds=300)
    p=live.catalog(ROOT)["posts"][0]
    a=scheduler._assignment(p,None,ROOT,content_commit=pilot.PILOT_COMMIT,cta=False,slot_id=uid(),due=PILOT_AT)
    append(state.schedule_day(current,date=rules.local_day(PILOT_AT),profile=profile,seed=0,
                              assignments=[a],at=ts(PILOT_AT),run_id=run))
    attempt=uid()
    append(state.reserve_scheduled(current,assignment=a,slot_id=a["slot_id"],attempt_id=attempt,at=ts(PILOT_AT),run_id=run))
    append(state.confirm(current,slot_id=a["slot_id"],attempt_id=attempt,message_id=123,
                         confirmed_at=ts(PILOT_AT),at=ts(PILOT_AT),run_id=run))
    return files,anchor


class RegularTextTests(TestCase):
    def setUp(self):
        for target in ("socket.socket","socket.create_connection","http.client.HTTPSConnection"):
            x=patch(target,side_effect=AssertionError("network forbidden"));x.start();self.addCleanup(x.stop)
        self.files,self.anchor=confirmed_pilot()
        self.store=rf.FixtureStore(files=self.files,anchor=self.anchor,commit="a"*40)
        self.now=DAY0
        self.runtime=rf.Rehearsal(self.store,lambda:self.now)
        raw=(ROOT/"content/trial/quotes.csv").read_bytes()
        self.bundle=rt.ApprovedTextBundle(rules.local_day(DAY0),"b"*40,rt.digest(raw),raw)

    def test_confirmed_pilot_retained_and_first_day_not_replanned(self):
        initial=self.store.read().state
        self.assertEqual(initial["revision"],4)
        self.assertEqual(initial["plan_slots"][0]["attempts"][-1]["message_id"],123)
        self.now=PILOT_AT+timedelta(minutes=30)
        stale=rt.ApprovedTextBundle(rules.local_day(self.now),self.bundle.commit,self.bundle.sha256,self.bundle.raw)
        with self.assertRaises(rt.RegularError): self.runtime.plan(stale,ROOT)
        self.assertEqual(self.store.read().state,initial)

    def test_text_bundle_and_reproducible_plan(self):
        c=self.bundle.catalog(ROOT)
        self.assertEqual(len(c["posts"]),100)
        self.assertTrue(all(p["type"]=="text" and p["media"] is None and p["author"] is None and p["cta_policy"]=="never" for p in c["posts"]))
        initial=self.store.read().state
        plan=self.runtime.plan(self.bundle,ROOT).state
        duplicate=rt.plan_day(initial,self.bundle,ROOT,at=self.now,run_id=uid())
        self.assertEqual(plan["journal"][-1]["assignments"],duplicate["journal"][-1]["assignments"])
        a=plan["journal"][-1]["assignments"]
        self.assertGreater(len(a),0)
        self.assertLessEqual(len(a),60)
        self.assertNotIn(rt.stable_id(live.TEXT),[x["post_id"] for x in a])
        self.assertTrue(all(x["variant_type"]=="plain" and not x["cta_planned"] and x["media_sha256"] is None for x in a))
        self.assertEqual(plan["journal"][:4],initial["journal"])
        with self.assertRaises(rt.RegularError): self.runtime.plan(self.bundle,ROOT)

    def test_two_ticks_one_send_each_and_no_duplicate(self):
        plan=self.runtime.plan(self.bundle,ROOT).state
        slots=plan["journal"][-1]["assignments"]
        self.now=rules.parse_at(slots[0]["planned_at"])
        self.assertEqual(self.runtime.tick(self.bundle,ROOT).status,"confirmed")
        self.assertEqual(self.runtime.tick(self.bundle,ROOT).status,"idle")
        self.now=rules.parse_at(slots[1]["planned_at"])
        self.assertEqual(self.runtime.tick(self.bundle,ROOT).status,"confirmed")
        self.assertEqual(len(set(self.runtime.transport.calls)),2)
        final=self.store.read().state
        self.assertEqual(final["revision"],9)
        self.assertEqual(rules.confirmed_counts(final,self.now)["total"],2)
        self.assertEqual(final["plan_slots"][0]["attempts"][-1]["message_id"],123)

    def test_unknown_stops_all_new_sends(self):
        plan=self.runtime.plan(self.bundle,ROOT).state
        slots=plan["journal"][-1]["assignments"]
        self.now=rules.parse_at(slots[0]["planned_at"])
        self.runtime.transport.timeout=True
        self.assertEqual(self.runtime.tick(self.bundle,ROOT).status,"unknown")
        self.now=rules.parse_at(slots[1]["planned_at"])
        self.assertEqual(self.runtime.tick(self.bundle,ROOT).status,"blocked")
        self.assertEqual(len(self.runtime.transport.calls),1)

    def test_pending_failure_prevents_send(self):
        plan=self.runtime.plan(self.bundle,ROOT).state
        self.now=rules.parse_at(plan["journal"][-1]["assignments"][0]["planned_at"])
        self.store.fail_stage="after_pending"
        with self.assertRaises(rules.ScheduleError):self.runtime.tick(self.bundle,ROOT)
        self.assertEqual(self.runtime.transport.calls,[])
        with self.assertRaises(rf.StateStoreError): self.store.read()

    def test_csv_tamper_and_wrong_approval(self):
        changed=rt.ApprovedTextBundle(self.bundle.day,self.bundle.commit,self.bundle.sha256,self.bundle.raw+b"x")
        with self.assertRaises(rt.RegularError):changed.catalog(ROOT)
        raw=self.bundle.raw.replace(b";\n",b";author\n",1)
        with self.assertRaises(rt.RegularError):rt.ApprovedTextBundle(self.bundle.day,self.bundle.commit,rt.digest(raw),raw).catalog(ROOT)

    def test_legacy_catalog_matches_production_csv_and_digest(self):
        catalog=self.bundle.catalog(ROOT)
        self.assertEqual(self.bundle.sha256,"3eec3f24cc6fe2337e74e034cacb726067b179ce63caf0adb26ecd9b63e9ebd4")
        # Computed off the unmodified production SHA (not a new expectation).
        self.assertEqual(hashlib.sha256(json.dumps(catalog,ensure_ascii=False,sort_keys=True,
            separators=(",",":")).encode()).hexdigest(),"eeb76a35c1f56da90aae8707308261a485b4fd78085270482733ca00cfdbde83")

    def test_mixed_catalog_renders_author_once_without_changing_text_identity(self):
        old=self.bundle.catalog(ROOT)
        raw=rows_bytes(mixed_rows(self.bundle.raw))
        bundle=rt.ApprovedTextBundle("2026-12-24",self.bundle.commit,rt.digest(raw),raw)
        posts=bundle.catalog(ROOT)["posts"]
        self.assertEqual(sum(p["author"] is not None for p in posts),50)
        self.assertEqual([p["id"] for p in posts],[p["id"] for p in old["posts"]])
        for before,post in zip(old["posts"],posts):
            self.assertEqual(post["text"],before["text"])
            rendered=tg.prepare_publication({"schema_version":1,"posts":[post]},ROOT,post_id=post["id"],cta_planned=False)
            if post["author"]:
                self.assertEqual(rendered.text,post["text"]+"\n– Тестовый Автор")
                self.assertEqual(post["attribution_status"],"unverified")
            else:
                self.assertEqual(rendered.text,post["text"])
                self.assertEqual(content.content_digest(before),content.content_digest(post))

    def test_wrong_mix_and_invalid_author_fields_fail_closed(self):
        rows=mixed_rows(self.bundle.raw)
        def reject(values):
            raw=rows_bytes(values)
            with self.assertRaises((rt.RegularError,content.ValidationError,tg.ClientError)):
                rt.ApprovedTextBundle("2026-12-24",self.bundle.commit,rt.digest(raw),raw).catalog(ROOT)
        for i in (0,1):
            values=rows.copy()
            values[i]=(values[i][0],"" if i==0 else "-Тестовый Автор")
            reject(values)
        for author in ("Тестовый Автор","--Тестовый Автор","-","- Тестовый Автор",
                       "-Тестовый Автор ","-Тестовый—Автор","-Тестовый\nАвтор","-Тестовый\tАвтор",
                       "-Тестовый\u202eАвтор","-Тестовый https://example.test","-Тестовый;Автор"):
            values=rows.copy(); values[0]=(values[0][0],author)
            with self.subTest(author=author): reject(values)
        values=rows.copy(); values[1]=(values[0][0],"")
        reject(values)

    def test_changed_attribution_cannot_reassign_existing_text_ids(self):
        first=self.runtime.plan(self.bundle,ROOT).state
        self.now=DAY0+timedelta(days=1)
        raw=rows_bytes(mixed_rows(self.bundle.raw))
        second=rt.ApprovedTextBundle(rules.local_day(self.now),"c"*40,rt.digest(raw),raw)
        later=self.runtime.plan(second,ROOT).state
        self.assertFalse({a["post_id"] for a in first["journal"][-1]["assignments"]}
                         &{a["post_id"] for a in later["journal"][-1]["assignments"]})
        self.assertEqual(later["journal"][:len(first["journal"])],first["journal"])

    def test_rotation_and_cross_day_identity(self):
        plan=self.runtime.plan(self.bundle,ROOT).state
        first={a["post_id"] for a in plan["journal"][-1]["assignments"]}
        self.now=DAY0+timedelta(days=1)
        # Reuse same texts with a new date/commit: stable IDs prevent reassigning earlier plan.
        second=rt.ApprovedTextBundle(rules.local_day(self.now),"c"*40,self.bundle.sha256,self.bundle.raw)
        later=self.runtime.plan(second,ROOT).state
        next_ids={a["post_id"] for a in later["journal"][-1]["assignments"]}
        self.assertFalse(first & next_ids)
        self.assertLessEqual(len(first|next_ids),99)
        with self.assertRaises(rt.RegularError):self.runtime.tick(self.bundle,ROOT)

    def test_same_commit_changed_bundle_blocked(self):
        self.runtime.plan(self.bundle,ROOT)
        raw=self.bundle.raw.replace("Не обязательно".encode(),"Совсем не обязательно".encode(),1)
        tampered=rt.ApprovedTextBundle(self.bundle.day,self.bundle.commit,rt.digest(raw),raw)
        with self.assertRaises(rt.RegularError):self.runtime.tick(tampered,ROOT)
        self.assertEqual(self.runtime.transport.calls,[])

    def test_capacity_hold_before_reservation(self):
        plan=self.runtime.plan(self.bundle,ROOT).state
        self.now=rules.parse_at(plan["journal"][-1]["assignments"][0]["planned_at"])
        with patch.object(rf,"MAX_REVISION",6):
            with self.assertRaises(rules.ScheduleError):self.runtime.tick(self.bundle,ROOT)
        self.assertEqual(self.runtime.transport.calls,[])
        self.assertEqual(self.store.read().state["revision"],5)

    def test_capacity_hold_before_daily_plan(self):
        with patch.object(rf,"MAX_REVISION",10):
            with self.assertRaises(rf.StateStoreError):self.runtime.plan(self.bundle,ROOT)
        self.assertEqual(self.store.read().state["revision"],4)
        self.assertEqual(self.runtime.transport.calls,[])
