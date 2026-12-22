"""One-time, guarded local migration of the approved legacy CSV snapshot."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import sys
import tempfile
from uuid import UUID, uuid5

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from telegram_bot.content import MEDIA_TYPES, SCHEMA_VERSION, ValidationError, validate_catalog

# Persist this namespace permanently; UUIDv5 seeds use exact legacy text + author.
NAMESPACE = UUID("d926745e-65a5-4c5d-96c8-3d207f3dbe06")
EXPECTED_SHA256 = "3f786c697175347b4bfb5880cfdce4feda69b3a6e0310c115f50144dc9a4e365"
EXPECTED_COUNT = 148


def fingerprint(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def legacy_id(text: str, author: str | None) -> str:
    seed = json.dumps([text, author], ensure_ascii=False, separators=(",", ":"))
    return str(uuid5(NAMESPACE, seed))


def migrate_bytes(raw: bytes, repo_root: Path, *, expected_sha256: str,
                  expected_count: int) -> dict:
    if fingerprint(raw) != expected_sha256:
        raise ValidationError("legacy: source fingerprint changed; approve a new snapshot")
    try:
        decoded = raw.decode("utf-8")
    except UnicodeError:
        raise ValidationError("legacy: invalid UTF-8") from None
    # Mirror legacy's unescaped, line-based semicolon grammar; reject ambiguity
    # instead of silently dropping a field, skipping a row, or trimming text.
    lines = decoded.splitlines()
    if len(lines) != expected_count:
        raise ValidationError("legacy: unexpected row count; approve a new snapshot")
    posts = []
    for index, line in enumerate(lines, 1):
        fields = line.split(";")
        if (len(fields) not in (2, 3) or any(value != value.strip() for value in fields)
                or not any(fields)):
            raise ValidationError(f"legacy row[{index}]: ambiguous/empty row or noncanonical fields")
        text, author = fields[:2]
        author = author or None
        media = (fields[2] or None) if len(fields) == 3 else None
        kind = MEDIA_TYPES.get(PurePosixPath(media).suffix.lower()) if media else "text"
        if kind is None:
            raise ValidationError(f"legacy row[{index}]: unsupported media type")
        posts.append({
            "id": legacy_id(text, author), "type": kind, "text": text,
            "author": author, "source": None, "attribution_status": "unverified",
            "media": media, "status": "approved", "tags": [],
            "cta_policy": "never" if media and not text else "inherit",
        })
    catalog = {"schema_version": SCHEMA_VERSION, "posts": posts}
    validate_catalog(catalog, repo_root)
    return catalog


def catalog_bytes(catalog: dict) -> bytes:
    return (json.dumps(catalog, ensure_ascii=False, indent=2, allow_nan=False)
            + "\n").encode("utf-8")


def read_source(source: Path) -> bytes:
    try:
        return source.read_bytes()
    except OSError:
        raise ValidationError("legacy: source missing or unreadable") from None


def assert_unchanged(source: Path, original: bytes) -> None:
    if read_source(source) != original:
        raise ValidationError("legacy: source changed during migration; approve a new snapshot")


def exclusive_write(output: Path, data: bytes, source: Path, original: bytes) -> None:
    """Install the completed local file atomically, never replace an existing path."""
    if output.exists() or output.is_symlink():
        raise ValidationError("output: already exists (overwriting forbidden)")
    temp = None
    try:
        with tempfile.NamedTemporaryFile(dir=output.parent, delete=False) as handle:
            temp = Path(handle.name)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        assert_unchanged(source, original)
        # Atomic exclusive link on the same filesystem; no force or partial output.
        os.link(temp, output)
    except FileExistsError:
        raise ValidationError("output: already exists (overwriting forbidden)") from None
    except OSError:
        raise ValidationError("output: cannot create local file atomically") from None
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Guarded offline legacy migration")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="default: validate, no writes")
    mode.add_argument("--write", action="store_true", help="explicitly create a new local file")
    parser.add_argument("--source", type=Path, default=ROOT / "tests/fixtures/legacy-quotes.csv")
    parser.add_argument("--repo-root", type=Path, default=ROOT)
    parser.add_argument("--output", type=Path, default=ROOT / "content/posts.json")
    parser.add_argument("--expected-sha256", default=EXPECTED_SHA256)
    parser.add_argument("--expected-count", type=int, default=EXPECTED_COUNT)
    args = parser.parse_args(argv)
    try:
        original = read_source(args.source)
        catalog = migrate_bytes(original, args.repo_root,
                                expected_sha256=args.expected_sha256,
                                expected_count=args.expected_count)
        data = catalog_bytes(catalog)
        assert_unchanged(args.source, original)
        if args.write:
            exclusive_write(args.output, data, args.source, original)
    except ValidationError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
    print(f"{'CREATED' if args.write else 'DRY-RUN'}: schema={SCHEMA_VERSION}, "
          f"posts={len(catalog['posts'])}, source_sha256={fingerprint(original)}, "
          f"catalog_sha256={fingerprint(data)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
