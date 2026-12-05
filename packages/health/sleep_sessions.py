"""Turn raw Health Connect / HealthKit sleep sessions into one day's numbers.

Times keep the offset the device sent, so "which day" and "afternoon" mean the
user's own clock.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Optional

ASLEEP = {"sleeping", "light", "deep", "rem", "asleep", "asleep_unspecified", "asleep_core", "asleep_deep", "asleep_rem"}
AWAKE = {"awake", "awake_in_bed", "out_of_bed"}
STAGES = ASLEEP | AWAKE | {"in_bed", "unknown"}
_GROUP = {
    "deep": "deep", "asleep_deep": "deep", "rem": "rem", "asleep_rem": "rem",
    "light": "light", "asleep_core": "light", "awake": "awake", "awake_in_bed": "awake",
}

NAP_FROM_HOUR, NAP_UNTIL_HOUR, NAP_MAX_MINS = 10, 18, 180
HABIT_NAP_MAX_MINS = 45

# A session: {"start": datetime, "end": datetime, "stages": [(name, start, end)]}
Session = dict[str, Any]


def _mins(start: datetime, end: datetime) -> float:
    return (end - start).total_seconds() / 60


def _asleep_mins(session: Session) -> float:
    stages = session["stages"]
    if not stages:
        return _mins(session["start"], session["end"])
    return sum(_mins(s, e) for name, s, e in stages if name in ASLEEP)


def is_nap(session: Session) -> bool:
    start = session["start"]
    return (
        NAP_FROM_HOUR <= start.hour < NAP_UNTIL_HOUR
        and _mins(start, session["end"]) < NAP_MAX_MINS
    )


def belongs_to(session: Session) -> date:
    """A nap counts on the day it is taken; a night on the morning it ends."""
    return session["start"].date() if is_nap(session) else session["end"].date()


def _without_overlaps(sessions: list[Session]) -> list[Session]:
    """A watch and a phone both record the same night: keep the most detailed."""
    kept: list[Session] = []
    ranked = sorted(sessions, key=lambda s: (len(s["stages"]), _mins(s["start"], s["end"])), reverse=True)
    for candidate in ranked:
        if all(candidate["end"] <= k["start"] or candidate["start"] >= k["end"] for k in kept):
            kept.append(candidate)
    return sorted(kept, key=lambda s: s["start"])


def _latency(night: Session) -> Optional[int]:
    """First asleep stage minus in-bed start, only if the device marked in-bed."""
    asleep = [s for name, s, _ in night["stages"] if name in ASLEEP]
    in_bed = [s for name, s, _ in night["stages"] if name in {"in_bed", "awake_in_bed"}]
    if not asleep or not in_bed or min(in_bed) >= min(asleep):
        return None
    return int(round(_mins(min(in_bed), min(asleep)))) or None


def summarise(sessions: list[Session], day: date) -> dict[str, Any]:
    """The day's columns from every stored session that belongs to `day`."""
    mine = _without_overlaps([s for s in sessions if belongs_to(s) == day])
    nights = [s for s in mine if not is_nap(s)]
    naps = [s for s in mine if is_nap(s)]
    result: dict[str, Any] = {"nap_mins": int(round(sum(_asleep_mins(s) for s in naps)))}
    if not nights:
        return result

    totals: dict[str, float] = {}
    for night in nights:
        for name, start, end in night["stages"]:
            if name in _GROUP:
                totals[_GROUP[name]] = totals.get(_GROUP[name], 0) + _mins(start, end)

    asleep = int(round(sum(_asleep_mins(s) for s in nights)))
    # Without stages there is no telling time in bed apart from time asleep.
    staged = all(s["stages"] for s in nights)
    in_bed = int(round(sum(_mins(s["start"], s["end"]) for s in nights))) if staged else None
    main = max(nights, key=_asleep_mins)
    result.update(
        time_asleep_mins=asleep,
        time_in_bed_mins=None if in_bed is None else max(in_bed, asleep),
        latency_mins=_latency(main),
        bed_time=main["start"].isoformat(timespec="seconds"),
        wake_time=main["end"].isoformat(timespec="seconds"),
        **{f"{g}_mins": int(round(totals[g])) if g in totals else None for g in ("deep", "rem", "light", "awake")},
    )
    return result


def took_afternoon_nap(sessions: list[Session], day: date) -> bool:
    return any(
        is_nap(s) and s["start"].date() == day and 12 <= s["start"].hour < 17
        and _mins(s["start"], s["end"]) < HABIT_NAP_MAX_MINS
        for s in sessions
    )
