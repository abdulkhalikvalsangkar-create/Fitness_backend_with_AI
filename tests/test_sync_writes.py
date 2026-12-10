"""sync: what the app sends is kept, and nothing it left out is blanked."""

import json
import unittest
from unittest import mock

from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from apps.api import actions
from apps.api.security import Principal
from packages.storage.repositories.users import UserRepository

ME = Principal(user_id="u1")


class SyncWriteTests(unittest.TestCase):
    def setUp(self) -> None:
        engine = create_engine("sqlite:///:memory:")
        with engine.begin() as conn:
            conn.execute(text(
                "CREATE TABLE medical_report (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, "
                "report_date DATE, bmi REAL, systolic INT, diastolic INT, hba1c REAL, "
                "albumin_g_per_l REAL, creatinine_umol_per_l REAL, glucose_mmol_per_l REAL, "
                "crp_mg_per_dl REAL, lymphocyte_percent REAL, mcv_fl REAL, rdw_percent REAL, "
                "alp_u_per_l REAL, wbc_k_per_ul REAL, "
                "lipids TEXT, labs TEXT, flags TEXT, conditions TEXT, allergies TEXT, medications TEXT)"
            ))
            conn.execute(text(
                "CREATE TABLE nutrition_day (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, "
                "consumed_on DATE, calories REAL, protein_g REAL, carbs_g REAL, fat_g REAL, fiber_g REAL, "
                "sugar_g REAL, sodium_mg REAL, water_ml REAL, diet_quality REAL, entries TEXT, source TEXT, "
                "UNIQUE (user_id, consumed_on))"
            ))
        self.session = sessionmaker(bind=engine)()
        self.addCleanup(self.session.close)
        for patch in (
            mock.patch.object(UserRepository, "upsert"),
            mock.patch.object(UserRepository, "upsert_profile"),
            mock.patch.object(actions, "CacheService"),
            mock.patch.object(actions, "JobRepository"),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def sync(self, **body):
        return actions.handle_sync(body, ME, self.session)

    def rows(self, sql: str):
        return [dict(r) for r in self.session.execute(text(sql)).mappings()]

    def test_a_later_medical_update_keeps_what_was_saved_before(self) -> None:
        self.sync(medical={"report_date": "2026-11-01", "systolic": 118, "diastolic": 76,
                           "allergies": ["peanuts"]})
        self.sync(medical={"report_date": "2026-12-08", "conditions": ["Skin: Dark spots"]})
        latest = self.rows("SELECT * FROM medical_report ORDER BY report_date DESC, id DESC")[0]
        self.assertEqual((latest["systolic"], latest["diastolic"]), (118, 76))
        self.assertEqual(json.loads(latest["allergies"]), ["peanuts"])
        self.assertEqual(json.loads(latest["conditions"]), ["Skin: Dark spots"])

    def test_the_same_date_updates_one_row_and_an_empty_list_clears(self) -> None:
        self.sync(medical={"report_date": "2026-12-08", "allergies": ["peanuts"], "bmi": 22.1})
        self.sync(medical={"report_date": "2026-12-08", "allergies": []})
        rows = self.rows("SELECT * FROM medical_report")
        self.assertEqual(len(rows), 1)
        self.assertEqual((json.loads(rows[0]["allergies"]), rows[0]["bmi"]), ([], 22.1))

    def test_resending_a_nutrition_day_does_not_blank_other_fields(self) -> None:
        meals = [{"name": "oats", "calories": 300}]
        self.sync(nutrition=[{"consumed_on": "2026-12-08", "calories": 2100, "protein_g": 130,
                              "entries": meals, "diet_quality": 7.5}])
        self.sync(nutrition=[{"consumed_on": "2026-12-08", "water_ml": 1800}])
        rows = self.rows("SELECT * FROM nutrition_day")
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual((row["calories"], row["protein_g"], row["water_ml"], row["diet_quality"]),
                         (2100, 130, 1800, 7.5))
        self.assertEqual(json.loads(row["entries"]), meals)

    def test_unknown_field_names_are_reported(self) -> None:
        result = self.sync(
            profile={"weight": 72, "sex": "male", "gender": "male"},
            medical={"report_date": "2026-12-08", "blood_pressure": "120/80"},
            nutrition=[{"consumed_on": "2026-12-08", "calories": 10, "kcal": 10}],
        )
        self.assertEqual(result["ignored"], {"profile": ["weight", "gender"],
                                             "medical": ["blood_pressure"], "nutrition": ["kcal"]})
        self.assertEqual(self.sync(nutrition=[{"consumed_on": "2026-12-08", "calories": 5}])["ignored"], {})

    def test_a_non_number_is_rejected_before_anything_is_written(self) -> None:
        for body in (
            {"nutrition": [{"consumed_on": "2026-12-08", "calories": 1}], "medical": {"report_date": "2026-12-08", "bmi": "x"}},
            {"medical": {"report_date": "2026-12-08", "bmi": 20}, "nutrition": [{"consumed_on": "2026-12-08", "calories": "lots"}]},
        ):
            with self.assertRaises(HTTPException) as ctx:
                self.sync(**body)
            self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(self.rows("SELECT COUNT(*) AS n FROM nutrition_day")[0]["n"], 0)
        self.assertEqual(self.rows("SELECT COUNT(*) AS n FROM medical_report")[0]["n"], 0)


if __name__ == "__main__":
    unittest.main()


class MemoryListTests(unittest.TestCase):
    """`memory list` returned database types the JSON response cannot encode."""

    def test_memory_list_can_be_sent_as_json(self) -> None:
        from datetime import datetime
        from decimal import Decimal

        from fastapi.responses import JSONResponse

        row = {"id": 7, "kind": "dietary_restriction", "value": "vegetarian",
               "confidence": Decimal("1.000"), "updated_at": datetime(2026, 12, 9, 10, 30)}
        with mock.patch.object(actions, "ConversationRepository") as repo:
            repo.return_value.recall.return_value = [row]
            result = actions.handle_memory({"op": "list", "kind": "dietary_restriction"}, ME, None)
        JSONResponse(content={"success": True, **result})  # raised TypeError before the fix
        self.assertEqual(result["memories"][0]["confidence"], 1.0)
        self.assertEqual(result["memories"][0]["updated_at"], "2026-12-09T10:30:00")
