"""Sleep Intelligence: the formulas from the research document, and the actions."""

import re
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from apps.api import sleep_actions
from apps.api.actions import action_names
from apps.api.main import PUBLIC_ACTIONS
from apps.api.security import Principal
from packages.health import sleep as maths

TODAY = date.today()
ME = Principal(user_id="u1")


def ago(days: int) -> date:
    return TODAY - timedelta(days=days)


class FormulaTests(unittest.TestCase):
    def test_the_document_sample_adds_up(self) -> None:
        self.assertEqual(maths.sleep_debt(-189), 47)
        self.assertEqual(maths.sleep_needed(480, 47, 15, 20), 522)

    def test_bank_weights_recent_nights_more(self) -> None:
        nights = {ago(0): {"time_asleep_mins": 420}, ago(6): {"time_asleep_mins": 420}}
        bank, breakdown = maths.sleep_bank(nights, TODAY, 480)
        self.assertEqual(bank, round(-60 * 1.00 - 60 * 0.15))
        self.assertEqual(len(breakdown), 7)
        self.assertIsNone(breakdown[1]["diff_mins"])  # missing night, no penalty

    def test_bank_is_capped_both_ways(self) -> None:
        good = {ago(i): {"time_asleep_mins": 700} for i in range(7)}
        bad = {ago(i): {"time_asleep_mins": 60} for i in range(7)}
        self.assertEqual(maths.sleep_bank(good, TODAY, 480)[0], 120)
        self.assertEqual(maths.sleep_bank(bad, TODAY, 480)[0], -600)
        self.assertEqual(maths.sleep_debt(120), 0)

    def test_naps_count_with_the_following_night_not_twice(self) -> None:
        nights = {ago(1): {"nap_mins": 30}, ago(0): {"time_asleep_mins": 450, "nap_mins": 25}}
        bank, breakdown = maths.sleep_bank(nights, TODAY, 480)
        self.assertEqual(breakdown[0]["diff_mins"], 0)  # 450 + yesterday's 30

    def test_strain_bonus_bands(self) -> None:
        for strain, bonus in ((None, 0), (9.9, 0), (10, 15), (13.9, 15), (14, 30), (17.9, 30), (18, 45), (21, 60)):
            self.assertEqual(maths.strain_bonus(strain), bonus, strain)

    def test_bedtime_and_wind_down_cross_midnight(self) -> None:
        plan = maths.schedule("06:30", 486, 0.90)  # 540 minutes in bed
        self.assertEqual((plan["time_in_bed_needed_mins"], plan["target_bedtime"], plan["wind_down_time"]),
                         (540, "21:30", "20:45"))
        self.assertIsNone(maths.schedule(None, 480, 0.9)["target_bedtime"])
        self.assertEqual(maths.schedule("12:00", 648, 0.9)["target_bedtime"], "00:00")

    def test_efficiency_needs_three_nights(self) -> None:
        two = {ago(i): {"time_asleep_mins": 400, "time_in_bed_mins": 500} for i in range(2)}
        three = {ago(i): {"time_asleep_mins": 400, "time_in_bed_mins": 500} for i in range(3)}
        self.assertEqual(maths.efficiency(two, TODAY, 0.9), 0.9)
        self.assertEqual(maths.efficiency(three, TODAY, 0.9), 0.8)

    def impact(self, yes: int, no: int):
        logs, scores = [], {}
        for i in range(yes + no):
            day = ago(i + 2)
            logs.append({"habit_key": "late_dinner", "log_date": day, "habit_value": i < yes})
            scores[day + timedelta(days=1)] = 60 if i < yes else 71  # the following night
        return maths.habit_impacts(logs, scores, TODAY)[0]

    def test_impact_stays_locked_until_five_of_each(self) -> None:
        item = self.impact(5, 2)
        self.assertEqual((item["status"], item["impact_percent"], item["days_remaining"]), ("locked", None, 3))

    def test_impact_is_yes_minus_no(self) -> None:
        item = self.impact(6, 5)
        self.assertEqual((item["status"], item["impact_percent"], item["significant"]), ("unlocked", -11, True))
        self.assertEqual((item["yes_count"], item["no_count"]), (6, 5))


def sqlite_schema(sql: str = "") -> list[str]:
    """The real migration's tables, reduced to what SQLite accepts."""
    sql = sql or "".join(
        Path(f"packages/storage/migrations/{name}.sql").read_text(encoding="utf8")
        for name in ("013_sleep", "014_sleep_session")
    )
    sql = re.sub(r"--[^\n]*", "", sql)
    statements = []
    for statement in filter(str.strip, sql.split(";")):
        statement = re.sub(r",\s*CONSTRAINT[^\n]*", "", statement)
        statement = re.sub(r",\s*KEY [^\n]*\)", "", statement)
        statement = re.sub(r"\)\s*ENGINE=.*$", ")", statement.strip(), flags=re.S)
        statements.append(statement.replace("CURRENT_TIMESTAMP(3)", "CURRENT_TIMESTAMP"))
    return statements


