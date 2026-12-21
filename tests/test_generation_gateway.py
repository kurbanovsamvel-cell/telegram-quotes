"""TASK-007 generation handoff tests; supplied fixtures, not a live generator."""
from __future__ import annotations

import copy
from datetime import timedelta
import json
import socket
import subprocess
import sys
import unittest
from unittest.mock import patch
from uuid import uuid4

from test_media_library import AT, ROOT, Fixture
from telegram_bot import content, generation_gateway as gateway, media_library as media, refresh
from telegram_bot.media_render import MediaError

PROVIDER = "offline-fixture-v1"


class GatewayTests(Fixture):
    def setUp(self):
        super().setUp()
        self.journal = self.root / "refresh"
        self.journal.mkdir(mode=0o700)
        self.original = copy.deepcopy(self.catalog)
        self.original_bytes = (ROOT / "content/posts.json").read_bytes()

    def tearDown(self):
        self.assertEqual(self.original, self.catalog)
        self.assertEqual(self.original_bytes, (ROOT / "content/posts.json").read_bytes())

    def selection(self, targets=None, limit=2):
        return {"provider_id": PROVIDER, "text_limit": limit,
                "media_targets": [] if targets is None else targets}

    def target(self, idx=0, kind="card"):
        return {"post_id": self.catalog["posts"][idx]["id"], "kind": kind}

    def brief(self, selection=None, at=AT):
        return gateway.build_brief(self.catalog, ROOT, self.assets, self.drafts, self.journal,
                                   self.selection() if selection is None else selection, at=at)

    def candidate(self, text="Пауза может быть проявлением заботы о себе."):
        return {"kind": "new", "text": text, "author": None, "source": None,
                "attribution_status": "unverified",
                "provenance": {"origin": PROVIDER, "evidence_ref": "fixture-local-source"},
                "target_post_id": None, "target_digest": None,
                "reason": "Синтетическое предложение для проверки локального интерфейса"}

    def result(self, brief, candidates=None, jobs=None):
        return gateway.bind_response(brief, provenance_ref="fixture-batch-001",
                                     candidates=[self.candidate()] if candidates is None else candidates,
                                     media_jobs=[] if jobs is None else jobs)

    def job_for(self, target):
        idx = next(i for i, post in enumerate(self.catalog["posts"]) if post["id"] == target["post_id"])
        job = self.job(idx, target["kind"])
        job["variant_id"] = target["variant_id"]
        return job

    def preview(self, brief, response, at=AT, catalog=None):
        return gateway.preview_response(self.catalog if catalog is None else catalog, ROOT,
                                        self.assets, self.drafts, self.journal, brief, response, at=at)

    def accept(self, brief, response, at=AT, confirm=True):
        return gateway.prepare_response(self.catalog, ROOT, self.assets, self.drafts, self.journal,
                                        brief, response, at=at, confirm=confirm)

    def reseal(self, obj, key):
        obj[key] = media.manifest_sha256({k: v for k, v in obj.items() if k != key})
        return obj

    def test_readonly_exact_catalog_snapshot_stable_day_no_network(self):
        selected = self.selection([self.target(), self.target(1, "video")])
        with patch.object(socket, "socket", side_effect=AssertionError("network prohibited")), \
                patch.object(media, "prepare_batch", side_effect=AssertionError("render prohibited")):
            brief = self.brief(selected)
            self.assertEqual(brief, self.brief(selected, AT+timedelta(seconds=30)))
        self.assertEqual(brief["day_msk"], "2026-12-21")
        self.assertEqual(brief["suggested_time_msk"], "04:00")
        self.assertEqual(brief["timezone"], "Europe/Moscow")
        self.assertIs(brief["schedule_active"], False)
        ids = {p["id"] for p in self.catalog["posts"] if p["type"] == "text" and p["status"] == "approved"}
        self.assertEqual({p["post_id"] for p in brief["approved_texts"]}, ids)
        for ref in brief["approved_texts"]:
            post = next(p for p in self.catalog["posts"] if p["id"] == ref["post_id"])
            self.assertEqual(ref["post_sha256"], content.content_digest(post))
            self.assertEqual(ref["text"], post["text"])
            self.assertEqual(ref["author"], post["author"])
        self.assertEqual([x["disposition"] for x in brief["media_targets"]], ["generate", "generate"])
        self.assertNotIn(str(self.assets), json.dumps(brief))
        self.assertFalse(list(self.journal.iterdir()))
        self.assertFalse(list(self.drafts.iterdir()))

    def test_selection_rejects_bad_provider_limits_duplicate_and_unapproved(self):
        cases = [
            dict(self.selection(), provider_id="https://endpoint.invalid"),
            self.selection(limit=True),
            self.selection(limit=16),
            self.selection([self.target(0), self.target(0)]),
            self.selection([self.target(i) for i in range(16)]),
            self.selection([self.target(i, "video") for i in range(6)]),
            self.selection([{"post_id": str(uuid4()), "kind": "card"}]),
            self.selection([self.target(0, "animation")]),
            dict(self.selection(), api_key="fixture-not-a-real-key"),
        ]
        for selection in cases:
            with self.subTest(selection=selection):
                with self.assertRaises(MediaError):
                    self.brief(selection)
        self.assertFalse(list(self.journal.iterdir()))

    def test_local_reserve_and_partial_supplied_results(self):
        manifest = self.prepare([self.job(0)])[0]
        brief = self.brief(self.selection([self.target(0), self.target(1, "video")]))
        reserve, fresh = brief["media_targets"]
        self.assertEqual(reserve["disposition"], "reserve")
        self.assertEqual(reserve["variant_id"], manifest["variant_id"])
        self.assertEqual(reserve["reserve_media_sha256"], manifest["media_sha256"])
        self.assertEqual(fresh["disposition"], "generate")
        # No result for the video; existing reserve is recorded without rerender.
        response = self.result(brief)
        with patch.object(media, "prepare_batch", side_effect=AssertionError("no rerender")):
            preview = self.preview(brief, response)
            self.assertEqual(preview["prepared"]["new_media"], [])
            self.assertEqual(preview["prepared"]["reused_media"][0]["variant_id"], manifest["variant_id"])
            self.assertEqual(preview["prepared"]["remaining_after"], {"card": 14, "video": 5})
            self.assertFalse(list(self.journal.iterdir()))
            accepted = self.accept(brief, response)
        self.assertEqual(accepted["status"], "prepared")
        self.assertEqual(len(list((self.drafts / "images").iterdir())), 1)
        self.assertEqual(accepted["prepared"]["candidates"][0]["status"], "draft")

    def test_preview_rendered_result_with_no_writes_or_network(self):
        brief = self.brief(self.selection([self.target(0)]))
        response = self.result(brief, jobs=[self.job_for(brief["media_targets"][0])])
        with patch.object(socket, "socket", side_effect=AssertionError("network prohibited")), \
                patch.object(media, "prepare_batch", side_effect=AssertionError("no render")):
            result = self.preview(brief, response)
        self.assertEqual(result["status"], "preview")
        self.assertEqual(result["brief_sha256"], brief["brief_sha256"])
        self.assertEqual(result["response_sha256"], response["response_sha256"])
        self.assertEqual(result["prepared"]["new_media"][0]["variant_id"], response["media_jobs"][0]["variant_id"])
        self.assertFalse(list(self.journal.iterdir()))
        self.assertFalse(list(self.drafts.iterdir()))

    def test_explicit_prepare_replay_changed_payload_and_stale_day(self):
        brief = self.brief(self.selection([self.target(0)]))
        response = self.result(brief, jobs=[self.job_for(brief["media_targets"][0])])
        with self.assertRaisesRegex(MediaError, "confirmation required"):
            self.accept(brief, response, confirm=False)
        self.assertFalse(list(self.journal.iterdir()))
        result = self.accept(brief, response)
        self.assertEqual(result["status"], "prepared")
        self.assertEqual(result["prepared"]["candidates"][0]["status"], "draft")
        ref = result["prepared"]["new_media"][0]
        manifest = json.loads((self.drafts/"manifests"/(ref["variant_id"]+".json")).read_text())
        self.assertEqual(manifest["status"], "draft")
        with patch.object(media, "prepare_batch", side_effect=AssertionError("no render on replay")):
            self.assertEqual(self.accept(brief, response, AT+timedelta(seconds=1)), result)
        with self.assertRaisesRegex(MediaError, "day already prepared"):
            self.brief(at=AT+timedelta(seconds=1))
        changed = self.result(brief, [self.candidate("Отдельное тестовое предложение.")], response["media_jobs"])
        with self.assertRaisesRegex(MediaError, "different request"):
            self.accept(brief, changed, AT+timedelta(seconds=2))
        with self.assertRaisesRegex(MediaError, "current Moscow day"):
            self.preview(brief, response, AT+timedelta(minutes=15))
        self.assertEqual(len(list(self.journal.iterdir())), 2)

    def test_digest_and_binding_tamper(self):
        brief = self.brief()
        response = self.result(brief)
        malformed = copy.deepcopy(response)
        malformed["candidates"][0]["text"] = "Другой текст без пересчёта."
        with self.assertRaisesRegex(MediaError, "result digest mismatch"):
            self.preview(brief, malformed)
        for key, value in (("provider_id", "other-fixture"), ("day_msk", "2026-12-22"),
                           ("catalog_sha256", "a"*64), ("brief_sha256", "b"*64)):
            altered = self.reseal(dict(response, **{key: value}), "response_sha256")
            with self.assertRaisesRegex(MediaError, "not bound"):
                self.preview(brief, altered)
        changed = dict(brief, text_limit=1)
        with self.assertRaisesRegex(MediaError, "brief digest mismatch"):
            self.preview(changed, response)
        active = self.reseal(dict(brief, schedule_active=True), "brief_sha256")
        with self.assertRaisesRegex(MediaError, "altered offline brief"):
            self.preview(active, response)
        with self.assertRaises(MediaError):
            self.preview(brief, dict(response, unexpected="not allowed"))
        self.assertFalse(list(self.journal.iterdir()))

    def test_catalog_changed_even_if_selected_ids_same(self):
        brief = self.brief()
        response = self.result(brief)
        changed = copy.deepcopy(self.catalog)
        changed["posts"][0]["text"] += " Тестовое изменение."
        with self.assertRaisesRegex(MediaError, "catalog snapshot changed"):
            self.preview(brief, response, catalog=changed)

    def test_response_limits_provider_and_targets(self):
        brief = self.brief(self.selection([self.target(0)], limit=1))
        target = brief["media_targets"][0]
        expected = self.job_for(target)
        unknown = self.job(1)
        wrong = self.job(1)
        wrong["variant_id"] = expected["variant_id"]
        wrong_kind = self.job(0, "video")
        wrong_kind["variant_id"] = expected["variant_id"]
        cases = [
            self.result(brief, [self.candidate(), self.candidate("Ещё одна фраза.")]),
            self.result(brief, [dict(self.candidate(), provenance={"origin": "other", "evidence_ref": "fixture"})]),
            self.result(brief, [dict(self.candidate(), attribution_status="verified")]),
            self.result(brief, jobs=[unknown]),
            self.result(brief, jobs=[wrong]),
            self.result(brief, jobs=[wrong_kind]),
            self.result(brief, jobs=[expected, expected]),
        ]
        for response in cases:
            with self.assertRaises(MediaError):
                self.preview(brief, response)
        self.assertFalse(list(self.journal.iterdir()))

    def test_amendment_digest_binding_and_catalog_duplicate(self):
        brief = self.brief()
        post = self.catalog["posts"][0]
        amend = dict(self.candidate(), kind="amend", target_post_id=post["id"],
                     target_digest=content.content_digest(post))
        response = self.result(brief, [amend])
        result = self.preview(brief, response)
        self.assertEqual(result["prepared"]["candidates"][0]["target_post_id"], post["id"])
        with self.assertRaisesRegex(MediaError, "target changed"):
            self.preview(brief, self.result(brief, [dict(amend, target_digest="c"*64)]))
        with self.assertRaisesRegex(MediaError, "duplicate normalized"):
            self.preview(brief, self.result(brief, [self.candidate(post["text"])]))

    def test_existing_media_quota_and_tampered_reserve(self):
        manifest = self.prepare([self.job(0)])[0]
        with self.assertRaisesRegex(MediaError, "remaining local media budget"):
            self.brief(self.selection([self.target(i) for i in range(1, 16)]))
        brief = self.brief(self.selection([self.target(0)]))
        # Reserve cannot be sent back as a generated job.
        with self.assertRaisesRegex(MediaError, "exceeds brief media budget"):
            self.preview(brief, self.result(brief, jobs=[self.job_for(brief["media_targets"][0])]))
        path = self.drafts / manifest["media"]
        raw = bytearray(path.read_bytes())
        raw[-1] ^= 1
        path.write_bytes(raw)
        with self.assertRaisesRegex(MediaError, "reserved media changed"):
            self.preview(brief, self.result(brief))
        with self.assertRaisesRegex(MediaError, "reserved media changed"):
            self.brief(self.selection([self.target(0)]))
        self.assertFalse(list(self.journal.iterdir()))

    def test_unfinished_daily_preparation_blocks_brief_and_accept(self):
        brief = self.brief(self.selection([self.target(0)]))
        response = self.result(brief, jobs=[self.job_for(brief["media_targets"][0])])
        with patch.object(media, "prepare_batch", side_effect=MediaError("synthetic renderer failure")):
            with self.assertRaisesRegex(MediaError, "synthetic renderer failure"):
                self.accept(brief, response)
        self.assertEqual({p.name for p in self.journal.iterdir()}, {"2026-12-21.pending.json"})
        with self.assertRaisesRegex(MediaError, "unfinished daily"):
            self.brief()
        with self.assertRaisesRegex(MediaError, "unfinished daily"):
            self.accept(brief, response)

    def test_root_security_and_asset_rights(self):
        brief = self.brief(self.selection([self.target(0)]))
        job = self.job_for(brief["media_targets"][0])
        job["background"]["path"] = "../background.png"
        with self.assertRaises(MediaError):
            self.accept(brief, self.result(brief, jobs=[job]))
        symlink = self.root / "linked"
        symlink.symlink_to(self.journal, target_is_directory=True)
        for root in (symlink, ROOT, self.drafts, self.root):
            with self.assertRaises(MediaError):
                gateway.build_brief(self.catalog, ROOT, self.assets, self.drafts, root, self.selection(), at=AT)
        self.assertFalse(list(self.journal.iterdir()))

    def test_cli_local_handoff_and_double_confirmation(self):
        selection_file = self.root / "selection.json"
        brief_file = self.root / "brief.json"
        response_file = self.root / "response.json"
        selection_file.write_text(json.dumps(self.selection(), ensure_ascii=False))
        base = [sys.executable, "-B", str(ROOT/"scripts/prepare_generation.py")]
        common = ["--repo-root", str(ROOT), "--asset-root", str(self.assets),
                  "--draft-root", str(self.drafts), "--refresh-root", str(self.journal)]
        result = subprocess.run(base+["brief"]+common+["--selection", str(selection_file)],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        brief = json.loads(result.stdout)
        self.assertIs(brief["schedule_active"], False)
        brief_file.write_text(result.stdout)
        response_file.write_text(json.dumps(self.result(brief), ensure_ascii=False))
        accept = base+["accept"]+common+["--brief", str(brief_file), "--response", str(response_file)]
        result = subprocess.run(accept, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["status"], "preview")
        self.assertNotIn(self.candidate()["text"], result.stdout)
        self.assertNotIn("fixture-batch-001", result.stdout)
        self.assertFalse(list(self.journal.iterdir()))
        result = subprocess.run(accept+["--prepare"], capture_output=True, text=True, timeout=30)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(list(self.journal.iterdir()))
        result = subprocess.run(accept+["--prepare", "--confirm-private-draft"],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["status"], "prepared")


if __name__ == "__main__":
    unittest.main()
