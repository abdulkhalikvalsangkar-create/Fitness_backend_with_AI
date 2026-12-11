"""save_vitals: BMI, blood pressure, HbA1c, lipids, and other named labs —
staged and confirmed the same way as save_lab_biomarkers/save_lifestyle_factor,
but deliberately a separate tool writing separate columns, since none of
this feeds the biological-age calculation (packages/biological_age/
phenoage_calculator.py only ever reads the 9 PHENOAGE_BIOMARKER_FIELDS).
"""

import json
import unittest

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from packages.tools.health_tools import HealthToolset

USER = "u1"
SESSION = "sess-a"

SCHEMA = (
    "CREATE TABLE medical_report (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, "
    "report_date DATE, bmi REAL, systolic INT, diastolic INT, hba1c REAL, "
    "albumin_g_per_l REAL, creatinine_umol_per_l REAL, glucose_mmol_per_l REAL, "
    "crp_mg_per_dl REAL, lymphocyte_percent REAL, mcv_fl REAL, rdw_percent REAL, "
    "alp_u_per_l REAL, wbc_k_per_ul REAL, "
    "lipids TEXT, labs TEXT, flags TEXT, conditions TEXT, allergies TEXT, medications TEXT)"
)

PENDING_SCHEMA = (
    "CREATE TABLE pending_write (token TEXT PRIMARY KEY, user_id TEXT, session_id TEXT, "
    "tool_name TEXT, payload TEXT, summary TEXT, created_at TIMESTAMP, "
    "expires_at TIMESTAMP, consumed INTEGER)"
)


class SaveVitalsTests(unittest.TestCase):
    def setUp(self) -> None:
        engine = create_engine("sqlite:///:memory:")
        with engine.begin() as conn:
            conn.execute(text(SCHEMA))
            conn.execute(text(PENDING_SCHEMA))
        self.session = sessionmaker(bind=engine)()
        self.addCleanup(self.session.close)
        self.toolset = HealthToolset(self.session, USER, SESSION)

    def medical_rows(self):
        return self.session.execute(text("SELECT * FROM medical_report")).mappings().all()

    def test_staging_bmi_and_bp_does_not_write_it(self) -> None:
        result = self.toolset.execute("save_vitals", {"bmi": 22.5, "systolic": 118, "diastolic": 76})
        self.assertTrue(result["staged"])
        self.assertIn("pending_token", result)
        self.assertEqual(self.medical_rows(), [])

    def test_confirming_writes_bmi_and_bp(self) -> None:
        staged = self.toolset.execute("save_vitals", {"bmi": 22.5, "systolic": 118, "diastolic": 76})
        confirmed = self.toolset.execute("confirm_pending_write", {"pending_token": staged["pending_token"]})
        self.assertTrue(confirmed["confirmed"])
        rows = self.medical_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["bmi"], 22.5)
        self.assertEqual(rows[0]["systolic"], 118)
        self.assertEqual(rows[0]["diastolic"], 76)

    def test_lipids_dict_is_stored_as_json(self) -> None:
        staged = self.toolset.execute(
            "save_vitals", {"lipids": {"ldl": 100, "hdl": 50, "triglycerides": 120}}
        )
        self.toolset.execute("confirm_pending_write", {"pending_token": staged["pending_token"]})
        rows = self.medical_rows()
        self.assertEqual(
            json.loads(rows[0]["lipids"]), {"ldl": 100.0, "hdl": 50.0, "triglycerides": 120.0}
        )

    def test_labs_accepts_any_named_value(self) -> None:
        staged = self.toolset.execute("save_vitals", {"labs": {"vitamin_d": 32.5, "ferritin": 60}})
        self.toolset.execute("confirm_pending_write", {"pending_token": staged["pending_token"]})
        rows = self.medical_rows()
        self.assertEqual(json.loads(rows[0]["labs"]), {"vitamin_d": 32.5, "ferritin": 60.0})

    def test_out_of_range_bmi_is_rejected_not_staged(self) -> None:
        result = self.toolset.execute("save_vitals", {"bmi": 500})
        self.assertNotIn("staged", result)
        self.assertIn("bmi", result["rejected"])
        self.assertEqual(self.medical_rows(), [])

    def test_non_numeric_lipid_entry_is_rejected_but_valid_entries_still_stage(self) -> None:
        result = self.toolset.execute("save_vitals", {"lipids": {"ldl": 100, "hdl": "high"}})
        self.assertTrue(result["staged"])
        self.assertIn("lipids", result["rejected"])
        self.assertEqual(result["preview"]["lipids"], {"ldl": 100.0})

    def test_no_values_supplied_is_an_error(self) -> None:
        result = self.toolset.execute("save_vitals", {})
        self.assertIn("error", result)

    def test_partial_vitals_one_field_is_enough(self) -> None:
        # Mirrors the user's own report: just BMI mentioned casually.
        result = self.toolset.execute("save_vitals", {"bmi": 20.0})
        self.assertTrue(result["staged"])
        self.assertEqual(result["preview"], {"bmi": 20.0})

    def test_vitals_and_biomarkers_use_the_same_confirm_tool_but_are_independent(self) -> None:
        bio_staged = self.toolset.execute(
            "save_lab_biomarkers", {"wbc_value": 6.8, "wbc_unit": "10^9/L"}
        )
        vitals_staged = self.toolset.execute("save_vitals", {"bmi": 22.0})
        self.toolset.execute("confirm_pending_write", {"pending_token": bio_staged["pending_token"]})
        self.toolset.execute("confirm_pending_write", {"pending_token": vitals_staged["pending_token"]})
        rows = self.medical_rows()
        self.assertEqual(len(rows), 1)  # same day -> same row, per HealthRepository.save_medical
        self.assertEqual(rows[0]["wbc_k_per_ul"], 6.8)
        self.assertEqual(rows[0]["bmi"], 22.0)


if __name__ == "__main__":
    unittest.main()
