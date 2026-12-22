"""TASK-001 offline tests. No Telegram/Git API, secrets, or real scheduling."""
from __future__ import annotations

import copy
from contextlib import redirect_stdout, redirect_stderr
import io
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import UUID, uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))
from scripts import migrate_legacy as migrate
from telegram_bot import content


class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.raw = (ROOT / "tests/fixtures/legacy-quotes.csv").read_bytes()

    def generate(self, raw=None):
        raw = self.raw if raw is None else raw
        return migrate.migrate_bytes(raw, ROOT, expected_sha256=migrate.EXPECTED_SHA256,
                                     expected_count=migrate.EXPECTED_COUNT)

    def test_exact_snapshot_and_all_source_fields(self):
        self.assertEqual(migrate.fingerprint(self.raw), migrate.EXPECTED_SHA256)
        rows = [tuple(row.split(";")) for row in self.raw.decode("utf-8").splitlines()]
        catalog = self.generate()
        self.assertEqual(148, len(catalog["posts"]))
        self.assertEqual(rows, [(p["text"], p["author"]) for p in catalog["posts"]])
        self.assertEqual(148, len({p["id"] for p in catalog["posts"]}))
        self.assertTrue(all(UUID(p["id"]).version == 5 for p in catalog["posts"]))
        self.assertTrue(all(p["type"] == "text" and p["media"] is None
                            and p["source"] is None and p["attribution_status"] == "unverified"
                            for p in catalog["posts"]))

    def test_checked_in_catalog_is_reproducible_byte_for_byte(self):
        generated = migrate.catalog_bytes(self.generate())
        self.assertEqual(generated, migrate.catalog_bytes(self.generate()))
        self.assertEqual((ROOT / "content/posts.json").read_bytes(), generated)

    def test_changed_fingerprint_is_rejected(self):
        with self.assertRaisesRegex(content.ValidationError, "fingerprint changed"):
            self.generate(self.raw + b"\n")

    def test_wrong_count_is_rejected(self):
        with self.assertRaisesRegex(content.ValidationError, "row count"):
            migrate.migrate_bytes(self.raw, ROOT, expected_sha256=migrate.EXPECTED_SHA256,
                                 expected_count=149)

    def test_ambiguous_malformed_rows_and_bad_unicode_are_rejected(self):
        for raw in (b"text;author;file;extra", b"text; author", b";", b"text", b"\xff;a"):
            with self.subTest(raw=raw), self.assertRaises(content.ValidationError):
                migrate.migrate_bytes(raw, ROOT, expected_sha256=migrate.fingerprint(raw),
                                     expected_count=1)

    def test_migration_uuid_depends_on_exact_text_author_not_position(self):
        rows = ["Пример;Автор", "Другой;Иной"]
        def make(order):
            raw = "\n".join(order).encode()
            return migrate.migrate_bytes(raw, ROOT, expected_sha256=migrate.fingerprint(raw),
                                         expected_count=2)["posts"]
        self.assertEqual({p["text"]: p["id"] for p in make(rows)},
                         {p["text"]: p["id"] for p in make(reversed(rows))})

    def test_duplicate_rows_are_rejected_not_silently_removed(self):
        raw = b"text;author\ntext;author\n"
        with self.assertRaisesRegex(content.ValidationError, "duplicate"):
            migrate.migrate_bytes(raw, ROOT, expected_sha256=migrate.fingerprint(raw),
                                 expected_count=2)

    def test_dry_run_default_and_explicit_never_write_or_call_network(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "absent.json"
            args = ["--output", str(out)]
            with patch.object(socket, "socket", side_effect=AssertionError("network")), \
                    patch.object(subprocess, "run", side_effect=AssertionError("subprocess")), \
                    redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(0, migrate.main(args))
                self.assertEqual(0, migrate.main(args + ["--dry-run"]))
            self.assertFalse(out.exists())
            self.assertEqual(self.raw, (ROOT / "tests/fixtures/legacy-quotes.csv").read_bytes())

    def test_explicit_new_local_file_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "new.json"
            args = ["--output", str(out), "--write"]
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(0, migrate.main(args))
                original = out.read_bytes()
                self.assertEqual(2, migrate.main(args))
            self.assertEqual(original, out.read_bytes())
            self.assertEqual(migrate.catalog_bytes(self.generate()), original)
            self.assertEqual([out], list(Path(directory).iterdir()))

    def test_source_change_after_snapshot_blocks_output(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, out = root / "original.csv", root / "new.json"
            source.write_bytes(b"new")
            with self.assertRaisesRegex(content.ValidationError, "changed during migration"):
                migrate.exclusive_write(out, b"payload", source, b"old")
            self.assertFalse(out.exists())
            self.assertEqual([source], list(root.iterdir()))


class ContentTests(unittest.TestCase):
    def setUp(self):
        self.catalog = content.load_catalog(ROOT / "content/posts.json", ROOT)

    def sample(self):
        return copy.deepcopy(self.catalog["posts"][0])

    def wrap(self, post):
        return {"schema_version": 1, "posts": [post]}

    def test_reorder_edit_and_archive_preserve_identity_and_confirmed_filter(self):
        catalog = copy.deepcopy(self.catalog)
        first, second = catalog["posts"][:2]
        old_digest = content.content_digest(first)
        confirmed = {first["id"]}
        original_confirmed = confirmed.copy()
        original_ids = {p["id"] for p in catalog["posts"]}
        first["text"] += " Дополнение."
        second["status"] = "archived"
        catalog["posts"].reverse()
        content.validate_catalog(catalog, ROOT)
        self.assertEqual(original_ids, {p["id"] for p in catalog["posts"]})
        self.assertNotEqual(old_digest, content.content_digest(first))
        self.assertEqual(original_confirmed, confirmed)
        self.assertNotIn(first["id"], {p["id"] for p in content.eligible_posts(catalog, confirmed)})
        self.assertNotIn(second["id"], {p["id"] for p in content.eligible_posts(catalog, confirmed)})
        self.assertEqual(146, len(content.eligible_posts(catalog, confirmed)))

    def test_new_uuid_and_pause_draft_do_not_mutate_catalog(self):
        catalog = copy.deepcopy(self.catalog)
        post = self.sample(); post.update(id=str(uuid4()), text="Новый черновик", status="draft")
        catalog["posts"].append(post)
        catalog["posts"][1]["status"] = "paused"
        snapshot = copy.deepcopy(catalog)
        content.validate_catalog(catalog, ROOT)
        self.assertEqual(147, len(content.eligible_posts(catalog, set())))
        self.assertEqual(snapshot, catalog)

    def test_digest_independent_of_identity_and_dict_key_order(self):
        sample = self.sample(); new = dict(reversed(list(sample.items())))
        new["id"] = str(uuid4())
        self.assertEqual(content.content_digest(sample), content.content_digest(new))

    def test_duplicate_id_even_if_text_changed(self):
        catalog = copy.deepcopy(self.catalog); catalog["posts"][1]["id"] = catalog["posts"][0]["id"]
        with self.assertRaisesRegex(content.ValidationError, "duplicate UUID"):
            content.validate_catalog(catalog, ROOT)

    def test_normalized_duplicate_text_even_if_author_changed(self):
        catalog = self.wrap(self.sample())
        p = self.sample(); p.update(id=str(uuid4()), text="  " + p["text"].upper() + "  ", author="Кто-то")
        catalog["posts"].append(p)
        with self.assertRaisesRegex(content.ValidationError, "duplicate normalized text"):
            content.validate_catalog(catalog, ROOT)

    def test_strict_schema_fields_and_enums(self):
        for key, value in (("id", "bad"), ("status", "queued"), ("type", []),
                           ("source", 7), ("attribution_status", "invented"),
                           ("cta_policy", "always"), ("tags", ["duplicate", "duplicate"]),
                           ("text", "   "), ("text", "\ud800"), ("text", "bad\0text"),
                           ("media", "images/x.jpg")):
            sample = self.sample(); sample[key] = value
            with self.subTest(key=key, value=repr(value)), self.assertRaises(content.ValidationError):
                content.validate_catalog(self.wrap(sample), ROOT)
        for kind in ("add", "delete"):
            sample = self.sample()
            if kind == "add": sample["extra"] = "no"
            else: del sample["text"]
            with self.assertRaises(content.ValidationError):
                content.validate_catalog(self.wrap(sample), ROOT)
        for version in (True, 0, 2, "1"):
            with self.assertRaises(content.ValidationError):
                content.validate_catalog({"schema_version": version, "posts": []}, ROOT)

    def test_json_duplicate_keys_invalid_encoding_and_syntax(self):
        for raw in (b'{"schema_version":1,"schema_version":2,"posts":[]}',
                    b'{"x":NaN}', b"\xff", b"{", b"1" * 5000):
            with self.subTest(raw=raw), self.assertRaises(content.ValidationError):
                content.parse_json(raw)

    def test_verified_attribution_requires_source(self):
        post = self.sample(); post.update(attribution_status="verified")
        with self.assertRaisesRegex(content.ValidationError, "requires a source"):
            content.validate_catalog(self.wrap(post), ROOT)
        post["source"] = "Библиографическое описание"
        content.validate_catalog(self.wrap(post), ROOT)

    def test_plain_author_format_and_utf16_limit(self):
        post = self.sample(); post.update(text="😀" * 2048, author=None)
        self.assertEqual(4096, content.utf16_units(content.render_text(post)))
        content.validate_catalog(self.wrap(post), ROOT)
        post["author"] = "А"
        self.assertTrue(content.render_text(post).endswith("\n– А"))
        with self.assertRaisesRegex(content.ValidationError, "4096"):
            content.validate_catalog(self.wrap(post), ROOT)
        post.update(text="Пример", author=None)
        self.assertEqual("Пример", content.render_text(post))

    def test_owner_en_dash_in_rendered_text_and_author_without_catalog_mutation(self):
        post = self.sample()
        post.update(text="Путь — это шаг за шагом и слово-поддержка – здесь.",
                    author="Автор — псевдоним")
        before = content.content_digest(post)
        self.assertEqual("Путь – это шаг за шагом и слово-поддержка – здесь.\n– Автор – псевдоним",
                         content.render_text(post))
        self.assertEqual(before, content.content_digest(post))
        self.assertIn("—", post["text"])


class MediaTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        (self.root / "images").mkdir()
        self.catalog = content.load_catalog(ROOT / "content/posts.json", ROOT)

    def post(self, path, kind="photo", text="Подпись"):
        post = copy.deepcopy(self.catalog["posts"][0])
        post.update(media=path, type=kind, text=text, author=None,
                    cta_policy="inherit" if text else "never")
        return post

    def validate(self, post):
        content.validate_catalog({"schema_version": 1, "posts": [post]}, self.root)

    def test_signature_fixtures_supported_formats(self):
        samples = {"a.jpg": ("photo", b"\xff\xd8\xffx"),
                   "b.png": ("photo", b"\x89PNG\r\n\x1a\n"),
                   "c.webp": ("photo", b"RIFF\x04\x00\x00\x00WEBP"),
                   "d.gif": ("animation", b"GIF89a"),
                   "e.mp4": ("video", b"\x00\x00\x00\x10ftypmp42\x00\x00\x00\x00")}
        for name, (kind, raw) in samples.items():
            (self.root / "images" / name).write_bytes(raw)
            with self.subTest(name=name): self.validate(self.post("images/" + name, kind))

    def test_path_traversal_absolute_url_and_missing(self):
        for path in ("../x.jpg", "images/../x.jpg", "images//x.jpg", "images/./x.jpg", "/images/x.jpg",
                     "images\\x.jpg", "https://example.invalid/x.jpg", "images/missing.jpg", "images/file.exe"):
            with self.subTest(path=path), self.assertRaises(content.ValidationError):
                self.validate(self.post(path))

    def test_symlink_escape_and_directory_are_rejected(self):
        outside = self.root / "outside.jpg"; outside.write_bytes(b"\xff\xd8\xffx")
        (self.root / "images/leak.jpg").symlink_to(outside)
        (self.root / "images/folder.jpg").mkdir()
        for name in ("images/leak.jpg", "images/folder.jpg"):
            with self.subTest(name=name), self.assertRaises(content.ValidationError):
                self.validate(self.post(name))

    def test_bad_signature_size_and_mismatched_type(self):
        path = self.root / "images/file.jpg"
        path.write_bytes(b"GIF89a")
        with self.assertRaisesRegex(content.ValidationError, "signature"):
            self.validate(self.post("images/file.jpg"))
        path.write_bytes(b"\xff\xd8\xffx")
        with self.assertRaisesRegex(content.ValidationError, "type mismatch"):
            self.validate(self.post("images/file.jpg", "video"))
        with path.open("r+b") as f: f.truncate(content.MEDIA_LIMIT["photo"] + 1)
        with self.assertRaisesRegex(content.ValidationError, "oversized"):
            self.validate(self.post("images/file.jpg"))

    def test_caption_limit_and_media_cta_policy(self):
        (self.root / "images/a.jpg").write_bytes(b"\xff\xd8\xffx")
        post = self.post("images/a.jpg", text="😀" * 512)
        self.validate(post)
        post["author"] = "Автор"
        with self.assertRaisesRegex(content.ValidationError, "1024"):
            self.validate(post)
        post = self.post("images/a.jpg", text="")
        self.validate(post)
        self.assertEqual("", content.render_text(post))
        post["cta_policy"] = "inherit"
        with self.assertRaisesRegex(content.ValidationError, "disable CTA"):
            self.validate(post)

    def test_legacy_media_only_and_authorless_text(self):
        (self.root / "images/a.jpg").write_bytes(b"\xff\xd8\xffx")
        raw = b";;images/a.jpg\nText;;\n"
        catalog = migrate.migrate_bytes(raw, self.root, expected_sha256=migrate.fingerprint(raw),
                                        expected_count=2)
        photo, text = catalog["posts"]
        self.assertEqual(("photo", "", None, "never"),
                         (photo["type"], photo["text"], photo["author"], photo["cta_policy"]))
        self.assertEqual(("text", None, None), (text["type"], text["author"], text["media"]))

    def test_attachment_keeps_post_identity(self):
        original = self.catalog["posts"][0]
        post = copy.deepcopy(original)
        (self.root / "images/a.jpg").write_bytes(b"\xff\xd8\xffx")
        post.update(type="photo", media="images/a.jpg")
        self.validate(post)
        self.assertEqual(original["id"], post["id"])
        self.assertNotEqual(content.content_digest(original), content.content_digest(post))


if __name__ == "__main__":
    unittest.main()
