"""TASK-022 offline regular-text policy; no credentials, workflow or network.

A validated, owner-pinned daily CSV becomes an immutable text-only catalog.
A confirmed pilot is retained as the first four journal events. No state reset
or automatic repetition. Production snapshot transport and checkpointing are
separate release gates.
"""
from __future__ import annotations

import csv
import hashlib
import io
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
import random
import unicodedata
from uuid import UUID, uuid5

from . import content, scheduler, state, schedule_rules as rules, remote_sharded_trial as pilot
from .live_text_trial import TEXT as PILOT_TEXT
from .telegram_client import prepare_publication

POST_COUNT = 100
ATTRIBUTED_COUNT = 50
MAX_CSV_BYTES = 256 * 1024
NAMESPACE = UUID("b1d49a89-e954-47cb-b969-89ab2f1e8d92")
KNOWN_LEGACY_LAST = "Любовь – единственный ответ на человеческое одиночество"


class RegularError(ValueError):
    """Fixed diagnostic. No raw text or credentials."""


def check(ok, reason="regular text policy not verified; HOLD"):
    if not ok:
        raise RegularError(reason)


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def text_key(text):
    return content.normalized_text(text.replace("—", "–"))


def stable_id(text):
    return str(uuid5(NAMESPACE, text_key(text)))


@dataclass(frozen=True)
class ApprovedTextBundle:
    day: str
    commit: str
    sha256: str
    raw: bytes

    def catalog(self, root: Path):
        return self._catalog(root, attributed_counts=(0, ATTRIBUTED_COUNT))

    def _catalog(self, root: Path, *, attributed_counts, post_count=POST_COUNT):
        """Revalidate exact bytes at every use. The caller must attest approval
        and actual Git commit lookup before constructing this offline descriptor.
        """
        check(type(self.raw) is bytes and 0 < len(self.raw) <= MAX_CSV_BYTES)
        check(digest(self.raw) == self.sha256, "daily CSV digest mismatch")
        try:
            check(date.fromisoformat(self.day).isoformat() == self.day)
            scheduler._sha(self.commit, 40)
            rows = list(csv.reader(io.StringIO(self.raw.decode("utf-8"), newline=""),
                                   delimiter=";", strict=True))
        except (ValueError, UnicodeError, csv.Error):
            raise RegularError("invalid approved daily text bundle") from None
        check(len(rows) == post_count, "daily CSV row count mismatch")
        posts = []
        seen = set()
        attributed = 0
        for row in rows:
            check(len(row) == 2, "daily CSV requires exactly text and author fields")
            text, author_field = row
            author = None
            if author_field:
                # The CSV stores the author's line with a single ASCII hyphen
                # prefix; the renderer supplies the en dash. The name itself
                # must be nonempty and cannot introduce another line/prefix.
                check(author_field.startswith("-"), "invalid daily author prefix")
                author = author_field[1:]
                check(bool(author) and author[0].isalpha() and author == author.strip()
                      and all(c.isalpha() or unicodedata.category(c).startswith("M")
                              or c in " .-–'’" for c in author),
                      "invalid daily author name")
                attributed += 1
            key = text_key(text)
            check(bool(key) and text == text.strip() and "—" not in text and "\n" not in text and "\r" not in text)
            check(key not in seen, "duplicate daily text")
            seen.add(key)
            posts.append({"id": stable_id(text), "type":"text", "text":text, "author":author,
                          # Owner approval pins the CSV bytes, not independent
                          # verification of a quotation. Sources and rights
                          # must be verified by the editor before approval.
                          "source":("Автор указан в утверждённом суточном CSV; первоисточник требует редакционной проверки."
                                    if author else "Оригинальная редакционная фраза проекта; не цитата известного автора."),
                          "attribution_status":"unverified", "status":"approved", "tags":[],
                          "media":None, "cta_policy":"never"})
        # Historical all-original bundles and their immutable digests remain
        # replayable; a mixed package must implement the exact 50/50 policy.
        check(attributed in attributed_counts, "daily CSV attribution count mismatch")
        catalog = {"schema_version":1,"posts":posts}
        content.validate_catalog(catalog, root)
        for post in posts:
            # Validates exact rendered payload length/link policy and absence of media.
            prepare_publication(catalog, root, post_id=post["id"], cta_planned=False)
        return catalog


def bundle_seed(bundle):
    return int.from_bytes(hashlib.sha256((bundle.day+":"+bundle.sha256).encode()).digest()[:8],"big") & ((1<<63)-1)


def profile():
    p = rules.profile_defaults()
    p.update(daily_limit=60, cta_percent=0, max_branded_cards_per_day=0,
             max_branded_videos_per_day=0)
    return p


def media_profile():
    p = profile()
    p.update(max_branded_cards_per_day=15, max_branded_videos_per_day=5)
    return p


def day_night_profile(*, media_enabled=False):
    p = media_profile() if media_enabled else profile()
    p.update(hourly_policy=rules.HOURLY_POLICY, max_per_hour=4, planned_interval_seconds=720,
             max_lateness_seconds=600)
    return p

def balanced_profile():
    """New immutable plan: 30 captionless pictures and 30 standalone texts."""
    p = day_night_profile()
    p.update(hourly_policy=rules.BALANCED_HOURLY_POLICY,
             max_branded_cards_per_day=rules.BALANCED_CARD_COUNT)
    return p


