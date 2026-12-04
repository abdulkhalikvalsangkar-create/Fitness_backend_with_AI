"""Listing a user's chat sessions and paging through one."""

import unittest

from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from apps.api import actions
from apps.api.main import PUBLIC_ACTIONS
from apps.api.security import Principal

DDL = [
    """
    CREATE TABLE conversation_turn (
      turn_id TEXT PRIMARY KEY, session_id TEXT, user_id TEXT, role TEXT, content TEXT,
      created_at TEXT
    )
    """,
    "CREATE TABLE chat_feedback (turn_id TEXT PRIMARY KEY, user_id TEXT, rating TEXT)",
]
ME = Principal(user_id="u1")


class ChatSessionTests(unittest.TestCase):
    def setUp(self) -> None:
        engine = create_engine("sqlite:///:memory:")
        with engine.begin() as conn:
            for statement in DDL:
                conn.execute(text(statement))
        self.session = sessionmaker(bind=engine)()
        self.addCleanup(self.session.close)

    def exchange(self, turn_id, session_id, question, answer, minute, user="u1") -> None:
        # Question and reply share a timestamp, the awkward case for ordering.
        for suffix, role, content in (("", "user", question), (":a", "assistant", answer)):
            self.session.execute(
                text("INSERT INTO conversation_turn VALUES (:t, :s, :u, :r, :c, :at)"),
                {"t": turn_id + suffix, "s": session_id, "u": user, "r": role, "c": content,
                 "at": f"2026-12-01 10:{minute:02d}:00"},
            )

    def sessions(self, **body):
        return actions.handle_history_sessions(body, ME, self.session)

    def history(self, **body):
        return actions.handle_history(body, ME, self.session)

    def test_registered_and_requires_authentication(self) -> None:
        self.assertIn("history.sessions", actions.action_names())
        self.assertNotIn("history.sessions", PUBLIC_ACTIONS)

    def test_lists_only_my_sessions_most_recent_first(self) -> None:
        self.exchange("t1", "old", "first question", "a1", 1)
        self.exchange("t2", "new", "second question", "a2", 5)
        self.exchange("t3", "old", "follow up", "a3", 3)
        self.exchange("t4", "theirs", "private", "private", 9, user="u2")
        result = self.sessions()
        self.assertEqual([s["session_id"] for s in result["sessions"]], ["new", "old"])
        old = result["sessions"][1]
        self.assertEqual((old["title"], old["last_message"], old["message_count"]), ("first question", "a3", 4))
        self.assertEqual((result["has_more"], result["next_offset"]), (False, None))

    def test_scan_only_sessions_are_not_listed(self) -> None:
        self.exchange("t1", "scan", "", "Verdict: safe", 1)
        self.assertEqual(self.sessions()["sessions"], [])

    def test_titles_are_short_and_never_the_document_text(self) -> None:
        self.exchange("t1", "doc", "User uploaded document text:\nSECRET\n\nQuestion: summarise this", "ok", 1)
        self.exchange("t2", "long", "word " * 50, "ok", 2)
        long, doc = self.sessions()["sessions"]
        self.assertEqual(doc["title"], "summarise this")
        self.assertLessEqual(len(long["title"]), 60)
        self.assertEqual(self.history(session_id="doc")["turns"][0]["content"], "summarise this")

    def test_session_paging(self) -> None:
        for i in range(3):
            self.exchange(f"t{i}", f"s{i}", "q", "a", i)
        first = self.sessions(limit=2)
        self.assertEqual((first["has_more"], first["next_offset"]), (True, 2))
        rest = self.sessions(limit=2, offset=first["next_offset"])
        self.assertEqual([s["session_id"] for s in rest["sessions"]], ["s0"])
        self.assertFalse(rest["has_more"])

    def test_history_pages_back_through_a_whole_conversation_in_order(self) -> None:
        for i in range(3):
            self.exchange(f"t{i}", "s", f"q{i}", f"a{i}", i)
        newest = self.history(session_id="s", limit=4)
        self.assertEqual([t["content"] for t in newest["turns"]], ["q1", "a1", "q2", "a2"])
        self.assertEqual((newest["has_more"], newest["next_offset"]), (True, 4))
        older = self.history(session_id="s", limit=4, offset=4)
        self.assertEqual([t["content"] for t in older["turns"]], ["q0", "a0"])
        self.assertFalse(older["has_more"])

    def test_history_gives_turn_id_and_rating(self) -> None:
        self.exchange("t1", "s", "q", "a", 1)
        self.session.execute(text("INSERT INTO chat_feedback VALUES ('t1', 'u1', 'up')"))
        question, reply = self.history(session_id="s")["turns"]
        self.assertEqual((question["turn_id"], question["rating"]), ("t1", None))
        self.assertEqual((reply["turn_id"], reply["rating"]), ("t1", "up"))

    def test_another_users_session_is_empty(self) -> None:
        self.exchange("t1", "theirs", "q", "a", 1, user="u2")
        self.assertEqual(self.history(session_id="theirs")["turns"], [])

    def test_bad_paging_is_400(self) -> None:
        with self.assertRaises(HTTPException) as ctx:
            self.sessions(limit="many")
        self.assertEqual(ctx.exception.status_code, 400)


if __name__ == "__main__":
    unittest.main()
