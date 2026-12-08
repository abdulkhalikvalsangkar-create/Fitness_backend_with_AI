"""Static bare-INS-number display lookup: a zero-cost stand-in while an
unresolved token like "627" waits on the research job, not a resolver."""

from __future__ import annotations

import unittest

from packages.product.e_numbers import bare_number_name


class BareNumberNameTests(unittest.TestCase):
    def test_known_code_gets_a_readable_name(self) -> None:
        self.assertEqual(bare_number_name("627"), "Disodium Guanylate (627)")
        self.assertEqual(bare_number_name("211"), "Sodium Benzoate (211)")

    def test_unknown_code_in_range_falls_back_to_none(self) -> None:
        self.assertIsNone(bare_number_name("999"))

    def test_non_numeric_or_out_of_range_text_is_not_touched(self) -> None:
        self.assertIsNone(bare_number_name("Maltodextrin"))
        self.assertIsNone(bare_number_name("12"))
        self.assertIsNone(bare_number_name(""))


if __name__ == "__main__":
    unittest.main()
