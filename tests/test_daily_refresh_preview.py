"""TASK-009 daily selection -> private refresh handoff; no real provider or sending."""
from collections import Counter
import copy
from uuid import uuid4
from datetime import timedelta
import socket
import unittest
from unittest.mock import patch

import test_media_library as fixtures
from telegram_bot import daily_refresh_preview as daily, generation_gateway as gateway
from telegram_bot import media_library as media, runtime_preview as runtime, schedule_rules as rules


class DailyPreviewTests(fixtures.Fixture):
    def setUp(self):
        super().setUp()
        self.journal = self.root / "refresh"
        self.journal.mkdir(mode=0o700)
        self.network = patch.object(socket, "socket", side_effect=AssertionError("network prohibited"))
        self.network.start()
        self.addCleanup(self.network.stop)
        self.original = (fixtures.ROOT / "content/posts.json").read_bytes()

    def tearDown(self):
        self.assertEqual((fixtures.ROOT / "content/posts.json").read_bytes(), self.original)

    def brief(self, at=fixtures.AT, seed=111):
        return daily.daily_brief(fixtures.ROOT, self.assets, self.drafts, self.journal,
                                 at=at, seed=seed)

    def test_exact_bounded_distinct_draft_choices_and_no_writes(self):
        brief = self.brief()
        targets = brief["media_targets"]
        self.assertEqual(Counter(t["kind"] for t in targets), {"card":15,"video":5})
        self.assertEqual(len({t["post_id"] for t in targets}), 20)
        self.assertEqual(brief["text_limit"],15)
        self.assertEqual(brief["provider_id"], daily.FIXTURE_PROVIDER)
        self.assertFalse(brief["schedule_active"])
        self.assertTrue(all(t["disposition"] == "generate" for t in targets))
        self.assertTrue(set(t["post_id"] for t in targets) <= {p["id"] for p in self.catalog["posts"]})
        self.assertEqual(brief, self.brief(at=fixtures.AT+timedelta(seconds=30)))
        self.assertNotEqual(targets, self.brief(seed=112)["media_targets"])
        future = self.brief(at=fixtures.AT+timedelta(minutes=30))
        self.assertNotEqual(brief["day_msk"], future["day_msk"])
        self.assertNotEqual(targets, future["media_targets"])
        self.assertEqual(list(self.journal.iterdir()), [])
        self.assertEqual(list(self.drafts.iterdir()), [])

    def test_remaining_media_generation_budget_respected(self):
        # Actual rendered inventory consumes one card and one video. The
        # preview may reserve these for review, or return fewer fresh targets.
        self.prepare([self.job(0,"card"), self.job(1,"video")])
        brief = self.brief()
        generated = Counter(t["kind"] for t in brief["media_targets"] if t["disposition"]=="generate")
        total = Counter(t["kind"] for t in brief["media_targets"])
        self.assertLessEqual(generated["card"],14)
        self.assertLessEqual(generated["video"],4)
        self.assertLessEqual(total["card"],15)
        self.assertLessEqual(total["video"],5)
        self.assertEqual(len(list((self.drafts/"manifests").iterdir())),2)
        self.assertEqual(list(self.journal.iterdir()),[])

    def job_for(self, target):
        idx = next(i for i,p in enumerate(self.catalog["posts"]) if p["id"] == target["post_id"])
        job = self.job(idx,target["kind"])
        job["variant_id"] = target["variant_id"]
        return job

    def test_daily_preview_partial_result_is_private_draft_and_replay_safe(self):
        brief = self.brief()
        targets = [next(t for t in brief["media_targets"] if t["kind"]==k) for k in ("card","video")]
        jobs = [self.job_for(t) for t in targets]
        proposed = {"kind":"new","text":"Синтетический тест: маленькая пауза тоже имеет значение.",
                    "author":None,"source":None,"attribution_status":"unverified",
                    "provenance":{"origin":daily.FIXTURE_PROVIDER,"evidence_ref":"fixture-only"},
                    "target_post_id":None,"target_digest":None,"reason":"Проверка offline цепочки"}
        response = gateway.bind_response(brief, provenance_ref="fixture-batch",
                                         candidates=[proposed],media_jobs=jobs)
        result = gateway.prepare_response(self.catalog, fixtures.ROOT, self.assets, self.drafts,
                                          self.journal, brief, response, at=fixtures.AT,confirm=True)
        self.assertEqual(result["status"],"prepared")
        self.assertEqual(result["prepared"]["candidates"][0]["status"],"draft")
        self.assertEqual(len(result["prepared"]["new_media"]),2)
        for t in targets:
            manifest = media.read_local_json(self.drafts/"manifests"/(t["variant_id"]+".json"))
            self.assertEqual(manifest["status"],"draft")
        after = {p.name:p.read_bytes() for p in (self.drafts/"manifests").iterdir()}
        with patch.object(media,"prepare_batch",side_effect=AssertionError("no rerender")):
            replay = gateway.prepare_response(self.catalog, fixtures.ROOT, self.assets, self.drafts,
                                              self.journal, brief, response, at=fixtures.AT,confirm=True)
        self.assertEqual(replay,result)
        self.assertEqual(after,{p.name:p.read_bytes() for p in (self.drafts/"manifests").iterdir()})
        with self.assertRaises(media.MediaError):
            self.brief(seed=999)
        # A new Moscow date legitimately creates a new *brief*, not an
        # automatically approved or published catalog.
        self.assertNotEqual(self.brief(at=fixtures.AT+timedelta(minutes=30))["day_msk"], brief["day_msk"])

        # Whole daily handoff -> *synthetic* editorial review -> rendered media
        # -> isolated pinned runtime -> mock card/video/text confirmations.
        # The real catalog and private owner drafts are NOT edited or approved.
        manifests = [media.read_local_json(self.drafts/"manifests"/(t["variant_id"]+".json"))
                     for t in targets]
        variants = self.export([self.evidence(m) for m in manifests])
        source = self.root / "synthetic-approved-snapshot"
        source.mkdir()
        (source/"images").mkdir()
        for m in manifests:
            (source/m["media"]).write_bytes((self.drafts/m["media"]).read_bytes())
        ids = [t["post_id"] for t in targets]
        plain = next(p for p in self.catalog["posts"] if p["id"] not in ids)
        sample = {"schema_version":1,"posts":[copy.deepcopy(next(p for p in self.catalog["posts"]
                  if p["id"]==pid)) for pid in ids]+[copy.deepcopy(plain)]}
        at = fixtures.AT+timedelta(minutes=15)  # start of next MSK date
        profile = rules.profile_defaults()
        profile.update(allowed_hours=[0],min_per_hour=3,max_per_hour=3,daily_limit=3,
                       max_branded_cards_per_day=1,max_branded_videos_per_day=1,cta_percent=0)
        fixture = self.root/"runtime-fixture"
        fixture.mkdir(mode=0o700)
        engine = runtime.RuntimePreview.initialize(fixture,repo_root=source,catalog=sample,
                    variants=variants,content_commit="a"*40,profile=profile,cycle_id=str(uuid4()),
                    at=at,confirm=True)
        run_id = str(uuid4())
        plan = engine.plan_day(at=at,seed=10,run_id=run_id,confirm=True)
        self.assertEqual(plan["planned_counts"],{"card":1,"video":1,"plain":1})
        for slot in plan["slots"]:
            due = rules.parse_at(slot["planned_at"])
            tick = engine.tick(at=due,run_id=run_id,confirm=True)
            self.assertEqual(tick["status"],"simulated_confirmed")
            self.assertEqual(tick["real_transport_calls"],0)
            self.assertEqual(tick["simulated_transport_calls"],1)
        self.assertEqual(engine.status(at=due)["counts"]["total"],3)

    def test_private_handoff_explicit_and_no_overwrite(self):
        output = self.root / "private-handoff"
        output.mkdir(mode=0o700)
        common = fixtures.ROOT,self.assets,self.drafts,self.journal,output
        with self.assertRaises(media.MediaError):
            daily.retain_daily_brief(*common,at=fixtures.AT,seed=1)
        self.assertEqual(list(output.iterdir()),[])
        result = daily.retain_daily_brief(*common,at=fixtures.AT,seed=1,confirm=True)
        path = output / result["filename"]
        original = path.read_bytes()
        self.assertEqual(media.read_local_json(path),self.brief(seed=1))
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(result["provider_calls"],0)
        self.assertNotIn("approved_texts",result)
        with self.assertRaises(media.MediaError):
            daily.retain_daily_brief(*common,at=fixtures.AT,seed=2,confirm=True)
        self.assertEqual(path.read_bytes(),original)
        with self.assertRaises(media.MediaError):
            daily.retain_daily_brief(fixtures.ROOT,self.assets,self.drafts,self.journal,self.journal,
                                     at=fixtures.AT,seed=1,confirm=True)

    def test_invalid_seed_and_unsafe_roots_stop(self):
        for seed in (-1,True,2**64,"1"):
            with self.assertRaises(media.MediaError):
                self.brief(seed=seed)
        with self.assertRaises(media.MediaError):
            daily.daily_brief(fixtures.ROOT,self.assets,self.drafts,self.drafts,at=fixtures.AT,seed=1)
        self.assertEqual(list(self.journal.iterdir()),[])
        self.assertEqual(list(self.drafts.iterdir()),[])


if __name__ == "__main__":
    unittest.main()
