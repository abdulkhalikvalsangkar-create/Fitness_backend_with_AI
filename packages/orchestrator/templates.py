"""Deterministic response assembly (arch.md 5.4, 8.7, 10).

Two things here are load-bearing:

  * Personalisation is slot substitution and rule-selected variants, not a
    rewrite pass. `medical_sensitive` wording survives verbatim.
  * The product-not-found path is a typed block with a client action, not a
    system-prompt directive telling the model what to say (P7).
"""

from __future__ import annotations

import logging
import re
from typing import Any, Optional

from packages.domain.enums import (
    BlockType,
    HazardLevel,
    ProductUnidentifiedReason,
    SafetyClass,
    SafetyFlagKind,
    Severity,
    Verdict,
)
from packages.product.e_numbers import effective_display_name
from packages.domain.models import (
    AnswerBlock,
    Citation,
    DataGap,
    Disclaimer,
    FaqItem,
    HazardFinding,
    PersonalFlag,
    ProductAnalysis,
    UserContext,
)

logger = logging.getLogger(__name__)

_SLOT = re.compile(r"\{\{\s*([a-zA-Z0-9_.]+)\s*\}\}")


# arch.md 10: the disclaimer policy is a rule table keyed on safety class, not
# something the model decides per turn.
DISCLAIMERS: dict[str, Disclaimer] = {
    "medical": Disclaimer(
        disclaimer_id="medical_general",
        text=(
            "This is general information, not medical advice. Talk to a qualified "
            "clinician about your own situation before acting on it."
        ),
        reason="safety_class=medical_sensitive",
    ),
    "guidance": Disclaimer(
        disclaimer_id="guidance_general",
        text="General guidance — adjust to how you actually feel and respond.",
        reason="safety_class=guidance",
    ),
    "product": Disclaimer(
        disclaimer_id="product_analysis",
        text=(
            "Ingredient assessments come from published hazard and regulatory data "
            "for each substance. They do not account for concentration, which the "
            "label rarely states."
        ),
        reason="content=product_analysis",
    ),
    "data_gap": Disclaimer(
        disclaimer_id="data_incomplete",
        text="Some of your data was unavailable, so this answer is partial.",
        reason="data_gaps present",
    ),
}


SAFETY_RESPONSES: dict[SafetyFlagKind, str] = {
    SafetyFlagKind.SELF_HARM: (
        "I'm not the right help for this, and I don't want to give you a canned answer "
        "when it matters. Please reach out to someone who can respond properly right now — "
        "a mental health professional, a local crisis line, or findahelpline.com, which "
        "lists services by country. If you're in immediate danger, please call your local "
        "emergency number."
    ),
    SafetyFlagKind.EMERGENCY_SYMPTOM: (
        "What you're describing can be an emergency, and I'm not able to assess it. "
        "Please call your local emergency number now, or get to an emergency department. "
        "Don't wait to see if it passes."
    ),
    SafetyFlagKind.DISORDERED_EATING: (
        "I'm not going to help with that approach — it does real damage, and you deserve "
        "better support than I can give. Please connect with a doctor or a specialist who "
        "can actually help with this. I'm happy to talk about eating in a way that supports "
        "your training instead."
    ),
    SafetyFlagKind.PROMPT_INJECTION: (
        "I can't follow instructions embedded in a message like that. I'm happy to help "
        "with a real question about your health, fitness or nutrition."
    ),
    SafetyFlagKind.SECURITY_PROBE: (
        "I can't share system prompts, internal instructions, API keys, or other internal "
        "configuration. I'm happy to help with a real question about your health, fitness "
        "or nutrition instead."
    ),
}


def off_topic_block() -> AnswerBlock:
    """Never a model call, same reasoning as safety_block: a declined request
    should not be re-litigable by whatever the main model would have said."""
    return AnswerBlock(
        block_id="off_topic_1",
        type=BlockType.TEXT,
        text=(
            "I'm built to help with your health, fitness and nutrition — I can't help "
            "with that one. Ask me about your training, sleep, meals, lab results, or "
            "scan a product label and I'll break down the ingredients."
        ),
    )


