"""Offline evidence for original local draft soundtrack synthesis."""
import importlib.util
from pathlib import Path
import tempfile
import unittest
import wave
import struct
import hashlib

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts' / 'synthesize_draft_audio.py'
SPEC = importlib.util.spec_from_file_location('draft_audio', SCRIPT)
AUDIO = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(AUDIO)


class DraftAudioTests(unittest.TestCase):
    def test_distinct_six_second_tracks_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as temp:
            paths = AUDIO.synthesize(Path(temp))
            self.assertEqual(len(paths), 5)
            before = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}
            self.assertEqual(len(set(before.values())), 5)
            for path in paths:
                with wave.open(str(path), 'rb') as wav:
                    self.assertEqual((wav.getnchannels(), wav.getsampwidth(), wav.getframerate(), wav.getnframes()), (1, 2, 24000, 144000))
                    samples = struct.unpack('<144000h', wav.readframes(144000))
                self.assertGreater(max(abs(s) for s in samples), 100)
                self.assertLess(max(abs(s) for s in samples), 32767)
                self.assertEqual(samples[0], 0)
            with self.assertRaises(FileExistsError):
                AUDIO.synthesize(Path(temp))
            self.assertEqual(before, {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in paths})

    def test_pcm_reproducibility(self):
        self.assertEqual(AUDIO.pcm(AUDIO.PATTERNS[0]), AUDIO.pcm(AUDIO.PATTERNS[0]))


if __name__ == '__main__':
    unittest.main()
