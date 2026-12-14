"""A deadlock (or any other transient DB error) while writing the optional
answer cache must never turn an already-computed, correct answer into a
500 — and, more subtly, must not risk any real write made earlier in the
same request's transaction (e.g. a user-confirmed confirm_pending_write).

A SAVEPOINT on the shared session was tried first, on the theory that it
isolates just the cache write. A real production deadlock disproved that:
InnoDB resolves a deadlock by rolling back the VICTIM'S WHOLE TRANSACTION,
not just the active savepoint, so "ROLLBACK TO SAVEPOINT" itself then failed
with "SAVEPOINT ... does not exist" — the savepoint, and everything else in
that transaction, was already gone server-side. The fix is a genuinely
separate connection and transaction for the cache write (_store_cache_entry
in packages/orchestrator/nodes.py): its failure cannot touch the main
request's transaction at all, no matter how the server resolves it.

This reproduces the real failure mode end to end against real SQLite
sessions: cache_entry's own INSERT uses MySQL's `ON DUPLICATE KEY UPDATE`,
which SQLite does not understand, so letting that statement actually run
(not mocked) raises a genuine OperationalError the same way the reported
production deadlock did.
"""

import os
import tempfile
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
        # A real file, not sqlite:///:memory:: an in-memory engine's default
        # pool hands out the SAME single physical connection to every
        # session, so two "separate" sessions would really share one
        # transaction -- which would hide exactly the bug this suite exists
        # to catch. A file-backed DB gives each session its own connection
        # from a normal pool, the same way two separate MySQL connections
        # to the same server are genuinely independent in production.
        self._tmpdir = tempfile.TemporaryDirectory()
        # Registered first so it runs LAST (addCleanup is LIFO) -- every
        # connection must be closed/disposed before Windows will let the
        # directory holding the db file be deleted.
        self.addCleanup(self._tmpdir.cleanup)
        db_path = os.path.join(self._tmpdir.name, "test.db")
        self.engine = create_engine(f"sqlite:///{db_path}")
        self.addCleanup(self.engine.dispose)
        with self.engine.begin() as conn:
            conn.execute(text(
                "CREATE TABLE cache_entry (cache_key TEXT PRIMARY KEY, scope TEXT, "
                "route_label TEXT, category TEXT, norm_question TEXT, payload TEXT, "
                "context_fingerprint TEXT, prompt_version TEXT, model_id TEXT, "
                "kb_version TEXT, locale TEXT, embedding BLOB, is_negative INTEGER, "
                "hit_count INTEGER DEFAULT 0, last_hit_at TIMESTAMP, expires_at TIMESTAMP)"
            ))
        self.session_factory = sessionmaker(bind=self.engine)
        self.session = self.session_factory()
        self.addCleanup(self.session.close)

    def _patched_session_factory(self):
        return mock.patch(
            "packages.storage.db.get_session_factory", return_value=self.session_factory
        )

    def test_a_real_cache_write_failure_does_not_raise_out_of_persist(self) -> None:
        state = real_cache_state()
        with mock.patch.object(nodes, "ConversationRepository") as conv_repo, self._patched_session_factory():
            nodes.persist(state, self.session)  # must not raise
        conv_repo.return_value.append_turn.assert_called()

    def test_the_main_session_is_untouched_and_still_commits_after_the_cache_failure(self) -> None:
        state = real_cache_state()
        with mock.patch.object(nodes, "ConversationRepository"), self._patched_session_factory():
            nodes.persist(state, self.session)
        # The cache write runs on its own session now -- the main session
        # was never touched by its failure at all, so this commit is not
        # proving recovery from damage, it is proving there was none.
        self.session.commit()

    def test_conversation_turns_are_still_logged_after_the_cache_failure(self) -> None:
        # Same check as above, but through the real (unmocked)
        # ConversationRepository.append_turn.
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
        with mock.patch.object(nodes, "ConversationRepository") as conv_repo_cls, self._patched_session_factory():
            instance = conv_repo_cls.return_value
            instance.append_turn.side_effect = lambda **kw: fake_append_turn(self.session, **kw)
            nodes.persist(state, self.session)

        rows = self.session.execute(text("SELECT role FROM conversation_turn")).scalars().all()
        self.assertEqual(sorted(rows), ["assistant", "user"])

    def test_an_uncommitted_write_earlier_in_the_transaction_survives_a_cache_failure(self) -> None:
        """The actual production risk this fixes: a real write staged
        earlier in the same request's transaction (e.g. a confirmed save)
        must not be lost just because the cache write fails later in the
        same persist() call. Proven here by staging an uncommitted insert
        on the main session BEFORE the cache failure, then confirming it is
        still there, uncommitted-but-intact, and commits cleanly afterward
        -- a genuine SAVEPOINT-based cross-transaction wipe would have
        discarded this along with the cache write.
        """
        with self.session.get_bind().begin() as conn:
            conn.execute(text("CREATE TABLE staged_write (id INTEGER PRIMARY KEY, value TEXT)"))

        self.session.execute(text("INSERT INTO staged_write (id, value) VALUES (1, 'confirmed-save')"))

        state = real_cache_state()
        with mock.patch.object(nodes, "ConversationRepository"), self._patched_session_factory():
            nodes.persist(state, self.session)  # the cache write fails inside here

        # Still visible on the same (uncommitted) session, and commits fine.
        value = self.session.execute(text("SELECT value FROM staged_write WHERE id = 1")).scalar()
        self.assertEqual(value, "confirmed-save")
        self.session.commit()


if __name__ == "__main__":
    unittest.main()
