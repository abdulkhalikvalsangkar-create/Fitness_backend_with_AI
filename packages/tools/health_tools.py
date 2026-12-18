"""Health data tools bound to one user (arch.md 6.2).

The prompt receives a *summary*; detail is reached through these. That is what
lets the payload stop carrying the whole dataset (arch.md P4) — the model asks
for what it needs instead of being handed everything.

The binding is structural: `HealthToolset(session, user_id)` constructs a
`HealthRepository` for that user, and every query inside it carries
`WHERE user_id = :uid`. There is no argument by which the model can name a
different user, because no tool takes one.
"""

from __future__ import annotations

import json
import logging
import math
from datetime import date, datetime, timedelta
from typing import Any, Callable, Optional

from sqlalchemy import text
from sqlalchemy.orm import Session

from packages.health import build_history

from packages.biological_age.biomarker_validator import convert_and_validate_many
from packages.biological_age.weekly_inputs import WEEKS_KEPT, load_weeks
from packages.storage.repositories.conversation import ConversationRepository
from packages.storage.repositories.health import KNOWN_METRICS, HealthRepository
from packages.storage.repositories.lifestyle import LifestyleRepository
from packages.storage.repositories.pending_write import PendingWriteRepository
from packages.storage.repositories.sleep import SleepRepository

HEALTH_SAMPLE_METRICS = ("steps", "heart_rate", "resting_heart_rate", "hrv")

logger = logging.getLogger(__name__)

MAX_TOOL_ROUNDS = 4

# Not stored as daily rows: recovery and strain are calculated from the stored
# inputs, and heart rate is averaged from the raw samples. Reading them here
# means the assistant sees what the dashboard shows.
DERIVED_METRICS = {"recovery", "strain", "heart_rate"}
TOOL_METRICS = sorted(KNOWN_METRICS | DERIVED_METRICS)

TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "get_metrics_for_date",
            "description": "Every recorded health metric for one specific date.",
            "parameters": {
                "type": "object",
                "properties": {
                    "date": {"type": "string", "description": "ISO date, e.g. 2026-08-04"}
                },
                "required": ["date"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "summarise_metric",
            "description": (
                "Mean, min, max and change vs the previous window for one metric. "
                "Use this rather than fetching every day and averaging yourself."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "metric": {
                        "type": "string",
                        "enum": TOOL_METRICS,
                        "description": "Which metric to summarise.",
                    },
                    "days": {"type": "integer", "description": "Window length, default 7."},
                },
                "required": ["metric"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_trend",
            "description": "Daily values for one metric over recent days, oldest first.",
            "parameters": {
                "type": "object",
                "properties": {
                    "metric": {"type": "string", "enum": TOOL_METRICS},
                    "days": {"type": "integer", "description": "How many days, default 14."},
                },
                "required": ["metric"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_activities",
            "description": "Recent workout sessions, optionally filtered by type.",
            "parameters": {
                "type": "object",
                "properties": {
                    "activity_type": {"type": "string", "description": "e.g. Running, CrossFit"},
                    "limit": {"type": "integer", "description": "Max sessions, default 10."},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_nutrition_day",
            "description": "Nutrition totals for one date.",
            "parameters": {
                "type": "object",
                "properties": {"date": {"type": "string", "description": "ISO date."}},
                "required": ["date"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_latest_labs",
            "description": (
                "The user's medical record: BMI, blood pressure, HbA1c, lipids, "
                "other named labs, conditions, allergies, medications, and the 9 "
                "PhenoAge blood biomarkers (albumin, creatinine, glucose, CRP, "
                "lymphocyte percent, MCV, RDW, ALP, WBC count) — use this for any "
                "question about one of those lab values, including current medications."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_sleep_data",
            "description": (
                "Detailed sleep for one date: time asleep/in bed, stage breakdown "
                "(deep/REM/light/awake), sleep score, sleep bank/debt, bed/wake "
                "time, plus this user's sleep goal and typical efficiency."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "date": {"type": "string", "description": "ISO date, e.g. 2026-08-04"}
                },
                "required": ["date"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_health_samples",
            "description": (
                "Raw device-sample detail for one date — count, mean, min and max "
                "of steps, heart_rate, resting_heart_rate or hrv readings, finer "
                "grained than get_metrics_for_date's single daily figure."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "date": {"type": "string", "description": "ISO date, e.g. 2026-08-04"},
                    "metric": {
                        "type": "string",
                        "enum": list(HEALTH_SAMPLE_METRICS),
                        "description": "Omit to get every metric recorded that date.",
                    },
                },
                "required": ["date"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_lifestyle_factors",
            "description": (
                "What this user has on file for the 3 self-reported lifestyle "
                "factors: smoking, alcohol and nutrition score."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_biological_age_history",
            "description": (
                "The last stored weeks of biological-age data: each week's "
                "computed biological age (null if never calculated for that "
                "week) plus the 12 model inputs behind it (age, gender, height, "
                "weight, HRV, resting heart rate, calories burned, activity type, "
                "fitness level, recovery score, day strain, sleep hours). Never "
                "calculates a new result — only reads what is already stored."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "weeks": {
                        "type": "integer",
                        "description": f"How many recent weeks, default {WEEKS_KEPT} (the most ever kept).",
                    }
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "compare_periods",
            "description": "Compare one metric between two windows of equal length.",
            "parameters": {
                "type": "object",
                "properties": {
                    "metric": {"type": "string", "enum": TOOL_METRICS},
                    "days": {"type": "integer", "description": "Length of each window, default 7."},
                },
                "required": ["metric"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "recall_memory",
            "description": "What the assistant has previously stored about this user: goals, restrictions, preferences.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "save_lab_biomarkers",
            "description": (
                "STAGES (does not save) blood-test biomarker values read from an "
                "uploaded medical report. Only use this after reading the report's "
                "extracted text as context — read each value AND the exact unit the "
                "report itself used (e.g. 'mg/dL', 'mg/L', '10^9/L', 'cells/uL'); do "
                "not convert units yourself, this tool does that deterministically. "
                "Pass only the biomarkers the report actually contains — none are "
                "required, and a value with no matching unit is rejected rather than "
                "guessed. Before calling this, check the report's stated name/age/sex "
                "against what you know of this user and say so plainly if anything "
                "looks inconsistent, and check that the document is actually a lab "
                "report at all — refuse plainly, without staging anything, if it "
                "clearly isn't. This call only STAGES the values and returns a "
                "pending_token; nothing is written until the user explicitly confirms "
                "in their own next message and you then call confirm_pending_write "
                "with that token. Never call confirm_pending_write in the same turn "
                "as this one."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "report_date": {"type": "string", "description": "ISO date the report is dated, default today."},
                    "albumin_value": {"type": "number"},
                    "albumin_unit": {"type": "string", "description": "e.g. g/L, g/dL"},
                    "creatinine_value": {"type": "number"},
                    "creatinine_unit": {"type": "string", "description": "e.g. umol/L, mg/dL"},
                    "glucose_value": {"type": "number"},
                    "glucose_unit": {"type": "string", "description": "e.g. mmol/L, mg/dL"},
                    "crp_value": {"type": "number", "description": "C-reactive protein (hs-CRP)"},
                    "crp_unit": {"type": "string", "description": "e.g. mg/dL, mg/L, nmol/L"},
                    "lymphocyte_percent_value": {
                        "type": "number",
                        "description": "Lymphocyte PERCENT, not an absolute lymphocyte count.",
                    },
                    "lymphocyte_percent_unit": {"type": "string", "description": "normally %"},
                    "mcv_value": {"type": "number", "description": "Mean cell volume"},
                    "mcv_unit": {"type": "string", "description": "normally fL"},
                    "rdw_value": {
                        "type": "number",
                        "description": "RDW-CV (the % measure), not RDW-SD (the fL measure).",
                    },
                    "rdw_unit": {"type": "string", "description": "normally %"},
                    "alp_value": {"type": "number", "description": "Alkaline phosphatase"},
                    "alp_unit": {"type": "string", "description": "normally U/L or IU/L"},
                    "wbc_value": {"type": "number", "description": "White blood cell count"},
                    "wbc_unit": {
                        "type": "string",
                        "description": "e.g. 10^9/L, K/uL (same scale), or a raw cells/uL count",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "save_vitals",
            "description": (
                "STAGES (does not save) general vitals/medical-report values: BMI, "
                "blood pressure (systolic/diastolic), HbA1c, lipids (e.g. LDL, HDL, "
                "triglycerides), or any other named lab value. These are separate "
                "from the 9 PhenoAge biomarkers (use save_lab_biomarkers for those) "
                "and do not feed into the biological-age calculation at all — this is "
                "just the user's general medical record. Pass only what's mentioned; "
                "none are required. This call only STAGES the values; nothing is "
                "written until the user explicitly confirms and you then call "
                "confirm_pending_write with the returned token — never call it in "
                "the same turn as this one."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "report_date": {"type": "string", "description": "ISO date, default today."},
                    "bmi": {"type": "number"},
                    "systolic": {"type": "number", "description": "systolic blood pressure, mmHg"},
                    "diastolic": {"type": "number", "description": "diastolic blood pressure, mmHg"},
                    "hba1c": {"type": "number", "description": "HbA1c, %"},
                    "lipids": {
                        "type": "object",
                        "description": "e.g. {\"ldl\": 100, \"hdl\": 50, \"triglycerides\": 120}, any named numeric sub-values",
                    },
                    "labs": {
                        "type": "object",
                        "description": "any other named lab value not covered by the fields above, as name -> number",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "confirm_pending_write",
            "description": (
                "Actually performs a write that save_lab_biomarkers or "
                "save_vitals previously staged. Call this "
                "ONLY after the user has explicitly confirmed, in their own message, "
                "that they want the staged values saved — a token from earlier in the "
                "same turn is not a confirmation. If the user declines or doesn't "
                "confirm, do not call this; the staged data simply expires on its own."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "pending_token": {
                        "type": "string",
                        "description": "The exact pending_token returned by the staging call.",
                    },
                },
                "required": ["pending_token"],
            },
        },
    },
]


_DERIVED_UNITS = {"recovery": "score", "strain": "score", "heart_rate": "bpm"}


def _parse_date(value: Any) -> Optional[date]:
    if isinstance(value, date):
        return value
    try:
        return datetime.fromisoformat(str(value).strip()).date()
    except (TypeError, ValueError):
        return None


class HealthToolset:
    def __init__(self, session: Session, user_id: str, session_id: Optional[str] = None) -> None:
        if not user_id:
            raise ValueError("HealthToolset requires a user_id")
        self.session = session
        self.user_id = user_id
        # Scopes staged writes to one conversation (packages/storage/repositories
        # /pending_write.py) so a confirmation token from one chat session can't
        # be replayed from another. Falls back to a per-user bucket for the rare
        # caller that doesn't have a real session id (e.g. an existing test).
        self.session_id = session_id or f"no-session:{user_id}"
        self.repo = HealthRepository(session, user_id)
        self.conversation = ConversationRepository(session)
        self.lifestyle = LifestyleRepository(session, user_id)
        self.sleep = SleepRepository(session, user_id)
        self.pending = PendingWriteRepository(session, user_id)
        self.call_log: list[str] = []

    # -- dispatch ---------------------------------------------------------

    def execute(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        """Run a tool. Never raises — an error becomes a result the model can
        read and recover from, rather than an exception that sinks the turn."""
        handler: Optional[Callable[..., dict[str, Any]]] = {
            "get_metrics_for_date": self.get_metrics_for_date,
            "summarise_metric": self.summarise_metric,
            "get_trend": self.get_trend,
            "list_activities": self.list_activities,
            "get_nutrition_day": self.get_nutrition_day,
            "get_latest_labs": self.get_latest_labs,
            "get_sleep_data": self.get_sleep_data,
            "get_health_samples": self.get_health_samples,
            "get_lifestyle_factors": self.get_lifestyle_factors,
            "get_biological_age_history": self.get_biological_age_history,
            "compare_periods": self.compare_periods,
            "recall_memory": self.recall_memory,
            "save_lab_biomarkers": self.save_lab_biomarkers,
            "save_vitals": self.save_vitals,
            "confirm_pending_write": self.confirm_pending_write,
        }.get(name)

        if handler is None:
            return {"error": f"unknown tool '{name}'"}

        self.call_log.append(name)
        try:
            return handler(**args) if args else handler()
        except TypeError as exc:
            return {"error": f"bad arguments for '{name}': {exc}"}
        except Exception as exc:
            logger.exception("tool %s failed", name)
            return {"error": f"tool '{name}' failed: {type(exc).__name__}"}

    # -- tools ------------------------------------------------------------

    def get_metrics_for_date(self, date: str) -> dict[str, Any]:
        parsed = _parse_date(date)
        if parsed is None:
            return {"error": f"could not parse date {date!r}; use YYYY-MM-DD"}
        points = self.repo.metrics_for_date(parsed)
        metrics = [{"metric": p.metric, "value": p.value, "unit": p.unit} for p in points]
        have = {m["metric"] for m in metrics}
        for name in sorted(DERIVED_METRICS - have):
            value = dict(self._derived_series(name, 1, parsed)).get(parsed)
            if value is not None:
                metrics.append({"metric": name, "value": value, "unit": _DERIVED_UNITS[name]})
        if not metrics:
            return {"date": str(parsed), "metrics": [], "note": "no data recorded for that date"}
        return {"date": str(parsed), "metrics": metrics}

    def _derived_series(self, metric: str, days: int, end: Optional[date] = None) -> list[tuple[date, float]]:
        """(day, value) for the `days` days ending on `end`, oldest first."""
        end = end or date.today()
        if metric == "heart_rate":
            rows = self.session.execute(
                text(
                    "SELECT sample_date, AVG(sample_value) AS v FROM health_sample "
                    "WHERE user_id = :uid AND metric = 'heart_rate' "
                    "AND sample_date > :since AND sample_date <= :end "
                    "GROUP BY sample_date ORDER BY sample_date"
                ),
                {"uid": self.user_id, "since": end - timedelta(days=days), "end": end},
            ).all()
            return [(r[0], round(float(r[1]), 1)) for r in rows if r[1] is not None]
        history = build_history(
            on=end,
            days=days,
            metric_points=self.repo.dashboard_metric_points(end, days=days + 1),
            activity_days=self.repo.dashboard_activity_days(end, days=days + 1),
        )
        return [
            (date.fromisoformat(h["date"]), h[metric]["value"])
            for h in history
            if h[metric]["value"] is not None
        ]

    def _derived_stat(self, metric: str, days: int) -> Optional[dict[str, Any]]:
        series = self._derived_series(metric, days * 2)
        cutoff = date.today() - timedelta(days=days)
        now = [v for d, v in series if d > cutoff]
        before = [v for d, v in series if d <= cutoff]
        if not now:
            return None
        mean = sum(now) / len(now)
        return {
            "window_days": days,
            "mean": round(mean, 2),
            "min": min(now),
            "max": max(now),
            "delta_vs_previous": round(mean - sum(before) / len(before), 2) if before else None,
            "sample_count": len(now),
        }

    def summarise_metric(self, metric: str, days: int = 7) -> dict[str, Any]:
        if metric in DERIVED_METRICS:
            days = max(1, min(days, 90))
            stat = self._derived_stat(metric, days)
            if stat is None:
                return {"metric": metric, "note": f"no {metric} data in the last {days} days"}
            return {
                "metric": metric,
                "window_days": days,
                "mean": stat["mean"],
                "min": stat["min"],
                "max": stat["max"],
                "change_vs_previous_window": stat["delta_vs_previous"],
                "days_with_data": stat["sample_count"],
            }
        if metric not in KNOWN_METRICS:
            return {"error": f"unknown metric {metric!r}", "known": TOOL_METRICS}
        stat = self.repo.metric_summary(metric, days=max(1, min(days, 365)))
        if stat is None:
            return {"metric": metric, "note": f"no {metric} data in the last {days} days"}
        return {
            "metric": metric,
            "window_days": stat.window_days,
            "mean": stat.mean,
            "min": stat.min,
            "max": stat.max,
            "change_vs_previous_window": stat.delta_vs_previous,
            "days_with_data": stat.sample_count,
        }

    def get_trend(self, metric: str, days: int = 14) -> dict[str, Any]:
        if metric in DERIVED_METRICS:
            series = self._derived_series(metric, max(1, min(days, 90)))
            return {
                "metric": metric,
                "days": days,
                "series": [{"date": str(d), "value": v} for d, v in series],
            }
        if metric not in KNOWN_METRICS:
            return {"error": f"unknown metric {metric!r}", "known": TOOL_METRICS}
        series = self.repo.metric_series(metric, days=max(1, min(days, 180)))
        return {
            "metric": metric,
            "days": days,
            "series": [
                {"date": str(p.measured_on), "value": p.value} for p in series if p.value is not None
            ],
        }

    def list_activities(self, activity_type: Optional[str] = None, limit: int = 10) -> dict[str, Any]:
        sessions = self.repo.recent_activities(activity_type, limit=max(1, min(limit, 50)))
        return {
            "activity_type": activity_type,
            "sessions": [
                {
                    "type": s.activity_type,
                    "started_at": str(s.started_at) if s.started_at else None,
                    "duration_min": s.duration_min,
                    "load": s.load,
                }
                for s in sessions
            ],
            "weekly_volume_by_type": self.repo.weekly_volume(7),
        }

    def get_nutrition_day(self, date: str) -> dict[str, Any]:
        parsed = _parse_date(date)
        if parsed is None:
            return {"error": f"could not parse date {date!r}; use YYYY-MM-DD"}
        points = self.repo.nutrition_day(parsed)
        if not points:
            return {"date": str(parsed), "note": "no nutrition logged for that date"}
        return {"date": str(parsed), "totals": {p.metric: p.value for p in points}}

    def get_latest_labs(self) -> dict[str, Any]:
        medical = self.repo.latest_medical()
        if medical.report_date is None:
            return {"note": "no medical report on file"}
        return {
            "report_date": str(medical.report_date),
            "bmi": medical.bmi,
            "blood_pressure": medical.blood_pressure,
            "hba1c": medical.hba1c,
            "lipids": medical.lipids,
            "labs": medical.labs,
            "conditions": medical.conditions,
            "allergies": medical.allergies,
            "medications": medical.medications,
            "flags": medical.flags,
            "albumin_g_per_l": medical.albumin_g_per_l,
            "creatinine_umol_per_l": medical.creatinine_umol_per_l,
            "glucose_mmol_per_l": medical.glucose_mmol_per_l,
            "crp_mg_per_dl": medical.crp_mg_per_dl,
            "lymphocyte_percent": medical.lymphocyte_percent,
            "mcv_fl": medical.mcv_fl,
            "rdw_percent": medical.rdw_percent,
            "alp_u_per_l": medical.alp_u_per_l,
            "wbc_k_per_ul": medical.wbc_k_per_ul,
        }

    def get_sleep_data(self, date: str) -> dict[str, Any]:
        parsed = _parse_date(date)
        if parsed is None:
            return {"error": f"could not parse date {date!r}; use YYYY-MM-DD"}
        nights = self.sleep.nights(parsed, parsed)
        night = nights.get(parsed)
        settings = self.sleep.settings()
        if night is None:
            return {
                "date": str(parsed),
                "note": "no sleep data recorded for that date",
                "sleep_goal_mins": settings["sleep_goal_mins"],
            }
        return {
            "date": str(parsed),
            **night,
            "sleep_goal_mins": settings["sleep_goal_mins"],
            "avg_sleep_efficiency": settings["avg_sleep_efficiency"],
        }

    def get_health_samples(self, date: str, metric: Optional[str] = None) -> dict[str, Any]:
        parsed = _parse_date(date)
        if parsed is None:
            return {"error": f"could not parse date {date!r}; use YYYY-MM-DD"}
        if metric and metric not in HEALTH_SAMPLE_METRICS:
            return {"error": f"unknown metric {metric!r}", "known": list(HEALTH_SAMPLE_METRICS)}
        stats = self.repo.sample_stats_for_date(parsed, metric)
        if not stats:
            return {"date": str(parsed), "samples": [], "note": "no raw samples recorded for that date"}
        return {"date": str(parsed), "samples": stats}

    def get_lifestyle_factors(self) -> dict[str, Any]:
        factors = self.lifestyle.active_factors()
        if not factors:
            return {"factors": {}, "note": "no lifestyle factors on file"}
        return {"factors": factors}

    def get_biological_age_history(self, weeks: int = WEEKS_KEPT) -> dict[str, Any]:
        weeks = max(1, min(weeks, WEEKS_KEPT))
        rows = load_weeks(self.session, self.user_id, weeks)
        if not rows:
            return {"weeks": [], "note": "no stored biological-age data for this user yet"}
        return {"weeks": rows}

    def compare_periods(self, metric: str, days: int = 7) -> dict[str, Any]:
        if metric not in KNOWN_METRICS and metric not in DERIVED_METRICS:
            return {"error": f"unknown metric {metric!r}", "known": TOOL_METRICS}
        window = max(1, min(days, 90))
        if metric in DERIVED_METRICS:
            derived = self._derived_stat(metric, window)
            recent = (
                None
                if derived is None
                else type("Stat", (), {"mean": derived["mean"], "delta_vs_previous": derived["delta_vs_previous"]})
            )
        else:
            recent = self.repo.metric_summary(metric, days=window)
        if recent is None:
            return {"metric": metric, "note": "not enough data to compare"}
        return {
            "metric": metric,
            "window_days": window,
            "current_mean": recent.mean,
            "change_vs_previous_window": recent.delta_vs_previous,
            "direction": (
                "flat"
                if recent.delta_vs_previous in (None, 0)
                else ("up" if recent.delta_vs_previous > 0 else "down")
            ),
        }

    def recall_memory(self) -> dict[str, Any]:
        memories = self.conversation.recall(self.user_id)
        return {
            "memories": [{"kind": m["kind"], "value": m["value"]} for m in memories]
        }

    # Tool-facing short name -> canonical key (biomarker_validator's
    # CANONICAL_RANGES / the medical_report column name). Short names keep
    # the tool schema above readable; the canonical key is what actually
    # gets validated, converted, and written.
    _BIOMARKER_TOOL_NAMES = {
        "albumin": "albumin_g_per_l",
        "creatinine": "creatinine_umol_per_l",
        "glucose": "glucose_mmol_per_l",
        "crp": "crp_mg_per_dl",
        "lymphocyte_percent": "lymphocyte_percent",
        "mcv": "mcv_fl",
        "rdw": "rdw_percent",
        "alp": "alp_u_per_l",
        "wbc": "wbc_k_per_ul",
    }

    def save_lab_biomarkers(self, report_date: Optional[str] = None, **kwargs: Any) -> dict[str, Any]:
        """Never writes a raw value straight through, in two ways: every
        value is unit-converted and range-checked by biomarker_validator
        first (the model only ever supplies the number and the unit it
        read, never SQL), and even a fully valid result is only STAGED —
        see confirm_pending_write for why nothing is written here."""
        parsed_date = date.today()
        if report_date:
            parsed_date = _parse_date(report_date)
            if parsed_date is None:
                return {"error": f"could not parse report_date {report_date!r}; use YYYY-MM-DD"}

        markers: dict[str, dict[str, Any]] = {}
        for tool_name, canonical in self._BIOMARKER_TOOL_NAMES.items():
            value = kwargs.get(f"{tool_name}_value")
            if value is None:
                continue
            markers[canonical] = {"value": value, "unit": kwargs.get(f"{tool_name}_unit") or ""}

        if not markers:
            return {"error": "no biomarker values supplied"}

        result = convert_and_validate_many(markers)
        if not result["accepted"]:
            return {"report_date": str(parsed_date), "staged": False, "rejected": result["errors"]}

        summary = f"lab biomarkers for {parsed_date}: " + ", ".join(
            f"{k}={v}" for k, v in result["accepted"].items()
        )
        token = self.pending.stage(
            self.session_id,
            "save_lab_biomarkers",
            {"report_date": str(parsed_date), "values": result["accepted"]},
            summary,
        )
        return {
            "staged": True,
            "pending_token": token,
            "report_date": str(parsed_date),
            "preview": result["accepted"],
            "rejected": result["errors"],
            "instruction": (
                "Not saved yet. Describe these values to the user and ask them to "
                "confirm before calling confirm_pending_write with this token."
            ),
        }

    # bmi/systolic/diastolic/hba1c, plausible-but-wide bounds (same spirit
    # as biomarker_validator.CANONICAL_RANGES) — deliberately NOT the same
    # fields as PHENOAGE_BIOMARKER_FIELDS (packages/storage/repositories/
    # health.py); these never feed the biological-age calculation at all,
    # that module only ever reads the 9 biomarker columns.
    _VITALS_RANGES: dict[str, tuple[float, float]] = {
        "bmi": (10.0, 80.0),
        "systolic": (60.0, 260.0),
        "diastolic": (30.0, 200.0),
        "hba1c": (2.0, 20.0),
    }

    def _validate_vitals_json_field(self, name: str, payload: Any) -> tuple[Optional[dict[str, float]], Optional[str]]:
        if not isinstance(payload, dict):
            return None, f"'{name}' must be an object of name -> numeric value"
        cleaned: dict[str, float] = {}
        bad: list[str] = []
        for sub_key, sub_value in payload.items():
            try:
                numeric = float(sub_value)
                if not math.isfinite(numeric):
                    raise ValueError
            except (TypeError, ValueError):
                bad.append(str(sub_key))
                continue
            cleaned[str(sub_key)] = numeric
        if bad:
            return (cleaned or None), f"'{name}' has non-numeric value(s) for: {', '.join(bad)}"
        return cleaned, None

    def save_vitals(
        self,
        report_date: Optional[str] = None,
        bmi: Optional[float] = None,
        systolic: Optional[float] = None,
        diastolic: Optional[float] = None,
        hba1c: Optional[float] = None,
        lipids: Optional[dict] = None,
        labs: Optional[dict] = None,
    ) -> dict[str, Any]:
        """STAGES only — see confirm_pending_write. Deliberately separate
        from save_lab_biomarkers: these fields are general medical-record
        data, not inputs to the biological-age model."""
        parsed_date = date.today()
        if report_date:
            parsed_date = _parse_date(report_date)
            if parsed_date is None:
                return {"error": f"could not parse report_date {report_date!r}; use YYYY-MM-DD"}

        values: dict[str, Any] = {}
        errors: dict[str, str] = {}

        for key, value in (("bmi", bmi), ("systolic", systolic), ("diastolic", diastolic), ("hba1c", hba1c)):
            if value is None:
                continue
            try:
                numeric = float(value)
            except (TypeError, ValueError):
                errors[key] = f"'{key}' must be a number"
                continue
            if not math.isfinite(numeric):
                errors[key] = f"'{key}' must be finite"
                continue
            lo, hi = self._VITALS_RANGES[key]
            if not lo <= numeric <= hi:
                errors[key] = f"'{key}' = {numeric} is outside the plausible range [{lo}-{hi}]"
                continue
            values[key] = numeric

        for key, payload in (("lipids", lipids), ("labs", labs)):
            if payload is None:
                continue
            cleaned, error = self._validate_vitals_json_field(key, payload)
            if error:
                errors[key] = error
            if cleaned:
                values[key] = cleaned

        if not values:
            return {"error": "no usable vitals supplied", "rejected": errors}

        summary = f"vitals for {parsed_date}: " + ", ".join(f"{k}={v}" for k, v in values.items())
        token = self.pending.stage(
            self.session_id, "save_vitals", {"report_date": str(parsed_date), "values": values}, summary
        )
        return {
            "staged": True,
            "pending_token": token,
            "report_date": str(parsed_date),
            "preview": values,
            "rejected": errors,
            "instruction": (
                "Not saved yet. Describe these values to the user and ask them to "
                "confirm before calling confirm_pending_write with this token."
            ),
        }

    def confirm_pending_write(self, pending_token: str) -> dict[str, Any]:
        staged = self.pending.consume(self.session_id, pending_token)
        if staged is None:
            return {
                "error": (
                    "that confirmation token is invalid, already used, or expired — "
                    "ask what to save again and stage it freshly before retrying"
                )
            }

        tool_name = staged["tool_name"]
        payload = staged["payload"]
        if tool_name in ("save_lab_biomarkers", "save_vitals"):
            self.repo.save_medical(date.fromisoformat(payload["report_date"]), payload["values"])
            return {
                "confirmed": True,
                "tool": tool_name,
                "report_date": payload["report_date"],
                "saved": payload["values"],
            }
        return {"error": f"unknown staged tool '{tool_name}'"}
