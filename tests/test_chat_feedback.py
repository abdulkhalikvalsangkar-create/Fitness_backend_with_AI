"""Chat history carries the user's name; thumbs up / down on replies."""

import unittest
from unittest import mock

from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from apps.api import app_actions
from apps.api.actions import action_names
from apps.api.main import PUBLIC_ACTIONS
from apps.api.security import Principal
from packages.storage.repositories.feedback import FeedbackRepository

DDL = [
    "CREATE TABLE user_profile (user_id TEXT PRIMARY KEY, display_name TEXT)",
    """
    CREATE TABLE conversation_turn (
      turn_id TEXT PRIMARY KEY, session_id TEXT, user_id TEXT, role TEXT, content TEXT,
      user_name TEXT, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE chat_feedback (
      turn_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, user_name TEXT, question TEXT, answer TEXT,
      rating TEXT NOT NULL, reason_code TEXT, reason TEXT, created_at TIMESTAMP, updated_at TIMESTAMP
    )
    """,
]

ME = Principal(user_id="u1")


class ChatFeedbackTests(unittest.TestCase):
    def setUp(self) -> None:
        engine = create_engine("sqlite:///:memory:")
        with engine.begin() as conn:
            for statement in DDL:
                conn.execute(text(statement))
            conn.execute(text("INSERT INTO user_profile VALUES ('u1', 'Asha'), ('u2', 'Ravi')"))
        self.session = sessionmaker(bind=engine)()
        self.addCleanup(self.session.close)
        self.add_exchange("t1", "u1", "How can I sleep better?", "Keep a regular bedtime.")

    def add_exchange(self, turn_id, user_id, question, answer, name="Asha") -> None:
        for suffix, role, content in (("", "user", question), (":a", "assistant", answer)):
            self.session.execute(
                text(
                    "INSERT INTO conversation_turn (turn_id, session_id, user_id, role, content, user_name) "
                    "VALUES (:t, 's', :u, :r, :c, :n)"
                ),
                {"t": turn_id + suffix, "u": user_id, "r": role, "c": content, "n": name},
            )

    def rate(self, principal=ME, **body):
        return app_actions.handle_chat_feedback(body, principal, self.session)

    def rows(self):
        return [dict(r) for r in self.session.execute(text("SELECT * FROM chat_feedback")).mappings()]

    def assert_status(self, status: int, **body) -> None:
        with self.assertRaises(HTTPException) as ctx:
            self.rate(**body)
        self.assertEqual(ctx.exception.status_code, status)

    def test_registered_and_requires_authentication(self) -> None:
        self.assertIn("chat.feedback", action_names())
        self.assertNotIn("chat.feedback", PUBLIC_ACTIONS)

    def test_thumbs_down_stores_question_answer_reason_and_name(self) -> None:
        result = self.rate(turn_id="t1", rating="down", reason_code="incomplete", reason="  No detail ")
        self.assertEqual(
            result,
            {"action": "chat.feedback", "saved": True, "turn_id": "t1", "rating": "down",
             "reason_code": "incomplete", "reason": "No detail"},
        )
        (row,) = self.rows()
        self.assertEqual(
            (row["user_id"], row["user_name"], row["question"], row["answer"]),
            ("u1", "Asha", "How can I sleep better?", "Keep a regular bedtime."),
        )

    def test_reason_is_optional_for_both_ratings(self) -> None:
        self.assertIsNone(self.rate(turn_id="t1", rating="up")["reason_code"])
        self.assertIsNone(self.rate(turn_id="t1", rating="down")["reason"])

    def test_either_a_code_or_text_alone_is_accepted(self) -> None:
        self.rate(turn_id="t1", rating="up", reason_code="helpful")
        self.rate(turn_id="t1", rating="up", reason="Clear")
        (row,) = self.rows()
        self.assertEqual((row["reason_code"], row["reason"]), (None, "Clear"))

    def test_a_second_tap_replaces_the_first(self) -> None:
        self.rate(turn_id="t1", rating="up", reason_code="helpful")
        self.rate(turn_id="t1:a", rating="down", reason_code="inaccurate")
        (row,) = self.rows()
        self.assertEqual((row["rating"], row["reason_code"]), ("down", "inaccurate"))

    def test_none_removes_the_rating(self) -> None:
        self.rate(turn_id="t1", rating="up")
        self.rate(turn_id="t1", rating="none")
        self.assertEqual(self.rows(), [])

    def test_bad_input_is_400(self) -> None:
        self.assert_status(400, rating="up")
        self.assert_status(400, turn_id="t1", rating="love")
        self.assert_status(400, turn_id="t1", rating="up", reason_code="inaccurate")  # a "down" code
        self.assert_status(400, turn_id="t1", rating="down", reason="x" * 1001)
        self.assert_status(400, turn_id="t1", rating="down", reason=5)
        self.assertEqual(self.rows(), [])

    def test_someone_elses_or_unknown_reply_is_404(self) -> None:
        self.add_exchange("t2", "u2", "private?", "private.", name="Ravi")
        self.assert_status(404, turn_id="t2", rating="up")
        self.assert_status(404, turn_id="nope", rating="up")
        self.assertEqual(self.rows(), [])

    def test_document_text_is_not_stored_as_the_question(self) -> None:
        self.add_exchange("t3", "u1", "User uploaded document text:\nHbA1c 5.4\n\nQuestion: summarise this", "Fine.")
        self.rate(turn_id="t3", rating="up")
        self.assertEqual(self.rows()[0]["question"], "summarise this")

    def test_name_falls_back_to_the_profile_and_may_be_empty(self) -> None:
        self.add_exchange("t4", "u1", "q", "a", name=None)
        self.assertEqual(FeedbackRepository(self.session).exchange("t4", "u1")["user_name"], "Asha")
        self.add_exchange("t5", "u3", "q", "a", name=None)
        self.assertIsNone(FeedbackRepository(self.session).exchange("t5", "u3")["user_name"])


class ChatHistoryNameTests(unittest.TestCase):
    def test_saved_turns_take_the_name_from_the_profile(self) -> None:
        from packages.storage.repositories.conversation import ConversationRepository

        session = mock.Mock()
        ConversationRepository(session).append_turn(
            turn_id="t", session_id="s", user_id="u1", role="user", content="hi"
        )
        statement = str(session.execute.call_args.args[0])
        self.assertIn("user_name", statement)
        self.assertIn("SELECT display_name FROM user_profile", statement)


if __name__ == "__main__":
    unittest.main()
