"""A bare "ok"/"okay"/"cool"/"great"/"got it" is genuine smalltalk almost
always, and the router's free, deterministic _GREETING shortcut should keep
handling it that way (arch.md P5 -- no model spend for a plain "ok"). But
when the assistant's immediately preceding reply offered to continue a
batched list (personal.py's LIST_BATCH_SIZE convention, e.g. "Want the next
10?"), the SAME words mean "yes, continue" -- and the greeting shortcut
would otherwise swallow them into a generic smalltalk reply before the
list-aware agent ever sees them. _last_reply_offered_more + the router's
has_pending_list_offer flag narrows the shortcut's exclusion to exactly
that case, leaving every other greeting (including these same words with no
pending offer) on the free, fast path, unchanged.
"""

import unittest
from unittest import mock

from packages.domain.enums import RouteLabel
from packages.orchestrator import nodes
from packages.orchestrator.router import Router


def router_instance():
    with mock.patch("packages.orchestrator.router.FaqRepository") as faq_repo_cls, mock.patch(
        "packages.orchestrator.router.FaqRetriever"
    ) as retriever_cls:
        faq_repo_cls.return_value.find_exact.return_value = None
        retriever_cls.return_value.retrieve.return_value = ([], None)
        return Router(mock.Mock())


class LastReplyOfferedMoreTests(unittest.TestCase):
    def test_true_when_the_last_assistant_turn_offers_more(self) -> None:
        history = [
            {"role": "user", "content": "list 25 benefits of fasting"},
            {"role": "assistant", "content": "Here are the first 10 ... Want the next 10?"},
        ]
        self.assertTrue(nodes._last_reply_offered_more(history))

    def test_true_for_the_alternate_phrasing_seen_live(self) -> None:
        history = [
            {"role": "assistant", "content": "...I'll keep going if you want the rest."},
        ]
        self.assertTrue(nodes._last_reply_offered_more(history))

    def test_false_when_the_last_reply_is_ordinary(self) -> None:
        history = [
            {"role": "user", "content": "what is my WBC count"},
            {"role": "assistant", "content": "Your WBC count is 6.8 K/uL, within normal range."},
        ]
        self.assertFalse(nodes._last_reply_offered_more(history))

    def test_false_on_empty_history(self) -> None:
        self.assertFalse(nodes._last_reply_offered_more([]))
        self.assertFalse(nodes._last_reply_offered_more(None))

    def test_false_when_the_most_recent_turn_is_the_users_own(self) -> None:
        history = [{"role": "user", "content": "hello"}]
        self.assertFalse(nodes._last_reply_offered_more(history))


class RouterAmbiguousAckTests(unittest.TestCase):
    def test_ok_is_smalltalk_with_no_pending_offer(self) -> None:
        outcome = router_instance().route("ok", has_pending_list_offer=False)
        self.assertEqual(outcome.decision.label, RouteLabel.SMALLTALK)

    def test_ok_falls_through_past_the_greeting_shortcut_when_a_list_offer_is_pending(self) -> None:
        outcome = router_instance().route("ok", has_pending_list_offer=True)
        # S1/S2 are mocked to miss and no model is configured in this test,
        # so it lands on the heuristic fallback -- the point being proven is
        # that it is NOT the S0_RULES "greeting or acknowledgement" decision.
        self.assertNotEqual(outcome.decision.rationale, "greeting or acknowledgement")

    def test_okay_also_falls_through_when_a_list_offer_is_pending(self) -> None:
        outcome = router_instance().route("okay", has_pending_list_offer=True)
        self.assertNotEqual(outcome.decision.rationale, "greeting or acknowledgement")

    def test_unambiguous_greetings_are_never_affected(self) -> None:
        # "hi"/"bye"/"thanks" are not in _AMBIGUOUS_ACK at all -- a pending
        # list offer must not change their routing.
        for word in ("hi", "bye", "thanks"):
            outcome = router_instance().route(word, has_pending_list_offer=True)
            self.assertEqual(outcome.decision.label, RouteLabel.SMALLTALK, msg=word)

    def test_pending_confirmation_still_wins_over_everything(self) -> None:
        # Pending-write confirmation is a stronger, independent priority --
        # must not regress now that a second flag exists alongside it.
        outcome = router_instance().route(
            "ok", has_pending_confirmation=True, has_pending_list_offer=True
        )
        self.assertEqual(outcome.decision.label, RouteLabel.PERSONAL)


class RouteNodeWiringTests(unittest.TestCase):
    def test_route_node_passes_the_detected_offer_flag_to_the_router(self) -> None:
        value = mock.Mock()
        value.history = [{"role": "assistant", "content": "Want the next 10?"}]
        value.input.text = "ok"
        value.input.attachments = []
        value.input.scan_type = None
        value.flags.safety_flags = []
        with mock.patch(
            "packages.storage.repositories.pending_write.PendingWriteRepository"
        ) as pwr, mock.patch("packages.orchestrator.nodes.Router") as router_cls:
            pwr.return_value.has_pending.return_value = False
            nodes.route(value, mock.Mock())
        self.assertTrue(router_cls.return_value.route.call_args.kwargs["has_pending_list_offer"])


if __name__ == "__main__":
    unittest.main()
