"""Actions behind the app's account, reminder and restaurant-search screens.

Registered on import by `apps.api.actions` (which owns the registry). Kept in
their own module so that file does not keep growing; the handlers follow the
same contract: parsed body, principal, session in; JSON-serialisable dict out.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Optional

from fastapi import HTTPException
from sqlalchemy import text as sql_text
from sqlalchemy.orm import Session

from apps.api.actions import _parse_bool, action
from apps.api.security import Principal
from packages.account import formats
from packages.account.deletion import delete_user_data, remove_files
from packages.auth.email_change import EmailChangeService
from packages.auth.password_reset import PasswordResetService, ResetError
from packages.config import get_settings
from packages.domain.enums import JobType
from packages.connectors.openfacts import OpenFactsConnector
from packages.restaurant import places
from packages.storage.repositories import feedback
from packages.storage.repositories.jobs import JobRepository
from packages.storage.repositories.products import ProductRepository
from packages.storage.repositories.reminders import (
    CATEGORIES,
    ReminderError,
    ReminderNotFound,
    ReminderRepository,
)
from packages.storage.repositories.users import UserRepository

logger = logging.getLogger(__name__)

# How recently the user must have typed their password for account deletion.
# The app re-authenticates immediately before calling, so this is generous.
REAUTH_MAX_AGE_SECONDS = 300


# --------------------------------------------------------------------------
# forgot password (unauthenticated — see PUBLIC_ACTIONS in main.py)
# --------------------------------------------------------------------------


def _reset_failure(session: Session, exc: ResetError) -> HTTPException:
    """Turn a reset failure into an HTTP error *without losing its side effects*.

    The request session rolls back on any exception, which would silently undo
    the wrong-attempt counter and let an attacker guess forever. Commit first.
    """
    session.commit()
    headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else None
    return HTTPException(status_code=exc.status, detail=exc.message, headers=headers)


@action("auth.password_reset.request")
def handle_password_reset_request(body: dict, principal: Principal, session: Session) -> dict[str, Any]:
    """Email a 5-digit code. The response is identical whether or not the
    address has an account."""
    try:
        result = PasswordResetService(session).request_code(body.get("email"))
    except ResetError as exc:
        raise _reset_failure(session, exc) from exc
    return {"action": "auth.password_reset.request", **result}


@action("auth.password_reset.resend")
def handle_password_reset_resend(body: dict, principal: Principal, session: Session) -> dict[str, Any]:
    """Same as `request`: issues a fresh code and invalidates the previous one."""
    result = handle_password_reset_request(body, principal, session)
    result["action"] = "auth.password_reset.resend"
    return result


@action("auth.password_reset.verify")
def handle_password_reset_verify(body: dict, principal: Principal, session: Session) -> dict[str, Any]:
    try:
        result = PasswordResetService(session).verify_code(body.get("email"), body.get("otp"))
    except ResetError as exc:
        raise _reset_failure(session, exc) from exc
    return {"action": "auth.password_reset.verify", **result}


@action("auth.password_reset.confirm")
def handle_password_reset_confirm(body: dict, principal: Principal, session: Session) -> dict[str, Any]:
    try:
        result = PasswordResetService(session).reset_password(
            body.get("reset_token"), body.get("new_password")
        )
    except ResetError as exc:
        raise _reset_failure(session, exc) from exc
    return {"action": "auth.password_reset.confirm", **result}


# --------------------------------------------------------------------------
# account deletion
# --------------------------------------------------------------------------


# --------------------------------------------------------------------------
# change email (authenticated; email/password accounts only)
# --------------------------------------------------------------------------


@action("auth.email_change.request")
def handle_email_change_request(body: dict, principal: Principal, session: Session) -> dict[str, Any]:
    """Email a 5-digit code to `new_email`. Also the "resend" call."""
    try:
        result = EmailChangeService(session).request_code(principal.user_id, body.get("new_email"))
    except ResetError as exc:
        raise _reset_failure(session, exc) from exc
    return {"action": "auth.email_change.request", **result}


@action("auth.email_change.resend")
def handle_email_change_resend(body: dict, principal: Principal, session: Session) -> dict[str, Any]:
    result = handle_email_change_request(body, principal, session)
    result["action"] = "auth.email_change.resend"
    return result


@action("auth.email_change.confirm")
def handle_email_change_confirm(body: dict, principal: Principal, session: Session) -> dict[str, Any]:
    """Check the code, then change the email in Firebase and in our database."""
    try:
        result = EmailChangeService(session).confirm(
            principal.user_id, body.get("new_email"), body.get("otp")
        )
    except ResetError as exc:
        raise _reset_failure(session, exc) from exc
    return {"action": "auth.email_change.confirm", **result}


# --------------------------------------------------------------------------
# thumbs up / down on a chat reply
# --------------------------------------------------------------------------


@action("chat.feedback")
def handle_chat_feedback(body: dict, principal: Principal, session: Session) -> dict[str, Any]:
    """Save, replace or (rating "none") remove the caller's rating of a reply."""
    turn_id = body.get("turn_id")
    if not isinstance(turn_id, str) or not turn_id.strip():
        raise HTTPException(status_code=400, detail="turn_id is required")
    turn_id = turn_id.strip().removesuffix(":a")
    if len(turn_id) > 62:
        raise HTTPException(status_code=400, detail="turn_id is not valid")

    rating = str(body.get("rating") or "").strip().lower()
    if rating not in (*feedback.RATINGS, "none"):
        raise HTTPException(status_code=400, detail="rating must be 'up', 'down' or 'none'")

    reason_code = str(body.get("reason_code") or "").strip().lower() or None
    reason = body.get("reason")
    if reason is not None and not isinstance(reason, str):
        raise HTTPException(status_code=400, detail="reason must be a string")
    reason = (reason or "").strip() or None
    if reason and len(reason) > feedback.REASON_MAX:
        raise HTTPException(
            status_code=400, detail=f"reason must be at most {feedback.REASON_MAX} characters"
        )
    if rating == "none":
        reason_code = reason = None
    elif reason_code and reason_code not in feedback.REASON_CODES[rating]:
        allowed = ", ".join(feedback.REASON_CODES[rating])
        raise HTTPException(status_code=400, detail=f"reason_code for '{rating}' must be one of: {allowed}")

    repo = feedback.FeedbackRepository(session)
    exchange = repo.exchange(turn_id, principal.user_id)
    if exchange is None:
        raise HTTPException(status_code=404, detail="chat reply not found")

    if rating == "none":
        repo.remove(turn_id, principal.user_id)
    else:
        repo.save(turn_id, principal.user_id, exchange, rating, reason_code, reason)

    return {
        "action": "chat.feedback",
        "saved": True,
        "turn_id": turn_id,
        "rating": rating,
        "reason_code": reason_code,
        "reason": reason,
    }


