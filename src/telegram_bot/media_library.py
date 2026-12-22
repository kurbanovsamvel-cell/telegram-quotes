"""TASK-005 separate, local-only draft media workspace and review gate.

Nothing imports or invokes a publisher. This module cannot discover assets,
validate a legal grant, authenticate a reviewer, or approve its own drafts.
"""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager, ExitStack
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
from uuid import UUID, uuid4, uuid5
from zoneinfo import ZoneInfo

from . import content, media_render
from .media_render import MediaError

MSK = ZoneInfo("Europe/Moscow")
from . import video_policy

LIMITS = {"card": 15, "video": 5}
ASSET_FIELDS = frozenset({"path", "sha256", "source", "creator", "license", "permission_ref", "attribution", "rights"})
RIGHTS_FIELDS = frozenset({"derivative", "synchronization", "telegram", "public_github"})
JOB_FIELDS = frozenset({"variant_id", "post_id", "kind", "background", "logo", "font", "audio", "duration_seconds"})
MANIFEST_FIELDS = frozenset({"schema_version", "status", "created_at", "variant_id", "post_id", "kind",
    "post_sha256", "rendered_text", "media", "media_sha256", "media_size", "duration_seconds",
    "width", "height", "audio_present", "assets", "renderer"})
EVIDENCE_FIELDS = frozenset({"variant_id", "post_id", "media_sha256", "manifest_sha256", "reviewed_by", "reviewed_at",
    "editorial_approved", "visual_approved", "rights_approved", "logo_approved", "audio_approved",
    "editorial_ref", "visual_ref", "rights_ref", "audio_ref", "asset_rights"})
ASSET_REVIEW_FIELDS = frozenset({"sha256", "license", "permission_ref", "attribution", "rights"})
ROLE_LIMIT = {"background": media_render.MAX_IMAGE_BYTES, "logo": media_render.MAX_IMAGE_BYTES,
              "font": media_render.MAX_FONT_BYTES, "audio": media_render.MAX_AUDIO_BYTES}
ROLE_SUFFIX = {"background": {".png", ".jpg", ".jpeg"}, "logo": {".png", ".jpg", ".jpeg"},
               "font": {".ttf", ".otf"}, "audio": {".wav", ".mp3", ".m4a"}}
MAX_MANIFEST = 150_000
MAX_INVENTORY = 2000
DIR_FLAGS = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW
READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


def _error(reason):
    raise MediaError(reason)


def _exact(value, fields, reason):
    if type(value) is not dict or set(value) != fields:
        _error(reason)


def _text(value, *, optional=False, max_length=1000):
    if optional and value is None:
        return
    if (type(value) is not str or not value.strip() or len(value) > max_length
            or any(ord(c) < 32 or ord(c) == 127 for c in value)):
        _error("invalid evidence or provenance text")


def _uuid(value):
    try:
        uid = UUID(value)
        if str(uid) != value or uid.version not in (4, 5):
            raise ValueError
        return value
    except (ValueError, TypeError, AttributeError):
        _error("invalid stable UUID")


def _sha(value):
    if (type(value) is not str or len(value) != 64 or value == "0"*64
            or any(c not in "0123456789abcdef" for c in value)):
        _error("invalid SHA256")
    return value


def _canonical(value):
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (ValueError, TypeError, UnicodeError, RecursionError):
        _error("invalid canonical JSON")


def _hash(raw):
    return hashlib.sha256(raw).hexdigest()


def manifest_sha256(manifest: dict) -> str:
    """Approval binds the entire canonical immutable manifest and exact media hash."""
    return _hash(_canonical(manifest))


def _utc(at):
    if not isinstance(at, datetime) or at.utcoffset() != timedelta(0):
        _error("explicit UTC preparation/review time required")
    return at.astimezone(timezone.utc)


def _ts(at):
    return _utc(at).isoformat().replace("+00:00", "Z")


