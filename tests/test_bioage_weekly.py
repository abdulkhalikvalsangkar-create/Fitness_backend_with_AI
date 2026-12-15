import sqlite3
import unittest
from datetime import date, timedelta
from unittest.mock import MagicMock, patch

from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from apps.api import actions
from packages.biological_age import weekly_inputs as w

MONDAY = date(2026, 12, 7)
SUNDAY = date(2026, 12, 13)
SCHEMA = """
CREATE TABLE health_metric (user_id TEXT, metric TEXT, measured_on DATE, value REAL, unit TEXT,
  source TEXT, ingested_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE activity_session (user_id TEXT, activity_type TEXT, started_at TIMESTAMP,
  duration_min REAL, distance_m REAL, calories REAL, load_score REAL, source TEXT);
CREATE TABLE user_profile (user_id TEXT, date_of_birth DATE, sex TEXT, height_cm REAL,
  weight_kg REAL, fitness_level TEXT);
CREATE TABLE bioage_weekly_input (user_id TEXT, week_start DATE, week_end DATE, days_in_window INT,
  age INT, gender TEXT, height_cm REAL, weight_kg REAL, hrv REAL, resting_heart_rate REAL,
  calories_burned REAL, activity_type TEXT, activity_type_raw TEXT, fitness_level TEXT,
  recovery_score REAL, day_strain REAL, sleep_hours REAL, calculated_bio_age REAL,
  days_with_data TEXT,
  updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY (user_id, week_start));
"""


def database():
    engine = create_engine("sqlite://", connect_args={"detect_types": sqlite3.PARSE_DECLTYPES})
    with engine.begin() as c:
        for statement in SCHEMA.split(";"):
            if statement.strip():
                c.execute(text(statement))
    return engine


def metric(c, name, day, value, source="health_connect"):
    c.execute(
        text("INSERT INTO health_metric (user_id, metric, measured_on, value, source) VALUES ('u1', :m, :d, :v, :s)"),
        {"m": name, "d": day, "v": value, "s": source},
    )


class MappingTests(unittest.TestCase):
    def test_model_categories(self):
        self.assertEqual(w.model_activity("Outdoor Running"), "Running")
        self.assertEqual(w.model_activity("strength_training"), "Weight Training")
        self.assertIsNone(w.model_activity("Basketball"))
        self.assertEqual(w.model_gender("male"), "Male")
        self.assertIsNone(w.model_gender("other"))
        self.assertEqual(w.model_fitness_level("advanced"), "Advanced")
        self.assertEqual(w.week_bounds(date(2026, 12, 10)), (MONDAY, SUNDAY))


class WeeklyRowTests(unittest.TestCase):
    def setUp(self):
        self.engine = database()
        with self.engine.begin() as c:
            c.execute(text("INSERT INTO user_profile VALUES ('u1', '1990-12-20', 'male', 180, 80, 'Intermediate')"))
            for i in range(7):
                day = MONDAY + timedelta(days=i)
                metric(c, "sleep_hours", day, 6 + i * 0.5)   # mean 7.5
                metric(c, "hrv", day, 40 + i * 2)            # mean 46
            metric(c, "rhr", MONDAY, 60)
            metric(c, "rhr", MONDAY + timedelta(days=2), 64)  # mean 62 over 2 days
            metric(c, "weight", MONDAY, 79)
            metric(c, "weight", SUNDAY, 78)
            c.execute(text("INSERT INTO activity_session VALUES ('u1','Running',:s,40,5000,300,NULL,'x')"), {"s": "2026-12-08 07:00:00"})
            c.execute(text("INSERT INTO activity_session VALUES ('u1','Walking',:s,20,1500,100,NULL,'x')"), {"s": "2026-12-09 07:00:00"})
            c.execute(text("INSERT INTO activity_session VALUES ('u1','Running',:s,20,2500,200,NULL,'x')"), {"s": "2026-12-09 18:00:00"})

    def test_every_parameter_is_a_per_day_average(self):
        with Session(self.engine) as s:
            values = w.compute_window(s, "u1", MONDAY, SUNDAY)
        v, n = values["values"], values["days_with_data"]
        self.assertEqual(v["sleep_hours"], 7.5)
        self.assertEqual(v["hrv"], 46.0)
        self.assertEqual(v["resting_heart_rate"], 62.0)
        self.assertEqual(n["resting_heart_rate"], 2)       # averaged over days that have a value
        self.assertEqual(v["calories_burned"], 300.0)       # (300 + 300) / 2 days with a workout
        self.assertEqual(v["activity_type"], "Running")     # most minutes in the week
        self.assertEqual(v["weight_kg"], 78.0)              # latest on or before the week's end
        self.assertEqual((v["gender"], v["fitness_level"], v["height_cm"]), ("Male", "Intermediate", 180.0))
        self.assertEqual(v["age"], 35)                      # birthday on Dec 20 not yet reached
        self.assertIsNotNone(v["recovery_score"])
        self.assertIsNotNone(v["day_strain"])

    def test_refresh_updates_in_place_and_loads_back(self):
        with Session(self.engine) as s:
            w.refresh_week(s, "u1", MONDAY, today=SUNDAY)
            s.execute(text("UPDATE health_metric SET value = 8 WHERE metric = 'sleep_hours'"))
            w.refresh_week(s, "u1", MONDAY, today=SUNDAY)
            self.assertEqual(s.execute(text("SELECT COUNT(*) FROM bioage_weekly_input")).scalar(), 1)
            rows = w.load_weeks(s, "u1", 4)
        self.assertEqual(rows[0]["sleep_hours"], 8.0)
        self.assertEqual(rows[0]["week_start"], "2026-12-07")
        self.assertEqual(rows[0]["days_with_data"]["sleep_hours"], 7)


