"""User-scoped health data access.

arch.md 6.2: the caller's `user_id` is bound at construction. Every statement in
this class carries `WHERE user_id = :uid`, so a tool built for one user cannot
address another user's rows even if the model asks it to. Tenancy is a
repository predicate, never a prompt instruction.
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from typing import Any, Optional

from sqlalchemy import text
from sqlalchemy.orm import Session

from packages.health.scores import source_rank
from packages.domain.models import (
    Activity,
    ActivitySession,
    Derived,
    MedicalSnapshot,
    MetricPoint,
    Nutrition,
    RollingStat,
    SectionMeta,
    Vitals,
)

# Anything a caller can name has to be on this list. It stops a metric string
# reaching SQL and keeps error messages honest about what exists.
KNOWN_METRICS = {
    "recovery",
    "strain",
    "sleep",
    "sleep_hours",
    "rhr",
    "hrv",
    "weight",
    "steps",
    "spo2",
    "respiratory_rate",
    "body_fat",
    "vo2max",
}

NUTRITION_FIELDS = {
    "calories",
    "protein_g",
    "carbs_g",
    "fat_g",
    "fiber_g",
    "sugar_g",
    "sodium_mg",
    "water_ml",
    "diet_quality",
}
# What `sync` may write to a nutrition day; `entries` is the meal list (JSON).
NUTRITION_SYNC_FIELDS = NUTRITION_FIELDS | {"entries", "source"}

MEDICAL_NUMBER_FIELDS = ("bmi", "systolic", "diastolic", "hba1c")
MEDICAL_JSON_FIELDS = ("lipids", "labs", "flags", "conditions", "allergies", "medications")

# The 9 PhenoAge blood biomarkers (Levine et al. 2018) — plain named
# columns on medical_report, unit baked into the name. Values arriving
# here must already be in canonical units and already range-validated by
# packages/biological_age/biomarker_validator.py; this repository does not
# re-check either. Listed here (not just MEDICAL_NUMBER_FIELDS) so
# PHENOAGE_BIOMARKER_FIELDS can be imported on its own by the biological-age
# enrichment step without pulling in bmi/systolic/diastolic/hba1c too.
PHENOAGE_BIOMARKER_FIELDS = (
    "albumin_g_per_l",
    "creatinine_umol_per_l",
    "glucose_mmol_per_l",
    "crp_mg_per_dl",
    "lymphocyte_percent",
    "mcv_fl",
    "rdw_percent",
    "alp_u_per_l",
    "wbc_k_per_ul",
)

MEDICAL_NUMBER_FIELDS = MEDICAL_NUMBER_FIELDS + PHENOAGE_BIOMARKER_FIELDS
MEDICAL_FIELDS = MEDICAL_NUMBER_FIELDS + MEDICAL_JSON_FIELDS


def _as_date(value: Any) -> date:
    return value if isinstance(value, date) else date.fromisoformat(str(value)[:10])


def _best_by(rows: Any, key: Any) -> list[Any]:
    """One row per key. When two sources report the same thing the preferred
    source wins (device over manual over chat); on a tie the later row does."""
    best: dict[Any, Any] = {}
    for row in rows:
        k = key(row)
        current = best.get(k)
        if current is None or source_rank(row["source"]) >= source_rank(current["source"]):
            best[k] = row
    return list(best.values())


def _loads(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return None


def _f(value: Any) -> Optional[float]:
    return float(value) if value is not None else None


class HealthRepository:
    def __init__(self, session: Session, user_id: str) -> None:
        if not user_id:
            raise ValueError("HealthRepository requires a user_id")
        self.session = session
        self.user_id = user_id

    # -- raw reads --------------------------------------------------------

    def metrics_for_date(self, on: date) -> list[MetricPoint]:
        rows = self.session.execute(
            text(
                "SELECT metric, value, unit, measured_on, source FROM health_metric "
                "WHERE user_id = :uid AND measured_on = :d ORDER BY metric, ingested_at"
            ),
            {"uid": self.user_id, "d": on},
        ).mappings().all()
        rows = sorted(_best_by(rows, lambda r: r["metric"]), key=lambda r: r["metric"])
        return [
            MetricPoint(
                metric=r["metric"],
                value=_f(r["value"]),
                unit=r["unit"],
                measured_on=r["measured_on"],
            )
            for r in rows
        ]

    def latest_metrics(self) -> list[MetricPoint]:
        """One row per metric: the most recent measurement of each."""
        rows = self.session.execute(
            text(
                """
                SELECT hm.metric, hm.value, hm.unit, hm.measured_on, hm.source
                FROM health_metric hm
                JOIN (
                    SELECT metric, MAX(measured_on) AS max_day
                    FROM health_metric WHERE user_id = :uid
                    GROUP BY metric
                ) latest ON latest.metric = hm.metric AND latest.max_day = hm.measured_on
                WHERE hm.user_id = :uid
                ORDER BY hm.metric, hm.ingested_at
                """
            ),
            {"uid": self.user_id},
        ).mappings().all()
        # The same day can hold one row per source: show one value per metric.
        rows = sorted(_best_by(rows, lambda r: r["metric"]), key=lambda r: r["metric"])
        return [
            MetricPoint(
                metric=r["metric"],
                value=_f(r["value"]),
                unit=r["unit"],
                measured_on=r["measured_on"],
            )
            for r in rows
        ]

    def metric_series(self, metric: str, days: int = 30) -> list[MetricPoint]:
        """Inclusive of today, so `days` dates are returned — see metric_summary."""
        if metric not in KNOWN_METRICS:
            return []
        since = date.today() - timedelta(days=days - 1)
        rows = self.session.execute(
            text(
                "SELECT metric, value, unit, measured_on, source FROM health_metric "
                "WHERE user_id = :uid AND metric = :m AND measured_on >= :since "
                "ORDER BY measured_on, ingested_at"
            ),
            {"uid": self.user_id, "m": metric, "since": since},
        ).mappings().all()
        rows = sorted(_best_by(rows, lambda r: r["measured_on"]), key=lambda r: r["measured_on"])
        return [
            MetricPoint(
                metric=r["metric"],
                value=_f(r["value"]),
                unit=r["unit"],
                measured_on=r["measured_on"],
            )
            for r in rows
        ]

    def dashboard_metric_points(
        self, through: date, baseline_days: int = 28, days: int = 8
    ) -> list[dict[str, Any]]:
        """Raw score inputs for the dashboard, including baseline provenance.

        `days` is how many days of scores will be calculated; each needs
        `baseline_days` of history before it.
        """
        since = through - timedelta(days=baseline_days + days)
        rows = self.session.execute(
            text(
                "SELECT metric, value, unit, measured_on, source FROM health_metric "
                "WHERE user_id = :uid AND measured_on BETWEEN :since AND :through "
                "AND metric IN ('recovery','strain','sleep','sleep_hours','rhr','hrv','steps','body_fat') "
                "ORDER BY measured_on, ingested_at"
            ),
            {"uid": self.user_id, "since": since, "through": through},
        ).mappings().all()
        return [dict(row) for row in rows]

    def dashboard_activity_days(self, through: date, days: int = 8) -> dict[date, dict[str, float]]:
        since = through - timedelta(days=days - 1)
        rows = self.session.execute(
            text(
                "SELECT DATE(started_at) AS activity_day, SUM(duration_min) AS active_minutes, "
                "SUM(calories) AS calories FROM activity_session "
                "WHERE user_id = :uid AND DATE(started_at) BETWEEN :since AND :through "
                "GROUP BY DATE(started_at)"
            ),
            {"uid": self.user_id, "since": since, "through": through},
        ).mappings().all()
        return {
            _as_date(row["activity_day"]): {
                "active_minutes": float(row["active_minutes"]) if row["active_minutes"] is not None else None,
                "calories": float(row["calories"]) if row["calories"] is not None else None,
            }
            for row in rows
        }

    def metric_summary(self, metric: str, days: int = 7) -> Optional[RollingStat]:
        """Aggregated in SQL — the rows never come back over the wire.

        The window is inclusive of today, so `days=7` spans exactly 7 dates.
        `today - 7` would span 8 and quietly inflate every rolling average by
        one extra day.
        """
        if metric not in KNOWN_METRICS:
            return None
        since = date.today() - timedelta(days=days - 1)
        values = self._daily_values(metric, since)
        if not values:
            return None
        previous = self._daily_values(metric, since - timedelta(days=days), before=since)

        mean = sum(values) / len(values)
        prev_mean = sum(previous) / len(previous) if previous else None
        delta = None
        if prev_mean is not None:
            delta = round(mean - prev_mean, 4)

        return RollingStat(
            metric=metric,
            window_days=days,
            mean=round(mean, 4),
            min=min(values),
            max=max(values),
            delta_vs_previous=delta,
            sample_count=len(values),
        )

    def _daily_values(self, metric: str, since: date, before: Optional[date] = None) -> list[float]:
        """One value per day (the preferred source's), oldest first."""
        clause = "AND measured_on < :before" if before else ""
        params: dict[str, Any] = {"uid": self.user_id, "m": metric, "since": since}
        if before:
            params["before"] = before
        rows = self.session.execute(
            text(
                "SELECT measured_on, value, source FROM health_metric "
                f"WHERE user_id = :uid AND metric = :m AND measured_on >= :since {clause} "
                "AND value IS NOT NULL ORDER BY measured_on, ingested_at"
            ),
            params,
        ).mappings().all()
        rows = sorted(_best_by(rows, lambda r: r["measured_on"]), key=lambda r: r["measured_on"])
        return [float(r["value"]) for r in rows]

    def daily_metric_map(self, metric: str, start: date, end: date) -> dict[date, float]:
        """{day: value} for start..end, one value per day (the preferred source's)."""
        rows = self.session.execute(
            text(
                "SELECT measured_on, value, source FROM health_metric WHERE user_id = :uid "
                "AND metric = :m AND measured_on BETWEEN :s AND :e AND value IS NOT NULL "
                "ORDER BY measured_on, ingested_at"
            ),
            {"uid": self.user_id, "m": metric, "s": start, "e": end},
        ).mappings().all()
        return {
            _as_date(r["measured_on"]): float(r["value"])
            for r in _best_by(rows, lambda r: r["measured_on"])
        }

    def latest_metric_value(self, metric: str, through: date) -> Optional[float]:
        """The most recent value on or before `through`."""
        day = self.session.execute(
            text(
                "SELECT MAX(measured_on) FROM health_metric WHERE user_id = :uid "
                "AND metric = :m AND measured_on <= :d AND value IS NOT NULL"
            ),
            {"uid": self.user_id, "m": metric, "d": through},
        ).scalar()
        if day is None:
            return None
        day = _as_date(day)
        return next(iter(self.daily_metric_map(metric, day, day).values()), None)


    def nutrition_day(self, on: date) -> list[MetricPoint]:
        row = self.session.execute(
            text(
                "SELECT calories, protein_g, carbs_g, fat_g, fiber_g, sugar_g, sodium_mg, "
                "       water_ml, diet_quality, consumed_on "
                "FROM nutrition_day WHERE user_id = :uid AND consumed_on = :d"
            ),
            {"uid": self.user_id, "d": on},
        ).mappings().first()
        if not row:
            return []
        return [
            MetricPoint(metric=field, value=_f(row[field]), measured_on=row["consumed_on"])
            for field in NUTRITION_FIELDS
            if row[field] is not None
        ]

    def nutrition_rolling(self, days: int = 7) -> list[RollingStat]:
        """Inclusive of today, so `days` dates are averaged — see metric_summary."""
        since = date.today() - timedelta(days=days - 1)
        row = self.session.execute(
            text(
                "SELECT AVG(calories) c, AVG(protein_g) p, AVG(carbs_g) cb, AVG(fat_g) f, "
                "       AVG(fiber_g) fb, AVG(sugar_g) s, AVG(sodium_mg) so, COUNT(*) n "
                "FROM nutrition_day WHERE user_id = :uid AND consumed_on >= :since"
            ),
            {"uid": self.user_id, "since": since},
        ).mappings().first()

        if not row or not row["n"]:
            return []

        mapping = {
            "calories": row["c"],
            "protein_g": row["p"],
            "carbs_g": row["cb"],
            "fat_g": row["f"],
            "fiber_g": row["fb"],
            "sugar_g": row["s"],
            "sodium_mg": row["so"],
        }
        return [
            RollingStat(
                metric=name,
                window_days=days,
                mean=round(float(value), 2),
                sample_count=int(row["n"]),
            )
            for name, value in mapping.items()
            if value is not None
        ]

    def recent_activities(self, activity_type: Optional[str] = None, limit: int = 10) -> list[ActivitySession]:
        limit = max(1, min(limit, 100))
        clause = "AND activity_type = :atype" if activity_type else ""
        params: dict[str, Any] = {"uid": self.user_id, "lim": limit}
        if activity_type:
            params["atype"] = activity_type

        rows = self.session.execute(
            text(
                f"SELECT activity_type, started_at, duration_min, load_score "
                f"FROM activity_session WHERE user_id = :uid {clause} "
                f"ORDER BY started_at DESC LIMIT :lim"
            ),
            params,
        ).mappings().all()
        return [
            ActivitySession(
                activity_type=r["activity_type"],
                started_at=r["started_at"],
                duration_min=_f(r["duration_min"]),
                load=_f(r["load_score"]),
            )
            for r in rows
        ]

    def weekly_volume(self, days: int = 7) -> dict[str, float]:
        rows = self.session.execute(
            text(
                "SELECT activity_type, SUM(duration_min) AS total FROM activity_session "
                "WHERE user_id = :uid AND started_at >= (NOW() - INTERVAL :d DAY) "
                "GROUP BY activity_type"
            ),
            {"uid": self.user_id, "d": days},
        ).mappings().all()
        return {r["activity_type"]: float(r["total"] or 0) for r in rows}

    def latest_medical(self) -> MedicalSnapshot:
        row = self.session.execute(
            text(
                "SELECT report_date, bmi, systolic, diastolic, hba1c, lipids, labs, flags, "
                "       conditions, allergies, medications "
                # id DESC breaks ties: several rows can share a report_date,
                # and without it "latest" was whichever the engine happened to
                # return first.
                "FROM medical_report WHERE user_id = :uid "
                "ORDER BY report_date DESC, id DESC LIMIT 1"
            ),
            {"uid": self.user_id},
        ).mappings().first()

        if not row:
            return MedicalSnapshot()

        bp = None
        if row["systolic"] is not None and row["diastolic"] is not None:
            bp = f"{int(row['systolic'])}/{int(row['diastolic'])}"

        biomarkers = self.latest_biomarkers()
        return MedicalSnapshot(
            report_date=row["report_date"],
            bmi=_f(row["bmi"]),
            blood_pressure=bp,
            hba1c=_f(row["hba1c"]),
            lipids=_loads(row["lipids"]) or {},
            labs=_loads(row["labs"]) or {},
            flags=_loads(row["flags"]) or [],
            conditions=_loads(row["conditions"]) or [],
            allergies=_loads(row["allergies"]) or [],
            medications=_loads(row["medications"]) or [],
            **{field: biomarkers.get(field) for field in PHENOAGE_BIOMARKER_FIELDS},
        )

    def sample_stats_for_date(self, on: date, metric: Optional[str] = None) -> list[dict[str, Any]]:
        """Per-metric count/mean/min/max of the raw `health_sample` rows for
        one date — the sub-day detail behind `health_metric`'s single daily
        average (e.g. every resting-heart-rate or HRV reading that day, not
        just the one number `get_metrics_for_date` shows)."""
        clause = "AND metric = :m" if metric else ""
        params: dict[str, Any] = {"uid": self.user_id, "d": on}
        if metric:
            params["m"] = metric
        rows = self.session.execute(
            text(
                "SELECT metric, COUNT(*) AS n, AVG(sample_value) AS avg_v, "
                "MIN(sample_value) AS min_v, MAX(sample_value) AS max_v "
                f"FROM health_sample WHERE user_id = :uid AND sample_date = :d {clause} "
                "GROUP BY metric ORDER BY metric"
            ),
            params,
        ).mappings().all()
        return [
            {
                "metric": r["metric"],
                "sample_count": int(r["n"]),
                "mean": round(_f(r["avg_v"]), 2) if r["avg_v"] is not None else None,
                "min": _f(r["min_v"]),
                "max": _f(r["max_v"]),
            }
            for r in rows
        ]

    def latest_biomarkers(self) -> dict[str, float]:
        """Whichever of the 9 PhenoAge biomarkers the user has ever
        recorded — any subset, possibly empty. Feeds
        packages.biological_age.phenoage_calculator.compute_phenoage (itself
        missing-aware, so a partial dict is expected, not an error) and the
        `get_latest_labs` chat tool.

        Each of the 9 columns takes its OWN latest non-null value,
        independently — this is not simply "read the single most-recently-
        dated report row". A later report row that only adds a condition or
        allergy (HealthRepository.merge_medical) does not carry biomarker
        values forward onto its own row; reading just "the latest row"
        would make an earlier, still-correct biomarker value silently
        disappear the moment any later, unrelated report row exists.
        """
        parts = [
            f"(SELECT {field} FROM medical_report WHERE user_id = :uid "
            f"AND {field} IS NOT NULL ORDER BY report_date DESC, id DESC LIMIT 1) AS {field}"
            for field in PHENOAGE_BIOMARKER_FIELDS
        ]
        row = self.session.execute(
            text("SELECT " + ", ".join(parts)), {"uid": self.user_id}
        ).mappings().first()
        if not row:
            return {}
        return {field: _f(row[field]) for field in PHENOAGE_BIOMARKER_FIELDS if row[field] is not None}

    # -- writes from conversation -----------------------------------------
    #
    # Everything else in this repository reads. These two exist so facts a user
    # states in chat reach the same tables the client's `sync` writes to —
    # otherwise "I'm allergic to peanuts" lives only in the transcript and the
    # scanner never sees it.

    def record_metric(
        self,
        metric: str,
        value: float,
        unit: Optional[str] = None,
        *,
        measured_on: Optional[date] = None,
        source: str = "chat",
    ) -> None:
        """Write one measurement, tagged with where it came from.

        `source` is part of the table's unique key, so a value the user
        mentioned in conversation never overwrites the same day's reading from
        a wearable. Both are kept and the reader can prefer the device.
        """
        self.session.execute(
            text(
                """
                INSERT INTO health_metric (user_id, metric, measured_on, value, unit, source)
                VALUES (:uid, :m, :d, :v, :u, :src)
                ON DUPLICATE KEY UPDATE value = VALUES(value), unit = VALUES(unit)
                """
            ),
            {
                "uid": self.user_id,
                "m": metric[:64],
                "d": measured_on or date.today(),
                "v": value,
                "u": (unit or None),
                "src": source[:64],
            },
        )

    def set_current_weight(self, kg: float, on: Optional[date] = None) -> None:
        """Make the stored weight agree with the profile weight just saved, so
        `latest_metrics` and the profile never disagree. Every source's row for
        the day is updated; if there is none, a manual one is added."""
        day = on or date.today()
        params = {"uid": self.user_id, "d": day, "v": kg}
        updated = self.session.execute(
            text(
                "UPDATE health_metric SET value = :v, unit = 'kg' "
                "WHERE user_id = :uid AND metric = 'weight' AND measured_on = :d"
            ),
            params,
        ).rowcount
        if not updated:
            self.session.execute(
                text(
                    "INSERT INTO health_metric (user_id, metric, measured_on, value, unit, source) "
                    "VALUES (:uid, 'weight', :d, :v, 'kg', 'manual')"
                ),
                params,
            )

    def merge_medical(
        self,
        *,
        allergies: Optional[list[str]] = None,
        conditions: Optional[list[str]] = None,
        medications: Optional[list[str]] = None,
        source: str = "chat",
    ) -> dict[str, list[str]]:
        """Union new medical facts into today's report. Returns what was added.

        ADDITIVE ONLY, and deliberately so. This is fed by a language model
        reading free text, and a model that mis-parses "I'm not allergic to
        shellfish any more" must not be able to delete a safety flag that the
        product scanner depends on. Removing an allergy stays a deliberate user
        action through the profile UI, never an inference.

        Matching is case-insensitive so "Peanuts" does not become a second
        entry beside "peanuts".
        """
        current = self.latest_medical()
        added: dict[str, list[str]] = {"allergies": [], "conditions": [], "medications": []}

        merged = {
            "allergies": list(current.allergies),
            "conditions": list(current.conditions),
            "medications": list(current.medications),
        }

        for field_name, incoming in (
            ("allergies", allergies),
            ("conditions", conditions),
            ("medications", medications),
        ):
            if not incoming:
                continue
            seen = {v.strip().lower() for v in merged[field_name]}
            for raw in incoming:
                value = " ".join(str(raw).split())[:128]
                if not value or value.lower() in seen:
                    continue
                merged[field_name].append(value)
                added[field_name].append(value)
                seen.add(value.lower())

        if not any(added.values()):
            return added

        today = date.today()
        params = {
            "cond": json.dumps(merged["conditions"]),
            "alg": json.dumps(merged["allergies"]),
            "med": json.dumps(merged["medications"]),
            # Provenance travels with the row: a clinician-entered allergy and
            # one inferred from chat should not look identical later.
            "flags": json.dumps([f"source:{source}"]),
        }

        # `medical_report` has no unique key on (user_id, report_date), so an
        # upsert would silently insert a duplicate row for today every time
        # someone mentions a condition. Find today's row and update it in
        # place; insert only when there is none.
        existing_id = self.session.execute(
            text(
                "SELECT id FROM medical_report WHERE user_id = :uid AND report_date = :d "
                "ORDER BY id DESC LIMIT 1"
            ),
            {"uid": self.user_id, "d": today},
        ).scalar()

        if existing_id is not None:
            self.session.execute(
                text(
                    "UPDATE medical_report SET conditions = :cond, allergies = :alg, "
                    "medications = :med, flags = :flags WHERE id = :rid"
                ),
                {**params, "rid": existing_id},
            )
        else:
            self.session.execute(
                text(
                    """
                    INSERT INTO medical_report
                        (user_id, report_date, conditions, allergies, medications, flags)
                    VALUES (:uid, :d, :cond, :alg, :med, :flags)
                    """
                ),
                {**params, "uid": self.user_id, "d": today},
            )

        return added

    def save_medical(self, report_date: date, values: dict[str, Any]) -> None:
        """Save a medical update from the app without losing earlier values.

        Only `latest_medical` (the newest row) is ever read, so a new row must
        not leave out what the user saved before. A field that is sent replaces
        the stored value (an empty list clears it: that is the user's answer);
        a field that is not sent keeps its stored value. One row per date.
        """
        sent = {k: values[k] for k in MEDICAL_FIELDS if k in values}
        for key in MEDICAL_JSON_FIELDS:
            if key in sent and sent[key] is not None:
                sent[key] = json.dumps(sent[key])
        columns = ", ".join(MEDICAL_FIELDS)
        params = {"uid": self.user_id, "d": report_date}

        same_day = self.session.execute(
            text(
                "SELECT id FROM medical_report WHERE user_id = :uid AND report_date = :d "
                "ORDER BY id DESC LIMIT 1"
            ),
            params,
        ).scalar()
        if same_day is not None:
            if sent:
                assignments = ", ".join(f"{k} = :{k}" for k in sent)
                self.session.execute(
                    text(f"UPDATE medical_report SET {assignments} WHERE id = :rid"),
                    {**sent, "rid": same_day},
                )
            return

        previous = self.session.execute(
            text(
                f"SELECT {columns} FROM medical_report WHERE user_id = :uid AND report_date <= :d "
                "ORDER BY report_date DESC, id DESC LIMIT 1"
            ),
            params,
        ).mappings().first()
        row = {k: (previous[k] if previous else None) for k in MEDICAL_FIELDS}
        row.update(sent)
        marks = ", ".join(f":{k}" for k in MEDICAL_FIELDS)
        self.session.execute(
            text(
                f"INSERT INTO medical_report (user_id, report_date, {columns}) "
                f"VALUES (:uid, :d, {marks})"
            ),
            {**row, **params},
        )

    def save_nutrition_day(self, day: date, values: dict[str, Any]) -> None:
        """Set only the fields sent; resending a day never blanks the others."""
        sent = {k: values[k] for k in sorted(NUTRITION_SYNC_FIELDS) if k in values}
        if "entries" in sent and sent["entries"] is not None:
            sent["entries"] = json.dumps(sent["entries"])
        params = {**sent, "uid": self.user_id, "d": day}
        updated = 0
        if sent:
            assignments = ", ".join(f"{k} = :{k}" for k in sent)
            updated = self.session.execute(
                text(
                    f"UPDATE nutrition_day SET {assignments} "
                    "WHERE user_id = :uid AND consumed_on = :d"
                ),
                params,
            ).rowcount
        else:
            updated = self.session.execute(
                text("SELECT COUNT(*) FROM nutrition_day WHERE user_id = :uid AND consumed_on = :d"),
                params,
            ).scalar()
        if not updated:
            names = ", ".join(["user_id", "consumed_on", *sent])
            marks = ", ".join([":uid", ":d", *(f":{k}" for k in sent)])
            self.session.execute(text(f"INSERT INTO nutrition_day ({names}) VALUES ({marks})"), params)

    # -- precomputed aggregates (arch.md 6.1) -----------------------------

    def get_aggregate(self, section: str) -> Optional[tuple[dict[str, Any], SectionMeta]]:
        row = self.session.execute(
            text(
                "SELECT payload, completeness, fresh_as_of, version FROM user_aggregate "
                "WHERE user_id = :uid AND section = :section"
            ),
            {"uid": self.user_id, "section": section},
        ).mappings().first()
        if not row:
            return None
        payload = _loads(row["payload"]) or {}
        meta = SectionMeta(
            fresh_as_of=row["fresh_as_of"],
            completeness=float(row["completeness"] or 0),
            version=str(row["version"]),
        )
        return payload, meta

    def put_aggregate(
        self,
        section: str,
        payload: dict[str, Any],
        completeness: float = 0.0,
        fresh_as_of: Optional[Any] = None,
    ) -> None:
        self.session.execute(
            text(
                """
                INSERT INTO user_aggregate (user_id, section, payload, completeness, fresh_as_of, version)
                VALUES (:uid, :section, :payload, :completeness, :fresh, 1)
                ON DUPLICATE KEY UPDATE
                    payload = VALUES(payload),
                    completeness = VALUES(completeness),
                    fresh_as_of = VALUES(fresh_as_of),
                    version = version + 1
                """
            ),
            {
                "uid": self.user_id,
                "section": section,
                "payload": json.dumps(payload, default=str),
                "completeness": completeness,
                "fresh": fresh_as_of,
            },
        )

    def aggregate_versions(self) -> dict[str, str]:
        """Section -> version. Feeds the cache `context_fingerprint` so a
        nutrition answer is not invalidated by a workout sync (arch.md 7.2)."""
        rows = self.session.execute(
            text("SELECT section, version FROM user_aggregate WHERE user_id = :uid"),
            {"uid": self.user_id},
        ).all()
        return {section: str(version) for section, version in rows}

    # -- section builders used by context_build ---------------------------

    def build_vitals(self) -> Vitals:
        latest = [m for m in self.latest_metrics() if m.metric in KNOWN_METRICS]
        rolling: list[RollingStat] = []
        for metric in ("recovery", "strain", "sleep_hours", "rhr", "weight"):
            for window in (7, 30):
                stat = self.metric_summary(metric, days=window)
                if stat:
                    rolling.append(stat)
        return Vitals(latest=latest, rolling=rolling)

    def build_nutrition(self) -> Nutrition:
        return Nutrition(
            latest_day=self.nutrition_day(date.today()) or self.nutrition_day(date.today() - timedelta(days=1)),
            rolling=self.nutrition_rolling(7),
        )

    def build_activity(self) -> Activity:
        return Activity(
            recent=self.recent_activities(limit=10),
            weekly_volume_by_type=self.weekly_volume(7),
        )

    def build_derived(self) -> Derived:
        trends: dict[str, str] = {}
        deltas: dict[str, float] = {}
        for metric in ("weight", "recovery", "sleep_hours", "rhr"):
            stat = self.metric_summary(metric, days=7)
            if not stat or stat.delta_vs_previous is None:
                continue
            deltas[metric] = stat.delta_vs_previous
            if abs(stat.delta_vs_previous) < 1e-6:
                trends[metric] = "flat"
            else:
                trends[metric] = "up" if stat.delta_vs_previous > 0 else "down"
        return Derived(trends=trends, deltas=deltas)
