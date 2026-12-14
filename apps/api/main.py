"""The API — one endpoint.

Everything goes through `POST /`, discriminated by `action` (default `chat`).
`GET /` returns status. This matches the shape the existing Flask app already
exposes, so clients keep the same URL, and it keeps cPanel's routing trivial:
there is exactly one path to map.
"""

from __future__ import annotations

import logging
import time
import uuid
from logging.handlers import RotatingFileHandler
from typing import Any, Optional

from fastapi import FastAPI, HTTPException, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response

from apps.api.actions import action_names, get_action
from apps.api.security import Principal, authenticate, enforce_ip_rate_limit, enforce_rate_limit
from packages.config import get_settings
from packages.storage.db import ping, server_info, session_scope

settings = get_settings()

_log_handlers: list[logging.Handler] = [logging.StreamHandler()]
try:
    settings.log_file.parent.mkdir(parents=True, exist_ok=True)
    _log_handlers.append(
        # encoding="utf-8" matters now that logged text can be Hindi,
        # Japanese or anything non-ASCII (language detection, multi-language
        # chat): without it this picks up the OS default, which on Windows
        # is cp1252 and raises UnicodeEncodeError the first time a non-Latin
        # message is logged, silently dropping that log line.
        RotatingFileHandler(settings.log_file, maxBytes=5_000_000, backupCount=3, encoding="utf-8")
    )
except OSError:
    # Read-only filesystem or permission issue: stderr (captured by Passenger
    # regardless) is still there, so logging keeps working either way.
    pass