@action("auth.delete_account")
def handle_delete_account(body: dict, principal: Principal, session: Session) -> dict[str, Any]:
    """Permanently delete the caller's account and all of its data.

    The app re-authenticates with Firebase first and sends the resulting fresh
    `firebase_id_token`. Idempotent: repeating the call after success (or after
    a partial failure) completes whatever is left and returns `deleted: true`.
    """
    token = body.get("firebase_id_token")
    if not isinstance(token, str) or not token.strip():
        raise HTTPException(status_code=400, detail="firebase_id_token is required")

    from packages.auth.firebase import delete_user, verify_id_token

    try:
        identity = verify_id_token(token.strip())
    except Exception as exc:
        logger.info("account deletion: token rejected: %s", exc)
        raise HTTPException(status_code=401, detail="re-authentication failed") from exc

    if identity.auth_time is None or time.time() - identity.auth_time > REAUTH_MAX_AGE_SECONDS:
        raise HTTPException(status_code=401, detail="recent sign-in required: re-authenticate and retry")

    # The token must belong to the account being deleted. If the local account
    # is already gone (a retry), there is nothing to compare and nothing left to
    # protect locally; the token alone authorises removing its own Firebase user.
    user = UserRepository(session).get(principal.user_id)
    if user is not None and user.get("external_id") != identity.uid:
        raise HTTPException(status_code=403, detail="this sign-in does not belong to the signed-in account")

    removed, files = delete_user_data(session, principal.user_id)
    # Commit before touching Firebase: if the Firebase call fails, the local
    # erasure must stand and the retry must be able to finish the job.
    session.commit()
    remove_files(files)

    try:
        firebase_deleted = delete_user(identity.uid)
    except Exception as exc:
        logger.exception("firebase user deletion failed for uid %s", identity.uid)
        raise HTTPException(
            status_code=502,
            detail="your data was deleted but removing the sign-in account failed; retry to finish",
        ) from exc

    return {
        "action": "auth.delete_account",
        "deleted": True,
        "firebase_deleted": firebase_deleted,
        "removed": removed,
    }


