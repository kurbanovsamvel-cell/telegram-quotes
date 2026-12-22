"""TASK-009: non-executable production descriptor and read-only review report.

This module intentionally has no path to a live/connected runtime. A valid
descriptor means SAFE FOR OFFLINE REVIEW, never permission to publish.
"""
from __future__ import annotations

import copy
from pathlib import Path

from . import content, media_library as local, schedule_rules as rules

REPO = "kurbanovsamvel-cell/telegram-quotes"
DEV_REF = "refs/heads/dev/telegram-modernization"
STATE_REF = "refs/heads/bot-state"
BASE_CONTENT_COMMIT = "24b057ea547153dc9ac0fbe1438a7d842bde928f"
# The unchanged approved source catalog, NOT a proof of remote HEAD or owner
# approval to release. Compare canonical digests instead of whitespace.
BASE_CATALOG_SHA256 = "6871ae86a12ab9d9d7061427751b95920bda9127d0f8b7268951f4a2d3537222"
MAX_CONFIG = 16_384
FIELDS = {
    "schema_version", "mode", "publication_enabled", "repository", "development_ref",
    "future_state_ref", "content_baseline", "schedule_profile", "schedule_policy_approved",
    "daily_refresh", "live_transport_enabled", "remote_state_enabled",
    "media_inventory_approved", "release_approved",
}
FALSE_FIELDS = (
    "publication_enabled", "schedule_policy_approved", "live_transport_enabled",
    "remote_state_enabled", "media_inventory_approved", "release_approved",
)
REFRESH_FIELDS = {
    "schedule_enabled", "suggested_time_msk", "provider", "text_candidates",
    "card_targets", "video_targets", "auto_approve",
}


class ReleaseGateError(ValueError):
    """Fixed diagnostic only; do not expose arbitrary input."""


def _fail():
    raise ReleaseGateError("disabled runtime descriptor not verified; HOLD")


def validate_descriptor(descriptor):
    # All unknown fields, missing keys, true switches, path overrides, real
    # provider IDs and purported approvals fail closed. No pass-by-evidence.
    try:
        if (type(descriptor) is not dict or set(descriptor) != FIELDS
                or type(descriptor["schema_version"]) is not int
                or descriptor["schema_version"] != 1
                or descriptor["mode"] != "disabled"
                or descriptor["repository"] != REPO or descriptor["development_ref"] != DEV_REF
                or descriptor["future_state_ref"] != STATE_REF
                or any(descriptor[key] is not False for key in FALSE_FIELDS)):
            _fail()
        baseline = descriptor["content_baseline"]
        if (type(baseline) is not dict or set(baseline) != {"commit", "catalog_sha256", "posts"}
                or baseline["commit"] != BASE_CONTENT_COMMIT
                or baseline["catalog_sha256"] != BASE_CATALOG_SHA256
                or type(baseline["posts"]) is not int or baseline["posts"] != 148):
            _fail()
        rules.validate_new_profile(descriptor["schedule_profile"])
        daily = descriptor["daily_refresh"]
        if (type(daily) is not dict or set(daily) != REFRESH_FIELDS
                or daily["schedule_enabled"] is not False or daily["auto_approve"] is not False
                or daily["suggested_time_msk"] != "04:00" or daily["provider"] is not None):
            _fail()
        for key, maximum in (("text_candidates", 15), ("card_targets", 15), ("video_targets", 5)):
            if type(daily[key]) is not int or not 0 <= daily[key] <= maximum:
                _fail()
        return copy.deepcopy(descriptor)
    except Exception:
        _fail()


def load_descriptor(repo_root: Path) -> dict:
    try:
        return validate_descriptor(local.read_local_json(
            Path(repo_root) / "config/runtime.disabled.json", MAX_CONFIG))
    except Exception:
        _fail()


def verified_catalog(descriptor, repo_root: Path) -> dict:
    descriptor = validate_descriptor(descriptor)
    try:
        catalog = local.read_local_json(Path(repo_root) / "content/posts.json", 10_000_000)
        content.validate_catalog(catalog, repo_root)
        if (local.manifest_sha256(catalog) != descriptor["content_baseline"]["catalog_sha256"]
                or len(catalog["posts"]) != 148
                or any(p["status"] != "approved" for p in catalog["posts"])):
            _fail()
        return catalog
    except Exception:
        _fail()


def review_report(repo_root: Path) -> dict:
    """Only local evidence. No network, state initialization, credentials or gate bypass."""
    descriptor = load_descriptor(repo_root)
    catalog = verified_catalog(descriptor, repo_root)
    return {
        "status": "disabled_descriptor_valid",
        "mode": "HOLD",
        "publication_enabled": False,
        "release_ready": False,
        "transport_calls": 0,
        "remote_state_writes": 0,
        "catalog_posts": len(catalog["posts"]),
        "catalog_sha256": descriptor["content_baseline"]["catalog_sha256"],
        "declared_catalog_commit": descriptor["content_baseline"]["commit"],
        "profile_is_proposal": True,
        "max_card_targets": descriptor["daily_refresh"]["card_targets"],
        "max_video_targets": descriptor["daily_refresh"]["video_targets"],
        "max_text_candidates": descriptor["daily_refresh"]["text_candidates"],
        "suggested_refresh_time_msk": descriptor["daily_refresh"]["suggested_time_msk"],
        "refresh_schedule_enabled": False,
        "release_blockers": [
            "production_entrypoint_and_ci_not_approved",
            "owner_schedule_profile_not_approved",
            "media_and_content_review_pending",
            "state_branch_permissions_and_migration_not_verified",
            "credentials_and_actual_api_not_verified",
            "legacy_drain_and_history_reconciliation_pending",
            "provider_and_budget_not_approved",
            "separate_release_authorization_required",
        ],
    }
