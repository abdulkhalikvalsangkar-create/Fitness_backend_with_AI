"""Cleans raw ingredients text — from OCR or from an external product
database (Open Food Facts / Open Beauty Facts) — before the deterministic
panel parser runs.

Both sources can carry non-ingredient text mixed in: OCR picks up whatever
else was in frame (marketing copy, batch codes, recycling symbols), and a
database record's `ingredients_text` field is sometimes copied verbatim from
a source that itself included extra prose. This runs on either source, in
one place, right before `extract_ingredient_panel`/`parse_panel`.

Best-effort only: the deterministic parser is still what actually produces
resolvable tokens, so a failure here just means the original text goes to
the parser unchanged — exactly the behaviour before this existed.
"""

from __future__ import annotations

import logging
from typing import Optional

from pydantic import BaseModel, Field

from packages.chains.base import Chain
from packages.chains.providers import DataPolicy, ModelClass

logger = logging.getLogger(__name__)


class CleanedIngredients(BaseModel):
    cleaned_text: str = Field(default="", max_length=4000)
    found_ingredient_list: bool = True


SYSTEM = """You receive raw text for a food or cosmetic product — either OCR'd
from a photographed label, or returned by a product database (Open Food
Facts / Open Beauty Facts). It may mix the actual ingredient/composition
list together with marketing copy, nutrition-facts values, manufacturer or
distributor details, recycling instructions, batch or date codes, or other
text that is not part of the ingredient list.

Extract ONLY the ingredient/composition list, exactly as printed:
- Keep every ingredient name, in its original order.
- Keep bracketed sub-ingredients, E-numbers, INS numbers and percentages
  attached to the ingredient they belong to — do not strip or reformat them.
- Never invent, translate, rename, or add an ingredient that is not present
  in the source text. Never drop an ingredient that IS part of the list.
- Discard everything that is not the ingredient list itself: marketing
  copy, nutrition facts/serving size, manufacturer or distributor details,
  recycling symbols, batch/lot numbers, dates, barcodes, web/social handles,
  awards or certifications.
- If the text contains no ingredient list at all, set found_ingredient_list
  to false and return the original text unchanged in cleaned_text — never
  fabricate a list that is not there.

Return cleaned_text as a single string in ordinary label punctuation (commas
between ingredients, parentheses for sub-ingredients) — not a bulleted list,
not JSON. It is handed to the same parser a real label's text would be."""


class IngredientTextCleaner(Chain):
    name = "ingredient_cleanup"
    model_class = ModelClass.SMALL
    data_policy = DataPolicy.PUBLIC
    temperature = 0.0
    max_tokens = 1200
    system_prompt = SYSTEM

    def clean(self, raw_text: str) -> Optional[str]:
        """Returns the cleaned ingredient text, `""` when the model is
        confident there is no ingredient list in this text at all (a
        nutrition-facts panel, a photo of the front of the pack...), or
        `None` when the cleaner itself didn't run (empty input, call
        failed/unavailable) — the caller must tell these apart: `None` means
        "fall back to the original text unchanged", `""` means "there is
        nothing here to parse as ingredients, don't fall back to the noisy
        original either".
        """
        if not raw_text or not raw_text.strip():
            return None

        result = self.run_structured(raw_text.strip()[:6000], CleanedIngredients)
        if not result.ok or result.value is None:
            logger.info("ingredient cleanup unavailable (%s)", result.error)
            return None

        if not result.value.found_ingredient_list:
            return ""

        return result.value.cleaned_text.strip()
