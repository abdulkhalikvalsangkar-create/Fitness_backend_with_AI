"""End-to-end: biological_age_calculator now sources all 12 model inputs
from bioage_weekly_input by default -- the app no longer needs to send
`features` or `chronological_age` at all. Covers the three behaviours added
on top of the plan already in place:

1. REQUIRED_FEATURES (age, gender, height_cm, weight_kg, recovery_score,
   day_strain) must all be present or the calculator refuses outright with
   a message naming exactly what's missing, instead of predicting from a
   sparser set.
2. The successful result is written back onto that week's own row
   (`calculated_bio_age`, migration 019).
3. The biomarkers layer reports which biomarkers (and values) it used when
   >= 5 of 9 are available, and a plain caption with no values at all when
   fewer than 5 are available.
"""

import os
import sqlite3
import unittest
from datetime import date, timedelta

os.environ.setdefault("APP_ENV", "development")
os.environ.setdefault("JWT_SECRET", "test-secret-for-auth-tests-32-bytes-minimum")
os.environ.setdefault("JWT_AUDIENCE", "fitness-api")
os.environ.setdefault("JWT_ISSUER", "movenetics-api")

from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from apps.api.actions import handle_biological_age_calculator
from apps.api.security import Principal

PRINCIPAL = Principal(user_id="u1")

SCHEMA = """
CREATE TABLE user_profile (user_id TEXT, display_name TEXT, date_of_birth DATE, sex TEXT,
  height_cm REAL, weight_kg REAL, fitness_level TEXT, pregnancy_status TEXT);
CREATE TABLE health_metric (user_id TEXT, metric TEXT, measured_on DATE, value REAL, unit TEXT,
  source TEXT, ingested_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE activity_session (user_id TEXT, activity_type TEXT, started_at TIMESTAMP,
  duration_min REAL, distance_m REAL, calories REAL, load_score REAL, source TEXT);
CREATE TABLE bioage_weekly_input (user_id TEXT, week_start DATE, week_end DATE, days_in_window INT,
  age INT, gender TEXT, height_cm REAL, weight_kg REAL, hrv REAL, resting_heart_rate REAL,
  calories_burned REAL, activity_type TEXT, activity_type_raw TEXT, fitness_level TEXT,
  recovery_score REAL, day_strain REAL, sleep_hours REAL, calculated_bio_age REAL,
  days_with_data TEXT, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (user_id, week_start));
CREATE TABLE medical_report (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, report_date DATE,
  bmi REAL, systolic INT, diastolic INT, hba1c REAL, lipids TEXT, labs TEXT, flags TEXT,
  conditions TEXT, allergies TEXT, medications TEXT, source_blob_id TEXT, extracted_info TEXT,
  albumin_g_per_l REAL, creatinine_umol_per_l REAL, glucose_mmol_per_l REAL, crp_mg_per_dl REAL,
  lymphocyte_percent REAL, mcv_fl REAL, rdw_percent REAL, alp_u_per_l REAL, wbc_k_per_ul REAL,
  created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
"""


def database():
    # PARSE_DECLTYPES: health/scores.py's score matching compares
    # measured_on by date-object equality -- without this, SQLite hands
    # dates back as plain strings and every "same day" match silently fails.
    engine = create_engine("sqlite:///:memory:", connect_args={"detect_types": sqlite3.PARSE_DECLTYPES})
    with engine.begin() as conn:
        for statement in SCHEMA.split(";"):
            if statement.strip():
                conn.execute(text(statement))
    return sessionmaker(bind=engine)()


def week_bounds(today: date) -> tuple[date, date]:
    monday = today - timedelta(days=today.weekday())
    return monday, today


class DbSourcedCalculatorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.session = database()
        self.addCleanup(self.session.close)
        self.today = date.today()
        self.monday, _ = week_bounds(self.today)

    def seed_profile(self, *, dob="1994-01-01", sex="male", height_cm=178.0, weight_kg=75.0) -> None:
        self.session.execute(
            text(
                "INSERT INTO user_profile (user_id, date_of_birth, sex, height_cm, weight_kg) "
                "VALUES ('u1', :dob, :sex, :h, :w)"
            ),
            {"dob": dob, "sex": sex, "h": height_cm, "w": weight_kg},
        )

    def seed_recovery_and_strain(self, days: int = 3) -> None:
        for i in range(days):
            day = self.today - timedelta(days=i)
            self.session.execute(
                text(
                    "INSERT INTO health_metric (user_id, metric, measured_on, value, source) "
                    "VALUES ('u1', 'recovery', :d, 70, 'whoop'), ('u1', 'strain', :d, 8, 'whoop')"
                ),
                {"d": day},
            )

    def test_full_profile_and_recovery_data_predicts_and_stores_result(self) -> None:
        self.seed_profile()
        self.seed_recovery_and_strain()
        result = handle_biological_age_calculator({}, PRINCIPAL, self.session)
        self.assertTrue(result["can_predict"])
        self.assertIsInstance(result["predicted_biological_age"], float)
        self.assertEqual(result["parameters_source"], "database")

        stored = self.session.execute(
            text("SELECT calculated_bio_age FROM bioage_weekly_input WHERE user_id = 'u1' AND week_start = :ws"),
            {"ws": self.monday},
        ).scalar()
        self.assertAlmostEqual(float(stored), result["predicted_biological_age"], places=1)

    def test_missing_height_and_weight_refuses_with_a_named_message(self) -> None:
        # Profile with no height/weight/sex at all, but with a date of
        # birth and recovery/strain data -- age, recovery_score, day_strain
        # are available; gender, height_cm, weight_kg are not.
        self.session.execute(
            text("INSERT INTO user_profile (user_id, date_of_birth) VALUES ('u1', '1994-01-01')")
        )
        self.seed_recovery_and_strain()
        with self.assertRaises(HTTPException) as ctx:
            handle_biological_age_calculator({}, PRINCIPAL, self.session)
        self.assertEqual(ctx.exception.status_code, 422)
        detail = ctx.exception.detail
        self.assertIn("gender", detail)
        self.assertIn("height_cm", detail)
        self.assertIn("weight_kg", detail)

    def test_no_data_at_all_for_a_brand_new_user_is_422(self) -> None:
        with self.assertRaises(HTTPException) as ctx:
            handle_biological_age_calculator({}, PRINCIPAL, self.session)
        self.assertEqual(ctx.exception.status_code, 422)

    def test_explicit_override_fills_a_gap_the_database_does_not_have(self) -> None:
        # No sex on file at all; the app supplies gender explicitly as an
        # override, same as before.
        self.session.execute(
            text(
                "INSERT INTO user_profile (user_id, date_of_birth, height_cm, weight_kg) "
                "VALUES ('u1', '1994-01-01', 178.0, 75.0)"
            )
        )
        self.seed_recovery_and_strain()
        result = handle_biological_age_calculator({"gender": "Male"}, PRINCIPAL, self.session)
        self.assertTrue(result["can_predict"])
        self.assertEqual(result["gender"], "Male")

    def _seed_biomarkers(self, count: int) -> None:
        fields = [
            ("albumin_g_per_l", 45.0), ("creatinine_umol_per_l", 80.0), ("glucose_mmol_per_l", 5.0),
            ("crp_mg_per_dl", 0.1), ("lymphocyte_percent", 30.0), ("mcv_fl", 90.0),
            ("rdw_percent", 13.0), ("alp_u_per_l", 70.0), ("wbc_k_per_ul", 6.0),
        ][:count]
        columns = ", ".join(name for name, _ in fields)
        placeholders = ", ".join(f":{name}" for name, _ in fields)
        params = {name: value for name, value in fields}
        params["report_date"] = self.today.isoformat()
        self.session.execute(
            text(f"INSERT INTO medical_report (user_id, report_date, {columns}) VALUES ('u1', :report_date, {placeholders})"),
            params,
        )

    def test_five_or_more_biomarkers_reports_which_ones_and_their_values(self) -> None:
        self.seed_profile()
        self.seed_recovery_and_strain()
        self._seed_biomarkers(6)
        result = handle_biological_age_calculator({}, PRINCIPAL, self.session)
        status = result["biomarkers_status"]
        self.assertTrue(status["sufficient"])
        self.assertEqual(status["available_count"], 6)
        self.assertEqual(len(status["used"]), 6)
        self.assertIn("albumin_g_per_l", status["used"])

    def test_fewer_than_five_biomarkers_is_a_caption_with_no_values(self) -> None:
        self.seed_profile()
        self.seed_recovery_and_strain()
        self._seed_biomarkers(3)
        result = handle_biological_age_calculator({}, PRINCIPAL, self.session)
        status = result["biomarkers_status"]
        self.assertFalse(status["sufficient"])
        self.assertEqual(status["available_count"], 3)
        self.assertNotIn("used", status)
        self.assertIn("message", status)
        self.assertNotIn("layer", str(result.get("adjustments", [])))  # no biomarkers adjustment entry


if __name__ == "__main__":
    unittest.main()
