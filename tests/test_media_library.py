"""TASK-005 fixtures: synthetic images/mark and sine tone, not owner approval."""
from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import math
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4
import wave

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from telegram_bot import content, media_library as library, media_render as render, scheduler
from telegram_bot.media_render import MediaError
from PIL import Image

AT = datetime(2026, 12, 21, 20, 45, tzinfo=timezone.utc)  # 23:45 MSK
FONT = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def image_bytes(size, color):
    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, "PNG")
    return out.getvalue()


def wave_bytes(seconds=7, silence=False):
    out = io.BytesIO()
    with wave.open(out, "wb") as track:
        track.setnchannels(1)
        track.setsampwidth(2)
        track.setframerate(22050)
        track.writeframes(b"".join(struct.pack("<h", 0 if silence else int(1400*math.sin(2*math.pi*220*i/22050)))
                                       for i in range(22050*seconds)))
    return out.getvalue()


class Fixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.assets = self.root / "assets"
        self.drafts = self.root / "drafts"
        self.assets.mkdir()
        self.drafts.mkdir()
        self.catalog = content.load_catalog(ROOT / "content/posts.json", ROOT)
        # Fixture post IDs are real stable IDs, but never edited or approved by
        # this test. Only synthetic local assets and mocked editorial grants.
        self.bytes = {
            "background.png": image_bytes((1360, 900), (184, 146, 104)),
            "logo.png": image_bytes((400, 100), (204, 24, 40)),
            "font.ttf": FONT.read_bytes(),
            "sound.wav": wave_bytes(),
        }
        for name, raw in self.bytes.items():
            (self.assets / name).write_bytes(raw)
        self.assertEqual(len(self.catalog["posts"]), 148)

    def asset(self, name):
        return {
            "path": name, "sha256": sha(self.bytes[name]), "source": "synthetic local unit-test input",
            "creator": "unit-test fixture", "license": "fixture-only simulated permission",
            "permission_ref": "fixture-local-render-only", "attribution": None,
            "rights": {"derivative": True, "synchronization": True,
                       "telegram": False, "public_github": False},
        }

    def job(self, idx=0, kind="card", duration=6):
        return {
            "variant_id": str(uuid4()), "post_id": self.catalog["posts"][idx]["id"],
            "kind": kind, "background": self.asset("background.png"), "logo": self.asset("logo.png"),
            "font": self.asset("font.ttf"), "audio": self.asset("sound.wav") if kind == "video" else None,
            "duration_seconds": duration if kind == "video" else None,
        }

    def prepare(self, jobs, at=AT):
        return library.prepare_batch(self.catalog, ROOT, self.assets, self.drafts, jobs, at=at)

    def evidence(self, manifest):
        # Fabricated HUMAN-REVIEW MODEL *only* for test fixtures. Deliberately
        # not proof of actual license, reviewer or production permission.
        video = manifest["kind"] == "video"
        return {
            "variant_id": manifest["variant_id"], "post_id": manifest["post_id"],
            "media_sha256": manifest["media_sha256"], "manifest_sha256": library.manifest_sha256(manifest),
            "reviewed_by": "fixture reviewer (not owner approval)",
            "reviewed_at": (AT+timedelta(seconds=1)).isoformat().replace("+00:00","Z"),
            "editorial_approved": True, "visual_approved": True, "rights_approved": True,
            "logo_approved": True, "audio_approved": video,
            "editorial_ref": "fixture: editorial", "visual_ref": "fixture: visual/logo",
            "rights_ref": "fixture: rights", "audio_ref": "fixture: listening" if video else None,
            "asset_rights": {role: {
                "sha256": asset["sha256"], "license": "fixture-only declared final rights",
                "permission_ref": "fixture: simulated review",
                "attribution": asset["attribution"],
                "rights": dict.fromkeys(library.RIGHTS_FIELDS, True)
            } for role, asset in manifest["assets"].items()},
        }

    def export(self, evidence):
        return library.export_approved(self.catalog, ROOT, self.assets, self.drafts, evidence,
                                       at=AT+timedelta(minutes=1))


