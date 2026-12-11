"""Two bugs found from a live report: get_latest_labs never surfaced the 9
PhenoAge biomarkers at all (saved correctly, but no read path back to the
chatbot), and the single-latest-row lookup could make a real, saved value
silently disappear the moment ANY later, unrelated report row existed
(e.g. one created by a casual chat mention of an allergy).
"""

import unittest

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from packages.storage.repositories.health import HealthRepository
from packages.tools.health_tools import HealthToolset

USER = "u1"

SCHEMA = (
    "CREATE TABLE medical_report (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, "
    "report_date DATE, bmi REAL, systolic INT, diastolic INT, hba1c REAL, "
    "albumin_g_per_l REAL, creatinine_umol_per_l REAL, glucose_mmol_per_l REAL, "
    "crp_mg_per_dl REAL, lymphocyte_percent REAL, mcv_fl REAL, rdw_percent REAL, "
    "alp_u_per_l REAL, wbc_k_per_ul REAL, "
    "lipids TEXT, labs TEXT, flags TEXT, conditions TEXT, allergies TEXT, medications TEXT)"
)


class LatestBiomarkersTests(unittest.TestCase):
    def setUp(self) -> None:
        engine = create_engine("sqlite:///:memory:")
        with engine.begin() as conn:
            conn.execute(text(SCHEMA))
        self.session = sessionmaker(bind=engine)()
        self.addCleanup(self.session.close)
        self.repo = HealthRepository(self.session, USER)

    def insert_report(self, report_date: str, **fields) -> None:
        columns = ["user_id", "report_date", *fields]
        marks = [":uid", ":d", *(f":{k}" for k in fields)]
        self.session.execute(
            text(f"INSERT INTO medical_report ({', '.join(columns)}) VALUES ({', '.join(marks)})"),
            {"uid": USER, "d": report_date, **fields},
        )

    def test_get_latest_labs_now_surfaces_the_9_biomarkers(self) -> None:
        # This is the exact bug from the live report: the value is in the
        # database, but the tool the chatbot calls never returned it.
        self.insert_report("2026-12-10", wbc_k_per_ul=6.8, albumin_g_per_l=43.0)
        toolset = HealthToolset(self.session, USER, "sess-a")
        result = toolset.execute("get_latest_labs", {})
        self.assertEqual(result["wbc_k_per_ul"], 6.8)
        self.assertEqual(result["albumin_g_per_l"], 43.0)

    def test_a_later_unrelated_report_does_not_hide_an_earlier_biomarker(self) -> None:
        # Day 1: biomarkers saved (e.g. via confirm_pending_write).
        self.insert_report("2026-12-10", wbc_k_per_ul=6.8)
        # Day 2: a later, unrelated report row — e.g. merge_medical() adding
        # an allergy mentioned in chat — that does NOT carry biomarkers
        # forward onto its own row.
        self.insert_report("2026-12-11", allergies='["chicken"]')

        biomarkers = self.repo.latest_biomarkers()
        self.assertEqual(biomarkers.get("wbc_k_per_ul"), 6.8)

        snapshot = self.repo.latest_medical()
        self.assertEqual(snapshot.wbc_k_per_ul, 6.8)
        self.assertEqual(snapshot.allergies, ["chicken"])  # the later row's own data still wins

    def test_each_biomarker_takes_its_own_latest_value_independently(self) -> None:
        self.insert_report("2026-12-08", wbc_k_per_ul=5.0)
        self.insert_report("2026-12-10", albumin_g_per_l=42.0)  # wbc not resent this time
        biomarkers = self.repo.latest_biomarkers()
        self.assertEqual(biomarkers.get("wbc_k_per_ul"), 5.0)
        self.assertEqual(biomarkers.get("albumin_g_per_l"), 42.0)

    def test_no_medical_report_at_all_is_empty_not_an_error(self) -> None:
        self.assertEqual(self.repo.latest_biomarkers(), {})
        snapshot = self.repo.latest_medical()
        self.assertIsNone(snapshot.report_date)
        self.assertIsNone(snapshot.wbc_k_per_ul)


if __name__ == "__main__":
    unittest.main()
