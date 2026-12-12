"""PhenoAge: Levine ME et al., "An epigenetic biomarker of aging for
lifespan and healthspan", Aging (Albany NY) 2018;10(4):573-591,
doi:10.18632/aging.101414.

Every constant below was read directly from the paper's own Supplementary
Methods (p.1-2) and Supplementary Table S1 (p.10) of
`docs/aging-10-101414-s001.pdf` — not copied from a secondary source. Two
earlier secondary sources disagreed with each other on the final
conversion constant (0.09165 vs 0.090165); this module uses the primary
paper's own value, 0.090165, and Table S1's coefficients were cross-checked
against the paper's main-text Table 1 and match exactly, including the
easy-to-mistype alkaline-phosphatase coefficient (0.0019).

This is a post-hoc adjustment layer, entirely independent of the
physiological missing-aware model in `biological_age_calculator.py` — it
never changes that model's inputs, training, or output; it produces its
own age estimate from blood biomarkers only, used elsewhere as a delta
(`PhenoAge - chronological_age` — see `compute_biomarker_delta`, not the
subtraction done directly against `compute_phenoage`'s own return value).

Known instability, confirmed live: the `ln(-0.00553 * ln(1 - M))` step is
extremely sensitive as the mortality score M approaches 0 — a biomarker set
that looks simply "very healthy" (e.g. a low CRP, since CRP is the one
log-transformed input and its coefficient is positive) can push the RAW
phenoage far outside any plausible age, in either direction, before the
`_PHENOAGE_CLAMP` below ever sees it. One real case: age 40, with albumin
45 g/L, creatinine 90 umol/L, glucose 5 mmol/L, CRP 0.130 mg/dL, lymphocyte
35%, MCV 90 fL, WBC 12 (all individually unremarkable values) produced a
RAW phenoage of -11.8 — clamped to the floor of 1.0. Subtracting
chronological age from that CLAMPED floor value (1.0 - 40 = -39 years) is
what then got added to the physiological model's own output, driving a
40-year-old's predicted biological age down to 1.0. `compute_phenoage`'s
own [1, 120] clamp exists to keep IT sane as a standalone number, but it is
not sufficient to keep the DELTA sane once something this clamp caught is
subtracted from chronological age — that second guard is
`compute_biomarker_delta`'s job, not this function's.
"""

from __future__ import annotations

import math
from typing import Optional

# -- constants, verified against docs/aging-10-101414-s001.pdf p.1-2, p.10 --

XB_INTERCEPT = -19.9067
GOMPERTZ_GAMMA = 0.0076927
AGE_COEFFICIENT = 0.0804
MORTALITY_HORIZON_MONTHS = 120

# canonical biomarker key (matches biomarker_validator.CANONICAL_RANGES and
# the medical_report column names) -> its linear-combination coefficient.
COEFFICIENTS: dict[str, float] = {
    "albumin_g_per_l": -0.0336,
    "creatinine_umol_per_l": 0.0095,
    "glucose_mmol_per_l": 0.1953,
    "crp_mg_per_dl": 0.0954,  # applies to ln(CRP), not the raw value — see LOG_TRANSFORMED
    "lymphocyte_percent": -0.0120,
    "mcv_fl": 0.0268,
    "rdw_percent": 0.3306,
    "alp_u_per_l": 0.0019,
    "wbc_k_per_ul": 0.0554,
}

# Table S1 labels this row "C-reactive protein (log)" — its coefficient is
# fit against ln(CRP), the only one of the 9 that is log-transformed.
LOG_TRANSFORMED = frozenset({"crp_mg_per_dl"})

# Of 9 biomarkers; mirrors the physiological model's own "at least 1
# non-age feature required" floor in biological_age_calculator._predict().
MIN_MARKERS_REQUIRED = 5

# Same clip the physiological model applies to its own output
# (biological_age_calculator.py) — keeps a pathological input from
# producing a nonsensical age rather than a merely wide one.
_PHENOAGE_CLAMP = (1.0, 120.0)


def compute_phenoage(markers: dict[str, float], chronological_age: float) -> Optional[float]:
    """PhenoAge in years, or `None` if fewer than `MIN_MARKERS_REQUIRED` of
    the 9 biomarkers are present.

    `markers` keys must already be in canonical units (run them through
    `biomarker_validator.convert_and_validate_many` first) — this function
    does no unit handling of its own.

    Caveat, stated plainly: the published formula is additive over all 9
    markers plus age. Omitting markers (rather than imputing them, the way
    the physiological model's own preprocessor does) is an approximation —
    the same missing-aware philosophy as the rest of this package, not a
    claim that a 5-of-9 PhenoAge is as accurate as a 9-of-9 one.
    """
    present = {
        key: value
        for key, value in markers.items()
        if key in COEFFICIENTS and value is not None
    }
    if len(present) < MIN_MARKERS_REQUIRED:
        return None

    xb = XB_INTERCEPT + AGE_COEFFICIENT * float(chronological_age)
    for key, raw_value in present.items():
        value = float(raw_value)
        if key in LOG_TRANSFORMED:
            if value <= 0:
                continue  # ln() undefined for a non-positive value; skip rather than crash
            value = math.log(value)
        xb += COEFFICIENTS[key] * value

    try:
        mortality_score = 1 - math.exp(
            -math.exp(xb) * (math.exp(MORTALITY_HORIZON_MONTHS * GOMPERTZ_GAMMA) - 1) / GOMPERTZ_GAMMA
        )
        # Keep both logs below in-domain; a score of exactly 0 or 1 is a
        # floating-point edge case from an extreme xb, not a real distinct
        # prediction — the final clamp below is what actually bounds it.
        mortality_score = min(max(mortality_score, 1e-12), 1 - 1e-12)
        phenoage = 141.50225 + math.log(-0.00553 * math.log(1 - mortality_score)) / 0.090165
    except (ValueError, OverflowError):
        return None

    phenoage = max(_PHENOAGE_CLAMP[0], min(_PHENOAGE_CLAMP[1], phenoage))
    return round(phenoage, 2)


# OUR OWN CALIBRATION, not independently published — matches the lifestyle
# layer's own GRAND_CAP_YEARS (lifestyle_calculator.py) for a consistent
# "how much can any one self-reported/lab-derived layer move the number"
# ceiling across the whole module. Exists specifically for the failure mode
# documented above: a handful of individually-unremarkable biomarkers can
# combine into a mathematically extreme PhenoAge, which must never be
# allowed to swing the final result by tens of years.
BIOMARKER_DELTA_CAP_YEARS = 15.0


def compute_biomarker_delta(markers: dict[str, float], chronological_age: float) -> Optional[float]:
    """The biomarker layer's contribution to biological age, in years —
    `None` if `compute_phenoage` itself returns `None` (fewer than
    `MIN_MARKERS_REQUIRED` present).

    This is the function the biological-age calculator's enrichment step
    should call, never `compute_phenoage(...) - chronological_age` directly:
    that naive subtraction uses PhenoAge's own [1, 120] clamp, which bounds
    PhenoAge as a standalone number but does nothing to bound the GAP
    between it and chronological age once PhenoAge itself has been clamped
    to an extreme — see this module's docstring for the real case that
    produced a -39-year delta from an outwardly unremarkable biomarker set.
    """
    phenoage = compute_phenoage(markers, chronological_age)
    if phenoage is None:
        return None
    delta = phenoage - float(chronological_age)
    delta = max(-BIOMARKER_DELTA_CAP_YEARS, min(BIOMARKER_DELTA_CAP_YEARS, delta))
    return round(delta, 2)
