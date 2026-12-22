"""TASK-025: approved daily media manifest, immutable bounded reads only."""
from dataclasses import dataclass
import http.client
import re
import ssl
import time
from pathlib import Path
from . import regular_text as rt, scheduler, sharded_git_journal as journal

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
        require(type(self.variants_raw) is bytes and 0 < len(self.variants_raw) <= MAX_VARIANTS)
        require(rt.digest(self.variants_raw) == self.variants_sha256)
        values = journal._decode(self.variants_raw, MAX_VARIANTS)
        catalog = self.catalog(root)
        require(type(values) is list and 0 < len(values) <= 20)
        approved = scheduler.validate_variants(values, catalog)
        require(sum(map(len, approved.values())) == len(values))
        require(len(approved) == len(values))  # one variant per base text
        for kind, cap in (("card", 15), ("video", 5)):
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
