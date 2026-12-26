"""TASK-025: approved daily media manifest, immutable bounded reads only."""
from dataclasses import dataclass
import http.client
import re
import ssl
import time
from pathlib import Path
from . import regular_text as rt, scheduler, schedule_rules as rules, sharded_git_journal as journal

VARIANTS = "variants.json"
MAX_VARIANTS = 64 * 1024
MAX_MEDIA = 2 * 1024 * 1024
REPO = "kurbanovsamvel-cell/telegram-quotes"
require = rt.check

def media_path(v):
    suffix = {"card": ".png", "video": ".mp4"}[v["variant_type"]]
    return "images/" + scheduler._uuid(v["variant_id"]) + suffix

@dataclass(frozen=True)
class ApprovedMediaBundle(rt.ApprovedTextBundle):
    variants_sha256: str
    variants_raw: bytes

    def variants(self, root):
        return self._validated_variants(root, max_count=20, caps=(("card", 15), ("video", 5)))

    def _validated_variants(self, root, *, max_count, caps, catalog=None):
        require(type(self.variants_raw) is bytes and 0 < len(self.variants_raw) <= MAX_VARIANTS)
        require(rt.digest(self.variants_raw) == self.variants_sha256)
        values = journal._decode(self.variants_raw, MAX_VARIANTS)
        if catalog is None:
            catalog = self.catalog(root)
        require(type(values) is list and 0 < len(values) <= max_count)
        approved = scheduler.validate_variants(values, catalog)
        require(sum(map(len, approved.values())) == len(values))
        require(len(approved) == len(values))  # one variant per base text
        for kind, cap in caps:
            require(sum(v["variant_type"] == kind for v in values) <= cap)
        for v in values:
            require(v["media"] == media_path(v))
        return values

    def materialize(self, root, reader, *, ids=None):
        """Read only explicitly approved paths into an isolated runner directory."""
        root = Path(root).resolve(strict=True)
        images = root / "images"
        require(not images.is_symlink())
        images.mkdir(exist_ok=True)
        values = self.variants(root)
        wanted = {v["variant_id"] for v in values} if ids is None else set(ids)
        require(wanted <= {v["variant_id"] for v in values})
        for v in values:
            if v["variant_id"] not in wanted: continue
            path = root / media_path(v)
            require(not path.is_symlink())
            if path.exists():
                require(path.is_file() and path.stat().st_size <= MAX_MEDIA)
                raw = path.read_bytes()
            else:
                raw = reader(self.commit, v["media"])
            require(type(raw) is bytes and 0 < len(raw) <= MAX_MEDIA and rt.digest(raw) == v["media_sha256"])
            kind = {"card":"photo","video":"video"}[v["variant_type"]]
            require(rt.content._signature_ok(path.suffix, raw[:16], len(raw)))
            if not path.exists():
                with path.open("xb") as f: f.write(raw)
            rt.content.validate_media(v["media"], kind, root, "approved media")
        return values

@dataclass(frozen=True)
class ApprovedCardBundle(ApprovedMediaBundle):
    """Format-3 owner-approved pack. Private videos are not part of this bundle."""

    card_count = rules.BALANCED_CARD_COUNT

    def catalog(self, root):
        catalog = super().catalog(root)
        require(sum(p["author"] is not None for p in catalog["posts"]) == rt.ATTRIBUTED_COUNT,
                "balanced pack requires 50 attributed and 50 original quote candidates")
        return catalog

    def variants(self, root):
        catalog = self.catalog(root)
        values = self._validated_variants(root, max_count=self.card_count,
                              caps=(("card",self.card_count),("video",0)),catalog=catalog)
        require(len(values) == self.card_count,
                "balanced pack requires exact approved picture count")
        require(len({v["media_sha256"] for v in values}) == self.card_count,
                "balanced pack requires distinct picture bytes")
        posts = {p["id"]:p for p in catalog["posts"]}
        require(sum(bool(posts[v["post_id"]]["author"]) for v in values) == self.card_count//2,
                "balanced pack pictures require equal attributed and original counts")
        return values

@dataclass(frozen=True)
class ApprovedCardHeavyBundle(ApprovedCardBundle):
    """Format-4 approved pack: 48 public pictures, no public video."""
    card_count=rules.HEAVY_CARD_COUNT

    def catalog(self, root):
        require(self.day>=rules.HEAVY_START_DAY,"card-heavy approval not yet effective")
        return super().catalog(root)


@dataclass(frozen=True)
class ApprovedCardMediumBundle(ApprovedCardBundle):
    """Format-5 approved pack: 36 public pictures, no public video."""
    card_count=rules.MEDIUM_CARD_COUNT

    def catalog(self, root):
        require(self.day>=rules.MEDIUM_START_DAY,"card-medium approval not yet effective")
        return super().catalog(root)