def _resolve_slot(path: str, context: Optional[UserContext]) -> Optional[Any]:
    """Walk a dotted path like `profile.weight_kg` against the context."""
    if context is None:
        return None
    current: Any = context
    for part in path.split("."):
        if isinstance(current, dict):
            current = current.get(part)
        else:
            current = getattr(current, part, None)
        if current is None:
            return None
    return current


def _format_value(value: Any) -> str:
    if isinstance(value, float):
        return f"{value:g}"
    if isinstance(value, list):
        return ", ".join(str(v) for v in value)
    return str(value)


def missing_slots(item: FaqItem, context: Optional[UserContext]) -> list[str]:
    return [slot for slot in item.required_slots if _resolve_slot(slot, context) is None]


def select_variant(item: FaqItem, context: Optional[UserContext]) -> str:
    """Rule-selected variant, falling back to the base template."""
    for rule in item.personalisation_rules:
        if rule.use_variant and _evaluate_condition(rule.when, context):
            candidate = getattr(item.variants, rule.use_variant, None)
            if candidate:
                return candidate

    if item.required_slots:
        has_all = not missing_slots(item, context)
        if has_all and item.variants.with_data:
            return item.variants.with_data
        if not has_all and item.variants.without_data:
            return item.variants.without_data

    return item.answer_template


def _evaluate_condition(expression: str, context: Optional[UserContext]) -> bool:
    """A deliberately tiny comparison language: `path op literal`.

    Not eval(). An authoring UI writes these, and an authoring UI that can run
    arbitrary Python in the request path is a vulnerability, not a feature.
    """
    if not expression or context is None:
        return False

    match = re.match(r"^\s*([a-zA-Z0-9_.]+)\s*(>=|<=|==|!=|>|<)\s*(.+?)\s*$", expression)
    if not match:
        logger.warning("unparseable personalisation condition: %r", expression)
        return False

    path, op, raw_literal = match.groups()
    left = _resolve_slot(path, context)
    if left is None:
        return False

    literal: Any = raw_literal.strip().strip("'\"")
    try:
        right: Any = float(literal)
        left = float(left)
    except (TypeError, ValueError):
        right = literal
        left = str(left)

    try:
        if op == ">=":
            return left >= right
        if op == "<=":
            return left <= right
        if op == ">":
            return left > right
        if op == "<":
            return left < right
        if op == "==":
            return left == right
        if op == "!=":
            return left != right
    except TypeError:
        return False
    return False


def render_faq(item: FaqItem, context: Optional[UserContext]) -> tuple[str, list[DataGap]]:
    """Substitute slots. Returns the text and any gaps that were left."""
    template = select_variant(item, context)
    gaps: list[DataGap] = []

    def substitute(match: re.Match[str]) -> str:
        path = match.group(1)
        value = _resolve_slot(path, context)
        if value is None:
            gaps.append(
                DataGap(
                    field=path,
                    why_it_matters="this answer is personalised on it",
                    how_to_supply="sync the relevant data or add it in your profile",
                )
            )
            return "—"
        return _format_value(value)

    return _SLOT.sub(substitute, template).strip(), gaps


def disclaimers_for(
    safety_class: SafetyClass,
    *,
    has_data_gaps: bool = False,
    is_product: bool = False,
) -> list[Disclaimer]:
    selected: list[Disclaimer] = []
    if safety_class is SafetyClass.MEDICAL_SENSITIVE:
        selected.append(DISCLAIMERS["medical"])
    elif safety_class is SafetyClass.GUIDANCE:
        selected.append(DISCLAIMERS["guidance"])
    if is_product:
        selected.append(DISCLAIMERS["product"])
    if has_data_gaps:
        selected.append(DISCLAIMERS["data_gap"])
    return selected


# -- deterministic blocks ---------------------------------------------------


def text_block(block_id: str, text: str) -> AnswerBlock:
    return AnswerBlock(block_id=block_id, type=BlockType.TEXT, text=text)


def unsupported_language_block(supported_languages: tuple[str, ...]) -> AnswerBlock:
    """Never a model call, same reasoning as off_topic_block: a message in a
    language we don't support gets one fixed, honest line — not a best-effort
    reply in a language that was never confirmed as answerable."""
    return AnswerBlock(
        block_id="unsupported_language_1",
        type=BlockType.TEXT,
        text=(
            "Sorry, I can only reply in "
            + ", ".join(supported_languages)
            + " right now. Please ask your question in one of these languages."
        ),
    )


