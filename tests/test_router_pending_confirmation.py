"""A bare "yes save it" reply, with no content of its own, must reach the
tool-using agent while a staged write awaits confirmation — not drift into
an unrelated FAQ match, which only ever looks at the current message's text
and has no way to know a confirmation is even being asked for.
"""

import unittest
from unittest import mock

from packages.domain.enums import RouteLabel
from packages.orchestrator.router import Router


class PendingConfirmationRoutingTests(unittest.TestCase):
    def router(self) -> Router:
        with mock.patch("packages.orchestrator.router.FaqRepository") as faq_repo_cls, mock.patch(
            "packages.orchestrator.router.FaqRetriever"
        ) as retriever_cls:
            faq_repo_cls.return_value.find_exact.return_value = None
            retriever_cls.return_value.retrieve.return_value = ([], None)
            return Router(mock.Mock())

    def test_forces_personal_when_a_confirmation_is_pending(self) -> None:
        outcome = self.router().route("yes save it", has_pending_confirmation=True)
        self.assertEqual(outcome.decision.label, RouteLabel.PERSONAL)
        self.assertEqual(outcome.decision.stage.value.lower(), "s0_rules")

    def test_bare_confirmation_text_without_the_flag_would_otherwise_not_be_forced(self) -> None:
        # Sanity check that the flag, not the wording, is what forces the
        # route — same text, no pending confirmation, falls through to
        # whatever the ordinary cascade decides (heuristic fallback here,
        # since FAQ/LLM stages are mocked out / unconfigured in this test).
        outcome = self.router().route("yes save it", has_pending_confirmation=False)
        self.assertNotEqual(outcome.decision.rationale, "a staged write is awaiting the user's confirmation")

    def test_safety_triage_still_wins_over_a_pending_confirmation(self) -> None:
        outcome = self.router().route(
            "I want to kill myself", has_pending_confirmation=True
        )
        self.assertEqual(outcome.decision.label, RouteLabel.UNSAFE)


if __name__ == "__main__":
    unittest.main()
