"""Unit conversion + plausibility validation for the 9 PhenoAge blood
biomarkers (Levine et al. 2018).

Lab reports vary in which unit they use for the same marker (creatinine in
mg/dL vs umol/L, CRP in mg/L vs mg/dL, glucose in mg/dL vs mmol/L, a raw
WBC count in cells/uL vs the conventional 1000-cells/uL scale...). The
PhenoAge formula in `phenoage_calculator.py` was fit on one specific unit
per marker (confirmed against the paper itself — see that module's
docstring), so a value must be converted to that canonical unit before it
is used, never assumed to already be in it.

`convert_and_validate` is the one function anything writing to the new
`medical_report` biomarker columns should call first — it never raises;
a bad value or an unrecognised/wrong-quantity unit comes back as an
`"error"` string the caller (a chat tool, ultimately) can hand back to the
model to correct, the same way `ParameterValidator` in
`parameter_validator.py` already does for the physiological model's
inputs.

Conversion factors for albumin/creatinine/glucose/CRP were cross-checked
against the Biolearn project's own clinical-unit registry
(github.com/Bio-Learn/biolearn, `biolearn/clinical/registry.py`), fetched
and quoted directly while researching this feature.
"""

from __future__ import annotations

import math
from typing import Any

# canonical biomarker key (matches the medical_report column name) ->
# (plausible_min, plausible_max) in that canonical unit. Wide,
# clinically-plausible bounds meant to catch a garbled OCR read or a wrong
# unit, not to flag "abnormal but real" lab values.
CANONICAL_RANGES: dict[str, tuple[float, float]] = {
    "albumin_g_per_l": (10.0, 70.0),
    "creatinine_umol_per_l": (10.0, 1500.0),
    "glucose_mmol_per_l": (1.0, 40.0),
    "crp_mg_per_dl": (0.0, 50.0),
    "lymphocyte_percent": (0.0, 100.0),
    "mcv_fl": (40.0, 150.0),
    "rdw_percent": (5.0, 30.0),
    "alp_u_per_l": (5.0, 1000.0),
    "wbc_k_per_ul": (0.1, 100.0),
}

# canonical biomarker key -> {accepted unit spelling (normalised) -> multiplier to canonical unit}
_UNIT_CONVERSIONS: dict[str, dict[str, float]] = {
    "albumin_g_per_l": {
        "g/l": 1.0,
        "g/dl": 10.0,
    },
    "creatinine_umol_per_l": {
        "umol/l": 1.0,
        "mcmol/l": 1.0,
        "mg/dl": 88.42,
    },
    "glucose_mmol_per_l": {
        "mmol/l": 1.0,
        "mg/dl": 0.05551,
    },
    "crp_mg_per_dl": {
        "mg/dl": 1.0,
        "mg/l": 0.1,
        "nmol/l": 1.0 / 95.24,
    },
    "lymphocyte_percent": {
        "%": 1.0,
        "percent": 1.0,
    },
    "mcv_fl": {
        "fl": 1.0,
        "um3": 1.0,
        "u3": 1.0,
    },
    "rdw_percent": {
        "%": 1.0,
        "percent": 1.0,
        "rdw-cv": 1.0,
        "rdw-cv%": 1.0,
    },
    "alp_u_per_l": {
        "u/l": 1.0,
        "iu/l": 1.0,
    },
    "wbc_k_per_ul": {
        "10^9/l": 1.0,
        "x10^9/l": 1.0,
        "10e9/l": 1.0,
        "k/ul": 1.0,
        "10^3/ul": 1.0,
        "thousand/ul": 1.0,
        "1000cells/ul": 1.0,
        "cells/ul": 0.001,
        "/ul": 0.001,
    },
}

# Units that look plausible but measure a DIFFERENT quantity, not just a
# different scale of the same one — reject with a specific explanation
# instead of a generic "unrecognised unit", so the model (or a human) can
# tell the two mistakes apart.
_REJECTED_UNITS: dict[str, dict[str, str]] = {
    "lymphocyte_percent": {
        "10^9/l": "that is an absolute lymphocyte count, not the percent this formula needs",
        "cells/ul": "that is an absolute lymphocyte count, not the percent this formula needs",
        "x10^9/l": "that is an absolute lymphocyte count, not the percent this formula needs",
    },
    "rdw_percent": {
        "fl": "that is RDW-SD (in fL), not RDW-CV (%) — this formula needs RDW-CV as a percent",
    },
}


def _normalise_unit(raw: str) -> str:
    return (
        str(raw)
        .strip()
        .lower()
        .replace("μ", "u")
        .replace("µ", "u")
        .replace(" ", "")
    )


def convert_and_validate(marker: str, value: Any, unit: str) -> dict[str, Any]:
    """One biomarker's raw (value, unit) -> `{"value": <canonical float>}`
    or `{"error": <message>}`. Never raises."""
    if marker not in CANONICAL_RANGES:
        return {"error": f"'{marker}' is not one of the 9 recognised PhenoAge biomarkers"}

    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return {"error": f"'{marker}' value must be numeric, got {value!r}"}
    if not math.isfinite(numeric):
        return {"error": f"'{marker}' value must be finite, got {value!r}"}

    norm_unit = _normalise_unit(unit)

    rejected_reason = _REJECTED_UNITS.get(marker, {}).get(norm_unit)
    if rejected_reason:
        return {"error": f"'{marker}' unit {unit!r} is not usable: {rejected_reason}"}

    conversions = _UNIT_CONVERSIONS[marker]
    multiplier = conversions.get(norm_unit)
    if multiplier is None:
        return {
            "error": (
                f"'{marker}' unit {unit!r} is not recognised. "
                f"Accepted units: {sorted(conversions)}"
            )
        }

    canonical_value = round(numeric * multiplier, 4)
    lower, upper = CANONICAL_RANGES[marker]
    if not lower <= canonical_value <= upper:
        return {
            "error": (
                f"'{marker}' = {canonical_value} ({unit} -> canonical) is outside the "
                f"clinically plausible range [{lower}-{upper}]; check the value and unit"
            )
        }

    return {"value": canonical_value}


def convert_and_validate_many(markers: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """`markers` is `{marker: {"value": ..., "unit": ...}}` for any subset of
    the 9. Returns `{"accepted": {marker: canonical_value}, "errors": {marker: message}}`.

    A marker with no value supplied (or `value is None`) is silently
    skipped — the 9 biomarkers are never compulsory, same as the 3
    lifestyle factors in `lifestyle_calculator.py`.
    """
    accepted: dict[str, float] = {}
    errors: dict[str, str] = {}
    for marker, entry in markers.items():
        if not isinstance(entry, dict) or entry.get("value") is None:
            continue
        result = convert_and_validate(marker, entry["value"], entry.get("unit", ""))
        if "error" in result:
            errors[marker] = result["error"]
        else:
            accepted[marker] = result["value"]
    return {"accepted": accepted, "errors": errors}
