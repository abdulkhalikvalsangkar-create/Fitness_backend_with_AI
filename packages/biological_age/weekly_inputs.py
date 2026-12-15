"""The biological-age model's 12 inputs, as one row per user per week.

Every number is the **average per day** over the week, so a value that the
device reports per minute (heart rate), per night (sleep) or per workout
(calories) reaches the model on the same scale as the daily rows it was trained
on:

    per-minute / per-sample readings -> one value per day (done at sync time)
    one value per day                -> mean over the days of the week that have one

A week is Monday to Sunday; the running week stops at today.
"""

from __future__ import annotations

import json
import logging
from datetime import date, timedelta
from typing import Any, Optional

from sqlalchemy import text
from sqlalchemy.orm import Session

from packages.health import build_history
from packages.storage.repositories.health import HealthRepository

logger = logging.getLogger(__name__)

TABLE = "bioage_weekly_input"
# Weeks kept per user, the running week included. Older rows are deleted every
# time a user's weeks are refreshed and by the weekly job.
WEEKS_KEPT = 4
MEASURED = ("hrv", "resting_heart_rate", "calories_burned", "recovery_score", "day_strain", "sleep_hours")
FITNESS_LEVELS = ("Beginner", "Intermediate", "Advanced", "Elite")

# Workout names -> the model's activity_type categories, first match wins.
_ACTIVITY_RULES = (
    ("crossfit", "CrossFit"),
    ("hiit", "HIIT"),
    ("high intensity", "HIIT"),
    ("weight", "Weight Training"),
    ("strength", "Weight Training"),
    ("gym", "Weight Training"),
    ("cycl", "Cycling"),
    ("bik", "Cycling"),
    ("swim", "Swimming"),
    ("yoga", "Yoga"),
    ("run", "Running"),
    ("jog", "Running"),
    ("walk", "Walking"),
    ("hik", "Walking"),
)

NUMERIC = ("hrv", "resting_heart_rate", "calories_burned", "recovery_score", "day_strain", "sleep_hours")
COLUMNS = (
    "age", "gender", "height_cm", "weight_kg", "hrv", "resting_heart_rate",
    "calories_burned", "activity_type", "activity_type_raw", "fitness_level",
    "recovery_score", "day_strain", "sleep_hours",
)


def week_bounds(day: date) -> tuple[date, date]:
    monday = day - timedelta(days=day.weekday())
    return monday, monday + timedelta(days=6)


def model_activity(raw: Optional[str]) -> Optional[str]:
    name = (raw or "").lower()
    for needle, category in _ACTIVITY_RULES:
        if needle in name:
            return category
    return None


def model_gender(raw: Optional[str]) -> Optional[str]:
    value = (raw or "").strip().lower()
    return {"male": "Male", "m": "Male", "female": "Female", "f": "Female"}.get(value)


def model_fitness_level(raw: Optional[str]) -> Optional[str]:
    value = (raw or "").strip().lower()
    return next((level for level in FITNESS_LEVELS if level.lower() == value), None)


def _age(dob: Any, on: date) -> Optional[int]:
    if dob is None:
        return None
    if not isinstance(dob, date):
        dob = date.fromisoformat(str(dob)[:10])
    years = on.year - dob.year - ((on.month, on.day) < (dob.month, dob.day))
    return years if 0 < years <= 120 else None


def _mean(values: list[float], places: int) -> Optional[float]:
    return round(sum(values) / len(values), places) if values else None


def compute_window(session: Session, user_id: str, start: date, end: date) -> dict[str, Any]:
    """The 12 inputs for the days start..end (inclusive), each as a per-day mean."""
    health = HealthRepository(session, user_id)
    days = (end - start).days + 1
    counts: dict[str, int] = {}

    def averaged(name: str, values: list[float], places: int) -> Optional[float]:
        counts[name] = len(values)
        return _mean(values, places)

    sleep = health.daily_metric_map("sleep_hours", start, end)
    hrv = health.daily_metric_map("hrv", start, end)
    rhr = health.daily_metric_map("rhr", start, end)

    history = build_history(
        on=end,
        days=days,
        metric_points=health.dashboard_metric_points(end, days=days + 1),
        activity_days=health.dashboard_activity_days(end, days=days + 1),
    )
    recovery = [h["recovery"]["value"] for h in history if h["recovery"]["value"] is not None]
    strain = [h["strain"]["value"] for h in history if h["strain"]["value"] is not None]

    activity = health.dashboard_activity_days(end, days=days)
    calories = [
        v["calories"] for d, v in activity.items() if start <= d <= end and v.get("calories") is not None
    ]

    top = session.execute(
        text(
            "SELECT activity_type FROM activity_session WHERE user_id = :uid "
            "AND DATE(started_at) BETWEEN :s AND :e "
            "GROUP BY activity_type ORDER BY SUM(duration_min) DESC LIMIT 1"
        ),
        {"uid": user_id, "s": start, "e": end},
    ).scalar()

    profile = session.execute(
        text(
            "SELECT date_of_birth, sex, height_cm, weight_kg, fitness_level FROM user_profile "
            "WHERE user_id = :uid"
        ),
        {"uid": user_id},
    ).mappings().first() or {}
    weight = health.latest_metric_value("weight", end)
    if weight is None and profile.get("weight_kg") is not None:
        weight = float(profile["weight_kg"])

    values: dict[str, Any] = {
        "age": _age(profile.get("date_of_birth"), end),
        "gender": model_gender(profile.get("sex")),
        "height_cm": float(profile["height_cm"]) if profile.get("height_cm") is not None else None,
        "weight_kg": weight,
        "hrv": averaged("hrv", list(hrv.values()), 2),
        "resting_heart_rate": averaged("resting_heart_rate", list(rhr.values()), 1),
        "calories_burned": averaged("calories_burned", calories, 1),
        "activity_type": model_activity(top),
        "activity_type_raw": str(top)[:64] if top else None,
        "fitness_level": model_fitness_level(profile.get("fitness_level")),
        "recovery_score": averaged("recovery_score", recovery, 1),
        "day_strain": averaged("day_strain", strain, 1),
        "sleep_hours": averaged("sleep_hours", list(sleep.values()), 2),
    }
    return {"values": values, "days_with_data": counts}