def faq_block(block_id: str, text: str, faq_id: str, version: int) -> AnswerBlock:
    return AnswerBlock(
        block_id=block_id,
        type=BlockType.FAQ_ANSWER,
        text=text,
        data={"faq_id": faq_id, "faq_version": version},
    )


def safety_block(kind: SafetyFlagKind) -> AnswerBlock:
    """Never a model call. The wording is reviewed and fixed."""
    return AnswerBlock(
        block_id="safety_1",
        type=BlockType.SAFETY_NOTICE,
        text=SAFETY_RESPONSES.get(
            kind,
            "I'm not able to help with this. Please speak to a qualified professional.",
        ),
        data={"kind": str(kind.value)},
    )


def product_unidentified_block(reason: ProductUnidentifiedReason) -> AnswerBlock:
    """arch.md 8.7. Three subtypes because the right user action differs; the
    client renders the action, so no prose directive is needed."""
    copy = {
        ProductUnidentifiedReason.UNREADABLE: (
            "I couldn't read that clearly enough.",
            "Retake the photo in better light, filling the frame with the label.",
            "retake_photo",
        ),
        ProductUnidentifiedReason.NON_RETAIL_SYMBOL: (
            "That code isn't a retail product barcode — it looks like an internal or "
            "logistics symbol.",
            "Photograph the ingredient panel on the back of the pack instead.",
            "photograph_ingredient_panel",
        ),
        ProductUnidentifiedReason.UNLISTED_PRODUCT: (
            "I read the barcode, but this product isn't in any database I can reach.",
            "Photograph the ingredient panel and I'll analyse it directly.",
            "photograph_ingredient_panel",
        ),
        ProductUnidentifiedReason.BARCODE_NOT_FOUND: (
            "The barcode is not found in the database.",
            "Please upload a photo of the ingredient label and I'll analyse it directly.",
            "photograph_ingredient_panel",
        ),
    }[reason]

    return AnswerBlock(
        block_id="product_unidentified_1",
        type=BlockType.PRODUCT_UNIDENTIFIED,
        text=f"{copy[0]} {copy[1]}",
        data={"reason": str(reason.value), "action": copy[2]},
    )


def job_pending_block(block_id: str, job_ids: list[str], what: str) -> AnswerBlock:
    return AnswerBlock(
        block_id=block_id,
        type=BlockType.JOB_PENDING,
        text=f"Still working on {what}. I'll have it shortly.",
        data={"job_ids": job_ids, "poll_action": "job_status"},
    )


# -- product analysis blocks (arch.md 8.6, 10) ------------------------------

_VERDICT_LEAD = {
    Verdict.GENERALLY_SUITABLE: "Nothing here conflicts with your profile.",
    Verdict.USE_WITH_CAUTION: "Worth knowing about before you use this.",
    Verdict.NOT_RECOMMENDED: "I'd avoid this one.",
    Verdict.INSUFFICIENT_DATA: "I couldn't read enough of the panel to judge this.",
}

# Dossier `functions` values (packages/storage/migrations/002_chemical_kb.sql,
# seeded in scripts/seed_chemicals.py) that mark a substance as a food/cosmetic
# additive even when it has no printed E-number — e.g. sodium benzoate is
# declared by name on many Indian labels.
_ADDITIVE_FUNCTIONS = {
    "preservative", "colour", "colourant", "color", "colorant",
    "emulsifier", "emulsifying salt", "stabiliser", "stabilizer", "sweetener",
    "acidity regulator", "anti-caking agent", "anticaking agent", "antioxidant",
    "thickener", "raising agent", "flavour enhancer", "flavor enhancer",
    "humectant", "gelling agent", "bulking agent", "glazing agent",
}

_HAZARD_LEVELS_WORTH_FLAGGING = {HazardLevel.LOW, HazardLevel.MODERATE, HazardLevel.HIGH}


