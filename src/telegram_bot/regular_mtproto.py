"""TASK-037: explicit alternative regular publisher; no user account or state changes.

The existing semantic Publication digest, reservation and confirmation protocol
remain authoritative. A live backend is constructed only by the guarded main
entrypoint. Importing/preparing this module never contacts Telegram.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import http.client
import io
import json
import logging
from pathlib import Path
import re

from . import content, https_adapters
from .telegram_client import (
    ClientError, FOOTER_LINKS, Outcome, Publication, _TOKEN, _target,
    prepare_publication,
)

CHANNEL = "psy_support_office"
BOT_USERNAME = "kabinet_podderzhki_bot"
MAX_ID = 2**63 - 1
PRECHECK_TIMEOUT = 60
TEXT_TIMEOUT = 30
PHOTO_TIMEOUT = 60


def transport_mode(env):
    mode = env.get("REG_TRANSPORT", "") or "bot-api"
    if mode not in {"bot-api", "mtproto"}:
        raise ClientError("invalid regular transport; HOLD")
    return mode


def _check(condition):
    if not condition:
        raise ClientError("MTProto target or identity not verified; HOLD")


def _account_names(value):
    names = {u.username.casefold() for u in getattr(value, "usernames", None) or []
             if getattr(u, "active", False) and isinstance(getattr(u, "username", None), str)}
    if isinstance(getattr(value, "username", None), str) and value.username:
        names.add(value.username.casefold())
    return names


def verify_identity(me, identity, token):
    """Independently verify identity even if MTProto legacy username is absent."""
    _check(isinstance(identity, dict) and identity.get("is_bot") is True
           and type(identity.get("id")) is int and identity["id"] > 0
           and isinstance(identity.get("username"), str)
           and identity["username"].casefold() == BOT_USERNAME
           and getattr(me, "bot", False) is True and type(getattr(me, "id", None)) is int
           and me.id == identity["id"] == int(token.split(":", 1)[0]))
    names = _account_names(me)
    _check(not names or BOT_USERNAME in names)


def verify_botapi_chat(chat, target):
    _check(isinstance(chat, dict) and chat.get("type") == "channel"
           and isinstance(chat.get("username"), str)
           and chat["username"].casefold() == CHANNEL
           and type(chat.get("id")) is int and -2**52 < chat["id"] < -10**12
           and (chat["id"] == target if type(target) is int else target.casefold() == "@"+CHANNEL))
    return chat["id"]


def verify_channel(channel, raw_id):
    """Verify real channel, not a group, and signatures/profile mode."""
    _check(type(getattr(channel, "id", None)) is int and channel.id == raw_id
           and getattr(channel, "broadcast", False) is True
           and not getattr(channel, "megagroup", False) and not getattr(channel, "min", False)
           and getattr(channel, "signatures", False) is True
           and getattr(channel, "signature_profiles", False) is True
           and getattr(getattr(channel, "admin_rights", None), "post_messages", False) is True
           and type(getattr(channel, "access_hash", None)) is int)
    names = _account_names(channel)
    _check(not names or CHANNEL in names)


def _classify(msg, channel_id, publication):
    """Positive evidence only; a delivered but misattributed post is uncertain."""
    try:
        sender = getattr(msg, "from_id", None)
        sender_id = getattr(sender, "channel_id", None)
        expected = [(e["offset"], e["length"], e["url"]) for e in publication.entities]
        actual = [(getattr(e,"offset",None),getattr(e,"length",None),getattr(e,"url",None))
                  for e in getattr(msg,"entities",None) or [] if getattr(e,"url",None) is not None]
        if expected and sorted(actual) != sorted(expected):
            return Outcome("unknown", "ambiguous_response")
        if (type(getattr(msg, "id", None)) is int and 0 < msg.id <= MAX_ID
                and getattr(getattr(msg, "peer_id", None), "channel_id", None) == channel_id
                and getattr(msg, "post", False) is True
                and (sender is None or sender_id == channel_id)
                and not getattr(msg, "post_author", None)
                and getattr(msg, "message", None) == publication.text
                and (publication.kind == "text" and not getattr(msg, "photo", None)
                     or publication.kind == "photo" and getattr(msg, "photo", None) is not None)):
            return Outcome("confirmed", message_id=msg.id)
    except Exception:
        pass
    return Outcome("unknown", "ambiguous_response")


@dataclass(frozen=True, repr=False)
class PreparedMTProto:
    publication: Publication
    _binding: object = field(compare=False)

    def __repr__(self):
        return "PreparedMTProto(<redacted>)"

    @property
    def method(self): return self.publication.method
    @property
    def post_id(self): return self.publication.post_id
    @property
    def digest(self): return self.publication.digest
    @property
    def media_sha256(self): return self.publication.media_sha256
    @property
    def payload_digest(self): return self.publication.payload_digest
    @property
    def cta_planned(self): return self.publication.cta_planned


class MTProtoPublisher:
    """One context per due tick, one visible publish attempt, no fallback.

    Backend injection keeps every unit test offline. The caller must achieve
    the existing durable reservation before invoking send().
    """
    def __init__(self, *, backend):
        self._backend = backend
        self._binding = object()
        self._runner = None
        self._channel_id = None
        self._used = False

    def __repr__(self):
        return "MTProtoPublisher(<redacted>)"

    def __enter__(self):
        if self._runner is not None:
            raise ClientError("MTProto context already used")
        self._runner = asyncio.Runner()
        try:
            self._channel_id = self._runner.run(asyncio.wait_for(self._backend.open(), PRECHECK_TIMEOUT))
            _check(type(self._channel_id) is int and self._channel_id > 0)
            return self
        except Exception:
            self._close()
            raise ClientError("MTProto preflight failed; HOLD") from None

    def _close(self):
        if self._runner is not None:
            try:
                self._runner.run(asyncio.wait_for(self._backend.close(), 5))
            except Exception:
                pass
            finally:
                try:
                    self._runner.close()
                except Exception:
                    pass
                self._channel_id = None

    def __exit__(self, *_):
        self._close()

    def prepare(self, catalog, repo_root: Path, *, post_id, cta_planned, footer_mode=False, short_footer=False):
        publication = prepare_publication(catalog, repo_root, post_id=post_id,
                                          cta_planned=cta_planned, footer_mode=footer_mode, short_footer=short_footer)
        # TASK-037's live evidence covers texts and photos. The current profiles
        # have no public video slots; fail before reservation for other kinds.
        if publication.kind not in {"text", "photo"}:
            raise ClientError("unsupported MTProto publication kind")
        return PreparedMTProto(publication, self._binding)

    def send(self, prepared):
        if (type(prepared) is not PreparedMTProto or prepared._binding is not self._binding
                or self._channel_id is None or self._runner is None or self._used):
            raise ClientError("invalid or already used MTProto publication")
        self._used = True
        p = prepared.publication
        try:
            msg = self._runner.run(asyncio.wait_for(self._backend.publish(p),
                                                   TEXT_TIMEOUT if p.kind == "text" else PHOTO_TIMEOUT))
        except TimeoutError:
            return Outcome("unknown", "timeout")
        except ConnectionError:
            return Outcome("unknown", "connection_lost")
        except Exception:
            # Even explicit-looking RPC exceptions are conservatively unknown
            # here, as upload or response may have been interrupted. No retry.
            return Outcome("unknown", "ambiguous_response")
        return _classify(msg, self._channel_id, p)


class TelethonBackend:
    """Live-only adapter. No bot secrets or session are stored to disk."""
    def __init__(self, *, token, target, api_id, api_hash, live_release=False):
        if (live_release is not True or not isinstance(token, str) or not _TOKEN.fullmatch(token)
                or not isinstance(api_id, str) or not re.fullmatch(r"[1-9][0-9]{0,9}", api_id)
                or not 1 <= int(api_id) <= 2**31-1 or not isinstance(api_hash, str)
                or not re.fullmatch(r"[a-fA-F0-9]{32}", api_hash)):
            raise ClientError("invalid MTProto configuration; HOLD")
        self._token, self._target = token, _target(target)
        self._api_id, self._api_hash = int(api_id), api_hash
        self._client = self._peer = None
        self._sent = False

    def __repr__(self):
        return "TelethonBackend(<redacted>)"

    def _botapi_read(self, method, data):
        if method not in {"getMe", "getChat"}:
            raise ClientError("unapproved Bot API read")
        wire = https_adapters._Wire(factory=http.client.HTTPSConnection,
                                    offline_simulation=False, live_release=True)
        status, raw = wire._post("api.telegram.org", "/bot"+self._token+"/"+method,
            {"Content-Type":"application/json","Accept":"application/json"},
            json.dumps(data, ensure_ascii=False, separators=(",",":")).encode(), 1_000_000)
        result = content.parse_json(raw)
        _check(status == 200 and result.get("ok") is True and isinstance(result.get("result"), dict))
        return result["result"]

    async def open(self):
        if self._client is not None:
            raise ClientError("already open")
        from telethon import TelegramClient, functions, types, utils
        from telethon.sessions import MemorySession
        # Dependency import occurs only after release gates. Receive no inbox
        # updates, store only in-memory session, suppress dependency logging.
        logger = logging.Logger("telegram-mtproto-silent", level=logging.CRITICAL+1)
        logger.addHandler(logging.NullHandler())
        logger.propagate = False
        self._client = TelegramClient(MemorySession(), self._api_id, self._api_hash,
            request_retries=0, connection_retries=0, auto_reconnect=False,
            flood_sleep_threshold=0, receive_updates=False, base_logger=logger, timeout=10)
        await self._client.connect()
        await self._client.sign_in(bot_token=self._token)
        me = await self._client.get_me()
        identity = await asyncio.to_thread(self._botapi_read, "getMe", {})
        verify_identity(me, identity, self._token)
        chat = await asyncio.to_thread(self._botapi_read, "getChat", {"chat_id":self._target})
        marked_id = verify_botapi_chat(chat, self._target)
        raw_id, peer_type = utils.resolve_id(marked_id)
        _check(peer_type is types.PeerChannel and raw_id > 0)
        result = await self._client(functions.channels.GetChannelsRequest([types.InputChannel(raw_id, 0)]))
        channels = [v for v in result.chats if isinstance(v, types.Channel) and v.id == raw_id]
        _check(len(channels) == 1)
        verify_channel(channels[0], raw_id)
        self._peer = types.InputPeerChannel(raw_id, channels[0].access_hash)
        return raw_id

    @staticmethod
    def _entities(publication, types):
        entities = []
        allowed = {url for _,url in FOOTER_LINKS}
        for e in publication.entities:
            if (e.get("type") != "text_link" or e.get("url") not in allowed
                    or type(e.get("offset")) is not int or type(e.get("length")) is not int
                    or e["offset"] < 0 or e["length"] <= 0):
                raise ClientError("invalid MTProto text entity")
            entities.append(types.MessageEntityTextUrl(offset=e["offset"], length=e["length"], url=e["url"]))
        return entities

    async def publish(self, publication):
        from telethon import types
        if self._client is None or self._peer is None or self._sent:
            raise ClientError("invalid live publication")
        self._sent = True
        entities = self._entities(publication, types)
        # The public sender is explicitly the same channel, never a user.
        if publication.kind == "text":
            return await self._client.send_message(self._peer, publication.text,
                parse_mode=None, formatting_entities=entities,
                link_preview=not publication.disable_preview, send_as=self._peer)
        if publication.kind == "photo":
            # Upload exact verified media bytes first; no image conversion,
            # no external URL, no second visible send.
            f = io.BytesIO(publication.data)
            f.name = "media" + publication.suffix
            uploaded = await self._client.upload_file(f, file_name=f.name)
            return await self._client.send_file(self._peer, uploaded,
                caption=publication.text, parse_mode=None,
                formatting_entities=entities, force_document=False, send_as=self._peer)
        raise ClientError("unsupported live publication")

    async def close(self):
        if self._client is not None:
            await self._client.disconnect()
            self._client = None
            self._peer = None
