import unittest
from datetime import date, timedelta
from unittest.mock import MagicMock, patch

from fastapi import HTTPException

from apps.api import actions
from packages.health import build_dashboard, build_history
from packages.health.limits import metric_problem, profile_problem

TODAY = date(2026, 12, 9)


class LimitsTests(unittest.TestCase):
    def test_profile_ranges(self):
        self.assertIsNone(profile_problem({"weight_kg": 70, "height_cm": 175}))
        self.assertIn("weight_kg", profile_problem({"weight_kg": 20.2}))
        self.assertIn("height_cm", profile_problem({"height_cm": 20}))
        self.assertIsNone(profile_problem({"weight_kg": None}))

    def test_metric_ranges(self):
        self.assertIn("body_fat", metric_problem("body_fat", 1.3, "%", "metrics[0]"))
        self.assertIsNone(metric_problem("body_fat", 18, "%", "metrics[0]"))
        self.assertIsNone(metric_problem("weight", 154, "lb", "metrics[0]"))
        self.assertIsNone(metric_problem("weight", None, "kg", "metrics[0]"))


class SyncValidationTests(unittest.TestCase):
    def test_bad_weight_is_400(self):
        principal = MagicMock(user_id="u1")
        with self.assertRaises(HTTPException) as ctx:
            actions.handle_sync({"profile": {"weight_kg": 20.2}}, principal, MagicMock())
        self.assertEqual(ctx.exception.status_code, 400)

    def test_bad_metric_is_400(self):
        principal = MagicMock(user_id="u1")
        body = {"metrics": [{"metric": "body_fat", "value": 1.3, "unit": "%"}]}
        with self.assertRaises(HTTPException) as ctx:
            actions.handle_sync(body, principal, MagicMock())
        self.assertEqual(ctx.exception.status_code, 400)


class HistoryTests(unittest.TestCase):
    def points(self):
        return [
            {"metric": "sleep_hours", "value": 7.5, "measured_on": TODAY - timedelta(days=i), "source": "health_connect"}
            for i in range(31)
        ]

    def test_history_has_one_entry_per_day(self):
        history = build_history(on=TODAY, days=30, metric_points=self.points(), activity_days={})
        self.assertEqual(len(history), 30)
        self.assertEqual(history[-1]["date"], TODAY.isoformat())
        self.assertEqual(history[0]["date"], (TODAY - timedelta(days=29)).isoformat())
        self.assertEqual(set(history[0]), {"date", "recovery", "strain", "sleep"})

    def test_history_matches_dashboard_week(self):
        points = self.points()
        dash = build_dashboard(on=TODAY, metric_points=points, activity_days={})
        history = build_history(on=TODAY, days=7, metric_points=points, activity_days={})
        self.assertEqual([h["recovery"]["value"] for h in history], [h["score"] for h in dash["recovery_history"]])

    def test_action_rejects_bad_days(self):
        with self.assertRaises(HTTPException):
            actions.handle_dashboard_history({"days": 500}, MagicMock(user_id="u1"), MagicMock())

    def test_action_returns_history(self):
        with patch.object(actions, "HealthRepository") as repo:
            repo.return_value.dashboard_metric_points.return_value = []
            repo.return_value.dashboard_activity_days.return_value = {}
            out = actions.handle_dashboard_history({"days": 5}, MagicMock(user_id="u1"), MagicMock())
        self.assertEqual(len(out["history"]), 5)
        self.assertEqual(out["action"], "dashboard.history")


if __name__ == "__main__":
    unittest.main()


class ChatbotDerivedMetricTests(unittest.TestCase):
    def toolset(self):
        from packages.tools.health_tools import HealthToolset

        with patch("packages.tools.health_tools.HealthRepository") as repo, patch(
            "packages.tools.health_tools.ConversationRepository"
        ):
            ts = HealthToolset(MagicMock(), "u1")
        today = date.today()
        ts.repo.dashboard_metric_points.return_value = [
            {"metric": "sleep_hours", "value": 7.5, "measured_on": today - timedelta(days=i), "source": "health_connect"}
            for i in range(40)
        ]
        ts.repo.dashboard_activity_days.return_value = {}
        ts.repo.metrics_for_date.return_value = []
        return ts

    def test_chatbot_can_read_recovery(self):
        ts = self.toolset()
        out = ts.execute("get_trend", {"metric": "recovery", "days": 5})
        self.assertEqual(len(out["series"]), 5)
        self.assertIsNotNone(ts.execute("summarise_metric", {"metric": "recovery"})["mean"])
        self.assertIn("direction", ts.execute("compare_periods", {"metric": "recovery"}))

    def test_date_lookup_includes_recovery(self):
        names = [m["metric"] for m in self.toolset().execute("get_metrics_for_date", {"date": date.today().isoformat()})["metrics"]]
        self.assertIn("recovery", names)


class WeightAndNutritionTests(unittest.TestCase):
    def test_nutrition_over_limit_is_400(self):
        body = {"nutrition": [{"consumed_on": "2026-12-09", "calories": 11176, "protein_g": 1160}]}
        with self.assertRaises(HTTPException) as ctx:
            actions.handle_sync(body, MagicMock(user_id="u1"), MagicMock())
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn("calories", ctx.exception.detail)

    def test_profile_weight_replaces_stale_weight_metric(self):
        from sqlalchemy import create_engine, text
        from sqlalchemy.orm import Session
        from packages.storage.repositories.health import HealthRepository

        engine = create_engine("sqlite://")
        with engine.begin() as c:
            c.execute(text("CREATE TABLE health_metric (user_id TEXT, metric TEXT, measured_on DATE, value REAL, unit TEXT, source TEXT)"))
            c.execute(text("INSERT INTO health_metric VALUES ('u1','weight',:d,20.2,'kg','chat')"), {"d": TODAY})
        with Session(engine) as s:
            repo = HealthRepository(s, "u1")
            repo.set_current_weight(71.3, TODAY)
            self.assertEqual(s.execute(text("SELECT value FROM health_metric")).scalar(), 71.3)
            repo.set_current_weight(72.0, TODAY + timedelta(days=1))
            self.assertEqual(s.execute(text("SELECT COUNT(*) FROM health_metric")).scalar(), 2)


class StaleSyncedStrainTests(unittest.TestCase):
    def strain(self, synced):
        points = [{"metric": "strain", "value": synced, "measured_on": TODAY, "source": "health_connect"}]
        activity = {TODAY: {"active_minutes": 30.0, "calories": 200.0}}
        return build_dashboard(on=TODAY, metric_points=points, activity_days=activity)["strain"]

    def test_new_workout_moves_a_stale_synced_strain(self):
        result = self.strain(0.1)
        self.assertEqual((result["value"], result["source"]), (3.3, "derived"))

    def test_higher_synced_strain_is_kept(self):
        result = self.strain(12.0)
        self.assertEqual((result["value"], result["source"]), (12.0, "synced"))
