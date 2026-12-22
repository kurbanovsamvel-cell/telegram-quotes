"""TASK-009: reproducible daily draft selection, no provider or scheduler.

Builds one private TASK-007 handoff for a Moscow date. Existing verified draft
assets may be reserved. Nothing is approved, rendered, sent or written here.
"""
from __future__ import annotations

import hashlib
from pathlib import Path
from datetime import datetime

from . import content, generation_gateway as gateway, media_library as media, refresh
from .release_gate import load_descriptor, verified_catalog

FIXTURE_PROVIDER = "offline-editorial-fixture-v1"


def _seed_order(ids, day, catalog_digest, seed, kind):
    # Stable pseudorandom order independent of catalog array order or Python RNG.
    def key(post_id):
        return hashlib.sha256(f"{day}:{catalog_digest}:{seed}:{kind}:{post_id}".encode("ascii")).digest()
    return sorted(ids, key=lambda x: (key(x), x))


def daily_brief(repo_root: Path, asset_root: Path, draft_root: Path,
                refresh_root: Path, *, at: datetime, seed: int) -> dict:
    """Read-only choice of distinct eligible text IDs, bounded by remaining budget.

    The caller retains the exact brief and uses generation_gateway.prepare_response
    separately with a supplied offline result. Changes during selection are
    revalidated by build_brief, and may safely block. No retries or auto-approval.
    """
    try:
        if type(seed) is not int or not 0 <= seed < 2**64:
            raise media.MediaError("invalid explicit daily preview seed")
        at = media._utc(at)
        descriptor = load_descriptor(repo_root)
        catalog = verified_catalog(descriptor, repo_root)
        daily = descriptor["daily_refresh"]
        posts = {p["id"]: p for p in catalog["posts"]
                 if p["type"] == "text" and p["status"] == "approved"}
        day = at.astimezone(media.MSK).date().isoformat()
        digest = descriptor["content_baseline"]["catalog_sha256"]
        # The gateway will take its own locks and repeat validation; no stale
        # inventory result alone can authorize a draft job.
        with refresh._journal_root(repo_root, asset_root, draft_root, refresh_root, write=False):
            with refresh._inventory(repo_root, asset_root, draft_root) as (inventory, _, _):
                used = gateway._media_usage(inventory, at)
                reserve_pairs = {(m["post_id"], m["kind"]) for m in inventory.values()
                                 if m["post_id"] in posts and
                                 m["post_sha256"] == content.content_digest(posts[m["post_id"]])}
                room = {kind: maximum - used[kind] for kind, maximum in media.LIMITS.items()}
                stock_room = media.MAX_INVENTORY - len(inventory)
                taken = set()
                targets = []
                quotas = {"card": daily["card_targets"], "video": daily["video_targets"]}
                # Alternate types so a small source cannot be consumed by only
                # one kind before the other gets a chance. Keep targets distinct.
                ranked = {kind: _seed_order(posts, day, digest, seed, kind) for kind in quotas}
                for index in range(max(quotas.values(), default=0)):
                    for kind in ("card", "video"):
                        if index >= quotas[kind]:
                            continue
                        chosen = next((pid for pid in ranked[kind]
                            if pid not in taken and ((pid, kind) in reserve_pairs or
                                                     (room[kind] > 0 and stock_room > 0))), None)
                        if chosen is None:
                            continue
                        if (chosen, kind) not in reserve_pairs:
                            room[kind] -= 1
                            stock_room -= 1
                        taken.add(chosen)
                        targets.append({"post_id": chosen, "kind": kind})
        selection = {"provider_id": FIXTURE_PROVIDER, "text_limit": daily["text_candidates"],
                     "media_targets": targets}
        # This second read validates manifests, hashes, prior preparation,
        # dates, remaining budgets and exact approved base text snapshot.
        return gateway.build_brief(catalog, repo_root, asset_root, draft_root, refresh_root,
                                   selection, at=at)
    except Exception:
        raise media.MediaError("daily draft preview stopped; no publication or approval") from None


def retain_daily_brief(repo_root: Path, asset_root: Path, draft_root: Path,
                       refresh_root: Path, output_root: Path, *, at: datetime,
                       seed: int, confirm: bool = False) -> dict:
    """Explicit private local handoff write, never overwrite or print draft text."""
    import os
    from contextlib import ExitStack
    if confirm is not True:
        raise media.MediaError("explicit private handoff confirmation required")
    try:
        # Check disjoint private destination before computing the brief.
        with ExitStack() as stack:
            paths = [stack.enter_context(media._open_root(p)) for p in
                     (repo_root, asset_root, draft_root, refresh_root, output_root)]
            out_path, fd = paths[-1]
            checkout = Path(__file__).resolve().parents[2]
            others = [p for p, _ in paths[:-1]] + [checkout]
            if any(out_path.is_relative_to(p) or p.is_relative_to(out_path) for p in others):
                raise media.MediaError("private handoff root must be separate")
            if any((p / ".git").exists() or (p / ".git").is_symlink()
                   for p in (out_path, *out_path.parents)):
                raise media.MediaError("private handoff root must not be a worktree")
            info = os.fstat(fd)
            if info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise media.MediaError("private handoff root must be owner-only")
            brief = daily_brief(repo_root, asset_root, draft_root, refresh_root, at=at, seed=seed)
            name = "brief-" + brief["day_msk"] + ".json"
            media._write_new(fd, name, media._canonical(brief))
            return {"status": "private_brief_retained", "day_msk": brief["day_msk"],
                    "filename": name, "brief_sha256": brief["brief_sha256"],
                    "card_targets": sum(t["kind"] == "card" for t in brief["media_targets"]),
                    "video_targets": sum(t["kind"] == "video" for t in brief["media_targets"]),
                    "text_candidates": brief["text_limit"], "publication_enabled": False,
                    "schedule_active": False, "provider_calls": 0}
    except Exception:
        raise media.MediaError("private handoff not verified; no publication") from None
