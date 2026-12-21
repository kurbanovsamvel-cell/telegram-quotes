"""TASK-006: explicit daily local replenishment, never an editor or publisher.

The private journal reserves a Moscow day before rendering. A missing completion,
or a changed request on the same day, stops preparation; nothing is rolled back
automatically. TASK-005 draft manifests are not approval evidence.
"""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager, ExitStack
from datetime import date, datetime
import fcntl
import os
from pathlib import Path
import re
import unicodedata
from uuid import UUID, uuid5

from . import content, media_library as media
from .media_render import MediaError

MAX_CANDIDATES = 15
MAX_DAYS = 366  # no implicit retention/deletion; explicit archive policy needed
MAX_REQUEST = 1_000_000
MAX_JOURNAL = 2_000_000
NAMESPACE = UUID("b1af3e9b-51b0-4bd0-a2a5-a407e3b2bbd4")
REQUEST_FIELDS = {"candidates", "media_jobs"}
CANDIDATE_FIELDS = {"kind", "text", "author", "source", "attribution_status",
                    "provenance", "target_post_id", "target_digest", "reason"}
DRAFT_FIELDS = CANDIDATE_FIELDS | {"candidate_id", "status"}
JOB_REF_FIELDS = {"variant_id", "post_id", "kind"}
MEDIA_REF_FIELDS = JOB_REF_FIELDS | {"media_sha256", "manifest_sha256"}
REUSED_FIELDS = MEDIA_REF_FIELDS | {"requested_variant_id"}
PLAN_FIELDS = {"schema_version", "status", "day_msk", "prepared_at", "catalog_sha256",
               "request_sha256", "candidates", "new_media", "reused_media",
               "used_today", "remaining_after"}
COMPLETION_FIELDS = {"schema_version", "status", "day_msk", "reservation_sha256", "new_media", "completion_sha256"}
JOURNAL_NAME = re.compile(r"(\d{4}-\d{2}-\d{2})(\.pending)?\.json\Z")


def _fail(reason):
    raise MediaError(reason)


def _string(value, max_length, *, nullable=False, multiline=False):
    if nullable and value is None:
        return
    if (type(value) is not str or not value.strip() or len(value) > max_length
            or any(unicodedata.category(c) in {"Cc", "Cs", "Cf"}
                   and not (multiline and c in "\n\t") for c in value)):
        _fail("invalid candidate text or provenance")


def _candidate_id(item):
    key = media._canonical([item["kind"], item["target_post_id"],
                            content.normalized_text(item["text"])]).decode("utf-8")
    return str(uuid5(NAMESPACE, key))


def _candidate(item):
    media._exact(item, CANDIDATE_FIELDS, "invalid candidate fields")
    if item["kind"] not in ("new", "amend"):
        _fail("invalid candidate kind")
    _string(item["text"], content.CAPTION_LIMIT, multiline=True)
    if not any("А" <= c <= "я" or c in "Ёё" for c in item["text"]):
        _fail("candidate text must contain Russian/Cyrillic text")
    _string(item["author"], 200, nullable=True)
    _string(item["source"], 1000, nullable=True)
    if item["author"] is not None and item["source"] is None:
        _fail("named attribution requires an explicit supplied source")
    if item["attribution_status"] not in ("unverified", "paraphrase"):
        _fail("candidate attribution must remain unverified or paraphrase")
    if content.utf16_units(content.render_text(item)) > content.CAPTION_LIMIT:
        _fail("candidate text exceeds caption budget")
    media._exact(item["provenance"], {"origin", "evidence_ref"}, "invalid candidate provenance fields")
    for value in item["provenance"].values():
        _string(value, 1000)
    _string(item["reason"], 500)
    if item["kind"] == "new":
        if item["target_post_id"] is not None or item["target_digest"] is not None:
            _fail("new candidate cannot target existing content")
    else:
        media._uuid(item["target_post_id"])
        media._sha(item["target_digest"])
    # Preserve the exact supplied wording and provenance. Never assign
    # verified authorship, infer source, create an approved post or edit a post.
    return dict(item, candidate_id=_candidate_id(item), status="draft")


