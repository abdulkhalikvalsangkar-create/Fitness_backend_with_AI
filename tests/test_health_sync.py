"""health.sync: raw readings stored, daily values derived, nothing doubled."""

import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from apps.api import health_actions
from apps.api.actions import action_names
from apps.api.main import PUBLIC_ACTIONS
from apps.api.security import Principal
from tests.test_sleep import sqlite_schema

DAY = date.today() - timedelta(days=1)
ME = Principal(user_id="u1")


def at(clock: str) -> str:
    return f"{DAY.isoformat()}T{clock}:00+05:30"


def sample(metric: str, clock: str, value: float, source: str = "watch") -> dict:
    return {"metric": metric, "start": at(clock), "value": value, "source": source}


class HealthSyncTests(unittest.TestCase):
    def setUp(self) -> None:
        engine = create_engine("sqlite:///:memory:")
        sql = Path("packages/storage/migrations/015_health_sample.sql").read_text(encoding="utf8")
        with engine.begin() as conn:
            for statement in sqlite_schema() + sqlite_schema(sql):
                conn.execute(text(statement))
            conn.execute(text(
                "CREATE TABLE activity_session (user_id TEXT, activity_type TEXT, started_at TEXT, "
                "duration_min INT, distance_m REAL, calories REAL, source TEXT)"
            ))
        self.session = sessionmaker(bind=engine)()
        self.addCleanup(self.session.close)
        self.health = mock.Mock()
        for patch in (
            mock.patch.object(health_actions, "UserRepository"),
            mock.patch.object(health_actions, "CacheService"),
            mock.patch.object(health_actions, "JobRepository"),
            mock.patch.object(health_actions, "HealthRepository", return_value=self.health),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def send(self, **body):
        return health_actions.handle_health_sync(body, ME, self.session)

    def count(self, table: str) -> int:
        return self.session.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar()

    def daily(self) -> dict:
        return {c.args[0]: c.args[1] for c in self.health.record_metric.call_args_list}

    def test_registered_and_authenticated(self) -> None:
        self.assertIn("health.sync", action_names())
        self.assertNotIn("health.sync", PUBLIC_ACTIONS)

    def test_daily_values_come_from_stored_samples(self) -> None:
        batch = [
            sample("steps", "09:00", 3000), sample("steps", "18:00", 2000),
            sample("steps", "09:00", 4000, "phone"),
            sample("hrv", "03:00", 50), sample("hrv", "04:00", 60),
            sample("resting_heart_rate", "05:00", 58), sample("heart_rate", "12:00", 90),
        ]
        self.send(samples=batch)
        self.send(samples=batch)
        self.assertEqual(self.count("health_sample"), 7)
        self.assertEqual(self.daily(), {"steps": 5000.0, "hrv": 55.0, "rhr": 58.0})

    def test_resent_workouts_are_not_doubled_and_evening_walk_is_detected(self) -> None:
        walk = {"activity_type": "walking", "start": at("18:00"), "end": at("18:30"), "calories": 120}
        self.send(workouts=[walk])
        self.send(workouts=[walk])
        self.assertEqual(self.count("activity_session"), 1)
        habit = self.session.execute(text("SELECT habit_key, source FROM habit_logs")).one()
        self.assertEqual(tuple(habit), ("evening_walk", "auto"))

    def test_a_morning_workout_is_not_an_evening_walk(self) -> None:
        self.send(workouts=[{"start": at("07:00"), "end": at("08:00")}])
        self.assertEqual(self.count("habit_logs"), 0)

    def test_bad_input_writes_nothing(self) -> None:
        good = sample("steps", "09:00", 10)
        for body in (
            {},
            {"samples": [good, sample("mood", "09:00", 1)]},
            {"samples": [good, sample("heart_rate", "09:00", 900)]},
            {"samples": [good, {**good, "start": "2026-01-01T09:00:00"}]},
            {"samples": [good], "workouts": [{"start": at("09:00"), "end": at("08:00")}]},
        ):
            with self.assertRaises(HTTPException):
                self.send(**body)
        self.assertEqual(self.count("health_sample"), 0)


if __name__ == "__main__":
    unittest.main()
