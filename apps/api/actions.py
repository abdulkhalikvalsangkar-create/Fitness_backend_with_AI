"""Action handlers behind the single endpoint.

One HTTP route, several actions. Each handler takes the parsed body, the
principal and a session, and returns a JSON-serialisable dict. Nothing here
holds business logic — it adapts the envelope to the packages that do.
"""

from __future__ import annotations

import logging
import time
from datetime import date, datetime, timedelta
from typing import Any, Callable, Optional

from fastapi import HTTPException
from sqlalchemy import text as sql_text
from sqlalchemy.orm import Session

from apps.api.security import Principal, authenticate, require_admin
from packages.auth.service import AuthService, AuthServiceError
from packages.cache import CacheService
from packages.config import get_settings
from packages.domain.auth import FirebaseExchangeRequest, LogoutRequest, RefreshRequest
from packages.domain.enums import ConsentScope, JobType
from packages.domain.models import Attachment
from packages.health import build_dashboard, build_history
from packages.orchestrator import new_state, run_turn, total_latency_ms
from packages.product.summary import product_summary
from packages.storage.db import session_scope
from packages.storage.repositories.cache import CacheRepository
from packages.storage.repositories.conversation import ConversationRepository
from packages.storage.repositories.faq import FaqRepository
from packages.storage.repositories.feedback import asked
from packages.storage.repositories.health import HealthRepository
from packages.storage.repositories.jobs import JobRepository
from packages.storage.repositories.lifestyle import LifestyleRepository
from packages.storage.repositories.users import UserRepository

logger = logging.getLogger(__name__)

Handler = Callable[[dict, Principal, Session], dict[str, Any]]
_actions: dict[str, Handler] = {}


def _auth_error(exc: AuthServiceError) -> HTTPException:
    return HTTPException(status_code=401, detail=str(exc), headers={"WWW-Authenticate": "Bearer"})


def _auth_payload(body: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in body.items() if key != "action"}


def _answer_source(state: Any) -> str:
    """Identify the final answer producer, including FAQ fall-throughs."""
    payload = state.payload
    if payload is None:
        return "unknown"

    if any(block.type.value == "faq_answer" for block in payload.blocks):
        return "faq"

    llm_block_ids = {"personal_1", "research_1", "explain_1"}
    if any(block.block_id in llm_block_ids for block in payload.blocks):
        return "llm"

    return "system"


def action(name: str) -> Callable[[Handler], Handler]:
    def decorator(func: Handler) -> Handler:
        _actions[name] = func
        return func

    return decorator


def get_action(name: str) -> Optional[Handler]:
    return _actions.get(name)


def action_names() -> list[str]:
    return sorted(_actions)


def _parse_date(value: Any, field: str) -> date:
    if isinstance(value, date):
        return value
    try:
        return datetime.fromisoformat(str(value)).date()
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"{field}: expected ISO date") from exc


def _parse_datetime(value: Any, field: str) -> datetime:
    """Parse a full timestamp for a DATETIME column.

    `activity_session.started_at` is DATETIME(3) NOT NULL. Passed through
    unparsed, a client's ISO-8601 string (`...T...Z`) hits MySQL's implicit
    string->DATETIME conversion, which does not accept the 'T' separator or a
    'Z' suffix and fails with an opaque SQL error the caller sees only as a
    500. Parsing here turns a bad/missing timestamp into a clear 400 instead,
    and strips tzinfo so the naive value stored is the correct UTC wall time
    rather than pymysql silently dropping the offset.
    """
    if isinstance(value, datetime):
        return value.replace(tzinfo=None) if value.tzinfo else value
    text_value = str(value)
    if text_value.endswith("Z"):
        text_value = text_value[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text_value)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"{field}: expected ISO datetime") from exc
    return parsed.replace(tzinfo=None) if parsed.tzinfo else parsed