def _parse_utc(value):
    try:
        if type(value) is not str or not value.endswith("Z"):
            raise ValueError
        dt = datetime.fromisoformat(value[:-1]+"+00:00")
        if _ts(dt) != value:
            raise ValueError
        return dt
    except (ValueError, TypeError):
        _error("noncanonical UTC evidence time")


def _relative(value):
    if (type(value) is not str or not value or len(value) > 400
            or any(c in value for c in ("\\", ":"))
            or any(ord(c) < 32 or ord(c) == 127 for c in value)):
        _error("invalid local relative path")
    parts = value.split("/")
    if any(part in ("", ".", "..") for part in parts):
        _error("invalid local relative path")
    return parts


def _root_path(root):
    # These are explicit local directories selected by the operator. Reject
    # symlink components via descriptor walk, never follow input symlinks.
    try:
        path = Path(os.path.abspath(os.fspath(root)))
        if not path.is_absolute():
            _error("explicit local directory required")
        return path
    except (TypeError, ValueError, OSError):
        _error("invalid local directory")


@contextmanager
def _open_root(root):
    path = _root_path(root)
    fd = None
    try:
        fd = os.open("/", DIR_FLAGS)
        for part in path.parts[1:]:
            next_fd = os.open(part, DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        yield path, fd
    except MediaError:
        raise
    except OSError:
        _error("local root missing, unsafe or inaccessible")
    finally:
        if fd is not None:
            os.close(fd)


@contextmanager
def _directory(parent_fd, name, *, create=False):
    fd = None
    try:
        if create:
            try:
                os.mkdir(name, mode=0o700, dir_fd=parent_fd)
            except FileExistsError:
                pass
        fd = os.open(name, DIR_FLAGS, dir_fd=parent_fd)
        yield fd
    except MediaError:
        raise
    except OSError:
        _error("local subdirectory missing or unsafe")
    finally:
        if fd is not None:
            os.close(fd)


def _read_at(root_fd, relative, limit):
    parts = _relative(relative)
    try:
        with ExitStack() as stack:
            parent = root_fd
            for part in parts[:-1]:
                parent = stack.enter_context(_directory(parent, part))
            fd = os.open(parts[-1], READ_FLAGS, dir_fd=parent)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                        or not 0 < info.st_size <= limit):
                    _error("local input must be a bounded regular file")
                raw = stream.read(limit+1)
                if len(raw) != info.st_size or len(raw) > limit:
                    _error("local input changed or exceeds limit")
                return raw
    except MediaError:
        raise
    except OSError:
        _error("local input unreadable or unsafe")


def read_local_json(path, limit=1_000_000):
    """Read an explicit local JSON document, rejecting symlinks and duplicate keys."""
    absolute = _root_path(path)
    with _open_root(absolute.parent) as (_, fd):
        raw = _read_at(fd, absolute.name, limit)
    try:
        return content.parse_json(raw)
    except content.ValidationError:
        _error("invalid local JSON document")


def _write_new(parent_fd, name, raw):
    """Exclusive atomic visibility via a same-directory hardlink; no overwrite.

    A crash between publishing media and publishing the manifest deliberately
    leaves an orphan, detected by the next inventory scan (fail closed).
    """
    temp = ".stage-" + str(uuid4())
    created = False
    try:
        fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                     mode=0o600, dir_fd=parent_fd)
        created = True
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temp, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd, follow_symlinks=False)
        os.unlink(temp, dir_fd=parent_fd)
        created = False
        os.fsync(parent_fd)
    except OSError:
        _error("cannot install new immutable draft file")
    finally:
        if created:
            try:
                os.unlink(temp, dir_fd=parent_fd)
            except OSError:
                pass


