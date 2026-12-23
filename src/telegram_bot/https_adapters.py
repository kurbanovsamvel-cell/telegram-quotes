"""TASK-008: fixed-endpoint HTTPS wire, explicitly injected offline simulation.

No factory is supplied by this module; DEV composition must use a fake.
Production binding, credentials, permissions and activation require RELEASE.
"""
from __future__ import annotations

import base64
import http.client
import json
import re
import ssl
import time
from typing import Callable

from . import content, remote_state, remote_sharded_trial, github_trial_witness, telegram_client
from .state import decode_state, encode_state
from .state_store import SHA, ZERO_SHA

_TELEGRAM_PATH = re.compile(
    r"https://api\.telegram\.org(/bot[1-9][0-9]{0,19}:[A-Za-z0-9_-]{20,128}/"
    r"(sendMessage|sendPhoto|sendAnimation|sendVideo))", re.ASCII)
_MULTIPART = re.compile(r"multipart/form-data; boundary=tg-[0-9a-f]{48}-[0-9]{1,10}", re.ASCII)
# GitHub installation credentials are opaque bearer tokens. Since April 2026
# GitHub also issues ghs_APPID_JWT tokens with periods, hyphens and variable
# length. Validate header safety (RFC 6750 b64token), not a legacy token shape.
_GITHUB_TOKEN = re.compile(r"[A-Za-z0-9._~+/-]{20,8192}={0,2}", re.ASCII)
_TIMEOUT = 20.0


class WireError(ValueError):
    """Fixed safe diagnostic; never expose URLs, credentials or response data."""


class _Wire:
    def __init__(self, *, factory: Callable, offline_simulation: bool, live_release: bool = False):
        if not ((offline_simulation is True and live_release is False and callable(factory)) or
                (offline_simulation is False and live_release is True and factory is http.client.HTTPSConnection)):
            raise WireError("explicit simulation factory required")
        self._factory = factory

    def __repr__(self):
        return "HTTPSWire(<redacted>)"

    def _post(self, host, path, headers, body, max_response, *, timeout=_TIMEOUT):
        conn = None
        deadline = time.monotonic() + timeout

        def remaining():
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("request timeout")
            return left

        def limit_socket():
            left = remaining()
            sock = getattr(conn, "sock", None)
            if sock is not None:
                sock.settimeout(left)
            return left

        try:
            if host not in ("api.telegram.org", "api.github.com"):
                raise WireError("unapproved endpoint")
            # Explicit context avoids SSLKEYLOGFILE auto-enabling TLS key logs.
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.load_default_certs(ssl.Purpose.SERVER_AUTH)
            if not context.check_hostname or context.verify_mode != ssl.CERT_REQUIRED:
                raise WireError("invalid TLS context")
            conn = self._factory(host, port=443, timeout=remaining(), context=context)
            # Do not enable HTTP debugging, redirects, proxy, cookie or retry machinery.
            conn.request("POST", path, body=body,
                         headers={**headers, "Connection": "close", "Accept-Encoding": "identity",
                                  "User-Agent": "telegram-quotes-task008"})
            limit_socket()
            response = conn.getresponse()
            limit_socket()
            status = response.status
            if type(status) is not int or not 200 <= status <= 599 or 300 <= status <= 399:
                raise WireError("unaccepted HTTP status")
            encoding = response.getheader("Content-Encoding")
            if encoding is not None and encoding.strip().lower() != "identity":
                raise WireError("unsupported response encoding")
            length = response.getheader("Content-Length")
            transfer = response.getheader("Transfer-Encoding")
            if transfer is not None and (transfer.strip().lower() != "chunked" or length is not None):
                raise WireError("invalid HTTP framing")
            expected = None
            if length is not None:
                if not re.fullmatch(r"[0-9]{1,10}", length.strip(), re.ASCII):
                    raise WireError("invalid response length")
                expected = int(length)
                if not 0 < expected <= max_response:
                    raise WireError("invalid response length")
            chunks = bytearray()
            while True:
                limit_socket()
                chunk = response.read1(min(65536, max_response + 1 - len(chunks)))
                if type(chunk) is not bytes:
                    raise WireError("invalid response body")
                if not chunk:
                    break
                chunks.extend(chunk)
                if len(chunks) > max_response:
                    raise WireError("response too large")
            remaining()
            if not chunks or expected is not None and len(chunks) != expected:
                raise WireError("truncated or empty response")
            return status, bytes(chunks)
        except TimeoutError:
            raise TimeoutError("HTTPS request timeout") from None
        except Exception:
            raise WireError("HTTPS exchange not verified") from None
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass


class TelegramHttpsTransport:
    """Transport for existing TelegramClient; supports legacy animation too."""
    def __init__(self, *, factory: Callable, offline_simulation: bool = False, live_release: bool = False,
                 regular_photo_timeout=False):
        if type(regular_photo_timeout) is not bool:
            raise WireError("invalid photo deadline policy")
        self._regular_photo_timeout=regular_photo_timeout
        self._wire = _Wire(factory=factory, offline_simulation=offline_simulation, live_release=live_release)

    def __repr__(self):
        return "TelegramHttpsTransport(<redacted>)"

    def send(self, request: telegram_client.HttpRequest) -> telegram_client.HttpResponse:
        if (type(request) is not telegram_client.HttpRequest or request.method != "POST"
                or type(request.url) is not str or type(request.content_type) is not str
                or type(request.body) is not bytes or not request.body):
            raise WireError("invalid request")
        match = _TELEGRAM_PATH.fullmatch(request.url)
        if match is None:
            raise WireError("unapproved Telegram endpoint")
        path, method = match.groups()
        if method == "sendMessage":
            if request.content_type != "application/json" or len(request.body) > 1_000_000:
                raise WireError("invalid text request")
        elif (not _MULTIPART.fullmatch(request.content_type)
              or len(request.body) > (11_000_000 if method == "sendPhoto" else 51_000_000)):
            raise WireError("invalid media request")
        status, body = self._wire._post("api.telegram.org", path,
                                       {"Content-Type": request.content_type, "Accept": "application/json"},
                                       request.body, 1_000_000,
                                       **({"timeout":60.0} if method=="sendPhoto" and self._regular_photo_timeout else {}))
        return telegram_client.HttpResponse(status, body)


def _allowed_graphql(query, variables):
    """Defense in depth: no arbitrary query, target, mutation or file path."""
    if query in (github_trial_witness.READ, github_trial_witness.CAS):
        return github_trial_witness.allowed(query, variables)
    if query in (remote_sharded_trial.READ, remote_sharded_trial.CAS):
        return remote_sharded_trial.allowed(query, variables)
    if query == remote_state.READ_QUERY:
        return variables == {"owner": remote_state.OWNER, "name": remote_state.REPO,
                             "ref": remote_state.REF}
    if query != remote_state.CAS_MUTATION or set(variables) != {"input"}:
        return False
    try:
        value = variables["input"]
        if type(value) is not dict or set(value) != {"branch", "expectedHeadOid", "message", "fileChanges"}:
            return False
        sha = value["expectedHeadOid"]
        if (type(sha) is not str or not SHA.fullmatch(sha) or sha == ZERO_SHA
                or value["branch"] != {"repositoryNameWithOwner": remote_state.REPOSITORY,
                                       "branchName": remote_state.BRANCH}
                or value["message"] != {"headline": remote_state.COMMIT_HEADLINE}):
            return False
        changes = value["fileChanges"]
        additions = changes["additions"]
        if set(changes) != {"additions"} or type(additions) is not list or len(additions) != 1:
            return False
        addition = additions[0]
        if set(addition) != {"path", "contents"} or addition["path"] != remote_state.STATE_PATH:
            return False
        encoded = addition["contents"]
        if type(encoded) is not str or not 0 < len(encoded) <= 4 * ((remote_state.MAX_STATE_BYTES + 2) // 3):
            return False
        raw = base64.b64decode(encoded, validate=True)
        return (0 < len(raw) <= remote_state.MAX_STATE_BYTES
                and base64.b64encode(raw).decode("ascii") == encoded
                and encode_state(decode_state(raw)) == raw)
    except Exception:
        return False


class GitHubGraphQLExecutor:
    """Fixed repository/state queries only; no general-purpose GitHub client."""
    def __init__(self, *, token: str, factory: Callable, offline_simulation: bool = False, live_release: bool = False):
        if type(token) is not str or not _GITHUB_TOKEN.fullmatch(token):
            raise WireError("invalid GitHub credential configuration")
        self._wire = _Wire(factory=factory, offline_simulation=offline_simulation, live_release=live_release)
        self._token = token

    def __repr__(self):
        return "GitHubGraphQLExecutor(<redacted>)"

    def execute(self, query: str, variables: dict) -> dict:
        if type(query) is not str or not 0 < len(query) <= 16_384 or type(variables) is not dict:
            raise WireError("invalid GraphQL request")
        if not _allowed_graphql(query, variables):
            raise WireError("unapproved GraphQL operation")
        try:
            body = json.dumps({"query": query, "variables": variables}, ensure_ascii=False,
                              separators=(",", ":"), allow_nan=False).encode("utf-8")
            if len(body) > 2_000_000:
                raise WireError("GraphQL request too large")
            status, data = self._wire._post("api.github.com", "/graphql",
                                           {"Authorization": "Bearer " + self._token,
                                            "Content-Type": "application/json",
                                            "Accept": "application/json"}, body, 8_000_000)
            if status != 200:
                raise WireError("unexpected GraphQL HTTP status")
            parsed = content.parse_json(data)
            if type(parsed) is not dict:
                raise WireError("invalid GraphQL response")
            return parsed
        except TimeoutError:
            raise TimeoutError("GraphQL request timeout") from None
        except Exception:
            raise WireError("GraphQL exchange not verified") from None
