"""_item_reason(): the chemicals[]/additives[] "reason" field.

An item whose hazard_level is moderate/high purely because of GHS
classification codes -- no function, IARC group, endocrine flag,
banned/restricted jurisdiction or allergen flag set -- used to fall all the
way through to the generic "no concerns on record" fallback, flatly
contradicting the "avoid"/"caution" status shown right next to it (live
evidence: Hydrogen Peroxide, BHT and a mis-mapped Silica entry, all status
"avoid", all reasoned "no concerns on record").
"""

from __future__ import annotations

import os
import unittest

os.environ.setdefault("APP_ENV", "development")
os.environ.setdefault("JWT_SECRET", "test-secret-for-item-reason-tests-32-bytesxx")

from packages.domain.enums import HazardLevel
from packages.domain.models import HazardFinding
from packages.orchestrator.templates import _item_reason


def _hazard(**overrides) -> HazardFinding:
    base = dict(chemical_id="x", display_name="X", hazard_level=HazardLevel.NONE)
    base.update(overrides)
    return HazardFinding(**base)


class ItemReasonTests(unittest.TestCase):
    def test_ghs_codes_alone_no_longer_say_no_concerns(self) -> None:
        hazard = _hazard(hazard_level=HazardLevel.HIGH, ghs_codes=["H302", "H315"])
        reason = _item_reason(hazard, [])
        self.assertNotEqual(reason, "no concerns on record")
        # Plain language, not the raw H-codes (real bug: a caption that
        # literally read "restricted in INTL" / a raw regulatory code with
        # no translation for a general reader).
        self.assertNotIn("H302", reason)
        self.assertNotIn("H315", reason)
        self.assertIn("may be harmful if swallowed", reason)
        self.assertIn("may irritate skin", reason)

    def test_unmapped_ghs_code_still_says_something_true_not_the_raw_code(self) -> None:
        hazard = _hazard(hazard_level=HazardLevel.HIGH, ghs_codes=["H999"])
        reason = _item_reason(hazard, [])
        self.assertNotIn("H999", reason)
        self.assertEqual(reason, "carries an official chemical hazard classification")

    def test_genuinely_no_signal_still_says_no_concerns(self) -> None:
        hazard = _hazard(hazard_level=HazardLevel.NONE)
        self.assertEqual(_item_reason(hazard, []), "no concerns on record")

    def test_unknown_hazard_level_says_not_yet_reviewed(self) -> None:
        hazard = _hazard(hazard_level=HazardLevel.UNKNOWN)
        self.assertEqual(_item_reason(hazard, []), "not yet reviewed")

    def test_existing_signals_still_take_priority_over_ghs(self) -> None:
        """Functions/IARC/endocrine/banned/allergen already produced a
        reason before GHS codes existed as a fallback -- unaffected."""
        hazard = _hazard(
            hazard_level=HazardLevel.HIGH,
            functions=["preservative"],
            ghs_codes=["H302"],
        )
        reason = _item_reason(hazard, [])
        self.assertEqual(reason, "Preservative, may be harmful if swallowed")

    def test_jurisdiction_codes_are_translated_to_plain_language(self) -> None:
        # Real bug this fixes: a caption that literally read "restricted in
        # INTL" -- INTL is not a country, it's a fallback meaning "no
        # specific country was recorded", not confirmed worldwide.
        hazard = _hazard(hazard_level=HazardLevel.LOW, restricted_in=["INTL"])
        self.assertEqual(_item_reason(hazard, []), "restricted in some countries")

    def test_known_jurisdiction_codes_become_country_names(self) -> None:
        hazard = _hazard(hazard_level=HazardLevel.LOW, banned_in=["EU", "IN"])
        self.assertEqual(_item_reason(hazard, []), "banned in the EU and India")

    def test_iarc_group_distinctions_are_preserved_not_flattened(self) -> None:
        # Group 1 (known) and group 2B (possible) must read differently --
        # collapsing both to one generic "may cause cancer" phrase would
        # lose a real, safety-relevant confidence distinction.
        known = _hazard(hazard_level=HazardLevel.MODERATE, iarc_group="1")
        possible = _hazard(hazard_level=HazardLevel.MODERATE, iarc_group="2B")
        self.assertIn("known to cause cancer", _item_reason(known, []))
        self.assertIn("possibly causes cancer", _item_reason(possible, []))
        self.assertNotIn("IARC", _item_reason(known, []))

    def test_endocrine_flag_is_plain_language(self) -> None:
        hazard = _hazard(hazard_level=HazardLevel.LOW, endocrine_flag=True)
        reason = _item_reason(hazard, [])
        self.assertNotIn("endocrine disruptor", reason)
        self.assertIn("hormones", reason)


if __name__ == "__main__":
    unittest.main()