def _candidates(items, posts, history):
    if type(items) is not list or len(items) > MAX_CANDIDATES:
        _fail("candidate batch exceeds daily text draft budget")
    seen = {content.normalized_text(post["text"]) for post in posts.values() if post["text"]}
    seen.update(content.normalized_text(item["text"]) for item in history)
    ids = set(posts) | {item["candidate_id"] for item in history}
    targets = set()
    result = []
    for item in items:
        draft = _candidate(item)
        key = content.normalized_text(item["text"])
        if key in seen or draft["candidate_id"] in ids:
            _fail("duplicate normalized candidate text in catalog, history or batch")
        if item["kind"] == "amend":
            target = media._base_post(posts, item["target_post_id"])
            if item["target_digest"] != content.content_digest(target):
                _fail("amendment target changed; explicit current digest required")
            if target["id"] in targets:
                _fail("duplicate amendment target in batch")
            targets.add(target["id"])
        seen.add(key)
        ids.add(draft["candidate_id"])
        result.append(draft)
    return result


def _job_ref(item):
    return {key: item[key] for key in JOB_REF_FIELDS}


def _media_ref(manifest):
    return dict(_job_ref(manifest), media_sha256=manifest["media_sha256"],
                manifest_sha256=media.manifest_sha256(manifest))


def _read_json_at(fd, name):
    try:
        return content.parse_json(media._read_at(fd, name, MAX_JOURNAL))
    except content.ValidationError:
        _fail("invalid replenishment journal JSON")


def _validate_job_ref(ref, fields):
    media._exact(ref, fields, "invalid journal media reference")
    media._uuid(ref["variant_id"])
    media._uuid(ref["post_id"])
    if ref["kind"] not in ("card", "video"):
        _fail("invalid journal media kind")
    if "media_sha256" in fields:
        media._sha(ref["media_sha256"])
        media._sha(ref["manifest_sha256"])
    if "requested_variant_id" in fields:
        media._uuid(ref["requested_variant_id"])


def _day(value):
    try:
        parsed = date.fromisoformat(value)
        if parsed.isoformat() != value:
            raise ValueError
        return parsed
    except (TypeError, ValueError):
        _fail("invalid daily journal date")


def _validate_record(pending, complete, day):
    media._exact(pending, PLAN_FIELDS, "invalid reservation fields")
    media._exact(complete, COMPLETION_FIELDS, "invalid completion fields")
    if (type(pending["schema_version"]) is not int or pending["schema_version"] != 1
            or type(complete["schema_version"]) is not int or complete["schema_version"] != 1
            or pending["status"] != "pending" or complete["status"] != "prepared"
            or pending["day_msk"] != day or complete["day_msk"] != day):
        _fail("invalid journal version, status or day")
    if media._parse_utc(pending["prepared_at"]).astimezone(media.MSK).date() != _day(day):
        _fail("reservation time does not match the Moscow day")
    media._sha(pending["catalog_sha256"])
    media._sha(pending["request_sha256"])
    if complete["reservation_sha256"] != media.manifest_sha256(pending):
        _fail("reservation digest mismatch; human reconciliation required")
    if complete["completion_sha256"] != media.manifest_sha256({
        key: complete[key] for key in COMPLETION_FIELDS - {"completion_sha256"}
    }):
        _fail("completion digest mismatch; human reconciliation required")
    drafts = pending["candidates"]
    if type(drafts) is not list or len(drafts) > MAX_CANDIDATES:
        _fail("invalid journal candidate batch")
    for draft in drafts:
        media._exact(draft, DRAFT_FIELDS, "invalid journal candidate fields")
        if _candidate({key: draft[key] for key in CANDIDATE_FIELDS}) != draft:
            _fail("invalid journal candidate identity or status")
    for key, fields, obj in (("new_media", JOB_REF_FIELDS, pending),
                             ("new_media", MEDIA_REF_FIELDS, complete),
                             ("reused_media", REUSED_FIELDS, pending)):
        if type(obj[key]) is not list or len(obj[key]) > sum(media.LIMITS.values()):
            _fail("invalid journal media list")
        for ref in obj[key]:
            _validate_job_ref(ref, fields)
    if pending["new_media"] != [_job_ref(ref) for ref in complete["new_media"]]:
        _fail("completed media does not match reservation")
    requested = pending["new_media"] + pending["reused_media"]
    used = Counter(ref["kind"] for ref in pending["new_media"])
    total = Counter(ref["kind"] for ref in requested)
    if (len({ref["variant_id"] for ref in requested}) != len(requested)
            or len({(ref["post_id"], ref["kind"]) for ref in requested}) != len(requested)
            or len({ref.get("requested_variant_id", ref["variant_id"]) for ref in requested}) != len(requested)):
        _fail("duplicate journal media references")
    for key in ("used_today", "remaining_after"):
        media._exact(pending[key], set(media.LIMITS), "invalid journal quota fields")
        if any(type(n) is not int or not 0 <= n <= media.LIMITS[k] for k, n in pending[key].items()):
            _fail("invalid journal quota values")
    if any(total[k] > limit or pending["used_today"][k] + used[k] + pending["remaining_after"][k] != limit
           for k, limit in media.LIMITS.items()):
        _fail("invalid journal quota accounting")
    return dict(pending, status="prepared", new_media=complete["new_media"],
                reservation_sha256=complete["reservation_sha256"])


