"""Thumbs up / down on chat replies.

The app sends only which reply and what the user thought of it. Question, answer
and name are read from our own records, so a client cannot store text that was
never said, or rate somebody else's chat.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import text
from sqlalchemy.orm import Session

RATINGS = ("up", "down")
REASON_CODES = {
    "up": ("accurate", "helpful", "easy_to_understand", "other"),
    "down": ("inaccurate", "not_helpful", "incomplete", "unsafe", "hard_to_understand", "other"),
}
REASON_MAX = 1000

# `handle_chat` stores a question about an upload with the document's text in
# front of it; the feedback row wants what the user actually asked.
_DOCUMENT_PREFIX = "User uploaded document text:"
_QUESTION_MARKER = "\n\nQuestion: "


def asked(content: Optional[str]) -> Optional[str]:
    if content and content.startswith(_DOCUMENT_PREFIX) and _QUESTION_MARKER in content:
        return content.rsplit(_QUESTION_MARKER, 1)[1]
    return content


class FeedbackRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def exchange(self, turn_id: str, user_id: str) -> Optional[dict[str, Any]]:
        """The question and answer of one of this user's turns, or None."""
        params = {"q": turn_id, "a": f"{turn_id}:a", "uid": user_id}
        rows = self.session.execute(
            text(
                "SELECT turn_id, role, content, user_name FROM conversation_turn "
                "WHERE user_id = :uid AND turn_id IN (:q, :a)"
            ),
            params,
        ).mappings().all()
        by_role = {r["role"]: r for r in rows}
        reply = by_role.get("assistant")
        if reply is None:
            return None
        question = by_role.get("user")

        name = reply["user_name"] or self.session.execute(
            text("SELECT display_name FROM user_profile WHERE user_id = :uid"), {"uid": user_id}
        ).scalar()
        return {
            "question": asked(question["content"]) if question else None,
            "answer": reply["content"],
            "user_name": name,
        }

    def save(
        self,
        turn_id: str,
        user_id: str,
        exchange: dict[str, Any],
        rating: str,
        reason_code: Optional[str],
        reason: Optional[str],
    ) -> None:
        """Insert, or replace the earlier rating of the same reply."""
        values = {
            "tid": turn_id,
            "uid": user_id,
            "name": exchange["user_name"],
            "q": exchange["question"],
            "a": exchange["answer"],
            "rating": rating,
            "code": reason_code,
            "reason": reason,
            "now": datetime.now(timezone.utc).replace(tzinfo=None),
        }
        updated = self.session.execute(
            text(
                "UPDATE chat_feedback SET user_name = :name, question = :q, answer = :a, "
                "rating = :rating, reason_code = :code, reason = :reason, updated_at = :now "
                "WHERE turn_id = :tid AND user_id = :uid"
            ),
            values,
        ).rowcount
        if not updated:
            self.session.execute(
                text(
                    "INSERT INTO chat_feedback (turn_id, user_id, user_name, question, answer, "
                    "rating, reason_code, reason, created_at, updated_at) "
                    "VALUES (:tid, :uid, :name, :q, :a, :rating, :code, :reason, :now, :now)"
                ),
                values,
            )

    def remove(self, turn_id: str, user_id: str) -> None:
        self.session.execute(
            text("DELETE FROM chat_feedback WHERE turn_id = :tid AND user_id = :uid"),
            {"tid": turn_id, "uid": user_id},
        )
