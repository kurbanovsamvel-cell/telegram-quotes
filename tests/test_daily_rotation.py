"""TASK-012A offline only: synthetic approvals and codec mocks are not real assets."""
from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from uuid import NAMESPACE_URL, uuid5

from telegram_bot import daily_rotation as rotation, media_render

PREP = datetime(2026, 12, 21, 20, 59, tzinfo=timezone.utc)  # 23:59 Moscow
DAY = "2026-12-22"
AT = PREP + timedelta(minutes=1)  # midnight Moscow


def uid(value):
    return str(uuid5(NAMESPACE_URL, "rotation-fixture:" + value))


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def post(key, *, text=None):
    return {"id": uid(key), "type": "text", "text": text or "Тестовая фраза " + key,
            "author": None, "source": None, "attribution_status": "unverified",
            "media": None, "status": "approved", "tags": [], "cta_policy": "inherit"}


def catalog(prefix):
    return {"schema_version": 1, "posts": [post(f"{prefix}-{i}") for i in range(100)]}


def write_private(path, raw):
    path.write_bytes(raw)
    path.chmod(0o600)


def fixture_card(raw):
    # Not a real image: technical inspection mocked ONLY in unit tests.
    return media_render.MediaInspection("card", 1080, 1080, None, False)


def fixture_video(raw, *, scratch_root):
    return media_render.MediaInspection("video", 1080, 1080, 6.0, True)


class RotationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.temp_root = Path(self.temp.name)
        self.root = self.temp_root / "rotation"
        self.root.mkdir(mode=0o700)
        self.baseline = {"schema_version": 1, "posts": [post("legacy", text="Заранее известная фраза")]}
        self.baseline_media = sha(b"legacy media")
        self.store = rotation.DailyRotation.initialize(self.root, baseline_catalog=self.baseline,
                                                       baseline_media_sha256=[self.baseline_media],
                                                       confirm_fixture=True)
        self.initial = self.store.read()
        self.card_mock = patch.object(media_render, "inspect_card", side_effect=fixture_card)
        self.video_mock = patch.object(media_render, "inspect_video", side_effect=fixture_video)
        self.card_decoder = self.card_mock.start()
        self.video_decoder = self.video_mock.start()
        self.addCleanup(self.card_mock.stop)
        self.addCleanup(self.video_mock.stop)

    def inputs(self, prefix):
        candidate = self.temp_root / ("input-" + prefix)
        candidate.mkdir(mode=0o700)
        images = candidate / "images"
        images.mkdir(mode=0o700)
        cat = catalog(prefix)
        variants = []
        for i in range(20):
            kind = "card" if i < 15 else "video"
            ident = uid(f"{prefix}-media-{i}")
            path = "images/" + ident + (".png" if kind == "card" else ".mp4")
            raw = (b"\x89PNG\r\n\x1a\n" if kind == "card" else b"\x00\x00\x00\x10ftypabcdefgh")
            raw += ident.encode()
            write_private(candidate / path, raw)
            variants.append({"variant_id": ident, "post_id": cat["posts"][i]["id"],
                             "variant_type": kind, "media": path, "media_sha256": sha(raw),
                             "status": "approved", "editorial_approved": True,
                             "rights_approved": True, "logo_approved": True,
                             "duration_seconds": None if kind == "card" else 6.0,
                             "audio_approved": kind == "video"})
        return cat, variants, candidate

    def stage(self, inputs, *, day=DAY, at=PREP, head=None):
        return self.store.stage(*inputs, target_day=day, at=at,
                                expected_head=self.store.read().head_sha256 if head is None else head,
                                confirm_fixture=True)

    def activate(self, manifest, *, at=AT, head=None):
        return self.store.activate(manifest, reviewed_digest=manifest, at=at,
                                   expected_head=self.store.read().head_sha256 if head is None else head,
                                   confirm_fixture=True)

    def test_exact_snapshot_and_prior_pin_after_second_rotation(self):
        first = self.inputs("first")
        mid = self.stage(first)
        self.assertIsNone(self.store.read().snapshot_root)
        self.assertEqual(self.card_decoder.call_count, 15)
        self.assertEqual(self.video_decoder.call_count, 5)
        view = self.activate(mid)
        first_root = view.snapshot_root
        self.assertEqual(view.target_day, DAY)
        self.assertEqual(len((first_root / "quotes.csv").read_text().splitlines()), 100)
        self.assertEqual(json.loads((first_root / "content/posts.json").read_text()), first[0])
        self.assertEqual(json.loads((first_root / "variants.json").read_text()), first[1])
        self.assertEqual(len(list((first_root / "images").glob("*.png"))), 15)
        self.assertEqual(len(list((first_root / "images").glob("*.mp4"))), 5)
        self.assertEqual(self.store.read_pinned(mid), first_root)
        original = (first_root / "quotes.csv").read_bytes()
        second = self.inputs("second")
        second_mid = self.stage(second, day="2026-12-23", at=PREP + timedelta(days=1))
        second_view = self.activate(second_mid, at=AT + timedelta(days=1))
        self.assertEqual(second_view.history, (mid, second_mid))
        self.assertEqual(json.loads((second_view.snapshot_root / "content/posts.json").read_text()), second[0])
        self.assertEqual((self.store.read_pinned(mid) / "quotes.csv").read_bytes(), original)
        self.assertFalse(any(p.name in {m["media"].split("/")[1] for m in first[1]}
                             for p in (second_view.snapshot_root / "images").iterdir()))
        self.assertEqual(rotation.DailyRotation(self.root).read(), second_view)

    def test_explicit_nonempty_seed_and_no_reinitialize(self):
        with self.assertRaises(rotation.RotationError):
            rotation.DailyRotation.initialize(self.root, baseline_catalog=self.baseline,
                                              baseline_media_sha256=[], confirm_fixture=True)
        another = self.temp_root / "empty"
        another.mkdir(mode=0o700)
        with self.assertRaises(rotation.RotationError):
            rotation.DailyRotation.initialize(another, baseline_catalog={"schema_version": 1, "posts": []},
                                              baseline_media_sha256=[], confirm_fixture=True)
        with self.assertRaises(rotation.RotationError):
            rotation.DailyRotation(another)
        self.assertFalse(any(another.iterdir()))

    def test_baseline_normalized_repeat_and_id_reuse_rejected(self):
        for key in ("text", "id"):
            with self.subTest(key=key):
                inputs = self.inputs("repeat-" + key)
                inputs[0]["posts"][-1][key] = ("  ЗАРАНЕЕ   известная фраза  " if key == "text"
                                              else self.baseline["posts"][0]["id"])
                with self.assertRaises(rotation.RotationError):
                    self.stage(inputs)
        self.assertEqual(self.store.read(), self.initial)

    def test_accepted_history_no_reuse_text_identity_or_media(self):
        first = self.inputs("accepted")
        self.activate(self.stage(first))
        for kind in ("text", "id", "variant", "media"):
            with self.subTest(kind=kind):
                new = self.inputs("reuse-" + kind)
                if kind in ("text", "id"):
                    new[0]["posts"][-1][kind] = first[0]["posts"][-1][kind]
                elif kind == "variant":
                    old_id = first[1][0]["variant_id"]
                    entry = new[1][0]
                    file = new[2] / entry["media"]
                    entry["variant_id"] = old_id
                    entry["media"] = "images/" + old_id + ".png"
                    file.rename(new[2] / entry["media"])
                else:
                    entry = new[1][0]
                    raw = (first[2] / first[1][0]["media"]).read_bytes()
                    write_private(new[2] / entry["media"], raw)
                    entry["media_sha256"] = sha(raw)
                with self.assertRaises(rotation.RotationError):
                    self.stage(new, at=PREP + timedelta(days=1), day="2026-12-23")
        self.assertEqual(len(self.store.read().history), 1)

    def test_baseline_media_hash_rejected(self):
        inputs = self.inputs("seed-media")
        inputs[1][0]["media_sha256"] = self.baseline_media
        with self.assertRaises(rotation.RotationError):
            self.stage(inputs)

    def test_wrong_date_and_explicit_confirmation(self):
        inputs = self.inputs("date")
        with self.assertRaises(rotation.RotationError):
            self.store.stage(*inputs, target_day=DAY, at=PREP,
                             expected_head=self.initial.head_sha256)
        with self.assertRaises(rotation.RotationError):
            self.stage(inputs, at=AT)
        with self.assertRaises(rotation.RotationError):
            self.stage(inputs, at=PREP - timedelta(days=1))
        mid = self.stage(inputs)
        for t in (PREP, AT + timedelta(days=1)):
            with self.assertRaises(rotation.RotationError):
                self.activate(mid, at=t)
        with self.assertRaises(rotation.RotationError):
            self.store.activate(mid, reviewed_digest=mid, at=AT, expected_head=self.initial.head_sha256)
        with self.assertRaises(rotation.RotationError):
            self.store.activate(mid, reviewed_digest="a" * 64, at=AT,
                                expected_head=self.initial.head_sha256, confirm_fixture=True)
        self.assertEqual(self.store.read(), self.initial)
        self.assertEqual(self.activate(mid).target_day, DAY)

    def test_same_day_replay_and_conflicting_rotation(self):
        a = self.stage(self.inputs("same-a"))
        b = self.stage(self.inputs("same-b"))
        view = self.activate(a)
        self.assertEqual(self.activate(a), view)
        with self.assertRaises(rotation.RotationError):
            self.activate(b)
        with self.assertRaises(rotation.RotationError):
            self.activate(a, head=self.initial.head_sha256)
        self.assertEqual(self.store.read(), view)
        with self.assertRaises(rotation.RotationError):
            self.store.read_pinned(b)

    def test_stale_cas_does_not_change_active(self):
        a = self.stage(self.inputs("stale-a"))
        self.activate(a)
        before = self.store.read()
        with self.assertRaises(rotation.RotationError):
            self.stage(self.inputs("stale-b"), day="2026-12-23", at=PREP + timedelta(days=1),
                       head=self.initial.head_sha256)
        self.assertEqual(self.store.read(), before)

    def test_lock_rejects_concurrent_update(self):
        a = self.stage(self.inputs("concurrent"))
        # Deterministic barrier while first worker owns lock. No network/sleep.
        ready, released = threading.Event(), threading.Event()
        errors = []

        def hold():
            try:
                with self.store._locked():
                    ready.set()
                    if not released.wait(5):
                        errors.append("barrier timed out")
            except Exception:
                errors.append("lock holder failed")
                ready.set()

        thread = threading.Thread(target=hold)
        thread.start()
        self.assertTrue(ready.wait(5))
        try:
            with self.assertRaises(rotation.RotationError):
                self.store.activate(a, reviewed_digest=a, at=AT,
                                    expected_head=self.initial.head_sha256, confirm_fixture=True)
        finally:
            released.set()
            thread.join(5)
        self.assertFalse(errors)
        self.assertEqual(self.store.read(), self.initial)
        self.activate(a)

    def test_partial_batch_and_incomplete_new_snapshot_leave_previous(self):
        first = self.stage(self.inputs("prev"))
        before = self.activate(first)
        for broken in ("posts", "media", "quota"):
            with self.subTest(broken=broken):
                inputs = self.inputs("partial-" + broken)
                if broken == "posts":
                    inputs[0]["posts"].pop()
                elif broken == "media":
                    inputs[1].pop()
                else:
                    # Total still 20; convert one video to card.
                    v = inputs[1][-1]
                    v.update(variant_type="card", audio_approved=False, duration_seconds=None)
                    path = inputs[2] / v["media"]
                    v["media"] = v["media"].replace(".mp4", ".png")
                    path.rename(inputs[2] / v["media"])
                with self.assertRaises(rotation.RotationError):
                    self.stage(inputs, at=PREP + timedelta(days=1), day="2026-12-23")
                self.assertEqual(self.store.read(), before)

    def test_draft_rights_logo_audio_and_caption_rejected(self):
        for key in ("status", "rights_approved", "logo_approved", "editorial_approved",
                    "audio_approved", "duration_seconds", "caption"):
            with self.subTest(key=key):
                inputs = self.inputs("bad-" + key)
                if key == "caption":
                    inputs[0]["posts"][0]["text"] = "Я" * 1025
                else:
                    inputs[1][-1][key] = "draft" if key == "status" else 8 if key == "duration_seconds" else False
                with self.assertRaises(rotation.RotationError):
                    self.stage(inputs)
        self.assertEqual(self.store.read(), self.initial)

    def test_orphan_or_duplicate_post_and_duplicate_file_rejected(self):
        for kind in ("orphan", "duplicate_post", "duplicate_file"):
            inputs = self.inputs("bad-" + kind)
            if kind == "orphan":
                inputs[1][-1]["post_id"] = uid("orphan-absent")
            elif kind == "duplicate_post":
                inputs[1][-1]["post_id"] = inputs[1][0]["post_id"]
            else:
                write_private(inputs[2] / inputs[1][1]["media"], (inputs[2] / inputs[1][0]["media"]).read_bytes())
                inputs[1][1]["media_sha256"] = inputs[1][0]["media_sha256"]
            with self.assertRaises(rotation.RotationError):
                self.stage(inputs)

    def test_real_bytes_hash_signature_and_codec_fail_closed(self):
        inputs = self.inputs("wrong-bytes")
        write_private(inputs[2] / inputs[1][0]["media"], b"\x89PNG\r\n\x1a\nother")
        with self.assertRaises(rotation.RotationError):
            self.stage(inputs)
        inputs = self.inputs("wrong-signature")
        raw = b"invalid image data"
        write_private(inputs[2] / inputs[1][0]["media"], raw)
        inputs[1][0]["media_sha256"] = sha(raw)
        with self.assertRaises(rotation.RotationError):
            self.stage(inputs)
        inputs = self.inputs("wrong-codec")
        self.video_decoder.side_effect = media_render.MediaError("fixture simulated decode failure")
        with self.assertRaises(rotation.RotationError):
            self.stage(inputs)
        self.assertEqual(self.store.read(), self.initial)
        self.assertFalse(any((self.root / "snapshots").iterdir()))

    def test_activation_redecodes_even_digest_bound_staged_bundle(self):
        new = self.inputs("activation-decode")
        mid = self.stage(new)
        self.assertEqual(self.card_decoder.call_count, 15)
        self.assertEqual(self.video_decoder.call_count, 5)
        self.video_decoder.side_effect = media_render.MediaError("activation decode failure")
        with self.assertRaises(rotation.RotationError):
            self.activate(mid)
        self.assertEqual(self.store.read(), self.initial)
        # With actual decoder success, exactly the same pinned fixture is accepted.
        self.video_decoder.side_effect = fixture_video
        self.assertEqual(self.activate(mid).manifest_id, mid)
        self.assertGreater(self.video_decoder.call_count, 10)

    def test_decoder_metadata_mismatch(self):
        inputs = self.inputs("codec-mismatch")
        self.video_decoder.side_effect = lambda raw, scratch_root: media_render.MediaInspection("video",1080,1080,6.0,False)
        with self.assertRaises(rotation.RotationError):
            self.stage(inputs)

    def test_owner_en_dash_new_csv_must_equal_catalog(self):
        first = self.inputs("long-dash-text")
        first[0]["posts"][-1]["text"] = "Новый текст — длинное тире"
        with self.assertRaises(rotation.RotationError):
            self.stage(first)
        self.assertEqual(self.store.read(), self.initial)
        second = self.inputs("long-dash-author")
        second[0]["posts"][-1]["author"] = "Автор — псевдоним"
        with self.assertRaises(rotation.RotationError):
            self.stage(second)
        self.assertEqual(self.store.read(), self.initial)
        second[0]["posts"][-1].update(text="Новый текст – слово-поддержка",
                                      author="Автор – псевдоним")
        view = self.activate(self.stage(second))
        csv = (view.snapshot_root / "quotes.csv").read_text(encoding="utf-8")
        self.assertNotIn("—", csv)
        self.assertIn("Новый текст – слово-поддержка;Автор – псевдоним", csv)
        self.assertEqual(json.loads((view.snapshot_root / "content/posts.json").read_text()), second[0])

    def test_content_csv_semicolon_and_newline_rejected(self):
        for name, text in (("semicolon", "Раз; два"), ("newline", "Раз\nдва"), ("quote", '"Раз"')):
            inputs = self.inputs(name)
            inputs[0]["posts"][-1]["text"] = text
            with self.assertRaises(rotation.RotationError):
                self.stage(inputs)

    def test_unsafe_paths_permissions_and_extra_file(self):
        for name in ("traversal", "symlink", "mode", "extra", "hardlink"):
            with self.subTest(name=name):
                inputs = self.inputs("unsafe-" + name)
                path = inputs[2] / inputs[1][0]["media"]
                if name == "traversal":
                    inputs[1][0]["media"] = "images/../outside.png"
                elif name == "symlink":
                    raw = path.read_bytes()
                    outside = inputs[2] / "outside.png"
                    write_private(outside, raw)
                    path.unlink()
                    path.symlink_to(outside)
                elif name == "mode":
                    path.chmod(0o644)
                elif name == "extra":
                    write_private(inputs[2] / "images/extra.png", b"unexpected")
                else:
                    os.link(path, inputs[2] / "also-linked.png")
                with self.assertRaises(rotation.RotationError):
                    self.stage(inputs)

    def test_staged_file_tamper_rejected_before_switch(self):
        new = self.inputs("tamper-staged")
        mid = self.stage(new)
        stage = self.root / "snapshots" / mid
        write_private(stage / "quotes.csv", b"edited;\n")
        with self.assertRaises(rotation.RotationError):
            self.activate(mid)
        self.assertEqual(self.store.read(), self.initial)

    def test_accepted_snapshot_tamper_and_missing_anchor_block(self):
        mid = self.stage(self.inputs("active-tamper"))
        view = self.activate(mid)
        path = view.snapshot_root / "variants.json"
        original = path.read_bytes()
        write_private(path, b"[]\n")
        with self.assertRaises(rotation.RotationError):
            self.store.read()
        write_private(path, original)
        self.assertEqual(self.store.read(), view)
        (self.root / "anchor.json").unlink()
        with self.assertRaises(rotation.RotationError):
            self.store.read()
        with self.assertRaises(rotation.RotationError):
            rotation.DailyRotation(self.root)

    def test_missing_pointer_or_manifest_never_resets(self):
        mid = self.stage(self.inputs("missing"))
        view = self.activate(mid)
        manifest = view.snapshot_root / "manifest.json"
        raw = manifest.read_bytes()
        manifest.unlink()
        with self.assertRaises(rotation.RotationError):
            self.store.read()
        write_private(manifest, raw)
        self.assertEqual(self.store.read(), view)
        (self.root / "active.json").unlink()
        with self.assertRaises(rotation.RotationError):
            rotation.DailyRotation(self.root)

    def test_history_rollback_witness_and_seed_tamper(self):
        old_pointer = (self.root / "active.json").read_bytes()
        old_anchor = (self.root / "anchor.json").read_bytes()
        mid = self.stage(self.inputs("rollback"))
        self.activate(mid)
        write_private(self.root / "active.json", old_pointer)
        with self.assertRaises(rotation.RotationError):
            self.store.read()
        write_private(self.root / "anchor.json", old_anchor)
        # Both coherently rolled back, still rejected by same-instance witness.
        with self.assertRaises(rotation.RotationError):
            self.store.read()
        write_private(self.root / "seed.json", b"{}\n")
        with self.assertRaises(rotation.RotationError):
            rotation.DailyRotation(self.root)

    def test_interrupted_before_pointer_switch_preserves_previous(self):
        mid = self.stage(self.inputs("failure-before"))
        with patch.object(rotation, "_replace_file", side_effect=OSError("simulated failure")):
            with self.assertRaises(rotation.RotationError):
                self.activate(mid)
        self.assertEqual(self.store.read(), self.initial)
        self.assertEqual(self.activate(mid).manifest_id, mid)

    def test_interrupted_after_pointer_switch_blocks_until_manual_recovery(self):
        mid = self.stage(self.inputs("failure-between"))
        original_replace = rotation._replace_file
        def fail_between(root, name, raw):
            if name == "anchor.json":
                raise OSError("simulated crash after active pointer")
            original_replace(root, name, raw)
        with patch.object(rotation, "_replace_file", side_effect=fail_between):
            with self.assertRaises(rotation.RotationError):
                self.activate(mid)
        # Snapshot still exists, but mismatch prevents any trusted active view.
        self.assertTrue((self.root / "snapshots" / mid / "quotes.csv").is_file())
        with self.assertRaises(rotation.RotationError):
            self.store.read()
        with self.assertRaises(rotation.RotationError):
            rotation.DailyRotation(self.root)

    def test_lost_reply_after_complete_pointer_anchor_requires_reconcile(self):
        mid = self.stage(self.inputs("ack-lost"))
        original_replace = rotation._replace_file
        def fail_after(root, name, raw):
            original_replace(root, name, raw)
            if name == "anchor.json":
                raise OSError("simulated lost reply after commit")
        with patch.object(rotation, "_replace_file", side_effect=fail_after):
            with self.assertRaises(rotation.RotationError):
                self.activate(mid)
        # Fully written pointer+anchor match; do not claim independent HOLD.
        actual = self.store.read()
        self.assertEqual(actual.manifest_id, mid)
        self.assertEqual(len(actual.history), 1)
        self.assertEqual(self.activate(mid), actual)

    def test_retention_capacity_refuses_without_pruning(self):
        mid = self.stage(self.inputs("capacity"))
        view = self.activate(mid)
        with patch.object(rotation, "MAX_HISTORY", 1):
            with self.assertRaises(rotation.RotationError):
                self.stage(self.inputs("over"), at=PREP + timedelta(days=1), day="2026-12-23")
        self.assertEqual(self.store.read(), view)
        self.assertEqual(self.store.read_pinned(mid), view.snapshot_root)


if __name__ == "__main__":
    unittest.main()
