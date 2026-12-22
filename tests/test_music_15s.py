"""TASK-026, synthetic only: 15s render, local decode, editorial selection."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
import subprocess
from telegram_bot import media_render as render, video_policy as p, music_selection as music
from test_media_library import image_bytes,wave_bytes,sha

class MusicTests(TestCase):
    def test_new_and_legacy_policy(self):
        for d in (5,6,7,15): self.assertTrue(p.valid_render_request(d))
        for d in (4,8,14,16,True,15.0): self.assertFalse(p.valid_render_request(d))
        self.assertTrue(p.valid_duration(15.0))
        self.assertFalse(p.valid_duration(14.9))
    def test_three_formats_and_render(self):
        with TemporaryDirectory() as d:
            root=Path(d); wav=wave_bytes(seconds=16); (root/'source.wav').write_bytes(wav)
            for ext,codec in (("mp3","libmp3lame"),("m4a","aac")):
                out=root/("source."+ext)
                subprocess.run([str(render.FFMPEG),"-v","error","-nostdin","-i",str(root/"source.wav"),"-c:a",codec,str(out)],check=True,timeout=20)
                norm=render.normalize_soundtrack(out.read_bytes(),"."+ext,15,scratch_root=root)
                render._check_audio(norm,15)
            self.assertEqual(render.normalize_soundtrack(wav,".wav",15,scratch_root=root),wav)
            video=render.render_video(image_bytes((1080,1080),(180,140,100)),norm,15,scratch_root=root)
            info=render.inspect_video(video,scratch_root=root)
            self.assertEqual(info.duration_seconds,15);self.assertTrue(info.audio_present)
            with self.assertRaises(render.MediaError):render.normalize_soundtrack(wave_bytes(6),".wav",15,scratch_root=root)
            with self.assertRaises(render.MediaError):render.normalize_soundtrack(wav,".exe",15,scratch_root=root)
    def test_mood_and_public_gate(self):
        def track(id,tag,public):
            return {"asset":{"path":id+".mp3","sha256":sha(id.encode()),"source":"synthetic fixture",
                "creator":"fixture","license":"fixture only","permission_ref":"fixture local",
                "attribution":None,"rights":{"derivative":True,"synchronization":True,"telegram":public,"public_github":public}},
                "moods":[tag]}
        a=track("calm","calm",False);b=track("energy","energy",True)
        self.assertEqual(music.choose_soundtrack(["calm"],[a,b],seed=2),a["asset"])
        self.assertIsNone(music.choose_soundtrack(["calm"],[a,b],seed=2,public=True))
        self.assertEqual(music.choose_soundtrack(["energy"],[a,b],seed=2,public=True),b["asset"])
        self.assertIsNone(music.choose_soundtrack(["hope"],[a,b],seed=2,public=True))
