"""The 3-factor lifestyle layer: smoking, alcohol, nutrition.

One row per (user, factor) in `user_lifestyle_factor` — not a catalog, see
docs/biological_age_habit_pipeline_plan.md Section 2.2 for why a flat table
is enough here. Whichever source (the app's own form, or the chatbot after
reading an uploaded report or a free-text mention) writes last simply
overwrites the row for that factor; that overwrite *is* the entire
conflict-resolution rule, same as `ConversationRepository.remember()`'s
upsert for `user_memory`.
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
        if factor not in KNOWN_FACTORS:
            raise ValueError(f"'{factor}' is not one of {KNOWN_FACTORS}")
        self.session.execute(
            text(
                """
                INSERT INTO user_lifestyle_factor (user_id, factor, payload, source, confidence)
                VALUES (:uid, :factor, :payload, :source, :confidence)
                ON DUPLICATE KEY UPDATE
                    payload = VALUES(payload),
                    source = VALUES(source),
                    confidence = VALUES(confidence)
                """
            ),
            {
                "uid": self.user_id,
                "factor": factor,
                "payload": json.dumps(payload),
                "source": source[:16],
                "confidence": confidence,
            },
        )
