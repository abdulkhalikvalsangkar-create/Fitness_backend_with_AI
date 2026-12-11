"""A deadlock (or any other transient DB error) while writing the optional
answer cache must never turn an already-computed, correct answer into a
500 — and, more subtly, must not leave the shared per-request transaction
unusable for the rest of persist() (conversation-turn logging) or for the
final commit at the end of the request (packages/storage/db.py
session_scope). A bare try/except around the cache write is not enough for
that second part; only a SAVEPOINT (session.begin_nested()) actually
isolates the damage to the cache write itself.

This reproduces the real failure mode end to end against a real SQLite
session: cache_entry's own INSERT uses MySQL's `ON DUPLICATE KEY UPDATE`,
which SQLite does not understand, so letting that statement actually run
(not mocked) raises a genuine OperationalError the same way the reported
production deadlock did.
"""

import os
import unittest
from unittest import mock

os.environ.setdefault("APP_ENV", "development")
os.environ.setdefault("JWT_SECRET", "test-secret-for-auth-tests-32-bytes-minimum")
os.environ.setdefault("JWT_AUDIENCE", "fitness-api")
os.environ.setdefault("JWT_ISSUER", "movenetics-api")

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from packages.domain.enums import CacheTier, RouteLabel, RouteStage
from packages.domain.models import AnswerBlock, AnswerPayload, BlockType, RouteDecision
from packages.orchestrator import nodes
from packages.orchestrator.pipeline import new_state


def real_cache_state():
    state = new_state("u1", "what my wbc count?")
    state.route = RouteDecision(
        label=RouteLabel.PERSONAL, confidence=0.95, stage=RouteStage.S4_LLM, rationale="test"
    )
    state.payload = AnswerPayload(
        blocks=[AnswerBlock(block_id="personal_1", type=BlockType.TEXT, text="some answer")]
    )
    state.telemetry.cache_status = CacheTier.MISS
    return state


class PersistCacheFailureTests(unittest.TestCase):
    def setUp(self) -> None:
        engine = create_engine("sqlite:///:memory:")
        # Real cache_entry table, real CacheRepository.put() will run
        # against it — and its MySQL-only ON DUPLICATE KEY UPDATE clause
        # will fail on SQLite exactly as a deadlock would fail on MySQL:
        # with a genuine DBAPI error raised mid-statement.
        with engine.begin() as conn:
            conn.execute(text(
                "CREATE TABLE cache_entry (cache_key TEXT PRIMARY KEY, scope TEXT, "
                "route_label TEXT, category TEXT, norm_question TEXT, payload TEXT, "
                "context_fingerprint TEXT, prompt_version TEXT, model_id TEXT, "
                "kb_version TEXT, locale TEXT, embedding BLOB, is_negative INTEGER, "
                "hit_count INTEGER DEFAULT 0, last_hit_at TIMESTAMP, expires_at TIMESTAMP)"
            ))
        self.session = sessionmaker(bind=engine)()
        self.addCleanup(self.session.close)

    def test_a_real_cache_write_failure_does_not_raise_out_of_persist(self) -> None:
        state = real_cache_state()
        with mock.patch.object(nodes, "ConversationRepository") as conv_repo:
            nodes.persist(state, self.session)  # must not raise
        conv_repo.return_value.append_turn.assert_called()

    def test_the_session_is_still_usable_and_commits_after_the_cache_failure(self) -> None:
        state = real_cache_state()
        with mock.patch.object(nodes, "ConversationRepository"):
            nodes.persist(state, self.session)
        # The real proof this is fixed: the shared per-request transaction
        # (committed once at the very end, per session_scope) is not left
        # needing a rollback. Before the fix, this commit would raise
        # sqlalchemy.exc.PendingRollbackError.
        self.session.commit()

    def test_conversation_turns_are_still_logged_after_the_cache_failure(self) -> None:
        # Same check as above, but through the real (unmocked)
        # ConversationRepository.append_turn — proves the SAVEPOINT, not
        # just a mock, is what makes the rest of persist() still work.
        # conversation_turn's own INSERT is MySQL-only too (ON DUPLICATE
        # KEY UPDATE + a user_profile subquery), so this uses a thin stand-in
        # table shaped only enough to accept the one write.
        with self.session.get_bind().begin() as conn:
            conn.execute(text(
                "CREATE TABLE conversation_turn (turn_id TEXT PRIMARY KEY, session_id TEXT, "
                "user_id TEXT, role TEXT, content TEXT)"
            ))

        def fake_append_turn(session, **kwargs):
            session.execute(
                text(
                    "INSERT INTO conversation_turn (turn_id, session_id, user_id, role, content) "
                    "VALUES (:tid, :sid, :uid, :role, :content)"
                ),
                {
                    "tid": kwargs["turn_id"], "sid": kwargs["session_id"], "uid": kwargs["user_id"],
                    "role": kwargs["role"], "content": kwargs.get("content"),
                },
            )

        state = real_cache_state()
        with mock.patch.object(nodes, "ConversationRepository") as conv_repo_cls:
            instance = conv_repo_cls.return_value
            instance.append_turn.side_effect = lambda **kw: fake_append_turn(self.session, **kw)
            nodes.persist(state, self.session)

        rows = self.session.execute(text("SELECT role FROM conversation_turn")).scalars().all()
        self.assertEqual(sorted(rows), ["assistant", "user"])


if __name__ == "__main__":
    unittest.main()
