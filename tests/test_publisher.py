"""TASK-003 mocked Telegram; no real transport, no production state."""
from __future__ import annotations

import copy
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email import policy
from email.parser import BytesParser
import json
from pathlib import Path
import socket
import sys
import tempfile
from threading import Barrier, Lock
import unittest
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from telegram_bot import content, state
from telegram_bot.service import PublisherService, PublishError, system_failure_blocked
from telegram_bot.state_store import LocalGitStateStore, Snapshot, StateStoreError
from telegram_bot.telegram_client import CTA_TEXT, ClientError, HttpResponse, TelegramClient

# Deliberately fake fixtures. Neither is read from the environment.
TOKEN = "1:" + "invalid_fixture_" * 3
TARGET = -123456
COMMIT = "a" * 40
BASE = datetime(2026, 12, 21, 20, 0, tzinfo=timezone.utc)


def uid():
    return str(uuid4())


def ts(value):
    return value.isoformat().replace("+00:00", "Z")


def response(status=200, payload=None):
    if payload is None:
        payload = {"ok": True, "result": {"message_id": 321, "chat": {"id": TARGET}}}
    return HttpResponse(status, json.dumps(payload).encode())


def reject(status, description="fixture rejection", **fields):
    return response(status, {"ok": False, "error_code": status, "description": description, **fields})


class MockTransport:
    def __init__(self, value=None, before=None):
        self.value = response() if value is None else value
        self.before = before
        self.calls = []
        self._lock = Lock()

    def send(self, request):
        with self._lock:
            self.calls.append(request)
        if self.before:
            self.before()
        if isinstance(self.value, BaseException):
            raise self.value
        return self.value


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.catalog = content.load_catalog(ROOT / "content/posts.json", ROOT)
        self.catalog["posts"] = self.catalog["posts"][:2]
        self.post_id = self.catalog["posts"][0]["id"]
        self.post2 = self.catalog["posts"][1]["id"]
        self.slot, self.slot2, self.attempt, self.run = [uid() for _ in range(4)]
        self.now = BASE + timedelta(minutes=5)
        self.transport = MockTransport()
        self.no_socket = patch.object(socket, "socket", side_effect=AssertionError("network forbidden"))
        self.no_socket.start()
        self.addCleanup(self.no_socket.stop)

    def client(self, transport=None, target=TARGET, token=TOKEN):
        return TelegramClient(token=token, target=target,
                              transport=self.transport if transport is None else transport)

    def prepare(self, **kw):
        return self.client().prepare(self.catalog, self.root,
                                     post_id=self.post_id, cta_planned=kw.get("cta", False))

    def media(self, suffix, kind, data, text="", author=None):
        images = self.root / "images"
        images.mkdir(exist_ok=True)
        path = images / ("fixture" + suffix)
        path.write_bytes(data)
        post = self.catalog["posts"][0]
        post.update(type=kind, media="images/" + path.name, text=text,
                    author=author, cta_policy="inherit" if text else "never")
        return path


