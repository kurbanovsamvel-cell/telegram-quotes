"""Private offline soundtrack matching. Rights declarations are not legal proof."""
from __future__ import annotations
import random
from . import media_library as library
from .media_render import MediaError

MOODS=frozenset({"energy","confidence","hope","reflection","calm","connection","resilience","neutral"})
def choose_soundtrack(moods,tracks,*,seed,public=False):
    """Match explicit editorial mood tags, seeded tie-breaking, no unrelated fallback.

    Tracks are private asset metadata and selected pre-cut audio, never URLs.
    For public selection require all rights fields; unknown matches pause.
    """
    if (type(moods) not in (list,tuple) or not moods or any(type(m) is not str or m not in MOODS for m in moods)
            or len(set(moods))!=len(moods) or type(seed) is not int or not 0<=seed<2**63
            or type(public) is not bool or type(tracks) is not list or len(tracks)>100):
        raise MediaError("invalid soundtrack selection")
    eligible=[];seen=set()
    for track in tracks:
        if type(track) is not dict or set(track)!={"asset","moods"}:
            raise MediaError("invalid soundtrack metadata")
        a,tags=track["asset"],track["moods"]
        library._asset_metadata(a,"audio","video")
        if (type(tags) is not list or not tags or any(type(t) is not str or t not in MOODS for t in tags)
                or len(set(tags))!=len(tags) or a["sha256"] in seen):
            raise MediaError("invalid or duplicate soundtrack metadata")
        seen.add(a["sha256"])
        if public and not(a["rights"]["telegram"] and a["rights"]["public_github"]):
            continue
        overlap=len(set(moods)&set(tags))
        if overlap:eligible.append((overlap,a))
    if not eligible:return None
    highest=max(x[0] for x in eligible)
    options=sorted((a for score,a in eligible if score==highest),key=lambda a:a["sha256"])
    return random.Random(seed).choice(options)