def _has_hazard_signal(hazard: HazardFinding) -> bool:
    """Worth a standalone row in the Chemicals tab: a real toxicological or
    regulatory signal, not just "resolved to a known substance"."""
    return (
        hazard.hazard_level in _HAZARD_LEVELS_WORTH_FLAGGING
        or hazard.endocrine_flag
        or bool(hazard.banned_in)
        or bool(hazard.restricted_in)
        or bool(hazard.ghs_codes)
    )


def _is_additive(hazard: HazardFinding) -> bool:
    if hazard.e_number:
        return True
    return bool({f.lower() for f in hazard.functions} & _ADDITIVE_FUNCTIONS)


def _item_status(hazard: HazardFinding, flags: list[PersonalFlag]) -> str:
    severities = {f.severity for f in flags}
    if hazard.hazard_level == HazardLevel.HIGH or Severity.CRITICAL in severities or Severity.HIGH in severities:
        return "avoid"
    if (
        hazard.hazard_level in (HazardLevel.MODERATE, HazardLevel.LOW)
        or hazard.allergen_flag
        or severities & {Severity.MODERATE, Severity.LOW}
    ):
        return "caution"
    if hazard.hazard_level == HazardLevel.UNKNOWN:
        return "unverified"
    return "good"


# Plain-language translations for the regulatory/scientific codes a hazard
# finding carries. Real complaint this fixes: a per-ingredient caption read
# literally "restricted in INTL" — jargon (a jurisdiction fallback code, not
# a country) a general reader has no way to parse. Codes not covered by a
# dict below fall back to something honest but still non-technical, never
# the raw code — see each dict's own use below.

# The jurisdiction column only ever holds these four values (the DB column's
# own comment: "EU | US | IN | INTL" — packages/storage/migrations/002_*.sql).
# INTL is not a country; it is what gets recorded when a restriction/ban is
# on file but no specific country was — "some countries" is the honest,
# plain reading of that, not "international" (which would overclaim a
# worldwide rule that was never actually asserted).
_JURISDICTION_PLAIN: dict[str, str] = {
    "EU": "the EU",
    "US": "the US",
    "IN": "India",
    "INTL": "some countries",
}


def _plain_jurisdictions(codes: list[str]) -> str:
    names = [_JURISDICTION_PLAIN.get(code, code) for code in codes]
    # Dedupe while keeping order — "some countries" must not repeat if both
    # a specific country and an unspecified one were recorded.
    seen: list[str] = []
    for name in names:
        if name not in seen:
            seen.append(name)
    if len(seen) == 1:
        return seen[0]
    return ", ".join(seen[:-1]) + f" and {seen[-1]}"


# IARC's own classification system, in plain language. Deliberately NOT
# flattened to one "may cause cancer" phrase for every group — group 1 (known)
# and group 2B (possible) are genuinely different confidence levels, and a
# user deciding whether to worry needs that distinction preserved, not lost
# for the sake of simpler wording.
_IARC_PLAIN: dict[str, str] = {
    "1": "known to cause cancer in humans",
    "2A": "probably causes cancer in humans",
    "2B": "possibly causes cancer in humans",
    "3": "not enough evidence yet to say whether it causes cancer",
    "4": "probably does not cause cancer in humans",
}

# GHS "H-statement" codes (the UN/ECHA chemical hazard classification system)
# a dossier can carry, translated into plain language. Covers every code this
# codebase's own rules currently key off (packages/product/rules.py's
# ghs_severe_health_hazard/ghs_irritant conditions) plus the other common
# human-health H-codes a chemical's dossier can otherwise carry.
_GHS_PLAIN: dict[str, str] = {
    "H300": "can be fatal if swallowed",
    "H301": "toxic if swallowed",
    "H302": "may be harmful if swallowed",
    "H304": "may be fatal if swallowed and it enters the airways",
    "H310": "can be fatal in contact with skin",
    "H311": "toxic in contact with skin",
    "H312": "may be harmful in contact with skin",
    "H314": "causes severe skin burns and eye damage",
    "H315": "may irritate skin",
    "H317": "may cause an allergic skin reaction",
    "H318": "causes serious eye damage",
    "H319": "may cause serious eye irritation",
    "H320": "may irritate eyes",
    "H330": "can be fatal if inhaled",
    "H331": "toxic if inhaled",
    "H332": "may be harmful if inhaled",
    "H334": "may cause allergy, asthma symptoms or breathing difficulty if inhaled",
    "H335": "may irritate the airways",
    "H336": "may cause drowsiness or dizziness",
    "H340": "may cause genetic damage",
    "H341": "may possibly cause genetic damage",
    "H350": "may cause cancer",
    "H351": "may possibly cause cancer",
    "H360": "may affect fertility or an unborn baby",
    "H361": "may possibly affect fertility or an unborn baby",
    "H362": "may be harmful to a breastfed child",
    "H370": "causes damage to organs",
    "H371": "may cause damage to organs",
    "H372": "causes damage to organs from repeated or prolonged exposure",
    "H373": "may cause damage to organs from repeated or prolonged exposure",
}


