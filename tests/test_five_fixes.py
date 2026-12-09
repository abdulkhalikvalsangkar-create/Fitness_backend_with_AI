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