# --------------------------------------------------------------------------
# data export
# --------------------------------------------------------------------------


@action("export.request")
def handle_export_request(body: dict, principal: Principal, session: Session) -> dict[str, Any]:
    """Start (or rejoin) a health-data export.

    Poll `job_status` with the returned `job_id`. While running, `job.result`
    carries `{stage, progress}`; on success it carries `download_url`,
    `expires_at`, `size_bytes` and `emailed`.
    """
    try:
        export_format = formats.get_format(body.get("format"))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if export_format.name == "pdf" and not formats.pdf_available():
        raise HTTPException(status_code=503, detail="PDF export is not available on this server")

    UserRepository(session).upsert(principal.user_id, locale=body.get("locale") or "en")

    # Rejoin an export of the same format that is still fresh, unless the caller
    # asks for a new one (`force`). Jobs created before formats existed have no
    # `format` in their payload and are JSON. A finished job is only reused if
    # its link is the current root-path form (`?export_token=`): earlier builds
    # stored `/export/download?token=` links, which this host cannot serve, and
    # reusing one would hand the app a link that always fails.
    existing = None
    if not _parse_bool(body.get("force")):
        existing = session.execute(
            sql_text(
                "SELECT job_id, status FROM job "
                "WHERE user_id = :uid AND job_type = :jt "
                "  AND status IN ('queued', 'running', 'succeeded') "
                "  AND created_at > UTC_TIMESTAMP(3) - INTERVAL :hrs HOUR "
                "  AND COALESCE(JSON_UNQUOTE(JSON_EXTRACT(payload, '$.format')), 'json') = :fmt "
                "  AND (status <> 'succeeded' OR result LIKE '%export_token=%') "
                "ORDER BY created_at DESC LIMIT 1"
            ),
            {
                "uid": principal.user_id,
                "jt": JobType.DATA_EXPORT.value,
                "hrs": get_settings().export.link_ttl_hours,
                "fmt": export_format.name,
            },
        ).first()
    if existing:
        job_id, status = existing[0], existing[1]
    else:
        job_id = JobRepository(session).enqueue(
            job_type=JobType.DATA_EXPORT,
            payload={"format": export_format.name},
            user_id=principal.user_id,
            priority=150,
        )
        status = "queued"

    return {
        "action": "export.request",
        "job_id": job_id,
        "status": status,
        "format": export_format.name,
        "poll_action": "job_status",
    }


# --------------------------------------------------------------------------
# product search
# --------------------------------------------------------------------------

_PRODUCT_TYPES = {"food": ["off"], "cosmetic": ["obf"]}


def _product_result(
    *,
    barcode: str,
    name: str,
    brand: Any,
    quantity: Any,
    image_url: Any,
    category: Any,
    product_class: Any,
    source: str,
    has_ingredients: Optional[bool],
) -> dict[str, Any]:
    return {
        "barcode": barcode,
        "name": name,
        "brand": brand or None,
        "quantity": quantity or None,
        "image_url": image_url or None,
        "category": category or None,
        "product_class": product_class or None,
        "source": source,
        "has_ingredients": has_ingredients,
    }


