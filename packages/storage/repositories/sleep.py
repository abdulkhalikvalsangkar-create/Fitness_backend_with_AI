"""Sleep settings, daily rows and the habit journal, scoped to one user.

SQL is portable (update, then insert) so the flow is tested against SQLite.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timezone
from typing import Any, Mapping, Optional

from sqlalchemy import text
from sqlalchemy.orm import Session

from packages.health import sleep as maths

# Column names are fixed here; nothing from a request is ever put into SQL.
DAY_COLUMNS = (
    "time_asleep_mins", "time_in_bed_mins", "nap_mins", "latency_mins",
    "deep_mins", "rem_mins", "light_mins", "awake_mins", "bed_time", "wake_time",
    "synced_score", "sleep_score", "sleep_bank_mins", "sleep_debt_mins",
    "sleep_needed_mins", "strain_score",
)


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _as_date(value: Any) -> date:
    """MySQL returns dates, SQLite strings."""
    return value if isinstance(value, date) else date.fromisoformat(str(value))


class SleepRepository:
    def __init__(self, session: Session, user_id: str) -> None:
        self.session = session
        self.user_id = user_id

    # -- settings ----------------------------------------------------------

    def settings(self) -> dict[str, Any]:
        row = self.session.execute(
            text(
                "SELECT sleep_goal_mins, wake_alarm_time, avg_sleep_efficiency "
                "FROM user_sleep_settings WHERE user_id = :uid"
            ),
            {"uid": self.user_id},
        ).mappings().first()
        if not row:
            return {
                "sleep_goal_mins": maths.DEFAULT_GOAL_MINS,
                "wake_alarm_time": None,
                "avg_sleep_efficiency": maths.DEFAULT_EFFICIENCY,
            }
        return {
            "sleep_goal_mins": int(row["sleep_goal_mins"]),
            "wake_alarm_time": row["wake_alarm_time"],
            "avg_sleep_efficiency": float(row["avg_sleep_efficiency"]),
        }

    def save_settings(self, values: Mapping[str, Any]) -> dict[str, Any]:
        merged = {**self.settings(), **values}
        params = {
            "uid": self.user_id,
            "goal": merged["sleep_goal_mins"],
            "alarm": merged["wake_alarm_time"],
            "eff": merged["avg_sleep_efficiency"],
            "now": _now(),
        }
        updated = self.session.execute(
            text(
                "UPDATE user_sleep_settings SET sleep_goal_mins = :goal, wake_alarm_time = :alarm, "
                "avg_sleep_efficiency = :eff, updated_at = :now WHERE user_id = :uid"
            ),
            params,
        ).rowcount
        if not updated:
            self.session.execute(
                text(
                    "INSERT INTO user_sleep_settings (user_id, sleep_goal_mins, wake_alarm_time, "
                    "avg_sleep_efficiency, updated_at) VALUES (:uid, :goal, :alarm, :eff, :now)"
                ),
                params,
            )
        return merged

    # -- days --------------------------------------------------------------

    def nights(self, since: date, through: date) -> dict[date, dict[str, Any]]:
        rows = self.session.execute(
            text(
                f"SELECT sleep_date, {', '.join(DAY_COLUMNS)} FROM daily_sleep_summary "
                "WHERE user_id = :uid AND sleep_date BETWEEN :since AND :through"
            ),
            {"uid": self.user_id, "since": since, "through": through},
        ).mappings().all()
        result = {}
        for row in rows:
            data = dict(row)
            for key in ("synced_score", "sleep_score", "strain_score"):
                data[key] = None if data[key] is None else float(data[key])
            result[_as_date(data.pop("sleep_date"))] = data
        return result

    def write_day(self, day: date, values: Mapping[str, Any]) -> None:
        """Set only the given columns; the rest of the day's row is kept."""
        columns = [c for c in DAY_COLUMNS if c in values]
        params = {c: values[c] for c in columns}
        params.update(uid=self.user_id, day=day, now=_now())
        assignments = ", ".join([f"{c} = :{c}" for c in columns] + ["updated_at = :now"])
        updated = self.session.execute(
            text(
                f"UPDATE daily_sleep_summary SET {assignments} "
                "WHERE user_id = :uid AND sleep_date = :day"
            ),
            params,
        ).rowcount
        if not updated:
            names = ", ".join(["user_id", "sleep_date", *columns, "updated_at"])
            marks = ", ".join([":uid", ":day", *[f":{c}" for c in columns], ":now"])
            self.session.execute(
                text(f"INSERT INTO daily_sleep_summary ({names}) VALUES ({marks})"), params
            )

    # -- raw sessions ------------------------------------------------------

    def save_session(
        self, start: str, end: str, day: date, source: Optional[str], stages: list[dict[str, str]]
    ) -> None:
        """Store one device session; sending the same start again replaces it."""
        params = {
            "uid": self.user_id, "start": start, "end": end, "day": day,
            "source": source, "stages": json.dumps(stages), "now": _now(),
        }
        self.session.execute(
            text("DELETE FROM sleep_session WHERE user_id = :uid AND start_time = :start"), params
        )
        self.session.execute(
            text(
                "INSERT INTO sleep_session (user_id, start_time, end_time, sleep_date, source, "
                "stages_json, updated_at) VALUES (:uid, :start, :end, :day, :source, :stages, :now)"
            ),
            params,
        )

    def sessions(self, day: date) -> list[dict[str, Any]]:
        rows = self.session.execute(
            text(
                "SELECT start_time, end_time, stages_json FROM sleep_session "
                "WHERE user_id = :uid AND sleep_date = :day"
            ),
            {"uid": self.user_id, "day": day},
        ).mappings().all()
        return [
            {
                "start": datetime.fromisoformat(r["start_time"]),
                "end": datetime.fromisoformat(r["end_time"]),
                "stages": [
                    (s["stage"], datetime.fromisoformat(s["start"]), datetime.fromisoformat(s["end"]))
                    for s in json.loads(r["stages_json"])
                ],
            }
            for r in rows
        ]

    # -- habits ------------------------------------------------------------

    def set_habit(self, day: date, key: str, value: Optional[bool], source: str) -> bool:
        """Save one answer (None removes it). A manual answer outranks detection."""
        params = {"uid": self.user_id, "day": day, "key": key}
        where = "WHERE user_id = :uid AND log_date = :day AND habit_key = :key"
        current = self.session.execute(text(f"SELECT source FROM habit_logs {where}"), params).scalar()
        if source == "auto" and current == "manual":
            return False
        if value is None:
            self.session.execute(text(f"DELETE FROM habit_logs {where}"), params)
            return True
        params.update(value=1 if value else 0, source=source, now=_now())
        if current is None:
            self.session.execute(
                text(
                    "INSERT INTO habit_logs (user_id, log_date, habit_key, habit_value, source, logged_at) "
                    "VALUES (:uid, :day, :key, :value, :source, :now)"
                ),
                params,
            )
        else:
            self.session.execute(
                text(f"UPDATE habit_logs SET habit_value = :value, source = :source, logged_at = :now {where}"),
                params,
            )
        return True

    def habits(self, since: date, through: date) -> list[dict[str, Any]]:
        rows = self.session.execute(
            text(
                "SELECT log_date, habit_key, habit_value, source FROM habit_logs "
                "WHERE user_id = :uid AND log_date BETWEEN :since AND :through"
            ),
            {"uid": self.user_id, "since": since, "through": through},
        ).mappings().all()
        return [{**dict(r), "log_date": _as_date(r["log_date"])} for r in rows]
