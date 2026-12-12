"""Lifestyle layer: smoking, alcohol, nutrition.

Scored the same way Bevel's own published mechanics work (confirmed by
fetching `bevel.health/blog/lifestyle-age-factors` directly while
researching this feature) — a threshold, not hazard-ratio math, and for
smoking specifically, an effect that *decays* after quitting rather than
switching off immediately. Quoted from that page:

    Smoking: "Never smoked or effects fully reversed -> zero years added.
    Currently smoking or vaping -> adds years based on duration, intensity,
    and frequency. Quit -> years added will decay over time."
    Alcohol: "assessed based on average drinks per week... 2 drinks/week
    for women, 4 for men -> no years added. Exceeding threshold -> adds
    years."
    Nutrition: a 0-100 score; "50 or above -> subtracts years. Below 50 ->
    adds years."

The thresholds quoted above (2/4 drinks per week, the 50-point nutrition
midpoint) are Bevel's own published cutoffs, reused here as-is. The
*slopes* past those thresholds, and smoking's duration/intensity/decay
constants, are NOT independently published anywhere (Bevel does not
disclose theirs either) — they are marked below as our own calibration: a
deliberate product/clinical judgment call, not a claim of evidence-based
precision the way `phenoage_calculator.py`'s formula is.

All three factors are optional and independent. In particular: a user who
does not know their nutrition score, or simply has not answered that
question, contributes nothing from it — it is never a required input. A
user who has explicitly answered "never smoked" / "never drank" (an
explicit zero) is handled identically to one who has not answered at all
— both contribute 0 years — so no special-casing is needed between "no
data" and "confirmed none" at this layer.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

logger = logging.getLogger(__name__)

CATEGORY_CAP_YEARS = 5.0

# -- smoking: OUR OWN CALIBRATION, not independently published --------------
SMOKING_YEARS_INTENSITY_SLOPE = 0.05  # years added per (year-smoked x 10-cig/day-equivalent)
SMOKING_DEFAULT_INTENSITY = 10.0      # neutral "10 cigarettes/day" equivalent if intensity wasn't given
SMOKING_DECAY_YEARS = 15.0            # years after quitting for the added effect to fully fade

# -- alcohol: the two thresholds are Bevel's own published cutoffs; the
# slope past them is OUR OWN CALIBRATION ------------------------------------
ALCOHOL_THRESHOLD_DRINKS_PER_WEEK = {"male": 4.0, "female": 2.0}
ALCOHOL_DEFAULT_THRESHOLD = 3.0  # used only when sex is unknown/unspecified
ALCOHOL_YEARS_PER_EXCESS_DRINK = 0.15

# -- nutrition: the midpoint is Bevel's own published cutoff (score 50);
# the slope away from it is OUR OWN CALIBRATION -----------------------------
NUTRITION_MIDPOINT = 50.0
NUTRITION_YEARS_PER_POINT = 0.03


def _clamp_category(years: float) -> float:
    return max(-CATEGORY_CAP_YEARS, min(CATEGORY_CAP_YEARS, years))


def _smoking_delta(payload: Optional[dict[str, Any]]) -> float:
    if not payload:
        return 0.0  # not reported -> no contribution, never assumed
    years_active = payload.get("years_active")
    if not years_active:
        # Covers both "never smoked" (explicit 0) and "not reported" (None)
        # — both contribute nothing, on purpose (see module docstring).
        return 0.0
    intensity = payload.get("intensity_per_day") or SMOKING_DEFAULT_INTENSITY
    years_since_quit = payload.get("years_since_quit")

    base = SMOKING_YEARS_INTENSITY_SLOPE * float(years_active) * (float(intensity) / 10.0)
    if years_since_quit:
        decay = max(0.0, 1.0 - float(years_since_quit) / SMOKING_DECAY_YEARS)
        base *= decay
    return _clamp_category(base)


def _alcohol_delta(payload: Optional[dict[str, Any]], sex: Optional[str]) -> float:
    if not payload or payload.get("avg_drinks_per_week") is None:
        return 0.0  # not reported -> no contribution
    drinks = float(payload["avg_drinks_per_week"])

    sex_key = (sex or "").strip().lower()
    if sex_key.startswith("m"):
        threshold = ALCOHOL_THRESHOLD_DRINKS_PER_WEEK["male"]
    elif sex_key.startswith("f"):
        threshold = ALCOHOL_THRESHOLD_DRINKS_PER_WEEK["female"]
    else:
        threshold = ALCOHOL_DEFAULT_THRESHOLD

    excess = drinks - threshold
    if excess <= 0:
        return 0.0  # at/under threshold, including "never drinks" (0) -> 0 years, per Bevel's own rule
    return _clamp_category(ALCOHOL_YEARS_PER_EXCESS_DRINK * excess)


def _nutrition_delta(payload: Optional[dict[str, Any]]) -> float:
    if not payload or payload.get("score") is None:
        return 0.0  # unscored -> no contribution; nutrition is never compulsory
    score = float(payload["score"])
    return _clamp_category((NUTRITION_MIDPOINT - score) * NUTRITION_YEARS_PER_POINT)


def _safe(name: str, fn, *args) -> float:
    """Isolates one factor's computation from the other two. Write-time
    validation (packages/storage/repositories/lifestyle.py,
    validate_factor_payload) should already keep a non-numeric or malformed
    value out of storage — this is the second line of defence for data
    written before that validation existed, or any future bug: one bad
    factor must contribute 0 and be logged, never take down the other two
    or the whole calculation (same reasoning as every enrichment step in
    apps/api/actions.py's biological_age_calculator handler)."""
    try:
        return fn(*args)
    except Exception:
        logger.warning("lifestyle '%s' factor skipped: malformed stored value", name, exc_info=True)
        return 0.0


def compute_lifestyle_delta(factors: dict[str, Any], sex: Optional[str] = None) -> dict[str, Any]:
    """`factors` is `{"smoking": {...} | None, "alcohol": {...} | None,
    "nutrition": {...} | None}` — any subset may be absent.

    Returns `{"total_years": float, "by_factor": {...}}`. Never raises; a
    missing or malformed factor simply contributes 0, same missing-aware
    philosophy as the rest of this package.
    """
    smoking = _safe("smoking", _smoking_delta, factors.get("smoking"))
    alcohol = _safe("alcohol", _alcohol_delta, factors.get("alcohol"), sex)
    nutrition = _safe("nutrition", _nutrition_delta, factors.get("nutrition"))
    total = round(smoking + alcohol + nutrition, 2)
    return {
        "total_years": total,
        "by_factor": {
            "smoking": round(smoking, 2),
            "alcohol": round(alcohol, 2),
            "nutrition": round(nutrition, 2),
        },
    }
