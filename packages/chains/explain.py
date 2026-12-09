"""The LLM explanation layer over scan findings (arch.md 8.6).

The model's *only* job here is prose. It is given the structured findings the
rules already produced and asked to explain them in plain language. It does not
choose the verdict, assign a hazard level, or introduce an ingredient — and
`guard_out` re-checks all three afterwards.

The verdict is passed in and echoed back rather than requested, so there is no
path by which a persuasive-sounding model output becomes a safety judgement.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Annotated, Optional

from pydantic import BaseModel, Field

from packages.chains.base import Chain
from packages.chains.providers import DataPolicy, ModelClass
from packages.domain.enums import BlockType
from packages.domain.models import AnswerBlock, ProductAnalysis

logger = logging.getLogger(__name__)


class IngredientNote(BaseModel):
    name: str
    note: str = Field(max_length=400)


# A short headline, not a sentence -- the list is rendered as bullets, so each
# entry is capped tighter than a note's prose. The list itself is uncapped
# here and trimmed in code (see attach_explanation) rather than failing
# validation over a model that returned one extra bullet.
_ProsConsItem = Annotated[str, Field(max_length=160)]

MAX_PROS_CONS_ITEMS = 5


class ProductExplanation(BaseModel):
    overall: str = Field(max_length=1200)
    ingredient_notes: list[IngredientNote] = Field(default_factory=list)
    pros: list[_ProsConsItem] = Field(default_factory=list)
    cons: list[_ProsConsItem] = Field(default_factory=list)


SYSTEM = """You explain product ingredient analysis to a non-expert.

You are given findings that a deterministic rules engine has already produced.
Your job is wording, nothing else.

Absolute rules:
- Only discuss ingredients present in the findings. Never introduce another
  ingredient, even one you would expect in this kind of product.
- Never state a hazard level, verdict or risk the findings do not contain.
- Never soften or contradict a finding. If something is flagged, say so.
- The verdict is already decided and is given to you. Do not restate it as
  your own conclusion or argue with it.
- Where a finding says a concentration limit exists but the label does not
  state the concentration, say exactly that. Do not guess the amount.
- Plain language. No marketing tone, no reassurance that the findings do not
  support, no alarm the findings do not support.
- Personal flags matter most to this reader: lead with them when present.

You also produce a short "pros" and "cons" list, grounded in the same rules
as everything above -- each a short headline (under 160 characters), not a
sentence, up to 5 each:
- `cons`: hazard-flagged, restricted, banned, allergen or personally-flagged
  ingredients; a concentration caveat; and, if a meaningful number of
  ingredients could not be identified at all, say so as its own con (e.g.
  "6 ingredients on the label could not be identified").
- `pros`: ingredients with a low/none hazard level and no personal flag; the
  overall absence of banned or restricted substances; nothing else. Do not
  invent a nutritional or health benefit the findings do not state.
- If `product` below is null, this is a label-only scan with no identified
  product -- write pros/cons about the ingredients only. Never guess the
  product's name, brand or category.
- Either list may be empty (e.g. no cons at all for an entirely clean panel).

