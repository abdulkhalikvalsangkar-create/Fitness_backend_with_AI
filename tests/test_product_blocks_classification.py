"""Each row in `rows[]` must carry its own `is_chemical`/`is_additive`
flags, agreeing exactly with membership in the separate `chemicals[]` /
`additives[]` lists -- an app reading `rows` alone (the only complete list)
must be able to tag/filter it the same way those two lists would, without
cross-referencing three arrays by position or chemical_id itself.
"""

from __future__ import annotations

import os
import unittest

os.environ.setdefault("APP_ENV", "development")
os.environ.setdefault("JWT_SECRET", "test-secret-for-product-blocks-tests-32byte")

from packages.domain.enums import HazardLevel, ResolutionMethod, Verdict
from packages.domain.models import HazardFinding, ProductAnalysis, ResolvedIngredient
from packages.orchestrator.templates import product_blocks


def _ingredient(position: int, chemical_id: str | None, raw: str) -> ResolvedIngredient:
    return ResolvedIngredient(
        raw_token=raw,
        position=position,
        chemical_id=chemical_id,
        display_name=raw if chemical_id else None,
        resolution_method=ResolutionMethod.EXACT_INCI if chemical_id else ResolutionMethod.UNRESOLVED,
    )


class RowClassificationTests(unittest.TestCase):
    def _rows_and_lists(self, analysis: ProductAnalysis):
        blocks = product_blocks(analysis)
        table = next(b for b in blocks if b.type.value == "ingredient_table")
        return table.data["rows"], table.data["chemicals"], table.data["additives"]

    def test_hazard_flagged_ingredient_is_chemical_not_additive(self) -> None:
        analysis = ProductAnalysis(
            ingredients=[_ingredient(0, "lead_acetate", "Lead Acetate")],
            hazards=[HazardFinding(chemical_id="lead_acetate", display_name="Lead Acetate", hazard_level=HazardLevel.HIGH)],
            verdict=Verdict.NOT_RECOMMENDED,
        )
        rows, chemicals, additives = self._rows_and_lists(analysis)
        self.assertTrue(rows[0]["is_chemical"])
        self.assertFalse(rows[0]["is_additive"])
        self.assertEqual([c["chemical_id"] for c in chemicals], ["lead_acetate"])
        self.assertEqual(additives, [])

    def test_e_numbered_additive_is_additive_not_chemical(self) -> None:
        analysis = ProductAnalysis(
            ingredients=[_ingredient(0, "citric_acid", "Citric Acid")],
            hazards=[HazardFinding(
                chemical_id="citric_acid", display_name="Citric Acid",
                hazard_level=HazardLevel.NONE, e_number="E330",
            )],
            verdict=Verdict.GENERALLY_SUITABLE,
        )
        rows, chemicals, additives = self._rows_and_lists(analysis)
        self.assertFalse(rows[0]["is_chemical"])
        self.assertTrue(rows[0]["is_additive"])
        self.assertEqual(chemicals, [])
        self.assertEqual([a["chemical_id"] for a in additives], ["citric_acid"])

    def test_a_substance_can_be_both(self) -> None:
        analysis = ProductAnalysis(
            ingredients=[_ingredient(0, "tbhq", "TBHQ")],
            hazards=[HazardFinding(
                chemical_id="tbhq", display_name="TBHQ",
                hazard_level=HazardLevel.MODERATE, functions=["preservative"],
            )],
            verdict=Verdict.USE_WITH_CAUTION,
        )
        rows, chemicals, additives = self._rows_and_lists(analysis)
        self.assertTrue(rows[0]["is_chemical"])
        self.assertTrue(rows[0]["is_additive"])
        self.assertEqual([c["chemical_id"] for c in chemicals], ["tbhq"])
        self.assertEqual([a["chemical_id"] for a in additives], ["tbhq"])

    def test_a_plain_ingredient_is_neither(self) -> None:
        analysis = ProductAnalysis(
            ingredients=[_ingredient(0, "water", "Water")],
            hazards=[HazardFinding(chemical_id="water", display_name="Water", hazard_level=HazardLevel.NONE)],
            verdict=Verdict.GENERALLY_SUITABLE,
        )
        rows, chemicals, additives = self._rows_and_lists(analysis)
        self.assertFalse(rows[0]["is_chemical"])
        self.assertFalse(rows[0]["is_additive"])
        self.assertEqual(chemicals, [])
        self.assertEqual(additives, [])

    def test_an_unresolved_ingredient_is_neither(self) -> None:
        analysis = ProductAnalysis(
            ingredients=[_ingredient(0, None, "Mystery Powder")],
            hazards=[],
            verdict=Verdict.INSUFFICIENT_DATA,
        )
        rows, chemicals, additives = self._rows_and_lists(analysis)
        self.assertFalse(rows[0]["is_chemical"])
        self.assertFalse(rows[0]["is_additive"])
        self.assertEqual(chemicals, [])
        self.assertEqual(additives, [])


if __name__ == "__main__":
    unittest.main()
