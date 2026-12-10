"""lifestyle.sync: the app's own dedicated write path for the 3 self-
reported lifestyle factors (smoking, alcohol, nutrition) that feed the
biological-age calculator's lifestyle layer — the onboarding/profile path,
as opposed to the chatbot's `save_lifestyle_factor` tool
(packages/tools/health_tools.py), which exists for the same data mentioned
mid-conversation. Both write to the same `user_lifestyle_factor` table
through the same `LifestyleRepository.set_factor`, which merges rather
than replaces, so either source can fill in a field the other left blank
without erasing it.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from apps.api.actions import action
from apps.api.health_actions import _number
from apps.api.security import Principal
from apps.api.sleep_actions import _bad
from packages.storage.repositories.lifestyle import KNOWN_FACTORS, LifestyleRepository
from packages.storage.repositories.users import UserRepository

# factor -> {field: (low, high)} — wide, plausible bounds (same spirit as
# parameter_validator.py's NUMERIC_RANGES): meant to catch a typo or a unit
# mistake, not to second-guess a real answer.
FACTOR_FIELDS: dict[str, dict[str, tuple[float, float]]] = {
    "smoking": {
        "years_active": (0, 100),
        "intensity_per_day": (0, 200),
        "years_since_quit": (0, 100),
    },
    "alcohol": {"avg_drinks_per_week": (0, 200)},
    "nutrition": {"score": (0, 100)},
}


def _validate_factor(factor: str, payload: Any) -> dict[str, float]:
    if not isinstance(payload, dict):
        raise _bad(f"'{factor}' must be an object")
    fields = FACTOR_FIELDS[factor]
    unknown = set(payload) - set(fields)
    if unknown:
        raise _bad(f"'{factor}' has unrecognised field(s): {', '.join(sorted(unknown))}")
    cleaned: dict[str, float] = {}
    for key, (low, high) in fields.items():
        if key in payload and payload[key] is not None:
            cleaned[key] = _number(payload[key], f"{factor}.{key}", low, high)
    if not cleaned:
        raise _bad(f"'{factor}' had no usable fields; expected one of {sorted(fields)}")
    return cleaned


@action("lifestyle.sync")
def handle_lifestyle_sync(body: dict, principal: Principal, session: Session) -> dict[str, Any]:
    """Any subset of smoking/alcohol/nutrition, each entirely optional — one
    onboarding screen can send just the factor it just asked about. Within a
    factor, a field left out keeps whatever is already stored for it (see
    LifestyleRepository.set_factor's merge behaviour) — resending `smoking`
    with only `years_since_quit` does not blank `years_active`.

    An explicit 0 is a real answer ("never smoked" / "never drinks") and is
    stored as such — it is not the same as leaving the factor out of the
    request entirely.
    """
    requested = {factor: body[factor] for factor in KNOWN_FACTORS if factor in body}
    if not requested:
        raise _bad(f"send at least one of: {', '.join(KNOWN_FACTORS)}")

    # Validate everything before writing anything.
    validated = {factor: _validate_factor(factor, payload) for factor, payload in requested.items()}

    user_id = principal.user_id
    UserRepository(session).upsert(user_id)
    repo = LifestyleRepository(session, user_id)

    written: dict[str, dict[str, float]] = {}
    for factor, cleaned in validated.items():
        repo.set_factor(factor, cleaned, source="app", confidence=1.0)
        written[factor] = cleaned

    return {"action": "lifestyle.sync", "written": written}