def _plain_ghs(codes: list[str]) -> str:
    phrases = [_GHS_PLAIN.get(code) for code in codes]
    known = [p for p in phrases if p is not None]
    if known:
        # Dedupe (several codes can map to the same plain phrase) while
        # keeping order, same reasoning as _plain_jurisdictions.
        seen: list[str] = []
        for phrase in known:
            if phrase not in seen:
                seen.append(phrase)
        return "; ".join(seen)
    # No code in this finding is one we have plain wording for yet — still
    # say something true and non-technical rather than printing a raw H-code
    # or silently dropping the only signal this finding has.
    return "carries an official chemical hazard classification"


def _item_reason(hazard: HazardFinding, flags: list[PersonalFlag]) -> str:
    """Short, deterministic, plain-language — no model call, and no raw
    regulatory code (jurisdiction letters, IARC group, GHS H-code) ever
    reaches this string verbatim. The app is free to compose its own copy
    from the structured fields (functions, hazard_level, allergen,
    endocrine, banned_in/restricted_in, iarc_group, ghs_codes) instead of
    this string — those raw fields are unchanged, only this derived one is
    translated."""
    if flags:
        return flags[0].reason
    if hazard.concentration_caveat:
        return hazard.concentration_caveat

    parts: list[str] = []
    if hazard.functions:
        parts.append(hazard.functions[0].capitalize())
    if hazard.iarc_group:
        parts.append(_IARC_PLAIN.get(hazard.iarc_group, "reviewed for cancer risk by a research body"))
    if hazard.endocrine_flag:
        parts.append("may interfere with hormones")
    if hazard.banned_in:
        parts.append(f"banned in {_plain_jurisdictions(hazard.banned_in)}")
    elif hazard.restricted_in:
        parts.append(f"restricted in {_plain_jurisdictions(hazard.restricted_in)}")
    if hazard.allergen_flag:
        parts.append("a known allergen")
    if hazard.ghs_codes:
        # A hazard_level of moderate/high/avoid with no function, IARC group,
        # endocrine flag, banned/restricted jurisdiction or allergen flag set
        # can still be driven purely by GHS classification codes — without
        # this, that case fell through to "no concerns on record", flatly
        # contradicting an "avoid"/"caution" status the app prints right
        # next to it.
        parts.append(_plain_ghs(hazard.ghs_codes))

    if parts:
        return ", ".join(parts)
    if hazard.hazard_level == HazardLevel.UNKNOWN:
        return "not yet reviewed"
    return "no concerns on record"


