"""PhenoAge formula tests — every constant here is verified against
docs/aging-10-101414-s001.pdf (Levine et al. 2018's own Supplementary
Methods and Table S1), not a secondary source. See
packages/biological_age/phenoage_calculator.py's docstring.
"""

from __future__ import annotations

import unittest

from packages.biological_age.phenoage_calculator import (
    BIOMARKER_DELTA_CAP_YEARS,
    COEFFICIENTS,
    MIN_MARKERS_REQUIRED,
    compute_biomarker_delta,
    compute_phenoage,
)

FULL_MARKERS = {
    "albumin_g_per_l": 42.0,
    "creatinine_umol_per_l": 80.0,
    "glucose_mmol_per_l": 5.0,
    "crp_mg_per_dl": 0.1,
    "lymphocyte_percent": 30.0,
    "mcv_fl": 90.0,
    "rdw_percent": 13.0,
    "alp_u_per_l": 70.0,
    "wbc_k_per_ul": 6.0,
}


class PhenoAgeCalculatorTests(unittest.TestCase):
    def test_full_markers_returns_a_plausible_age(self) -> None:
        result = compute_phenoage(FULL_MARKERS, chronological_age=40)
        self.assertIsNotNone(result)
        # A healthy-ish profile at chronological age 40 should land in a
        # broadly plausible range, not blow up to the clamp extremes.
        self.assertGreater(result, 1.0)
        self.assertLess(result, 120.0)

    def test_fewer_than_minimum_markers_returns_none(self) -> None:
        sparse = dict(list(FULL_MARKERS.items())[: MIN_MARKERS_REQUIRED - 1])
        self.assertIsNone(compute_phenoage(sparse, chronological_age=40))

    def test_exactly_minimum_markers_computes(self) -> None:
        sparse = dict(list(FULL_MARKERS.items())[:MIN_MARKERS_REQUIRED])
        result = compute_phenoage(sparse, chronological_age=40)
        self.assertIsNotNone(result)

    def test_all_nine_present_uses_every_coefficient(self) -> None:
        # Sanity check against this module's own stated coefficient table —
        # catches a future accidental edit dropping a marker from COEFFICIENTS
        # without anyone noticing, since FULL_MARKERS above would then stop
        # covering all 9.
        self.assertEqual(set(FULL_MARKERS), set(COEFFICIENTS))

    def test_worse_biomarkers_predict_an_older_phenoage(self) -> None:
        worse = dict(FULL_MARKERS)
        worse["crp_mg_per_dl"] = 2.0  # elevated inflammation
        worse["rdw_percent"] = 16.0   # elevated RDW
        worse["glucose_mmol_per_l"] = 9.0  # elevated glucose
        better_result = compute_phenoage(FULL_MARKERS, chronological_age=40)
        worse_result = compute_phenoage(worse, chronological_age=40)
        self.assertGreater(worse_result, better_result)

    def test_higher_chronological_age_predicts_an_older_phenoage_all_else_equal(self) -> None:
        younger = compute_phenoage(FULL_MARKERS, chronological_age=30)
        older = compute_phenoage(FULL_MARKERS, chronological_age=60)
        self.assertGreater(older, younger)

    def test_zero_or_negative_crp_does_not_crash(self) -> None:
        # ln(CRP) is undefined for <= 0; the function must degrade, not raise.
        markers = dict(FULL_MARKERS)
        markers["crp_mg_per_dl"] = 0.0
        result = compute_phenoage(markers, chronological_age=40)
        self.assertIsNotNone(result)

    def test_extreme_inputs_stay_within_the_clamp(self) -> None:
        extreme = {
            "albumin_g_per_l": 70.0,
            "creatinine_umol_per_l": 1500.0,
            "glucose_mmol_per_l": 40.0,
            "crp_mg_per_dl": 50.0,
            "lymphocyte_percent": 0.0,
            "mcv_fl": 150.0,
            "rdw_percent": 30.0,
            "alp_u_per_l": 1000.0,
            "wbc_k_per_ul": 100.0,
        }
        result = compute_phenoage(extreme, chronological_age=120)
        self.assertIsNotNone(result)
        self.assertGreaterEqual(result, 1.0)
        self.assertLessEqual(result, 120.0)

    def test_empty_markers_returns_none(self) -> None:
        self.assertIsNone(compute_phenoage({}, chronological_age=40))


class BiomarkerDeltaCapTests(unittest.TestCase):
    """Regression for a live incident: a 40-year-old's set of individually
    unremarkable biomarkers (low CRP especially — CRP is log-transformed
    with a positive coefficient, so a very low reading pushes the formula
    hard) produced a raw PhenoAge of -11.8, clamped to the floor of 1.0.
    Subtracting chronological age from that CLAMPED value gave a -39-year
    delta, which drove a correctly-computed physiological age of ~39 down
    to the absolute floor of 1 year old. compute_biomarker_delta must cap
    the delta itself, not just rely on compute_phenoage's own [1, 120]
    clamp on the standalone number.
    """

    EXTREME_BUT_UNREMARKABLE_MARKERS = {
        "albumin_g_per_l": 45,
        "creatinine_umol_per_l": 90,
        "glucose_mmol_per_l": 5,
        "crp_mg_per_dl": 0.130,
        "lymphocyte_percent": 35,
        "mcv_fl": 90,
        "wbc_k_per_ul": 12,
    }

    def test_the_exact_reported_case_no_longer_produces_a_39_year_swing(self) -> None:
        phenoage = compute_phenoage(self.EXTREME_BUT_UNREMARKABLE_MARKERS, chronological_age=40)
        self.assertEqual(phenoage, 1.0)  # confirms the clamp still catches the raw -11.8

        delta = compute_biomarker_delta(self.EXTREME_BUT_UNREMARKABLE_MARKERS, chronological_age=40)
        self.assertIsNotNone(delta)
        self.assertGreaterEqual(delta, -BIOMARKER_DELTA_CAP_YEARS)
        self.assertLessEqual(delta, BIOMARKER_DELTA_CAP_YEARS)
        self.assertEqual(delta, -BIOMARKER_DELTA_CAP_YEARS)  # this case saturates the cap exactly

    def test_a_normal_biomarker_set_is_not_affected_by_the_cap(self) -> None:
        normal = {
            "albumin_g_per_l": 42.0,
            "creatinine_umol_per_l": 80.0,
            "glucose_mmol_per_l": 5.0,
            "crp_mg_per_dl": 0.3,
            "lymphocyte_percent": 30.0,
            "mcv_fl": 90.0,
            "rdw_percent": 13.0,
            "alp_u_per_l": 70.0,
            "wbc_k_per_ul": 6.0,
        }
        phenoage = compute_phenoage(normal, chronological_age=40)
        delta = compute_biomarker_delta(normal, chronological_age=40)
        self.assertAlmostEqual(delta, round(phenoage - 40, 2))
        self.assertLess(abs(delta), BIOMARKER_DELTA_CAP_YEARS)

    def test_returns_none_below_the_minimum_marker_count_same_as_compute_phenoage(self) -> None:
        sparse = dict(list(self.EXTREME_BUT_UNREMARKABLE_MARKERS.items())[:2])
        self.assertIsNone(compute_biomarker_delta(sparse, chronological_age=40))


if __name__ == "__main__":
    unittest.main()
