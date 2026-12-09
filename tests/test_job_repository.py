"""JobRepository.enqueue(): idempotency must not trap a token forever on one
early wrong verdict.

Chemical research treats "rejected" as a successful job (no exception, a
normal `succeeded` row) — so the generic idempotency check that returns any
existing row for the key, regardless of what it concluded, would mean a
token wrongly rejected once (bad prompt, bad luck) can never be looked at
again no matter how many times the product is rescanned. `retry_if_result_status`
is the escape hatch: it re-arms the same row for another attempt instead.
"""

from __future__ import annotations

import json
import unittest

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from packages.domain.enums import JobType
from packages.storage.repositories.jobs import JobRepository

JOB_DDL = """
CREATE TABLE job (
  job_id           VARCHAR(64)  NOT NULL PRIMARY KEY,
  job_type         VARCHAR(48)  NOT NULL,
  status           VARCHAR(16)  NOT NULL DEFAULT 'queued',
  user_id          VARCHAR(64)  NULL,
  idempotency_key  VARCHAR(191) NULL UNIQUE,
  payload          TEXT         NOT NULL,
  result           TEXT         NULL,
  error            TEXT         NULL,
  attempts         INT          NOT NULL DEFAULT 0,
  max_attempts     INT          NOT NULL DEFAULT 3,
  priority         INT          NOT NULL DEFAULT 100,
  claim_token      CHAR(32)     NULL,
  worker_id        VARCHAR(64)  NULL,
  available_at     DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
  lease_expires_at DATETIME     NULL,
  created_at       DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at       DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
  finished_at      DATETIME     NULL
)
"""


class EnqueueRetryTests(unittest.TestCase):
    def setUp(self) -> None:
        engine = create_engine("sqlite:///:memory:")
        with engine.begin() as conn:
            conn.execute(text(JOB_DDL))
        self.session = sessionmaker(bind=engine)()
        self.addCleanup(self.session.close)
        self.repo = JobRepository(self.session)

    def _mark_succeeded(self, job_id: str, result: dict) -> None:
        self.session.execute(
            text("UPDATE job SET status = 'succeeded', result = :r WHERE job_id = :j"),
            {"r": json.dumps(result), "j": job_id},
        )

    def _mark_failed(self, job_id: str) -> None:
        # Mirrors JobRepository.fail()'s terminal branch: no result at all,
        # only an error -- a job that exhausted its retries without ever
        # succeeding.
        self.session.execute(
            text("UPDATE job SET status = 'failed', error = 'provider timeout', result = NULL WHERE job_id = :j"),
            {"j": job_id},
        )

    def test_a_rejected_result_is_reused_by_default(self) -> None:
        """Existing behaviour, unchanged when the caller asks for nothing
        special: any prior row for the key, whatever it concluded, is
        reused."""
        first = self.repo.enqueue(
            JobType.CHEMICAL_RESEARCH, {"token": "627"}, idempotency_key="chem:627"
        )
        self._mark_succeeded(first, {"status": "rejected"})

        second = self.repo.enqueue(
            JobType.CHEMICAL_RESEARCH, {"token": "627"}, idempotency_key="chem:627"
        )
        self.assertEqual(first, second)
        status = self.session.execute(
            text("SELECT status FROM job WHERE job_id = :j"), {"j": first}
        ).scalar()
        self.assertEqual(status, "succeeded")

    def test_rejected_result_is_rearmed_when_asked_to_retry(self) -> None:
        first = self.repo.enqueue(
            JobType.CHEMICAL_RESEARCH, {"token": "627"}, idempotency_key="chem:627"
        )
        self._mark_succeeded(first, {"status": "rejected"})

        second = self.repo.enqueue(
            JobType.CHEMICAL_RESEARCH,
            {"token": "627"},
            idempotency_key="chem:627",
            retry_if_result_status={"rejected", "not_found"},
        )

        self.assertEqual(first, second, "same row re-armed, not a new job")
        row = self.session.execute(
            text("SELECT status, result, attempts FROM job WHERE job_id = :j"),
            {"j": first},
        ).mappings().first()
        self.assertEqual(row["status"], "queued")
        self.assertIsNone(row["result"])
        self.assertEqual(row["attempts"], 0)

    def test_a_published_result_is_never_rearmed(self) -> None:
        """A genuinely resolved chemical must not be re-researched just
        because the caller always passes retry_if_result_status — only the
        inconclusive outcomes in that set trigger a retry."""
        first = self.repo.enqueue(
            JobType.CHEMICAL_RESEARCH, {"token": "citric acid"}, idempotency_key="chem:citric_acid"
        )
        self._mark_succeeded(first, {"status": "published", "chemical_id": "citric_acid"})

        second = self.repo.enqueue(
            JobType.CHEMICAL_RESEARCH,
            {"token": "citric acid"},
            idempotency_key="chem:citric_acid",
            retry_if_result_status={"rejected", "not_found"},
        )
        self.assertEqual(first, second)
        status = self.session.execute(
            text("SELECT status FROM job WHERE job_id = :j"), {"j": first}
        ).scalar()
        self.assertEqual(status, "succeeded")

    def test_a_failed_job_is_always_rearmed_even_without_retry_param(self) -> None:
        """A job that exhausted its retries never produced a usable result —
        there is nothing to protect, so it is always re-armed, even for a
        caller that never passes retry_if_result_status. Without this, one
        transient provider timeout permanently strands a token: every later
        rescan's enqueue call hands back the same dead 'failed' row, and the
        worker correctly shows 0 jobs because nothing new was ever queued."""
        first = self.repo.enqueue(
            JobType.CHEMICAL_RESEARCH, {"token": "627"}, idempotency_key="chem:627"
        )
        self._mark_failed(first)

        second = self.repo.enqueue(
            JobType.CHEMICAL_RESEARCH, {"token": "627"}, idempotency_key="chem:627"
        )

        self.assertEqual(first, second, "same row re-armed, not a new job")
        row = self.session.execute(
            text("SELECT status, error, attempts FROM job WHERE job_id = :j"),
            {"j": first},
        ).mappings().first()
        self.assertEqual(row["status"], "queued")
        self.assertIsNone(row["error"])
        self.assertEqual(row["attempts"], 0)


if __name__ == "__main__":
    unittest.main()
