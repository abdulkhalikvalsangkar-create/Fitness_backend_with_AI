"""docs/chatbot_data_access.md Part 3/Part 4 (decided 2026-12-18): new
read-only tools for sleep, raw health samples, lifestyle factors and the
stored biological-age weekly inputs, and the removal of `save_lifestyle_factor`
plus the `health_metric`/`medical_report`/`pregnancy_status` auto-writes from
the background profile-capture job (the app's own `sync`/`lifestyle.sync`
actions already own that data — Part 4, items A-D).
"""

import json
import unittest
from datetime import date
from unittest import mock

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from packages.jobs.handlers import capture_profile
from packages.jobs.registry import JobContext
from packages.tools.health_tools import HealthToolset

USER = "u1"

SCHEMA = """
CREATE TABLE daily_sleep_summary (user_id TEXT, sleep_date DATE, time_asleep_mins INT,
  time_in_bed_mins INT, nap_mins INT, latency_mins INT, deep_mins INT, rem_mins INT,
  light_mins INT, awake_mins INT, bed_time TEXT, wake_time TEXT, synced_score REAL,
  sleep_score REAL, sleep_bank_mins INT, sleep_debt_mins INT, sleep_needed_mins INT,
  strain_score REAL, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE user_sleep_settings (user_id TEXT PRIMARY KEY, sleep_goal_mins INT DEFAULT 480,
  wake_alarm_time TEXT, avg_sleep_efficiency REAL DEFAULT 0.9,
  updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE health_sample (user_id TEXT, metric TEXT, start_time TEXT, source TEXT,
  end_time TEXT, sample_value REAL, sample_date DATE);
CREATE TABLE user_lifestyle_factor (user_id TEXT, factor TEXT, payload TEXT,
  source TEXT, confidence REAL, UNIQUE (user_id, factor));
CREATE TABLE bioage_weekly_input (user_id TEXT, week_start DATE, week_end DATE, days_in_window INT,
  age INT, gender TEXT, height_cm REAL, weight_kg REAL, hrv REAL, resting_heart_rate REAL,
  calories_burned REAL, activity_type TEXT, activity_type_raw TEXT, fitness_level TEXT,
  recovery_score REAL, day_strain REAL, sleep_hours REAL, calculated_bio_age REAL,
  days_with_data TEXT, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (user_id, week_start));
CREATE TABLE pending_write (token TEXT PRIMARY KEY, user_id TEXT, session_id TEXT,
  tool_name TEXT, payload TEXT, summary TEXT, created_at TIMESTAMP,
  expires_at TIMESTAMP, consumed INTEGER);
CREATE TABLE user_memory (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, kind TEXT,
  value TEXT, confidence REAL, source_turn_id TEXT, active INTEGER DEFAULT 1,
  created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE health_metric (user_id TEXT, metric TEXT, measured_on DATE, value REAL, unit TEXT,
  source TEXT, ingested_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE medical_report (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, report_date DATE,
  bmi REAL, systolic INT, diastolic INT, hba1c REAL,
  albumin_g_per_l REAL, creatinine_umol_per_l REAL, glucose_mmol_per_l REAL,
  crp_mg_per_dl REAL, lymphocyte_percent REAL, mcv_fl REAL, rdw_percent REAL,
  alp_u_per_l REAL, wbc_k_per_ul REAL,
  lipids TEXT, labs TEXT, flags TEXT, conditions TEXT, allergies TEXT, medications TEXT);
CREATE TABLE user_profile (user_id TEXT PRIMARY KEY, pregnancy_status TEXT);
"""


def new_session():
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as conn:
        for statement in filter(str.strip, SCHEMA.split(";")):
            conn.execute(text(statement))
    return sessionmaker(bind=engine)()


class NewReadToolsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.session = new_session()
        self.addCleanup(self.session.close)
        self.toolset = HealthToolset(self.session, USER, "sess-a")

    def test_get_sleep_data_reads_the_daily_row_and_settings(self) -> None:
        self.session.execute(
            text(
                "INSERT INTO daily_sleep_summary (user_id, sleep_date, time_asleep_mins, "
                "sleep_score, deep_mins) VALUES (:u, :d, 420, 82, 90)"
            ),
            {"u": USER, "d": "2026-12-10"},
        )
        self.session.execute(
            text("INSERT INTO user_sleep_settings (user_id, sleep_goal_mins) VALUES (:u, 450)"),
            {"u": USER},
        )
        result = self.toolset.execute("get_sleep_data", {"date": "2026-12-10"})
        self.assertEqual(result["time_asleep_mins"], 420)
        self.assertEqual(result["sleep_score"], 82.0)
        self.assertEqual(result["sleep_goal_mins"], 450)

    def test_get_sleep_data_with_no_row_still_returns_the_goal(self) -> None:
        result = self.toolset.execute("get_sleep_data", {"date": "2026-12-10"})
        self.assertIn("note", result)
        self.assertEqual(result["sleep_goal_mins"], 480)

    def test_get_health_samples_aggregates_per_metric(self) -> None:
        for value in (60, 62, 58):
            self.session.execute(
                text(
                    "INSERT INTO health_sample (user_id, metric, start_time, source, "
                    "sample_value, sample_date) VALUES (:u, 'hrv', :t, 'device', :v, :d)"
                ),
                {"u": USER, "t": f"2026-12-10T0{value}:00", "v": value, "d": "2026-12-10"},
            )
        result = self.toolset.execute("get_health_samples", {"date": "2026-12-10", "metric": "hrv"})
        sample = result["samples"][0]
        self.assertEqual(sample["metric"], "hrv")
        self.assertEqual(sample["sample_count"], 3)
        self.assertEqual(sample["min"], 58.0)
        self.assertEqual(sample["max"], 62.0)

    def test_get_health_samples_rejects_an_unknown_metric(self) -> None:
        result = self.toolset.execute("get_health_samples", {"date": "2026-12-10", "metric": "banana"})
        self.assertIn("error", result)

    def test_get_lifestyle_factors_reads_what_is_on_file(self) -> None:
        self.session.execute(
            text(
                "INSERT INTO user_lifestyle_factor (user_id, factor, payload, source, confidence) "
                "VALUES (:u, 'alcohol', :p, 'app', 1.0)"
            ),
            {"u": USER, "p": json.dumps({"avg_drinks_per_week": 3})},
        )
        result = self.toolset.execute("get_lifestyle_factors", {})
        self.assertEqual(result["factors"]["alcohol"], {"avg_drinks_per_week": 3})

    def test_get_lifestyle_factors_empty_is_not_an_error(self) -> None:
        result = self.toolset.execute("get_lifestyle_factors", {})
        self.assertEqual(result["factors"], {})
        self.assertIn("note", result)

    def test_get_biological_age_history_reads_the_full_stored_row(self) -> None:
        self.session.execute(
            text(
                "INSERT INTO bioage_weekly_input (user_id, week_start, week_end, days_in_window, "
                "age, gender, height_cm, weight_kg, hrv, resting_heart_rate, calories_burned, "
                "activity_type, activity_type_raw, fitness_level, recovery_score, day_strain, "
                "sleep_hours, calculated_bio_age, days_with_data) VALUES "
                "(:u, '2026-12-07', '2026-12-13', 7, 35, 'Male', 180, 80, 55.0, 60.0, 2200.0, "
                "'Running', 'morning run', 'Intermediate', 70.0, 12.0, 7.2, 33.4, '{}')"
            ),
            {"u": USER},
        )
        result = self.toolset.execute("get_biological_age_history", {})
        week = result["weeks"][0]
        self.assertEqual(week["calculated_bio_age"], 33.4)
        self.assertEqual(week["hrv"], 55.0)
        self.assertEqual(week["age"], 35)

    def test_get_biological_age_history_empty_is_not_an_error(self) -> None:
        result = self.toolset.execute("get_biological_age_history", {})
        self.assertEqual(result["weeks"], [])
        self.assertIn("note", result)

    def test_save_lifestyle_factor_no_longer_exists(self) -> None:
        result = self.toolset.execute(
            "save_lifestyle_factor", {"factor": "alcohol", "avg_drinks_per_week": 3}
        )
        self.assertIn("error", result)
        self.assertEqual(
            self.session.execute(text("SELECT COUNT(*) FROM user_lifestyle_factor")).scalar(), 0
        )


class ProfileCaptureNoLongerAutoWritesTests(unittest.TestCase):
    """Part 4 items B/C/D: health_metric, medical_report additive facts, and
    user_profile.pregnancy_status are no longer written from a chat mention
    — only captured.preferences (-> user_memory) still is."""

    def setUp(self) -> None:
        self.session = new_session()
        self.addCleanup(self.session.close)

    def _ctx(self, messages) -> JobContext:
        ctx = mock.Mock(spec=JobContext)
        ctx.session = self.session
        ctx.user_id = USER
        ctx.payload = {"user_id": USER, "messages": messages}
        return ctx

    def test_a_mentioned_weight_allergy_and_pregnancy_are_not_written(self) -> None:
        # Consent is read via UserRepository.get_consent; patch it directly so
        # this test is not coupled to that table's exact schema.
        from packages.domain.enums import ConsentScope

        fake_consent = mock.Mock(granted_scopes=[ConsentScope.PROFILE, ConsentScope.VITALS])
        captured = mock.Mock(
            metrics=[mock.Mock(metric="weight", value=78.0, unit="kg", confidence=0.9)],
            medical=mock.Mock(
                allergies=["peanuts"], conditions=[], medications=[], pregnancy_status="pregnant"
            ),
            preferences=[mock.Mock(kind="goal", value="run a 5k", confidence=0.9)],
        )
        with mock.patch(
            "packages.storage.repositories.users.UserRepository.get_consent", return_value=fake_consent
        ), mock.patch(
            "packages.chains.capture.HealthCaptureChain.capture", return_value=captured
        ), mock.patch(
            "packages.chains.providers.is_configured", return_value=True
        ), mock.patch(
            "packages.storage.repositories.cache.CacheRepository.invalidate_scope"
        ), mock.patch(
            "packages.storage.repositories.conversation.ConversationRepository.remember"
        ) as remember:
            result = capture_profile(self._ctx([{"role": "user", "content": "I'm 78kg, allergic to peanuts, and pregnant"}]))

        remember.assert_called_once_with(USER, "goal", "run a 5k", confidence=0.9, source_turn_id=None)
        self.assertEqual(self.session.execute(text("SELECT COUNT(*) FROM health_metric")).scalar(), 0)
        self.assertEqual(self.session.execute(text("SELECT COUNT(*) FROM medical_report")).scalar(), 0)
        self.assertIsNone(
            self.session.execute(
                text("SELECT pregnancy_status FROM user_profile WHERE user_id = :u"), {"u": USER}
            ).scalar()
        )
        self.assertEqual(result["preferences"], 1)
        self.assertNotIn("metrics", result)
        self.assertNotIn("medical_added", result)


if __name__ == "__main__":
    unittest.main()
