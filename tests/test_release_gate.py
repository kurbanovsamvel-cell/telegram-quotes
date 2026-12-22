"""TASK-009 disabled descriptor: strict fail-closed, no production gate."""
from __future__ import annotations

import copy
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from telegram_bot import release_gate as gate


class ReleaseGateTests(unittest.TestCase):
    def setUp(self):
        self.config = gate.load_descriptor(ROOT)
        self.catalog = ROOT / "content/posts.json"
        guard = patch.object(socket, "socket", side_effect=AssertionError("network prohibited"))
        guard.start()
        self.addCleanup(guard.stop)

    def test_default_report_is_hold_not_release_ready(self):
        before = self.catalog.read_bytes()
        result = gate.review_report(ROOT)
        self.assertEqual(result["mode"], "HOLD")
        self.assertFalse(result["publication_enabled"])
        self.assertFalse(result["release_ready"])
        self.assertFalse(result["refresh_schedule_enabled"])
        self.assertEqual((result["catalog_posts"], result["max_card_targets"], result["max_video_targets"]), (148, 15, 5))
        self.assertEqual(result["transport_calls"], 0)
        self.assertEqual(result["remote_state_writes"], 0)
        self.assertTrue(result["release_blockers"])
        self.assertEqual(before, self.catalog.read_bytes())

    def test_every_switch_or_claim_of_approval_rejected(self):
        for key in gate.FALSE_FIELDS:
            for value in (True, 1, None, "false"):
                cfg = dict(self.config, **{key: value})
                with self.subTest(key=key, value=value), self.assertRaises(gate.ReleaseGateError):
                    gate.validate_descriptor(cfg)
        for key in ("schedule_enabled", "auto_approve"):
            cfg = copy.deepcopy(self.config)
            cfg["daily_refresh"][key] = True
            with self.assertRaises(gate.ReleaseGateError):
                gate.validate_descriptor(cfg)

    def test_nested_profile_limits_and_wrong_identity_rejected(self):
        for key, value in (("repository", "owner/other"), ("development_ref", "refs/heads/main"),
                           ("future_state_ref", "refs/heads/main"), ("mode", "production"),
                           ("credential", "fixture"), ("schema_version", True)):
            with self.subTest(key=key), self.assertRaises(gate.ReleaseGateError):
                gate.validate_descriptor(dict(self.config, **{key: value}))
        for key, value in (("publication_enabled", True), ("max_branded_cards_per_day", 16),
                           ("max_branded_videos_per_day", 6), ("repeat_policy", "repeat"),
                           ("daily_limit", 61), ("daily_limit", 72), ("daily_limit", 73)):
            cfg = copy.deepcopy(self.config)
            cfg["schedule_profile"][key] = value
            with self.assertRaises(gate.ReleaseGateError):
                gate.validate_descriptor(cfg)

    def test_generation_provider_and_quotas_rejected(self):
        for key, value in (("provider", "external-provider"), ("text_candidates", 16), ("text_candidates", True),
                           ("video_targets", 6), ("card_targets", 16), ("suggested_time_msk", "05:00")):
            cfg = copy.deepcopy(self.config)
            cfg["daily_refresh"][key] = value
            with self.subTest(key=key), self.assertRaises(gate.ReleaseGateError):
                gate.validate_descriptor(cfg)

    def test_modified_pinned_catalog_and_descriptor_hold(self):
        original = json.loads(self.catalog.read_bytes())
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "content").mkdir()
            (root / "config").mkdir()
            config = root / "config/runtime.disabled.json"
            catalog = root / "content/posts.json"
            config.write_text(json.dumps(self.config))
            catalog.write_bytes(self.catalog.read_bytes())
            self.assertEqual(gate.review_report(root)["catalog_posts"], 148)
            original["posts"][0]["text"] += " Синтетическая поправка."
            catalog.write_text(json.dumps(original))
            with self.assertRaises(gate.ReleaseGateError):
                gate.review_report(root)
            modified = copy.deepcopy(self.config)
            modified["content_baseline"]["catalog_sha256"] = "0"*64
            config.write_text(json.dumps(modified))
            with self.assertRaises(gate.ReleaseGateError):
                gate.load_descriptor(root)
            config.write_text('{"schema_version":1,"schema_version":1}')
            with self.assertRaises(gate.ReleaseGateError):
                gate.load_descriptor(root)

    def test_fixture_cli_smoke_explicit_local_confirmation_and_hold(self):
        with tempfile.TemporaryDirectory() as d:
            at = "2026-12-22T01:00:00Z"
            def invoke(command, when, *args, expected=0):
                p = subprocess.run([sys.executable,"-B",str(ROOT/"scripts/runtime_fixture.py"),command,
                     "--fixture-root",d,"--at",when,*args],capture_output=True,timeout=20)
                self.assertEqual(p.returncode,expected,p.stderr.decode())
                result = json.loads(p.stdout)
                self.assertFalse(result["publication_enabled"])
                self.assertEqual(result["real_transport_calls"],0)
                return result
            invoke("init",at,"--confirm-fixture-write")
            preview = invoke("plan",at,"--seed","1")
            self.assertFalse(preview["state_changed"])
            planned = invoke("plan",at,"--seed","1","--confirm-fixture-write")
            due = planned["slots"][0]["planned_at"]
            decision = invoke("tick",due)
            self.assertFalse(decision["state_changed"])
            result = invoke("tick",due,"--confirm-fixture-write")
            self.assertEqual(result["status"],"simulated_confirmed")
            self.assertEqual(result["simulated_transport_calls"],1)
            self.assertEqual(invoke("tick",due,"--confirm-fixture-write")["simulated_transport_calls"],0)
            invoke("hold",due,"--reason","operator_stop","--confirm-fixture-write",expected=2)
            result=invoke("tick",due,"--confirm-fixture-write",expected=2)
            self.assertEqual(result["simulated_transport_calls"],0)

    def test_cli_no_live_or_arbitrary_path(self):
        # Actual CLI safe output. No credentials; the process does not import network adapters.
        result = subprocess.run([sys.executable, "-B", str(ROOT / "scripts/check_runtime.py")],
                                capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0)
        self.assertFalse(json.loads(result.stdout)["release_ready"])
        result = subprocess.run([sys.executable, "-B", str(ROOT / "scripts/check_runtime.py"), "--live"],
                                capture_output=True, timeout=10)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"HOLD", result.stderr)


if __name__ == "__main__":
    unittest.main()