def refresh_week(session: Session, user_id: str, day: date, today: Optional[date] = None) -> dict[str, Any]:
    """Recalculate and store the week containing `day`. Returns the stored row."""
    monday, sunday = week_bounds(day)
    end = min(sunday, today or date.today())
    if end < monday:  # a week that has not started
        end = monday
    result = compute_window(session, user_id, monday, end)
    if all(result["values"][name] is None for name in MEASURED):
        # Nothing measured this week: no row, and none left over from before.
        session.execute(text(f"DELETE FROM {TABLE} WHERE user_id = :uid AND week_start = :ws"), {"uid": user_id, "ws": monday})
        return {"week_start": monday.isoformat(), "week_end": end.isoformat(), **result["values"],
                "days_in_window": (end - monday).days + 1, "days_with_data": result["days_with_data"]}
    row = {
        "uid": user_id,
        "ws": monday,
        "we": end,
        "n": (end - monday).days + 1,
        "dwd": json.dumps(result["days_with_data"]),
        **{c: result["values"][c] for c in COLUMNS},
    }
    assignments = ", ".join(f"{c} = :{c}" for c in COLUMNS)
    updated = session.execute(
        text(
            f"UPDATE {TABLE} SET week_end = :we, days_in_window = :n, days_with_data = :dwd, "
            f"{assignments} WHERE user_id = :uid AND week_start = :ws"
        ),
        row,
    ).rowcount
    if not updated:
        session.execute(
            text(
                f"INSERT INTO {TABLE} (user_id, week_start, week_end, days_in_window, days_with_data, "
                f"{', '.join(COLUMNS)}) VALUES (:uid, :ws, :we, :n, :dwd, "
                f"{', '.join(':' + c for c in COLUMNS)})"
            ),
            row,
        )
    return {"week_start": monday.isoformat(), "week_end": end.isoformat(), **result["values"],
            "days_in_window": row["n"], "days_with_data": result["days_with_data"]}


def store_calculated_bio_age(
    session: Session, user_id: str, week_start: date, value: Optional[float]
) -> bool:
    """Record biological_age_calculator's own result against the week whose
    stored inputs produced it (migration 019's `calculated_bio_age`). A
    no-op, returning False, when there is no row for that week to attach it
    to (e.g. the calculation ran entirely from request overrides with no
    matching stored week) or when there is no number to store.
    """
    if value is None:
        return False
    updated = session.execute(
        text(f"UPDATE {TABLE} SET calculated_bio_age = :v WHERE user_id = :uid AND week_start = :ws"),
        {"v": value, "uid": user_id, "ws": week_start},
    ).rowcount
    return bool(updated)


def prune(session: Session, user_id: Optional[str] = None, today: Optional[date] = None, keep: int = WEEKS_KEPT) -> int:
    """Delete rows older than the last `keep` weeks (one user, or all). Returns the count."""
    monday, _ = week_bounds(today or date.today())
    cutoff = monday - timedelta(weeks=keep - 1)
    clause = "AND user_id = :uid" if user_id else ""
    params: dict[str, Any] = {"cutoff": cutoff}
    if user_id:
        params["uid"] = user_id
    return session.execute(text(f"DELETE FROM {TABLE} WHERE week_start < :cutoff {clause}"), params).rowcount


def refresh_recent_weeks(session: Session, user_id: str, today: Optional[date] = None) -> None:
    """This week and last week (new data can still land in last week), then
    drop the weeks that have aged out."""
    today = today or date.today()
    for day in (today - timedelta(days=7), today):
        refresh_week(session, user_id, day, today=today)
    prune(session, user_id, today)


def load_weeks(session: Session, user_id: str, weeks: int) -> list[dict[str, Any]]:
    """Stored rows, newest week first. `calculated_bio_age` is an output
    (biological_age_calculator's own last result for that week, written by
    store_calculated_bio_age), not one of the 12 inputs — read here but
    deliberately excluded from COLUMNS, which refresh_week() uses to
    recompute and overwrite the inputs only.
    """
    rows = session.execute(
        text(
            f"SELECT week_start, week_end, days_in_window, days_with_data, calculated_bio_age, "
            f"{', '.join(COLUMNS)} "
            f"FROM {TABLE} WHERE user_id = :uid ORDER BY week_start DESC LIMIT :n"
        ),
        {"uid": user_id, "n": weeks},
    ).mappings().all()
    result = []
    for row in rows:
        item = {}
        for key, value in row.items():
            if key == "days_with_data":
                value = json.loads(value) if isinstance(value, (str, bytes)) else (value or {})
            elif hasattr(value, "isoformat"):
                value = value.isoformat()
            elif value is not None and key not in (
                "week_start", "week_end", "gender", "activity_type", "activity_type_raw", "fitness_level"
            ):
                value = float(value) if key not in ("age", "days_in_window") else int(value)
            item[key] = value
        result.append(item)
    return result
