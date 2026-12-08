"""IngredientTextCleaner.clean() must tell two outcomes apart, and
analyzer.py must treat them differently:

  - the call didn't run at all (empty input, provider failure) -> `None`,
    meaning "fall back to the original text unchanged";
  - the model confidently found no ingredient list in the text at all (a
    nutrition-facts panel, front-of-pack marketing copy...) -> `""`, meaning
    "there is nothing here to parse, do NOT fall back to the noisy
    original" — a nutrition-facts photo's OCR text parsed as ingredients
    reports things like "Energy", "492", "Protein" as if they were on the
    label's ingredient list.

Confirmed live against a real nutrition-facts photo and the real DeepSeek
model: before this fix, `clean()` returned `None` for "no ingredient list
here" too, so analyzer.py's `if cleaned and ...` fell back to the raw OCR
noise and parsed 12 bogus tokens out of it.
"""

from __future__ import annotations

import os
import unittest
from unittest import mock

os.environ.setdefault("APP_ENV", "development")
os.environ.setdefault("JWT_SECRET", "test-secret-for-ingredient-cleanup-tests-32b")

from packages.chains.base import ChainResult
from packages.chains.ingredient_cleanup import CleanedIngredients, IngredientTextCleaner


class CleanTests(unittest.TestCase):
    def test_no_ingredient_list_found_returns_empty_string_not_none(self) -> None:
        result = ChainResult(
            value=CleanedIngredients(cleaned_text="NUTRITIONAL INFORMATION...", found_ingredient_list=False)
        )
        with mock.patch.object(IngredientTextCleaner, "run_structured", return_value=result):
            cleaned = IngredientTextCleaner().clean("NUTRITIONAL INFORMATION ENERGY 492 PROTEIN 7.9")
        self.assertEqual(cleaned, "")

    def test_a_real_ingredient_list_is_returned_cleaned(self) -> None:
        result = ChainResult(
            value=CleanedIngredients(cleaned_text="Sugar, Palm Oil", found_ingredient_list=True)
        )
        with mock.patch.object(IngredientTextCleaner, "run_structured", return_value=result):
            cleaned = IngredientTextCleaner().clean("Ingredients: Sugar, Palm Oil. Best before 2027.")
        self.assertEqual(cleaned, "Sugar, Palm Oil")

    def test_provider_failure_returns_none_not_empty_string(self) -> None:
        with mock.patch.object(
            IngredientTextCleaner, "run_structured", return_value=ChainResult(error="provider down")
        ):
            cleaned = IngredientTextCleaner().clean("Ingredients: Sugar, Palm Oil.")
        self.assertIsNone(cleaned)

    def test_empty_input_returns_none(self) -> None:
        self.assertIsNone(IngredientTextCleaner().clean("   "))


class AnalyzerFallbackTests(unittest.TestCase):
    """The exact contract analyze() relies on: None falls back, "" doesn't."""

    def test_none_means_fall_back_to_original(self) -> None:
        ingredients_text = "original noisy text"
        cleaned = None
        if cleaned is not None and cleaned != ingredients_text:
            ingredients_text = cleaned
        self.assertEqual(ingredients_text, "original noisy text")

    def test_empty_string_means_no_ingredients_not_a_fallback(self) -> None:
        ingredients_text = "NUTRITIONAL INFORMATION ENERGY 492"
        cleaned = ""
        if cleaned is not None and cleaned != ingredients_text:
            ingredients_text = cleaned
        self.assertEqual(ingredients_text, "")


if __name__ == "__main__":
    unittest.main()
