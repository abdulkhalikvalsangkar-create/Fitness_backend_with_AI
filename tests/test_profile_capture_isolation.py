"""_enqueue_profile_capture runs on its own session now, for the same
reason as _store_cache_entry (see test_persist_cache_failure.py): a
SAVEPOINT on the shared request session does not actually isolate a
deadlock here from the two conversation-turn rows persist() just wrote
above it -- a genuine InnoDB deadlock rolls back the whole transaction
server-side, not just the savepoint.
"""

import unittest
from unittest import mock

from packages.orchestrator import nodes
from packages.orchestrator.pipeline import new_state


def state_needing_capture():
    # "I'm allergic to peanuts" matches may_contain_profile_data.
    return new_state("u1", "I'm allergic to peanuts")


class ProfileCaptureIsolationTests(unittest.TestCase):
    def test_uses_its_own_session_not_the_request_session(self) -> None:
        state = state_needing_capture()
        request_session = mock.MagicMock()
        fake_job_session = mock.MagicMock()
        with mock.patch.object(nodes, "JobRepository") as job_repo, mock.patch(
            "packages.storage.db.get_session_factory",
            return_value=mock.Mock(return_value=fake_job_session),
        ):
            nodes._enqueue_profile_capture(state, request_session)
        job_repo.assert_called_once_with(fake_job_session)
        request_session.execute.assert_not_called()
        fake_job_session.commit.assert_called_once()
        fake_job_session.close.assert_called_once()

    def test_a_failure_is_caught_rolled_back_and_never_raises(self) -> None:
        state = state_needing_capture()
        fake_job_session = mock.MagicMock()
        with mock.patch.object(
            nodes, "JobRepository", side_effect=RuntimeError("deadlock")
        ), mock.patch(
            "packages.storage.db.get_session_factory",
            return_value=mock.Mock(return_value=fake_job_session),
        ):
            nodes._enqueue_profile_capture(state, mock.MagicMock())  # must not raise
        fake_job_session.rollback.assert_called_once()
        fake_job_session.close.assert_called_once()

    def test_skipped_entirely_when_the_message_has_no_profile_data(self) -> None:
        state = new_state("u1", "hi")
        with mock.patch("packages.storage.db.get_session_factory") as get_factory:
            nodes._enqueue_profile_capture(state, mock.MagicMock())
        get_factory.assert_not_called()


if __name__ == "__main__":
    unittest.main()
