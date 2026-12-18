"""lifestyle.sync: the app's own, and now ONLY, write path for the 3
self-reported lifestyle factors (smoking, alcohol, nutrition) that feed the
biological-age calculator's lifestyle layer. The chatbot can read this data
back (`get_lifestyle_factors`, packages/tools/health_tools.py) but can no
longer write it — its old `save_lifestyle_factor` tool was removed
(docs/chatbot_data_access.md Part 4, item A) because a chat-driven write
here could go stale on the app's side with no way for the app to know.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from apps.api.actions import action
from apps.api.security import Principal
from apps.api.sleep_actions import _bad
from packages.storage.repositories.lifestyle import (
    KNOWN_FACTORS,
    LifestyleRepository,
    validate_factor_payload,
)
from packages.storage.repositories.users import UserRepository


def _validate_factor(factor: str, payload: Any) -> dict[str, float]:
    cleaned, error = validate_factor_payload(factor, payload)
    if error:
        raise _bad(error)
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
