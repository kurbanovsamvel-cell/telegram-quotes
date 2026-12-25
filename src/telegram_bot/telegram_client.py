"""TASK-003: one-request Bot API adapter; injected transport ONLY, no network code."""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import stat
from typing import Protocol

from . import content

API_HOST = "https://api.telegram.org"
METHODS = {"text": "sendMessage", "photo": "sendPhoto",
           "animation": "sendAnimation", "video": "sendVideo"}
MIME = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
        ".webp": "image/webp", ".gif": "image/gif", ".mp4": "video/mp4"}
CTA_TEXT = "📌 Подписывайся на канал: https://t.me/psy_support_office"
# Fixed, owner-specified links. No caller-supplied URL or HTML parse mode.
FOOTER_LINKS = (
    ("Ссылка на канал", "https://t.me/psy_support_office"),
    ("Сайт автора канала", "https://gestalt-online.ru/"),
)
FOOTER_TEXT = " | ".join(label for label, _ in FOOTER_LINKS)
SHORT_FOOTER_LINKS = (FOOTER_LINKS[0], ("Сайт автора", FOOTER_LINKS[1][1]))
SHORT_FOOTER_TEXT = " | ".join(label for label, _ in SHORT_FOOTER_LINKS)
_LINK = re.compile(r"(?:https?://|www\.|(?:t|telegram)\.me/|tg://)", re.I)
_TOKEN = re.compile(r"[1-9][0-9]{0,19}:[A-Za-z0-9_-]{20,128}", re.ASCII)
_USERNAME = re.compile(r"@[A-Za-z][A-Za-z0-9_]{4,31}", re.ASCII)
_NUMERIC = re.compile(r"-?[1-9][0-9]{0,15}", re.ASCII)
_MAX_RESPONSE = 1_000_000
_MAX_RETRY_SECONDS = 2**31 - 1


class ClientError(ValueError):
    """Fixed diagnostic only; no request, target, token, or response data."""


@dataclass(frozen=True, repr=False)
class HttpRequest:
    """Sensitive transport boundary. Implementations MUST NOT log its fields."""
    url: str
    content_type: str
    body: bytes
    method: str = "POST"

    def __repr__(self):
        return "HttpRequest(<redacted>)"


@dataclass(frozen=True, repr=False)
class HttpResponse:
    status: int
    body: bytes

    def __repr__(self):
        return "HttpResponse(<redacted>)"


class Transport(Protocol):
    def send(self, request: HttpRequest) -> HttpResponse:
        """One request only; never retry or redirect. Real transport not supplied."""
        ...


@dataclass(frozen=True, repr=False)
class PreparedPost:
    method: str
    content_type: str
    body: bytes
    post_id: str
    digest: str
    media_sha256: str | None
    payload_digest: str
    cta_planned: bool
    _binding: object = field(compare=False)

    def __repr__(self):
        return "PreparedPost(<redacted>)"


@dataclass(frozen=True)
class Outcome:
    status: str
    reason: str | None = None
    message_id: int | None = None
    retry_after_seconds: int | None = None


def _target(value):
    if type(value) is int:
        value = str(value)
    if not isinstance(value, str):
        raise ClientError("invalid target configuration")
    if _NUMERIC.fullmatch(value) and abs(int(value)) < 2**52:
        return int(value)
    if _USERNAME.fullmatch(value):
        return value
    raise ClientError("invalid target configuration")


def _media_bytes(post, root):
    """Read bounded bytes from contained local file, recheck actual signature.

    The caller must supply an immutable and verified checkout. This is not a
    sandbox against privileged concurrent filesystem mutation.
    """
    path = post["media"]
    suffix = PurePosixPath(path).suffix.lower()
    content.validate_media(path, post["type"], root, "media")
    root = Path(root).resolve(strict=True)
    images = root / "images"
    target = (root / path).resolve(strict=True)
    if images.is_symlink() or not target.is_relative_to(images):
        raise ClientError("invalid local media")
    limit = content.MEDIA_LIMIT[post["type"]]
    with target.open("rb") as handle:
        import os
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= limit:
            raise ClientError("invalid local media")
        data = handle.read(limit + 1)
    if (len(data) != info.st_size or not 0 < len(data) <= limit
            or not content._signature_ok(suffix, data[:16], len(data))):
        raise ClientError("invalid local media")
    return suffix, data


