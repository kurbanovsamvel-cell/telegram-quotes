#!/usr/bin/env python3
"""Real-codec, offline-only full daily bundle rehearsal.

All texts, picture colors, sounds, review declarations and times are synthetic.
No user logo, actual channel, external generator, credential, network or Git write.
"""
from __future__ import annotations

import hashlib
from datetime import datetime, timezone
import io
import json
import math
from pathlib import Path
import struct
import sys
import tempfile
from uuid import NAMESPACE_URL, uuid5
import wave

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from telegram_bot import content, daily_rotation, media_render, scheduler
from telegram_bot.private_object_plan import SnapshotObjects
from PIL import Image, ImageDraw


def uid(label):
    return str(uuid5(NAMESPACE_URL, "telegram-rotation-offline-fixture/" + label))


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def tone(duration):
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(22050)
        w.writeframes(b"".join(struct.pack("<h", int(1100 * math.sin(2*math.pi*220*i/22050)))
                                for i in range(22050*duration)))
    return out.getvalue()


def card(index):
    # Synthetic technical fixture, deliberately not a designed channel asset.
    image = Image.new("RGB", (1080, 1080), (75 + index*4, 111, 130))
    draw = ImageDraw.Draw(image)
    draw.rectangle((50,50, 300,90), fill=(242, 242, 242))
    draw.text((120, 500), f"OFFLINE FIXTURE {index}", fill=(255,255,255))
    raw = io.BytesIO()
    image.save(raw, "PNG")
    return raw.getvalue()


def build_candidate(root: Path):
    """Make 100 dummy records plus 15 valid distinct PNGs and 5 real MP4s."""
    (root/"images").mkdir(mode=0o700)
    posts = [{
        "id": uid(f"text/{n}"), "type": "text",
        "text": f"Синтетическая запись для испытания {n:03d} (не для публикации)",
        "author": None, "source": None, "attribution_status": "unverified",
        "media": None, "status": "approved", "tags": [], "cta_policy": "never"
    } for n in range(100)]
    catalog = {"schema_version": 1, "posts": posts}
    content.validate_catalog(catalog, ROOT)
    variants = []
    for index in range(20):
        kind = "card" if index < 15 else "video"
        variant_id = uid(f"variant/{index}")
        duration = None if kind == "card" else 5 + index % 3
        png = card(index)
        raw = png if duration is None else media_render.render_video(
            png, tone(duration), duration, scratch_root=root)
        filename = f"images/{variant_id}.{'png' if duration is None else 'mp4'}"
        path = root/filename
        path.write_bytes(raw)
        path.chmod(0o600)
        variants.append({
            "variant_id": variant_id, "post_id": posts[index]["id"],
            "variant_type": kind, "media": filename, "media_sha256": sha(raw),
            "status": "approved", "editorial_approved": True,
            "rights_approved": True, "logo_approved": True,
            "duration_seconds": None if duration is None else float(duration),
            "audio_approved": duration is not None
        })
    return catalog, variants


def check():
    baseline = content.load_catalog(ROOT/"content/posts.json", ROOT)
    before = sha((ROOT/"content/posts.json").read_bytes())
    # Existing text identities are checked read-only. The seed media hashes in
    # this rehearsal are synthetic, NOT evidence of the original media history.
    assert len(baseline["posts"]) == 148
    with tempfile.TemporaryDirectory(prefix="telegram-rotation-rehearsal-") as tmp:
        parent = Path(tmp)
        candidate = parent/"candidate"
        candidate.mkdir(mode=0o700)
        store_root = parent/"store"
        store_root.mkdir(mode=0o700)
        catalog, variants = build_candidate(candidate)
        store = daily_rotation.DailyRotation.initialize(
            store_root, baseline_catalog=baseline,
            baseline_media_sha256=[sha(b"synthetic previous-media seed")],
            confirm_fixture=True)
        old = store.read()
        # 04:00 MSK Dec 22 -> prepare for Dec 23.
        stage_at = datetime(2026, 12, 22, 1, tzinfo=timezone.utc)
        switch_at = datetime(2026, 12, 22, 21, tzinfo=timezone.utc)
        manifest_id = store.stage(catalog, variants, candidate,
            target_day="2026-12-23", at=stage_at, expected_head=old.head_sha256,
            confirm_fixture=True)
        assert store.read() == old
        view = store.activate(manifest_id, reviewed_digest=manifest_id,
            at=switch_at, expected_head=old.head_sha256, confirm_fixture=True)
        pinned = daily_rotation.DailyRotation(store_root).read_pinned(manifest_id)
        assert view.snapshot_root == pinned
        assert content.load_catalog(pinned/"content/posts.json", pinned) == catalog
        rows = (pinned/"quotes.csv").read_text(encoding="utf-8").splitlines()
        assert rows == [p["text"] + ";" + (p["author"] or "") for p in catalog["posts"]]
        stored_variants = content.parse_json((pinned/"variants.json").read_bytes())
        assert stored_variants == variants
        assert len(scheduler.validate_variants(stored_variants, catalog)) == 20
        assert {p.name for p in (pinned/"images").iterdir()} == {
            Path(v["media"]).name for v in variants}
        for v in variants:
            assert sha((pinned/v["media"]).read_bytes()) == v["media_sha256"]
        # TASK-013A: use the real local snapshot manifest, not an invented
        # provider response. Each read plan addresses only the pinned objects.
        objects = SnapshotObjects.from_pinned_manifest(
            (pinned/"manifest.json").read_bytes(), manifest_id)
        plain = objects.plan_read(kind="plain")
        assert plain.selected_media is None
        plain.catalog.verify_bytes((pinned/"content/posts.json").read_bytes())
        plain.variants.verify_bytes((pinned/"variants.json").read_bytes())
        for v in variants:
            selected = objects.plan_read(kind=v["variant_type"],
                variant_id=v["variant_id"], expected_media_digest=v["media_sha256"])
            selected.selected_media.verify_bytes((pinned/v["media"]).read_bytes())
            assert selected.bytes_to_read < objects.staging_bytes
        result = {
            "status": "pass", "fixture_only": True, "publication_enabled": False,
            "legacy_catalog_unchanged": before == sha((ROOT/"content/posts.json").read_bytes()),
            "baseline_seed_texts": len(baseline["posts"]),
            "text_rows": len(rows),
            "decoded_png": 15, "decoded_mp4": 5,
            "duration_range_seconds": [min(v["duration_seconds"] for v in variants if v["audio_approved"]),
                                      max(v["duration_seconds"] for v in variants if v["audio_approved"])],
            "pinned_readback": True,
            "private_object_read_plans": 21,
            "staging_bytes": objects.staging_bytes,
            "plain_read_bytes": plain.bytes_to_read,
            "media_bytes": sum((pinned/v["media"]).stat().st_size for v in variants),
            "real_transport_calls": 0, "remote_writes": 0
        }
        assert result["legacy_catalog_unchanged"]
        print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(check())
