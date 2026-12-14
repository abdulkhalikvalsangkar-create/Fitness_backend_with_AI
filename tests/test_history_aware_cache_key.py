"""Real bug from a deployed log: a 25-item list capped at 10 per reply.
The user said "yes" to get items 11-20, then said "yes" again expecting
21-30 -- and was served the cached 11-20 reply right back. Both "yes"
messages were otherwise an identical cache key (same text, route, user
scope, context fingerprint, locale); only the conversation history leading
up to each "yes" differed, and the cache key never looked at it.

_history_fingerprint folds a hash of the recent turns into the cache key's
fingerprint, but only for RouteLabel.PERSONAL -- the only route whose
prompt actually depends on state.history (packages/chains/personal.py's
PersonalAgent.run).
"""

import unittest
from unittest import mock

from packages.domain.enums import RouteLabel
from packages.orchestrator import nodes


def personal_state(history, text="yes"):
    value = mock.Mock()
    value.route.label = RouteLabel.PERSONAL
    value.route.category = None
    value.candidates.faq_hits = []
    value.context = None
    value.request.user_id = "u1"
    value.request.locale = "en"
    value.flags.reply_language = "English"
    value.input.text = text
    value.history = history
    return value


class HistoryFingerprintTests(unittest.TestCase):
    def test_empty_history_has_a_stable_placeholder(self) -> None:
        self.assertEqual(nodes._history_fingerprint(mock.Mock(history=[])), "nohistory")

    def test_different_history_produces_different_fingerprints(self) -> None:
        state_a = mock.Mock(history=[{"role": "assistant", "content": "items 1-10 ..."}])
        state_b = mock.Mock(history=[{"role": "assistant", "content": "items 11-20 ..."}])
        self.assertNotEqual(nodes._history_fingerprint(state_a), nodes._history_fingerprint(state_b))

    def test_identical_history_produces_the_same_fingerprint(self) -> None:
        history = [{"role": "assistant", "content": "items 1-10 ..."}]
        state_a = mock.Mock(history=list(history))
        state_b = mock.Mock(history=list(history))
        self.assertEqual(nodes._history_fingerprint(state_a), nodes._history_fingerprint(state_b))


class CacheKeyHistoryScopingTests(unittest.TestCase):
    def _key(self, state):
        with mock.patch("packages.orchestrator.nodes.get_settings") as settings:
            settings.return_value.prompt_version = "v1"
            settings.return_value.models.large_model = "m"
            settings.return_value.kb_version = "v1"
            return nodes._cache_key_for(state)

    def test_two_yes_messages_at_different_points_in_a_list_get_different_keys(self) -> None:
        # First "yes": history ends with the assistant's 1-10 reply.
        first_yes = personal_state([
            {"role": "user", "content": "please down 25 benefits of fasting"},
            {"role": "assistant", "content": "Here are the first 10 ... Want the next 10?"},
        ])
        # Second "yes": history now also includes the first "yes" exchange
        # and the 11-20 reply.
        second_yes = personal_state([
            {"role": "user", "content": "please down 25 benefits of fasting"},
            {"role": "assistant", "content": "Here are the first 10 ... Want the next 10?"},
            {"role": "user", "content": "yes"},
            {"role": "assistant", "content": "Here are the next 10 — continuing from 11. ..."},
        ])
        key_first = self._key(first_yes)
        key_second = self._key(second_yes)
        self.assertNotEqual(key_first.digest, key_second.digest)

    def test_non_personal_routes_are_not_affected_by_history(self) -> None:
        state_a = personal_state([{"role": "assistant", "content": "A"}], text="hi")
        state_a.route.label = RouteLabel.SMALLTALK
        state_b = personal_state([{"role": "assistant", "content": "B"}], text="hi")
        state_b.route.label = RouteLabel.SMALLTALK
        key_a = self._key(state_a)
        key_b = self._key(state_b)
        self.assertEqual(key_a.digest, key_b.digest)

    def test_a_long_self_contained_question_stays_cacheable_across_unrelated_chatter(self) -> None:
        # Real follow-up scenario: "what are the 5 pillars of good health?",
        # then a few unrelated questions, then the exact same question again.
        # It means the same thing regardless of what was asked in between,
        # so it must still hit the cache -- unlike a bare "yes", its meaning
        # does not depend on history, and it is well over the short-message
        # threshold that triggers history-awareness in the first place.
        question = "what are the 5 pillars of good health?"
        first_ask = personal_state([], text=question)
        second_ask = personal_state(
            [
                {"role": "user", "content": "what are the 5 pillars of good health?"},
                {"role": "assistant", "content": "Nutrition, movement, sleep, stress, connection."},
                {"role": "user", "content": "how much protein should I eat?"},
                {"role": "assistant", "content": "Roughly 1.6g per kg bodyweight is a solid start."},
            ],
            text=question,
        )
        key_first = self._key(first_ask)
        key_second = self._key(second_ask)
        self.assertEqual(key_first.digest, key_second.digest)


if __name__ == "__main__":
    unittest.main()
