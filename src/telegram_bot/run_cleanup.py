"""TASK-013B: pure PREVIEW of successful old post.yml runs.

No GitHub API calls, deletion, credentials or scheduler. A run conclusion is
not proof of a Telegram receipt. An archive attestation in a fixture is not
authority for real deletion; actual cleanup needs separately reviewed journal.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

REPO = "kurbanovsamvel-cell/telegram-quotes"
WORKFLOW_ID = 460348097
WORKFLOW_NAME = "Post quote to channel"
BRANCH = "main"
RETENTION_DAYS = 7
MAX_SCAN = 1000
MAX_BATCH = 200
FIELDS = frozenset({"databaseId", "workflowDatabaseId", "workflowName", "headBranch",
                    "status", "conclusion", "createdAt", "updatedAt"})


class CleanupError(ValueError):
    """Fixed diagnostic only."""


def _fail():
    raise CleanupError("invalid cleanup evidence; HOLD, no deletion")


def _positive_id(x):
    if type(x) is not int or not 1 <= x <= 2**63-1:
        _fail()
    return x


def _when(x):
    if type(x) is not str or not x.endswith("Z"):
        _fail()
    try:
        dt = datetime.fromisoformat(x[:-1]+"+00:00")
        if dt.utcoffset()!=timedelta(0):
            _fail()
        return dt
    except (ValueError,TypeError,OverflowError):
        _fail()


@dataclass(frozen=True)
class Preview:
    review_only_ids: tuple[int,...]
    archived_fixture_ids: tuple[int,...]
    preserved_count: int
    deletion_enabled: bool = False


def preview_runs(runs, *, now, archive_verified_ids=(), pinned_ids=(),
                 reconciliation_complete=False):
    """Only old, completed successful main/post.yml runs, no deletion.

    The default has no verified archive or reconciliation. All possible old
    successes are review-only. A production cleanup must freshly re-read run
    status, attempt, workflow, journal/receipt linkage and pins before delete.
    This planner deliberately has no such authenticated implementation.
    """
    if type(now) is not datetime or now.utcoffset()!=timedelta(0):
        _fail()
    if type(runs) is not list or len(runs)>MAX_SCAN:
        _fail()
    if type(reconciliation_complete) is not bool:
        _fail()
    if type(archive_verified_ids) not in (tuple,list) or type(pinned_ids) not in (tuple,list):
        _fail()
    verified={_positive_id(x) for x in archive_verified_ids}
    pins={_positive_id(x) for x in pinned_ids}
    seen=set()
    successes=[]
    for run in runs:
        if type(run) is not dict or set(run)!=FIELDS:
            _fail()
        rid=_positive_id(run["databaseId"])
        if rid in seen:
            _fail()
        seen.add(rid)
        if (_positive_id(run["workflowDatabaseId"])!=WORKFLOW_ID
                or run["workflowName"]!=WORKFLOW_NAME
                or run["headBranch"]!=BRANCH):
            _fail()
        if type(run["status"]) is not str or type(run["conclusion"]) not in (str,type(None)):
            _fail()
        created,updated=_when(run["createdAt"]),_when(run["updatedAt"])
        if not created<=updated<=now:
            _fail()
        if run["status"]=="completed" and run["conclusion"]=="success":
            successes.append((updated,rid,created))
    successes.sort(reverse=True)
    # Keep newest success in the scan even when old, plus all failures/cancelled,
    # non-completed, pinned and recent runs. Unknown archive evidence never qualifies.
    old=sorted((updated,rid) for updated,rid,created in successes[1:]
        if updated <= now-timedelta(days=RETENTION_DAYS)
        and created <= now-timedelta(days=RETENTION_DAYS) and rid not in pins)
    review=tuple(rid for _,rid in old[:MAX_BATCH])
    archived=tuple(rid for rid in review if reconciliation_complete and rid in verified)
    return Preview(review,archived,len(runs)-len(review))