def _multipart(target, caption, field_name, suffix, data, *, caption_entities=()):
    fields = [("chat_id", str(target).encode("utf-8"))]
    if caption:
        fields.append(("caption", caption.encode("utf-8")))
    if caption_entities:
        fields.append(("caption_entities", json.dumps(caption_entities, ensure_ascii=False,
            separators=(",", ":"), allow_nan=False).encode("utf-8")))
    # Deterministic harmless ASCII boundary; reject any collision with parts.
    digest = hashlib.sha256(data).hexdigest()
    counter = 0
    while True:
        boundary = f"tg-{digest[:48]}-{counter}".encode("ascii")
        if boundary not in data and all(boundary not in value for _, value in fields):
            break
        counter += 1
    parts = []
    for key, value in fields:
        parts.append(b"--" + boundary + b"\r\n" +
                     f'Content-Disposition: form-data; name="{key}"\r\n\r\n'.encode("ascii")
                     + value + b"\r\n")
    parts.append(b"--" + boundary + b"\r\n" +
                 (f'Content-Disposition: form-data; name="{field_name}"; '
                  f'filename="media{suffix}"\r\nContent-Type: {MIME[suffix]}\r\n\r\n').encode("ascii")
                 + data + b"\r\n")
    parts.append(b"--" + boundary + b"--\r\n")
    return "multipart/form-data; boundary=" + boundary.decode("ascii"), b"".join(parts)


@dataclass(frozen=True, repr=False)
class Publication:
    """Target-independent exact payload, with bytes bound to the digest."""
    method: str
    kind: str
    text: str
    suffix: str | None
    data: bytes | None
    post_id: str
    digest: str
    media_sha256: str | None
    payload_digest: str
    cta_planned: bool
    entities: tuple = ()
    disable_preview: bool = False

    def __repr__(self):
        return "Publication(<redacted>)"


def _footer_payload(kind, text, *, short_footer=False):
    """Telegram text_link entities use UTF-16 code-unit offsets.

    Preserve raw quote text literally (no HTML or Markdown parser). An image
    must have no quote caption; its selected CTA is exactly the two links.
    """
    if kind not in ("text","photo") or kind=="photo" and text:
        raise ClientError("invalid footer payload")
    if FOOTER_TEXT in text or (short_footer and SHORT_FOOTER_TEXT in text):
        raise ClientError("duplicate footer text")
    prefix=text+"\n\n" if kind=="text" else ""
    offset=content.utf16_units(prefix)
    entities=[]
    links=SHORT_FOOTER_LINKS if short_footer else FOOTER_LINKS
    footer=SHORT_FOOTER_TEXT if short_footer else FOOTER_TEXT
    for label,url in links:
        length=content.utf16_units(label)
        entities.append({"type":"text_link","offset":offset,"length":length,"url":url})
        offset+=length+content.utf16_units(" | ")
    return prefix+footer,tuple(entities)


def prepare_publication(catalog: dict, repo_root: Path, *, post_id: str,
                        cta_planned: bool, footer_mode: bool=False, short_footer: bool=False) -> Publication:
    """Pure local payload preflight: no client, secrets, or transport needed."""
    try:
        if (type(cta_planned) is not bool or type(footer_mode) is not bool
                or type(short_footer) is not bool or (short_footer and not footer_mode)):
            raise ClientError("CTA requires an explicit plan decision")
        content.validate_catalog(catalog, repo_root)
        post = next((p for p in catalog["posts"]
                     if p["id"] == post_id and p["status"] == "approved"), None)
        if post is None:
            raise ClientError("post not approved")
        kind = post["type"]
        text = content.render_text(post)
        limit = content.TEXT_LIMIT if kind == "text" else content.CAPTION_LIMIT
        if content.utf16_units(text) > limit:
            raise ClientError("rendered text exceeds limit")
        entities=()
        disable_preview=False
        if footer_mode and cta_planned:
            text,entities=_footer_payload(kind,text,short_footer=short_footer)
            disable_preview=kind=="text"
            if content.utf16_units(text)>limit:
                raise ClientError("exact footer exceeds payload limit")
        elif cta_planned and post["text"] and post["cta_policy"] == "inherit" and not _LINK.search(text):
            extended = text + "\n\n" + CTA_TEXT
            if content.utf16_units(extended) <= limit:
                text = extended
        suffix, data, media_sha = None, None, None
        if kind == "text":
            if not text.strip():
                raise ClientError("empty text")
        else:
            suffix, data = _media_bytes(post, repo_root)
            media_sha = hashlib.sha256(data).hexdigest()
        # Hash semantic bytes of exact rendered request without chat_id/token;
        # multipart framing is not semantic and would encode the target.
        semantic={"method": METHODS[kind], "text": text,
                  "media_sha256": media_sha, "cta_planned": cta_planned, "suffix": suffix}
        # Only selected new footers add fields to the semantic digest. Legacy
        # and unselected requests preserve their exact original hashes/bytes.
        if entities:
            semantic["entities" if kind=="text" else "caption_entities"]=entities
            if disable_preview: semantic["link_preview_options"]={"is_disabled":True}
        canonical=json.dumps(semantic,ensure_ascii=False,sort_keys=True,
                             separators=(",", ":"),allow_nan=False).encode("utf-8")
        return Publication(METHODS[kind], kind, text, suffix, data, post_id,
                           content.content_digest(post), media_sha,
                           hashlib.sha256(canonical).hexdigest(), cta_planned,entities,disable_preview)
    except Exception:
        raise ClientError("post preparation failed") from None


