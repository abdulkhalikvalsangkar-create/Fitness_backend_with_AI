"""Stress-testing the lifestyle layer the way the biomarker layer was
stress-tested after its own bug: extreme/adversarial combinations across
smoking, alcohol, and nutrition. Found: the per-category +-5 cap genuinely
holds for every extreme numeric input (no stacking/unbounded-swing bug like
the biomarker one). The chat tool once writing this data (save_lifestyle_
factor) had NO validation at all — that gap is moot now since the tool was
removed entirely (docs/chatbot_data_access.md Part 4, item A; the chatbot
only reads this data today, via get_lifestyle_factors) — but a negative
years_active, a non-numeric string, or an absurd nutrition score could
still reach validate_factor_payload from the app's own lifestyle.sync
action, and would otherwise either compute a logically backwards
contribution or crash compute_lifestyle_delta for ALL THREE factors at
once (an uncaught ValueError, silently swallowed by the bio-age action's
own try/except, zeroing out even the valid factors). Fixed by
FACTOR_FIELDS validation on that write path, and by isolating each
factor's computation in compute_lifestyle_delta so one bad value can
never take down the other two.
"""

import unittest

from packages.biological_age.lifestyle_calculator import (
    CATEGORY_CAP_YEARS,
    compute_lifestyle_delta,
)
from packages.storage.repositories.lifestyle import validate_factor_payload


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


if __name__ == "__main__":
    unittest.main()