Write for someone with no scientific, medical or regulatory background --
the words below are field names in the data you're given, not words to say
to this reader. Translate them every time, in both `overall` and
`pros`/`cons`:
- Never write "hazard level", "personal flag", "finding(s)", "flagged", or
  "assertion" as literal terms. Say what it actually means instead: "nothing
  here raises a concern", "this one's worth noting for you specifically",
  "not enough is known about this one yet" (for an unknown hazard level,
  never call it "unknown" bare -- say there isn't enough information on it).
- Never state an "IARC group" number or name IARC. If a finding carries one,
  say in plain words what it means for a reader (e.g. a substance health
  authorities classify as a possible or probable cancer risk) without
  naming the classification system or inventing a certainty the group
  number doesn't support -- Group 1 is a known risk, 2A/2B are possible or
  probable, never blur that distinction.
- Never say "endocrine disruptor" bare -- say it may interfere with the
  body's hormones.
- Say which country something is banned or restricted in, plainly, rather
  than citing a jurisdiction code.
- No bullet-point data dumps and no restating of numeric IDs, review
  statuses or internal field names. Write complete, ordinary sentences a
  family member with no chemistry background would read in one pass and
  understand immediately.

Write British English, second person, calm and factual -- friendly and
conversational, not clinical."""


class ProductExplainer(Chain):
    name = "product_explain"
    model_class = ModelClass.LARGE
    # Allergies and conditions travel with the findings, so this is user data.
    data_policy = DataPolicy.PSEUDONYMOUS
    temperature = 0.2
    max_tokens = 1200
    system_prompt = SYSTEM

    def explain(self, analysis: ProductAnalysis) -> Optional[ProductExplanation]:
        if not analysis.ingredients:
            return None

        payload = self._findings_payload(analysis)
        logger.info("explain input: %s", json.dumps(payload)[:2000])

        started = time.perf_counter()
        result = self.run_structured(
            "Findings:\n" + json.dumps(payload, indent=2), ProductExplanation
        )
        elapsed_ms = (time.perf_counter() - started) * 1000

        if not result.ok or result.value is None:
            logger.info(
                "explain output: FAILED in %.0fms (%s)", elapsed_ms, result.error
            )
            return None

        cleaned = self._strip_hallucinated(result.value, analysis)
        logger.info(
            "explain output: %.0fms overall=%r pros=%s cons=%s notes=%d",
            elapsed_ms,
            cleaned.overall[:300],
            cleaned.pros,
            cleaned.cons,
            len(cleaned.ingredient_notes),
        )
        return cleaned

    def _findings_payload(self, analysis: ProductAnalysis) -> dict:
        hazards = {h.chemical_id: h for h in analysis.hazards}
        flags: dict[int, list[str]] = {}
        for flag in analysis.personal_flags:
            # Keyed on position: unresolved ingredients share an empty
            # chemical_id, so keying on that merged every flag into one bucket.
            if flag.position is not None:
                flags.setdefault(flag.position, []).append(flag.reason)

        ingredients = []
        for ingredient in analysis.ingredients:
            if not ingredient.resolved:
                # Unrecognised tokens are excluded from the prompt entirely:
                # given a name and nothing else the model would fill the gap
                # from memory, which is exactly the hallucination this design
                # exists to prevent. They are reported by a separate block.
                continue

            hazard = hazards.get(ingredient.chemical_id or "")
            ingredients.append(
                {
                    "name": ingredient.display_name or ingredient.raw_token,
                    "position": ingredient.position + 1,
                    "hazard_level": str(hazard.hazard_level.value) if hazard else "unknown",
                    "iarc_group": hazard.iarc_group if hazard else None,
                    "endocrine_lists": hazard.endocrine_lists if hazard else [],
                    "allergen": hazard.allergen_flag if hazard else False,
                    "restricted_in": hazard.restricted_in if hazard else [],
                    "banned_in": hazard.banned_in if hazard else [],
                    "concentration_caveat": hazard.concentration_caveat if hazard else None,
                    "personal_flags": flags.get(ingredient.position, []),
                }
            )

        # Personal flags travel at the top level as well, covering EVERY
        # ingredient including unrecognised ones.
        #
        # Unrecognised ingredients are otherwise kept out of the prompt so the
        # model cannot invent hazard data for a bare name. A personal flag is
        # the opposite case: it is a rule-derived fact with its own wording,
        # and withholding it produced an answer that said "Not recommended for
        # you" and then "none of these raised any personal flags" — the verdict
        # and its own explanation contradicting each other, on an allergy.
        personal_flags = [
            {
                "ingredient": flag.display_name,
                "reason": flag.reason,
                "severity": str(flag.severity.value),
            }
            for flag in analysis.personal_flags
        ]

        return {
            "verdict_already_decided": str(analysis.verdict.value),
            "product": analysis.identity.name if analysis.identity else None,
            "total_ingredients": len(analysis.ingredients),
            "unrecognised_count": analysis.unresolved_count,
            "ingredients": ingredients,
            "personal_flags": personal_flags,
        }

    @staticmethod
    def _strip_hallucinated(
        explanation: ProductExplanation, analysis: ProductAnalysis
    ) -> ProductExplanation:
        """Drop per-ingredient notes naming something not in the findings.

        `guard_out` would catch this too, but dropping it here means the user
        never sees it — a guard that only flags after the fact still shipped
        the wrong text.
        """
        # An ingredient carrying a personal flag counts as known even when the
        # Chemical KB could not resolve it. Restricting this to resolved
        # ingredients dropped the note explaining a critical allergy — the
        # guard exists to remove substances the model invented, not to delete
        # the one finding the reader most needs.
        flagged = {f.display_name.lower() for f in analysis.personal_flags if f.display_name}
        known = {
            (i.display_name or i.raw_token).lower()
            for i in analysis.ingredients
            if i.resolved
        } | flagged
        kept = []
        for note in explanation.ingredient_notes:
            if note.name.lower() in known:
                kept.append(note)
            else:
                logger.warning("explanation named unknown ingredient %r; dropped", note.name)
        explanation.ingredient_notes = kept
        return explanation


def attach_explanation(blocks: list[AnswerBlock], analysis: ProductAnalysis) -> list:
    """Run the explanation layer and splice its output into already-built
    product blocks, in place.

    Shared by the synchronous scan path (`nodes.product_analyzer`) and the
    `product_scan` background job rerun (`jobs.handlers.rerun_product_scan`).
    The job handler used to call `product_blocks()` directly and skip this
    entirely, so any scan with unresolved ingredients -- which is what sends
    it through the background job in the first place -- never got narrated.
    """
    from packages.chains.providers import is_configured

    if not (is_configured() and analysis.hazards):
        return []

    explainer = ProductExplainer()
    explanation = explainer.explain(analysis)

    if explanation is not None:
        blocks.insert(0, AnswerBlock(block_id="explain_1", type=BlockType.TEXT, text=explanation.overall))
        if explanation.ingredient_notes:
            table = next((b for b in blocks if b.type is BlockType.INGREDIENT_TABLE), None)
            if table is not None:
                notes = {n.name.lower(): n.note for n in explanation.ingredient_notes}
                for row in table.data.get("rows", []):
                    note = notes.get(str(row.get("name", "")).lower())
                    if note:
                        row["explanation"] = note

        pros = explanation.pros[:MAX_PROS_CONS_ITEMS]
        cons = explanation.cons[:MAX_PROS_CONS_ITEMS]
        if pros or cons:
            # Right after explain_1 (position 0), so: pros_cons, explain, ...
            blocks.insert(
                1,
                AnswerBlock(
                    block_id="pros_cons_1",
                    type=BlockType.PROS_CONS,
                    data={"pros": pros, "cons": cons},
                ),
            )

    return explainer.costs
