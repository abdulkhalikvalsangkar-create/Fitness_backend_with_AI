"""_complete_scan_jobs(): a finished product_scan job's `blocks` get copied
into payload.blocks -- echoing the identical data back again under
scan_job_results roughly doubled response size for nothing (live evidence:
a 119 KB response for an 18-ingredient scan). Restaurant jobs have no
`blocks`/`analysis` key at all and must keep getting their full result back,
since flutter_api.md documents reading the restaurant result from
scan_job_results[0] directly (payload.blocks is never updated for those).
"""

from __future__ import annotations

import os
import unittest
from unittest import mock

os.environ.setdefault("APP_ENV", "development")
os.environ.setdefault("JWT_SECRET", "test-secret-for-complete-scan-jobs-32-bytes")

from apps.api import actions
from apps.api.security import Principal
from packages.domain.enums import JobStatus, JobType
from packages.domain.models import JobRecord

PRINCIPAL = Principal(user_id="u1")


def _job(job_id: str, result: dict) -> JobRecord:
    return JobRecord(
        job_id=job_id,
        job_type=JobType.PRODUCT_SCAN,
        status=JobStatus.SUCCEEDED,
        result=result,
    )


class CompleteScanJobsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(actions, "session_scope").start()

    def test_product_scan_blocks_and_analysis_are_not_echoed_twice(self) -> None:
        job = _job("j1", {"blocks": [{"block_id": "verdict_1"}], "analysis": {"big": "blob"}, "trace": {"ms": 5}})
        mock.patch.object(actions.JobRepository, "get", return_value=job).start()

        result = actions._complete_scan_jobs(
            {"pending_jobs": ["j1"], "payload": {"blocks": []}}, PRINCIPAL, mock.Mock()
        )

        self.assertEqual(result["payload"]["blocks"], [{"block_id": "verdict_1"}])
        self.assertNotIn("blocks", result["scan_job_results"][0])
        self.assertNotIn("analysis", result["scan_job_results"][0])
        self.assertEqual(result["scan_job_results"][0]["trace"], {"ms": 5})

    def test_restaurant_result_is_untouched(self) -> None:
        """No `blocks` key at all -- the stripping branch never runs, so the
        full restaurant payload (summary/findings/etc) survives intact."""
        job = _job("j2", {"query": "Truffles", "summary": "No adverse findings.", "findings": []})
        mock.patch.object(actions.JobRepository, "get", return_value=job).start()

        result = actions._complete_scan_jobs(
            {"pending_jobs": ["j2"], "payload": {"blocks": []}}, PRINCIPAL, mock.Mock()
        )

        self.assertEqual(
            result["scan_job_results"][0],
            {"query": "Truffles", "summary": "No adverse findings.", "findings": []},
        )
        self.assertEqual(result["payload"]["blocks"], [])


if __name__ == "__main__":
    unittest.main()