logging.basicConfig(
    level=getattr(logging, settings.log_level.upper(), logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=_log_handlers,
    # Without this, basicConfig() is a silent no-op whenever the root logger
    # already has a handler attached -- which happens the moment ANY import
    # before this line makes a bare logging.warning()/.info() call (plenty of
    # dependencies do this), since that alone auto-configures the root logger.
    # This is exactly how the file got created but stayed empty: the handler
    # object existed, it was just never actually wired in.
    force=True,
)
logger = logging.getLogger("api")
logger.info("logging to %s", settings.log_file)

app = FastAPI(
    title="Health & Product Assistant",
    version="0.1.0",
    docs_url="/docs" if settings.debug else None,
    redoc_url=None,
    openapi_url="/openapi.json" if settings.debug else None,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.security.cors_origins,
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-User-Id", "X-Admin-Token", "X-Request-Id"],
    max_age=600,
)

# JSON bodies carry text only — attachments arrive as multipart file parts, so
# 2 MB is generous for a conversation turn. It used to also have to hold
# base64-encoded images, which inflate by 4/3 and so capped a "max 8 MB" upload
# at roughly 1.5 MB of actual image.
MAX_JSON_BODY_BYTES = 2 * 1024 * 1024

# Form fields that may carry a file part. `file`/`files` are the documented
# names; `attachments`/`images` are accepted because the old client used them.
_FILE_FIELDS = {"file", "files", "attachment", "attachments", "image", "images"}


PASSWORD_RESET_ACTIONS = {
    "auth.password_reset.request",
    "auth.password_reset.resend",
    "auth.password_reset.verify",
    "auth.password_reset.confirm",
}
# Actions callable without a Bearer token.
PUBLIC_ACTIONS = {"auth.firebase_exchange", "auth.refresh"} | PASSWORD_RESET_ACTIONS


@app.middleware("http")
async def request_context(request: Request, call_next):
    request_id = request.headers.get("x-request-id") or uuid.uuid4().hex[:16]
    request.state.request_id = request_id
    started = time.perf_counter()

    try:
        response = await call_next(request)
    except Exception:
        logger.exception("unhandled error [%s] %s %s", request_id, request.method, request.url.path)
        return JSONResponse(
            status_code=500,
            content={"success": False, "error": "internal error", "request_id": request_id},
        )

    response.headers["X-Request-Id"] = request_id
    logger.info(
        "%s %s -> %s in %.0fms [%s]",
        request.method,
        request.url.path,
        response.status_code,
        (time.perf_counter() - started) * 1000,
        request_id,
    )
    return response


@app.get("/")
async def status_endpoint(request: Request, export_token: Optional[str] = None) -> Any:
    """Unauthenticated status. Reports configuration health without leaking
    values — a misconfigured deploy should be visible, not guessable.

    With `?export_token=...` it instead serves a health-data export: `/` is the
    one path every host here routes to the app, so download links live on it.
    """
    if export_token:
        return _serve_export(export_token, request)

    db_ok = ping()
    info = server_info() if db_ok else {}
    problems = settings.validate()

    return {
        "success": True,
        "service": "Health & Product Assistant",
        "status": "ok" if db_ok and not problems else "degraded",
        "env": settings.env,
        "database": {
            "connected": db_ok,
            "server": info.get("version"),
            "name": info.get("database"),
        },
        "versions": {"prompt": settings.prompt_version, "kb": settings.kb_version},
        "providers": {
            "openai": bool(settings.models.openai_api_key),
            "deepseek": bool(settings.models.deepseek_api_key),
            "huggingface": bool(settings.models.hf_token),
        },
        "actions": action_names(),
        "config_problems": problems if settings.debug else len(problems),
    }


@app.get("/export/download")
async def export_download(token: str, request: Request) -> Response:
    """Same download as `GET /?export_token=...`, on its own path.

    Some hosts route only `/` to the app (every other path gets the web
    server's own HTML 500), which is why download links use the root form. This
    route stays for hosts where other paths do work.
    """
    return _serve_export(token, request)


def _serve_export(token: str, request: Request) -> Response:
    """Serve a health-data export through its signed, expiring link.

    The link itself is the credential (it is opened from an email, not the app),
    so it is signed with a dedicated audience and expires; nothing else here
    identifies the caller.

    The file is read into memory and returned as a plain Response rather than a
    streamed FileResponse: exports are small, and streaming a file through the
    ASGI-to-WSGI bridge Passenger uses adds failure modes for no benefit.
    """
    import jwt

    from packages.account import export, formats

    request_id = getattr(request.state, "request_id", "")
    try:
        user_id, job_id, fmt = export.verify_link(token)
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=410, detail="this download link has expired")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=404, detail="not found")

    export_format = formats.FORMATS[fmt]
    path = export.export_path(user_id, job_id, fmt)
    try:
        content = path.read_bytes()
    except FileNotFoundError:
        # The job succeeded but this process cannot see its file: the worker
        # and the web app are not sharing EXPORT_DIR, or the file was purged.
        logger.error("export file missing [%s]: %s", request_id, path)
        raise HTTPException(status_code=404, detail="not found")
    except OSError as exc:
        logger.error("export file unreadable [%s]: %s: %s", request_id, path, exc)
        raise HTTPException(status_code=500, detail="the export file could not be read")

    return Response(
        content=content,
        media_type=export_format.media_type,
        headers={
            "Content-Disposition": f'attachment; filename="{formats.download_filename(export_format)}"',
            "Cache-Control": "no-store",
        },
    )


@app.options("/")
async def preflight() -> dict[str, Any]:
    return {"success": True}


async def _body_from_json(request: Request) -> dict[str, Any]:
    raw = await request.body()
    if len(raw) > MAX_JSON_BODY_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"body exceeds {MAX_JSON_BODY_BYTES} bytes",
        )

    try:
        import json

        body = json.loads(raw) if raw else {}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="invalid JSON body") from exc

    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="body must be a JSON object")
    return body