class SleepActionTests(unittest.TestCase):
    def setUp(self) -> None:
        engine = create_engine("sqlite:///:memory:")
        with engine.begin() as conn:
            for statement in sqlite_schema():
                conn.execute(text(statement))
        self.session = sessionmaker(bind=engine)()
        self.addCleanup(self.session.close)
        self.health = mock.Mock()
        self.strain = None
        for patch in (
            mock.patch.object(sleep_actions, "UserRepository"),
            mock.patch.object(sleep_actions, "HealthRepository", return_value=self.health),
            mock.patch.object(sleep_actions, "_strain", lambda health, on: self.strain),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def call(self, handler, principal=ME, **body):
        return handler(body, principal, self.session)

    def sync(self, *days):
        return self.call(sleep_actions.handle_sleep_sync, days=list(days))

    def summary(self, **body):
        return self.call(sleep_actions.handle_sleep_summary, **body)

    def night(self, days_ago: int, **fields) -> dict:
        return {"date": ago(days_ago).isoformat(), "time_asleep_mins": 420, "time_in_bed_mins": 460, **fields}

    def assert_400(self, handler, **body) -> None:
        with self.assertRaises(HTTPException) as ctx:
            self.call(handler, **body)
        self.assertEqual(ctx.exception.status_code, 400)

    def test_actions_are_registered_and_authenticated(self) -> None:
        for name in ("sleep.settings", "sleep.sync", "sleep.habits", "sleep.summary"):
            self.assertIn(name, action_names())
            self.assertNotIn(name, PUBLIC_ACTIONS)

    def test_settings_default_and_update(self) -> None:
        self.assertEqual(self.call(sleep_actions.handle_sleep_settings)["sleep_goal_mins"], 480)
        self.call(sleep_actions.handle_sleep_settings, sleep_goal_mins=450, wake_alarm_time="07:00")
        saved = self.call(sleep_actions.handle_sleep_settings, sleep_goal_mins=465)
        self.assertEqual((saved["sleep_goal_mins"], saved["wake_alarm_time"]), (465, "07:00"))
        self.assert_400(sleep_actions.handle_sleep_settings, sleep_goal_mins=100)
        self.assert_400(sleep_actions.handle_sleep_settings, wake_alarm_time="7am")

    def test_sync_then_summary(self) -> None:
        self.strain = 12.0
        self.sync(self.night(0, nap_mins=20, latency_mins=7,
                             stages={"deep_mins": 105, "rem_mins": 105, "light_mins": 210, "awake_mins": 0}))
        result = self.summary()
        self.assertTrue(result["has_data"])
        self.assertEqual((result["time_asleep_mins"], result["latency_mins"]), (420, 7))
        self.assertEqual((result["sleep_bank_mins"], result["tonight_sleep_debt_mins"]), (-60, 15))
        self.assertEqual((result["strain_bonus_mins"], result["sleep_needed_mins"]), (15, 480 + 15 + 15 - 20))
        self.assertEqual(result["stages"]["deep"], {"mins": 105, "percent": 25})
        self.assertEqual(result["sleep_score"], 100)
        self.health.record_metric.assert_called_with(
            "sleep_hours", 7.0, "h", measured_on=TODAY, source="health_connect"
        )
        row = self.session.execute(text("SELECT sleep_bank_mins, sleep_needed_mins FROM daily_sleep_summary")).one()
        self.assertEqual(tuple(row), (-60, 490))

    def test_zero_or_missing_latency_is_null(self) -> None:
        self.sync(self.night(0, latency_mins=0))
        self.assertIsNone(self.summary()["latency_mins"])

    def test_a_partial_resync_keeps_the_other_fields(self) -> None:
        self.sync(self.night(0, latency_mins=9))
        self.sync({"date": TODAY.isoformat(), "nap_mins": 25})
        result = self.summary()
        self.assertEqual((result["time_asleep_mins"], result["latency_mins"], result["today_nap_mins"]), (420, 9, 25))

    def test_an_empty_day_has_no_invented_values(self) -> None:
        result = self.summary()
        self.assertFalse(result["has_data"])
        for key in ("sleep_score", "latency_mins", "stages", "target_bedtime", "sleep_efficiency"):
            self.assertIsNone(result[key], key)
        self.assertEqual((result["sleep_bank_mins"], result["sleep_needed_mins"]), (0, 480))

    def test_manual_answer_outranks_auto_detection(self) -> None:
        day = ago(1)
        self.call(sleep_actions.handle_sleep_habits, date=day.isoformat(), habits={"evening_walk": False})
        self.sync(self.night(1, habits={"evening_walk": True}))
        self.assertEqual(self.summary(date=day.isoformat())["habits_today"], {"evening_walk": False})
        self.call(sleep_actions.handle_sleep_habits, date=day.isoformat(), habits={"evening_walk": None})
        self.assertEqual(self.summary(date=day.isoformat())["habits_today"], {})

    def test_invalid_input_writes_nothing(self) -> None:
        self.assert_400(sleep_actions.handle_sleep_sync, days=[self.night(0), self.night(1, nap_mins=-5)])
        self.assert_400(sleep_actions.handle_sleep_sync, days=[self.night(0, time_in_bed_mins=100)])
        self.assert_400(sleep_actions.handle_sleep_sync, days=[self.night(0, habits={"late_dinner": True})])
        self.assert_400(sleep_actions.handle_sleep_sync, days=[])
        self.assert_400(sleep_actions.handle_sleep_habits, date=TODAY.isoformat(), habits={"nope": True})
        self.assert_400(sleep_actions.handle_sleep_summary, date="2999-01-01")
        self.assertEqual(self.session.execute(text("SELECT COUNT(*) FROM daily_sleep_summary")).scalar(), 0)

    def record(self, start: str, end: str, *stages) -> dict:
        def at(value: str) -> str:
            days_ago, clock = value.split(" ")
            return f"{ago(int(days_ago)).isoformat()}T{clock}:00+05:30"

        return {"start": at(start), "end": at(end),
                "stages": [{"stage": n, "start": at(s), "end": at(e)} for n, s, e in stages]}

    def send(self, *sessions):
        return self.call(sleep_actions.handle_sleep_sync, sessions=list(sessions))

    def test_backend_calculates_from_raw_sessions(self) -> None:
        night = self.record(
            "2 23:00", "1 06:00",
            ("awake_in_bed", "2 23:00", "2 23:10"), ("light", "2 23:10", "1 03:00"),
            ("deep", "1 03:00", "1 04:00"), ("rem", "1 04:00", "1 05:30"), ("awake", "1 05:30", "1 06:00"),
        )
        nap = self.record("1 14:00", "1 14:30")
        self.send(night, nap)
        self.send(night, nap)  # resending must not double anything
        result = self.summary(date=ago(1).isoformat())
        self.assertEqual((result["time_asleep_mins"], result["time_in_bed_mins"]), (380, 420))
        self.assertEqual((result["latency_mins"], result["today_nap_mins"]), (10, 30))
        self.assertEqual(result["stages"]["deep"]["mins"], 60)
        self.assertEqual(result["habits_today"], {"afternoon_nap": True})
        self.assertEqual(self.session.execute(text("SELECT COUNT(*) FROM sleep_session")).scalar(), 2)

    def test_two_devices_recording_one_night_count_once(self) -> None:
        watch = self.record("1 23:00", "0 06:00", ("light", "1 23:00", "0 06:00"))
        phone = self.record("1 22:50", "0 06:10")
        self.send(watch, phone)
        result = self.summary()
        self.assertEqual(result["time_asleep_mins"], 420)
        self.assertIsNone(result["latency_mins"])  # nothing marked in-bed

    def test_bad_sessions_are_rejected(self) -> None:
        good = self.record("1 23:00", "0 06:00")
        for bad in (
            {**good, "start": "2026-01-01T23:00:00"},
            {**good, "end": good["start"]},
            {**good, "stages": [{**good, "stage": "dreaming"}]},
        ):
            self.assert_400(sleep_actions.handle_sleep_sync, sessions=[good, bad])
        self.assertEqual(self.session.execute(text("SELECT COUNT(*) FROM sleep_session")).scalar(), 0)

    def test_users_only_see_their_own_sleep(self) -> None:
        self.sync(self.night(0))
        other = self.call(sleep_actions.handle_sleep_summary, principal=Principal(user_id="u2"))
        self.assertFalse(other["has_data"])


if __name__ == "__main__":
    unittest.main()


class DashboardDateTests(unittest.TestCase):
    """At 00:04 in India the app is a day ahead of a UTC server."""

    def call(self, on):
        from apps.api.actions import handle_dashboard

        health = mock.Mock()
        health.dashboard_metric_points.return_value = []
        health.dashboard_activity_days.return_value = {}
        with mock.patch("apps.api.actions.HealthRepository", return_value=health):
            return handle_dashboard({"date": on.isoformat()}, ME, None)

    def test_tomorrow_is_accepted_and_later_is_not(self) -> None:
        self.assertEqual(self.call(TODAY + timedelta(days=1))["date"], (TODAY + timedelta(days=1)).isoformat())
        with self.assertRaises(HTTPException):
            self.call(TODAY + timedelta(days=2))
