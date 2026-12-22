"""TASK-012A: fixture-only, immutable daily content bundle rotation.

No network, scheduler, Telegram, Git, actual approval verification or cleanup.
Cooperating processes only; an OS owner can tamper with both head and anchor.
Persistent hosting, external high-water witness, source rights review and
migration from real publication history remain separate release requirements.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from . import content, media_render, scheduler

MSK = ZoneInfo("Europe/Moscow")
POST_COUNT = 100
CARD_COUNT = 15
VIDEO_COUNT = 5
MAX_HISTORY = 366  # no rollover: require reviewed retention/capacity plan
MAX_SNAPSHOTS = 400
MAX_SEED_POSTS = 100_000
MAX_METADATA_BYTES = 40 * 1024 * 1024
MAX_STORED_BYTES = 8 * 1024**3  # logical fixture budget, not free disk guarantee
REPO_ROOT = Path(__file__).resolve().parents[2]
ROOT_FILES = {"active.json", "anchor.json", "seed.json", "snapshots"}
BUNDLE_FILES = {"manifest.json", "quotes.csv", "content", "variants.json", "images"}
FIXED_FILES = {"quotes.csv", "content/posts.json", "variants.json"}


class RotationError(ValueError):
    """Fixed diagnostic. Never include a path, quote, credential or raw error."""


def _fail(reason="fixture rotation uncertain; stop and inspect"):
    raise RotationError(reason)


def _canonical(value):
    try:
        raw = (json.dumps(value, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")
    except (ValueError, TypeError, UnicodeError, RecursionError):
        _fail("invalid fixture metadata")
    if len(raw) > MAX_METADATA_BYTES:
        _fail("fixture metadata exceeds budget")
    return raw


def _decode(raw):
    obj = content.parse_json(raw)
    if _canonical(obj) != raw:
        _fail("fixture metadata is not canonical")
    return obj


def _hash(raw):
    return hashlib.sha256(raw).hexdigest()


def _sha(value):
    if (type(value) is not str or len(value) != 64 or value == "0" * 64
            or any(c not in "0123456789abcdef" for c in value)):
        _fail("invalid digest")
    return value


def _uuid(value):
    try:
        parsed = UUID(value)
        if str(parsed) != value or parsed.version not in (4, 5):
            raise ValueError
        return value
    except (ValueError, TypeError, AttributeError):
        _fail("invalid identity")


def _day(value):
    try:
        if type(value) is not str or date.fromisoformat(value).isoformat() != value:
            raise ValueError
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        _fail("invalid Moscow calendar day")


def _today(at):
    if (not isinstance(at, datetime) or at.tzinfo is None
            or at.utcoffset() != timedelta(0)):
        _fail("explicit UTC fixture clock required")
    return at.astimezone(MSK).date()


def _exact(value, keys):
    if type(value) is not dict or set(value) != set(keys):
        _fail("invalid fixture metadata fields")


def _directory(path):
    path = Path(path).absolute()
    if path != path.resolve(strict=True):
        _fail("fixture path must not traverse symlinks")
    if path == REPO_ROOT or REPO_ROOT in path.parents or path in REPO_ROOT.parents:
        _fail("fixture workspace must be outside checkout")
    if any((p / ".git").exists() or (p / ".git").is_symlink()
           for p in (path, *path.parents)):
        _fail("fixture workspace must be outside worktrees")
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        _fail("fixture directory must be owned and mode 0700")
    return path


def _names(path, expected):
    _directory(path)
    if {p.name for p in path.iterdir()} != set(expected):
        _fail("unexpected or incomplete fixture directory")


def _file_info(path):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
        _fail("fixture file must be owned, regular, unlinked and mode 0600")
    return info


def _read(path, limit=MAX_METADATA_BYTES):
    before = _file_info(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        after = os.fstat(fd)
        if ((before.st_dev, before.st_ino) != (after.st_dev, after.st_ino)
                or before.st_size != after.st_size or not 0 < after.st_size <= limit):
            _fail("fixture file replaced, empty or oversized")
        with os.fdopen(fd, "rb", closefd=False) as handle:
            raw = handle.read(limit + 1)
        final = os.fstat(fd)
        if (len(raw) != after.st_size or final.st_size != after.st_size
                or final.st_mtime_ns != after.st_mtime_ns):
            _fail("fixture file changed or incomplete")
        return raw
    finally:
        os.close(fd)


def _write_new(path, raw):
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb", closefd=False) as handle:
            handle.write(raw)
            handle.flush()
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_dir(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _replace_file(root, name, raw):
    # A leftover temporary file or divergence between pointer and anchor
    # intentionally blocks future operations. Never repair/reset automatically.
    temp = root / (".pending-" + str(uuid4()))
    _write_new(temp, raw)
    _file_info(root / name)
    os.replace(temp, root / name)
    _fsync_dir(root)


def _text_key(text):
    return _hash(content.normalized_text(text).encode("utf-8"))


def _unique(values):
    if len(values) != len(set(values)):
        _fail("duplicate fixture identities, texts or media")
    return sorted(values)


def _index(posts, variants):
    ids = [p["id"] for p in posts]
    ids += [scheduler._plain_id(p["id"]) for p in posts]
    ids += [v["variant_id"] for v in variants]
    return {"ids": _unique(ids),
            "texts": _unique([_text_key(p["text"]) for p in posts if p["text"]]),
            "media": _unique([v["media_sha256"] for v in variants])}


def _check_index(obj):
    _exact(obj, {"ids", "texts", "media"})
    for key, validator in (("ids", _uuid), ("texts", _sha), ("media", _sha)):
        values = obj[key]
        if type(values) is not list:
            _fail("invalid fixture history index")
        for value in values:
            validator(value)
        if values != _unique(values):
            _fail("noncanonical fixture history index")


def _merge_seen(seen, index):
    _check_index(index)
    for key, values in index.items():
        if seen[key].intersection(values):
            _fail("fixture batch repeats prior identity, normalized text or media")
        seen[key].update(values)


def _csv(catalog):
    # Match the historic unescaped semicolon line grammar; reject rather than
    # silently alter ambiguous text/author. Media remain separate variants and
    # are NOT extra rows. This export cannot be independently used to publish.
    lines = []
    for post in catalog["posts"]:
        fields = (post["text"], post["author"] or "")
        # Refuse a non-normalized approved draft instead of changing only the
        # CSV after review and breaking equality with the canonical catalog,
        # rendered media and hashes. The editor must normalize before approval.
        if any("—" in value for value in fields):
            _fail("new fixture text and author must use en dash")
        if any(value != value.strip() or ";" in value or '"' in value or len(value.splitlines()) > 1
               or any(ch in value for ch in "\r\n\t\v\f\x1c\x1d\x1e\x85\u2028\u2029")
               for value in fields):
            _fail("ambiguous legacy CSV field; review combined bundle")
        lines.append(";".join(fields))
    return ("\n".join(lines) + "\n").encode("utf-8")


def _variants(catalog, variants, root):
    content.validate_catalog(catalog, root)
    posts = catalog["posts"]
    if len(posts) != POST_COUNT or any(p["type"] != "text" or p["status"] != "approved" for p in posts):
        _fail("exactly 100 approved base text posts required")
    if type(variants) is not list or len(variants) != CARD_COUNT + VIDEO_COUNT:
        _fail("exactly 15 cards and 5 videos required")
    eligible = scheduler.validate_variants(variants, catalog)
    if sum(map(len, eligible.values())) != len(variants) or len(eligible) != len(variants):
        _fail("each media variant must be approved and bind a distinct post")
    media = {}
    counts = {"card": 0, "video": 0}
    for v in variants:
        kind = v["variant_type"]
        filename = v["variant_id"] + (".png" if kind == "card" else ".mp4")
        rel = "images/" + filename
        if v["media"] != rel or rel in media:
            _fail("unexpected media path or repeated filename")
        counts[kind] += 1
        if content.utf16_units(content.render_text(next(p for p in posts if p["id"] == v["post_id"]))) > content.CAPTION_LIMIT:
            _fail("media post exceeds caption budget")
        media[rel] = v
    if counts != {"card": CARD_COUNT, "video": VIDEO_COUNT}:
        _fail("exactly 15 cards and 5 videos required")
    return media, _index(posts, variants)


def _inspect(v, raw, scratch):
    # Header checks alone insufficient; real decoder verifies dimensions,
    # duration, decoded non-silent audio, formats and frame counts.
    kind = v["variant_type"]
    expected = "photo" if kind == "card" else "video"
    suffix = ".png" if kind == "card" else ".mp4"
    if not content._signature_ok(suffix, raw[:16], len(raw)):
        _fail("invalid media signature")
    if _hash(raw) != v["media_sha256"]:
        _fail("media bytes differ from approved digest")
    inspection = (media_render.inspect_card(raw) if expected == "photo"
                  else media_render.inspect_video(raw, scratch_root=scratch))
    if (inspection.kind != kind or inspection.width != media_render.SIZE
            or inspection.height != media_render.SIZE
            or inspection.audio_present is not v["audio_approved"]
            or inspection.duration_seconds != v["duration_seconds"]):
        _fail("actual decoded media differs from approved metadata")


def _file_record(raw):
    return {"sha256": _hash(raw), "size": len(raw)}


def _check_file_record(record, raw):
    _exact(record, {"sha256", "size"})
    if type(record["size"]) is not int or record != _file_record(raw):
        _fail("fixture snapshot file digest or size mismatch")


def _bundle(root, manifest_id, *, inspect_scratch=None):
    """Always reread all pinned bytes including the derived CSV.

    Activation re-decodes even manually inserted digest-addressed fixture data;
    ordinary history/readback checks rehash without replaying the decoder.
    """
    _sha(manifest_id)
    _names(root, BUNDLE_FILES)
    _names(root / "content", {"posts.json"})
    raw_manifest = _read(root / "manifest.json")
    if _hash(raw_manifest) != manifest_id:
        _fail("fixture manifest digest mismatch")
    manifest = _decode(raw_manifest)
    _exact(manifest, {"format", "day", "previous_head", "files", "index"})
    if type(manifest["format"]) is not int or manifest["format"] != 1:
        _fail("unsupported fixture manifest format")
    _day(manifest["day"])
    _sha(manifest["previous_head"])
    catalog_raw = _read(root / "content/posts.json")
    variants_raw = _read(root / "variants.json")
    csv_raw = _read(root / "quotes.csv")
    catalog = _decode(catalog_raw)
    variants = _decode(variants_raw)
    media, index = _variants(catalog, variants, root)
    if csv_raw != _csv(catalog) or index != manifest["index"]:
        _fail("fixture derived CSV or dedup index differs")
    _check_index(manifest["index"])
    _exact(manifest["files"], FIXED_FILES | set(media))
    _names(root / "images", {Path(path).name for path in media})
    for rel, raw in (("content/posts.json", catalog_raw), ("variants.json", variants_raw), ("quotes.csv", csv_raw)):
        _check_file_record(manifest["files"][rel], raw)
    for rel, v in media.items():
        kind = "photo" if v["variant_type"] == "card" else "video"
        raw = _read(root / rel, content.MEDIA_LIMIT[kind])
        _check_file_record(manifest["files"][rel], raw)
        if _hash(raw) != v["media_sha256"] or not content._signature_ok(Path(rel).suffix, raw[:16], len(raw)):
            _fail("fixture media no longer matches pinned approval")
        if inspect_scratch is not None:
            _inspect(v, raw, inspect_scratch)
    return manifest


@dataclass(frozen=True)
class RotationView:
    head_sha256: str
    store_id: str
    target_day: str | None
    manifest_id: str | None
    snapshot_root: Path | None
    history: tuple[str, ...]


class DailyRotation:
    """Explicit local fixture. No deletion, automatic scheduling or live gate.

    All accepted snapshots remain available, including ones referenced by old
    pinned plans; no production state integration or safe GC exists here.
    Root/pointer/anchor rollback together after process restart needs an
    independent external witness; do not treat local hashes as signatures.
    """

    def __init__(self, directory):
        try:
            self.root = _directory(directory)
            info = self.root.stat()
            self._inode = (info.st_dev, info.st_ino)
            self._seen_id = None
            self._seen_seed = None
            self._seen_history = None
            with self._locked():
                self._checked()
        except (OSError, ValueError, TypeError, KeyError, OverflowError) as error:
            if isinstance(error, RotationError):
                raise
            _fail()

    @classmethod
    def initialize(cls, directory, *, baseline_catalog, baseline_media_sha256,
                   confirm_fixture=False):
        if confirm_fixture is not True:
            _fail("explicit offline initialization approval required")
        try:
            root = _directory(directory)
            content.validate_catalog(baseline_catalog, REPO_ROOT)
            posts = baseline_catalog["posts"]
            if not 0 < len(posts) <= MAX_SEED_POSTS:
                _fail("explicit nonempty baseline catalog required")
            if type(baseline_media_sha256) is not list or len(baseline_media_sha256) > MAX_SEED_POSTS:
                _fail("explicit baseline media hash list required")
            index = _index(posts, [])
            index["media"] = _unique([_sha(value) for value in baseline_media_sha256])
            _check_index(index)
            seed = {"format": 1, "catalog_sha256": _hash(_canonical(baseline_catalog)), "index": index}
            seed_raw = _canonical(seed)
            pointer = {"format": 1, "store_id": str(uuid4()), "seed_sha256": _hash(seed_raw), "history": []}
            pointer_raw = _canonical(pointer)
            fd = os.open(root, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if any(root.iterdir()):
                    _fail("fixture root must be empty; never reset")
                snapshots = root / "snapshots"
                snapshots.mkdir(mode=0o700)
                _fsync_dir(snapshots)
                _write_new(root / "seed.json", seed_raw)
                _write_new(root / "active.json", pointer_raw)
                _write_new(root / "anchor.json", _canonical({"head_sha256": _hash(pointer_raw)}))
                _fsync_dir(root)
            finally:
                os.close(fd)
            return cls(root)
        except (OSError, ValueError, TypeError, KeyError, OverflowError) as error:
            if isinstance(error, RotationError):
                raise
            _fail("fixture initialization failed; never retry/reset")

    @contextmanager
    def _locked(self):
        try:
            _directory(self.root)
            fd = os.open(self.root, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
            try:
                info = os.fstat(fd)
                if (info.st_dev, info.st_ino) != self._inode:
                    _fail("fixture root replaced")
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                yield
            finally:
                os.close(fd)
        except (OSError, TypeError, KeyError, ValueError, OverflowError) as error:
            if isinstance(error, RotationError):
                raise
            _fail("fixture busy, invalid or uncertain; stop and inspect")

    def _checked(self):
        _names(self.root, ROOT_FILES)
        snapshots = _directory(self.root / "snapshots")
        raw = _read(self.root / "active.json")
        head = _hash(raw)
        pointer = _decode(raw)
        anchor = _decode(_read(self.root / "anchor.json"))
        if anchor != {"head_sha256": head}:
            _fail("fixture pointer and high-water anchor disagree")
        _exact(pointer, {"format", "store_id", "seed_sha256", "history"})
        if type(pointer["format"]) is not int or pointer["format"] != 1:
            _fail("unsupported fixture pointer format")
        store_id = _uuid(pointer["store_id"])
        seed_raw = _read(self.root / "seed.json")
        seed_sha = _sha(pointer["seed_sha256"])
        if _hash(seed_raw) != seed_sha:
            _fail("fixture baseline seed digest changed")
        seed = _decode(seed_raw)
        _exact(seed, {"format", "catalog_sha256", "index"})
        if type(seed["format"]) is not int or seed["format"] != 1:
            _fail("unsupported baseline seed")
        _sha(seed["catalog_sha256"])
        _check_index(seed["index"])
        if not seed["index"]["ids"]:
            _fail("missing baseline identities")
        seen = {"ids": set(), "texts": set(), "media": set()}
        _merge_seen(seen, seed["index"])
        history = pointer["history"]
        if type(history) is not list or len(history) > MAX_HISTORY:
            _fail("fixture history limit exceeded")
        preceding = {**pointer, "history": []}
        previous_day = date.min
        manifests = []
        for record in history:
            _exact(record, {"day", "manifest_id"})
            target_day = _day(record["day"])
            manifest_id = _sha(record["manifest_id"])
            manifest = _bundle(snapshots / manifest_id, manifest_id)
            if (target_day <= previous_day or manifest["day"] != record["day"]
                    or manifest["previous_head"] != _hash(_canonical(preceding))):
                _fail("fixture history ancestry or day mismatch")
            _merge_seen(seen, manifest["index"])
            preceding["history"].append(record)
            previous_day = target_day
            manifests.append(manifest_id)
        if self._seen_id is not None and (store_id != self._seen_id or seed_sha != self._seen_seed
                or tuple(manifests[:len(self._seen_history)]) != self._seen_history):
            _fail("fixture witnessed history rolled back or replaced")
        self._seen_id, self._seen_seed, self._seen_history = store_id, seed_sha, tuple(manifests)
        last = history[-1] if history else None
        view = RotationView(head, store_id, last["day"] if last else None,
                            last["manifest_id"] if last else None,
                            snapshots / last["manifest_id"] if last else None, tuple(manifests))
        return view, pointer, seen

    def read(self):
        with self._locked():
            return self._checked()[0]

    def read_pinned(self, manifest_id):
        """Resolve only a previously activated, verified immutable snapshot."""
        _sha(manifest_id)
        with self._locked():
            view, _, _ = self._checked()
            if manifest_id not in view.history:
                _fail("fixture snapshot is not in approved history")
            return self.root / "snapshots" / manifest_id

    def _budget(self):
        # Account for EVERY staged/accepted fixture bundle, not just active ones.
        snapshots = self.root / "snapshots"
        total = 0
        count = 0
        for child in snapshots.iterdir():
            _sha(child.name)
            _names(child, BUNDLE_FILES)
            _names(child / "content", {"posts.json"})
            _directory(child / "images")
            files = [child / "manifest.json", child / "quotes.csv", child / "variants.json",
                     child / "content/posts.json", *list((child / "images").iterdir())]
            if len(files) != 4 + CARD_COUNT + VIDEO_COUNT:
                _fail("unexpected staged bundle file count")
            total += sum(_file_info(p).st_size for p in files)
            count += 1
            if count >= MAX_SNAPSHOTS or total >= MAX_STORED_BYTES:
                _fail("fixture retention capacity exhausted; never delete automatically")
        return total

    def stage(self, catalog, variants, candidate_root, *, target_day, at, expected_head,
              confirm_fixture=False):
        """Stage a fully decoded copy, leaving active pointer unchanged.

        Returns a manifest SHA-256 for explicit human fixture review. The
        supplied metadata must already represent reviewed candidate variations;
        this function cannot establish genuine licensing/editorial authority.
        """
        if confirm_fixture is not True:
            _fail("explicit offline stage approval required")
        target = _day(target_day)
        if _today(at) + timedelta(days=1) != target:
            _fail("stage only on Moscow day before target")
        _sha(expected_head)
        with self._locked():
            view, pointer, seen = self._checked()
            if view.head_sha256 != expected_head:
                _fail("fixture CAS conflict")
            if view.target_day is not None and target <= _day(view.target_day):
                _fail("fixture day cannot move backwards")
            if len(pointer["history"]) >= MAX_HISTORY:
                _fail("fixture history budget exhausted")
            candidate = _directory(candidate_root)
            if candidate == self.root or self.root in candidate.parents or candidate in self.root.parents:
                _fail("candidate and fixture workspace must be separate")
            # Freeze input dataclasses/metadata via canonical byte round-trip.
            catalog_raw, variants_raw = _canonical(catalog), _canonical(variants)
            catalog, variants = _decode(catalog_raw), _decode(variants_raw)
            media, index = _variants(catalog, variants, candidate)
            _merge_seen(seen, index)
            _names(candidate / "images", {Path(rel).name for rel in media})
            csv_raw = _csv(catalog)
            available = MAX_STORED_BYTES - self._budget()
            estimated = (len(catalog_raw) + len(variants_raw) + len(csv_raw)
                         + sum(_file_info(candidate / rel).st_size for rel in media))
            if estimated + MAX_METADATA_BYTES > available:
                _fail("fixture retention capacity exhausted; never delete automatically")
            snapshots = self.root / "snapshots"
            # All work is confined to this owned temporary directory. If the
            # process dies mid-stage, the old pointer is unmodified; no automatic
            # recovery or promotion of arbitrary leftover temp material.
            with tempfile.TemporaryDirectory(prefix=".staging-", dir=snapshots) as tmp:
                temp = Path(tmp)
                (temp / "images").mkdir(mode=0o700)
                (temp / "content").mkdir(mode=0o700)
                files = {}
                written = 0
                for rel, raw in (("content/posts.json", catalog_raw), ("variants.json", variants_raw), ("quotes.csv", csv_raw)):
                    _write_new(temp / rel, raw)
                    files[rel] = _file_record(raw)
                    written += len(raw)
                for rel, v in media.items():
                    kind = "photo" if v["variant_type"] == "card" else "video"
                    raw = _read(candidate / rel, content.MEDIA_LIMIT[kind])
                    _inspect(v, raw, temp)
                    if written + len(raw) + MAX_METADATA_BYTES > available:
                        _fail("fixture batch exceeds retention budget")
                    _write_new(temp / rel, raw)
                    files[rel] = _file_record(raw)
                    written += len(raw)
                manifest = {"format": 1, "day": target_day, "previous_head": expected_head,
                            "files": files, "index": index}
                manifest_raw = _canonical(manifest)
                manifest_id = _hash(manifest_raw)
                _write_new(temp / "manifest.json", manifest_raw)
                _bundle(temp, manifest_id)
                _fsync_dir(temp / "images")
                _fsync_dir(temp / "content")
                _fsync_dir(temp)
                final = snapshots / manifest_id
                if final.exists() or final.is_symlink():
                    if _bundle(final, manifest_id) != manifest:
                        _fail("conflicting staged fixture")
                else:
                    os.rename(temp, final)
                    _fsync_dir(snapshots)
                return manifest_id

    def activate(self, manifest_id, *, reviewed_digest, at, expected_head, confirm_fixture=False):
        """Atomic active pointer replacement for the exact reviewed fixture.

        The operator's explicit digest-bound declaration is simulated approval,
        not evidence of real content rights. A crash/ack loss after pointer
        replacement and before anchor/readback requires manual investigation.
        Fully committed pointer+anchor may be consistent despite a lost reply;
        the caller must reconcile, not assume a separate publisher HOLD here.
        """
        if confirm_fixture is not True:
            _fail("explicit offline activation approval required")
        _sha(manifest_id)
        if _sha(reviewed_digest) != manifest_id:
            _fail("review digest does not pin exact staged snapshot")
        _sha(expected_head)
        today = _today(at).isoformat()
        with self._locked():
            view, pointer, seen = self._checked()
            if view.head_sha256 != expected_head:
                _fail("fixture CAS conflict")
            if view.target_day == today and view.manifest_id == manifest_id:
                return view  # exact same-day replay; no write, no new snapshot
            if view.target_day is not None and _day(view.target_day) >= _day(today):
                _fail("already activated on this Moscow calendar day")
            if len(pointer["history"]) >= MAX_HISTORY:
                _fail("fixture history budget exhausted")
            manifest = _bundle(self.root / "snapshots" / manifest_id, manifest_id,
                               inspect_scratch=self.root / "snapshots")
            if manifest["day"] != today or manifest["previous_head"] != expected_head:
                _fail("fixture staged for a different date or prior head")
            _merge_seen(seen, manifest["index"])
            candidate = {**pointer, "history": [*pointer["history"], {"day": today, "manifest_id": manifest_id}]}
            raw = _canonical(candidate)
            # Guard BEFORE pointer write: old state and staged bytes verified.
            # Separate commits are intentional and mismatch stops all access.
            _replace_file(self.root, "active.json", raw)
            _replace_file(self.root, "anchor.json", _canonical({"head_sha256": _hash(raw)}))
            actual, _, _ = self._checked()
            if actual.head_sha256 != _hash(raw) or actual.manifest_id != manifest_id:
                _fail("fixture activation readback uncertain")
            return actual
