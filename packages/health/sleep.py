"""Sleep Intelligence maths (Sleep Feature Research, sections 2 and 4).

Pure functions, no database, so every formula is testable on its own.

Date convention: a day's row is dated by the **morning the user woke up**. For
the plan for tonight on date D, "Day -1" is the night just slept (dated D).
The naps that count with a night are the ones taken the day before it, which
leaves D's own naps to be subtracted from tonight's need - never counted twice.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Mapping, Optional

DEFAULT_GOAL_MINS = 480
DEFAULT_EFFICIENCY = 0.90
BANK_WEIGHTS = (1.00, 0.85, 0.70, 0.55, 0.40, 0.25, 0.15)  # Day -1 .. Day -7
BANK_MAX = 120
BANK_MIN = -600
DEBT_NIGHTS = 4
WIND_DOWN_MINS = 45

IMPACT_WINDOW_DAYS = 90
IMPACT_MIN_DAYS = 5
IMPACT_SIGNIFICANT = 2

AUTO_HABITS = {"evening_walk": "Evening walk or workout", "afternoon_nap": "Short afternoon nap"}
MANUAL_HABITS = {
    "late_dinner": "Late dinner",
    "caffeine_after_2pm": "Caffeine after 2 PM",
    "screen_time_before_bed": "Screen time before bed",
    "hydration_before_bed": "Hydration close to bed",
}
HABITS = {**MANUAL_HABITS, **AUTO_HABITS}

# `nights` maps a date to that day's stored row; any field may be missing.
Nights = Mapping[date, Mapping[str, Any]]


def sleep_bank(nights: Nights, on: date, goal_mins: int) -> tuple[int, list[dict[str, Any]]]:
    """(capped 7-night weighted balance, the nights behind it, newest first).

    A night with no sleep data counts as zero difference: a missing sync is not
    the user's debt.
    """
    total = 0.0
    breakdown: list[dict[str, Any]] = []
    for offset, weight in enumerate(BANK_WEIGHTS):
        day = on - timedelta(days=offset)
        asleep = (nights.get(day) or {}).get("time_asleep_mins")
        naps = (nights.get(day - timedelta(days=1)) or {}).get("nap_mins") or 0
        diff = None if asleep is None else int(asleep) + int(naps) - goal_mins
        total += (diff or 0) * weight
        breakdown.append(
            {"date": day.isoformat(), "weight": weight, "diff_mins": diff,
             "time_asleep_mins": asleep, "nap_mins": int(naps)}
        )
    return int(round(max(BANK_MIN, min(BANK_MAX, total)))), breakdown


def sleep_debt(bank_mins: int) -> int:
    """Tonight's share of a negative balance. A surplus never lowers the goal."""
    return int(round(-bank_mins / DEBT_NIGHTS)) if bank_mins < 0 else 0


def strain_bonus(strain: Optional[float]) -> int:
    if strain is None or strain < 10:
        return 0
    if strain < 14:
        return 15
    if strain < 18:
        return 30
    # "+45 to +60" for 18-21: linear across that band.
    return int(round(45 + min(strain - 18, 3) * 5))


def sleep_needed(goal_mins: int, debt_mins: int, bonus_mins: int, nap_mins: int) -> int:
    return max(0, goal_mins + debt_mins + bonus_mins - nap_mins)


def efficiency(nights: Nights, on: date, fallback: float = DEFAULT_EFFICIENCY) -> float:
    """Average asleep / in-bed over the last 14 nights; needs at least 3."""
    ratios = []
    for offset in range(14):
        row = nights.get(on - timedelta(days=offset)) or {}
        asleep, in_bed = row.get("time_asleep_mins"), row.get("time_in_bed_mins")
        if asleep and in_bed:
            ratios.append(min(1.0, asleep / in_bed))
    if len(ratios) < 3:
        return fallback
    return round(max(0.70, sum(ratios) / len(ratios)), 3)


def _clock(minutes: int) -> str:
    minutes %= 24 * 60
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def schedule(wake_alarm: Optional[str], needed_mins: int, eff: float) -> dict[str, Any]:
    """Time in bed required, and when to start. Clock times are None without an alarm."""
    in_bed = int(round(needed_mins / eff))
    result: dict[str, Any] = {
        "time_in_bed_needed_mins": in_bed, "target_bedtime": None, "wind_down_time": None,
    }
    if wake_alarm:
        hours, minutes = (int(part) for part in wake_alarm.split(":")[:2])
        bedtime = hours * 60 + minutes - in_bed
        result["target_bedtime"] = _clock(bedtime)
        result["wind_down_time"] = _clock(bedtime - WIND_DOWN_MINS)
    return result


def habit_impacts(
    logs: list[Mapping[str, Any]], scores: Mapping[date, float], on: date
) -> list[dict[str, Any]]:
    """Sleep score after days with a habit versus days without it.

    A habit logged on day H is compared with the night that followed it, whose
    row is dated H+1. Days whose following night has no score are not counted.
    Nothing is shown until there are 5 of each.
    """
    since = on - timedelta(days=IMPACT_WINDOW_DAYS)
    seen: dict[str, dict[bool, list[float]]] = {}
    for log in logs:
        key, day = log["habit_key"], log["log_date"]
        if key not in HABITS or not since <= day <= on:
            continue
        bucket = seen.setdefault(key, {True: [], False: []})
        score = scores.get(day + timedelta(days=1))
        if score is not None:
            bucket[bool(log["habit_value"])].append(float(score))

    results = []
    for key, label in HABITS.items():
        if key not in seen:
            continue
        yes, no = seen[key][True], seen[key][False]
        item: dict[str, Any] = {
            "habit_key": key, "label": label, "yes_count": len(yes), "no_count": len(no),
        }
        missing = max(0, IMPACT_MIN_DAYS - len(yes)) + max(0, IMPACT_MIN_DAYS - len(no))
        if missing:
            item.update(status="locked", impact_percent=None, days_remaining=missing, significant=False)
        else:
            impact = int(round(sum(yes) / len(yes) - sum(no) / len(no)))
            item.update(
                status="unlocked", impact_percent=impact, days_remaining=0,
                significant=abs(impact) >= IMPACT_SIGNIFICANT,
            )
        results.append(item)

    # Biggest unlocked effects first, then the ones closest to unlocking.
    results.sort(key=lambda r: (r["status"] != "unlocked", -abs(r["impact_percent"] or 0), r["days_remaining"]))
    return results
