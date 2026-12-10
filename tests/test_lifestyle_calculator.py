"""Lifestyle layer tests — threshold + scale + decay, matching Bevel's own
published mechanics (see packages/biological_age/lifestyle_calculator.py's
docstring for the quoted source).
"""

from __future__ import annotations

import unittest

from packages.biological_age.lifestyle_calculator import compute_lifestyle_delta


class LifestyleCalculatorTests(unittest.TestCase):
    def test_no_factors_reported_is_zero(self) -> None:
        result = compute_lifestyle_delta({})
        self.assertEqual(result["total_years"], 0.0)

    def test_nutrition_is_skippable_without_penalty(self) -> None:
        # The user's own requirement: someone who doesn't know their
        # nutrition score must not be forced into any default effect.
        result = compute_lifestyle_delta({"nutrition": None})
        self.assertEqual(result["by_factor"]["nutrition"], 0.0)
        result = compute_lifestyle_delta({"nutrition": {"score": None}})
        self.assertEqual(result["by_factor"]["nutrition"], 0.0)

    def test_nutrition_above_midpoint_subtracts_years(self) -> None:
        result = compute_lifestyle_delta({"nutrition": {"score": 80}})
        self.assertLess(result["by_factor"]["nutrition"], 0.0)

    def test_nutrition_below_midpoint_adds_years(self) -> None:
        result = compute_lifestyle_delta({"nutrition": {"score": 20}})
        self.assertGreater(result["by_factor"]["nutrition"], 0.0)

    def test_never_smoked_explicit_zero_contributes_nothing(self) -> None:
        # The app's own form already has a "never smoked" option (years_active=0),
        # distinct from simply not answering — both must resolve to 0.
        explicit_zero = compute_lifestyle_delta({"smoking": {"years_active": 0}})
        not_reported = compute_lifestyle_delta({"smoking": None})
        self.assertEqual(explicit_zero["by_factor"]["smoking"], 0.0)
        self.assertEqual(not_reported["by_factor"]["smoking"], 0.0)

    def test_currently_smoking_adds_years(self) -> None:
        result = compute_lifestyle_delta(
            {"smoking": {"years_active": 10, "intensity_per_day": 20}}
        )
        self.assertGreater(result["by_factor"]["smoking"], 0.0)

    def test_quitting_decays_the_added_years_over_time(self) -> None:
        active = compute_lifestyle_delta(
            {"smoking": {"years_active": 10, "intensity_per_day": 20, "years_since_quit": 0}}
        )
        quit_5y = compute_lifestyle_delta(
            {"smoking": {"years_active": 10, "intensity_per_day": 20, "years_since_quit": 5}}
        )
        quit_20y = compute_lifestyle_delta(
            {"smoking": {"years_active": 10, "intensity_per_day": 20, "years_since_quit": 20}}
        )
        self.assertGreater(active["by_factor"]["smoking"], quit_5y["by_factor"]["smoking"])
        self.assertGreater(quit_5y["by_factor"]["smoking"], quit_20y["by_factor"]["smoking"])
        self.assertEqual(quit_20y["by_factor"]["smoking"], 0.0)  # fully decayed past SMOKING_DECAY_YEARS

    def test_never_drinks_explicit_zero_contributes_nothing(self) -> None:
        explicit_zero = compute_lifestyle_delta({"alcohol": {"avg_drinks_per_week": 0}})
        not_reported = compute_lifestyle_delta({"alcohol": None})
        self.assertEqual(explicit_zero["by_factor"]["alcohol"], 0.0)
        self.assertEqual(not_reported["by_factor"]["alcohol"], 0.0)

    def test_alcohol_at_or_under_threshold_is_zero(self) -> None:
        under_male = compute_lifestyle_delta({"alcohol": {"avg_drinks_per_week": 4}}, sex="male")
        under_female = compute_lifestyle_delta({"alcohol": {"avg_drinks_per_week": 2}}, sex="female")
        self.assertEqual(under_male["by_factor"]["alcohol"], 0.0)
        self.assertEqual(under_female["by_factor"]["alcohol"], 0.0)

    def test_alcohol_over_threshold_adds_years_and_respects_sex_specific_threshold(self) -> None:
        over_female = compute_lifestyle_delta({"alcohol": {"avg_drinks_per_week": 6}}, sex="female")
        over_male = compute_lifestyle_delta({"alcohol": {"avg_drinks_per_week": 6}}, sex="male")
        self.assertGreater(over_female["by_factor"]["alcohol"], 0.0)
        # Same raw drinks/week, but a woman's threshold (2) is lower than a
        # man's (4) -> more excess -> a larger effect for the same input.
        self.assertGreater(over_female["by_factor"]["alcohol"], over_male["by_factor"]["alcohol"])

    def test_total_is_the_sum_of_all_three_factors(self) -> None:
        result = compute_lifestyle_delta(
            {
                "smoking": {"years_active": 5, "intensity_per_day": 10},
                "alcohol": {"avg_drinks_per_week": 10},
                "nutrition": {"score": 30},
            },
            sex="male",
        )
        expected = round(sum(result["by_factor"].values()), 2)
        self.assertEqual(result["total_years"], expected)

    def test_single_category_cannot_exceed_its_own_cap(self) -> None:
        extreme = compute_lifestyle_delta(
            {"smoking": {"years_active": 80, "intensity_per_day": 100}}
        )
        self.assertLessEqual(abs(extreme["by_factor"]["smoking"]), 5.0)


if __name__ == "__main__":
    unittest.main()
