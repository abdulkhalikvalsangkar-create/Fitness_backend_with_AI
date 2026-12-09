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
        self.assertIn("H302", reason)
        self.assertIn("H315", reason)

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
        self.assertEqual(reason, "Preservative, flagged hazard classification: H302")


if __name__ == "__main__":
    unittest.main()
