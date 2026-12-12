"""The 3-factor lifestyle layer: smoking, alcohol, nutrition.

One row per (user, factor) in `user_lifestyle_factor` — not a catalog, see
docs/biological_age_habit_pipeline_plan.md Section 2.2 for why a flat table
is enough here. Two sources write here: the app's own `lifestyle.sync`
action (apps/api/lifestyle_actions.py) and the chatbot's
`save_lifestyle_factor` tool (packages/tools/health_tools.py). Either can
set any subset of a factor's fields — `set_factor` merges into whatever is
already stored, so one source filling in a field the other left blank
never erases what the other already set.
"""

from __future__ import annotations

import json
import math
from typing import Any, Optional

from sqlalchemy import text
from sqlalchemy.orm import Session

KNOWN_FACTORS = ("smoking", "alcohol", "nutrition")

# factor -> {field: (low, high)} — wide, plausible, and deliberately
# non-negative bounds (same spirit as parameter_validator.py's
# NUMERIC_RANGES): meant to catch a typo, a unit mistake, or a hallucinated
# value, not to second-guess a real answer.
#
# This is the ONE place these ranges are defined — both the app's own
# `lifestyle.sync` action (apps/api/lifestyle_actions.py) and the chatbot's
# `save_lifestyle_factor` tool (packages/tools/health_tools.py) validate
# against this same dict via `validate_factor_payload` below. Before this
# was shared, the chat path had no validation at all: a bad value (a
# negative years_active, a non-numeric string, a nutrition score in the
# millions) would either compute a logically backwards contribution (a
# "negative amount smoked" subtracting years instead of being rejected) or
# raise an uncaught ValueError inside compute_lifestyle_delta — caught by
# the bio-age action's own try/except, but silently zeroing out ALL THREE
# lifestyle factors for that calculation, not just the bad one.
FACTOR_FIELDS: dict[str, dict[str, tuple[float, float]]] = {
    "smoking": {
        "years_active": (0, 100),
        "intensity_per_day": (0, 200),
        "years_since_quit": (0, 100),
    },
    "alcohol": {"avg_drinks_per_week": (0, 200)},
    "nutrition": {"score": (0, 100)},
}


def _loads(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, dict):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return None


def validate_factor_payload(factor: str, payload: Any) -> tuple[Optional[dict[str, float]], Optional[str]]:
    """`(cleaned, None)` on success, `(partial_or_None, error_message)`
    otherwise — never raises, so both an HTTP action (which turns the
    message into a 400) and a chat tool (which returns it as `{"error":
    ...}` for the model to see) can use it the same way."""
    if factor not in KNOWN_FACTORS:
        return None, f"'{factor}' is not one of {KNOWN_FACTORS}"
    if not isinstance(payload, dict):
        return None, f"'{factor}' must be an object"

    fields = FACTOR_FIELDS[factor]
    unknown = set(payload) - set(fields)
    if unknown:
        return None, f"'{factor}' has unrecognised field(s): {', '.join(sorted(unknown))}"

    cleaned: dict[str, float] = {}
    for key, (low, high) in fields.items():
        if key not in payload or payload[key] is None:
            continue
        value = payload[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return (cleaned or None), f"'{factor}.{key}' must be a number"
        numeric = float(value)
        if not math.isfinite(numeric):
            return (cleaned or None), f"'{factor}.{key}' must be finite"
        if not low <= numeric <= high:
            return (cleaned or None), f"'{factor}.{key}' = {numeric} is outside the plausible range [{low}-{high}]"
        cleaned[key] = numeric

    if not cleaned:
        return None, f"'{factor}' had no usable fields; expected one of {sorted(fields)}"
    return cleaned, None


class LifestyleRepository:
    def __init__(self, session: Session, user_id: str) -> None:
        if not user_id:
            raise ValueError("LifestyleRepository requires a user_id")
        self.session = session
        self.user_id = user_id

    def active_factors(self) -> dict[str, dict[str, Any]]:
        """`{"smoking": {...}, "alcohol": {...}, "nutrition": {...}}` —
        only the factors this user has ever reported; a factor the user
        has not answered at all is simply absent from the dict (not an
        error — `lifestyle_calculator.compute_lifestyle_delta` treats an
        absent factor the same as an explicit "none reported")."""
        rows = self.session.execute(
            text(
                "SELECT factor, payload FROM user_lifestyle_factor WHERE user_id = :uid"
            ),
            {"uid": self.user_id},
        ).mappings().all()
        return {row["factor"]: (_loads(row["payload"]) or {}) for row in rows}

    def set_factor(
        self,
        factor: str,
        payload: dict[str, Any],
        *,
        source: str = "chat",
        confidence: float = 1.0,
    ) -> None:
        """Merge `payload` into whatever is already stored for this factor —
        a field left out is not touched, same "what's sent wins, what's
        left out keeps its stored value" rule `HealthRepository.save_medical`
        already uses for medical_report. This matters because two different
        callers write here: the chatbot's `save_lifestyle_factor` tool and
        the app's own `lifestyle.sync` action (apps/api/lifestyle_actions.py)
        — one setting `years_active` today must not silently erase
        `years_since_quit` the other set last month."""
        if factor not in KNOWN_FACTORS:
            raise ValueError(f"'{factor}' is not one of {KNOWN_FACTORS}")
        existing = self.session.execute(
            text(
                "SELECT payload FROM user_lifestyle_factor WHERE user_id = :uid AND factor = :factor"
            ),
            {"uid": self.user_id, "factor": factor},
        ).scalar()
        merged = {**(_loads(existing) or {}), **payload}
        params = {
            "uid": self.user_id,
            "factor": factor,
            "payload": json.dumps(merged),
            "source": source[:16],
            "confidence": confidence,
        }
        # A manual UPDATE-or-INSERT, not `ON DUPLICATE KEY UPDATE` — that
        # MySQL-only syntax doesn't run under SQLite, and this repository's
        # own tests (and HealthRepository.save_nutrition_day, the same
        # pattern) need to run there too.
        updated = self.session.execute(
            text(
                "UPDATE user_lifestyle_factor SET payload = :payload, source = :source, "
                "confidence = :confidence WHERE user_id = :uid AND factor = :factor"
            ),
            params,
        ).rowcount
        if not updated:
            self.session.execute(
                text(
                    "INSERT INTO user_lifestyle_factor (user_id, factor, payload, source, confidence) "
                    "VALUES (:uid, :factor, :payload, :source, :confidence)"
                ),
                params,
            )
