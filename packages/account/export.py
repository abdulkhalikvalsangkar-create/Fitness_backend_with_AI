"""Health-data export.

The export is built by a background job (`data_export`), written to a private
directory as one JSON file, and delivered through a signed, expiring download
link. The same link is emailed when SMTP is configured; it is always present in
the job result so the app can show it regardless.

Links are JWTs signed with the server secret and a dedicated audience, so an
access token can never be replayed as a download link or the reverse.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import quote

import jwt
from sqlalchemy import text
from sqlalchemy.orm import Session

from packages.account import formats
from packages.account.deletion import _safe_segment
from packages.common import mailer
from packages.config import get_settings

logger = logging.getLogger(__name__)

EXPORT_AUDIENCE = "fitness-export"
EXPORT_VERSION = 1

ProgressFn = Callable[[str, int], None]


# -- link signing -----------------------------------------------------------


def sign_link(user_id: str, job_id: str, expires_at: datetime, fmt: str = formats.DEFAULT_FORMAT) -> str:
    secret = get_settings().security.jwt_secret
    if not secret:
        raise RuntimeError("JWT_SECRET is not configured")
    return jwt.encode(
        {"sub": user_id, "jid": job_id, "fmt": fmt, "aud": EXPORT_AUDIENCE, "exp": expires_at},
        secret,
        algorithm=get_settings().security.jwt_algorithm,
    )


def verify_link(token: str) -> tuple[str, str, str]:
    """Returns (user_id, job_id, format) or raises jwt.InvalidTokenError (incl. expiry).

    Links issued before formats existed carry no `fmt` and are JSON.
    """
    settings = get_settings().security
    if not settings.jwt_secret:
        raise jwt.InvalidTokenError("export links are not configured")
    claims = jwt.decode(
        token,
        settings.jwt_secret,
        algorithms=[settings.jwt_algorithm],
        audience=EXPORT_AUDIENCE,
        options={"require": ["exp", "sub", "jid"]},
    )
    fmt = str(claims.get("fmt") or formats.DEFAULT_FORMAT)
    if fmt not in formats.FORMATS:
        raise jwt.InvalidTokenError("unknown export format")
    return str(claims["sub"]), str(claims["jid"]), fmt


def export_path(user_id: str, job_id: str, fmt: str = formats.DEFAULT_FORMAT) -> Path:
    extension = formats.FORMATS[fmt].extension
    return Path(get_settings().export.dir) / _safe_segment(user_id) / f"{_safe_segment(job_id)}.{extension}"


def download_url(token: str) -> str:
    """Link to the root path, `/?export_token=...`.

    `/` is the one path every host here routes to the app; a dedicated
    `/export/download` path hits the web server's own HTML 500 on the current
    cPanel host. The server still answers on both.
    """
    base = get_settings().export.public_base_url.rstrip("/")
    return f"{base}/?export_token={quote(token)}"


# -- data collection --------------------------------------------------------


def _rows(session: Session, sql: str, user_id: str) -> list[dict[str, Any]]:
    result = session.execute(text(sql), {"uid": user_id}).mappings().all()
    return [dict(row) for row in result]


def collect(session: Session, user_id: str, progress: Optional[ProgressFn] = None) -> dict[str, Any]:
    """Everything stored about the user, in tables the user can recognise."""
    report = progress or (lambda stage, pct: None)

    sections: list[tuple[str, int, str]] = [
        ("account", 10, "SELECT email, locale, jurisdiction, created_at FROM app_user WHERE user_id = :uid"),
        (
            "profile",
            20,
            "SELECT display_name, date_of_birth, age_band, sex, height_cm, weight_kg, "
            "pregnancy_status, goals, preferences, updated_at FROM user_profile WHERE user_id = :uid",
        ),
        ("consent", 25, "SELECT scope, granted, granted_at, revoked_at FROM consent_scope WHERE user_id = :uid"),
        (
            "metrics",
            40,
            "SELECT metric, measured_on, value, unit, source FROM health_metric "
            "WHERE user_id = :uid ORDER BY measured_on, metric",
        ),
        (
            "nutrition",
            50,
            "SELECT * FROM nutrition_day WHERE user_id = :uid ORDER BY consumed_on",
        ),
        (
            "activities",
            60,
            "SELECT * FROM activity_session WHERE user_id = :uid ORDER BY started_at",
        ),
        (
            "medical",
            70,
            "SELECT report_date, bmi, systolic, diastolic, hba1c, lipids, labs, flags, "
            "conditions, allergies, medications FROM medical_report "
            "WHERE user_id = :uid ORDER BY report_date",
        ),
        (
            "memories",
            78,
            "SELECT kind, value, confidence, created_at FROM user_memory "
            "WHERE user_id = :uid AND active = 1 ORDER BY created_at",
        ),
        (
            "reminders",
            84,
            "SELECT reminder_id, category, enabled, title, subtitle, remind_time, remind_date, "
            "days, supplement_id, pet_id, item FROM reminder WHERE user_id = :uid",
        ),
        (
            "sleep_settings",
            86,
            "SELECT sleep_goal_mins, wake_alarm_time, avg_sleep_efficiency FROM user_sleep_settings "
            "WHERE user_id = :uid",
        ),
        (
            "sleep_days",
            88,
            "SELECT sleep_date, time_asleep_mins, time_in_bed_mins, nap_mins, latency_mins, deep_mins, "
            "rem_mins, light_mins, awake_mins, sleep_score, sleep_bank_mins, sleep_debt_mins, "
            "sleep_needed_mins, strain_score FROM daily_sleep_summary WHERE user_id = :uid ORDER BY sleep_date",
        ),
        (
            "sleep_sessions",
            89,
            "SELECT start_time, end_time, sleep_date, source, stages_json FROM sleep_session "
            "WHERE user_id = :uid ORDER BY start_time",
        ),
        (
            "health_samples",
            89,
            "SELECT metric, start_time, end_time, sample_value, source FROM health_sample "
            "WHERE user_id = :uid ORDER BY metric, start_time",
        ),
        (
            "habit_logs",
            90,
            "SELECT log_date, habit_key, habit_value, source FROM habit_logs "
            "WHERE user_id = :uid ORDER BY log_date",
        ),
        (
            "chat_history",
            92,
            "SELECT session_id, role, content, created_at FROM conversation_turn "
            "WHERE user_id = :uid ORDER BY created_at",
        ),
        (
            "chat_feedback",
            94,
            "SELECT question, answer, rating, reason_code, reason, updated_at FROM chat_feedback "
            "WHERE user_id = :uid ORDER BY created_at",
        ),
        (
            "attachments",
            96,
            "SELECT blob_id, mime_type, size_bytes, created_at FROM blob_object "
            "WHERE user_id = :uid AND kind = 'upload' ORDER BY created_at",
        ),
    ]

    data: dict[str, Any] = {}
    for key, pct, sql in sections:
        report(f"reading {key}", pct)
        data[key] = _rows(session, sql, user_id)

    # Single-row sections read better as objects than one-element lists.
    for key in ("account", "profile"):
        data[key] = data[key][0] if data[key] else None

    for section in ("profile", "medical", "reminders"):
        _decode_json_columns(data[section])

    return data


def _decode_json_columns(value: Any) -> None:
    rows = value if isinstance(value, list) else [value]
    for row in rows:
        if not isinstance(row, dict):
            continue
        for key, item in list(row.items()):
            if isinstance(item, (str, bytes)) and key in {
                "goals", "preferences", "lipids", "labs", "flags",
                "conditions", "allergies", "medications", "days",
            }:
                try:
                    row[key] = json.loads(item)
                except (TypeError, ValueError):
                    pass


def write_export(user_id: str, job_id: str, data: dict[str, Any], fmt: str = formats.DEFAULT_FORMAT) -> Path:
    """Render and write atomically so a download never serves a half-written file."""
    document = {
        "export_version": EXPORT_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "user_id": user_id,
        "data": data,
    }
    content = formats.render(formats.get_format(fmt), data, document)
    path = export_path(user_id, job_id, fmt)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return path


def link_expiry() -> datetime:
    return datetime.now(timezone.utc) + timedelta(hours=get_settings().export.link_ttl_hours)


# -- email ------------------------------------------------------------------


def send_link_email(to_address: str, url: str, expires_at: datetime) -> bool:
    """Email the link. Returns False (never raises) when SMTP is unconfigured
    or sending fails — the link in the job result is the source of truth."""
    return mailer.send_email(
        to_address,
        "Your health data export is ready",
        "Your health data export is ready.\n\n"
        f"Download it here: {url}\n\n"
        f"This link expires on {expires_at:%Y-%m-%d %H:%M} UTC. "
        "If you did not request this export, you can ignore this email.",
    )


def purge_expired_files() -> int:
    """Delete export files older than the link lifetime (a file nobody can
    reach any more should not sit on disk holding health data)."""
    root = Path(get_settings().export.dir)
    if not root.is_dir():
        return 0
    cutoff = datetime.now(timezone.utc).timestamp() - get_settings().export.link_ttl_hours * 3600
    removed = 0
    for path in root.glob("*/*"):
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
                removed += 1
        except OSError:
            continue
    return removed
