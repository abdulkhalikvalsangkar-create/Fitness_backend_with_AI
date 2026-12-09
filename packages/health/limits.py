"""Believable ranges for values the app sends, checked before anything is stored.

A value outside its range is almost always a typing or unit mistake (20.2 kg,
1.3 % body fat), and once stored it feeds every score and chatbot answer.
Returns a message for the app to show; None means the value is acceptable.
"""

from __future__ import annotations

from typing import Any, Mapping, Optional

PROFILE_LIMITS: dict[str, tuple[float, float]] = {
    "weight_kg": (25, 400),
    "height_cm": (80, 250),
}

# metric name -> (lowest, highest) in its usual unit
METRIC_LIMITS: dict[str, tuple[float, float]] = {
    "weight": (25, 400),          # kg
    "body_fat": (3, 70),          # percent
    "steps": (0, 100_000),
    "spo2": (50, 100),            # percent
    "respiratory_rate": (3, 60),  # breaths per minute
    "rhr": (20, 200),
    "hrv": (1, 500),
    "vo2max": (10, 100),
    "sleep_hours": (0, 24),
    "recovery": (0, 100),
    "strain": (0, 21),
}

_POUNDS = {"lb", "lbs", "pound", "pounds"}
_KG_PER_POUND = 0.45359237


def _number(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    return float(value) if isinstance(value, (int, float)) else None


def _out_of_range(label: str, value: float, low: float, high: float, shown: Any) -> str:
    return f"{label} must be between {low:g} and {high:g} (got {shown:g})"


def profile_problem(profile: Mapping[str, Any]) -> Optional[str]:
    for key, (low, high) in PROFILE_LIMITS.items():
        if key not in profile or profile[key] is None:
            continue  # absent keeps the stored value; null clears it
        value = _number(profile[key])
        if value is None:
            return f"profile.{key} must be a number or null"
        if not low <= value <= high:
            return _out_of_range(f"profile.{key}", value, low, high, value)
    return None


def metric_problem(metric: Any, value: Any, unit: Any, label: str) -> Optional[str]:
    limits = METRIC_LIMITS.get(str(metric))
    if limits is None or value is None:
        return None
    number = _number(value)
    if number is None:
        return f"{label}.value must be a number or null"
    checked = number
    if metric == "weight" and str(unit or "").strip().lower() in _POUNDS:
        checked = number * _KG_PER_POUND
    low, high = limits
    if not low <= checked <= high:
        suffix = " kg" if metric == "weight" and checked != number else ""
        return _out_of_range(f"{label} ({metric})", checked, low, high, round(checked, 1)) + suffix
    return None
