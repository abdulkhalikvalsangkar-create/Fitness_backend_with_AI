"""Unit conversion + plausibility validation for the 9 PhenoAge biomarkers."""

from __future__ import annotations

import unittest

from packages.biological_age.biomarker_validator import (
    CANONICAL_RANGES,
    convert_and_validate,
    convert_and_validate_many,
)


class BiomarkerValidatorTests(unittest.TestCase):
    def test_canonical_unit_passes_through_unchanged(self) -> None:
        result = convert_and_validate("albumin_g_per_l", 42.0, "g/L")
        self.assertEqual(result["value"], 42.0)

    def test_gdl_to_gl_conversion(self) -> None:
        # 4.2 g/dL is a normal albumin reading; canonical is g/L (x10).
        result = convert_and_validate("albumin_g_per_l", 4.2, "g/dL")
        self.assertAlmostEqual(result["value"], 42.0, places=2)

    def test_creatinine_mgdl_to_umoll_conversion(self) -> None:
        # 1.0 mg/dL creatinine ~= 88.42 umol/L.
        result = convert_and_validate("creatinine_umol_per_l", 1.0, "mg/dL")
        self.assertAlmostEqual(result["value"], 88.42, places=2)

    def test_glucose_mgdl_to_mmoll_conversion(self) -> None:
        # ~90 mg/dL fasting glucose ~= 5.0 mmol/L.
        result = convert_and_validate("glucose_mmol_per_l", 90.0, "mg/dL")
        self.assertAlmostEqual(result["value"], 4.996, places=2)

    def test_crp_mgl_to_mgdl_conversion(self) -> None:
        # 10 mg/L CRP = 1.0 mg/dL (our canonical unit).
        result = convert_and_validate("crp_mg_per_dl", 10.0, "mg/L")
        self.assertAlmostEqual(result["value"], 1.0, places=2)

    def test_wbc_raw_cells_per_ul_converted_to_canonical_scale(self) -> None:
        # A raw "7500 cells/uL" reading is the same as 7.5 (1000 cells/uL).
        result = convert_and_validate("wbc_k_per_ul", 7500, "cells/uL")
        self.assertAlmostEqual(result["value"], 7.5, places=3)

    def test_wbc_already_on_the_1000_scale_passes_through(self) -> None:
        result = convert_and_validate("wbc_k_per_ul", 7.5, "10^9/L")
        self.assertAlmostEqual(result["value"], 7.5, places=3)

    def test_lymphocyte_absolute_count_unit_is_rejected_not_silently_converted(self) -> None:
        # This formula needs the PERCENT, not an absolute count — a wrong
        # quantity, not just a different scale, so it must be a hard error.
        result = convert_and_validate("lymphocyte_percent", 2.0, "10^9/L")
        self.assertIn("error", result)
        self.assertIn("absolute lymphocyte count", result["error"])

    def test_rdw_sd_unit_is_rejected_not_silently_converted(self) -> None:
        result = convert_and_validate("rdw_percent", 45.0, "fL")
        self.assertIn("error", result)
        self.assertIn("RDW-SD", result["error"])

    def test_unrecognised_unit_is_an_error(self) -> None:
        result = convert_and_validate("albumin_g_per_l", 4.2, "banana/L")
        self.assertIn("error", result)

    def test_non_numeric_value_is_an_error(self) -> None:
        result = convert_and_validate("albumin_g_per_l", "not-a-number", "g/L")
        self.assertIn("error", result)

    def test_implausible_value_after_conversion_is_rejected(self) -> None:
        # A value that is only implausible once unit-converted — catches a
        # wrong-unit mistake the raw number alone wouldn't reveal.
        result = convert_and_validate("creatinine_umol_per_l", 50.0, "mg/dL")  # -> ~4421 umol/L
        self.assertIn("error", result)

    def test_every_canonical_range_has_at_least_one_accepted_unit(self) -> None:
        from packages.biological_age.biomarker_validator import _UNIT_CONVERSIONS

        for marker in CANONICAL_RANGES:
            self.assertIn(marker, _UNIT_CONVERSIONS)
            self.assertTrue(_UNIT_CONVERSIONS[marker])

    def test_convert_and_validate_many_splits_accepted_and_errors(self) -> None:
        result = convert_and_validate_many(
            {
                "albumin_g_per_l": {"value": 4.2, "unit": "g/dL"},
                "rdw_percent": {"value": 45.0, "unit": "fL"},
                "mcv_fl": {"value": None, "unit": "fL"},  # absent -> silently skipped
            }
        )
        self.assertIn("albumin_g_per_l", result["accepted"])
        self.assertIn("rdw_percent", result["errors"])
        self.assertNotIn("mcv_fl", result["accepted"])
        self.assertNotIn("mcv_fl", result["errors"])


if __name__ == "__main__":
    unittest.main()
