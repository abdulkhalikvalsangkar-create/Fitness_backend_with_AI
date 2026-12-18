"""Human-confirmation staging for the chat tools that can write to a
user's health record (`save_lab_biomarkers`, `save_vitals`).

Neither tool writes directly. Calling one validates the input and
stages it here instead, returning a token; the model is instructed (see
`packages/chains/personal.py`'s system prompts) to describe what it found
and ask the user to confirm in plain text, and to call
`confirm_pending_write(token)` only after an explicit yes in the user's own
next message. That confirm step is what actually performs the write.

This exists because a chat-driven write is fundamentally less trustworthy
than one the account holder typed into their own app form directly
(e.g. `lifestyle.sync`, `apps/api/lifestyle_actions.py`, which still writes
immediately — there is no "whose data is this" ambiguity when the user
fills out their own form; the chatbot itself has no write access at all to
that table any more — docs/chatbot_data_access.md Part 4, item A). The
source of a chat-driven write could be
someone else's uploaded report, a misheard statement, or the model
misreading a number — a human confirmation step enforced here, in code,
rather than only in a prompt instruction, is the actual backstop.
"""

from __future__ import annotations

import json
import secrets
from datetime import datetime, timedelta
from typing import Any, Optional

from sqlalchemy import text
from sqlalchemy.orm import Session

TTL_MINUTES = 10


class PendingWriteRepository:
    def __init__(self, session: Session, user_id: str) -> None:
        if not user_id:
            raise ValueError("PendingWriteRepository requires a user_id")
        self.session = session
        self.user_id = user_id

    def stage(self, session_id: str, tool_name: str, payload: dict[str, Any], summary: str) -> str:
        """Stores `payload` (already validated by the caller — this layer
        does not re-check it) and returns a one-time confirmation token."""
        token = secrets.token_hex(16)
        # created_at is set explicitly here, from the SAME `now` as
        # expires_at, rather than left to the column's `DEFAULT
        # CURRENT_TIMESTAMP(3)`. That default is evaluated by the DB
        # SERVER's own clock/timezone, which is not guaranteed to agree
        # with this process's `datetime.utcnow()` — on at least one
        # deployment the two differed by about an hour, which made
        # `expires_at` land *before* `created_at` and every row looked
        # already-expired the instant it was written. Computing both ends
        # from one Python-side `now` keeps the whole comparison inside one
        # clock, regardless of the DB server's configured timezone.
        now = datetime.utcnow()
        self.session.execute(
            text(
                """
                INSERT INTO pending_write
                    (token, user_id, session_id, tool_name, payload, summary, created_at, expires_at)
                VALUES (:token, :uid, :sid, :tool, :payload, :summary, :created, :expires)
                """
            ),
            {
                "token": token,
                "uid": self.user_id,
                "sid": session_id,
                "tool": tool_name,
                "payload": json.dumps(payload),
                "summary": summary[:512],
                "created": now,
                "expires": now + timedelta(minutes=TTL_MINUTES),
            },
        )
        # Opportunistic cleanup, no separate job needed for a table this
        # small and this short-lived — every write here also sweeps.
        self.session.execute(
            text(
                "DELETE FROM pending_write WHERE user_id = :uid AND (expires_at < :now OR consumed = 1)"
            ),
            {"uid": self.user_id, "now": datetime.utcnow()},
        )
        return token

    def consume(self, session_id: str, token: str) -> Optional[dict[str, Any]]:
        """`{"tool_name": ..., "payload": ...}` if `token` is valid, unused,
        unexpired, and belongs to this user and conversation session — else
        `None`. Marks it consumed the moment it's found valid, so the same
        token can never be replayed into a second write."""
        row = self.session.execute(
            text(
                "SELECT tool_name, payload, expires_at, consumed FROM pending_write "
                "WHERE token = :token AND user_id = :uid AND session_id = :sid"
            ),
            {"token": token, "uid": self.user_id, "sid": session_id},
        ).mappings().first()
        if not row or row["consumed"]:
            return None
        expires_at = row["expires_at"]
        if isinstance(expires_at, str):
            # SQLite (used by this repository's own tests) returns a plain
            # string for a generic TIMESTAMP column; MySQL/MariaDB returns a
            # native datetime for DATETIME(3). Handle both.
            expires_at = datetime.fromisoformat(expires_at)
        if expires_at < datetime.utcnow():
            return None

        self.session.execute(
            text("UPDATE pending_write SET consumed = 1 WHERE token = :token"),
            {"token": token},
        )
        payload = row["payload"]
        if isinstance(payload, str):
            payload = json.loads(payload)
        return {"tool_name": row["tool_name"], "payload": payload}

    def has_pending(self, session_id: str) -> bool:
        """True if this user+session has at least one unconsumed, unexpired
        staged write. The router (packages/orchestrator/router.py) uses this
        to force a reply straight to the tool-using agent while a
        confirmation is awaited — otherwise a bare "yes save it" has no
        content of its own and can drift into an unrelated FAQ match, since
        FAQ retrieval only ever looks at the current message's text."""
        rows = self.session.execute(
            text(
                "SELECT expires_at FROM pending_write WHERE user_id = :uid "
                "AND session_id = :sid AND consumed = 0"
            ),
            {"uid": self.user_id, "sid": session_id},
        ).scalars().all()
        now = datetime.utcnow()
        for expires_at in rows:
            if isinstance(expires_at, str):
                expires_at = datetime.fromisoformat(expires_at)
            if expires_at >= now:
                return True
        return False
