"""Offline-only retention decision tests; no API or deletion."""
from datetime import datetime, timedelta, timezone
import unittest
from telegram_bot.run_cleanup import preview_runs, CleanupError, WORKFLOW_ID, WORKFLOW_NAME

NOW=datetime(2026,12,22,12,tzinfo=timezone.utc)

def run(i, days=8, *, status="completed", conclusion="success", **kw):
    d=dict(databaseId=i,workflowDatabaseId=WORKFLOW_ID,workflowName=WORKFLOW_NAME,
           headBranch="main",status=status,conclusion=conclusion,
           createdAt=(NOW-timedelta(days=days,minutes=1)).isoformat().replace("+00:00","Z"),
           updatedAt=(NOW-timedelta(days=days)).isoformat().replace("+00:00","Z"))
    return d|kw

class CleanupTests(unittest.TestCase):
    def test_default_preview_has_no_delete_or_archive_proof(self):
        result=preview_runs([run(1,9),run(2,8),run(3,0)],now=NOW)
        self.assertEqual(result.review_only_ids,(1,2))
        self.assertEqual(result.archived_fixture_ids,())
        self.assertFalse(result.deletion_enabled)

    def test_archive_pins_and_reconciliation(self):
        data=[run(1,9),run(2,8),run(3,0)]
        result=preview_runs(data,now=NOW,archive_verified_ids=(1,2),pinned_ids=(2,),
                            reconciliation_complete=True)
        self.assertEqual(result.archived_fixture_ids,(1,))
        self.assertFalse(result.deletion_enabled)
        self.assertEqual(preview_runs(data,now=NOW,archive_verified_ids=(1,)).archived_fixture_ids,())

    def test_old_newest_success_and_every_error_kept(self):
        data=[run(1,9),run(2,8),run(3,10,conclusion="failure"),
              run(4,10,conclusion="cancelled"),run(5,10,status="in_progress",conclusion=None)]
        result=preview_runs(data,now=NOW)
        self.assertEqual(result.review_only_ids,(1,))
        self.assertEqual(result.preserved_count,4)

    def test_recent_retry_protected_by_updated_at(self):
        data=[run(1,9,updatedAt=(NOW-timedelta(days=1)).isoformat().replace("+00:00","Z")),
              run(2,0),run(3,7)]
        self.assertEqual(preview_runs(data,now=NOW).review_only_ids,(3,))

    def test_bad_scope_duplicate_and_malformed_rejected(self):
        for data in ([run(1,workflowDatabaseId=99)],[run(1,headBranch="dev")],
                     [run(1),run(1)],[run(True)],[run(1,createdAt="bad")],
                     [run(1,-1)],[run(1,workflowName="other")]):
            with self.subTest(data=data),self.assertRaises(CleanupError):
                preview_runs(data,now=NOW)

    def test_empty_and_bound(self):
        self.assertEqual(preview_runs([],now=NOW).review_only_ids,())
        data=[run(i,8) for i in range(1,251)]+[run(251,0)]
        self.assertEqual(len(preview_runs(data,now=NOW).review_only_ids),200)
        with self.assertRaises(CleanupError):
            preview_runs([run(i) for i in range(1,1002)],now=NOW)

    def test_invalid_archive_or_confirmation_fail_closed(self):
        for kw in (dict(archive_verified_ids=(True,)),dict(pinned_ids=("1",)),
                   dict(reconciliation_complete=1)):
            with self.assertRaises(CleanupError):
                preview_runs([run(1)],now=NOW,**kw)

if __name__=="__main__":unittest.main()
