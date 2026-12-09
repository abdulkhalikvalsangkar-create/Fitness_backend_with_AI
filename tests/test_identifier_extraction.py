"""extract_identifiers(): the E/INS-number recognition every rescan's fast
(no-LLM) resolution path depends on.

This started as a 3-digit-only pattern and got patched reactively each time
a real label broke it (bare numbers with no "E", then a 4-digit E-number,
then "INS" instead of "E"). The E and INS numbering systems are the same
finite, standardised system -- not an open-ended format -- so this locks
down the comprehensive pattern (both prefixes, 3 or 4 digits, with or
without a separator, bare numbers as a last resort) in one place, with every
real format seen live so far covered by a named test.
"""

from __future__ import annotations

import os
import unittest

os.environ.setdefault("APP_ENV", "development")
os.environ.setdefault("JWT_SECRET", "test-secret-for-identifier-tests-32-bytesxx")

from packages.product.resolver import extract_identifiers


class ENumberFormatsTests(unittest.TestCase):
    def test_standard_e_prefixed_3_digit(self) -> None:
        self.assertEqual(extract_identifiers("E211")["e_number"], "E211")
        self.assertEqual(extract_identifiers("E-211")["e_number"], "E211")
        self.assertEqual(extract_identifiers("E 211")["e_number"], "E211")

    def test_4_digit_e_number_is_not_truncated(self) -> None:
        """E1422 (acetylated distarch adipate, a modified starch stabiliser)
        is real and common -- live evidence was "STABILIZERS - E1422"
        staying unresolved forever because this only matched 3 digits."""
        self.assertEqual(extract_identifiers("STABILIZERS - E1422")["e_number"], "E1422")
        self.assertEqual(extract_identifiers("E1422")["e_number"], "E1422")

    def test_letter_suffix_is_preserved(self) -> None:
        self.assertEqual(extract_identifiers("E150a")["e_number"], "E150A")

    def test_ins_prefix_in_any_spacing(self) -> None:
        """FSSAI (Indian) labels commonly print "INS 330" instead of "E330"
        -- the same Codex numbering system, just the other name for it."""
        for text in ("INS 330", "INS330", "INS-330", "ins.330", "Ins 330"):
            self.assertEqual(extract_identifiers(text)["e_number"], "E330", text)

    def test_ins_prefix_with_4_digits(self) -> None:
        self.assertEqual(extract_identifiers("INS 1422")["e_number"], "E1422")

    def test_bare_number_with_no_prefix_at_all(self) -> None:
        """Common on Indian labels: "Preservative (211)" with no "E" or
        "INS" printed at all."""
        self.assertEqual(extract_identifiers("Preservative (211)")["e_number"], "E211")

    def test_cas_number_digit_groups_are_not_misread_as_an_e_number(self) -> None:
        identifiers = extract_identifiers("64-17-5")
        self.assertEqual(identifiers.get("cas"), "64-17-5")
        self.assertNotIn("e_number", identifiers)

    def test_ordinary_words_starting_with_e_or_ins_do_not_match(self) -> None:
        for text in ("Instead of", "Inside", "Installed", "Insulin", "Edible Vegetable Oil"):
            self.assertEqual(extract_identifiers(text), {}, text)


if __name__ == "__main__":
    unittest.main()
