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
from typing import Any, Optional

from sqlalchemy import text
from sqlalchemy.orm import Session

KNOWN_FACTORS = ("smoking", "alcohol", "nutrition")


def _loads(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, dict):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return None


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
