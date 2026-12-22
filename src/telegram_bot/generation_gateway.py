"""TASK-007: offline interface for a possible future editorial generator.

No provider is connected or called. A daily brief is an explicit, read-only
handoff; a separately supplied result is only a proposal to TASK-006.
Digests bind bytes and declarations, not the identity or rights of a producer.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime
import re
from pathlib import Path
from uuid import UUID, uuid5

from . import content, media_library as media, refresh
from .media_render import MediaError

SCHEMA_VERSION = 1
SUGGESTED_TIME_MSK = "04:00"
MAX_BRIEF = 2_000_000
MAX_RESPONSE = refresh.MAX_REQUEST + 10_000
MAX_APPROVED_TEXTS = 1000
NAMESPACE = UUID("87f35e7a-57d2-48bc-94cc-331d5414db5c")
PROVIDER_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
SELECTION_FIELDS = {"provider_id", "text_limit", "media_targets"}
TARGET_FIELDS = {"post_id", "kind"}
BRIEF_TARGET_FIELDS = TARGET_FIELDS | {"post_sha256", "variant_id", "disposition",
                                      "reserve_manifest_sha256", "reserve_media_sha256"}
BRIEF_FIELDS = {"schema_version", "status", "day_msk", "timezone", "suggested_time_msk",
                "schedule_active", "catalog_sha256", "provider_id", "text_limit",
                "approved_texts", "media_targets", "guidance", "brief_sha256"}
RESPONSE_FIELDS = {"schema_version", "brief_sha256", "day_msk", "catalog_sha256",
                   "provider_id", "provenance_ref", "candidates", "media_jobs", "response_sha256"}
GUIDANCE = {
    "language": "ru",
    "themes": ["бережная самоподдержка", "личные границы", "самопознание",
               "отдых", "небольшие посильные шаги"],
    "editorial": "Оригинальные спокойные формулировки; без выдуманного авторства или источников, "
                 "диагнозов, медицинских обещаний и категоричных психологических тезисов. "
                 "Все предложения требуют редакционной проверки; не менять существующие записи.",
    "media": "Создавать только оригинальные или разрешённые тематические исходники, "
             "без чужих логотипов и текста в иллюстрации. Карточка 1080×1080; "
             "новое видео 15 секунд, с согласованным логотипом, читаемым точным текстом "
             "и разрешённой для синхронизации музыкой. Рендер выполняется отдельно, локально. "
             "Резервные варианты не генерировать повторно.",
    "rights": "Указывать фактические источник, авторство, лицензию, разрешение на локальную переработку "
              "и для видео синхронизацию, требуемую атрибуцию и SHA256. "
              "Публичное использование и редакционное принятие подтверждаются человеком отдельно.",
    "scope": "Только черновики для частной редакции; публикации, реальные API, секреты и расписание не подключены.",
}


def _fail(reason):
    raise MediaError(reason)


def _provider(value):
    if type(value) is not str or PROVIDER_ID.fullmatch(value) is None:
        _fail("invalid declared provider identifier")
    return value


def _bounded(value, limit, reason):
    encoded = media._canonical(value)
    if len(encoded) > limit:
        _fail(reason)
    # Copy supplied values; canonicalization is not authentication.
    return content.parse_json(encoded)


def _digest(value, field):
    return media.manifest_sha256({key: val for key, val in value.items() if key != field})


def _snapshot(catalog, repo_root):
    posts = media._catalog(catalog, repo_root)
    approved = [{"post_id": post["id"], "post_sha256": content.content_digest(post),
                 "text": post["text"], "author": post["author"],
                 "attribution_status": post["attribution_status"]}
                for post in posts.values() if post["type"] == "text" and post["status"] == "approved"]
    if len(approved) > MAX_APPROVED_TEXTS:
        _fail("approved text snapshot exceeds offline handoff budget")
    return posts, media.manifest_sha256(catalog), approved


def _target_list(targets, posts, fields):
    if type(targets) is not list or len(targets) > sum(media.LIMITS.values()):
        _fail("invalid generation media target count")
    pairs, counts, result = set(), Counter(), []
    for target in targets:
        media._exact(target, fields, "invalid generation media target fields")
        post = media._base_post(posts, target["post_id"])
        kind = target["kind"]
        if kind not in ("card", "video"):
            _fail("unsupported generation media kind")
        key = (post["id"], kind)
        if key in pairs:
            _fail("duplicate generation media target")
        pairs.add(key)
        counts[kind] += 1
        result.append((target, post))
    if any(counts[kind] > limit for kind, limit in media.LIMITS.items()):
        _fail("generation media targets exceed daily request budget")
    return result


def _text_limit(value):
    if type(value) is not int or not 0 <= value <= refresh.MAX_CANDIDATES:
        _fail("generation text request exceeds daily draft budget")
    return value


def _variant(day, post, kind):
    return str(uuid5(NAMESPACE, "|".join((day, post["id"], content.content_digest(post), kind))))


def _validate_variant(variant_id, posts):
    media._uuid(variant_id)
    if variant_id in posts or variant_id in {str(uuid5(UUID(pid), "TASK-004/plain")) for pid in posts}:
        _fail("generation variant collides with existing post/plain ID")


def _media_usage(inventory, at):
    if any(media._parse_utc(m["created_at"]) > at for m in inventory.values()):
        _fail("media preparation clock moved backwards")
    day = at.astimezone(media.MSK).date()
    used = Counter(m["kind"] for m in inventory.values()
                   if media._parse_utc(m["created_at"]).astimezone(media.MSK).date() == day)
    if any(used[k] > q for k, q in media.LIMITS.items()):
        _fail("existing media inventory exceeds daily draft budget")
    return used


def build_brief(catalog: dict, repo_root: Path, asset_root: Path, draft_root: Path,
                refresh_root: Path, selection: dict, *, at: datetime) -> dict:
    """Read-only brief, deterministic for a fixed Moscow day and local snapshot."""
    at = media._utc(at)
    selection = _bounded(selection, MAX_BRIEF, "generation selection exceeds size budget")
    media._exact(selection, SELECTION_FIELDS, "invalid generation selection fields")
    provider = _provider(selection["provider_id"])
    text_limit = _text_limit(selection["text_limit"])
    posts, catalog_sha, approved = _snapshot(catalog, repo_root)
    selected = _target_list(selection["media_targets"], posts, TARGET_FIELDS)
    day = at.astimezone(media.MSK).date()
    day_str = day.isoformat()
    targets, requested_new, variant_ids = [], Counter(), set()
    with refresh._journal_root(repo_root, asset_root, draft_root, refresh_root, write=False) as journal_fd:
        records, _ = refresh._journal(journal_fd, day, at)
        if day_str in records:
            _fail("Moscow day already prepared; reuse retained handoff for exact replay")
        if len(records) >= refresh.MAX_DAYS:
            _fail("private journal requires explicit archive policy")
        with refresh._inventory(repo_root, asset_root, draft_root) as (inventory, asset_fd, image_fd):
            used = _media_usage(inventory, at)
            for target, post in selected:
                kind = target["kind"]
                post_sha = content.content_digest(post)
                matches = [m for m in inventory.values() if m["post_id"] == post["id"]
                           and m["kind"] == kind and m["post_sha256"] == post_sha]
                if matches:
                    chosen = min(matches, key=lambda m: (m["created_at"], m["variant_id"]))
                    ref = refresh._verified_ref(chosen, posts, asset_fd, image_fd)
                    variant_id, disposition = ref["variant_id"], "reserve"
                    reserve_manifest_sha, reserve_media_sha = ref["manifest_sha256"], ref["media_sha256"]
                else:
                    variant_id, disposition = _variant(day_str, post, kind), "generate"
                    if variant_id in inventory:
                        _fail("generated variant ID conflicts with existing immutable draft")
                    reserve_manifest_sha = reserve_media_sha = None
                    requested_new[kind] += 1
                _validate_variant(variant_id, posts)
                if variant_id in variant_ids:
                    _fail("duplicate generation variant identity")
                variant_ids.add(variant_id)
                targets.append(dict(target, post_sha256=post_sha, variant_id=variant_id,
                                    disposition=disposition, reserve_manifest_sha256=reserve_manifest_sha,
                                    reserve_media_sha256=reserve_media_sha))
            if any(used[k]+requested_new[k] > q for k, q in media.LIMITS.items()):
                _fail("remaining local media budget insufficient; reduce selection")
            if len(inventory)+sum(requested_new.values()) > media.MAX_INVENTORY:
                _fail("media inventory requires explicit archive policy")
    brief = {"schema_version": SCHEMA_VERSION, "status": "offline-brief", "day_msk": day_str,
             "timezone": "Europe/Moscow", "suggested_time_msk": SUGGESTED_TIME_MSK,
             "schedule_active": False, "catalog_sha256": catalog_sha, "provider_id": provider,
             "text_limit": text_limit, "approved_texts": approved, "media_targets": targets,
             "guidance": dict(GUIDANCE, themes=list(GUIDANCE["themes"]))}
    brief["brief_sha256"] = _digest(brief, "brief_sha256")
    return _bounded(brief, MAX_BRIEF, "generation brief exceeds size budget")


def _brief(brief, posts, catalog_sha, approved, at):
    brief = _bounded(brief, MAX_BRIEF, "generation brief exceeds size budget")
    media._exact(brief, BRIEF_FIELDS, "invalid generation brief fields")
    if (type(brief["schema_version"]) is not int or brief["schema_version"] != SCHEMA_VERSION
            or brief["status"] != "offline-brief" or brief["timezone"] != "Europe/Moscow"
            or brief["suggested_time_msk"] != SUGGESTED_TIME_MSK or brief["schedule_active"] is not False
            or brief["guidance"] != GUIDANCE):
        _fail("unsupported or altered offline brief contract")
    media._sha(brief["brief_sha256"])
    if brief["brief_sha256"] != _digest(brief, "brief_sha256"):
        _fail("generation brief digest mismatch")
    if brief["day_msk"] != at.astimezone(media.MSK).date().isoformat():
        _fail("generation brief is not for the current Moscow day")
    if brief["catalog_sha256"] != catalog_sha or brief["approved_texts"] != approved:
        _fail("generation brief catalog snapshot changed")
    _provider(brief["provider_id"])
    _text_limit(brief["text_limit"])
    parsed = _target_list(brief["media_targets"], posts, BRIEF_TARGET_FIELDS)
    ids = set()
    for target, post in parsed:
        if target["post_sha256"] != content.content_digest(post):
            _fail("generation target text digest changed")
        variant_id = target["variant_id"]
        _validate_variant(variant_id, posts)
        if variant_id in ids:
            _fail("duplicate generation variant identity")
        ids.add(variant_id)
        if target["disposition"] == "generate":
            if (variant_id != _variant(brief["day_msk"], post, target["kind"])
                    or target["reserve_manifest_sha256"] is not None
                    or target["reserve_media_sha256"] is not None):
                _fail("invalid generated variant identity or reserve metadata")
        elif target["disposition"] == "reserve":
            media._sha(target["reserve_manifest_sha256"])
            media._sha(target["reserve_media_sha256"])
        else:
            _fail("unsupported generation target disposition")
    return brief


def bind_response(brief: dict, *, provenance_ref: str, candidates: list, media_jobs: list) -> dict:
    """Envelope helper for an already-supplied local result, not a generator.

    The caller declares the provenance reference. The digest cannot prove that
    the declared producer generated the material or owns any rights.
    Acceptance performs all validation, including current day and catalog.
    """
    media._exact(brief, BRIEF_FIELDS, "invalid generation brief fields")
    if brief["brief_sha256"] != _digest(brief, "brief_sha256"):
        _fail("generation brief digest mismatch")
    refresh._string(provenance_ref, 1000)
    response = {"schema_version": SCHEMA_VERSION, "brief_sha256": brief["brief_sha256"],
                "day_msk": brief["day_msk"], "catalog_sha256": brief["catalog_sha256"],
                "provider_id": brief["provider_id"], "provenance_ref": provenance_ref,
                "candidates": candidates, "media_jobs": media_jobs}
    response["response_sha256"] = _digest(response, "response_sha256")
    return _bounded(response, MAX_RESPONSE, "generation result exceeds size budget")


def _response(response, brief, posts):
    response = _bounded(response, MAX_RESPONSE, "generation result exceeds size budget")
    media._exact(response, RESPONSE_FIELDS, "invalid generation result fields")
    if type(response["schema_version"]) is not int or response["schema_version"] != SCHEMA_VERSION:
        _fail("unsupported offline result version")
    media._sha(response["response_sha256"])
    if response["response_sha256"] != _digest(response, "response_sha256"):
        _fail("generation result digest mismatch")
    if any(response[k] != brief[k] for k in ("brief_sha256", "day_msk", "catalog_sha256", "provider_id")):
        _fail("offline result is not bound to this generation brief")
    refresh._string(response["provenance_ref"], 1000)
    candidates, jobs = response["candidates"], response["media_jobs"]
    if type(candidates) is not list or len(candidates) > brief["text_limit"]:
        _fail("generation result exceeds brief text budget")
    for candidate in candidates:
        draft = refresh._candidate(candidate)
        if draft["provenance"]["origin"] != brief["provider_id"]:
            _fail("candidate provenance origin must match declared provider")
    available = {target["variant_id"]: target for target in brief["media_targets"]
                 if target["disposition"] == "generate"}
    if type(jobs) is not list or len(jobs) > len(available):
        _fail("generation result exceeds brief media budget")
    seen = set()
    for job in jobs:
        media._job(job, posts)
        item = available.get(job["variant_id"])
        if (item is None or item["post_id"] != job["post_id"] or item["kind"] != job["kind"]
                or job["variant_id"] in seen):
            _fail("generation result includes unexpected or duplicate media target")
        seen.add(job["variant_id"])
    return response


def _reserve_jobs(brief, posts, repo_root, asset_root, draft_root, at):
    jobs = []
    with refresh._inventory(repo_root, asset_root, draft_root) as (inventory, asset_fd, image_fd):
        _media_usage(inventory, at)
        for target in brief["media_targets"]:
            if target["disposition"] != "reserve":
                continue
            manifest = inventory.get(target["variant_id"])
            if manifest is None or manifest["post_id"] != target["post_id"] or manifest["kind"] != target["kind"]:
                _fail("generation reserve missing or changed; build a new brief before preparation")
            ref = refresh._verified_ref(manifest, posts, asset_fd, image_fd)
            if (ref["manifest_sha256"] != target["reserve_manifest_sha256"]
                    or ref["media_sha256"] != target["reserve_media_sha256"]):
                _fail("generation reserve digest changed")
            assets = manifest["assets"]
            # Feed exact existing manifest assets to TASK-006's reserve
            # mechanism. These are local-only, never sent in the brief.
            job = {"variant_id": manifest["variant_id"], "post_id": manifest["post_id"],
                   "kind": manifest["kind"], "background": assets["background"],
                   "logo": assets["logo"], "font": assets["font"], "audio": assets.get("audio"),
                   "duration_seconds": None if manifest["kind"] == "card" else round(manifest["duration_seconds"])}
            jobs.append(job)
    return jobs


def _accept(catalog, repo_root, asset_root, draft_root, refresh_root, brief, response, *, at, write):
    at = media._utc(at)
    posts, catalog_sha, approved = _snapshot(catalog, repo_root)
    brief = _brief(brief, posts, catalog_sha, approved, at)
    response = _response(response, brief, posts)
    with refresh._journal_root(repo_root, asset_root, draft_root, refresh_root, write=False) as journal_fd:
        refresh._journal(journal_fd, at.astimezone(media.MSK).date(), at)
        reserves = _reserve_jobs(brief, posts, repo_root, asset_root, draft_root, at)
    # The daily journal pins the exact forwarded content/asset payload.
    # Retain the brief and response privately too; the gateway does not
    # claim the producer is authenticated by either hash.
    request = {"candidates": response["candidates"], "media_jobs": response["media_jobs"]+reserves}
    args = (catalog, repo_root, asset_root, draft_root, refresh_root, request)
    record = (refresh.prepare(*args, at=at, confirm=True) if write else refresh.preview(*args, at=at))
    return {"schema_version": SCHEMA_VERSION, "status": record["status"],
            "day_msk": brief["day_msk"], "brief_sha256": brief["brief_sha256"],
            "response_sha256": response["response_sha256"], "provider_id": brief["provider_id"],
            "prepared": record}


def preview_response(catalog: dict, repo_root: Path, asset_root: Path, draft_root: Path,
                     refresh_root: Path, brief: dict, response: dict, *, at: datetime) -> dict:
    """Read-only validation of explicit offline results, including local assets."""
    return _accept(catalog, repo_root, asset_root, draft_root, refresh_root, brief, response, at=at, write=False)


def prepare_response(catalog: dict, repo_root: Path, asset_root: Path, draft_root: Path,
                     refresh_root: Path, brief: dict, response: dict, *, at: datetime,
                     confirm: bool = False) -> dict:
    """Only explicit confirmation permits TASK-006 immutable draft preparation."""
    if confirm is not True:
        _fail("explicit private draft preparation confirmation required")
    return _accept(catalog, repo_root, asset_root, draft_root, refresh_root, brief, response, at=at, write=True)