@contextmanager
def _workspace(repo_root, asset_root, draft_root, *, create=True):
    with _open_root(repo_root) as (repo, _), _open_root(asset_root) as (assets, asset_fd), _open_root(draft_root) as (draft, root_fd):
        if (draft == repo or draft.is_relative_to(repo) or repo.is_relative_to(draft)
                or draft == assets or draft.is_relative_to(assets) or assets.is_relative_to(draft)):
            _error("draft workspace must be separate from repository and asset root")
        lock = None
        try:
            lock = os.open(".media.lock", (os.O_CREAT if create else 0) | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK,
                           mode=0o600, dir_fd=root_fd)
            info = os.fstat(lock)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                _error("unsafe draft lock")
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with _directory(root_fd, "images", create=create) as image_fd, _directory(root_fd, "manifests", create=create) as manifest_fd:
                yield draft, asset_fd, image_fd, manifest_fd
        except MediaError:
            raise
        except OSError:
            _error("draft workspace busy or unsafe")
        finally:
            if lock is not None:
                os.close(lock)


def _media_name(variant_id, kind):
    _uuid(variant_id)
    if kind not in ("card", "video"):
        _error("invalid variant kind")
    return variant_id + (".png" if kind == "card" else ".mp4")


def _rights(rights, *, role, kind, final):
    _exact(rights, RIGHTS_FIELDS, "invalid asset rights fields")
    if any(type(value) is not bool for value in rights.values()):
        _error("asset permissions must be explicit booleans")
    if not rights["derivative"] or (kind == "video" and not rights["synchronization"]):
        _error("local adaptation/synchronization permission required")
    if final and (not rights["telegram"] or not rights["public_github"]):
        _error("Telegram and public repository permission still pending")


def _asset_metadata(asset, role, kind):
    _exact(asset, ASSET_FIELDS, "invalid asset provenance fields")
    _relative(asset["path"])
    if Path(asset["path"]).suffix.lower() not in ROLE_SUFFIX[role]:
        _error("unsupported explicit local asset format")
    _sha(asset["sha256"])
    for key in ("source", "creator", "license", "permission_ref"):
        _text(asset[key])
    _text(asset["attribution"], optional=True, max_length=300)
    _rights(asset["rights"], role=role, kind=kind, final=False)


def _assets(assets, kind):
    expected = {"background", "logo", "font"} | ({"audio"} if kind == "video" else set())
    _exact(assets, expected, "missing or extra local assets")
    for role, asset in assets.items():
        _asset_metadata(asset, role, kind)


def _asset_bytes(asset_fd, assets):
    payload = {}
    for role, asset in assets.items():
        raw = _read_at(asset_fd, asset["path"], ROLE_LIMIT[role])
        if _hash(raw) != asset["sha256"]:
            _error("asset bytes differ from declared SHA256")
        payload[role] = raw
    return payload


def _post_text(post, assets):
    value = content.render_text(post)
    if post["author"] and post["attribution_status"] != "verified":
        value += "\n(Авторство не подтверждено)" if post["attribution_status"] == "unverified" else "\n(Пересказ)"
    credits = list(dict.fromkeys(asset["attribution"] for asset in assets.values() if asset["attribution"] is not None))
    if credits:
        value += "\n\nМатериалы: " + "; ".join(credits)
    return value


def _catalog(catalog, repo_root):
    try:
        content.validate_catalog(catalog, repo_root)
    except content.ValidationError:
        _error("invalid source catalog")
    return {p["id"]: p for p in catalog["posts"]}


def _base_post(posts, post_id):
    _uuid(post_id)
    post = posts.get(post_id)
    if post is None or post["type"] != "text" or post["status"] != "approved":
        _error("variant requires an existing approved text post")
    if content.utf16_units(content.render_text(post)) > content.CAPTION_LIMIT:
        _error("base text exceeds scheduler caption limit")
    return post


