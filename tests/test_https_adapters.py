"""TASK-008 wire tests; no connections, real credentials or external actions."""
import copy
import io
import json
import ssl
import unittest
from unittest.mock import patch

from telegram_bot import https_adapters as wire, remote_state as remote
from telegram_bot.telegram_client import HttpRequest, HttpResponse, TelegramClient
from telegram_bot.service import PublisherService, PublishError
from telegram_bot import content, state
from test_remote_state import FakeGraphQL, uid, ROOT
from datetime import datetime, timezone

TOKEN = "12345:" + "x" * 24
GITHUB = "github_pat_simulation_only_" + "x" * 24
URL = f"https://api.telegram.org/bot{TOKEN}/sendMessage"
READ = {"owner": remote.OWNER, "name": remote.REPO, "ref": remote.REF}


class Response:
    def __init__(self, status=200, raw=b'{"ok":true}', headers=None):
        self.status = status
        self.raw = io.BytesIO(raw)
        self.headers = {"Content-Length": str(len(raw))} if headers is None else headers

    def getheader(self, name):
        return self.headers.get(name)

    def read1(self, size):
        return self.raw.read(size)


class Factory:
    def __init__(self, response=None, fail=None):
        self.calls = []
        self.requests = []
        self.closed = 0
        self.response = response or Response()
        self.fail = fail

    def __call__(self, host, **kwargs):
        self.calls.append((host, kwargs))
        return self

    def request(self, method, path, **kwargs):
        self.requests.append((method, path, kwargs))
        if self.fail:
            raise self.fail

    def getresponse(self):
        return self.response

    def close(self):
        self.closed += 1


