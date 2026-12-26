"""Offline-only archive conversion; never writes GitHub or changes a live ref."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import zipfile
from PIL import Image

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"src"))
from telegram_bot import regular_text as rt, regular_media as media, regular_github as gh, video_policy, schedule_rules as rules
from telegram_bot import sharded_git_journal as j

def prepare(archive, csv_path, out, *, day, expected_sha, archive_sha, owner_approved):
    assert owner_approved is True
    assert hashlib.sha256(archive.read_bytes()).hexdigest()==archive_sha
    raw=csv_path.read_bytes()
    assert rt.digest(raw)==expected_sha
    assert not out.exists()
    with zipfile.ZipFile(archive) as z:
        names=z.namelist()
        assert len(names)==len(set(names))
        posts=json.loads(z.read("content/posts.json"))["posts"]
        variants=json.loads(z.read("variants.json"))
        mapping={p["id"]:p["text"] for p in posts}
        assert len(mapping)==100
        assert len(variants)==20
        out.mkdir();(out/"images").mkdir()
        base=rt.ApprovedTextBundle(day,"a"*40,expected_sha,raw)
        catalog=base.catalog(out)
        assert set(mapping.values())=={p["text"] for p in catalog["posts"]}
        for item in variants:
            path=media.media_path(item)
            assert item["media"]==path
            assert z.getinfo(path).file_size<=media.MAX_MEDIA
            data=z.read(path)
            assert rt.digest(data)==item["media_sha256"]
            target=out/path
            target.write_bytes(data)
            if item["variant_type"]=="card":
                with Image.open(target) as im:
                    assert im.format=="PNG" and im.size==(1080,1080)
                    im.verify()
            else:
                p=subprocess.run(["ffprobe","-v","error","-show_streams","-show_format","-of","json",str(target)],capture_output=True,check=True,timeout=10)
                info=json.loads(p.stdout)
                duration=float(info["format"]["duration"])
                assert video_policy.valid_duration(item["duration_seconds"]) and abs(duration-item["duration_seconds"])<0.05
                assert len(info["streams"])==2
                assert any(x["codec_name"]=="h264" and x["width"]==1080 and x["height"]==1080 for x in info["streams"] if x["codec_type"]=="video")
                assert any(x["codec_name"]=="aac" for x in info["streams"] if x["codec_type"]=="audio")
            item.update(post_id=rt.stable_id(mapping[item["post_id"]]),status="approved",
                        rights_approved=True,editorial_approved=True,logo_approved=True,
                        audio_approved=item["variant_type"]=="video")
        assert sum(v["variant_type"]=="card" for v in variants)==15
        assert sum(v["variant_type"]=="video" for v in variants)==5
        encoded=j._encode(variants)
        bundle=media.ApprovedMediaBundle(day,"a"*40,expected_sha,raw,rt.digest(encoded),encoded)
        bundle.materialize(out,lambda *_:None)
        (out/"quotes.csv").write_bytes(raw)
        (out/"variants.json").write_bytes(encoded)
        (out/"approval.json").write_bytes(gh.make_approval(bundle,out,owner_approved=True))
        print("PASS: 100 texts, 15 verified PNG, 5 verified MP4; no network.")
        print("approval",rt.digest((out/"approval.json").read_bytes()),"variants",bundle.variants_sha256)

def prepare_balanced(archive, csv_path, out, *, day, expected_sha, archive_sha, owner_approved, card_heavy=False, card_medium=False, card_quiet=False, card_themed=False, selection=None, selection_sha256=None):
    """Format-3/4/5 public pack. Private videos are never read, copied or listed."""
    check=rt.check
    check(type(card_heavy) is bool and type(card_medium) is bool and type(card_quiet) is bool and type(card_themed) is bool and sum((card_heavy,card_medium,card_quiet,card_themed))<=1)
    card_count=rules.QUIET_CARD_COUNT if card_quiet or card_themed else rules.MEDIUM_CARD_COUNT if card_medium else rules.HEAVY_CARD_COUNT if card_heavy else rules.BALANCED_CARD_COUNT
    check(not card_heavy or day>=rules.HEAVY_START_DAY)
    check(not card_medium or day>=rules.MEDIUM_START_DAY)
    check(not card_quiet or day>=rules.QUIET_START_DAY)
    check(not card_themed or day>=rules.THEMED_START_DAY)
    check((selection is not None and selection_sha256 is not None) if card_themed else (selection is None and selection_sha256 is None))
    selection_raw=selection.read_bytes() if card_themed else None
    if card_themed: check(rt.digest(selection_raw)==selection_sha256)
    check(owner_approved is True, "explicit owner approval required")
    check(hashlib.sha256(archive.read_bytes()).hexdigest()==archive_sha)
    raw=csv_path.read_bytes()
    check(rt.digest(raw)==expected_sha and not out.exists())
    with zipfile.ZipFile(archive) as z, TemporaryDirectory(prefix="telegram-cards-",dir=out.parent) as temp:
        names=z.namelist()
        check(len(names)==len(set(names)))
        source_posts=json.loads(z.read("content/posts.json"))["posts"]
        variants=json.loads(z.read("variants.json"))
        mapping={p["id"]:(p["text"],p["author"]) for p in source_posts}
        post_count=20 if card_themed else rt.POST_COUNT
        check(len(source_posts)==len(mapping)==post_count and len(set(mapping.values()))==post_count)
        check(type(variants) is list and all(v["variant_type"] in ("card","video") for v in variants))
        cards=[dict(v) for v in variants if v["variant_type"]=="card"]
        check(len(cards)==card_count and len(variants)-len(cards)<=5)
        stage=Path(temp)/"public"
        stage.mkdir();(stage/"images").mkdir()
        base=rt.ApprovedTextBundle(day,"a"*40,expected_sha,raw)
        catalog=base._catalog(stage,attributed_counts=(2,),post_count=20) if card_themed else base.catalog(stage)
        check(set(mapping.values())=={(p["text"],p["author"]) for p in catalog["posts"]},
              "archive texts/authors differ from approved daily CSV")
        for item in cards:
            path=media.media_path(item)
            check(item["media"]==path)
            check(0<z.getinfo(path).file_size<=media.MAX_MEDIA)
            data=z.read(path)
            check(rt.digest(data)==item["media_sha256"])
            target=stage/path
            target.write_bytes(data)
            with Image.open(target) as im:
                check(im.format=="PNG" and im.size==(1080,1080))
                im.verify()
            item.update(post_id=rt.stable_id(mapping[item["post_id"]][0]),status="approved",
                        rights_approved=True,editorial_approved=True,logo_approved=True,
                        audio_approved=False)
        encoded=j._encode(cards)
        kind=media.ApprovedCardThemedBundle if card_themed else media.ApprovedCardQuietBundle if card_quiet else media.ApprovedCardMediumBundle if card_medium else media.ApprovedCardHeavyBundle if card_heavy else media.ApprovedCardBundle
        bundle=kind(day,"a"*40,expected_sha,raw,rt.digest(encoded),encoded,
                    *([selection_sha256,selection_raw] if card_themed else []))
        bundle.materialize(stage,lambda *_:None)
        (stage/"quotes.csv").write_bytes(raw)
        (stage/"variants.json").write_bytes(encoded)
        if card_themed: (stage/media.SELECTION).write_bytes(selection_raw)
        (stage/"approval.json").write_bytes(gh.make_approval(bundle,stage,owner_approved=True))
        check(not out.exists())
        stage.rename(out)
    if card_themed: print("PASS: format 7, 20 texts (2/18), 20 exact selected IDs (10/6/4 themes), 8 verified PNG, no public video; no network.")
    else: print(f"PASS: format {6 if card_quiet else 5 if card_medium else 4 if card_heavy else 3}, 100 texts (50/50), {card_count} verified PNG ({card_count//2}/{card_count//2}), zero public video; no network.")
    print("approval",rt.digest((out/"approval.json").read_bytes()),"variants",bundle.variants_sha256)


if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("archive",type=Path);p.add_argument("csv",type=Path);p.add_argument("out",type=Path)
    p.add_argument("--day",required=True);p.add_argument("--csv-sha256",required=True)
    p.add_argument("--archive-sha256",required=True)
    p.add_argument("--owner-approved",action="store_true")
    group=p.add_mutually_exclusive_group()
    group.add_argument("--balanced-cards",action="store_true",help="Format 3 public package: 30 PNG and no videos")
    group.add_argument("--card-heavy",action="store_true",help="Format 4 public package: 48 PNG and no videos, from Dec 25")
    group.add_argument("--card-medium",action="store_true",help="Format 5 public package: 36 PNG and no videos, from Dec 26")
    group.add_argument("--card-quiet",action="store_true",help="Format 6: 8 PNG, 12 text slots, no video, from Dec 27")
    group.add_argument("--card-themed",action="store_true",help="Format 7: exact thematic selection, 8 PNG and 12 text slots")
    p.add_argument("--selection",type=Path);p.add_argument("--selection-sha256")
    a=p.parse_args()
    if bool(a.selection) != a.card_themed or bool(a.selection_sha256) != a.card_themed: p.error("themed format requires exact selection and SHA; forbidden otherwise")
    operation=prepare_balanced if a.balanced_cards or a.card_heavy or a.card_medium or a.card_quiet or a.card_themed else prepare
    operation(a.archive,a.csv,a.out,day=a.day,expected_sha=a.csv_sha256,archive_sha=a.archive_sha256,owner_approved=a.owner_approved,**({"card_themed":True,"selection":a.selection,"selection_sha256":a.selection_sha256} if a.card_themed else {"card_quiet":True} if a.card_quiet else {"card_medium":True} if a.card_medium else {"card_heavy":True} if a.card_heavy else {}))