def _job(job, posts):
    _exact(job, JOB_FIELDS, "invalid media job fields")
    variant_id, post_id = _uuid(job["variant_id"]), _uuid(job["post_id"])
    plain_ids = {str(uuid5(UUID(pid), "TASK-004/plain")) for pid in posts}
    if variant_id in posts or variant_id in plain_ids:
        _error("variant UUID collides with existing post/plain ID")
    post = _base_post(posts, post_id)
    kind = job["kind"]
    if kind not in ("card", "video"):
        _error("invalid media job kind")
    duration = job["duration_seconds"]
    if kind == "card":
        if duration is not None or job["audio"] is not None:
            _error("card cannot specify video duration or audio")
    elif not video_policy.valid_render_request(duration):
        _error("video duration must be legacy 5, 6, 7 or new 15")
    assets = {k: job[k] for k in ("background", "logo", "font")}
    if kind == "video":
        assets["audio"] = job["audio"]
    _assets(assets, kind)
    return post, assets


def _manifest(manifest):
    _exact(manifest, MANIFEST_FIELDS, "invalid draft manifest fields")
    if type(manifest["schema_version"]) is not int or manifest["schema_version"] != 1 or manifest["status"] != "draft":
        _error("invalid immutable draft manifest version/status")
    _parse_utc(manifest["created_at"])
    _uuid(manifest["post_id"])
    kind = manifest["kind"]
    name = _media_name(manifest["variant_id"], kind)
    if manifest["media"] != "images/" + name:
        _error("invalid draft media name")
    _sha(manifest["post_sha256"])
    _sha(manifest["media_sha256"])
    if not isinstance(manifest["rendered_text"], str) or not manifest["rendered_text"].strip() or content.utf16_units(manifest["rendered_text"]) > content.CAPTION_LIMIT:
        _error("invalid pinned rendered text")
    if (type(manifest["media_size"]) is not int
            or not 0 < manifest["media_size"] <= content.MEDIA_LIMIT["photo" if kind == "card" else "video"]
            or type(manifest["width"]) is not int or type(manifest["height"]) is not int
            or manifest["width"] != media_render.SIZE or manifest["height"] != media_render.SIZE):
        _error("invalid draft dimensions or byte size")
    duration = manifest["duration_seconds"]
    if kind == "card":
        if duration is not None or manifest["audio_present"] is not False:
            _error("card has invalid video/audio metadata")
    elif not video_policy.valid_duration(duration) or manifest["audio_present"] is not True:
        _error("video has invalid duration/audio metadata")
    _assets(manifest["assets"], kind)
    if manifest["renderer"] != {"pillow": media_render.PILLOW_VERSION, "ffmpeg": None if kind == "card" else media_render.FFMPEG_VERSION}:
        _error("draft renderer profile mismatch")
    return name