@dataclass(frozen=True)
class ApprovedCardQuietBundle(ApprovedCardBundle):
    """Format-6: 8 cards, 12 standalone posts; no video."""
    card_count=rules.QUIET_CARD_COUNT

    def catalog(self, root):
        require(self.day>=rules.QUIET_START_DAY,"quiet approval not yet effective")
        return super().catalog(root)

SELECTION = "selection.json"
MAX_SELECTION = 16384

@dataclass(frozen=True)
class ApprovedCardThemedBundle(ApprovedCardQuietBundle):
    """Format-7: editorially approved fixed selection, randomly ordered."""
    selection_sha256: str
    selection_raw: bytes

    def catalog(self, root):
        require(self.day>=rules.THEMED_START_DAY)
        return self._catalog(root, attributed_counts=(2,),post_count=20)

    def variants(self, root):
        catalog=self.catalog(root)
        values=self._validated_variants(root,max_count=self.card_count,
                                        caps=(("card",self.card_count),("video",0)),catalog=catalog)
        require(len(values)==self.card_count and len({v["media_sha256"] for v in values})==self.card_count)
        self._selection(catalog,values)
        return values

    def selection(self, root):
        catalog=self.catalog(root)
        values=self._validated_variants(root,max_count=self.card_count,
                                        caps=(("card",self.card_count),("video",0)),catalog=catalog)
        require(len(values)==self.card_count and len({v["media_sha256"] for v in values})==self.card_count)
        return self._selection(catalog,values)

    def _selection(self,catalog,variants):
        from collections import Counter
        require(type(self.selection_raw) is bytes and 0<len(self.selection_raw)<=MAX_SELECTION)
        require(rt.digest(self.selection_raw)==self.selection_sha256)
        rows=journal._decode(self.selection_raw,MAX_SELECTION)
        require(type(rows) is list and len(rows)==20)
        posts={p["id"]:p for p in catalog["posts"]}
        ids=set()
        for row in rows:
            require(type(row) is dict and set(row)=={"post_id","theme","humor"})
            pid=row["post_id"]
            require(type(pid) is str and pid in posts and pid not in ids)
            require(type(row["theme"]) is str and row["theme"] in ("gestalt","motivation","deep"))
            require(type(row["humor"]) is bool)
            require(not any(tag.casefold() in posts[pid]["text"].casefold()
                      for tag in ("#МинутаДляСебя","#ЗаметкиПсихолога","#МыслиСамвела")))
            ids.add(pid)
        require(Counter(row["theme"] for row in rows)=={"gestalt":10,"motivation":6,"deep":4})
        cards={v["post_id"] for v in variants}
        require(ids==set(posts) and cards<=ids)
        for group,count,humor in ((cards,8,4),(ids-cards,12,6)):
            require(len(group)==count)
            require(sum(bool(posts[pid]["author"]) for pid in group)==1)
            require(sum(row["humor"] for row in rows if row["post_id"] in group)==humor)
        return rows


def variant_list(bundle, root):
    return bundle.variants(root) if isinstance(bundle, ApprovedMediaBundle) else []

def raw_read(commit, path, *, factory, live_release=False):
    """Public repo only, no credentials, no redirects, immutable SHA, bounded bytes."""
    scheduler._sha(commit,40)
    require(re.fullmatch(r"images/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.(png|mp4)",path) is not None)
    require(callable(factory) and (factory is http.client.HTTPSConnection if live_release else factory is not http.client.HTTPSConnection))
    conn = None
    deadline = time.monotonic() + 20
    def remaining():
        v = deadline - time.monotonic()
        require(v > 0)
        return v
    def limit_socket():
        left = remaining()
        if getattr(conn,"sock",None) is not None: conn.sock.settimeout(left)
    try:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.load_default_certs(ssl.Purpose.SERVER_AUTH)
        conn = factory("raw.githubusercontent.com",port=443,timeout=remaining(),context=ctx)
        conn.request("GET","/"+REPO+"/"+commit+"/"+path,headers={
            "User-Agent":"telegram-quotes-regular-media","Accept-Encoding":"identity","Connection":"close"})
        limit_socket()
        r = conn.getresponse()
        require(r.status == 200 and r.getheader("Content-Encoding") in (None,"identity"))
        length = r.getheader("Content-Length")
        transfer = r.getheader("Transfer-Encoding")
        require(transfer is None or (transfer.lower()=="chunked" and length is None))
        if length is not None:
            require(re.fullmatch(r"[0-9]{1,10}",length) is not None and 0 < int(length) <= MAX_MEDIA)
        data = bytearray()
        while True:
            limit_socket()
            chunk = r.read1(min(65536,MAX_MEDIA+1-len(data)))
            require(type(chunk) is bytes)
            if not chunk: break
            data.extend(chunk)
            require(len(data) <= MAX_MEDIA)
        remaining()
        require(0 < len(data) and (length is None or len(data)==int(length)))
        return bytes(data)
    except Exception:
        raise rt.RegularError("approved media read failed; HOLD") from None
    finally:
        if conn:
            try: conn.close()
            except Exception: pass
