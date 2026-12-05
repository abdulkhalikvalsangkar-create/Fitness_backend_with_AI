"""health.sync: store raw device readings and workouts, then derive daily values.

The daily values go where the dashboard already looks (health_metric and
activity_session), so strain and recovery are calculated by the backend from
what the device recorded.
"""

from __future__ import annotations

import math
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from apps.api.actions import action
from apps.api.security import Principal
from apps.api.sleep_actions import _bad, _day, _moment
from packages.cache import CacheService
from packages.domain.enums import JobType
from packages.storage.repositories.health import HealthRepository
from packages.storage.repositories.jobs import JobRepository
from packages.storage.repositories.sleep import SleepRepository
from packages.storage.repositories.users import UserRepository

MAX_SAMPLES = 5000
MAX_WORKOUTS = 300
SOURCE = "health_connect"

# metric -> (lowest, highest) believable reading
LIMITS = {
    "steps": (0, 100_000),
    "heart_rate": (20, 260),
    "resting_heart_rate": (20, 200),
    "hrv": (1, 500),
}
# raw metric -> (daily metric the dashboard reads, unit)
DAILY = {"steps": ("steps", "count"), "resting_heart_rate": ("rhr", "bpm"), "hrv": ("hrv", "ms")}

WALK_MIN_MINS, WALK_FROM_HOUR, WALK_UNTIL_HOUR = 15, 17, 21


def _number(value: Any, field: str, low: float, high: float) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or not low <= value <= high
    ):
        raise _bad(f"{field} must be a number from {low} to {high}")
    return float(value)


def _list(body: dict, key: str, maximum: int) -> list:
    items = body.get(key) or []
    if not isinstance(items, list) or len(items) > maximum:
        raise _bad(f"{key} must be a list of at most {maximum}")
    if not all(isinstance(item, dict) for item in items):
        raise _bad(f"each entry of {key} must be an object")
    return items


def _sample(item: dict, field: str, user_id: str) -> dict[str, Any]:
    metric = item.get("metric")
    if metric not in LIMITS:
        raise _bad(f"{field}.metric must be one of: {', '.join(LIMITS)}")
    start = _moment(item.get("start"), f"{field}.start")
    end = _moment(item["end"], f"{field}.end") if item.get("end") else None
    return {
        "uid": user_id,
        "metric": metric,
        "start": start.isoformat(),
        "end": end.isoformat() if end else None,
        "value": _number(item.get("value"), f"{field}.value", *LIMITS[metric]),
        "source": str(item.get("source") or SOURCE)[:64],
        "day": _day(start.date().isoformat(), field),
    }


def _workout(item: dict, field: str, user_id: str) -> dict[str, Any]:
    start = _moment(item.get("start"), f"{field}.start")
    end = _moment(item.get("end"), f"{field}.end")
    if not timedelta(0) < end - start <= timedelta(hours=24):
        raise _bad(f"{field}: end must be after start, within 24 hours")
    _day(start.date().isoformat(), field)
    optional = {}
    for key, name, high in (("cal", "calories", 20_000), ("dist", "distance_m", 500_000)):
        value = item.get(name)
        optional[key] = None if value is None else _number(value, f"{field}.{name}", 0, high)
    return {
        "uid": user_id,
        "type": str(item.get("activity_type") or "unknown")[:64],
        # The device's wall-clock time: days and "evening" are the user's own.
        "start": start.replace(tzinfo=None),
        "mins": int(round((end - start).total_seconds() / 60)),
        "source": SOURCE,
        **optional,
    }


def _store_samples(session: Session, samples: list[dict]) -> None:
    if not samples:
        return
    session.execute(
        text(
            "DELETE FROM health_sample WHERE user_id = :uid AND metric = :metric "
            "AND start_time = :start AND source = :source"
        ),
        samples,
    )
    session.execute(
        text(
            "INSERT INTO health_sample (user_id, metric, start_time, source, end_time, sample_value, "
            "sample_date) VALUES (:uid, :metric, :start, :source, :end, :value, :day)"
        ),
        samples,
    )


def _daily_value(session: Session, user_id: str, day: date, metric: str) -> float:
    rows = session.execute(
        text(
            "SELECT source, SUM(sample_value) AS total, AVG(sample_value) AS mean FROM health_sample "
            "WHERE user_id = :uid AND sample_date = :day AND metric = :metric GROUP BY source"
        ),
        {"uid": user_id, "day": day, "metric": metric},
    ).mappings().all()
    if metric == "steps":
        # Phone and watch count the same walk: take the larger, never the sum.
        return max(float(r["total"]) for r in rows)
    return round(sum(float(r["mean"]) for r in rows) / len(rows), 2)


@action("health.sync")
def handle_health_sync(body: dict, principal: Principal, session: Session) -> dict[str, Any]:
    """Raw steps, heart rate, HRV and workouts. Resending a record replaces it."""
    user_id = principal.user_id
    raw_samples = _list(body, "samples", MAX_SAMPLES)
    raw_workouts = _list(body, "workouts", MAX_WORKOUTS)
    if not raw_samples and not raw_workouts:
        raise _bad("send samples or workouts as a non-empty list")

    # Validate everything before writing. Keyed so a repeat in one call is one row.
    samples = {}
    for index, item in enumerate(raw_samples):
        row = _sample(item, f"samples[{index}]", user_id)
        samples[(row["metric"], row["start"], row["source"])] = row
    workouts = {}
    for index, item in enumerate(raw_workouts):
        row = _workout(item, f"workouts[{index}]", user_id)
        workouts[row["start"]] = row

    UserRepository(session).upsert(user_id)
    _store_samples(session, list(samples.values()))

    health = HealthRepository(session, user_id)
    for day, metric in sorted({(r["day"], r["metric"]) for r in samples.values()}):
        if metric in DAILY:
            name, unit = DAILY[metric]
            health.record_metric(
                name, _daily_value(session, user_id, day, metric), unit, measured_on=day, source=SOURCE
            )

    sleep = SleepRepository(session, user_id)
    for row in workouts.values():
        session.execute(
            text(
                "DELETE FROM activity_session WHERE user_id = :uid AND started_at = :start "
                "AND source = :source"
            ),
            row,
        )
        session.execute(
            text(
                "INSERT INTO activity_session (user_id, activity_type, started_at, duration_min, "
                "distance_m, calories, source) VALUES (:uid, :type, :start, :mins, :dist, :cal, :source)"
            ),
            row,
        )
        start: datetime = row["start"]
        if row["mins"] > WALK_MIN_MINS and WALK_FROM_HOUR <= start.hour < WALK_UNTIL_HOUR:
            sleep.set_habit(start.date(), "evening_walk", True, "auto")

    # New data invalidates cached answers and rebuilds aggregates, as `sync` does.
    CacheService(session).invalidate_user(user_id)
    JobRepository(session).enqueue(
        job_type=JobType.CONTEXT_AGGREGATE,
        payload={"user_id": user_id},
        user_id=user_id,
        priority=20,
        idempotency_key=f"agg:{user_id}",
    )

    return {"action": "health.sync", "stored_samples": len(samples), "stored_workouts": len(workouts)}
