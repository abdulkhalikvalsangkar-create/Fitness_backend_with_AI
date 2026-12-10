"""save_lab_biomarkers / save_lifestyle_factor stage a write and return a
token; nothing is written to medical_report or user_lifestyle_factor until
confirm_pending_write is called with that exact token — and a token can't
be replayed, reused from a different session, or used past its TTL.
"""

import json
import unittest
from datetime import datetime, timedelta

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from packages.tools.health_tools import HealthToolset

USER = "u1"
SESSION_A = "session-a"
SESSION_B = "session-b"


class PendingWriteTests(unittest.TestCase):
    def setUp(self) -> None:
        engine = create_engine("sqlite:///:memory:")
        with engine.begin() as conn:
            conn.execute(text(
                "CREATE TABLE medical_report (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, "
                "report_date DATE, bmi REAL, systolic INT, diastolic INT, hba1c REAL, "
                "albumin_g_per_l REAL, creatinine_umol_per_l REAL, glucose_mmol_per_l REAL, "
                "crp_mg_per_dl REAL, lymphocyte_percent REAL, mcv_fl REAL, rdw_percent REAL, "
                "alp_u_per_l REAL, wbc_k_per_ul REAL, "
                "lipids TEXT, labs TEXT, flags TEXT, conditions TEXT, allergies TEXT, medications TEXT)"
            ))
            conn.execute(text(
                "CREATE TABLE user_lifestyle_factor (user_id TEXT, factor TEXT, payload TEXT, "
                "source TEXT, confidence REAL, UNIQUE (user_id, factor))"
            ))
            conn.execute(text(
                "CREATE TABLE pending_write (token TEXT PRIMARY KEY, user_id TEXT, session_id TEXT, "
                "tool_name TEXT, payload TEXT, summary TEXT, created_at TIMESTAMP, "
                "expires_at TIMESTAMP, consumed INTEGER)"
            ))
        self.session = sessionmaker(bind=engine)()
        self.addCleanup(self.session.close)

    def toolset(self, session_id: str = SESSION_A) -> HealthToolset:
        return HealthToolset(self.session, USER, session_id)

    def medical_rows(self):
        return self.session.execute(text("SELECT * FROM medical_report")).mappings().all()

    def lifestyle_rows(self):
        return self.session.execute(text("SELECT * FROM user_lifestyle_factor")).mappings().all()

    def test_staging_a_biomarker_does_not_write_it(self) -> None:
        result = self.toolset().execute(
            "save_lab_biomarkers", {"albumin_value": 4.3, "albumin_unit": "g/dL"}
        )
        self.assertTrue(result["staged"])
        self.assertIn("pending_token", result)
        self.assertEqual(self.medical_rows(), [])

    def test_confirming_the_token_writes_the_staged_biomarker(self) -> None:
        ts = self.toolset()
        staged = ts.execute("save_lab_biomarkers", {"albumin_value": 4.3, "albumin_unit": "g/dL"})
        confirmed = ts.execute(
            "confirm_pending_write", {"pending_token": staged["pending_token"]}
        )
        self.assertTrue(confirmed["confirmed"])
        rows = self.medical_rows()
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0]["albumin_g_per_l"], 43.0, places=1)  # 4.3 g/dL -> 43.0 g/L

    def test_staging_a_lifestyle_factor_does_not_write_it(self) -> None:
        result = self.toolset().execute(
            "save_lifestyle_factor", {"factor": "alcohol", "avg_drinks_per_week": 3}
        )
        self.assertTrue(result["staged"])
        self.assertEqual(self.lifestyle_rows(), [])

    def test_confirming_the_token_writes_the_staged_lifestyle_factor(self) -> None:
        ts = self.toolset()
        staged = ts.execute(
            "save_lifestyle_factor", {"factor": "alcohol", "avg_drinks_per_week": 3}
        )
        ts.execute("confirm_pending_write", {"pending_token": staged["pending_token"]})
        rows = self.lifestyle_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(json.loads(rows[0]["payload"]), {"avg_drinks_per_week": 3})

    def test_a_token_cannot_be_replayed(self) -> None:
        ts = self.toolset()
        staged = ts.execute("save_lifestyle_factor", {"factor": "nutrition", "score": 70})
        first = ts.execute("confirm_pending_write", {"pending_token": staged["pending_token"]})
        second = ts.execute("confirm_pending_write", {"pending_token": staged["pending_token"]})
        self.assertTrue(first["confirmed"])
        self.assertIn("error", second)
        self.assertEqual(len(self.lifestyle_rows()), 1)  # only the first confirm wrote anything

    def test_an_unknown_token_is_an_error_not_a_crash(self) -> None:
        result = self.toolset().execute("confirm_pending_write", {"pending_token": "does-not-exist"})
        self.assertIn("error", result)

    def test_a_token_cannot_be_confirmed_from_a_different_session(self) -> None:
        staged = self.toolset(SESSION_A).execute(
            "save_lifestyle_factor", {"factor": "nutrition", "score": 70}
        )
        result = self.toolset(SESSION_B).execute(
            "confirm_pending_write", {"pending_token": staged["pending_token"]}
        )
        self.assertIn("error", result)
        self.assertEqual(self.lifestyle_rows(), [])

    def test_an_expired_token_cannot_be_confirmed(self) -> None:
        ts = self.toolset()
        staged = ts.execute("save_lifestyle_factor", {"factor": "nutrition", "score": 70})
        self.session.execute(
            text("UPDATE pending_write SET expires_at = :past WHERE token = :token"),
            {"past": datetime.utcnow() - timedelta(minutes=1), "token": staged["pending_token"]},
        )
        result = ts.execute("confirm_pending_write", {"pending_token": staged["pending_token"]})
        self.assertIn("error", result)
        self.assertEqual(self.lifestyle_rows(), [])

    def test_an_invalid_biomarker_is_rejected_at_staging_not_written(self) -> None:
        result = self.toolset().execute(
            "save_lab_biomarkers", {"albumin_value": 4.3, "albumin_unit": "banana/L"}
        )
        self.assertFalse(result["staged"])
        self.assertIn("albumin_g_per_l", result["rejected"])
        self.assertEqual(self.medical_rows(), [])

    def test_a_fresh_stage_can_be_confirmed_immediately(self) -> None:
        # Regression guard: created_at and expires_at must come from the
        # same clock. A real deploy once had expires_at computed from
        # Python's utcnow() while created_at used the DB's own
        # CURRENT_TIMESTAMP(3) default — the two servers' clocks disagreed
        # by about an hour, so expires_at ended up BEFORE created_at and
        # every row looked already-expired the instant it was staged.
        ts = self.toolset()
        staged = ts.execute("save_lifestyle_factor", {"factor": "nutrition", "score": 70})
        row = self.session.execute(
            text("SELECT created_at, expires_at FROM pending_write WHERE token = :t"),
            {"t": staged["pending_token"]},
        ).mappings().first()
        created = datetime.fromisoformat(row["created_at"]) if isinstance(row["created_at"], str) else row["created_at"]
        expires = datetime.fromisoformat(row["expires_at"]) if isinstance(row["expires_at"], str) else row["expires_at"]
        self.assertGreater(expires, created)

        confirmed = ts.execute("confirm_pending_write", {"pending_token": staged["pending_token"]})
        self.assertTrue(confirmed["confirmed"])


if __name__ == "__main__":
    unittest.main()
