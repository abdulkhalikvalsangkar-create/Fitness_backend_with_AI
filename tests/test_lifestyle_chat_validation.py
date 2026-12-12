"""Stress-testing the lifestyle layer the way the biomarker layer was
stress-tested after its own bug: extreme/adversarial combinations across
smoking, alcohol, and nutrition. Found: the per-category +-5 cap genuinely
holds for every extreme numeric input (no stacking/unbounded-swing bug like
the biomarker one), but the chat tool (save_lifestyle_factor) had NO
validation at all, unlike save_lab_biomarkers/save_vitals and unlike the
app's own lifestyle.sync action — so a negative years_active, a
non-numeric string, or an absurd nutrition score would either compute a
logically backwards contribution or crash compute_lifestyle_delta for ALL
THREE factors at once (an uncaught ValueError, silently swallowed by the
bio-age action's own try/except, zeroing out even the valid factors).
Fixed by sharing one FACTOR_FIELDS validator between both write paths, and
by isolating each factor's computation in compute_lifestyle_delta so one
bad value can never take down the other two.
"""

import unittest

from packages.biological_age.lifestyle_calculator import (
    CATEGORY_CAP_YEARS,
    compute_lifestyle_delta,
)
from packages.storage.repositories.lifestyle import validate_factor_payload
from packages.tools.health_tools import HealthToolset


class LifestyleCalculatorExtremeInputsTests(unittest.TestCase):
    """Confirms the +-5/category cap genuinely bounds every extreme input —
    this is the "no new unbounded-swing bug" half of the investigation."""

    def test_maxed_out_smoking_still_caps_at_the_category_limit(self) -> None:
        result = compute_lifestyle_delta({"smoking": {"years_active": 100, "intensity_per_day": 200}})
        self.assertEqual(result["by_factor"]["smoking"], CATEGORY_CAP_YEARS)

    def test_maxed_out_alcohol_still_caps_at_the_category_limit(self) -> None:
        result = compute_lifestyle_delta({"alcohol": {"avg_drinks_per_week": 200}}, sex="male")
        self.assertEqual(result["by_factor"]["alcohol"], CATEGORY_CAP_YEARS)

    def test_all_three_maxed_at_once_caps_at_three_times_the_category_limit(self) -> None:
        # nutrition's valid 0-100 range can only ever reach +-1.5 years at
        # the slope used (score=0 or 100, 50 points from the midpoint at
        # 0.03/point) — it never approaches its own +-5 cap through a
        # validated input. This test targets compute_lifestyle_delta's own
        # capping directly, with an out-of-validated-range nutrition score,
        # not the validated chat/app paths (covered separately below).
        result = compute_lifestyle_delta(
            {
                "smoking": {"years_active": 100, "intensity_per_day": 200},
                "alcohol": {"avg_drinks_per_week": 200},
                "nutrition": {"score": -1000},
            },
            sex="male",
        )
        self.assertEqual(result["total_years"], 3 * CATEGORY_CAP_YEARS)


class LifestyleCalculatorIsolationTests(unittest.TestCase):
    """Defence in depth: a malformed stored value (legacy data, or any
    future bug) must zero out only its own factor, not the whole turn."""

    def test_a_non_numeric_smoking_value_does_not_raise(self) -> None:
        result = compute_lifestyle_delta({"smoking": {"years_active": "ten", "intensity_per_day": 10}})
        self.assertEqual(result["by_factor"]["smoking"], 0.0)

    def test_a_bad_smoking_value_does_not_zero_out_alcohol_or_nutrition(self) -> None:
        result = compute_lifestyle_delta(
            {
                "smoking": {"years_active": "ten", "intensity_per_day": 10},
                "alcohol": {"avg_drinks_per_week": 10},
                "nutrition": {"score": 20},
            },
            sex="male",
        )
        self.assertEqual(result["by_factor"]["smoking"], 0.0)
        self.assertGreater(result["by_factor"]["alcohol"], 0.0)
        self.assertGreater(result["by_factor"]["nutrition"], 0.0)


class SharedValidatorTests(unittest.TestCase):
    """validate_factor_payload is now the one place both write paths
    (apps/api/lifestyle_actions.py and the chat tool) check against."""

    def test_negative_years_active_is_rejected(self) -> None:
        cleaned, error = validate_factor_payload("smoking", {"years_active": -10})
        self.assertIsNotNone(error)
        self.assertIsNone(cleaned)

    def test_non_numeric_value_is_rejected(self) -> None:
        cleaned, error = validate_factor_payload("nutrition", {"score": "great"})
        self.assertIsNotNone(error)

    def test_absurd_nutrition_score_is_rejected_not_silently_clamped(self) -> None:
        cleaned, error = validate_factor_payload("nutrition", {"score": 1_000_000})
        self.assertIsNotNone(error)

    def test_a_valid_value_passes_through_unchanged(self) -> None:
        cleaned, error = validate_factor_payload("alcohol", {"avg_drinks_per_week": 3})
        self.assertIsNone(error)
        self.assertEqual(cleaned, {"avg_drinks_per_week": 3.0})


class ChatToolValidationTests(unittest.TestCase):
    """save_lifestyle_factor (the chat tool) previously had none of this —
    only the app's lifestyle.sync action did."""

    def setUp(self) -> None:
        import sqlalchemy

        engine = sqlalchemy.create_engine("sqlite:///:memory:")
        with engine.begin() as conn:
            conn.execute(sqlalchemy.text(
                "CREATE TABLE user_lifestyle_factor (user_id TEXT, factor TEXT, payload TEXT, "
                "source TEXT, confidence REAL, UNIQUE (user_id, factor))"
            ))
            conn.execute(sqlalchemy.text(
                "CREATE TABLE pending_write (token TEXT PRIMARY KEY, user_id TEXT, session_id TEXT, "
                "tool_name TEXT, payload TEXT, summary TEXT, created_at TIMESTAMP, "
                "expires_at TIMESTAMP, consumed INTEGER)"
            ))
        self.session = sqlalchemy.orm.sessionmaker(bind=engine)()
        self.addCleanup(self.session.close)
        self.toolset = HealthToolset(self.session, "u1", "sess-a")

    def test_negative_years_active_is_rejected_not_staged(self) -> None:
        result = self.toolset.execute(
            "save_lifestyle_factor", {"factor": "smoking", "years_active": -10}
        )
        self.assertIn("error", result)
        self.assertNotIn("staged", result)

    def test_non_numeric_value_is_rejected_not_staged(self) -> None:
        result = self.toolset.execute(
            "save_lifestyle_factor", {"factor": "nutrition", "score": "great"}
        )
        self.assertIn("error", result)

    def test_a_valid_value_still_stages_normally(self) -> None:
        result = self.toolset.execute(
            "save_lifestyle_factor", {"factor": "alcohol", "avg_drinks_per_week": 3}
        )
        self.assertTrue(result["staged"])
        self.assertEqual(result["preview"], {"avg_drinks_per_week": 3.0})

    def test_a_field_irrelevant_to_the_given_factor_sent_as_none_is_ignored(self) -> None:
        # Guards against a model that declares every optional tool
        # parameter and sends the unused ones as null rather than omitting
        # them outright.
        result = self.toolset.execute(
            "save_lifestyle_factor",
            {"factor": "nutrition", "score": 70, "years_active": None},
        )
        self.assertTrue(result["staged"])


if __name__ == "__main__":
    unittest.main()