def _parse_bool(value: Any) -> bool:
    """Parse a boolean from JSON bool, string ('true'/'false'), or int (0/1).

    Multipart form fields always arrive as strings, so `bool('false')` would
    incorrectly give `True` in plain Python.  This helper does the right thing.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y", "on"}
    return False


def _to_json_safe(value: Any, _depth: int = 0) -> Any:
    """Recursively coerce numpy/pandas scalars and containers into plain Python.

    The biological-age calculator returns a nested dict whose leaves are
    ``numpy.float64``, ``numpy.ndarray`` or ``pandas.Timestamp`` — none of
    which the default ``json.dumps`` encoder understands.  Running this
    function on the result before handing it to ``JSONResponse`` turns every
    leaf into a type the stdlib encoder knows about.
    """
    if _depth > 12:
        return None

    if value is None:
        return None

    if isinstance(value, bool):
        return value

    # --- numpy scalars -------------------------------------------------------
    try:
        import numpy as _np

        if isinstance(value, _np.floating):
            return float(value)
        if isinstance(value, _np.integer):
            return int(value)
        if isinstance(value, _np.bool_):
            return bool(value)
        if isinstance(value, _np.ndarray):
            return [_to_json_safe(v, _depth + 1) for v in value.tolist()]
    except Exception:
        pass

    # --- pandas / datetime-like ---------------------------------------------
    try:
        import pandas as _pd

        if isinstance(value, (_pd.Timestamp, _pd.NaTType)):
            if _pd.isna(value):
                return None
            return value.isoformat()
    except Exception:
        pass

    if isinstance(value, (datetime, date)):
        return value.isoformat()

    # --- containers ---------------------------------------------------------
    if isinstance(value, dict):
        return {str(k): _to_json_safe(v, _depth + 1) for k, v in value.items()}

    if isinstance(value, (list, tuple, set)):
        return [_to_json_safe(v, _depth + 1) for v in value]

    # --- native safe types --------------------------------------------------
    if isinstance(value, (int, float, str)):
        return value

    # --- anything else: drop callables, stringify the rest -----------------
    if callable(value):
        return None
    try:
        return str(value)
    except Exception:
        return None


# --------------------------------------------------------------------------
# authentication actions — dispatched by the same POST / envelope
# --------------------------------------------------------------------------


@action("auth.firebase_exchange")
def handle_firebase_exchange(body: dict, principal: Principal, session: Session) -> dict[str, Any]:
    try:
        request = FirebaseExchangeRequest.model_validate(_auth_payload(body))
        result = AuthService(session).exchange_firebase_token(
            request.firebase_id_token,
            device_id=request.device_id,
            device_name=request.device_name,
            platform=request.platform,
            app_version=request.app_version,
        )
    except AuthServiceError as exc:
        raise _auth_error(exc) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"invalid authentication request: {exc}") from exc
    return {"action": "auth.firebase_exchange", **result.model_dump(mode="json")}


@action("auth.refresh")
def handle_auth_refresh(body: dict, principal: Principal, session: Session) -> dict[str, Any]:
    try:
        request = RefreshRequest.model_validate(_auth_payload(body))
        result = AuthService(session).refresh(request.refresh_token, request.device_id)
    except AuthServiceError as exc:
        raise _auth_error(exc) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"invalid refresh request: {exc}") from exc
    return {"action": "auth.refresh", **result.model_dump(mode="json")}


@action("auth.logout")
def handle_auth_logout(body: dict, principal: Principal, session: Session) -> dict[str, Any]:
    try:
        request = LogoutRequest.model_validate(_auth_payload(body))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"invalid logout request: {exc}") from exc
    service = AuthService(session)
    revoked = service.logout_all(principal.user_id) if request.all_devices else int(
        service.logout(principal.user_id, request.refresh_token)
    )
    return {"action": "auth.logout", "revoked": revoked}


@action("auth.logout_all")
def handle_auth_logout_all(body: dict, principal: Principal, session: Session) -> dict[str, Any]:
    return {"action": "auth.logout_all", "revoked": AuthService(session).logout_all(principal.user_id)}


# --------------------------------------------------------------------------
# chat — the default action
# --------------------------------------------------------------------------


@action("chat")
def handle_chat(body: dict, principal: Principal, session: Session) -> dict[str, Any]:
    # Accept the legacy shape too: the old client sent {messages:[...], context:{...}}.
    # arch.md 15 phase 1 keeps that path accepted-but-ignored until traffic moves.
    message = body.get("message")
    if message is None:
        legacy = body.get("messages") or []
        if legacy and isinstance(legacy, list):
            last = legacy[-1]
            if isinstance(last, dict):
                message = last.get("content")
    if message is None:
        message = ""

    if not isinstance(message, str):
        raise HTTPException(status_code=400, detail="message must be a string")
    if len(message) > 8000:
        raise HTTPException(status_code=400, detail="message too long (max 8000 chars)")

    settings = get_settings()
    raw_attachments = body.get("attachments") or []
    if len(raw_attachments) > settings.storage.max_attachments:
        raise HTTPException(
            status_code=400,
            detail=f"too many attachments (max {settings.storage.max_attachments})",
        )

    raw_attachments = _materialise_attachments(raw_attachments, principal, session)
    scan_type = body.get("scan_type")

    # An attachment referenced here — including one from an earlier `upload`
    # call in the same session — is read as text context if OCR already ran
    # on it, rather than handed to the scan/product pipeline: that pipeline
    # only runs for an explicit scan_type (set by the `scan` action). An
    # attachment with no extracted text (nothing OCR could read, or OCR still
    # pending) is left in place, unused by the non-product routes.
    if raw_attachments and not scan_type:
        from packages.storage.blobs import BlobStore as _BlobStore

        blob_store = _BlobStore(session)
        remaining: list[Any] = []
        doc_texts: list[str] = []
        for item in raw_attachments:
            attachment_id = (item or {}).get("attachment_id") if isinstance(item, dict) else None
            extracted = blob_store.get_extracted_text(attachment_id, principal.user_id) if attachment_id else None
            if not extracted and attachment_id:
                extracted, unreadable = _read_document_now(blob_store, attachment_id, principal, session)
                if unreadable:
                    # A document the user asked about that cannot be read must
                    # not fall through to small talk.
                    raise HTTPException(status_code=422, detail=unreadable)
            if extracted:
                doc_texts.append(extracted)
            else:
                remaining.append(item)

        if doc_texts:
            joined = "\n\n---\n\n".join(doc_texts)
            message = f"User uploaded document text:\n{joined}\n\nQuestion: {message}"
        raw_attachments = remaining

    attachments: list[Attachment] = []
    for item in raw_attachments:
        if not isinstance(item, dict):
            continue
        try:
            attachments.append(Attachment.model_validate(item))
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"invalid attachment: {exc}") from exc

    state = new_state(
        user_id=principal.user_id,
        message=message,
        session_id=body.get("session_id"),
        attachments=attachments,
        locale=body.get("locale") or "en",
        jurisdiction=body.get("jurisdiction") or "IN",
        client_version=body.get("client_version"),
        scan_type=scan_type,
        client_hints=body.get("client_hints") or {},
    )

    state = run_turn(state, session)
    payload = state.payload
    if payload is None:
        raise HTTPException(status_code=500, detail="no payload produced")

    pending_jobs: list[str] = []
    seen_pending: set[str] = set()
    for block in payload.blocks:
        if not block.data:
            continue
        for raw_job_id in block.data.get("job_ids") or []:
            job_id = str(raw_job_id)
            if job_id not in seen_pending:
                seen_pending.add(job_id)
                pending_jobs.append(job_id)

    response: dict[str, Any] = {
        "action": "chat",
        "turn_id": state.request.turn_id,
        "session_id": state.request.session_id,
        "message": payload.rendered_text(),
        "payload": payload.model_dump(mode="json", exclude={"route_debug"}),
        "route": {
            "label": str(state.route.label.value) if state.route else None,
            "confidence": state.route.confidence if state.route else 0.0,
            "stage": str(state.route.stage.value) if state.route else None,
        },
        "source": _answer_source(state),
        "cache": str(state.telemetry.cache_status.value),
        "pending_jobs": pending_jobs,
        "latency_ms": total_latency_ms(state),
    }

    analysis = getattr(state.candidates, "analyzer_result", None)
    if analysis is not None:
        response.update(product_summary(analysis))

    # route_debug is internal (arch.md 10); it ships only when the caller is an
    # admin and asked for it.
    if body.get("debug") and principal.is_admin:
        response["route_debug"] = payload.route_debug
        response["timings"] = [t.model_dump(mode="json") for t in state.telemetry.node_timings]

    return response


# --------------------------------------------------------------------------
# jobs
# --------------------------------------------------------------------------


@action("job_status")
def handle_job_status(body: dict, principal: Principal, session: Session) -> dict[str, Any]:
    repo = JobRepository(session)
    job_id = body.get("job_id")

    if job_id:
        job = repo.get(str(job_id), user_id=principal.user_id)
        if job is None:
            raise HTTPException(status_code=404, detail="job not found")
        return {"action": "job_status", "job": job.model_dump(mode="json")}

    jobs = repo.list_for_user(principal.user_id, limit=int(body.get("limit") or 20))
    return {"action": "job_status", "jobs": [j.model_dump(mode="json") for j in jobs]}


@action("job_enqueue")
def handle_job_enqueue(body: dict, principal: Principal, session: Session) -> dict[str, Any]:
    raw_type = body.get("job_type")
    try:
        job_type = JobType(str(raw_type))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"unknown job_type '{raw_type}'") from exc

    # Only jobs a user may legitimately trigger for themselves. ETL and
    # maintenance types are operator-only.
    if job_type in (JobType.ETL_CHEMICAL_KB,) and not principal.is_admin:
        raise HTTPException(status_code=403, detail="admin scope required for this job type")

    job_id = JobRepository(session).enqueue(
        job_type=job_type,
        payload=body.get("payload") or {},
        user_id=principal.user_id,
        priority=int(body.get("priority") or 100),
        idempotency_key=body.get("idempotency_key"),
    )
    return {"action": "job_enqueue", "job_id": job_id, "status": "queued"}


# --------------------------------------------------------------------------
# sync — the data plane that replaces csv_health_data in the payload
# --------------------------------------------------------------------------

# Field names `sync` understands per section. Anything else is reported back
# in `ignored`, so a misspelt name (`weight` for `weight_kg`) is visible to the
# app instead of silently leaving the column empty.
_SYNC_KEYS = {
    "metrics": {"metric", "measured_on", "value", "unit", "source"},
    "activities": {
        "activity_type", "started_at", "duration_min", "distance_m", "calories", "load", "source",
    },
}


def _sync_number(value: Any, field: str) -> Any:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise HTTPException(status_code=400, detail=f"{field} must be a number or null")
    return value


def _note_ignored(ignored: dict[str, list[str]], section: str, item: dict, known: Any) -> None:
    for key in item:
        if key not in known and key not in ignored.setdefault(section, []):
            ignored[section].append(key)


@action("sync")
def handle_sync(body: dict, principal: Principal, session: Session) -> dict[str, Any]:
    """arch.md 3: the app writes health data here instead of shipping the whole
    dataset on every chat turn."""
    user_id = principal.user_id
    users = UserRepository(session)
    users.upsert(user_id, locale=body.get("locale") or "en")

    from packages.storage.repositories.health import (
        MEDICAL_FIELDS,
        MEDICAL_NUMBER_FIELDS,
        NUTRITION_FIELDS,
        NUTRITION_SYNC_FIELDS,
    )

    written: dict[str, int] = {}
    ignored: dict[str, list[str]] = {}
    health = HealthRepository(session, user_id)

    # Validate the sections with free-form numbers before writing anything.
    medical = body.get("medical")
    if isinstance(medical, dict):
        medical_date = _parse_date(medical.get("report_date"), "medical.report_date")
        for key in MEDICAL_NUMBER_FIELDS:
            if key in medical:
                _sync_number(medical[key], f"medical.{key}")
    days = []
    for index, day in enumerate(body.get("nutrition") or []):
        if not isinstance(day, dict):
            continue
        for key in NUTRITION_FIELDS:
            if key in day:
                _sync_number(day[key], f"nutrition[{index}].{key}")
        days.append((_parse_date(day.get("consumed_on"), "nutrition[].consumed_on"), day))

    from packages.health.limits import metric_problem, nutrition_problem, profile_problem

    problem = profile_problem(body["profile"]) if isinstance(body.get("profile"), dict) else None
    for index, metric in enumerate(body.get("metrics") or []):
        if problem:
            break
        if isinstance(metric, dict):
            problem = metric_problem(
                metric.get("metric"), metric.get("value"), metric.get("unit"), f"metrics[{index}]"
            )
    for index, day in enumerate(body.get("nutrition") or []):
        if problem:
            break
        if isinstance(day, dict):
            problem = nutrition_problem(day, f"nutrition[{index}]")
    if problem:
        raise HTTPException(status_code=400, detail=problem)

    profile = body.get("profile")
    if isinstance(profile, dict):
        if profile.get("fitness_level") is not None:
            profile = {**profile, "fitness_level": str(profile["fitness_level"]).strip().title()}
        users.upsert_profile(user_id, **profile)
        written["profile"] = 1
        if profile.get("weight_kg") is not None:
            health.set_current_weight(float(profile["weight_kg"]))
        _note_ignored(
            ignored, "profile", profile, users.PROFILE_FIELDS | users.PROFILE_JSON_FIELDS
        )

    for metric in body.get("metrics") or []:
        if not isinstance(metric, dict):
            continue
        _note_ignored(ignored, "metrics", metric, _SYNC_KEYS["metrics"])
        session.execute(
            sql_text(
                """
                INSERT INTO health_metric (user_id, metric, measured_on, value, unit, source)
                VALUES (:uid, :m, :d, :v, :u, :src)
                ON DUPLICATE KEY UPDATE value = VALUES(value), unit = VALUES(unit)
                """
            ),
            {
                "uid": user_id,
                "m": str(metric.get("metric"))[:64],
                "d": _parse_date(metric.get("measured_on"), "metrics[].measured_on"),
                "v": metric.get("value"),
                "u": metric.get("unit"),
                "src": metric.get("source"),
            },
        )
        written["metrics"] = written.get("metrics", 0) + 1

    for consumed_on, day in days:
        health.save_nutrition_day(consumed_on, day)
        _note_ignored(ignored, "nutrition", day, NUTRITION_SYNC_FIELDS | {"consumed_on"})
        written["nutrition"] = written.get("nutrition", 0) + 1

    for act in body.get("activities") or []:
        if not isinstance(act, dict):
            continue
        _note_ignored(ignored, "activities", act, _SYNC_KEYS["activities"])
        session.execute(
            sql_text(
                """
                INSERT INTO activity_session
                    (user_id, activity_type, started_at, duration_min, distance_m,
                     calories, load_score, source)
                VALUES (:uid, :t, :start, :dur, :dist, :cal, :load, :src)
                """
            ),
            {
                "uid": user_id,
                "t": str(act.get("activity_type") or "unknown")[:64],
                "start": _parse_datetime(act.get("started_at"), "activities[].started_at"),
                "dur": act.get("duration_min"),
                "dist": act.get("distance_m"),
                "cal": act.get("calories"),
                "load": act.get("load"),
                "src": act.get("source"),
            },
        )
        written["activities"] = written.get("activities", 0) + 1

    if isinstance(medical, dict):
        health.save_medical(medical_date, medical)
        _note_ignored(ignored, "medical", medical, set(MEDICAL_FIELDS) | {"report_date"})
        written["medical"] = 1

    if ignored:
        logger.warning("sync ignored unknown fields: %s", ignored)

    # arch.md 7.3 event-driven bust: new data invalidates this user's answers,
    # and the aggregates that feed the fingerprint get rebuilt off the request.
    CacheService(session).invalidate_user(user_id)
    job_id = JobRepository(session).enqueue(
        job_type=JobType.CONTEXT_AGGREGATE,
        payload={"user_id": user_id},
        user_id=user_id,
        priority=20,
        idempotency_key=f"agg:{user_id}",
    )

    return {"action": "sync", "written": written, "ignored": ignored, "aggregate_job_id": job_id}


@action("dashboard")
def handle_dashboard(body: dict, principal: Principal, session: Session) -> dict[str, Any]:
    """Return app-facing scores and the current body-fat measurement."""
    on = _parse_date(body.get("date"), "date") if body.get("date") else date.today()
    # One day of slack: just after midnight in India the app's date is already
    # tomorrow on a server that runs on UTC.
    if on > date.today() + timedelta(days=1):
        raise HTTPException(status_code=400, detail="date cannot be in the future")

    health = HealthRepository(session, principal.user_id)
    result = build_dashboard(
        on=on,
        metric_points=health.dashboard_metric_points(on),
        activity_days=health.dashboard_activity_days(on),
    )
    return {"action": "dashboard", **result}


MAX_HISTORY_DAYS = 90
MAX_INPUT_WEEKS = 52


@action("biological_age.inputs")
def handle_biological_age_inputs(body: dict, principal: Principal, session: Session) -> dict[str, Any]:
    """The 12 biological-age inputs as weekly averages (docs/biological_age_weekly_inputs.md)."""
    from packages.biological_age.weekly_inputs import load_weeks, refresh_recent_weeks

    weeks = body.get("weeks", 8)
    if isinstance(weeks, bool) or not isinstance(weeks, int) or not 1 <= weeks <= MAX_INPUT_WEEKS:
        raise HTTPException(status_code=400, detail=f"weeks must be a whole number from 1 to {MAX_INPUT_WEEKS}")
    refresh_recent_weeks(session, principal.user_id)  # the running week is always current
    return {"action": "biological_age.inputs", "weeks": load_weeks(session, principal.user_id, weeks)}


@action("dashboard.history")
def handle_dashboard_history(body: dict, principal: Principal, session: Session) -> dict[str, Any]:
    """Recovery, strain and sleep for a run of days in ONE call (the 30-day chart)."""
    on = _parse_date(body.get("date"), "date") if body.get("date") else date.today()
    if on > date.today() + timedelta(days=1):
        raise HTTPException(status_code=400, detail="date cannot be in the future")
    days = body.get("days", 30)
    if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= MAX_HISTORY_DAYS:
        raise HTTPException(status_code=400, detail=f"days must be a whole number from 1 to {MAX_HISTORY_DAYS}")

    health = HealthRepository(session, principal.user_id)
    history = build_history(
        on=on,
        days=days,
        metric_points=health.dashboard_metric_points(on, days=days + 1),
        activity_days=health.dashboard_activity_days(on, days=days + 1),
    )
    return {
        "action": "dashboard.history",
        "from": history[0]["date"],
        "to": history[-1]["date"],
        "history": history,
    }


# --------------------------------------------------------------------------
# consent, memory
# --------------------------------------------------------------------------


@action("upload")
def handle_upload(body: dict, principal: Principal, session: Session) -> dict[str, Any]:
    """Store attachments and return handles.

    Bytes enter here and nowhere else. The chat turn then carries handles, so a
    retry costs no re-upload.

    Two shapes arrive here. A multipart request has already been read into
    `{"bytes": ...}` items by the endpoint — that is the normal path for
    images. A JSON request carries `{"data": "https://..."}`, which is
    resolved through the fetch broker. Base64 is not accepted in either.
    """
    from packages.storage.blobs import BlobStore, decode_attachment_payload

    settings = get_settings()
    raw_items = body.get("attachments") or body.get("images") or []
    if isinstance(raw_items, str):
        raw_items = [raw_items]
    if not isinstance(raw_items, list) or not raw_items:
        raise HTTPException(status_code=400, detail="attachments must be a non-empty list")
    if len(raw_items) > settings.storage.max_attachments:
        raise HTTPException(
            status_code=400,
            detail=f"too many attachments (max {settings.storage.max_attachments})",
        )

    store = BlobStore(session)
    stored: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    for index, item in enumerate(raw_items):
        declared = item.get("mime_type") if isinstance(item, dict) else None
        extracted_text: Optional[str] = None
        document_response: Optional[str] = None
        extraction_status = "empty"
        extraction_error: Optional[str] = None

        try:
            if isinstance(item, dict) and isinstance(item.get("bytes"), (bytes, bytearray)):
                # Multipart part: already bytes, nothing to decode.
                raw, sniffed_mime = bytes(item["bytes"]), None
            else:
                payload = item.get("data") if isinstance(item, dict) else item
                raw, sniffed_mime = decode_attachment_payload(payload)
            blob = store.put(
                raw,
                user_id=principal.user_id,
                declared_mime=declared or sniffed_mime,
                kind="upload",
            )
            upload_started = time.perf_counter()

            try:
                from packages.product.documents import extract_document

                # A repeat upload of the same file reuses the text already kept
                # for it instead of reading it again.
                previous = store.get_extracted_text(blob.blob_id, principal.user_id) if blob.deduplicated else None
                extract_started = time.perf_counter()
                extraction = extract_document(raw, session) if not previous else None
                extract_ms = (time.perf_counter() - extract_started) * 1000
                if previous:
                    extracted_text = previous
                    extraction_status = "ok"
                elif extraction is not None:
                    extraction_status = extraction.status
                    extraction_error = extraction.error

                logger.info(
                    "upload: blob=%s bytes=%d dedup=%s extract=%.0fms status=%s error=%r chars=%d",
                    blob.blob_id,
                    len(raw),
                    blob.deduplicated,
                    extract_ms,
                    extraction_status,
                    extraction_error,
                    len(extracted_text or (extraction.text if extraction else "") or ""),
                )

                if extraction is not None and extraction.ok:
                    extracted_text = extraction.text

                    try:
                        from packages.chains.document_summary import DocumentSummaryChain

                        summarise_started = time.perf_counter()
                        summary = DocumentSummaryChain().summarise(extraction.text)
                        summarise_ms = (time.perf_counter() - summarise_started) * 1000
                        if summary is not None:
                            if summary.cleaned_text.strip():
                                extracted_text = summary.cleaned_text
                            document_response = summary.response or None
                        logger.info(
                            "upload: blob=%s summarise=%.0fms response=%r",
                            blob.blob_id,
                            summarise_ms,
                            (document_response or "")[:300],
                        )
                    except Exception:
                        logger.exception(
                            "document summary failed for uploaded blob %s", blob.blob_id
                        )

                    store.set_extracted_text(blob.blob_id, extracted_text)
            except Exception:
                logger.exception("ocr extraction failed for uploaded blob %s", blob.blob_id)
                extraction_status, extraction_error = "failed", "the document could not be processed"

            logger.info(
                "upload: blob=%s total=%.0fms",
                blob.blob_id,
                (time.perf_counter() - upload_started) * 1000,
            )
        except ValueError as exc:
            # One bad attachment must not sink the others.
            errors.append({"index": index, "error": str(exc)})
            continue

        stored.append(
            {
                "attachment_id": blob.blob_id,
                "mime_type": blob.mime_type,
                "size_bytes": blob.size_bytes,
                "sha256": blob.sha256,
                "deduplicated": blob.deduplicated,
                "extracted_text": extracted_text,
                "response": document_response,
                # Why `extracted_text` is null, so the app can say so instead of
                # guessing: "ok" | "empty" (nothing to read) | "failed" (see error).
                "extraction_status": extraction_status,
                "extraction_error": extraction_error,
            }
        )

    if not stored:
        raise HTTPException(
            status_code=400,
            detail=f"no attachment could be stored: {errors[0]['error'] if errors else 'unknown'}",
        )

    # Convenience for the common single-attachment case: the app can show this
    # directly without picking through per-attachment entries.
    top_response = next((s["response"] for s in stored if s.get("response")), None)

    return {"action": "upload", "attachments": stored, "errors": errors, "response": top_response}


def _read_document_now(
    blob_store: Any, attachment_id: str, principal: Principal, session: Session
) -> tuple[Optional[str], Optional[str]]:
    """Extract text for an attachment that was stored without any.

    Covers files uploaded before extraction worked. Returns (text, None) on
    success, (None, reason) for a PDF that cannot be read, and (None, None) for
    anything else (an image with no text is left to the normal routes).
    """
    from packages.product.documents import extract_document

    blob = blob_store.get(attachment_id, principal.user_id)
    if blob is None:
        return None, None
    try:
        raw = blob.read()
    except OSError:
        return None, None

    extraction = extract_document(raw, session)
    if extraction.ok:
        blob_store.set_extracted_text(attachment_id, extraction.text)
        return extraction.text, None
    if blob.mime_type == "application/pdf":
        return None, (
            "I couldn't read any text from this PDF"
            + (f": {extraction.error}" if extraction.error else "")
            + ". Try uploading a clearer copy or a photo of the pages."
        )
    return None, None


def _materialise_attachments(
    raw_attachments: list[Any], principal: Principal, session: Session
) -> list[Any]:
    """Turn raw bytes or URLs into stored handles.

    A multipart request delivers `{"bytes": ...}` items and a JSON request may
    deliver a URL string; the graph only ever works with `attachment_id`
    handles. Doing the conversion here means `chat` and `scan` accept exactly
    the same shapes — previously only `scan` did, so posting an image to
    `chat` failed validation with a raw pydantic error.
    """
    if not raw_attachments:
        return raw_attachments

    already_handles = all(
        isinstance(a, dict) and a.get("attachment_id") for a in raw_attachments
    )
    if already_handles:
        return raw_attachments

    uploaded = handle_upload({"attachments": raw_attachments}, principal, session)
    return [
        {"attachment_id": a["attachment_id"], "mime_type": a["mime_type"]}
        for a in uploaded["attachments"]
    ]


@action("scan")
def handle_scan(body: dict, principal: Principal, session: Session) -> dict[str, Any]:
    """Upload and analyse in one call — the mobile scan path.

    `chat` with attachments does the same thing through the graph; this exists
    because the scanner screen wants the structured analysis without a
    conversational turn wrapped around it.
    """
    scan_type = str(body.get("scan_type") or "product").lower()
    if scan_type not in {"product", "restaurant"}:
        raise HTTPException(
            status_code=400,
            detail="scan_type must be 'product' or 'restaurant'",
        )

    # A restaurant is identified by the place_id the app got from
    # `places.search`; it rides to the restaurant node as a client hint.
    client_hints = body.get("client_hints") if isinstance(body.get("client_hints"), dict) else {}
    if scan_type == "restaurant" and body.get("place_id"):
        client_hints = {**client_hints, "place_id": str(body["place_id"])[:256]}

    # `label_scan` is the follow-up to a "product not found" answer: the user is
    # photographing the label on purpose, so OCR is allowed even though the
    # photo may also show a barcode. What they typed rides along as a hint.
    if scan_type == "product" and _parse_bool(body.get("label_scan")):
        hint: dict[str, str] = {}
        for key, limit in (("barcode", 32), ("product_name", 255), ("brand", 191)):
            raw = body.get(key)
            if isinstance(raw, str) and raw.strip():
                hint[key] = raw.strip()[:limit]
        if "barcode" in hint and not (hint["barcode"].isdigit() and 6 <= len(hint["barcode"]) <= 14):
            raise HTTPException(status_code=400, detail="barcode must be 6 to 14 digits")
        client_hints = {**client_hints, "label_scan": True, "hint": hint}
    elif scan_type == "product" and not body.get("attachments") and body.get("barcode") is not None:
        # No photo, just a barcode — the user picked a product from
        # `product.search`. Analyse it straight from the product databases.
        barcode = str(body["barcode"]).strip()
        if not (barcode.isdigit() and 6 <= len(barcode) <= 14):
            raise HTTPException(status_code=400, detail="barcode must be 6 to 14 digits")
        client_hints = {**client_hints, "barcode_lookup": barcode}

    result = handle_chat(
        {
            **body,
            "action": "chat",
            "message": body.get("message") or "",
            "scan_type": scan_type,
            "client_hints": client_hints,
        },
        principal,
        session,
    )
    result = _complete_scan_jobs(result, principal, session)
    result["action"] = "scan"

    # Convenience fields — lifted out of payload.blocks so clients don't have
    # to walk the block list just to show "recommended / not recommended + why".
    try:
        blocks = (result.get("payload") or {}).get("blocks") or []
    except Exception:
        blocks = []
    verdict_data: Optional[dict] = None
    for block in blocks:
        if isinstance(block, dict) and block.get("block_id") == "verdict_1":
            verdict_data = block.get("data") or {}
            break
    result["product_found"] = verdict_data is not None
    if verdict_data:
        result["verdict"] = verdict_data.get("verdict")
        result["reason"] = verdict_data.get("reason")
        result["flag_count"] = verdict_data.get("flag_count")
        result["ingredient_count"] = verdict_data.get("ingredient_count")
        result["unresolved_count"] = verdict_data.get("unresolved_count")
    else:
        # Product-unidentified path: the single block is type product_unidentified
        # with `data.reason` (identification failure reason) — keep symmetry.
        for block in blocks:
            if (
                isinstance(block, dict)
                and block.get("type") == "product_unidentified"
                and isinstance(block.get("data"), dict)
            ):
                result["verdict"] = "unidentified"
                result["reason"] = str(block["data"].get("reason") or "unidentified")
                # What the app should offer next: for a barcode no database
                # knows, "photograph_ingredient_panel" — send the label back with
                # label_scan=true.
                result["next_action"] = block["data"].get("action")
                break
    return result


def _complete_scan_jobs(
    result: dict[str, Any], principal: Principal, session: Session
) -> dict[str, Any]:
    """Wait for scan parent jobs and replace provisional blocks with the result."""
    pending = [str(job_id) for job_id in result.get("pending_jobs") or []]
    if not pending:
        return result

    settings = get_settings().jobs
    # Publish the parent and child rows before a separate worker transaction
    # is allowed to claim them. The surrounding request scope remains usable.
    session.commit()
    deadline = time.monotonic() + max(1, settings.scan_wait_seconds)
    completed: list[dict[str, Any]] = []

    while pending and time.monotonic() < deadline:
        with session_scope() as poll_session:
            jobs = [
                JobRepository(poll_session).get(job_id, principal.user_id)
                for job_id in pending
            ]

        missing = [pending[index] for index, job in enumerate(jobs) if job is None]
        if missing:
            raise HTTPException(status_code=500, detail=f"scan jobs not found: {', '.join(missing)}")

        failed = [job for job in jobs if job.status.value == "failed"]
        if failed:
            detail = failed[0].error or f"scan job {failed[0].job_id} failed"
            raise HTTPException(status_code=502, detail=detail[:1000])

        pending = [
            job.job_id
            for job in jobs
            if job.status.value not in {"succeeded", "cancelled"}
        ]
        completed = [job.result or {} for job in jobs if job.status.value == "succeeded"]
        if pending:
            time.sleep(max(0.1, settings.scan_poll_seconds))

    if pending:
        raise HTTPException(
            status_code=504,
            detail={"error": "scan jobs did not finish before timeout", "job_ids": pending},
        )

    # A product scan parent returns authoritative structured blocks. Keep the
    # original response envelope and replace only its provisional scan data.
    if completed and isinstance(completed[0].get("blocks"), list):
        payload = dict(result.get("payload") or {})
        payload["blocks"] = completed[0]["blocks"]
        payload["source"] = "system"
        result["payload"] = payload
        result["message"] = "\n\n".join(
            str(block.get("text"))
            for block in completed[0]["blocks"]
            if isinstance(block, dict) and block.get("text")
        ).strip()
        # `blocks` is now in payload.blocks above, and `analysis` is the same
        # ingredients/hazards data again in a different shape — echoing both
        # back under scan_job_results too roughly doubled response size for
        # no reason. Restaurant jobs carry neither key (see docstring), so
        # this is a no-op for them — they still get their full result.
        completed = [
            {k: v for k, v in job.items() if k not in ("blocks", "analysis")}
            for job in completed
        ]
    result["pending_jobs"] = []
    result["scan_job_results"] = completed
    # The finished parent job re-ran the analysis with the researched
    # chemicals, so its identity/score supersede the provisional ones.
    if completed and "product" in completed[0]:
        for key in ("product", "identified_via", "score"):
            result[key] = completed[0].get(key)
    return result


@action("consent")
def handle_consent(body: dict, principal: Principal, session: Session) -> dict[str, Any]:
    users = UserRepository(session)

    # Every user-scoped table has a foreign key to app_user, and until now that
    # row was only created by the chat path and by `sync`. A freshly issued
    # token calling `consent` first — which is the natural onboarding order,
    # since consent should precede sending any data — failed on the foreign
    # key. Ensuring the row here makes consent-before-data work.
    users.upsert(
        principal.user_id,
        locale=body.get("locale") or "en",
        jurisdiction=body.get("jurisdiction") or "IN",
    )

    op = str(body.get("op") or "list")

    if op == "list":
        state = users.get_consent(principal.user_id)
        return {
            "action": "consent",
            "granted": [str(s.value) for s in state.granted_scopes],
            "available": [str(s.value) for s in ConsentScope],
        }

    raw_scopes = body.get("scopes") or []
    if isinstance(raw_scopes, str):
        raw_scopes = [raw_scopes]

    scopes: list[ConsentScope] = []
    for raw in raw_scopes:
        try:
            scopes.append(ConsentScope(str(raw)))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"unknown consent scope '{raw}'") from exc

    if op == "grant":
        for scope in scopes:
            users.grant(principal.user_id, scope)
    elif op == "revoke":
        for scope in scopes:
            users.revoke(principal.user_id, scope)
    else:
        raise HTTPException(status_code=400, detail="op must be list, grant or revoke")

    # What the assistant may see changed, so what it previously said may no
    # longer be permissible to repeat.
    CacheService(session).invalidate_user(principal.user_id)
    state = users.get_consent(principal.user_id)
    return {"action": "consent", "granted": [str(s.value) for s in state.granted_scopes]}


@action("memory")
def handle_memory(body: dict, principal: Principal, session: Session) -> dict[str, Any]:
    """arch.md 12: memory is user-visible and user-editable."""
    repo = ConversationRepository(session)
    op = str(body.get("op") or "list")

    if op == "list":
        # Database values (Decimal, datetime) are not JSON; convert at the boundary.
        memories = [
            {
                **m,
                "confidence": None if m.get("confidence") is None else float(m["confidence"]),
                "updated_at": m["updated_at"].isoformat() if hasattr(m.get("updated_at"), "isoformat") else m.get("updated_at"),
            }
            for m in repo.recall(principal.user_id, body.get("kind"))
        ]
        return {"action": "memory", "memories": memories}

    if op == "forget":
        memory_id = body.get("memory_id")
        if memory_id is None:
            raise HTTPException(status_code=400, detail="memory_id is required")
        removed = repo.forget(principal.user_id, int(memory_id))
        if removed:
            CacheService(session).invalidate_user(principal.user_id)
        return {"action": "memory", "forgotten": removed}

    if op == "remember":
        kind, value = body.get("kind"), body.get("value")
        if not kind or not value:
            raise HTTPException(status_code=400, detail="kind and value are required")
        repo.remember(principal.user_id, str(kind), str(value))
        CacheService(session).invalidate_user(principal.user_id)
        return {"action": "memory", "stored": True}

    raise HTTPException(status_code=400, detail="op must be list, remember or forget")


@action("history")
def handle_history(body: dict, principal: Principal, session: Session) -> dict[str, Any]:
    session_id = body.get("session_id")
    if not session_id:
        raise HTTPException(status_code=400, detail="session_id is required")
    limit, offset = _page(body, default=20, maximum=100)
    turns = ConversationRepository(session).page_turns(
        str(session_id), principal.user_id, limit, offset
    )
    has_more = len(turns) > limit
    if has_more:
        turns = turns[1:]  # the extra row is the oldest
    return {
        "action": "history",
        "session_id": str(session_id),
        "turns": [
            {
                "turn_id": t["turn_id"].removesuffix(":a"),
                "role": t["role"],
                "content": asked(t["content"]) if t["role"] == "user" else t["content"],
                "created_at": str(t["created_at"]),
                "rating": t["rating"],
            }
            for t in turns
        ],
        "has_more": has_more,
        "next_offset": offset + len(turns) if has_more else None,
    }


def _page(body: dict, *, default: int, maximum: int) -> tuple[int, int]:
    try:
        limit = int(body.get("limit") or default)
        offset = int(body.get("offset") or 0)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="limit and offset must be integers") from exc
    return max(1, min(limit, maximum)), max(0, min(offset, 100_000))


def _snippet(value: Optional[str], length: int) -> str:
    flat = " ".join((value or "").split())
    return flat if len(flat) <= length else flat[: length - 1].rstrip() + "…"


@action("history.sessions")
def handle_history_sessions(body: dict, principal: Principal, session: Session) -> dict[str, Any]:
    """Every chat conversation of the signed-in user, for restoring the list."""
    limit, offset = _page(body, default=20, maximum=100)
    rows = ConversationRepository(session).list_sessions(principal.user_id, limit, offset)
    has_more = len(rows) > limit
    rows = rows[:limit]
    return {
        "action": "history.sessions",
        "sessions": [
            {
                "session_id": r["session_id"],
                "title": _snippet(asked(r["first_message"]), 60),
                "last_message": _snippet(asked(r["last_message"]), 120),
                "message_count": int(r["message_count"]),
                "started_at": str(r["started_at"]),
                "updated_at": str(r["updated_at"]),
            }
            for r in rows
        ],
        "has_more": has_more,
        "next_offset": offset + len(rows) if has_more else None,
    }


@action("context")
def handle_context(body: dict, principal: Principal, session: Session) -> dict[str, Any]:
    """What the assistant can currently see about you. Transparency, and the
    fastest way to debug a wrong personalised answer."""
    repo = HealthRepository(session, principal.user_id)
    users = UserRepository(session)
    consent = users.get_consent(principal.user_id)
    profile, version = users.get_profile(principal.user_id)

    return {
        "action": "context",
        "profile": profile.model_dump(mode="json"),
        "profile_version": version,
        "consent": [str(s.value) for s in consent.granted_scopes],
        "aggregate_versions": repo.aggregate_versions(),
        "latest_metrics": [m.model_dump(mode="json") for m in repo.latest_metrics()],
    }


# --------------------------------------------------------------------------
# biological age calculator
# --------------------------------------------------------------------------


@action("biological_age_calculator")
def handle_biological_age_calculator(
    body: dict, principal: Principal, session: Session
) -> dict[str, Any]:
    """Calculate biological age.

    Two ways in: a CSV/JSON file of daily metrics (attachment bytes, a
    stored attachment_id, or raw x/y/z accelerometer axes which get reduced
    to ENMO), or nothing at all — the common case. With no file, every one
    of the model's 12 inputs is read from this week's stored row in
    bioage_weekly_input (refreshed first so a just-synced value is never
    stale; docs/biological_age_weekly_inputs.md), including chronological
    age itself, computed from the profile's date of birth. `features` and/or
    `chronological_age` in the body still work as explicit overrides on top
    of the stored values, for testing/support — the app does not need to
    send either for ordinary use.
    """
    import traceback

    stage = "init"
    logger.info(
        "BIOAGE[%s] stage=%s ENTER has_attachments=%s has_features=%s "
        "has_chronological_age=%s has_gender=%s",
        principal.user_id,
        stage,
        bool(body.get("attachments")),
        isinstance(body.get("features"), dict) and bool(body.get("features")),
        body.get("chronological_age") is not None,
        bool(body.get("gender")),
    )
    try:
        # --- 1. import module ------------------------------------------------
        stage = "import"
        try:
            from packages.biological_age import (
                calculate_biological_age,
                calculate_biological_age_from_features,
            )
        except Exception as exc:
            logger.exception("BIOAGE[%s] import failed", principal.user_id)
            raise HTTPException(
                status_code=503,
                detail=f"biological age module unavailable: {type(exc).__name__}: {exc}",
            ) from exc

        # --- 2. validate structured params ----------------------------------
        # chronological_age is no longer required up front: with no file,
        # it defaults to the stored week's `age` (from date of birth); the
        # file-upload branch below still requires it explicitly, since a
        # CSV/JSON of daily metrics carries no birth date of its own.
        stage = "validate_age"
        raw_age = body.get("chronological_age")
        chronological_age: Optional[float] = None
        if raw_age is not None:
            try:
                chronological_age = float(raw_age)
            except (TypeError, ValueError) as exc:
                raise HTTPException(
                    status_code=400,
                    detail="chronological_age: must be a number between 1 and 120",
                ) from exc
            if not (0 < chronological_age <= 120):
                raise HTTPException(
                    status_code=400,
                    detail="chronological_age: must be between 1 and 120 years",
                )

        # gender is accepted and echoed back, but no model in the cascade
        # consumes it — it is not required.
        gender = body.get("gender")
        gender = gender.strip() if isinstance(gender, str) and gender.strip() else None

        return_features = _parse_bool(body.get("return_features", False))
        logger.info(
            "BIOAGE[%s] stage=%s age=%s gender=%s return_features=%s",
            principal.user_id, stage, chronological_age, gender, return_features,
        )

        # --- 3. resolve input: a file, or the stored weekly inputs -----------
        stage = "resolve_input"
        raw_attachments = body.get("attachments") or []
        features = body.get("features")
        week_start: Optional[date] = None
        logger.info(
            "BIOAGE[%s] stage=%s source=%s",
            principal.user_id,
            stage,
            "file_attachment" if (isinstance(raw_attachments, list) and raw_attachments) else "weekly_inputs",
        )

        if isinstance(raw_attachments, list) and raw_attachments:
            if chronological_age is None:
                raise HTTPException(
                    status_code=400,
                    detail="chronological_age: required, must be a number between 1 and 120, when providing a file",
                )
            first = raw_attachments[0]
            file_bytes: bytes | None = None
            filename = "data.csv"
            attachment_kind = "unknown"

            if isinstance(first, dict):
                if isinstance(first.get("filename"), str) and first["filename"].strip():
                    filename = first["filename"]
                elif str(first.get("mime_type") or "").endswith("json"):
                    filename = "data.json"

                if isinstance(first.get("bytes"), (bytes, bytearray)):
                    file_bytes = bytes(first["bytes"])
                    attachment_kind = "multipart_bytes"
                elif first.get("attachment_id"):
                    from packages.storage.blobs import BlobStore

                    attachment_kind = f"stored_id:{first.get('attachment_id')}"
                    try:
                        blob = BlobStore(session).get(str(first["attachment_id"]), principal.user_id)
                    except Exception as exc:
                        raise HTTPException(
                            status_code=404,
                            detail=f"attachment not found or not accessible ({type(exc).__name__}: {exc})",
                        ) from exc
                    if blob is None:
                        raise HTTPException(
                            status_code=404,
                            detail="attachment not found or not accessible",
                        )
                    try:
                        file_bytes = blob.read()
                    except Exception as exc:
                        raise HTTPException(
                            status_code=400,
                            detail=f"attachment file could not be read ({type(exc).__name__}: {exc})",
                        ) from exc

            if file_bytes is None or len(file_bytes) == 0:
                raise HTTPException(
                    status_code=400,
                    detail=f"attachments[0]: no file bytes could be resolved (kind={attachment_kind})",
                )

            storage = get_settings().storage
            if len(file_bytes) > storage.max_upload_bytes:
                raise HTTPException(
                    status_code=400,
                    detail=f"file too large: {len(file_bytes)} > {storage.max_upload_bytes} bytes",
                )
            logger.info(
                "BIOAGE[%s] stage=%s attachment=%s size=%d bytes",
                principal.user_id, stage, attachment_kind, len(file_bytes),
            )

            stage = "calculate"
            try:
                result = calculate_biological_age(
                    contents=file_bytes,
                    filename=filename,
                    chronological_age=chronological_age,
                    gender=gender,
                    return_features=return_features,
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            logger.info(
                "BIOAGE[%s] stage=%s source=file can_predict=%s data_quality_percent=%s",
                principal.user_id, stage, result.get("can_predict"), result.get("data_quality_percent"),
            )

        else:
            # Default source is this week's stored inputs; an explicit
            # `features`/`chronological_age`/`gender` in the body overrides
            # only the names it actually supplies.
            supplied = features if isinstance(features, dict) else {}
            stage = "weekly_inputs"
            from packages.biological_age.parameter_validator import ALIASES, FEATURES
            from packages.biological_age.weekly_inputs import load_weeks, refresh_recent_weeks

            stored: dict[str, Any] = {}
            try:
                refresh_recent_weeks(session, principal.user_id)  # the running week is always current
                weekly_rows = load_weeks(session, principal.user_id, weeks=1)
            except Exception:
                logger.warning(
                    "BIOAGE[%s] could not refresh/load weekly inputs",
                    principal.user_id,
                    exc_info=True,
                )
                weekly_rows = []
            if weekly_rows:
                week_row = weekly_rows[0]
                week_start = date.fromisoformat(week_row["week_start"])
                stored = {k: week_row.get(k) for k in FEATURES if week_row.get(k) is not None}
                logger.info(
                    "BIOAGE[%s] stage=%s week_start=%s week_end=%s days_in_window=%s "
                    "stored=%d/12 %s",
                    principal.user_id, stage, week_row.get("week_start"), week_row.get("week_end"),
                    week_row.get("days_in_window"), len(stored), stored,
                )
            else:
                logger.info(
                    "BIOAGE[%s] stage=%s no stored weekly row found for this user",
                    principal.user_id, stage,
                )

            given = {ALIASES.get(str(k).strip().lower(), str(k).strip().lower()) for k in supplied}
            filled = {k: v for k, v in stored.items() if k not in given}
            features = {**filled, **supplied}
            gender = gender or stored.get("gender")
            if chronological_age is None and features.get("age") is not None:
                chronological_age = float(features["age"])
            logger.info(
                "BIOAGE[%s] stage=%s merged=%d/12 filled_from_db=%s overridden_by_request=%s "
                "resolved_age=%s resolved_gender=%s",
                principal.user_id, stage, len(features), sorted(filled), sorted(given & set(supplied)),
                chronological_age, gender,
            )

            stage = "calculate"
            try:
                result = calculate_biological_age_from_features(
                    chronological_age=chronological_age,
                    features=features,
                    gender=gender,
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            logger.info(
                "BIOAGE[%s] stage=%s source=database can_predict=%s missing_required=%s "
                "data_quality_percent=%s",
                principal.user_id, stage, result.get("can_predict"),
                result.get("missing_required"), result.get("data_quality_percent"),
            )
            result = {
                **result,
                "filled_from_account": sorted(filled),
                "parameters_source": "database",
            }

        # --- 3b. lifestyle + biomarker layers (best-effort, never fatal) ------
        # Two independent, additive layers on top of the physiological
        # model's own output — see docs/biological_age_habit_pipeline_plan.md.
        # Each is guarded on its own: a bug in either must never turn a working bio-age response
        # into a 500, and a user with no data in either layer gets back
        # exactly today's response, unchanged.
        if result.get("can_predict", True):
            stage = "lifestyle_adjustment"
            try:
                from packages.biological_age import compute_lifestyle_delta

                factors = LifestyleRepository(session, principal.user_id).active_factors()
                lifestyle = compute_lifestyle_delta(factors, sex=gender)
                if lifestyle["total_years"]:
                    result.setdefault("adjustments", []).append(
                        {"layer": "lifestyle", "years": lifestyle["total_years"], "by_factor": lifestyle["by_factor"]}
                    )
                logger.info(
                    "BIOAGE[%s] stage=%s factors=%s years=%s",
                    principal.user_id, stage, sorted(factors), lifestyle["total_years"],
                )
            except Exception:
                logger.warning("BIOAGE[%s] lifestyle adjustment skipped", principal.user_id, exc_info=True)

            stage = "biomarker_adjustment"
            try:
                from packages.biological_age import compute_biomarker_delta, compute_phenoage
                from packages.biological_age.phenoage_calculator import MIN_MARKERS_REQUIRED

                markers = HealthRepository(session, principal.user_id).latest_biomarkers()
                available_count = len(markers)
                logger.info(
                    "BIOAGE[%s] stage=%s available=%d/9 required_minimum=%d names=%s",
                    principal.user_id, stage, available_count, MIN_MARKERS_REQUIRED, sorted(markers),
                )
                if available_count < MIN_MARKERS_REQUIRED:
                    # Fewer than the minimum: never send partial biomarker
                    # values, just a plain caption the app can show as-is —
                    # compute_phenoage would refuse anyway (returns None
                    # below this threshold), so there is nothing to compute.
                    result["biomarkers_status"] = {
                        "available_count": available_count,
                        "required_minimum": MIN_MARKERS_REQUIRED,
                        "sufficient": False,
                        "message": (
                            f"Biomarkers available ({available_count}) are fewer than the "
                            f"minimum of {MIN_MARKERS_REQUIRED} required to include this layer."
                        ),
                    }
                    logger.info(
                        "BIOAGE[%s] stage=%s skipped: fewer than %d biomarkers available",
                        principal.user_id, stage, MIN_MARKERS_REQUIRED,
                    )
                else:
                    # compute_biomarker_delta caps the swing this layer can cause
                    # (packages/biological_age/phenoage_calculator.py —
                    # BIOMARKER_DELTA_CAP_YEARS); compute_phenoage alone is
                    # fetched separately only to show the raw PhenoAge number in
                    # the response, never used directly in the arithmetic below.
                    biomarker_years = compute_biomarker_delta(markers, chronological_age)
                    if biomarker_years is not None:
                        phenoage = compute_phenoage(markers, chronological_age)
                        result.setdefault("adjustments", []).append(
                            {
                                "layer": "biomarkers",
                                "years": biomarker_years,
                                "phenoage": phenoage,
                                "used": markers,
                            }
                        )
                        result["biomarkers_status"] = {
                            "available_count": available_count,
                            "required_minimum": MIN_MARKERS_REQUIRED,
                            "sufficient": True,
                            "used": markers,
                        }
                        logger.info(
                            "BIOAGE[%s] stage=%s included: phenoage=%s delta_years=%s",
                            principal.user_id, stage, phenoage, biomarker_years,
                        )
                    else:
                        logger.info(
                            "BIOAGE[%s] stage=%s phenoage computation returned None despite "
                            "%d markers available",
                            principal.user_id, stage, available_count,
                        )
            except Exception:
                logger.warning("BIOAGE[%s] biomarker adjustment skipped", principal.user_id, exc_info=True)

            total_adjustment_years = sum(a["years"] for a in result.get("adjustments", []) if "layer" in a)
            if total_adjustment_years:
                bio_age = result.get("predicted_biological_age")
                if isinstance(bio_age, (int, float)):
                    adjusted = max(1.0, min(120.0, bio_age + total_adjustment_years))
                    result["predicted_biological_age"] = round(adjusted, 1)
                    result["biological_age_advance"] = round(adjusted - chronological_age, 2)
            logger.info(
                "BIOAGE[%s] stage=adjustments_merged total_adjustment_years=%s final_predicted=%s",
                principal.user_id, total_adjustment_years, result.get("predicted_biological_age"),
            )
            stage = "calculate"

        if not result.get("can_predict", True):
            explanation = (result.get("explanations") or [
                "Insufficient validated data to compute biological age."
            ])[0]
            logger.info(
                "BIOAGE[%s] stage=%s REFUSED (422): %s",
                principal.user_id, stage, explanation,
            )
            raise HTTPException(status_code=422, detail=explanation)

        # Record this result against the week whose stored inputs produced
        # it (migration 019's calculated_bio_age) — only reachable with a
        # known week_start, i.e. the database-sourced path above; the
        # file-upload path has no single week to attach a result to.
        if week_start is not None:
            stage = "store_weekly_result"
            try:
                from packages.biological_age.weekly_inputs import store_calculated_bio_age

                stored_ok = store_calculated_bio_age(
                    session, principal.user_id, week_start, result.get("predicted_biological_age")
                )
                logger.info(
                    "BIOAGE[%s] stage=%s week_start=%s value=%s stored=%s",
                    principal.user_id, stage, week_start,
                    result.get("predicted_biological_age"), stored_ok,
                )
            except Exception:
                logger.warning(
                    "BIOAGE[%s] could not store calculated_bio_age for week %s",
                    principal.user_id,
                    week_start,
                    exc_info=True,
                )
            stage = "calculate"

        logger.info(
            "BIOAGE[%s] stage=calculate done predicted=%s advance=%s method=%s "
            "biomarkers_status=%s",
            principal.user_id,
            result.get("predicted_biological_age"),
            result.get("biological_age_advance"),
            result.get("prediction_method"),
            result.get("biomarkers_status"),
        )

        # --- 4. build response ------------------------------------------------
        stage = "response"
        sanitised: dict[str, Any] = {
            "action": "biological_age_calculator",
            **result,
        }
        stage = "serialize"
        try:
            safe: dict[str, Any] = _to_json_safe(sanitised)
        except Exception as exc:
            raise HTTPException(
                status_code=500,
                detail=f"response serialization failed ({type(exc).__name__}: {exc})",
            ) from exc
        logger.info(
            "BIOAGE[%s] stage=%s SENT response_keys=%s",
            principal.user_id, "sent", sorted(safe.keys()),
        )
        return safe

    except HTTPException:
        raise
    except Exception as exc:
        tb_lines = traceback.format_exception(type(exc), exc, exc.__traceback__)
        tb_str = "".join(tb_lines[-8:])
        logger.exception(
            "BIOAGE[%s] stage=%s TOPLEVEL %s: %s\n%s",
            principal.user_id, stage, type(exc).__name__, exc, tb_str,
        )
        raise HTTPException(
            status_code=500,
            detail=(
                f"[stage={stage}] {type(exc).__name__}: {str(exc)[:900]}"
            ),
        ) from exc


# --------------------------------------------------------------------------
# admin
# --------------------------------------------------------------------------


@action("admin.cache")
def handle_admin_cache(body: dict, principal: Principal, session: Session) -> dict[str, Any]:
    require_admin(principal)
    service = CacheService(session)
    op = str(body.get("op") or "stats")

    if op == "stats":
        stats = service.stats()
        return {"action": "admin.cache", "l1": stats.l1, "l2": stats.l2}
    if op == "purge_expired":
        return {"action": "admin.cache", "result": service.maintenance()}
    if op == "invalidate_user":
        target = body.get("user_id")
        if not target:
            raise HTTPException(status_code=400, detail="user_id is required")
        return {"action": "admin.cache", "removed": service.invalidate_user(str(target))}
    if op == "invalidate_versions":
        return {"action": "admin.cache", "removed": service.invalidate_versions()}
    if op == "invalidate_all":
        removed = CacheRepository(session).invalidate_by_version(prompt_version="__none__")
        service.l1.clear()
        return {"action": "admin.cache", "removed": removed}

    raise HTTPException(status_code=400, detail=f"unknown cache op '{op}'")


@action("admin.faq")
def handle_admin_faq(body: dict, principal: Principal, session: Session) -> dict[str, Any]:
    """Authoring lives in the admin app (arch.md 5.1); this is its backend."""
    require_admin(principal)
    repo = FaqRepository(session)
    op = str(body.get("op") or "list")

    if op == "upsert":
        from packages.domain.models import FaqItem

        raw = body.get("item")
        if not isinstance(raw, dict):
            raise HTTPException(status_code=400, detail="item object is required")
        paraphrases = raw.pop("paraphrases", [])
        try:
            item = FaqItem.model_validate(raw)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"invalid FaqItem: {exc}") from exc
        item.paraphrases = list(paraphrases)

        repo.upsert_item(item)
        surfaces = repo.replace_surfaces(item.id, item)
        CacheService(session).invalidate_category(str(item.category.value))
        return {"action": "admin.faq", "id": item.id, "surfaces": surfaces}

    if op == "get":
        faq_id = body.get("id")
        if not faq_id:
            raise HTTPException(status_code=400, detail="id is required")
        item = repo.get(str(faq_id))
        if item is None:
            raise HTTPException(status_code=404, detail="faq not found")
        return {"action": "admin.faq", "item": item.model_dump(mode="json")}

    if op == "unmatched":
        return {
            "action": "admin.faq",
            "unmatched": [
                {**row, "last_seen": str(row["last_seen"])}
                for row in repo.top_unmatched(
                    min_hits=int(body.get("min_hits") or 3),
                    limit=int(body.get("limit") or 50),
                )
            ],
        }

    raise HTTPException(status_code=400, detail=f"unknown faq op '{op}'")


@action("admin.jobs")
def handle_admin_jobs(body: dict, principal: Principal, session: Session) -> dict[str, Any]:
    require_admin(principal)
    repo = JobRepository(session)
    op = str(body.get("op") or "depth")

    if op == "depth":
        return {"action": "admin.jobs", "depth": repo.queue_depth()}
    if op == "reap":
        return {"action": "admin.jobs", "reaped": repo.reap_expired_leases()}

    raise HTTPException(status_code=400, detail=f"unknown jobs op '{op}'")


# Account, reminder and place-search actions live in their own module; importing
# it here registers them in the same table. Must stay at the bottom — the module
# imports `action` from this one.
from apps.api import app_actions as _app_actions  # noqa: E402,F401
from apps.api import sleep_actions as _sleep_actions  # noqa: E402,F401
from apps.api import health_actions as _health_actions  # noqa: E402,F401
from apps.api import lifestyle_actions as _lifestyle_actions  # noqa: E402,F401