def _journal(fd, day, at):
    try:
        names = os.listdir(fd)
    except OSError:
        _fail("private journal unreadable")
    if len(names) > MAX_DAYS * 2:
        _fail("private journal requires explicit archive policy")
    expected = {}
    for name in names:
        match = JOURNAL_NAME.fullmatch(name)
        if not match:
            _fail("unexpected private journal entry or interrupted write")
        entry = match.group(1)
        if _day(entry) > day:
            _fail("preparation clock moved backwards")
        expected.setdefault(entry, set()).add("pending" if match.group(2) else "complete")
    records, history, seen, ids = {}, [], set(), set()
    for entry, states in sorted(expected.items()):
        if states != {"pending", "complete"}:
            _fail("unfinished daily preparation; human reconciliation required")
        pending = _read_json_at(fd, entry + ".pending.json")
        complete = _read_json_at(fd, entry + ".json")
        record = _validate_record(pending, complete, entry)
        if media._parse_utc(record["prepared_at"]) > at:
            _fail("preparation clock moved backwards")
        for candidate in record["candidates"]:
            key = content.normalized_text(candidate["text"])
            if key in seen or candidate["candidate_id"] in ids:
                _fail("duplicate text or identity in private journal")
            seen.add(key)
            ids.add(candidate["candidate_id"])
            history.append(candidate)
        records[entry] = record
    return records, history