async def _body_from_multipart(request: Request) -> dict[str, Any]:
    """Build the action body from a multipart form.

    Images arrive as raw binary file parts. Structured parameters ride along
    either as ordinary form fields or as one `payload` field holding a JSON
    object, so a scan can still carry a message, jurisdiction and client hints
    without a second round trip.

    Every part is size-checked as it is read; the total is bounded by
    max_attachments x max_upload_bytes rather than one flat body limit.
    """
    import json

    storage = settings.storage

    try:
        form = await request.form()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"malformed multipart body: {exc}") from exc

    body: dict[str, Any] = {}
    files: list[dict[str, Any]] = []

    try:
        for key, value in form.multi_items():
            if hasattr(value, "read"):  # an UploadFile
                if key not in _FILE_FIELDS:
                    continue
                if len(files) >= storage.max_attachments:
                    raise HTTPException(
                        status_code=400,
                        detail=f"too many attachments (max {storage.max_attachments})",
                    )
                raw = await value.read()
                if not raw:
                    continue
                if len(raw) > storage.max_upload_bytes:
                    raise HTTPException(
                        status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                        detail=(
                            f"'{value.filename or key}' is {len(raw)} bytes; "
                            f"the limit is {storage.max_upload_bytes}"
                        ),
                    )
                files.append(
                    {
                        "bytes": raw,
                        "mime_type": value.content_type or None,
                        "filename": value.filename or None,
                    }
                )
            elif key == "payload":
                try:
                    parsed = json.loads(value)
                except ValueError as exc:
                    raise HTTPException(
                        status_code=400, detail="'payload' must be a JSON object"
                    ) from exc
                if not isinstance(parsed, dict):
                    raise HTTPException(status_code=400, detail="'payload' must be a JSON object")
                body.update(parsed)
            else:
                # A plain form field. Explicit fields win over `payload` so a
                # client can override one value without rebuilding the JSON.
                body[key] = value
    finally:
        await form.close()

    if files:
        body["attachments"] = files
        # Only default to `scan` when no action was provided at all AND the
        # provided action isn't one of the explicit file-accepting actions.
        file_actions = {"scan", "upload", "biological_age_calculator"}
        explicit = body.get("action")
        if not explicit:
            body["action"] = "scan"
        elif str(explicit) not in file_actions:
            body["action"] = str(explicit)

    return body


@app.post("/")
async def unified_endpoint(request: Request) -> JSONResponse:
    request_id = getattr(request.state, "request_id", "")

    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if content_type == "multipart/form-data":
        body = await _body_from_multipart(request)
    else:
        body = await _body_from_json(request)

    action_name = str(body.get("action") or "chat")
    handler = get_action(action_name)
    if handler is None:
        raise HTTPException(
            status_code=400,
            detail=f"unknown action '{action_name}'. Known: {', '.join(action_names())}",
        )

    with session_scope() as session:
        if action_name in PUBLIC_ACTIONS:
            # These actions establish or renew a backend session, or recover a
            # forgotten password, and therefore cannot require an access JWT.
            principal = Principal(user_id="", auth_method=action_name)
            if action_name in PASSWORD_RESET_ACTIONS:
                enforce_ip_rate_limit(
                    request, session, settings.password_reset.ip_requests_per_minute
                )
        else:
            principal = authenticate(request, body)
            enforce_rate_limit(request, principal, session)

        # The outer request-level log line only has method/path/status, which
        # is always "POST /" for every action on this single-endpoint design —
        # it cannot tell an upload apart from a chat turn. This is the one
        # place that can, so a slow or failing request can be matched to the
        # action that actually caused it.
        handler_started = time.perf_counter()
        result = handler(body, principal, session)
        logger.info(
            "action %s [%s] handled in %.0fms",
            action_name,
            request_id,
            (time.perf_counter() - handler_started) * 1000,
        )

    return JSONResponse(
        content={"success": True, "request_id": request_id, **result},
        headers={"Cache-Control": "no-store"},
    )


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "success": False,
            "error": exc.detail,
            "request_id": getattr(request.state, "request_id", None),
        },
        headers=exc.headers or {},
    )