class InputsActionTests(unittest.TestCase):
    def test_weeks_is_validated(self):
        with self.assertRaises(HTTPException):
            actions.handle_biological_age_inputs({"weeks": 0}, MagicMock(user_id="u1"), MagicMock())

    def test_returns_stored_weeks(self):
        with patch("packages.biological_age.weekly_inputs.refresh_recent_weeks") as refresh, patch(
            "packages.biological_age.weekly_inputs.load_weeks", return_value=[{"week_start": "2026-12-07"}]
        ):
            out = actions.handle_biological_age_inputs({}, MagicMock(user_id="u1"), MagicMock())
        refresh.assert_called_once()
        self.assertEqual(out["weeks"][0]["week_start"], "2026-12-07")


class FitnessLevelTests(unittest.TestCase):
    def test_validation(self):
        from packages.health.limits import profile_problem

        self.assertIsNone(profile_problem({"fitness_level": "advanced"}))
        self.assertIsNone(profile_problem({"fitness_level": None}))
        self.assertIn("fitness_level", profile_problem({"fitness_level": "pro"}))


if __name__ == "__main__":
    unittest.main()


class RetentionTests(unittest.TestCase):
    def test_old_weeks_are_deleted_and_empty_weeks_not_stored(self):
        engine = database()
        today = SUNDAY
        with engine.begin() as c:
            for weeks_ago in range(8):
                start = MONDAY - timedelta(weeks=weeks_ago)
                c.execute(
                    text("INSERT INTO bioage_weekly_input (user_id, week_start, week_end, days_in_window) VALUES ('u1', :s, :e, 7)"),
                    {"s": start, "e": start + timedelta(days=6)},
                )
        with Session(engine) as s:
            self.assertEqual(w.prune(s, "u1", today), 4)
            kept = [r[0] for r in s.execute(text("SELECT week_start FROM bioage_weekly_input ORDER BY week_start")).all()]
            self.assertEqual(len(kept), 4)
            self.assertEqual(str(kept[0]), "2026-11-16")
            # a user with no measurements gets no row for the running week
            w.refresh_week(s, "u2", MONDAY, today=today)
            self.assertEqual(s.execute(text("SELECT COUNT(*) FROM bioage_weekly_input WHERE user_id = 'u2'")).scalar(), 0)

    def test_refresh_recent_weeks_prunes(self):
        engine = database()
        with engine.begin() as c:
            c.execute(text("INSERT INTO bioage_weekly_input (user_id, week_start, week_end, days_in_window) VALUES ('u1', '2026-09-07', '2026-09-13', 7)"))
            metric(c, "sleep_hours", MONDAY, 7)
        with Session(engine) as s:
            w.refresh_recent_weeks(s, "u1", today=SUNDAY)
            weeks = [str(r[0]) for r in s.execute(text("SELECT week_start FROM bioage_weekly_input")).all()]
        self.assertEqual(weeks, ["2026-12-07"])