@contextmanager
def _journal_root(repo_root, asset_root, draft_root, refresh_root, *, write):
    # The journal directory itself is the advisory lock: no new lock file
    # on preview and no named lock to replace. Separate, operator-selected,
    # existing roots; do not make a private journal in the public repository.
    with ExitStack() as stack:
        roots = [stack.enter_context(media._open_root(path))
                 for path in (repo_root, asset_root, draft_root, refresh_root)]
        paths = [root[0] for root in roots]
        for i, left in enumerate(paths):
            for right in paths[i+1:]:
                if left.is_relative_to(right) or right.is_relative_to(left):
                    _fail("repository, asset, draft and journal roots must be disjoint")
        fd = roots[-1][1]
        try:
            if os.fstat(fd).st_mode & 0o077:
                _fail("private journal directory requires owner-only permissions (0700)")
            fcntl.flock(fd, (fcntl.LOCK_EX if write else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        except OSError:
            _fail("private journal busy or unsafe")
        yield fd


@contextmanager
def _inventory(repo_root, asset_root, draft_root):
    # Empty pre-existing draft directory is valid and preview never initializes
    # it. Otherwise use TASK-005's existing workspace lock and strict inventory.
    with media._open_root(draft_root) as (_, fd):
        try:
            names = set(os.listdir(fd))
        except OSError:
            _fail("draft inventory unreadable")
        if not names:
            with media._open_root(asset_root) as (_, asset_fd):
                yield {}, asset_fd, None
            return
        if names != {".media.lock", "images", "manifests"}:
            _fail("unexpected or incomplete media workspace; human reconciliation required")
    with media._workspace(repo_root, asset_root, draft_root, create=False) as (_, asset_fd, image_fd, manifest_fd):
        yield media._inventory(image_fd, manifest_fd), asset_fd, image_fd


def _verified_ref(manifest, posts, asset_fd, image_fd):
    post = media._base_post(posts, manifest["post_id"])
    if (manifest["post_sha256"] != content.content_digest(post)
            or manifest["rendered_text"] != media._post_text(post, manifest["assets"])):
        _fail("reserved media no longer matches pinned approved text")
    media._asset_bytes(asset_fd, manifest["assets"])
    limit = content.MEDIA_LIMIT["photo" if manifest["kind"] == "card" else "video"]
    raw = media._read_at(image_fd, media._media_name(manifest["variant_id"], manifest["kind"]), limit)
    if len(raw) != manifest["media_size"] or media._hash(raw) != manifest["media_sha256"]:
        _fail("reserved media changed; human reconciliation required")
    return _media_ref(manifest)


def _media_plan(jobs, posts, inventory, asset_fd, image_fd, at):
    if type(jobs) is not list or len(jobs) > sum(media.LIMITS.values()):
        _fail("invalid media request size")
    parsed = [(job, *media._job(job, posts)) for job in jobs]
    if (len({job["variant_id"] for job, _, _ in parsed}) != len(parsed)
            or len({(job["post_id"], job["kind"]) for job, _, _ in parsed}) != len(parsed)):
        _fail("duplicate requested media UUID or post/type")
    requested = Counter(job["kind"] for job, _, _ in parsed)
    if any(requested[k] > q for k, q in media.LIMITS.items()):
        _fail("media request exceeds daily draft budget")
    if any(media._parse_utc(m["created_at"]) > at for m in inventory.values()):
        _fail("media preparation clock moved backwards")
    day = at.astimezone(media.MSK).date()
    used = Counter(m["kind"] for m in inventory.values()
                   if media._parse_utc(m["created_at"]).astimezone(media.MSK).date() == day)
    if any(used[k] > q for k, q in media.LIMITS.items()):
        _fail("existing media inventory exceeds daily draft budget")
    new, reused = [], []
    for job, post, assets in parsed:
        media._asset_bytes(asset_fd, assets)
        existing = inventory.get(job["variant_id"])
        matches = [m for m in inventory.values() if m["post_id"] == job["post_id"]
                   and m["kind"] == job["kind"] and m["post_sha256"] == content.content_digest(post)]
        if existing is not None and existing not in matches:
            _fail("requested media UUID conflicts with existing immutable draft")
        if matches:
            # Even a pending-approval draft can be reserved for editor review,
            # never for publishing. Oldest matching variant is stable.
            chosen = existing or min(matches, key=lambda m: (m["created_at"], m["variant_id"]))
            reused.append(dict(_verified_ref(chosen, posts, asset_fd, image_fd),
                               requested_variant_id=job["variant_id"]))
        else:
            new.append(job)
    new_counts = Counter(job["kind"] for job in new)
    remaining = {k: q-used[k]-new_counts[k] for k, q in media.LIMITS.items()}
    if any(n < 0 for n in remaining.values()):
        _fail("remaining local media budget insufficient; reduce request")
    if len(inventory) + len(new) > media.MAX_INVENTORY:
        _fail("media inventory requires explicit archive policy")
    return new, reused, {k: used[k] for k in media.LIMITS}, remaining


def _check_refs(record, posts, inventory, asset_fd, image_fd):
    for ref in record["new_media"] + record["reused_media"]:
        manifest = inventory.get(ref["variant_id"])
        if manifest is None or _verified_ref(manifest, posts, asset_fd, image_fd) != {
            key: ref[key] for key in MEDIA_REF_FIELDS
        }:
            _fail("recorded media changed or missing; human reconciliation required")


def _run(catalog, repo_root, asset_root, draft_root, refresh_root, request, *, at, write):
    at = media._utc(at)
    media._exact(request, REQUEST_FIELDS, "invalid replenishment request fields")
    raw = media._canonical(request)
    if len(raw) > MAX_REQUEST:
        _fail("replenishment request exceeds size budget")
    # Canonical roundtrip copies operator input; no mutation of catalog/request.
    request = content.parse_json(raw)
    posts = media._catalog(catalog, repo_root)
    catalog_hash = media._hash(media._canonical(catalog))
    request_hash = media._hash(raw)
    day = at.astimezone(media.MSK).date()
    day_str = day.isoformat()
    with _journal_root(repo_root, asset_root, draft_root, refresh_root, write=write) as fd:
        records, history = _journal(fd, day, at)
        if day_str in records:
            prior = records[day_str]
            if prior["request_sha256"] != request_hash or prior["catalog_sha256"] != catalog_hash:
                _fail("Moscow day already prepared with a different request or catalog")
            with _inventory(repo_root, asset_root, draft_root) as (inventory, asset_fd, image_fd):
                _check_refs(prior, posts, inventory, asset_fd, image_fd)
            return prior
        if len(records) >= MAX_DAYS:
            _fail("private journal requires explicit archive policy")
        drafts = _candidates(request["candidates"], posts, history)
        with _inventory(repo_root, asset_root, draft_root) as (inventory, asset_fd, image_fd):
            new, reused, used, remaining = _media_plan(request["media_jobs"], posts, inventory, asset_fd, image_fd, at)
        plan = {"schema_version": 1, "status": "preview", "day_msk": day_str,
                "prepared_at": media._ts(at), "catalog_sha256": catalog_hash,
                "request_sha256": request_hash, "candidates": drafts,
                "new_media": [_job_ref(job) for job in new], "reused_media": reused,
                "used_today": used, "remaining_after": remaining}
        if not write:
            return plan
        reservation = dict(plan, status="pending")
        encoded = media._canonical(reservation) + b"\n"
        if len(encoded) > MAX_JOURNAL:
            _fail("replenishment journal exceeds size budget")
        media._write_new(fd, day_str + ".pending.json", encoded)
        # Any failure from here leaves the reservation; no retry or deletion.
        prepared = media.prepare_batch(catalog, repo_root, asset_root, draft_root, new, at=at) if new else []
        completion = {"schema_version": 1, "status": "prepared", "day_msk": day_str,
                      "reservation_sha256": media.manifest_sha256(reservation),
                      "new_media": [_media_ref(manifest) for manifest in prepared]}
        completion["completion_sha256"] = media.manifest_sha256(completion)
        result = _validate_record(reservation, completion, day_str)
        with _inventory(repo_root, asset_root, draft_root) as (inventory, asset_fd, image_fd):
            _check_refs(result, posts, inventory, asset_fd, image_fd)
            actual = Counter(m["kind"] for m in inventory.values()
                             if media._parse_utc(m["created_at"]).astimezone(media.MSK).date() == day)
            if any(actual[k] != limit-remaining[k] for k, limit in media.LIMITS.items()):
                _fail("media inventory changed during replenishment; human reconciliation required")
        media._write_new(fd, day_str + ".json", media._canonical(completion) + b"\n")
        return result


def preview(catalog: dict, repo_root: Path, asset_root: Path, draft_root: Path,
            refresh_root: Path, request: dict, *, at: datetime) -> dict:
    """Validate local inputs and reserve plan without creating files or rendering."""
    return _run(catalog, repo_root, asset_root, draft_root, refresh_root, request, at=at, write=False)


def prepare(catalog: dict, repo_root: Path, asset_root: Path, draft_root: Path,
            refresh_root: Path, request: dict, *, at: datetime, confirm: bool = False) -> dict:
    """Explicit local draft preparation once per MSK day, no automatic approval."""
    if confirm is not True:
        _fail("explicit private draft preparation confirmation required")
    return _run(catalog, repo_root, asset_root, draft_root, refresh_root, request, at=at, write=True)