class ClientTests(Fixture):
    def test_text_no_network_until_send_and_cta_explicit(self):
        client = self.client()
        prepared = client.prepare(self.catalog, self.root, post_id=self.post_id, cta_planned=True)
        self.assertEqual(self.transport.calls, [])
        self.assertEqual(prepared.method, "sendMessage")
        plain = content.render_text(self.catalog["posts"][0])
        self.assertEqual(json.loads(prepared.body), {"chat_id": TARGET, "text": plain + "\n\n" + CTA_TEXT})
        self.assertEqual(client.send(prepared).status, "confirmed")
        request = self.transport.calls[0]
        self.assertEqual(request.method, "POST")
        self.assertEqual(request.url, f"https://api.telegram.org/bot{TOKEN}/sendMessage")
        self.assertEqual(request.content_type, "application/json")
        self.assertEqual(json.loads(request.body)["text"], plain + "\n\n" + CTA_TEXT)

    def test_cta_false_never_already_link_or_over_limit(self):
        post = self.catalog["posts"][0]
        self.assertNotIn(CTA_TEXT, json.loads(self.prepare().body)["text"])
        post["cta_policy"] = "never"
        self.assertNotIn(CTA_TEXT, json.loads(self.prepare(cta=True).body)["text"])
        post.update(cta_policy="inherit", text="Текст https://example.invalid", author=None)
        self.assertEqual(json.loads(self.prepare(cta=True).body)["text"], post["text"])
        post["text"] = "😀" * 2048
        self.assertEqual(json.loads(self.prepare(cta=True).body)["text"], post["text"])
        post["text"] += "😀"
        with self.assertRaises(ClientError):
            self.prepare(cta=True)
        self.assertEqual(self.transport.calls, [])

    def test_media_methods_multipart_and_no_caption(self):
        fixtures = [(".jpg", "photo", "sendPhoto", b"\xff\xd8\xfffixture"),
                    (".png", "photo", "sendPhoto", b"\x89PNG\r\n\x1a\nfixture"),
                    (".webp", "photo", "sendPhoto", b"RIFF1234WEBPfixture"),
                    (".gif", "animation", "sendAnimation", b"GIF89afixture"),
                    (".mp4", "video", "sendVideo", b"\x00\x00\x00\x0cftypabcd")]
        for suffix, kind, method, data in fixtures:
            with self.subTest(kind=kind, suffix=suffix):
                self.media(suffix, kind, data)
                client = self.client()
                prepared = client.prepare(self.catalog, self.root, post_id=self.post_id, cta_planned=True)
                self.assertEqual(prepared.method, method)
                msg = BytesParser(policy=policy.default).parsebytes(
                    f"Content-Type: {prepared.content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode() + prepared.body)
                parts = {p.get_param("name", header="content-disposition"): p.get_payload(decode=True)
                         for p in msg.iter_parts()}
                self.assertEqual(parts, {"chat_id": str(TARGET).encode(), kind: data})
                self.assertEqual(client.send(prepared).status, "confirmed")
                self.assertTrue(self.transport.calls[-1].url.endswith("/" + method))
        self.assertEqual(len(self.transport.calls), 5)

    def test_caption_cta_and_unicode_limit(self):
        self.media(".gif", "animation", b"GIF89atest", text="😀" * 512)
        self.assertNotIn(CTA_TEXT.encode(), self.prepare(cta=True).body)
        self.catalog["posts"][0]["text"] += "a"
        with self.assertRaises(ClientError):
            self.prepare()
        self.catalog["posts"][0]["text"] = "Подпись"
        self.assertIn(("Подпись\n\n" + CTA_TEXT).encode(), self.prepare(cta=True).body)

    def test_invalid_media_path_or_signature(self):
        path = self.media(".jpg", "photo", b"\xff\xd8\xfffixture")
        post = self.catalog["posts"][0]
        for invalid in ("https://example.invalid/test.jpg", "../outside.jpg", "/tmp/file.jpg",
                        "images/../outside.jpg", "images/missing.jpg", "images/fixture.gif"):
            post["media"] = invalid
            with self.subTest(path=invalid), self.assertRaises(ClientError):
                self.prepare()
        post["media"] = "images/fixture.jpg"
        path.write_bytes(b"not an image")
        with self.assertRaises(ClientError):
            self.prepare()
        path.write_bytes(b"\xff\xd8\xff")
        outside = self.root / "outside.jpg"
        outside.write_bytes(b"\xff\xd8\xff")
        path.unlink()
        path.symlink_to(outside)
        with self.assertRaises(ClientError):
            self.prepare()

    def test_invalid_config_and_foreign_prepared(self):
        for value in ("", "http://example.invalid", "0", "0123", True, "@", "1\n2", 2**52):
            with self.subTest(value=value), self.assertRaises(ClientError):
                self.client(target=value)
        for value in ("", "bad-token", TOKEN + "/sendMessage", TOKEN + "\n"):
            with self.subTest(value=value), self.assertRaises(ClientError):
                self.client(token=value)
        with self.assertRaises(ClientError):
            self.prepare(cta=1)
        with self.assertRaises(ClientError):
            self.client().send(self.prepare())
        self.assertFalse(self.transport.calls)

    def test_target_username_requires_match(self):
        client = self.client(target="@FixtureChannel")
        prepared = client.prepare(self.catalog, self.root, post_id=self.post_id, cta_planned=False)
        for username, expected in (("fixturechannel", "confirmed"), ("otherchannel", "unknown"), (None, "unknown")):
            self.transport.value = response(payload={"ok": True, "result":
                {"message_id": 1, "chat": {"id": TARGET, "username": username}}})
            self.assertEqual(client.send(prepared).status, expected)

    def test_malformed_and_ambiguous_responses(self):
        outcomes = [
            (response(500), "unknown"), (response(502, {"ok": False, "error_code": 502}), "unknown"),
            (response(302), "unknown"), (HttpResponse(200, b""), "unknown"),
            (HttpResponse(200, b'{"ok":false,"ok":true}'), "unknown"),
            (HttpResponse(200, b'{"ok":true,"result":NaN}'), "unknown"),
            (response(payload={"ok": True, "result": {"message_id": True, "chat": {"id":TARGET}}}), "unknown"),
            (response(payload={"ok": True, "result": {"message_id": 0, "chat": {"id":TARGET}}}), "unknown"),
            (response(payload={"ok": True, "result": {"message_id": 1, "chat": {"id":TARGET+1}}}), "unknown"),
            (response(payload={"ok": True, "result": {"message_id": 1}}), "unknown"),
            (response(400, {"ok": False, "error_code": 401, "description":"fixture"}), "unknown"),
            (reject(429, parameters={"retry_after": True}), "unknown"),
            (reject(429, parameters={"retry_after": 0}), "unknown"),
            (reject(429), "unknown"),
            (TimeoutError(TOKEN), "unknown"), (ConnectionError(TOKEN), "unknown"),
            (RuntimeError(TOKEN), "unknown"),
        ]
        client = self.client()
        prepared = client.prepare(self.catalog, self.root, post_id=self.post_id, cta_planned=False)
        for value, expected in outcomes:
            with self.subTest(value=repr(value)):
                self.transport.value = value
                self.assertEqual(client.send(prepared).status, expected)
        self.assertEqual(len(self.transport.calls), len(outcomes))

    def test_explicit_403_rejection_and_incoherent_403_unknown(self):
        client = self.client()
        prepared = client.prepare(self.catalog, self.root, post_id=self.post_id, cta_planned=False)
        self.transport.value = reject(403, "Forbidden: fixture")
        result = client.send(prepared)
        self.assertEqual((result.status, result.reason), ("rejected", "auth_invalid"))
        self.transport.value = response(403, {"ok": False, "error_code": 400, "description": "fixture"})
        self.assertEqual(client.send(prepared).status, "unknown")

    def test_redacted_reprs_and_error_results(self):
        client = self.client()
        prepared = client.prepare(self.catalog, self.root, post_id=self.post_id, cta_planned=False)
        self.transport.value = RuntimeError(TOKEN + str(TARGET))
        outcome = client.send(prepared)
        for item in (client, prepared, outcome, self.transport.calls[0], HttpResponse(500, TOKEN.encode())):
            self.assertNotIn(TOKEN, repr(item))
            self.assertNotIn(str(TARGET), repr(item))
            self.assertNotIn(self.catalog["posts"][0]["text"], repr(item))


class ServiceTests(Fixture):
    def setUp(self):
        super().setUp()
        self.store_path = self.root / "state.git"
        self.store = LocalGitStateStore.initialize(self.store_path, cycle_id=uid())
        genesis = self.store.read()
        planned = state.plan_slot(genesis.state, slot_id=self.slot, planned_at=ts(BASE),
                                  at=ts(BASE), run_id=self.run)
        first = self.store.compare_and_swap(genesis.sha, planned)
        planned = state.plan_slot(first.state, slot_id=self.slot2, planned_at=ts(BASE+timedelta(minutes=1)),
                                  at=ts(BASE), run_id=self.run)
        self.store.compare_and_swap(first.sha, planned)

    def call(self, *, store=None, transport=None, slot=None, post=None, attempt=None, commit=COMMIT):
        service = PublisherService(store=self.store if store is None else store,
                                   client=self.client(transport), clock=lambda: self.now)
        return service.send_once(self.catalog, self.root, slot_id=slot or self.slot,
                                 attempt_id=attempt or self.attempt, post_id=post or self.post_id,
                                 content_commit=commit, run_id=self.run, cta_planned=False)

    def test_reservation_durable_before_send_and_confirmation_restart(self):
        def before():
            slot = self.store.read().state["plan_slots"][0]
            self.assertEqual(slot["status"], "reserved")
            self.assertEqual(slot["attempts"][0]["attempt_id"], self.attempt)
            self.assertEqual(slot["content_digest"], content.content_digest(self.catalog["posts"][0]))
        self.transport.before = before
        outcome = self.call()
        self.assertEqual(outcome.status, "confirmed")
        saved = self.store.read().state
        self.assertEqual(saved["confirmed_ids"], [self.post_id])
        self.assertEqual(saved["plan_slots"][0]["attempts"][0]["message_id"], 321)
        restarted = LocalGitStateStore(self.store_path)
        with self.assertRaises(PublishError):
            self.call(store=restarted, attempt=uid())
        with self.assertRaises(PublishError):
            self.call(store=restarted, slot=self.slot2, attempt=uid())
        self.assertEqual(len(self.transport.calls), 1)
        raw = state.encode_state(saved)
        self.assertNotIn(TOKEN.encode(), raw)
        self.assertNotIn(str(TARGET).encode(), raw)
        self.assertNotIn(self.catalog["posts"][0]["text"].encode(), raw)

    def test_pre_reservation_errors_zero_calls(self):
        initial = self.store.read()
        with patch.object(self.store, "compare_and_swap", side_effect=StateStoreError(TOKEN)):
            with self.assertRaises(PublishError) as error:
                self.call()
        self.assertNotIn(TOKEN, str(error.exception))
        self.assertEqual(self.store.read(), initial)
        self.catalog["posts"][0].update(type="photo", media="images/missing.jpg")
        with self.assertRaises(PublishError):
            self.call()
        self.assertEqual(self.store.read(), initial)
        self.assertFalse(self.transport.calls)

    def test_corrupt_or_unreadable_state_no_transport(self):
        actual = self.store.read()
        bad = copy.deepcopy(actual.state)
        bad["revision"] += 1
        with patch.object(self.store, "read", return_value=Snapshot(actual.sha, bad)):
            with self.assertRaises(PublishError):
                self.call()
        with patch.object(self.store, "read", side_effect=StateStoreError(TOKEN)):
            with self.assertRaises(PublishError):
                self.call()
        self.assertEqual(self.store.read(), actual)
        self.assertFalse(self.transport.calls)

    def test_unverified_reservation_ack_does_not_send(self):
        real_cas = self.store.compare_and_swap
        def committed_but_unverified(expected_sha, candidate):
            real_cas(expected_sha, candidate)
            raise StateStoreError("uncertain acknowledgement")
        with patch.object(self.store, "compare_and_swap", side_effect=committed_but_unverified):
            with self.assertRaises(PublishError):
                self.call()
        self.assertFalse(self.transport.calls)
        self.assertEqual(self.store.read().state["plan_slots"][0]["status"], "reserved")
        with self.assertRaises(PublishError):
            self.call(slot=self.slot2, post=self.post2, attempt=uid())

    def test_competing_writers_only_one_transport_call(self):
        store = self.store
        barrier = Barrier(2)
        class RacingStore:
            def read(self):
                snapshot = store.read()
                barrier.wait(timeout=10)
                return snapshot
            def compare_and_swap(self, expected, candidate):
                return store.compare_and_swap(expected, candidate)
        racing = RacingStore()
        def worker(index):
            try:
                return self.call(store=racing, slot=(self.slot, self.slot2)[index],
                                 post=(self.post_id, self.post2)[index], attempt=uid()).status
            except PublishError:
                return "blocked"
        with ThreadPoolExecutor(max_workers=2) as pool:
            result = list(pool.map(worker, range(2)))
        self.assertEqual(sorted(result), ["blocked", "confirmed"])
        self.assertEqual(len(self.transport.calls), 1)

    def test_unknown_persists_and_blocks_restart(self):
        self.transport.value = TimeoutError(TOKEN)
        self.assertEqual(self.call().status, "unknown")
        restarted = LocalGitStateStore(self.store_path)
        self.assertEqual(restarted.read().state["plan_slots"][0]["status"], "unknown")
        with self.assertRaises(PublishError):
            self.call(store=restarted, slot=self.slot2, post=self.post2, attempt=uid())
        self.assertEqual(len(self.transport.calls), 1)

    def test_crash_and_confirmation_cas_failure_leave_reserved(self):
        class SimulatedCrash(BaseException):
            pass
        self.transport.value = SimulatedCrash()
        with self.assertRaises(SimulatedCrash):
            self.call()
        self.assertEqual(self.store.read().state["plan_slots"][0]["status"], "reserved")
        with self.assertRaises(PublishError):
            self.call(slot=self.slot2, post=self.post2, attempt=uid())
        self.assertEqual(len(self.transport.calls), 1)

    def test_confirmation_conflict_keeps_reserved_and_no_resend(self):
        real_cas = self.store.compare_and_swap
        def cas(expected, candidate):
            if candidate["journal"][-1]["action"] == "confirm":
                raise StateStoreError("confirmation conflict")
            return real_cas(expected, candidate)
        with patch.object(self.store, "compare_and_swap", side_effect=cas):
            with self.assertRaises(PublishError):
                self.call()
        self.assertEqual(self.store.read().state["plan_slots"][0]["status"], "reserved")
        with self.assertRaises(PublishError):
            self.call(store=LocalGitStateStore(self.store_path), attempt=uid())
        self.assertEqual(len(self.transport.calls), 1)

    def test_bad_receipt_clock_keeps_reserved(self):
        def before():
            self.now = BASE - timedelta(seconds=1)
        self.transport.before = before
        with self.assertRaises(PublishError):
            self.call()
        self.assertEqual(self.store.read().state["plan_slots"][0]["status"], "reserved")

    def test_rate_limit_global_cooldown_and_bounded_attempts(self):
        self.transport.value = reject(429, parameters={"retry_after": 60})
        outcome = self.call()
        self.assertEqual(outcome.reason, "rate_limited")
        self.assertEqual(outcome.retry_after_seconds, 60)
        with self.assertRaises(PublishError):
            self.call(attempt=uid())
        with self.assertRaises(PublishError):
            self.call(slot=self.slot2, post=self.post2, attempt=uid())
        for _ in range(2):
            self.now += timedelta(seconds=60)
            self.assertEqual(self.call(attempt=uid()).status, "rejected")
        self.now += timedelta(seconds=60)
        with self.assertRaises(PublishError):
            self.call(attempt=uid())
        self.assertEqual(len(self.transport.calls), 3)
        terminal = self.store.read().state["plan_slots"][0]
        self.assertEqual(len(terminal["attempts"]), 3)

    def test_rate_limit_retry_refuses_different_pinned_commit_or_digest(self):
        self.transport.value = reject(429, parameters={"retry_after": 60})
        self.assertEqual(self.call().status, "rejected")
        self.now += timedelta(seconds=60)
        with self.assertRaises(PublishError):
            self.call(attempt=uid(), commit="b" * 40)
        post = self.catalog["posts"][0]
        original = post["text"]
        post["text"] += " Новая редакция."
        with self.assertRaises(PublishError):
            self.call(attempt=uid())
        self.assertEqual(len(self.transport.calls), 1)
        post["text"] = original
        self.transport.value = response()
        self.assertEqual(self.call(attempt=uid()).status, "confirmed")
        self.assertEqual(len(self.transport.calls), 2)

    def test_auth_failure_durable_global_stop(self):
        self.transport.value = reject(401, "Unauthorized")
        self.assertEqual(self.call().reason, "auth_invalid")
        restarted = LocalGitStateStore(self.store_path)
        self.assertTrue(system_failure_blocked(restarted.read().state))
        with self.assertRaises(PublishError):
            self.call(store=restarted, slot=self.slot2, post=self.post2, attempt=uid())
        self.assertEqual(len(self.transport.calls), 1)

    def test_target_failure_durable_global_stop(self):
        self.transport.value = reject(400, "Bad Request: chat not found")
        self.assertEqual(self.call().reason, "target_invalid")
        self.assertTrue(system_failure_blocked(self.store.read().state))
        with self.assertRaises(PublishError):
            self.call(slot=self.slot2, post=self.post2, attempt=uid())
        self.assertEqual(len(self.transport.calls), 1)

    def test_media_rejection_quarantines_without_text_fallback(self):
        self.media(".jpg", "photo", b"\xff\xd8\xfffixture", text="Caption")
        self.transport.value = reject(400, "Bad Request: PHOTO_INVALID_DIMENSIONS")
        self.assertEqual(self.call().reason, "media_invalid")
        slot = self.store.read().state["plan_slots"][0]
        self.assertEqual(slot["status"], "quarantined")
        self.assertEqual(slot["attempts"][0]["reason"], "media_invalid")
        self.assertEqual(len(self.transport.calls), 1)
        self.assertTrue(self.transport.calls[0].url.endswith("/sendPhoto"))

    def test_generic_400_is_nonretryable(self):
        self.transport.value = reject(400, "Bad Request: fixture")
        self.assertEqual(self.call().reason, "permanent_rejected")
        with self.assertRaises(PublishError):
            self.call(attempt=uid())
        self.assertEqual(len(self.transport.calls), 1)


if __name__ == "__main__":
    unittest.main()