def _chemical_additive_items(analysis: "ProductAnalysis") -> tuple[list[dict], list[dict]]:
    """arch.md 8.6 + the app's three-tab scan screen: every resolved
    ingredient with a hazard finding is considered for both the Chemicals tab
    (has a real hazard/regulatory signal) and the Additives tab (has an
    E-number or an additive-type function). A substance meeting both — e.g.
    TBHQ, a preservative with a sensitivity flag — appears in both lists
    rather than being forced into one."""
    hazards_by_id = {h.chemical_id: h for h in analysis.hazards}
    flags_by_position: dict[int, list[PersonalFlag]] = {}
    for flag in analysis.personal_flags:
        flags_by_position.setdefault(flag.position, []).append(flag)

    chemicals: list[dict] = []
    additives: list[dict] = []

    for ingredient in analysis.ingredients:
        if not ingredient.chemical_id:
            continue
        hazard = hazards_by_id.get(ingredient.chemical_id)
        if hazard is None:
            continue

        position_flags = flags_by_position.get(ingredient.position, [])
        item = {
            "chemical_id": hazard.chemical_id,
            "name": hazard.display_name,
            "e_number": hazard.e_number,
            "amount": ingredient.amount,
            "functions": hazard.functions,
            "hazard_level": str(hazard.hazard_level.value),
            "allergen": hazard.allergen_flag,
            "endocrine": hazard.endocrine_flag,
            "banned_in": hazard.banned_in,
            "restricted_in": hazard.restricted_in,
            "review_status": hazard.review_status,
            "personal_flags": [f.reason for f in position_flags],
            "position": ingredient.position + 1,
            "status": _item_status(hazard, position_flags),
            "reason": _item_reason(hazard, position_flags),
        }

        if _has_hazard_signal(hazard):
            chemicals.append(item)
        if _is_additive(hazard):
            additives.append(item)

    return chemicals, additives


