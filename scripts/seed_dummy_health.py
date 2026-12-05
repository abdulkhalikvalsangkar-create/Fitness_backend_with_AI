"""Fill a TEST account with 14 days of made-up sleep and activity, or remove it.

    python scripts/seed_dummy_health.py test@example.com
    python scripts/seed_dummy_health.py test@example.com --remove
    python scripts/seed_dummy_health.py test@example.com --wipe   # replace existing data

Goes through the real `sleep.sync`, `sleep.habits` and `health.sync` handlers,
so what the app then shows is what the backend really calculates. Refuses to
seed an account that already has health data: the dummy values would mix with,
or overwrite, the real ones, and `--remove` could not tell them apart.
`--wipe` first deletes that health data (after a backup file and a retyped
email). Account, profile, chat and medical records are never touched.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date, datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import text  # noqa: E402

from apps.api import actions  # noqa: E402,F401  (registers the handlers)
from apps.api.health_actions import handle_health_sync  # noqa: E402
from apps.api.security import Principal  # noqa: E402
from apps.api.sleep_actions import (  # noqa: E402
    handle_sleep_habits,
    handle_sleep_settings,
    handle_sleep_summary,
    handle_sleep_sync,
)
from packages.storage.db import session_scope  # noqa: E402

DAYS = 14
IST = timezone(timedelta(hours=5, minutes=30))
SOURCE = "dummy"

# table -> date column; everything the seeding writes, apart from settings.
TABLES = {
    "daily_sleep_summary": "sleep_date",
    "sleep_session": "sleep_date",
    "habit_logs": "log_date",
    "health_sample": "sample_date",
    "health_metric": "measured_on",
    "activity_session": "DATE(started_at)",
}


def moment(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=IST)


def night(woke: date, late_dinner: bool) -> dict:
    """Shorter, later sleep after a late dinner, so the habit impact shows."""
    index = woke.toordinal() % 3
    start = moment(woke - timedelta(days=1), 23, 45 if late_dinner else 0)
    end = moment(woke, 6, 15 + index * 10)
    latency = 18 if late_dinner else 8
    asleep = start + timedelta(minutes=latency)
    deep = asleep + timedelta(minutes=170)
    rem = deep + timedelta(minutes=55 if late_dinner else 90)
    stages = [("awake_in_bed", start, asleep), ("light", asleep, deep), ("deep", deep, rem), ("rem", rem, end)]
    return {
        "start": start.isoformat(), "end": end.isoformat(), "source": SOURCE,
        "stages": [{"stage": n, "start": s.isoformat(), "end": e.isoformat()} for n, s, e in stages],
    }


def seed(session, principal: Principal, today: date) -> None:
    handle_sleep_settings({"sleep_goal_mins": 480, "wake_alarm_time": "06:30"}, principal, session)
    sessions, samples, workouts = [], [], []
    for back in range(DAYS - 1, -1, -1):
        day = today - timedelta(days=back)
        late = (day - timedelta(days=1)).toordinal() % 2 == 0
        sessions.append(night(day, late))
        for metric, hour, value in (
            ("steps", 9, 3000 + back * 150),
            ("hrv", 3, 48 + back % 6 * 2),
            ("resting_heart_rate", 4, 56 + back % 4),
        ):
            samples.append({"metric": metric, "start": moment(day, hour).isoformat(),
                            "value": value, "source": SOURCE})
        if back:  # no workout later today than it may be now
            workouts.append({
                "activity_type": "walking", "start": moment(day, 18).isoformat(),
                "end": moment(day, 18, 20 + back % 3 * 15).isoformat(), "calories": 150 + back % 3 * 120,
            })

    handle_health_sync({"samples": samples, "workouts": workouts}, principal, session)
    handle_sleep_sync({"sessions": sessions}, principal, session)
    for back in range(DAYS, 0, -1):
        day = today - timedelta(days=back)
        late = day.toordinal() % 2 == 0
        handle_sleep_habits(
            {"date": day.isoformat(), "habits": {"late_dinner": late, "caffeine_after_2pm": back % 5 == 0}},
            principal, session,
        )


def existing_rows(session, user_id: str) -> dict[str, int]:
    counts = {
        table: session.execute(
            text(f"SELECT COUNT(*) FROM {table} WHERE user_id = :uid"), {"uid": user_id}
        ).scalar()
        for table in TABLES
    }
    return {table: count for table, count in counts.items() if count}


def wipe(session, user_id: str, backup_dir: str) -> str:
    """Save every health row to a private file, then delete it."""
    params = {"uid": user_id}
    backup = {
        table: [dict(r) for r in session.execute(
            text(f"SELECT * FROM {table} WHERE user_id = :uid"), params
        ).mappings()]
        for table in (*TABLES, "user_sleep_settings")
    }
    path = os.path.join(backup_dir, f"health_backup_{user_id}_{datetime.now():%Y%m%d_%H%M%S}.json")
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf8") as handle:
        json.dump(backup, handle, default=str, indent=1)
    for table, rows in backup.items():
        session.execute(text(f"DELETE FROM {table} WHERE user_id = :uid"), params)
        print(f"{table}: deleted {len(rows)}")
    return path


def remove(session, user_id: str, today: date) -> None:
    params = {"uid": user_id}
    # The marker proves this account was seeded here before anything is deleted.
    first, last = session.execute(
        text(f"SELECT MIN(sleep_date), MAX(sleep_date) FROM sleep_session "
             f"WHERE user_id = :uid AND source = '{SOURCE}'"),
        params,
    ).one()
    if first is None:
        raise SystemExit("No dummy data on this account; nothing removed.")
    params.update(since=date.fromisoformat(str(first)) - timedelta(days=2), through=date.fromisoformat(str(last)))
    for table, column in TABLES.items():
        removed = session.execute(
            text(f"DELETE FROM {table} WHERE user_id = :uid AND {column} BETWEEN :since AND :through"),
            params,
        ).rowcount
        print(f"{table}: removed {removed}")
    session.execute(text("DELETE FROM user_sleep_settings WHERE user_id = :uid"), params)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("email", help="email or user_id of a TEST account")
    parser.add_argument("--remove", action="store_true", help="delete the dummy data")
    parser.add_argument("--wipe", action="store_true", help="delete existing health data, then seed")
    args = parser.parse_args()
    today = date.today()

    with session_scope() as session:
        ids = session.execute(
            text("SELECT user_id FROM app_user WHERE email = :who OR user_id = :who"), {"who": args.email}
        ).scalars().all()
        if len(ids) != 1:
            raise SystemExit(
                f"Expected one account, found {len(ids)}: {', '.join(ids) or 'none'}. Pass the user_id."
            )
        user_id = ids[0]
        principal = Principal(user_id=user_id)

        if args.remove:
            remove(session, user_id, today)
            return

        found = existing_rows(session, user_id)
        if found and args.wipe:
            print(f"This will DELETE the health data of {args.email}: {found}")
            if input("Type it again to confirm: ").strip() != args.email:
                raise SystemExit("Not confirmed; nothing changed.")
            print("Backup saved to", wipe(session, user_id, os.path.expanduser("~")))
        elif found:
            raise SystemExit(f"This account already has health data {found}. Use a fresh test account.")
        seed(session, principal, today)
        summary = handle_sleep_summary({"date": today.isoformat()}, principal, session)

    print(f"Seeded {DAYS} days for user {user_id}.")
    for key in ("sleep_score", "time_asleep_mins", "latency_mins", "sleep_bank_mins",
                "tonight_sleep_debt_mins", "strain_score", "sleep_needed_mins", "target_bedtime"):
        print(f"  {key}: {summary[key]}")
    for habit in summary["what_affected_sleep"]:
        print(f"  {habit['habit_key']}: {habit['status']} {habit['impact_percent']}")


if __name__ == "__main__":
    main()