class RenderingTests(Fixture):
    def test_ten_cards_distinct_ids_and_drafts_not_approved(self):
        jobs = [self.job(i) for i in range(10)]
        drafts = self.prepare(jobs)
        self.assertEqual(len(drafts), 10)
        self.assertEqual(len({m["post_id"] for m in drafts}), 10)
        self.assertEqual(len(list((self.drafts/"images").glob("*.png"))), 10)
        self.assertTrue(all(m["status"] == "draft" for m in drafts))
        for manifest, post in zip(drafts, self.catalog["posts"]):
            self.assertTrue(manifest["rendered_text"].startswith(content.render_text(post)))
            if post["author"] and post["attribution_status"] == "unverified":
                self.assertIn("Авторство не подтверждено", manifest["rendered_text"])
            raw = (self.drafts/manifest["media"]).read_bytes()
            self.assertEqual(sha(raw), manifest["media_sha256"])
            self.assertEqual(render.inspect_card(raw).width, 1080)
            self.assertFalse(manifest["assets"]["logo"]["rights"]["telegram"])
            self.assertEqual(json.loads((self.drafts/"manifests"/(manifest["variant_id"]+".json")).read_text()), manifest)
        self.assertEqual(self.catalog, content.load_catalog(ROOT / "content/posts.json", ROOT))

    def test_logo_aspect_preserved_and_original_pixels(self):
        raw = render.render_card(self.bytes["background.png"], self.bytes["logo.png"],
                                 self.bytes["font.ttf"], "Точный текст")
        with Image.open(io.BytesIO(raw)) as im:
            # Solid rectangle retains original dimensions/aspect, no imitation.
            pixels = im.load()
            hits = [(x,y) for x in range(1080) for y in range(202) if pixels[x,y] == (204,24,40)]
            w = max(x for x,y in hits)-min(x for x,y in hits)+1
            h = max(y for x,y in hits)-min(y for x,y in hits)+1
            self.assertEqual((w,h), (400,100))
            self.assertAlmostEqual(w/h, 4)

    def test_real_h264_aac_five_six_seven_seconds(self):
        manifests = self.prepare([self.job(i,"video",d) for i,d in enumerate((5,6,7))])
        for manifest, duration in zip(manifests,(5,6,7)):
            raw = (self.drafts/manifest["media"]).read_bytes()
            self.assertEqual(sha(raw), manifest["media_sha256"])
            inspected = render.inspect_video(raw, scratch_root=self.drafts)
            self.assertTrue(inspected.audio_present)
            self.assertEqual(inspected.duration_seconds, duration)
            self.assertEqual(inspected.width,1080)
        metadata = self.export([self.evidence(m) for m in manifests])
        self.assertEqual([x["duration_seconds"] for x in metadata], [5,6,7])
        self.assertTrue(all(v["audio_approved"] for v in metadata))

    def test_wrong_duration_silent_short_audio_and_corrupt_card(self):
        card = render.render_card(self.bytes["background.png"],self.bytes["logo.png"],self.bytes["font.ttf"],"Текст")
        for seconds in (4,8,True,6.5):
            with self.subTest(seconds=seconds), self.assertRaises(MediaError):
                render.render_video(card,self.bytes["sound.wav"],seconds,scratch_root=self.drafts)
        for raw in (b"not wave", wave_bytes(4), wave_bytes(7, silence=True)):
            with self.assertRaises(MediaError):
                render.render_video(card, raw, 6, scratch_root=self.drafts)
        with self.assertRaises(MediaError):
            render.inspect_card(card[:len(card)//2])
        with self.assertRaises(MediaError):
            render.render_card(b"broken",self.bytes["logo.png"],self.bytes["font.ttf"],"Текст")

    def test_actual_bad_mp4_no_audio_wrong_duration_wrong_codec(self):
        # Test-only fixtures created by local FFmpeg; no internet or real media.
        for duration, audio, codec in ((6,False,"libx264"), (4,True,"libx264"), (8,True,"libx264"), (6,True,"mpeg4")):
            with self.subTest(duration=duration,audio=audio,codec=codec):
                path = self.root/"invalid.mp4"
                args = [str(render.FFMPEG), "-nostdin","-v","error","-y","-f","lavfi","-i","color=c=white:s=1080x1080:r=24"]
                if audio:
                    args += ["-f","lavfi","-i","sine=frequency=220:sample_rate=44100","-c:a","aac"]
                args += ["-t",str(duration),"-threads","2","-c:v",codec,"-pix_fmt","yuv420p","-movflags","+faststart",str(path)]
                subprocess.run(args, check=True, timeout=30, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               env={"PATH":"/usr/bin:/bin","LC_ALL":"C","HOME":str(self.root)})
                with self.assertRaises(MediaError):
                    render.inspect_video(path.read_bytes(),scratch_root=self.drafts)

    def test_actual_silent_aac_track_rejected(self):
        path = self.root/"silent.mp4"
        args = [str(render.FFMPEG), "-nostdin", "-v", "error", "-y",
                "-f", "lavfi", "-i", "color=c=white:s=1080x1080:r=24",
                "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono",
                "-t", "5", "-threads", "2", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-movflags", "+faststart", str(path)]
        subprocess.run(args, check=True, timeout=30, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       env={"PATH":"/usr/bin:/bin","LC_ALL":"C","HOME":str(self.root)})
        with self.assertRaises(MediaError):
            render.inspect_video(path.read_bytes(),scratch_root=self.drafts)

    def test_missing_or_unapproved_toolchain(self):
        with patch.object(render,"PILLOW_VERSION","unapproved"):
            with self.assertRaises(MediaError):
                self.prepare([self.job()])
        card = render.render_card(self.bytes["background.png"],self.bytes["logo.png"],self.bytes["font.ttf"],"Текст")
        with patch.object(render,"FFMPEG", Path("/nonexistent/ffmpeg")):
            with self.assertRaises(MediaError):
                render.render_video(card,self.bytes["sound.wav"],6,scratch_root=self.drafts)
        with patch.object(render,"FFMPEG_VERSION","unapproved"):
            with self.assertRaises(MediaError):
                render.render_video(card,self.bytes["sound.wav"],6,scratch_root=self.drafts)


class ReviewTests(Fixture):
    def test_explicit_human_evidence_required_and_scheduler_contract_exact(self):
        manifest = self.prepare([self.job()])[0]
        with self.assertRaises(MediaError):
            self.export([])
        evidence = self.evidence(manifest)
        pending = copy.deepcopy(evidence)
        pending["asset_rights"]["logo"]["rights"]["telegram"] = False
        with self.assertRaises(MediaError):
            self.export([pending])
        for key in ("editorial_approved","visual_approved","rights_approved","logo_approved"):
            with self.subTest(key=key):
                missing = dict(evidence, **{key:False})
                with self.assertRaises(MediaError):
                    self.export([missing])
        approved = self.export([evidence])
        self.assertEqual(set(approved[0]), scheduler.VARIANT_FIELDS)
        valid = scheduler.validate_variants(approved,self.catalog)
        self.assertEqual(valid[manifest["post_id"]],approved)
        # Production scheduler sees the same media hash in local draft workspace.
        post = self.catalog["posts"][0]
        catalog, *_ = scheduler._materialize(post, approved[0])
        content.validate_catalog(catalog,self.drafts)
        from telegram_bot.telegram_client import prepare_publication
        prepared = prepare_publication(catalog,self.drafts,post_id=post["id"],cta_planned=False)
        self.assertEqual(prepared.media_sha256,manifest["media_sha256"])
        self.assertEqual(json.loads((self.drafts/"manifests"/(manifest["variant_id"]+".json")).read_text())["status"],"draft")
        self.assertEqual(self.catalog,content.load_catalog(ROOT/"content/posts.json",ROOT))

    def test_hash_identity_attribution_and_asset_proof_mismatch(self):
        manifest = self.prepare([self.job()])[0]
        evidence = self.evidence(manifest)
        for key,value in (("variant_id",str(uuid4())),("post_id",str(uuid4())),("media_sha256","a"*64),
                          ("manifest_sha256","b"*64),("reviewed_at","2000-01-01T00:00:00Z")):
            with self.subTest(key=key), self.assertRaises(MediaError):
                self.export([dict(evidence, **{key:value})])
        for key,value in (("sha256","c"*64),("permission_ref",""),("license",""),("attribution","new required credit")):
            changed=copy.deepcopy(evidence)
            changed["asset_rights"]["font"][key]=value
            with self.subTest(key=key), self.assertRaises(MediaError):
                self.export([changed])
        with self.assertRaises(MediaError):
            self.export([evidence,evidence])

    def test_media_and_input_tamper_and_catalog_change_rejected(self):
        manifest = self.prepare([self.job()])[0]
        evidence = self.evidence(manifest)
        target = self.drafts / manifest["media"]
        raw = target.read_bytes()
        target.write_bytes(raw[:-1]+bytes([raw[-1]^1]))
        with self.assertRaises(MediaError):
            self.export([evidence])
        target.write_bytes(raw)
        source = self.assets / "background.png"
        original = source.read_bytes()
        source.write_bytes(original+b"changed")
        with self.assertRaises(MediaError):
            self.export([evidence])
        source.write_bytes(original)
        self.catalog["posts"][0]["text"] += " Изменение."
        with self.assertRaises(MediaError):
            self.export([evidence])

    def test_video_audio_review_cannot_be_omitted(self):
        manifest = self.prepare([self.job(0,"video")])[0]
        evidence = self.evidence(manifest)
        with self.assertRaises(MediaError):
            self.export([dict(evidence,audio_approved=False)])
        with self.assertRaises(MediaError):
            self.export([dict(evidence,audio_ref=None)])
        evidence["asset_rights"]["audio"]["rights"]["synchronization"] = False
        with self.assertRaises(MediaError):
            self.export([evidence])

    def test_required_credit_rendered_and_bound(self):
        job = self.job()
        job["background"]["attribution"] = "Тестовый автор изображения"
        manifest = self.prepare([job])[0]
        self.assertIn("Материалы: Тестовый автор изображения",manifest["rendered_text"])
        evidence = self.evidence(manifest)
        self.assertEqual(len(self.export([evidence])),1)
        evidence["asset_rights"]["background"]["attribution"] = None
        with self.assertRaises(MediaError):
            self.export([evidence])


class WorkspaceTests(Fixture):
    def test_durable_daily_preparation_caps_rollover_and_no_overwrite(self):
        first = self.job(0)
        first_result = self.prepare([first])[0]
        self.prepare([self.job(i) for i in range(1,15)])
        with self.assertRaises(MediaError):
            self.prepare([self.job(15)])
        with self.assertRaises(MediaError):
            self.prepare([first], at=AT+timedelta(minutes=20))
        # Local day changes at 21:00 UTC; at 21:05 UTC new prep allowance.
        self.assertEqual(len(self.prepare([self.job(15)],at=AT+timedelta(minutes=20))),1)
        with self.assertRaises(MediaError):
            self.prepare([self.job(16)],at=AT)
        raw = (self.drafts/first_result["media"]).read_bytes()
        self.assertEqual(sha(raw),first_result["media_sha256"])
        with self.assertRaises(MediaError):
            self.prepare([self.job(i,"video") for i in range(6)],at=AT+timedelta(minutes=20))

    def test_video_limit_accumulates_across_batches(self):
        self.prepare([self.job(i,"video",5) for i in range(3)])
        self.prepare([self.job(i,"video",5) for i in range(3,5)])
        with self.assertRaises(MediaError):
            self.prepare([self.job(5,"video",5)])
        self.assertEqual(len(list((self.drafts/"images").glob("*.mp4"))),5)
        self.assertEqual(len(self.prepare([self.job(6)])),1)  # independent caps

    def test_duplicate_jobs_wrong_post_status_and_bad_asset_permissions(self):
        with self.assertRaises(MediaError):
            self.prepare([self.job(),self.job()])
        bad = self.job()
        bad["post_id"] = str(uuid4())
        with self.assertRaises(MediaError):
            self.prepare([bad])
        bad = self.job()
        bad["background"]["rights"]["derivative"] = False
        with self.assertRaises(MediaError):
            self.prepare([bad])
        bad = self.job(0,"video")
        bad["audio"]["rights"]["synchronization"] = False
        with self.assertRaises(MediaError):
            self.prepare([bad])
        bad = self.job()
        bad["variant_id"] = self.catalog["posts"][0]["id"]
        with self.assertRaises(MediaError):
            self.prepare([bad])

    def test_path_escape_symlink_and_wrong_hash_rejected(self):
        for path in ("../background.png","/etc/passwd","https://invalid/image.png","x\\y.png"):
            bad = self.job()
            bad["background"]["path"] = path
            with self.subTest(path=path),self.assertRaises(MediaError):
                self.prepare([bad])
        (self.assets/"alias.png").symlink_to(self.assets/"background.png")
        bad = self.job()
        bad["background"]["path"] = "alias.png"
        with self.assertRaises(MediaError):
            self.prepare([bad])
        bad = self.job()
        bad["logo"]["sha256"] = "a"*64
        with self.assertRaises(MediaError):
            self.prepare([bad])

    def test_orphan_existing_symlink_and_draft_inside_repo_refused(self):
        self.prepare([self.job()])
        (self.drafts/"images"/"orphan.png").write_bytes(b"fixture")
        with self.assertRaises(MediaError):
            self.prepare([self.job(1)])
        (self.drafts/"images"/"orphan.png").unlink()
        other = self.root/"other"
        other.mkdir()
        (other/"images").symlink_to(self.drafts/"images",target_is_directory=True)
        with self.assertRaises(MediaError):
            library.prepare_batch(self.catalog,ROOT,self.assets,other,[self.job(2)],at=AT)
        with self.assertRaises(MediaError):
            library.prepare_batch(self.catalog,ROOT,self.assets,ROOT,[self.job(2)],at=AT)

    def test_explicit_local_json_duplicate_key_and_symbolic_link(self):
        path = self.root/"bad.json"
        path.write_text('{"a":1,"a":2}')
        with self.assertRaises(MediaError):
            library.read_local_json(path)
        path.write_text('{"a":1}')
        alias = self.root/"alias.json"
        alias.symlink_to(path)
        with self.assertRaises(MediaError):
            library.read_local_json(alias)
        self.assertEqual(library.read_local_json(path),{"a":1})

    def test_no_network_and_lock_contention(self):
        # No socket client exists; Python-level socket block supplements local
        # FFmpeg protocol constraints, and no credentials are read.
        import socket, os, fcntl
        with patch.object(socket,"socket",side_effect=AssertionError("network forbidden")):
            self.prepare([self.job()])
            fd = os.open(self.drafts/".media.lock",os.O_RDWR)
            try:
                fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
                with self.assertRaises(MediaError):
                    self.prepare([self.job(1)])
            finally:
                os.close(fd)


if __name__ == "__main__":
    unittest.main()
