"""TASK-006 replenishment tests: synthetic local inputs only, no publication."""
from __future__ import annotations

import copy
from datetime import timedelta
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch
from uuid import uuid4

from test_media_library import AT, ROOT, Fixture
from telegram_bot import content, media_library, refresh
from telegram_bot.media_render import MediaError


class RefreshTests(Fixture):
    def setUp(self):
        super().setUp()
        self.journal = self.root / "refresh"
        self.journal.mkdir(mode=0o700)
        self.original = copy.deepcopy(self.catalog)
        self.original_bytes = (ROOT / "content/posts.json").read_bytes()

    def tearDown(self):
        self.assertEqual(self.original, self.catalog)
        self.assertEqual(self.original_bytes, (ROOT / "content/posts.json").read_bytes())

    def candidate(self, text="Можно начать с небольшого и посильного шага."):
        return {
            "kind": "new", "text": text, "author": None, "source": None,
            "attribution_status": "unverified",
            "provenance": {"origin": "локальный синтетический тест", "evidence_ref": "fixture: original input"},
            "target_post_id": None, "target_digest": None,
            "reason": "Тестовый черновик, не для публикации",
        }

    def request(self, candidates=None, jobs=None):
        return {"candidates": [self.candidate()] if candidates is None else candidates,
                "media_jobs": [] if jobs is None else jobs}

    def preview(self, request=None, *, at=AT, journal=None, draft_root=None):
        return refresh.preview(self.catalog, ROOT, self.assets, draft_root or self.drafts,
                               journal or self.journal, request or self.request(), at=at)

    def daily_prepare(self, request=None, *, at=AT, confirm=True):
        return refresh.prepare(self.catalog, ROOT, self.assets, self.drafts, self.journal,
                               request or self.request(), at=at, confirm=confirm)

    def test_preview_stable_draft_without_files_or_renderer(self):
        request = self.request()
        before = copy.deepcopy(request)
        with patch.object(media_library, "prepare_batch", side_effect=AssertionError("unexpected render")):
            result = self.preview(request)
            again = self.preview(request, at=AT+timedelta(seconds=1))
        self.assertEqual(result["status"], "preview")
        self.assertEqual(result["day_msk"], "2026-12-21")
        self.assertEqual(result["candidates"], again["candidates"])
        self.assertEqual(result["candidates"][0]["status"], "draft")
        self.assertEqual(result["candidates"][0]["text"], before["candidates"][0]["text"])
        self.assertIsNone(result["candidates"][0]["source"])
        self.assertEqual(request, before)
        self.assertFalse(list(self.journal.iterdir()))
        self.assertFalse(list(self.drafts.iterdir()))

    def test_confirmation_prepare_and_idempotent_same_day(self):
        with self.assertRaises(MediaError):
            self.daily_prepare(confirm=False)
        self.assertFalse(list(self.journal.iterdir()))
        first = self.daily_prepare()
        self.assertEqual(first["status"], "prepared")
        names = {p.name for p in self.journal.iterdir()}
        self.assertEqual(names, {"2026-12-21.pending.json", "2026-12-21.json"})
        persisted = {p.name: p.read_bytes() for p in self.journal.iterdir()}
        with patch.object(media_library, "prepare_batch", side_effect=AssertionError("unexpected render")):
            self.assertEqual(self.daily_prepare(at=AT+timedelta(seconds=1)), first)
            self.assertEqual(self.preview(at=AT+timedelta(seconds=1)), first)
        self.assertEqual(persisted, {p.name: p.read_bytes() for p in self.journal.iterdir()})
        with self.assertRaisesRegex(MediaError, "different request"):
            self.daily_prepare(self.request([self.candidate("Необычный отдельный черновик.")]), at=AT+timedelta(seconds=2))
        self.assertEqual(persisted, {p.name: p.read_bytes() for p in self.journal.iterdir()})

    def test_moscow_midnight_and_prior_draft_duplicate(self):
        self.daily_prepare()
        next_day = AT + timedelta(minutes=15)
        with self.assertRaisesRegex(MediaError, "duplicate normalized"):
            self.daily_prepare(self.request([self.candidate("  МОЖНО НАЧАТЬ С НЕБОЛЬШОГО И ПОСИЛЬНОГО ШАГА. ")]),
                               at=next_day)
        next_result = self.daily_prepare(self.request([self.candidate("Сейчас можно остановиться и передохнуть.")]),
                                         at=next_day)
        self.assertEqual(next_result["day_msk"], "2026-12-22")
        self.assertEqual(len(list(self.journal.iterdir())), 4)
        with self.assertRaisesRegex(MediaError, "clock moved backwards"):
            self.preview(at=AT)

    def test_catalog_batch_duplicates_and_id_stability(self):
        duplicate = self.catalog["posts"][0]["text"]
        with self.assertRaisesRegex(MediaError, "duplicate normalized"):
            self.preview(self.request([self.candidate(duplicate)]))
        a = self.candidate()
        b = self.candidate("  " + a["text"].upper() + "\t")
        with self.assertRaisesRegex(MediaError, "duplicate normalized"):
            self.preview(self.request([a, b]))
        result_a = self.preview(self.request([a]))
        b["provenance"]["evidence_ref"] = "fixture: distinct note"
        result_b = self.preview(self.request([b]))
        self.assertEqual(result_a["candidates"][0]["candidate_id"], result_b["candidates"][0]["candidate_id"])

    def test_amendment_pins_target_digest_not_edited(self):
        post = self.catalog["posts"][0]
        amended = dict(self.candidate(), kind="amend", target_post_id=post["id"],
                       target_digest=content.content_digest(post))
        record = self.daily_prepare(self.request([amended]))
        proposed = record["candidates"][0]
        self.assertEqual(proposed["target_post_id"], post["id"])
        self.assertNotEqual(proposed["candidate_id"], post["id"])
        self.assertEqual(proposed["status"], "draft")
        self.assertEqual(record["candidates"][0]["target_digest"], content.content_digest(post))

    def test_stale_missing_target_and_multiple_amendments_rejected(self):
        post = self.catalog["posts"][0]
        first = dict(self.candidate(), kind="amend", target_post_id=post["id"], target_digest="a"*64)
        with self.assertRaisesRegex(MediaError, "target changed"):
            self.preview(self.request([first]))
        first["target_post_id"] = str(uuid4())
        with self.assertRaises(MediaError):
            self.preview(self.request([first]))
        first.update(target_post_id=post["id"], target_digest=content.content_digest(post))
        second = dict(first, text="Другой самостоятельный вариант редакции.")
        with self.assertRaisesRegex(MediaError, "duplicate amendment target"):
            self.preview(self.request([first, second]))

    def test_bad_text_provenance_fields_and_request_caps(self):
        invalid = [
            dict(self.candidate(), attribution_status="verified"),
            dict(self.candidate(), author="Непроверенный автор"),
            dict(self.candidate(), text="Only English"),
            dict(self.candidate(), text=""),
            dict(self.candidate(), text="Ю" * 1025),
            dict(self.candidate(), text="Тест\u202e"),
            dict(self.candidate(), status="approved"),
            dict(self.candidate(), provenance={"origin": "тест"}),
            dict(self.candidate(), target_post_id=str(uuid4())),
        ]
        for item in invalid:
            with self.subTest(item=list(item)):
                with self.assertRaises(MediaError):
                    self.preview(self.request([item]))
        with self.assertRaisesRegex(MediaError, "text draft budget"):
            self.preview(self.request([self.candidate() for _ in range(16)]))
        self.assertFalse(list(self.journal.iterdir()))

    def test_actual_draft_prepare_reuse_and_replay(self):
        job = self.job(0)
        request = self.request(jobs=[job])
        planned = self.preview(request)
        self.assertEqual(planned["new_media"][0]["variant_id"], job["variant_id"])
        self.assertEqual(planned["remaining_after"], {"card": 14, "video": 5})
        self.assertFalse(list(self.drafts.iterdir()))
        first = self.daily_prepare(request)
        ref = first["new_media"][0]
        self.assertEqual(ref["variant_id"], job["variant_id"])
        manifest = json.loads((self.drafts / "manifests" / (job["variant_id"]+".json")).read_text())
        self.assertEqual(manifest["status"], "draft")
        self.assertEqual(ref["media_sha256"], manifest["media_sha256"])
        second_job = self.job(0)
        tomorrow = AT + timedelta(minutes=15)
        request = self.request([self.candidate("Время для небольшого отдыха тоже важно.")], [second_job])
        with patch.object(media_library, "prepare_batch", side_effect=AssertionError("reserve must not rerender")):
            preview = self.preview(request, at=tomorrow)
            self.assertEqual(preview["new_media"], [])
            self.assertEqual(preview["reused_media"][0]["variant_id"], job["variant_id"])
            self.assertEqual(preview["reused_media"][0]["requested_variant_id"], second_job["variant_id"])
            second = self.daily_prepare(request, at=tomorrow)
            self.assertEqual(second["new_media"], [])
            self.assertEqual(second["remaining_after"], {"card": 15, "video": 5})
            self.assertEqual(self.daily_prepare(request, at=tomorrow+timedelta(seconds=1)), second)
        self.assertEqual(len(list((self.drafts / "images").iterdir())), 1)

    def test_failed_renderer_blocks_day_and_future_without_retry(self):
        request = self.request(jobs=[self.job(0)])
        with patch.object(media_library, "prepare_batch", side_effect=MediaError("synthetic renderer failure")):
            with self.assertRaisesRegex(MediaError, "synthetic renderer failure"):
                self.daily_prepare(request)
        self.assertEqual({p.name for p in self.journal.iterdir()}, {"2026-12-21.pending.json"})
        with patch.object(media_library, "prepare_batch", side_effect=AssertionError("must fail closed")):
            for at in (AT, AT+timedelta(days=1)):
                with self.assertRaisesRegex(MediaError, "unfinished daily preparation"):
                    self.daily_prepare(request, at=at)
                with self.assertRaisesRegex(MediaError, "unfinished daily preparation"):
                    self.preview(request, at=at)
        self.assertEqual(len(list(self.journal.iterdir())), 1)

    def test_reservation_tamper_and_unknown_journal_entry(self):
        self.daily_prepare()
        pending = self.journal / "2026-12-21.pending.json"
        value = json.loads(pending.read_text())
        value["candidates"][0]["reason"] = "Подменённая запись."
        pending.write_text(json.dumps(value))
        with self.assertRaisesRegex(MediaError, "digest mismatch"):
            self.preview()
        with self.assertRaisesRegex(MediaError, "digest mismatch"):
            self.preview(self.request([self.candidate("Иная новая фраза.")]), at=AT+timedelta(days=1))
        (self.journal / "unknown").touch()
        with self.assertRaisesRegex(MediaError, "unexpected private journal entry"):
            self.preview()

    def test_completion_digest_tamper_detected(self):
        self.daily_prepare()
        path = self.journal / "2026-12-21.json"
        value = json.loads(path.read_text())
        value["completion_sha256"] = "a"*64
        path.write_text(json.dumps(value))
        with self.assertRaisesRegex(MediaError, "completion digest mismatch"):
            self.preview(at=AT+timedelta(days=1))

    def test_media_asset_traversal_hash_and_rights_rejected_before_journal_write(self):
        for role, key, value in (("background", "path", "../background.png"),
                                 ("font", "sha256", "a"*64),
                                 ("audio", "rights", {"derivative": False, "synchronization": True,
                                                     "telegram": False, "public_github": False})):
            job = self.job(0, "video")
            job[role][key] = value
            with self.assertRaises(MediaError):
                self.daily_prepare(self.request(jobs=[job]))
        self.assertFalse(list(self.journal.iterdir()))
        self.assertFalse(list(self.drafts.iterdir()))

    def test_media_budget_caps_and_already_used_quota(self):
        with self.assertRaisesRegex(MediaError, "media request exceeds"):
            self.preview(self.request(jobs=[self.job(i) for i in range(16)]))
        with self.assertRaisesRegex(MediaError, "media request exceeds"):
            self.preview(self.request(jobs=[self.job(i, "video") for i in range(6)]))
        # One real draft consumes one card even outside the refresh journal.
        self.prepare([self.job(0)])
        with self.assertRaisesRegex(MediaError, "remaining local media budget"):
            self.preview(self.request(jobs=[self.job(i) for i in range(1, 16)]))
        # A matching reserve is free even in the same day; fourteen new fit.
        result = self.preview(self.request(jobs=[self.job(i) for i in range(15)]))
        self.assertEqual(len(result["reused_media"]), 1)
        self.assertEqual(len(result["new_media"]), 14)
        self.assertEqual(result["remaining_after"]["card"], 0)

    def test_tampered_media_same_size_stops_replay_and_reserve(self):
        job = self.job(0)
        request = self.request(jobs=[job])
        result = self.daily_prepare(request)
        media_path = self.drafts / "images" / (job["variant_id"]+".png")
        payload = bytearray(media_path.read_bytes())
        payload[-1] ^= 1
        media_path.write_bytes(payload)
        with self.assertRaisesRegex(MediaError, "reserved media changed"):
            self.daily_prepare(request)
        with self.assertRaisesRegex(MediaError, "reserved media changed"):
            self.preview(self.request([self.candidate("Отдельное тестовое сообщение.")], [self.job(0)]),
                         at=AT+timedelta(days=1))
        self.assertEqual(len(list(self.journal.iterdir())), 2)
        self.assertEqual(result["status"], "prepared")

    def test_private_paths_permissions_and_concurrency(self):
        symlink = self.root / "linked"
        symlink.symlink_to(self.journal, target_is_directory=True)
        for directory in (symlink, ROOT, self.drafts, self.root):
            with self.assertRaises(MediaError):
                self.preview(journal=directory)
        self.journal.chmod(0o755)
        with self.assertRaisesRegex(MediaError, "owner-only permissions"):
            self.preview()
        self.journal.chmod(0o700)
        fd = os.open(self.journal, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(MediaError, "busy"):
                self.preview()
        finally:
            os.close(fd)
        self.assertFalse(list(self.journal.iterdir()))

    def test_cli_default_preview_redacts_provenance_and_requires_both_flags(self):
        file = self.root / "request.json"
        file.write_text(json.dumps(self.request(), ensure_ascii=False))
        cmd = [sys.executable, "-B", str(ROOT/"scripts/prepare_refresh.py"),
               "--repo-root", str(ROOT), "--asset-root", str(self.assets),
               "--draft-root", str(self.drafts), "--refresh-root", str(self.journal),
               "--request", str(file)]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["status"], "preview")
        self.assertNotIn(self.candidate()["text"], result.stdout)
        self.assertNotIn("fixture: original input", result.stdout)
        self.assertFalse(list(self.journal.iterdir()))
        result = subprocess.run(cmd+["--prepare"], capture_output=True, text=True, timeout=30)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(list(self.journal.iterdir()))
        result = subprocess.run(cmd+["--prepare", "--confirm-private-draft"],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["status"], "prepared")


if __name__ == "__main__":
    unittest.main()
