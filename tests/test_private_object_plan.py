"""Offline-only object address/read-set tests using manifest fixtures."""
import copy
from hashlib import sha256
import unittest
from uuid import UUID
from telegram_bot.daily_rotation import _canonical
from telegram_bot.free_tier import MAX_BUNDLE_BYTES, MAX_METADATA_BYTES_PER_TICK
from telegram_bot.private_object_plan import ObjectPlanError, SnapshotObjects

def sha(b): return sha256(b).hexdigest()

class PrivateObjectPlanTests(unittest.TestCase):
    def setUp(self):
        self.ids=sorted(str(UUID(int=i,version=4)) for i in range(1,221))
        self.raws={}
        for i,k in enumerate(self.ids[:20]):
            ext="png" if i<15 else "mp4"
            self.raws[f"images/{k}.{ext}"]=f"offline object {i}".encode()
        self.media=list(self.raws)
        for k in ("content/posts.json","quotes.csv","variants.json"):
            self.raws[k]=k.encode()
        self.manifest={
            "format":1,"day":"2026-12-23","previous_head":"a"*64,
            "files":{k:{"sha256":sha(v),"size":len(v)} for k,v in self.raws.items()},
            "index":{"ids":self.ids,"texts":sorted(sha(str(i).encode()) for i in range(100)),
                     "media":sorted(sha(self.raws[k]) for k in self.media)},
        }

    def parse(self,m=None):
        b=_canonical(self.manifest if m is None else m)
        return SnapshotObjects.from_pinned_manifest(b,sha(b))

    def test_exact_pinned_selected_object(self):
        snap=self.parse()
        name=self.media[0]
        read=snap.plan_read(kind="card",variant_id=self.ids[0],expected_media_digest=sha(self.raws[name]))
        self.assertEqual(read.selected_media.key,"sha256/"+sha(self.raws[name]))
        read.selected_media.verify_bytes(self.raws[name])
        self.assertLess(read.bytes_to_read,snap.staging_bytes)
        self.assertEqual(len([read.manifest,read.catalog,read.variants,read.selected_media]),4)

    def test_plain_reads_no_media(self):
        self.assertIsNone(self.parse().plan_read(kind="plain").selected_media)

    def test_wrong_digest_or_kind(self):
        s=self.parse()
        for kw in (dict(kind="card",variant_id=self.ids[0],expected_media_digest="b"*64),
                   dict(kind="video",variant_id=self.ids[0],expected_media_digest=sha(self.raws[self.media[0]])),
                   dict(kind="plain",variant_id=self.ids[0])):
            with self.subTest(kw=kw),self.assertRaises(ObjectPlanError):
                s.plan_read(**kw)

    def test_wrong_manifest_pin(self):
        with self.assertRaises(ObjectPlanError):
            SnapshotObjects.from_pinned_manifest(_canonical(self.manifest),"b"*64)

    def test_bad_path_or_size(self):
        for k in ("../images/x.png","images/../x.png","https://example.invalid/x.png","images/"+self.ids[0]+".jpg"):
            x=copy.deepcopy(self.manifest)
            x["files"][k]=x["files"].pop(self.media[0])
            with self.subTest(k=k),self.assertRaises(ObjectPlanError): self.parse(x)
        x=copy.deepcopy(self.manifest);x["files"][self.media[0]]["size"]=True
        with self.assertRaises(ObjectPlanError): self.parse(x)

    def test_package_and_metadata_caps(self):
        for path,size in ((self.media[0],MAX_BUNDLE_BYTES),("content/posts.json",MAX_METADATA_BYTES_PER_TICK)):
            x=copy.deepcopy(self.manifest);x["files"][path]["size"]=size
            with self.subTest(path=path),self.assertRaises(ObjectPlanError):self.parse(x)

    def test_manifest_history_not_optional(self):
        x=copy.deepcopy(self.manifest);x["index"]["media"].pop()
        with self.assertRaises(ObjectPlanError):self.parse(x)

    def test_media_corruption(self):
        ref=dict(self.parse().files)[self.media[0]]
        for raw in (b"",b"x"*ref.size,bytearray(self.raws[self.media[0]])):
            with self.assertRaises(ObjectPlanError):ref.verify_bytes(raw)

if __name__=="__main__":
    unittest.main()