class TelegramClient:
    """Explicit credentials and injected transport; no environment or IO on init."""

    def __init__(self, *, token: str, target: str | int, transport: Transport):
        if not isinstance(token, str) or not _TOKEN.fullmatch(token):
            raise ClientError("invalid token configuration")
        self._target = _target(target)
        if not callable(getattr(transport, "send", None)):
            raise ClientError("invalid transport configuration")
        self._token = token
        self._transport = transport
        self._binding = object()

    def __repr__(self):
        return "TelegramClient(<redacted>)"

    def prepare(self, catalog: dict, repo_root: Path, *, post_id: str,
                cta_planned: bool, footer_mode: bool=False, short_footer: bool=False) -> PreparedPost:
        """Prepare exact immutable request body before reservation; no transport."""
        try:
            publication = prepare_publication(catalog, repo_root, post_id=post_id,
                                              cta_planned=cta_planned,footer_mode=footer_mode,short_footer=short_footer)
            if publication.kind == "text":
                content_type = "application/json"
                payload={"chat_id":self._target,"text":publication.text}
                if publication.entities: payload["entities"]=publication.entities
                if publication.disable_preview: payload["link_preview_options"]={"is_disabled":True}
                body=json.dumps(payload,ensure_ascii=False,separators=(",", ":"),allow_nan=False).encode("utf-8")
            else:
                content_type, body = _multipart(self._target, publication.text, publication.kind,
                                                publication.suffix, publication.data,
                                                caption_entities=publication.entities)
            return PreparedPost(publication.method, content_type, body, publication.post_id,
                                publication.digest, publication.media_sha256,
                                publication.payload_digest, publication.cta_planned, self._binding)
        except Exception:
            raise ClientError("post preparation failed") from None

    def send(self, prepared: PreparedPost) -> Outcome:
        """Exactly one transport invocation; service must durably reserve first."""
        if (type(prepared) is not PreparedPost or prepared._binding is not self._binding
                or prepared.method not in METHODS.values()):
            raise ClientError("invalid prepared request")
        request = HttpRequest(f"{API_HOST}/bot{self._token}/{prepared.method}",
                              prepared.content_type, prepared.body)
        try:
            response = self._transport.send(request)
        except TimeoutError:
            return Outcome("unknown", "timeout")
        except ConnectionError:
            return Outcome("unknown", "connection_lost")
        except Exception:
            return Outcome("unknown", "ambiguous_response")
        return self._classify(response, prepared.method)

    def _chat_matches(self, chat):
        if not isinstance(chat, dict) or type(chat.get("id")) is not int:
            return False
        if not 0 < abs(chat["id"]) < 2**52:
            return False
        if type(self._target) is int:
            return chat["id"] == self._target
        username = chat.get("username")
        return (isinstance(username, str) and
                self._target[1:].casefold() == username.casefold())

    def _classify(self, response, method):
        unknown = Outcome("unknown", "ambiguous_response")
        try:
            if (type(response) is not HttpResponse or type(response.status) is not int
                    or type(response.body) is not bytes
                    or not 0 < len(response.body) <= _MAX_RESPONSE):
                return unknown
            data = content.parse_json(response.body)
            if type(data) is not dict:
                return unknown
            if (response.status == 200 and data.get("ok") is True
                    and "error_code" not in data):
                result = data.get("result")
                if not isinstance(result, dict):
                    return unknown
                message_id = result.get("message_id")
                if (type(message_id) is int and 0 < message_id <= 2**63 - 1
                        and self._chat_matches(result.get("chat"))):
                    return Outcome("confirmed", message_id=message_id)
                return unknown
            if (response.status not in (400, 401, 403, 429)
                    or data.get("ok") is not False or type(data.get("error_code")) is not int
                    or data["error_code"] != response.status or "result" in data
                    or not isinstance(data.get("description"), str) or not data["description"].strip()):
                return unknown
            # 429 is safe to retry only with well-formed explicit retry_after.
            if response.status == 429:
                params = data.get("parameters")
                seconds = params.get("retry_after") if isinstance(params, dict) else None
                if type(seconds) is int and 0 < seconds <= _MAX_RETRY_SECONDS:
                    return Outcome("rejected", "rate_limited", retry_after_seconds=seconds)
                return unknown
            if response.status in (401, 403):
                return Outcome("rejected", "auth_invalid")
            description = data["description"].casefold()
            if any(part in description for part in (
                    "chat not found", "chat_id is empty", "chat_id_invalid", "chat id is empty",
                    "chat_id is invalid", "chat id invalid", "bot is not a member",
                    "not enough rights", "have no rights", "bot was kicked",
                    "channel_private", "peer_id_invalid", "group chat was upgraded")):
                return Outcome("rejected", "target_invalid")
            if method != "sendMessage" and any(part in description for part in (
                    "file is too big", "file too big", "wrong file", "photo_invalid",
                    "image_process_failed", "photo_invalid_dimensions", "file_parts_invalid",
                    "failed to process", "invalid file", "media_empty", "video_content_type_invalid")):
                return Outcome("rejected", "media_invalid")
            return Outcome("rejected", "permanent_rejected")
        except Exception:
            return unknown