@action("product.search")
def handle_product_search(body: dict, principal: Principal, session: Session) -> dict[str, Any]:
    """Find a product by name. Products we already know come first, then Open
    Food Facts / Open Beauty Facts. To analyse a result, call `scan` with its
    `barcode` and no photo."""
    from packages.product import barcode as barcode_mod

    query = " ".join(str(body.get("query") or "").split())
    if len(query) < 2:
        raise HTTPException(status_code=400, detail="query must be at least 2 characters")
    if len(query) > 100:
        raise HTTPException(status_code=400, detail="query must be at most 100 characters")

    try:
        limit = max(1, min(20, int(body.get("limit") or 10)))
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="limit must be an integer") from exc

    product_type = body.get("product_type")
    if product_type is not None and str(product_type).lower() not in _PRODUCT_TYPES:
        raise HTTPException(status_code=400, detail="product_type must be 'food' or 'cosmetic'")
    product_type = str(product_type).lower() if product_type else None

    results: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(item: dict[str, Any]) -> None:
        key = barcode_mod.to_gtin14(item["barcode"]) or item["barcode"]
        if key not in seen and len(results) < limit:
            seen.add(key)
            results.append(item)

    for row in ProductRepository(session).search_local(query, limit):
        if product_type and row.get("product_class") != product_type:
            continue
        if not str(row["barcode"]).isdigit():
            continue
        add(
            _product_result(
                barcode=str(row["barcode"]), name=row["name"], brand=row.get("brand"),
                quantity=row.get("quantity"), image_url=row.get("image_url"),
                category=row.get("category"), product_class=row.get("product_class"),
                source="local", has_ingredients=bool((row.get("ingredients_text") or "").strip()),
            )
        )

    # Only go upstream when our own table did not already fill the page: it is
    # the slow, rate-limited part.
    remote_available: Optional[bool] = None
    if len(results) < limit:
        records, remote_available = OpenFactsConnector().search(
            query, limit=limit, sources=_PRODUCT_TYPES.get(product_type) if product_type else None
        )
        for record in records:
            add(
                _product_result(
                    barcode=record.barcode, name=record.name or "", brand=record.brand,
                    quantity=record.quantity, image_url=record.image_url, category=record.category,
                    product_class=record.product_class, source=record.source or "off",
                    has_ingredients=record.has_ingredients if record.ingredients_known else None,
                )
            )

    # Nothing found *and* upstream unreachable is not "no such product".
    if not results and remote_available is False:
        raise HTTPException(status_code=503, detail="product search is currently unavailable")

    return {
        "action": "product.search",
        "query": query,
        "products": results,
        "remote_available": remote_available,
    }


# --------------------------------------------------------------------------
# restaurant place search
# --------------------------------------------------------------------------


@action("places.search")
def handle_places_search(body: dict, principal: Principal, session: Session) -> dict[str, Any]:
    """Type-ahead restaurant search. The chosen `place_id` goes into `scan`."""
    query = str(body.get("query") or "").strip()
    if len(query) < 2:
        raise HTTPException(status_code=400, detail="query must be at least 2 characters")

    near = None
    if body.get("lat") is not None and body.get("lng") is not None:
        try:
            lat, lng = float(body["lat"]), float(body["lng"])
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail="lat and lng must be numbers") from exc
        if not (-90 <= lat <= 90 and -180 <= lng <= 180):
            raise HTTPException(status_code=400, detail="lat/lng out of range")
        near = (lat, lng)

    try:
        limit = max(1, min(10, int(body.get("limit") or 5)))
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="limit must be an integer") from exc

    try:
        found = places.search(
            query,
            session_token=str(body["session_token"])[:64] if body.get("session_token") else None,
            near=near,
            limit=limit,
        )
    except places.PlacesUnavailable as exc:
        logger.warning("place search unavailable: %s", exc)
        raise HTTPException(status_code=503, detail="place search is currently unavailable") from exc

    return {"action": "places.search", "query": query, "places": [p.to_dict() for p in found]}


# --------------------------------------------------------------------------
# reminders
# --------------------------------------------------------------------------


@action("reminders")
def handle_reminders(body: dict, principal: Principal, session: Session) -> dict[str, Any]:
    """CRUD for the six reminder categories. See ReminderRepository for the
    schedule semantics (`date` one-off, `days` weekly, neither daily)."""
    op = str(body.get("op") or "list").lower()
    UserRepository(session).upsert(principal.user_id, locale=body.get("locale") or "en")
    repo = ReminderRepository(session, principal.user_id)

    try:
        if op == "list":
            category = body.get("category")
            if category is not None and str(category).lower() not in CATEGORIES:
                raise ReminderError(f"category must be one of: {', '.join(CATEGORIES)}")
            return {
                "action": "reminders",
                "reminders": repo.list(str(category).lower() if category else None),
            }

        if op == "create":
            return {"action": "reminders", "reminder": repo.create(body)}

        reminder_id = body.get("id")
        if not isinstance(reminder_id, str) or not reminder_id:
            raise ReminderError("id is required")

        if op == "update":
            return {"action": "reminders", "reminder": repo.update(reminder_id, body)}

        if op == "delete":
            # Deleting something already gone is not an error: the app's goal
            # (the reminder not existing) is met either way.
            return {"action": "reminders", "deleted": repo.delete(reminder_id), "id": reminder_id}
    except ReminderNotFound as exc:
        raise HTTPException(status_code=404, detail="reminder not found") from exc
    except ReminderError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    raise HTTPException(status_code=400, detail="op must be list, create, update or delete")