def _inventory(image_fd, manifest_fd):
    manifests, expected_media = {}, set()
    try:
        names = os.listdir(manifest_fd)
        if len(names) > MAX_INVENTORY:
            _error("draft inventory too large; archive policy required")
        for name in names:
            if not name.endswith(".json"):
                _error("unexpected or incomplete draft manifest")
            raw = _read_at(manifest_fd, name, MAX_MANIFEST)
            try:
                data = content.parse_json(raw)
            except content.ValidationError:
                _error("invalid draft manifest JSON")
            expected = _manifest(data)
            if name != data["variant_id"]+".json":
                _error("manifest filename and identity mismatch")
            info = os.stat(expected, dir_fd=image_fd, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != data["media_size"]:
                _error("draft media missing, changed or unsafe")
            expected_media.add(expected)
            manifests[data["variant_id"]] = data
        if set(os.listdir(image_fd)) != expected_media:
            _error("orphaned/incomplete draft files; human inventory reconciliation required")
        return manifests
    except MediaError:
        raise
    except OSError:
        _error("draft inventory unreadable")


def prepare_batch(catalog: dict, repo_root: Path, asset_root: Path, draft_root: Path, jobs: list, *, at: datetime) -> list:
    """Prepare immutable drafts only; quota counts successful drafts per workspace and MSK start day.

    All local assets have explicit SHA/provenance and declared local rights.
    Telegram and public-repository rights may remain pending at draft stage.
    """
    at = _utc(at)
    posts = _catalog(catalog, repo_root)
    if type(jobs) is not list or not 0 < len(jobs) <= sum(LIMITS.values()):
        _error("batch must contain 1–20 explicit media jobs")
    parsed = [(job, *_job(job, posts)) for job in jobs]
    ids = {job["variant_id"] for job, _, _ in parsed}
    post_kinds = {(job["post_id"], job["kind"]) for job, _, _ in parsed}
    if len(ids) != len(jobs) or len(post_kinds) != len(jobs):
        _error("duplicate variant or post/type in batch")
    requested = Counter(job["kind"] for job, _, _ in parsed)
    with _workspace(repo_root, asset_root, draft_root) as (draft, asset_fd, image_fd, manifest_fd):
        inventory = _inventory(image_fd, manifest_fd)
        if ids.intersection(inventory) or len(inventory)+len(jobs) > MAX_INVENTORY:
            _error("variant already exists or workspace requires archiving")
        day = at.astimezone(MSK).date()
        if any(_parse_utc(m["created_at"]) > at for m in inventory.values()):
            _error("preparation clock moved backwards")
        used = Counter(m["kind"] for m in inventory.values() if _parse_utc(m["created_at"]).astimezone(MSK).date() == day)
        if any(used[k]+requested[k] > LIMITS[k] for k in LIMITS):
            _error("daily local draft preparation limit exceeded")
        manifests = []
        for job, post, assets in parsed:
            payload = _asset_bytes(asset_fd, assets)
            text = _post_text(post, assets)
            card = media_render.render_card(payload["background"], payload["logo"], payload["font"], text, primary_text=post["text"])
            kind = job["kind"]
            if kind == "video":
                audio = media_render.normalize_soundtrack(payload["audio"], Path(assets["audio"]["path"]).suffix.lower(),
                    job["duration_seconds"], scratch_root=draft)
                raw = media_render.render_video(card, audio, job["duration_seconds"], scratch_root=draft)
                inspected = media_render.inspect_video(raw, scratch_root=draft)
            else:
                raw = card
                inspected = media_render.inspect_card(raw)
            name = _media_name(job["variant_id"], kind)
            manifest = {
                "schema_version": 1, "status": "draft", "created_at": _ts(at),
                "variant_id": job["variant_id"], "post_id": post["id"], "kind": kind,
                "post_sha256": content.content_digest(post), "rendered_text": text,
                "media": "images/" + name, "media_sha256": _hash(raw), "media_size": len(raw),
                "duration_seconds": inspected.duration_seconds,
                "width": inspected.width, "height": inspected.height, "audio_present": inspected.audio_present,
                "assets": json.loads(_canonical(assets)),
                "renderer": {"pillow": media_render.PILLOW_VERSION, "ffmpeg": media_render.FFMPEG_VERSION if kind == "video" else None},
            }
            _manifest(manifest)
            canonical = _canonical(manifest)+b"\n"
            if len(canonical) > MAX_MANIFEST:
                _error("draft manifest exceeds size budget")
            _write_new(image_fd, name, raw)
            _write_new(manifest_fd, job["variant_id"]+".json", canonical)
            manifests.append(manifest)
        return manifests


def _review(evidence, manifest, now):
    _exact(evidence, EVIDENCE_FIELDS, "invalid explicit approval evidence")
    if (evidence["variant_id"] != manifest["variant_id"] or evidence["post_id"] != manifest["post_id"]
            or evidence["media_sha256"] != manifest["media_sha256"]
            or evidence["manifest_sha256"] != manifest_sha256(manifest)):
        _error("review evidence not bound to exact draft, quote and bytes")
    reviewed_at = _parse_utc(evidence["reviewed_at"])
    if reviewed_at < _parse_utc(manifest["created_at"]) or reviewed_at > now:
        _error("review evidence time invalid")
    for key in ("reviewed_by", "editorial_ref", "visual_ref", "rights_ref"):
        _text(evidence[key])
    if not all(evidence[k] is True for k in ("editorial_approved", "visual_approved", "rights_approved", "logo_approved")):
        _error("human editorial, visual, rights and logo review required")
    if manifest["kind"] == "video":
        if evidence["audio_approved"] is not True:
            _error("human audio review required")
        _text(evidence["audio_ref"])
    elif evidence["audio_approved"] is not False or evidence["audio_ref"] is not None:
        _error("card approval cannot assert audio review")
    rights = evidence["asset_rights"]
    _exact(rights, set(manifest["assets"]), "approval must cover every original asset")
    for role, asset in manifest["assets"].items():
        reviewed = rights[role]
        _exact(reviewed, ASSET_REVIEW_FIELDS, "invalid asset approval fields")
        if reviewed["sha256"] != asset["sha256"] or reviewed["attribution"] != asset["attribution"]:
            _error("asset approval must bind identical bytes and visible credit")
        _text(reviewed["license"])
        _text(reviewed["permission_ref"])
        _rights(reviewed["rights"], role=role, kind=manifest["kind"], final=True)


def export_approved(catalog: dict, repo_root: Path, asset_root: Path, draft_root: Path, evidence_list: list, *, at: datetime) -> list:
    """Return exact TASK-004 variant metadata only after explicit human evidence.

    No persistence, asset copying, catalog mutation, or send. Export metadata
    refers to the byte-identical images/ paths in the reviewed workspace; a
    separate owner-approved content PR must copy files, retain evidence, verify
    rights, and pin the content commit for a future publisher.
    """
    now = _utc(at)
    posts = _catalog(catalog, repo_root)
    if type(evidence_list) is not list or not evidence_list or len(evidence_list) > MAX_INVENTORY:
        _error("explicit nonempty approval evidence list required")
    with _workspace(repo_root, asset_root, draft_root, create=False) as (draft, asset_fd, image_fd, manifest_fd):
        inventory = _inventory(image_fd, manifest_fd)
        variants = []
        seen = set()
        for evidence in evidence_list:
            _exact(evidence, EVIDENCE_FIELDS, "invalid explicit approval evidence")
            variant_id = _uuid(evidence["variant_id"])
            if variant_id in seen or variant_id not in inventory:
                _error("duplicate or unknown reviewed variant")
            manifest = inventory[variant_id]
            _review(evidence, manifest, now)
            post = _base_post(posts, manifest["post_id"])
            if (content.content_digest(post) != manifest["post_sha256"]
                    or _post_text(post, manifest["assets"]) != manifest["rendered_text"]
                    or variant_id in posts or variant_id in {str(uuid5(UUID(pid), "TASK-004/plain")) for pid in posts}):
                _error("source post or attribution changed after preparation")
            _asset_bytes(asset_fd, manifest["assets"])
            raw = _read_at(image_fd, _media_name(variant_id, manifest["kind"]),
                           content.MEDIA_LIMIT["photo" if manifest["kind"] == "card" else "video"])
            if _hash(raw) != manifest["media_sha256"]:
                _error("reviewed media bytes changed")
            inspection = (media_render.inspect_card(raw) if manifest["kind"] == "card"
                          else media_render.inspect_video(raw, scratch_root=draft))
            if ((inspection.width, inspection.height, inspection.duration_seconds, inspection.audio_present)
                    != (manifest["width"], manifest["height"], manifest["duration_seconds"], manifest["audio_present"])):
                _error("reviewed media technical profile changed")
            variants.append({
                "variant_id": variant_id, "post_id": post["id"], "variant_type": manifest["kind"],
                "media": manifest["media"], "media_sha256": manifest["media_sha256"], "status": "approved",
                "editorial_approved": True, "rights_approved": True, "logo_approved": True,
                "duration_seconds": inspection.duration_seconds, "audio_approved": inspection.audio_present,
            })
            seen.add(variant_id)
        return variants
