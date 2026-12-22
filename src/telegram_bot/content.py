"""Strict, offline content loading and validation (TASK-001, schema v1)."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import stat
import sys
import unicodedata
from uuid import UUID

SCHEMA_VERSION = 1
TYPES = frozenset({"text", "photo", "animation", "video"})
STATUSES = frozenset({"draft", "approved", "paused", "archived"})
ATTRIBUTION = frozenset({"unverified", "verified", "paraphrase"})
CTA_POLICIES = frozenset({"inherit", "never"})
POST_FIELDS = frozenset({
    "id", "type", "text", "author", "source", "attribution_status",
    "media", "status", "tags", "cta_policy",
})
MEDIA_TYPES = {
    ".jpg": "photo", ".jpeg": "photo", ".png": "photo", ".webp": "photo",
    ".gif": "animation", ".mp4": "video",
}
# Conservative local preflight ceilings; no promise of API acceptance.
MEDIA_LIMIT = {"photo": 10_000_000, "animation": 50_000_000, "video": 50_000_000}
TEXT_LIMIT = 4096
CAPTION_LIMIT = 1024


class ValidationError(ValueError):
    """Diagnostic without raw user-supplied values or environment contents."""


def _fail(where: str, reason: str) -> None:
    raise ValidationError(f"{where}: {reason}")


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            _fail("JSON", "duplicate object key")
        result[key] = value
    return result


def _constant(_value):
    _fail("JSON", "non-finite number")


def parse_json(raw: bytes):
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_object,
                          parse_constant=_constant)
    except UnicodeError:
        _fail("JSON", "invalid UTF-8")
    except json.JSONDecodeError as error:
        _fail("JSON", f"syntax error at line {error.lineno}, column {error.colno}")
    except RecursionError:
        _fail("JSON", "nesting too deep")
    except ValidationError:
        raise
    except ValueError:
        _fail("JSON", "invalid value")


def _string(value, where: str, *, empty: bool = False) -> str:
    if not isinstance(value, str):
        _fail(where, "expected string")
    if (not empty and not value.strip()) or (value and not value.strip()):
        _fail(where, "empty or whitespace-only string")
    # Space/newline/tab are useful text; disallow surrogates and control bytes.
    if any(unicodedata.category(char) in {"Cc", "Cs"} and char not in "\n\t"
           for char in value):
        _fail(where, "invalid Unicode/control character")
    return value


def _optional_string(value, where: str):
    return None if value is None else _string(value, where)


def _enum(value, allowed, where: str):
    if not isinstance(value, str) or value not in allowed:
        _fail(where, "unsupported value")


def normalized_text(text: str) -> str:
    """Case/compatibility/whitespace insensitive text key (not a semantic match)."""
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def utf16_units(text: str) -> int:
    """Conservative Telegram length budget, including astral characters."""
    return len(text.encode("utf-16-le")) // 2


def render_text(post: dict) -> str:
    """Plain text; owner requests en dash in delivered text and author line.

    Keep stored text/IDs/digests unchanged. Normalize typography only when
    constructing the displayed payload (also used for new card rendering).
    """
    return "\n".join(part.replace("—", "–")
                     for part in (post["text"],
                                  f"– {post['author']}" if post["author"] else "")
                     if part)


def content_digest(post: dict) -> str:
    """Hash canonical post fields excluding immutable identity, not attached bytes.

    Future publisher must additionally pin the content commit containing media.
    """
    payload = {key: value for key, value in post.items() if key != "id"}
    data = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def _signature_ok(suffix: str, head: bytes, size: int) -> bool:
    if suffix in (".jpg", ".jpeg"):
        return head.startswith(b"\xff\xd8\xff")
    if suffix == ".png":
        return head.startswith(b"\x89PNG\r\n\x1a\n")
    if suffix == ".webp":
        return len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP"
    if suffix == ".gif":
        return head.startswith((b"GIF87a", b"GIF89a"))
    if suffix == ".mp4":
        return (len(head) >= 12 and head[4:8] == b"ftyp"
                and 12 <= int.from_bytes(head[:4], "big") <= size)
    return False


def validate_media(path, kind: str, repo_root: Path, where: str) -> None:
    path = _string(path, where)
    parts = path.split("/")
    if (len(parts) < 2 or parts[0] != "images"
            or any(part in ("", ".", "..") for part in parts)
            or any(char in path for char in ("\\", ":", "\n", "\t"))):
        _fail(where, "expected a contained POSIX images/ relative path")
    suffix = PurePosixPath(path).suffix.lower()
    if MEDIA_TYPES.get(suffix) != kind:
        _fail(where, "unsupported extension or media type mismatch")
    try:
        root = Path(repo_root).resolve(strict=True)
        images = root / "images"
        if images.is_symlink() or not images.is_dir():
            _fail(where, "images must be a real directory")
        target = (root / path).resolve(strict=True)
        if not target.is_relative_to(images):
            _fail(where, "media escapes images directory")
        info = target.stat()
        if not stat.S_ISREG(info.st_mode):
            _fail(where, "media is not a regular file")
        if not 0 < info.st_size <= MEDIA_LIMIT[kind]:
            _fail(where, "empty or oversized media")
        with target.open("rb") as handle:
            head = handle.read(16)
        if not _signature_ok(suffix, head, info.st_size):
            _fail(where, "file signature does not match extension")
    except (OSError, RuntimeError):
        _fail(where, "media missing or unreadable")


def validate_catalog(catalog, repo_root: Path) -> None:
    """Fail closed; validate every record, including non-approved ones."""
    if not isinstance(catalog, dict) or set(catalog) != {"schema_version", "posts"}:
        _fail("catalog", "expected exactly schema_version and posts")
    if type(catalog["schema_version"]) is not int or catalog["schema_version"] != SCHEMA_VERSION:
        _fail("catalog.schema_version", "unsupported schema version")
    if not isinstance(catalog["posts"], list):
        _fail("catalog.posts", "expected array")
    seen_ids, seen_texts = set(), set()
    for index, post in enumerate(catalog["posts"], 1):
        where = f"post[{index}]"
        if not isinstance(post, dict) or set(post) != POST_FIELDS:
            _fail(where, "invalid or missing fields")
        identity = _string(post["id"], f"{where}.id")
        try:
            parsed_id = UUID(identity)
        except ValueError:
            _fail(f"{where}.id", "invalid UUID")
        if str(parsed_id) != identity or parsed_id.version not in (4, 5):
            _fail(f"{where}.id", "expected canonical UUIDv4/v5")
        if identity in seen_ids:
            _fail(f"{where}.id", "duplicate UUID")
        seen_ids.add(identity)
        _enum(post["type"], TYPES, f"{where}.type")
        _enum(post["status"], STATUSES, f"{where}.status")
        _enum(post["attribution_status"], ATTRIBUTION, f"{where}.attribution_status")
        _enum(post["cta_policy"], CTA_POLICIES, f"{where}.cta_policy")
        text = _string(post["text"], f"{where}.text", empty=True)
        _optional_string(post["author"], f"{where}.author")
        _optional_string(post["source"], f"{where}.source")
        if post["attribution_status"] == "verified" and post["source"] is None:
            _fail(f"{where}.source", "verified attribution requires a source")
        if not isinstance(post["tags"], list):
            _fail(f"{where}.tags", "expected array")
        tags = [_string(tag, f"{where}.tags") for tag in post["tags"]]
        if len(set(tags)) != len(tags):
            _fail(f"{where}.tags", "duplicate tag")
        kind = post["type"]
        if kind == "text":
            if not text.strip() or post["media"] is not None:
                _fail(where, "text post needs text and must not reference media")
        else:
            validate_media(post["media"], kind, repo_root, f"{where}.media")
            if not text and post["cta_policy"] != "never":
                _fail(f"{where}.cta_policy", "media without text must disable CTA")
        if text:
            key = normalized_text(text)
            if key in seen_texts:
                _fail(f"{where}.text", "duplicate normalized text")
            seen_texts.add(key)
        limit = TEXT_LIMIT if kind == "text" else CAPTION_LIMIT
        if utf16_units(render_text(post)) > limit:
            _fail(where, f"rendered text exceeds {limit} UTF-16 units")


def load_catalog(path: Path, repo_root: Path) -> dict:
    try:
        raw = Path(path).read_bytes()
    except OSError:
        _fail("catalog", "missing or unreadable")
    catalog = parse_json(raw)
    validate_catalog(catalog, repo_root)
    return catalog


def eligible_posts(catalog: dict, confirmed_ids) -> list[dict]:
    """Pure projection of an already validated catalog; never mutates IDs/state."""
    confirmed = set(confirmed_ids)
    return [post for post in catalog["posts"]
            if post["status"] == "approved" and post["id"] not in confirmed]


def main(argv=None) -> int:
    root = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(description="Offline content validation (no sends)")
    parser.add_argument("--catalog", type=Path, default=root / "content/posts.json")
    parser.add_argument("--repo-root", type=Path, default=root)
    args = parser.parse_args(argv)
    try:
        catalog = load_catalog(args.catalog, args.repo_root)
    except ValidationError as error:
        print(f"INVALID: {error}", file=sys.stderr)
        return 2
    print(f"VALID: schema_version={SCHEMA_VERSION}, posts={len(catalog['posts'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
