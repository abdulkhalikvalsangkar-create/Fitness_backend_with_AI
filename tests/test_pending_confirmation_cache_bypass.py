"""A generic confirmation phrase like "yes save it" must never be served
from, or written to, the answer cache. The exact failure this guards
against, observed live: an earlier conversation's "yes pls save it" (back
when the only staged writes were biomarkers) got cached; a later, different
conversation staged a BMI value via save_vitals and the user said the exact
same words — but the stale cached reply ("BMI isn't one of them...") was
served straight back, confirm_pending_write was never called, and the
staged write sat unconsumed forever. cache_probe must skip the cache read,
and persist must skip the cache write, whenever a confirmation is pending.
"""

import unittest
from unittest import mock

from packages.domain.enums import CacheTier, RouteLabel, RouteStage
from packages.domain.models import AnswerBlock, AnswerPayload, BlockType, RouteDecision
from packages.orchestrator import nodes
from packages.orchestrator.pipeline import new_state


def state_with_pending_route():
    state = new_state("u1", "yes pls save it")
    state.route = RouteDecision(
        label=RouteLabel.PERSONAL,
        confidence=0.99,
        stage=RouteStage.S0_RULES,
        rationale="a staged write is awaiting the user's confirmation",
    )
    state.flags.has_pending_confirmation = True
    return state


class CacheProbeBypassTests(unittest.TestCase):
    def test_cache_is_never_read_while_a_confirmation_is_pending(self) -> None:
        state = state_with_pending_route()
        with mock.patch.object(nodes, "CacheService") as cache:
            result_state, payload = nodes.cache_probe(state, mock.Mock())
        cache.assert_not_called()
        self.assertIsNone(payload)

    def test_cache_is_read_normally_once_nothing_is_pending(self) -> None:
        state = state_with_pending_route()
        state.flags.has_pending_confirmation = False
        with mock.patch.object(nodes, "CacheService") as cache:
            cache.return_value.probe.return_value = mock.Mock(hit=False, payload=None, tier=CacheTier.MISS)
            nodes.cache_probe(state, mock.Mock())
        cache.return_value.probe.assert_called_once()


class PersistCacheWriteBypassTests(unittest.TestCase):
    def state_with_payload(self):
        state = state_with_pending_route()
        state.payload = AnswerPayload(
            blocks=[AnswerBlock(block_id="personal_1", type=BlockType.TEXT, text="some answer")]
        )
        state.telemetry.cache_status = CacheTier.MISS
        return state

    def test_the_answer_is_not_cached_while_a_confirmation_is_pending(self) -> None:
        state = self.state_with_payload()
        with mock.patch.object(nodes, "CacheService") as cache, mock.patch.object(
            nodes, "ConversationRepository"
        ):
            nodes.persist(state, mock.MagicMock())
        cache.assert_not_called()

    def test_the_answer_is_cached_normally_once_nothing_is_pending(self) -> None:
        # The cache write now runs on its own session (see
        # packages/orchestrator/nodes.py::_store_cache_entry and
        # tests/test_persist_cache_failure.py for why), so
        # get_session_factory is stubbed out here too -- this test is only
        # about whether CacheService.store gets called, not about real DB
        # connectivity.
        state = self.state_with_payload()
        state.flags.has_pending_confirmation = False
        with mock.patch.object(nodes, "CacheService") as cache, mock.patch.object(
            nodes, "ConversationRepository"
        ), mock.patch("packages.storage.db.get_session_factory", return_value=mock.MagicMock()):
            nodes.persist(state, mock.MagicMock())
        cache.return_value.store.assert_called_once()


if __name__ == "__main__":
    unittest.main()