class WireTests(unittest.TestCase):
    def setUp(self):
        for target in ("socket.socket", "http.client.HTTPSConnection", "socket.create_connection"):
            guard = patch(target, side_effect=AssertionError("network forbidden"))
            guard.start()
            self.addCleanup(guard.stop)

    def transport(self, factory):
        return wire.TelegramHttpsTransport(factory=factory, offline_simulation=True)

    def github(self, factory):
        return wire.GitHubGraphQLExecutor(token=GITHUB, factory=factory, offline_simulation=True)

    def request(self, url=URL, content_type="application/json", body=b"{}", method="POST"):
        return HttpRequest(url, content_type, body, method)

    def test_explicit_simulation_required(self):
        factory = Factory()
        with self.assertRaises(wire.WireError):
            wire.TelegramHttpsTransport(factory=factory)
        with self.assertRaises(wire.WireError):
            wire.GitHubGraphQLExecutor(token=GITHUB, factory=factory)
        self.assertEqual(factory.calls, [])

    def test_telegram_one_request_with_verified_tls(self):
        factory = Factory()
        adapter = self.transport(factory)
        self.assertEqual(adapter.send(self.request()), HttpResponse(200, b'{"ok":true}'))
        self.assertEqual(len(factory.calls), 1)
        host, kwargs = factory.calls[0]
        self.assertEqual(host, "api.telegram.org")
        self.assertEqual(kwargs["port"], 443)
        self.assertTrue(kwargs["context"].check_hostname)
        self.assertEqual(kwargs["context"].verify_mode, ssl.CERT_REQUIRED)
        self.assertGreater(kwargs["timeout"], 0)
        method, path, params = factory.requests[0]
        self.assertEqual((method, path, params["body"]), ("POST", f"/bot{TOKEN}/sendMessage", b"{}"))
        self.assertEqual(params["headers"]["Connection"], "close")
        self.assertEqual(params["headers"]["Accept-Encoding"], "identity")
        self.assertEqual(factory.closed, 1)
        self.assertNotIn(TOKEN, repr(adapter))

    def test_only_exact_endpoints_and_methods(self):
        factory = Factory()
        adapter = self.transport(factory)
        for url in (URL.replace("https:", "http:"), URL.replace(".org", ".org.evil"),
                    URL.replace(".org", ".org:443"), URL + "?x=1", URL + "\n",
                    URL.replace("sendMessage", "deleteMessage"), URL.replace("api.telegram.org", "x@api.telegram.org")):
            with self.subTest(case=url.split("/")[-1][:15]), self.assertRaises(wire.WireError):
                adapter.send(self.request(url=url))
        for req in (self.request(method="GET"), self.request(content_type="application/json\r\nX: bad"),
                    self.request(body=b"x" * 1_000_001), self.request(body=b""),
                    self.request(url=URL.replace("sendMessage", "sendPhoto"))):
            with self.assertRaises(wire.WireError):
                adapter.send(req)
        self.assertEqual(factory.calls, [])

    def test_media_and_legacy_animation(self):
        for method in ("sendPhoto", "sendVideo", "sendAnimation"):
            factory = Factory()
            adapter = self.transport(factory)
            request = self.request(URL.replace("sendMessage", method),
                                   "multipart/form-data; boundary=tg-" + "0" * 48 + "-0")
            self.assertEqual(adapter.send(request).status, 200)
            self.assertEqual(len(factory.requests), 1)

    def test_regular_photo_deadline_only_and_no_retry(self):
        for method,expected in (("sendPhoto",60),("sendMessage",20),("sendVideo",20),("sendAnimation",20)):
            factory=Factory(fail=TimeoutError())
            adapter=wire.TelegramHttpsTransport(factory=factory,offline_simulation=True,regular_photo_timeout=True)
            req=self.request(URL.replace("sendMessage",method),
                             "application/json" if method=="sendMessage" else "multipart/form-data; boundary=tg-"+"0"*48+"-0")
            with self.assertRaises(TimeoutError):adapter.send(req)
            self.assertEqual(len(factory.requests),1)
            self.assertGreater(factory.calls[0][1]["timeout"],expected-1)
            self.assertLessEqual(factory.calls[0][1]["timeout"],expected)

    def test_error_status_retained_for_classifier(self):
        for status in (400, 401, 403, 429, 500):
            factory = Factory(Response(status, b'{"ok":false}'))
            self.assertEqual(self.transport(factory).send(self.request()).status, status)
            self.assertEqual(len(factory.requests), 1)

    def test_no_redirect_or_retry_and_sanitized_timeout_or_exception(self):
        for response, fail, error in ((Response(302, headers={"Location": URL}), None, wire.WireError),
                                      (None, TimeoutError(TOKEN), TimeoutError),
                                      (None, OSError(TOKEN), wire.WireError)):
            factory = Factory(response, fail)
            with self.assertRaises(error) as raised:
                self.transport(factory).send(self.request())
            self.assertNotIn(TOKEN, str(raised.exception))
            self.assertEqual(len(factory.calls), 1)
            self.assertEqual(len(factory.requests), 1)
            self.assertEqual(factory.closed, 1)

    def test_invalid_framing_or_oversized_response(self):
        for raw, headers in ((b"x", {"Content-Length": "2"}), (b"x", {"Content-Length": "1, 1"}),
                             (b"x", {"Content-Length": "-1"}), (b"x", {"Content-Length": "1000001"}),
                             (b"x", {"Content-Encoding": "gzip"}), (b"x", {"Transfer-Encoding": "gzip"}),
                             (b"x", {"Transfer-Encoding": "chunked", "Content-Length": "1"}),
                             (b"x" * 1_000_001, {}), (b"", {})):
            factory = Factory(Response(raw=raw, headers=headers))
            with self.assertRaises(wire.WireError):
                self.transport(factory).send(self.request())
            self.assertEqual(len(factory.requests), 1)

    def test_graphql_exact_target_auth_json(self):
        factory = Factory(Response(raw=b'{"data":{"repository":null}}'))
        adapter = self.github(factory)
        self.assertEqual(adapter.execute(remote.READ_QUERY, READ), {"data": {"repository": None}})
        self.assertEqual(len(factory.requests), 1)
        self.assertEqual(factory.calls[0][0], "api.github.com")
        method, path, request = factory.requests[0]
        self.assertEqual((method, path), ("POST", "/graphql"))
        self.assertEqual(request["headers"]["Authorization"], "Bearer " + GITHUB)
        self.assertEqual(json.loads(request["body"]), {"query": remote.READ_QUERY, "variables": READ})
        self.assertNotIn(GITHUB, repr(adapter))

    def test_graphql_reject_other_query_ref_repo_or_mutation(self):
        factory = Factory()
        adapter = self.github(factory)
        for query, values in ((remote.READ_QUERY, {**READ, "ref": "refs/heads/main"}),
                              (remote.READ_QUERY, {**READ, "name": "other"}),
                              ("mutation { deleteRef }", {}), (remote.CAS_MUTATION, {})):
            with self.assertRaises(wire.WireError):
                adapter.execute(query, values)
        self.assertEqual(factory.calls, [])

    def test_graphql_invalid_response_fails_closed(self):
        for status, raw in ((401, b'{"data":{}}'), (200, b'{"data":{},"data":{}}'),
                            (200, b"[]"), (200, b'{"data":NaN}'), (200, b"\xff")):
            factory = Factory(Response(status, raw))
            with self.assertRaises(wire.WireError):
                self.github(factory).execute(remote.READ_QUERY, READ)
            self.assertEqual(len(factory.requests), 1)

    def test_graphql_wire_and_state_store_cas_roundtrip(self):
        genesis = state.initial_state(uid())
        fake = FakeGraphQL(genesis)

        class GraphFactory(Factory):
            def request(self, method, path, **kwargs):
                super().request(method, path, **kwargs)
                obj = json.loads(kwargs["body"])
                self.response = Response(raw=json.dumps(fake.execute(obj["query"], obj["variables"])).encode())

        factory = GraphFactory()
        executor = self.github(factory)
        store = remote.RemoteGitStateStore(execute=executor.execute, offline_simulation=True)
        snapshot = store.read()
        candidate = state.plan_slot(snapshot.state, slot_id=uid(), run_id=uid(),
                                    planned_at="2026-12-22T02:00:00Z", at="2026-12-22T01:00:00Z")
        result = store.compare_and_swap(snapshot.sha, candidate)
        self.assertEqual(result.state, candidate)
        self.assertEqual(len(factory.calls), 4)
        mutation = next(values for query, values in fake.calls if query == remote.CAS_MUTATION)
        for key, value in (("branch", {"repositoryNameWithOwner": remote.REPOSITORY, "branchName": "main"}),
                           ("fileChanges", {"additions": [{"path":"other.json","contents":"e30="}]}),
                           ("message", {"headline":"other"}), ("expectedHeadOid", "0"*40)):
            bad = copy.deepcopy(mutation)
            bad["input"][key] = value
            with self.assertRaises(wire.WireError):
                executor.execute(remote.CAS_MUTATION, bad)
        self.assertEqual(len(factory.calls), 4)

    def test_both_wires_reservation_before_telegram_and_unknown_no_resend(self):
        genesis = state.initial_state(uid())
        slot, attempt, run = uid(), uid(), uid()
        fake = FakeGraphQL(genesis)
        fake.advance(state.plan_slot(genesis, slot_id=slot, run_id=run,
                                      planned_at="2026-12-22T02:00:00Z", at="2026-12-22T01:00:00Z"))
        class GraphFactory(Factory):
            def request(self, method, path, **kwargs):
                super().request(method, path, **kwargs)
                obj = json.loads(kwargs["body"])
                self.response = Response(raw=json.dumps(fake.execute(obj["query"], obj["variables"])).encode())
        graph_factory = GraphFactory()
        executor = self.github(graph_factory)
        store = remote.RemoteGitStateStore(execute=executor.execute, offline_simulation=True)
        test = self
        class TelegramFactory(Factory):
            def request(self, method, path, **kwargs):
                super().request(method, path, **kwargs)
                test.assertEqual(store.read().state["plan_slots"][0]["status"], "reserved")
                raise TimeoutError("synthetic transport loss")
        tg = TelegramFactory()
        publisher = PublisherService(store=store, client=TelegramClient(token=TOKEN, target=-123456,
                                     transport=self.transport(tg)),
                                     clock=lambda: datetime(2026,12,22,2,0,tzinfo=timezone.utc))
        catalog = content.load_catalog(ROOT / "content/posts.json", ROOT)
        kwargs = dict(slot_id=slot, attempt_id=attempt, post_id=catalog["posts"][0]["id"],
                      content_commit="a"*40, run_id=run, cta_planned=False)
        outcome = publisher.send_once(catalog, ROOT, **kwargs)
        self.assertEqual(outcome.status, "unknown")
        self.assertEqual(outcome.reason, "timeout")
        self.assertEqual(store.read().state["plan_slots"][0]["status"], "unknown")
        with self.assertRaises(PublishError):
            publisher.send_once(catalog, ROOT, **kwargs)
        self.assertEqual(len(tg.requests), 1)

    def test_graphql_accepts_new_stateless_installation_token(self):
        token = "ghs_12345_" + "fixture-header." + "x-"*900 + ".fixture_signature"
        factory = Factory(Response(raw=b'{"data":{"repository":null}}'))
        adapter = wire.GitHubGraphQLExecutor(token=token, factory=factory, offline_simulation=True)
        self.assertEqual(adapter.execute(remote.READ_QUERY, READ), {"data":{"repository":None}})
        self.assertEqual(factory.requests[0][2]["headers"]["Authorization"], "Bearer "+token)
        self.assertNotIn(token, repr(adapter))

    def test_graphql_rejects_bad_credentials(self):
        factory = Factory()
        for token in ("bad", GITHUB + "\r\n", GITHUB + " ", GITHUB + "\t",
                      GITHUB + "é", "x"*8193, GITHUB+"=x", GITHUB+"\x00"):
            with self.assertRaises(wire.WireError):
                wire.GitHubGraphQLExecutor(token=token, factory=factory, offline_simulation=True)
        self.assertEqual(factory.calls, [])


if __name__ == "__main__":
    unittest.main()
