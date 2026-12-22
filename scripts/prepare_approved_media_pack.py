"""Offline-only archive conversion; never writes GitHub or changes a live ref."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import zipfile
from PIL import Image

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"src"))
from telegram_bot import regular_text as rt, regular_media as media, regular_github as gh, video_policy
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

if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("archive",type=Path);p.add_argument("csv",type=Path);p.add_argument("out",type=Path)
    p.add_argument("--day",required=True);p.add_argument("--csv-sha256",required=True)
    p.add_argument("--archive-sha256",required=True)
    p.add_argument("--owner-approved",action="store_true")
    a=p.parse_args()
    prepare(a.archive,a.csv,a.out,day=a.day,expected_sha=a.csv_sha256,archive_sha=a.archive_sha256,owner_approved=a.owner_approved)