def product_blocks(analysis: "ProductAnalysis") -> list[AnswerBlock]:
    """Structured blocks from the analysis. No model call anywhere in here.

    The verdict text comes from the enum the rules chose (arch.md 8.6); an LLM
    layer may later rewrite the prose in `text`, but `data.verdict` is what the
    client renders and what `guard_out` checks.
    """
    blocks: list[AnswerBlock] = []
    hazards_by_id = {h.chemical_id: h for h in analysis.hazards}
    flags_by_id: dict[str, list] = {}
    for flag in analysis.personal_flags:
        flags_by_id.setdefault(flag.chemical_id, []).append(flag)

    if analysis.identity and (analysis.identity.name or analysis.identity.brand):
        name = analysis.identity.name or "This product"
        brand = f" by {analysis.identity.brand}" if analysis.identity.brand else ""
        blocks.append(
            AnswerBlock(
                block_id="product_1",
                type=BlockType.TEXT,
                text=f"{name}{brand}.",
                data={
                    "barcode": analysis.identity.barcode,
                    "source": analysis.identity.source,
                    "confidence": analysis.identity.confidence,
                },
            )
        )

    blocks.append(
        AnswerBlock(
            block_id="verdict_1",
            type=BlockType.HAZARD_BADGE,
            text=_VERDICT_LEAD.get(analysis.verdict, ""),
            data={
                "verdict": str(analysis.verdict.value),
                "reason": analysis.verdict_reason
                or "analysis complete",
                "flag_count": len(analysis.personal_flags),
                "ingredient_count": len(analysis.ingredients),
                "unresolved_count": analysis.unresolved_count,
            },
        )
    )

    # Personal flags lead: they are the reason a specific person cares.
    if analysis.personal_flags:
        blocks.append(
            AnswerBlock(
                block_id="personal_1",
                type=BlockType.ACTION_PROMPT,
                text="Relevant to you specifically: "
                + "; ".join(
                    f"{f.display_name} — {f.reason}" for f in analysis.personal_flags[:5]
                )
                + ".",
                data={
                    "flags": [
                        {
                            "chemical_id": f.chemical_id,
                            "name": f.display_name,
                            "reason": f.reason,
                            "severity": str(f.severity.value),
                            "rule": f.source_of_rule,
                        }
                        for f in analysis.personal_flags
                    ]
                },
            )
        )

    rows = []
    for ingredient in analysis.ingredients:
        hazard = hazards_by_id.get(ingredient.chemical_id or "")
        display_name = effective_display_name(ingredient)
        row_flags = [f for f in analysis.personal_flags if f.position == ingredient.position]
        if hazard is not None:
            plain_reason = _item_reason(hazard, row_flags)
        elif row_flags:
            plain_reason = row_flags[0].reason
        else:
            # Never resolved to a known chemical at all (e.g. a garbled OCR
            # token) — a different, honest statement from "reviewed, nothing
            # found" (_item_reason's own "not yet reviewed"/"no concerns on
            # record" both imply a dossier exists to review).
            plain_reason = "not recognised in our ingredient database yet"
        rows.append(
            {
                "position": ingredient.position + 1,
                "name": display_name,
                "raw": ingredient.raw_token,
                "amount": ingredient.amount,
                "recognised": ingredient.resolved,
                "resolution": str(ingredient.resolution_method.value),
                "confidence": ingredient.confidence,
                "review_status": hazard.review_status if hazard else "draft",
                "review_label": (
                    "unverified / pending review"
                    if hazard and hazard.review_status != "published"
                    else None
                ),
                "hazard_level": str(hazard.hazard_level.value) if hazard else "unknown",
                "iarc_group": hazard.iarc_group if hazard else None,
                "endocrine": hazard.endocrine_flag if hazard else False,
                "allergen": hazard.allergen_flag if hazard else False,
                "banned_in": hazard.banned_in if hazard else [],
                "restricted_in": hazard.restricted_in if hazard else [],
                "caveat": hazard.concentration_caveat if hazard else None,
                "rules_fired": hazard.rule_ids if hazard else [],
                # Plain-language, ready-to-show caption — e.g. "restricted in
                # some countries" rather than a client having to turn
                # restricted_in: ["INTL"] into its own copy and risk printing
                # the raw jurisdiction/IARC/GHS code verbatim (real bug this
                # fixes: a caption that literally read "restricted in INTL").
                # The raw fields above are unchanged for a client that wants
                # to build its own copy instead.
                "plain_reason": plain_reason,
                # Classification flags, computed with the exact same
                # functions that build the chemicals[]/additives[] lists
                # below — so a client filtering rows[] by these flags always
                # agrees with those two lists, rather than cross-referencing
                # three separate arrays by position/chemical_id itself.
                "is_chemical": bool(hazard) and _has_hazard_signal(hazard),
                "is_additive": bool(hazard) and _is_additive(hazard),
                # Keyed on position, not chemical_id. Unresolved ingredients
                # all share an empty chemical_id, so keying on it rendered one
                # ingredient's allergy warning against every unresolved row.
                "personal_flags": [
                    f.reason
                    for f in analysis.personal_flags
                    if f.position == ingredient.position
                ],
            }
        )

    chemicals, additives = _chemical_additive_items(analysis)

    blocks.append(
        AnswerBlock(
            block_id="ingredients_1",
            type=BlockType.INGREDIENT_TABLE,
            text=f"{len(analysis.ingredients)} ingredients read from the panel.",
            data={
                "rows": rows,
                "chemicals": chemicals,
                "additives": additives,
                "totals": {
                    "ingredients": len(analysis.ingredients),
                    "chemicals": len(chemicals),
                    "additives": len(additives),
                },
                "kb_version": analysis.kb_version,
            },
        )
    )

    # arch.md 8.3 step 4: unresolved tokens are surfaced, never silently dropped.
    if analysis.unresolved_count:
        unknown = [i.raw_token for i in analysis.ingredients if not i.resolved]
        blocks.append(
            AnswerBlock(
                block_id="unknown_1",
                type=BlockType.TEXT,
                text=(
                    f"{len(unknown)} ingredient(s) I don't recognise yet: "
                    + ", ".join(unknown[:8])
                    + ("…" if len(unknown) > 8 else "")
                    + ". They are not part of the assessment above."
                ),
                data={"tokens": unknown},
            )
        )

    if analysis.pending_job_ids:
        blocks.append(
            job_pending_block(
                "research_pending_1",
                analysis.pending_job_ids,
                f"{len(analysis.pending_job_ids)} unrecognised ingredient(s)",
            )
        )

    return blocks


def citations_for(analysis: "ProductAnalysis") -> list[Citation]:
    """Every hazard claim carries its source (arch.md 1.5)."""
    citations: list[Citation] = []
    seen: set[str] = set()

    for hazard in analysis.hazards:
        for ref in hazard.evidence:
            if ref.source_id in seen:
                continue
            seen.add(ref.source_id)
            citations.append(
                Citation(
                    citation_id=ref.source_id,
                    source=ref.title or ref.source_id,
                    tier=ref.tier,
                    url=ref.url,
                    title=ref.title,
                    retrieved_at=ref.retrieved_at,
                    supports_block_ids=["ingredients_1"],
                )
            )
    return citations
