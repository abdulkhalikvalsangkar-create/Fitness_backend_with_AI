"""Verifies a token is actually a real ingredient/chemical/additive before the
background research job (`packages.jobs.handlers.research_chemical`) spends a
PubChem lookup on it, or writes anything into the shared chemical KB.

This is the gate against OCR noise or parser leftovers ("Discover", a batch
code, a manufacturer's name) ever entering a knowledge base every user's
safety verdict reads from. It makes no hazard judgement at all — only whether
the text names a real substance, and if so, a conservative canonical name for
it.
"""

from __future__ import annotations

import logging
from typing import Optional

from pydantic import BaseModel, Field

from packages.chains.base import Chain
from packages.chains.providers import DataPolicy, ModelClass

logger = logging.getLogger(__name__)


class IngredientVerdict(BaseModel):
    is_ingredient: bool
    canonical_name: str = Field(default="", max_length=200)
    reason: str = Field(default="", max_length=200)


SYSTEM = """You judge whether a short piece of text, taken from a scanned
product label's ingredient panel, is a real food or cosmetic ingredient,
chemical, or additive — as opposed to OCR noise, a manufacturer or brand
name, a batch/date code, a unit of measurement, or other non-ingredient text
that leaked into the panel.

is_ingredient: true only when this plausibly names a real substance that
could appear in a food or cosmetic product's composition — a specific
chemical, a food ingredient, a category term like "acidity regulator" or
"natural flavouring", a plant/botanical name, and so on. Set it false for
anything else: garbled text, company names, addresses, phone numbers, dates,
barcode digits, generic marketing phrases, or any text that does not name a
substance.

canonical_name: when is_ingredient is true, the standard/searchable name for
this substance — correct an obvious OCR typo, or expand a well-known trade
name to its common chemical name only if you are genuinely confident. Leave
it as the original text otherwise. Never invent a MORE SPECIFIC compound
than the text actually supports: "preservative" stays "preservative" — it
does not become a guess at which preservative.

A bare 3-4 digit number on its own (e.g. "627", "211", "330") is almost
always an INS/E-number food additive code with the "E" or "INS" prefix
dropped by OCR or by the label itself — this is standard practice on Indian
packaged-food labels. Treat it as is_ingredient: true and, if you recognise
the specific code, set canonical_name to the additive it designates (627 is
Disodium Guanylate, 631 is Disodium Inosinate, 211 is Sodium Benzoate, and so
on for the standard INS/E-number table) rather than rejecting it as a
barcode fragment or batch code. Only reject a bare number when it is far too
long or short for an INS/E-number (barcodes, phone numbers, dates) or sits
next to other context that clearly marks it as something else.

You are not asked for, and must not give, any opinion about safety or
hazard here — classification only."""


class IngredientVerifier(Chain):
    name = "ingredient_verify"
    model_class = ModelClass.SMALL
    data_policy = DataPolicy.PUBLIC
    temperature = 0.0
    max_tokens = 300
    system_prompt = SYSTEM

    def verify(self, token: str) -> Optional[IngredientVerdict]:
        if not token or not token.strip():
            return None

        result = self.run_structured(f"Text: {token.strip()[:200]}", IngredientVerdict)
        if not result.ok or result.value is None:
            logger.warning("ingredient verification failed for %r (%s)", token, result.error)
            return None

        return result.value