def footer_profile(carry,*,card_heavy=False,card_medium=False,short_footer=False,card_quiet=False,card_themed=False):
    """New immutable footer-bearing profile; legacy v1/v2 remain distinct."""
    p=balanced_profile()
    check(type(card_heavy) is bool and type(card_medium) is bool and type(short_footer) is bool
          and type(card_quiet) is bool and type(card_themed) is bool and sum((card_heavy,card_medium,card_quiet,card_themed))<=1
          and (not short_footer or card_medium or card_quiet or card_themed))
    p.update(hourly_policy=rules.THEMED_HOURLY_POLICY if card_themed else rules.QUIET_HOURLY_POLICY if card_quiet else rules.SHORT_FOOTER_HOURLY_POLICY if short_footer else rules.MEDIUM_FOOTER_HOURLY_POLICY if card_medium else rules.HEAVY_FOOTER_HOURLY_POLICY if card_heavy else rules.FOOTER_HOURLY_POLICY,footer_carry=carry)
    if card_quiet or card_themed:
        p.update(max_branded_cards_per_day=rules.QUIET_CARD_COUNT, allowed_hours=list(rules.QUIET_HOURS), daily_limit=20,max_per_hour=2)
    elif card_medium:
        p["max_branded_cards_per_day"]=rules.MEDIUM_CARD_COUNT
    elif card_heavy:
        p["max_branded_cards_per_day"]=rules.HEAVY_CARD_COUNT
    rules.validate_profile(p)
    return p


def pilot_prefix(current):
    """Require the genuine shape of a confirmed single pilot, without reset.

    Actual immutable commit and anchor are separately verified by the GitHub
    transport. This pure function checks the prefix, not external authenticity.
    """
    state.validate_state(current)
    check(current["schema_version"] == state.SCHEDULE_SCHEMA_VERSION and current["revision"] >= 4)
    events = current["journal"][:4]
    check([x["action"] for x in events] == ["upgrade_schedule","schedule_day","reserve_scheduled","confirm"])
    prefix = state.initial_state(current["initial_cycle_id"])
    for event in events:
        state._apply(prefix,event)
    pilot._pilot(prefix)
    slot = prefix["plan_slots"][0]
    check(slot["status"] == "confirmed")
    check(current["cycle_id"] == prefix["cycle_id"], "cycle reset not allowed")
    return events[1]["date"]


def _check_regular_history(current):
    start_day = pilot_prefix(current)
    assigned = set()
    previous=None
    for e in current["journal"][4:]:
        action = e["action"]
        check(action in {"schedule_day","reserve_scheduled","confirm","reject","unknown","expire","reconcile_rejected"},
              "unsupported regular event")
        if action=="reconcile_rejected":
            check(previous is not None and previous["action"]=="unknown"
                  and e["slot_id"]==previous["slot_id"] and e["attempt_id"]==previous["attempt_id"]
                  and e["owner_approved"] is True and e["retry_after"] is None,
                  "only explicit owner-verified unknown-not-sent reconciliation")
        if previous is not None and previous["action"]=="reconcile_rejected":
            check(action=="expire" and e["slot_id"]==previous["slot_id"],
                  "owner-reconciled slot must expire without retry")
        previous=e
        if action == "schedule_day":
            p=e["profile"]; footer=rules.footer_policy(p)
            check(e["date"] > start_day and
                  (p==footer_profile(p["footer_carry"],card_heavy=rules.heavy_policy(p),card_medium=rules.medium_policy(p),short_footer=rules.short_footer_policy(p),card_quiet=rules.quiet_policy(p) and not rules.themed_policy(p),card_themed=rules.themed_policy(p)) if footer else
                   p in (profile(), media_profile(), day_night_profile(), day_night_profile(media_enabled=True), balanced_profile())))
            text_only=p in (profile(),day_night_profile())
            for a in e["assignments"]:
                check(not a["cta_planned"] or footer)
                if text_only:
                    check(a["variant_type"] == "plain" and a["media_sha256"] is None)
                if rules.balanced_policy(p):
                    check(a["variant_type"] in ("plain", "card"), "balanced policy forbids public video")
                check(a["post_id"] not in assigned)
                assigned.add(a["post_id"])
    for s in current["plan_slots"]:
        check(len(s["attempts"]) <= 1, "automatic retry forbidden")
    return start_day


def plan_day(current, bundle, root, *, at, run_id):
    """One deterministic plan per new Moscow day, max 60; no backfilling pilot day."""
    pilot_day = _check_regular_history(current)
    at = scheduler._utc(at)
    day = rules.local_day(at)
    check(type(bundle) is ApprovedTextBundle and bundle.day == day and day > pilot_day,
          "no approved snapshot for the new Moscow day")
    check(not any(e["action"] == "schedule_day" and e["date"] == day for e in current["journal"]),
          "day already planned; retain existing plan")
    check(not any(s["status"] in {"reserved","unknown"} for s in current["plan_slots"]),
          "unresolved attempt blocks planning")
    # Earlier posts use deterministic text-derived UUIDs. The historic pilot
    # had a different UUID, so also exclude its exact normalized text and the
    # last owner-verified legacy text. No claim of semantic deduplication.
    excluded = {text_key(PILOT_TEXT), text_key(KNOWN_LEGACY_LAST)}
    catalog = bundle.catalog(root)
    posts = [p for p in catalog["posts"] if text_key(p["text"]) not in excluded]
    seed = bundle_seed(bundle)
    random.Random(seed).shuffle(posts)
    return scheduler.build_day_plan(current, {"schema_version":1,"posts":posts}, [], root,
                                    content_commit=bundle.commit, profile=day_night_profile(), seed=seed,
                                    at=at, run_id=run_id)
