"""lifestyle.sync: the app's dedicated write path for smoking/alcohol/
nutrition, and LifestyleRepository's merge-not-replace behaviour (so this
action and the chatbot's own save_lifestyle_factor tool can both fill in
different fields of the same factor over time without erasing each other).
"""

import json
import unittest
from unittest import mock

from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from apps.api import lifestyle_actions
from apps.api.security import Principal
from packages.storage.repositories.lifestyle import LifestyleRepository
from packages.storage.repositories.users import UserRepository

ME = Principal(user_id="u1")


class LifestyleSyncTests(unittest.TestCase):
    def setUp(self) -> None:
        engine = create_engine("sqlite:///:memory:")
        with engine.begin() as conn:
            conn.execute(text(
                "CREATE TABLE user_lifestyle_factor (user_id TEXT, factor TEXT, payload TEXT, "
                "source TEXT, confidence REAL, UNIQUE (user_id, factor))"
            ))
        self.session = sessionmaker(bind=engine)()
        self.addCleanup(self.session.close)
        for patch in (
            mock.patch.object(UserRepository, "upsert"),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def sync(self, **body):
        return lifestyle_actions.handle_lifestyle_sync(body, ME, self.session)

    def rows(self) -> dict[str, dict]:
        rows = self.session.execute(
            text("SELECT factor, payload FROM user_lifestyle_factor")
        ).mappings().all()
        return {r["factor"]: json.loads(r["payload"]) for r in rows}

    def test_writes_one_factor(self) -> None:
        result = self.sync(nutrition={"score": 62})
        self.assertEqual(result["action"], "lifestyle.sync")
        self.assertEqual(self.rows(), {"nutrition": {"score": 62}})

    def test_writes_multiple_factors_in_one_call(self) -> None:
        self.sync(
            smoking={"years_active": 0},
            alcohol={"avg_drinks_per_week": 3},
            nutrition={"score": 70},
        )
        rows = self.rows()
        self.assertEqual(rows["smoking"], {"years_active": 0})
        self.assertEqual(rows["alcohol"], {"avg_drinks_per_week": 3})
        self.assertEqual(rows["nutrition"], {"score": 70})

    def test_explicit_zero_is_stored_not_dropped(self) -> None:
        # "never smoked" / "never drinks" must be a real stored 0, not
        # treated the same as not answering (see FACTOR_FIELDS validation).
        self.sync(smoking={"years_active": 0}, alcohol={"avg_drinks_per_week": 0})
        rows = self.rows()
        self.assertEqual(rows["smoking"]["years_active"], 0)
        self.assertEqual(rows["alcohol"]["avg_drinks_per_week"], 0)

    def test_a_later_call_merges_in_new_fields_without_erasing_old_ones(self) -> None:
        self.sync(smoking={"years_active": 10, "intensity_per_day": 15})
        self.sync(smoking={"years_since_quit": 2})
        self.assertEqual(
            self.rows()["smoking"],
            {"years_active": 10, "intensity_per_day": 15, "years_since_quit": 2},
        )

    def test_a_later_call_can_overwrite_a_specific_field(self) -> None:
        self.sync(nutrition={"score": 40})
        self.sync(nutrition={"score": 85})
        self.assertEqual(self.rows()["nutrition"], {"score": 85})

    def test_empty_body_is_400(self) -> None:
        with self.assertRaises(HTTPException) as ctx:
            self.sync()
        self.assertEqual(ctx.exception.status_code, 400)

    def test_unknown_field_is_400(self) -> None:
        with self.assertRaises(HTTPException) as ctx:
            self.sync(smoking={"cigarettes_per_week": 20})
        self.assertEqual(ctx.exception.status_code, 400)

    def test_out_of_range_value_is_400(self) -> None:
        with self.assertRaises(HTTPException) as ctx:
            self.sync(nutrition={"score": 500})
        self.assertEqual(ctx.exception.status_code, 400)

    def test_non_object_factor_is_400(self) -> None:
        with self.assertRaises(HTTPException) as ctx:
            self.sync(nutrition="good")
        self.assertEqual(ctx.exception.status_code, 400)

    def test_nothing_written_on_a_validation_error(self) -> None:
        # Multiple factors in one call: an error in one must not leave the
        # other half-written (validate everything before writing anything).
        with self.assertRaises(HTTPException):
            self.sync(nutrition={"score": 60}, alcohol={"avg_drinks_per_week": -5})
        self.assertEqual(self.rows(), {})


class LifestyleRepositoryMergeTests(unittest.TestCase):
    """Repository-level: the same merge guarantee, exercised directly rather
    than through the action, including the chat-tool's own call shape."""

    def setUp(self) -> None:
        engine = create_engine("sqlite:///:memory:")
        with engine.begin() as conn:
            conn.execute(text(
                "CREATE TABLE user_lifestyle_factor (user_id TEXT, factor TEXT, payload TEXT, "
                "source TEXT, confidence REAL, UNIQUE (user_id, factor))"
            ))
        self.session = sessionmaker(bind=engine)()
        self.addCleanup(self.session.close)
        self.repo = LifestyleRepository(self.session, "u1")

    def test_app_then_chat_merge_across_sources(self) -> None:
        self.repo.set_factor("smoking", {"years_active": 8}, source="app", confidence=1.0)
        self.repo.set_factor("smoking", {"intensity_per_day": 12}, source="chat", confidence=0.8)
        stored = self.repo.active_factors()["smoking"]
        self.assertEqual(stored, {"years_active": 8, "intensity_per_day": 12})

    def test_active_factors_omits_factors_never_reported(self) -> None:
        self.repo.set_factor("alcohol", {"avg_drinks_per_week": 1}, source="app")
        self.assertEqual(set(self.repo.active_factors()), {"alcohol"})


if __name__ == "__main__":
    unittest.main()
