"""TASK-013A: offline object layout and bounded, pinned read planning.

A manifest digest must already come from a trusted persisted snapshot/plan.
Parsing a manifest or checking a hash does not approve content or authorize a
send. No S3 client, network, credentials, mutation or deletion is implemented.
"""
from dataclasses import dataclass
from hashlib import sha256
from pathlib import PurePosixPath
from uuid import UUID

from . import daily_rotation as rotation
from .free_tier import MAX_BUNDLE_BYTES, MAX_METADATA_BYTES_PER_TICK


class ObjectPlanError(ValueError):
    """Fixed diagnostic; never expose keys/paths or raw provider errors."""


def _fail():
    raise ObjectPlanError("invalid pinned object plan; hold")


def _hash(raw):
    return sha256(raw).hexdigest()


def _digest(value):
    if (type(value) is not str or len(value)!=64 or value=="0"*64
            or any(c not in "0123456789abcdef" for c in value)):
        _fail()
    return value


def _media_path(name):
    if type(name) is not str:
        _fail()
    path = PurePosixPath(name)
    if path.parts != ("images", path.name) or str(path)!=name or path.suffix not in {".png",".mp4"}:
        _fail()
    try:
        uid=UUID(path.stem)
    except (ValueError, AttributeError):
        _fail()
    if str(uid)!=path.stem or uid.version not in {4,5}:
        _fail()
    return path


@dataclass(frozen=True)
class ObjectRef:
    """Immutable address in a private bucket; verification uses SHA, not ETag."""
    sha256: str
    size: int

    def __post_init__(self):
        _digest(self.sha256)
        if type(self.size) is not int or not 1<=self.size<=MAX_BUNDLE_BYTES:
            _fail()

    @property
    def key(self):
        return "sha256/"+self.sha256

    def verify_bytes(self, raw):
        if type(raw) is not bytes or len(raw)!=self.size or _hash(raw)!=self.sha256:
            _fail()


@dataclass(frozen=True)
class ReadPlan:
    manifest: ObjectRef
    catalog: ObjectRef
    variants: ObjectRef
    selected_media: ObjectRef | None

    @property
    def bytes_to_read(self):
        return sum(x.size for x in (self.manifest,self.catalog,self.variants,self.selected_media)
                   if x is not None)


@dataclass(frozen=True)
class SnapshotObjects:
    """Verified immutable manifest layout; not a verified editorial approval."""
    manifest: ObjectRef
    files: tuple[tuple[str,ObjectRef], ...]

    @classmethod
    def from_pinned_manifest(cls, raw, expected_digest):
        try:
            if type(raw) is not bytes or not 1<=len(raw)<=MAX_METADATA_BYTES_PER_TICK:
                _fail()
            pin=ObjectRef(_digest(expected_digest),len(raw))
            pin.verify_bytes(raw)
            m=rotation._decode(raw)
            rotation._exact(m,{"format","day","previous_head","files","index"})
            if type(m["format"]) is not int or m["format"]!=1:
                _fail()
            rotation._day(m["day"])
            _digest(m["previous_head"])
            rotation._check_index(m["index"])
            if (len(m["index"]["ids"])!=220 or len(m["index"]["texts"])!=100
                    or len(m["index"]["media"])!=20 or type(m["files"]) is not dict
                    or len(m["files"])!=23 or not rotation.FIXED_FILES<=set(m["files"])):
                _fail()
            refs=[]
            counts={".png":0,".mp4":0}
            media_digests=[]
            for rel,record in sorted(m["files"].items()):
                rotation._exact(record,{"sha256","size"})
                obj=ObjectRef(record["sha256"],record["size"])
                if rel not in rotation.FIXED_FILES:
                    path=_media_path(rel)
                    if path.stem not in m["index"]["ids"]:
                        _fail()
                    counts[path.suffix]+=1
                    media_digests.append(obj.sha256)
                refs.append((rel,obj))
            if counts!={".png":15,".mp4":5} or sorted(media_digests)!=m["index"]["media"]:
                _fail()
            total=len(raw)+sum(ref.size for _,ref in refs)
            metadata=len(raw)+sum(ref.size for rel,ref in refs if rel in rotation.FIXED_FILES)
            if total>MAX_BUNDLE_BYTES or metadata>MAX_METADATA_BYTES_PER_TICK:
                _fail()
            return cls(pin,tuple(refs))
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
            _fail()

    @property
    def staging_bytes(self):
        return self.manifest.size+sum(ref.size for _,ref in self.files)

    def plan_read(self, *, kind, variant_id=None, expected_media_digest=None):
        """For a previously verified reservation; no media pull for plain text.

        The live adapter must verify the manifest pin, approved variant/post
        binding, the actual response bytes and scheduler assignment separately.
        """
        if type(kind) is not str:
            _fail()
        files=dict(self.files)
        selected=None
        if kind=="plain":
            if variant_id is not None or expected_media_digest is not None:
                _fail()
        elif kind in {"card","video"}:
            if type(variant_id) is not str:
                _fail()
            suffix=".png" if kind=="card" else ".mp4"
            name="images/"+variant_id+suffix
            _media_path(name)
            selected=files.get(name)
            if selected is None or selected.sha256!=_digest(expected_media_digest):
                _fail()
        else:
            _fail()
        return ReadPlan(self.manifest,files["content/posts.json"],files["variants.json"],selected)
