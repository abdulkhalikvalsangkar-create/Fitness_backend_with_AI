"""Sleep screen actions: sleep.settings, sleep.sync, sleep.habits, sleep.summary.

The research document names REST paths (/sleep/sync ...). This API is a single
`POST /` dispatched by `action` (only `/` reaches the app on the host), so the
same three endpoints, plus settings, are actions.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from typing import Any, Optional

from fastapi import HTTPException
from sqlalchemy.orm import Session

from apps.api.actions import action
from apps.api.security import Principal
from packages.health import build_dashboard
from packages.health import sleep as maths
from packages.health import sleep_sessions
from packages.health.scores import sleep_score
from packages.storage.repositories.health import HealthRepository
from packages.storage.repositories.sleep import SleepRepository
from packages.storage.repositories.users import UserRepository

MAX_SYNC_DAYS = 90
# Same source as the old `sync` uses for Health Connect data, so a sleep value
# overwrites the older row for that day instead of sitting beside it.
METRIC_SOURCE = "health_connect"
MAX_SESSIONS = 300
MAX_STAGES = 500
_ALARM_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def _bad(message: str) -> HTTPException:
    return HTTPException(status_code=400, detail=message)


def _day(value: Any, field: str = "date") -> date:
    try:
        parsed = date.fromisoformat(str(value))
    except ValueError as exc:
        raise _bad(f"{field}: expected YYYY-MM-DD") from exc
    # One day of slack: the app's local date can be ahead of the server's.
    if parsed > date.today() + timedelta(days=1):
        raise _bad(f"{field} cannot be in the future")
    return parsed


def _minutes(value: Any, field: str, maximum: int = 1440) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= maximum:
        raise _bad(f"{field} must be a number of minutes from 0 to {maximum}")
    return int(round(value))


def _habit_map(value: Any, field: str) -> dict[str, Optional[bool]]:
    if not isinstance(value, dict):
        raise _bad(f"{field} must be an object of habit_key to true/false")
    for key, answer in value.items():
        if key not in maths.HABITS:
            raise _bad(f"unknown habit '{key}'; use one of: {', '.join(maths.HABITS)}")
        if answer is not None and not isinstance(answer, bool):
            raise _bad(f"{field}.{key} must be true, false or null")
    return value


def _strain(health: HealthRepository, on: date) -> Optional[float]:
    """The same strain the dashboard shows, so the two screens agree."""
    return build_dashboard(
        on=on,
        metric_points=health.dashboard_metric_points(on),
        activity_days=health.dashboard_activity_days(on),
    )["strain"]["value"]


def _plan(repo: SleepRepository, health: HealthRepository, on: date, settings: dict) -> dict[str, Any]:
    """Bank, debt, bonus and need for one date, from the stored rows."""
    nights = repo.nights(on - timedelta(days=14), on)
    goal = settings["sleep_goal_mins"]
    bank, breakdown = maths.sleep_bank(nights, on, goal)
    debt = maths.sleep_debt(bank)
    strain = _strain(health, on)
    bonus = maths.strain_bonus(strain)
    today = nights.get(on) or {}
    naps = today.get("nap_mins") or 0
    needed = maths.sleep_needed(goal, debt, bonus, naps)
    return {
        "nights": nights, "today": today, "breakdown": breakdown, "bank": bank, "debt": debt,
        "strain": strain, "bonus": bonus, "naps": naps, "needed": needed,
    }


@action("sleep.settings")
def handle_sleep_settings(body: dict, principal: Principal, session: Session) -> dict[str, Any]:
    """Read the sleep goal and wake alarm; set whichever fields are sent."""
    repo = SleepRepository(session, principal.user_id)
    changes: dict[str, Any] = {}
    if body.get("sleep_goal_mins") is not None:
        goal = _minutes(body["sleep_goal_mins"], "sleep_goal_mins", maximum=720)
        if goal < 240:
            raise _bad("sleep_goal_mins must be between 240 and 720")
        changes["sleep_goal_mins"] = goal
    if "wake_alarm_time" in body:
        alarm = body["wake_alarm_time"]
        if alarm is not None and not (isinstance(alarm, str) and _ALARM_RE.match(alarm)):
            raise _bad("wake_alarm_time must be HH:MM (24-hour) or null")
        changes["wake_alarm_time"] = alarm
    if changes:
        UserRepository(session).upsert(principal.user_id)
        settings = repo.save_settings(changes)
    else:
        settings = repo.settings()
    return {"action": "sleep.settings", **settings}


def _day_values(item: dict) -> dict[str, Any]:
    """Only the fields the app actually sent, validated."""
    values: dict[str, Any] = {}
    for field in ("time_asleep_mins", "time_in_bed_mins", "nap_mins"):
        if field in item:
            values[field] = _minutes(item[field], field)
    if "latency_mins" in item:
        # "Never display 0m": a zero means the device did not measure it.
        values["latency_mins"] = _minutes(item["latency_mins"], "latency_mins", maximum=600) or None
    if "stages" in item:
        stages = item["stages"] or {}
        if not isinstance(stages, dict):
            raise _bad("stages must be an object")
        for name in ("deep_mins", "rem_mins", "light_mins", "awake_mins"):
            values[name] = _minutes(stages.get(name), f"stages.{name}")
    for field in ("bed_time", "wake_time"):
        if field in item:
            value = item[field]
            if value is not None and (not isinstance(value, str) or len(value) > 32):
                raise _bad(f"{field} must be an ISO date-time string")
            values[field] = value
    if "sleep_score" in item:
        score = item["sleep_score"]
        if score is not None and (not isinstance(score, (int, float)) or not 0 <= score <= 100):
            raise _bad("sleep_score must be from 0 to 100")
        values["synced_score"] = score

    asleep, in_bed = values.get("time_asleep_mins"), values.get("time_in_bed_mins")
    if asleep is not None and in_bed is not None and asleep > in_bed:
        raise _bad("time_asleep_mins cannot exceed time_in_bed_mins")
    return values


def _moment(value: Any, field: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError as exc:
        raise _bad(f"{field}: expected an ISO 8601 date-time") from exc
    if parsed.tzinfo is None:
        raise _bad(f"{field} needs a UTC offset, e.g. +05:30")
    return parsed


def _span(item: Any, field: str) -> tuple[datetime, datetime]:
    if not isinstance(item, dict):
        raise _bad(f"{field} must be an object")
    start, end = _moment(item.get("start"), f"{field}.start"), _moment(item.get("end"), f"{field}.end")
    if not timedelta(0) < end - start <= timedelta(hours=24):
        raise _bad(f"{field}: end must be after start, within 24 hours")
    return start, end


def _session(item: Any, field: str) -> dict[str, Any]:
    start, end = _span(item, field)
    raw = item.get("stages") or []
    if not isinstance(raw, list) or len(raw) > MAX_STAGES:
        raise _bad(f"{field}.stages must be a list of at most {MAX_STAGES}")
    stages = []
    for index, stage in enumerate(raw):
        where = f"{field}.stages[{index}]"
        stage_start, stage_end = _span(stage, where)
        name = str(stage.get("stage") or "").lower()
        if name not in sleep_sessions.STAGES:
            raise _bad(f"{where}.stage must be one of: {', '.join(sorted(sleep_sessions.STAGES))}")
        stages.append((name, stage_start, stage_end))
    source = item.get("source")
    parsed = {"start": start, "end": end, "stages": stages,
              "source": str(source)[:64] if source else None}
    _day(sleep_sessions.belongs_to(parsed).isoformat(), field)
    return parsed


def _store_sessions(repo: SleepRepository, sessions: list[dict]) -> list[tuple[date, dict, dict]]:
    """Save raw sessions, then rebuild each touched day from everything stored."""
    touched = set()
    for item in sessions:
        day = sleep_sessions.belongs_to(item)
        touched.add(day)
        repo.save_session(
            item["start"].isoformat(), item["end"].isoformat(), day, item["source"],
            [{"stage": n, "start": s.isoformat(), "end": e.isoformat()} for n, s, e in item["stages"]],
        )
    rebuilt = []
    for day in sorted(touched):
        stored = repo.sessions(day)
        habits = {"afternoon_nap": True} if sleep_sessions.took_afternoon_nap(stored, day) else {}
        rebuilt.append((day, sleep_sessions.summarise(stored, day), habits))
    return rebuilt


@action("sleep.sync")
def handle_sleep_sync(body: dict, principal: Principal, session: Session) -> dict[str, Any]:
    """Store device sleep sessions (or daily totals) and recalculate.

    `sessions` is preferred: the raw records are kept and the backend does the
    arithmetic. `days` takes totals the app worked out itself.
    """
    items = body.get("days") or []
    raw_sessions = body.get("sessions") or []
    if not isinstance(items, list) or not isinstance(raw_sessions, list) or not (items or raw_sessions):
        raise _bad("send sessions or days as a non-empty list")
    if len(raw_sessions) > MAX_SESSIONS:
        raise _bad(f"at most {MAX_SESSIONS} sessions per call")
    if len(items) > MAX_SYNC_DAYS:
        raise _bad(f"at most {MAX_SYNC_DAYS} days per call")

    # Validate everything before writing anything.
    sessions = [_session(item, f"sessions[{i}]") for i, item in enumerate(raw_sessions)]
    parsed = []
    for item in items:
        if not isinstance(item, dict):
            raise _bad("each entry of days must be an object")
        parsed.append(
            (_day(item.get("date")), _day_values(item), _habit_map(item.get("habits") or {}, "habits"))
        )
    for _, _, habits in parsed:
        if any(key not in maths.AUTO_HABITS for key in habits):
            raise _bad(f"sleep.sync accepts only auto-detected habits: {', '.join(maths.AUTO_HABITS)}")

    UserRepository(session).upsert(principal.user_id)
    repo = SleepRepository(session, principal.user_id)
    health = HealthRepository(session, principal.user_id)
    # Session-derived numbers go last, so they win over app totals for a day.
    parsed += _store_sessions(repo, sessions)

    for day, values, habits in parsed:
        merged = {**(repo.nights(day, day).get(day) or {}), **values}
        hours = None
        if merged.get("time_asleep_mins") is not None:
            hours = round(merged["time_asleep_mins"] / 60, 2)
        synced = merged.get("synced_score")
        score = synced if synced is not None else sleep_score(hours)
        repo.write_day(day, {**values, "sleep_score": score})
        for key, answer in habits.items():
            repo.set_habit(day, key, answer, "auto")
        # Keep the dashboard, recovery score and assistant on the same data.
        if "time_asleep_mins" in values and hours is not None:
            health.record_metric("sleep_hours", hours, "h", measured_on=day, source=METRIC_SOURCE)
        if values.get("synced_score") is not None:
            health.record_metric("sleep", values["synced_score"], "score", measured_on=day, source=METRIC_SOURCE)

    # A night affects the balance of the following week, so refresh those rows.
    settings = repo.settings()
    synced_days = [day for day, _, _ in parsed]
    stored = repo.nights(min(synced_days), max(synced_days) + timedelta(days=7))
    affected = sorted(
        d for d in stored if any(0 <= (d - s).days <= 7 for s in synced_days)
    )
    for day in affected:
        plan = _plan(repo, health, day, settings)
        repo.write_day(
            day,
            {"sleep_bank_mins": plan["bank"], "sleep_debt_mins": plan["debt"],
             "sleep_needed_mins": plan["needed"], "strain_score": plan["strain"]},
        )

    return {"action": "sleep.sync", "synced_days": len({day for day, _, _ in parsed}), "stored_sessions": len(sessions), "recalculated_days": len(affected)}


@action("sleep.habits")
def handle_sleep_habits(body: dict, principal: Principal, session: Session) -> dict[str, Any]:
    """Save the daily Yes/No journal for one date. null clears an answer."""
    day = _day(body.get("date"))
    habits = _habit_map(body.get("habits"), "habits")
    if not habits:
        raise _bad("habits must not be empty")
    UserRepository(session).upsert(principal.user_id)
    repo = SleepRepository(session, principal.user_id)
    for key, answer in habits.items():
        repo.set_habit(day, key, answer, "manual")
    return {"action": "sleep.habits", "date": day.isoformat(), "saved": len(habits)}


@action("sleep.summary")
def handle_sleep_summary(body: dict, principal: Principal, session: Session) -> dict[str, Any]:
    """Everything the Sleep screen needs for one date. Computed live."""
    on = _day(body.get("date")) if body.get("date") else date.today()
    repo = SleepRepository(session, principal.user_id)
    health = HealthRepository(session, principal.user_id)
    settings = repo.settings()
    plan = _plan(repo, health, on, settings)
    today = plan["today"]

    asleep, in_bed = today.get("time_asleep_mins"), today.get("time_in_bed_mins")
    stages = {name: today.get(f"{name}_mins") for name in ("deep", "rem", "light", "awake")}
    staged = sum(v or 0 for v in stages.values())
    eff = maths.efficiency(plan["nights"], on, settings["avg_sleep_efficiency"])

    since = on - timedelta(days=maths.IMPACT_WINDOW_DAYS)
    scores = {
        d: row["sleep_score"]
        for d, row in repo.nights(since, on + timedelta(days=1)).items()
        if row.get("sleep_score") is not None
    }
    journal = repo.habits(since, on)

    return {
        "action": "sleep.summary",
        "date": on.isoformat(),
        "has_data": asleep is not None,
        "sleep_score": today.get("sleep_score"),
        "time_asleep_mins": asleep,
        "time_in_bed_mins": in_bed,
        "sleep_efficiency": round(min(1.0, asleep / in_bed), 3) if asleep and in_bed else None,
        "latency_mins": today.get("latency_mins"),
        "bed_time": today.get("bed_time"),
        "wake_time": today.get("wake_time"),
        "stages": None if not staged else {
            name: None if value is None else {"mins": value, "percent": round(100 * value / staged)}
            for name, value in stages.items()
        },
        "sleep_goal_mins": settings["sleep_goal_mins"],
        "sleep_bank_mins": plan["bank"],
        "tonight_sleep_debt_mins": plan["debt"],
        "strain_score": plan["strain"],
        "strain_bonus_mins": plan["bonus"],
        "today_nap_mins": plan["naps"],
        "sleep_needed_mins": plan["needed"],
        "avg_sleep_efficiency": eff,
        "wake_alarm_time": settings["wake_alarm_time"],
        **maths.schedule(settings["wake_alarm_time"], plan["needed"], eff),
        "bank_nights": plan["breakdown"],
        "habits_today": {h["habit_key"]: bool(h["habit_value"]) for h in journal if h["log_date"] == on},
        # The evening before this morning: what affected the night just slept.
        "habits_last_night": {
            h["habit_key"]: bool(h["habit_value"])
            for h in journal
            if h["log_date"] == on - timedelta(days=1)
        },
        "what_affected_sleep": maths.habit_impacts(journal, scores, on),
    }
