"""A question about an uploaded document takes one model call, not an agent loop."""

import unittest
from unittest import mock

from packages.chains import personal
from packages.orchestrator import nodes

QUESTION = "User uploaded document text:\nHbA1c 5.4%\n\nQuestion: summarise this report"


def completion(text: str = "Your HbA1c is 5.4%.") -> mock.Mock:
    return mock.Mock(text=text, to_cost=mock.Mock(return_value="cost"))


def state(message: str) -> mock.Mock:
    value = mock.Mock()
    value.input.text = message
    value.context = None
    value.flags.degraded_sources = []
    value.telemetry.token_costs = []
    value.candidates.cache_hits = []
    return value


class AnswerAboutDocumentTests(unittest.TestCase):
    def test_exactly_one_call_without_tools(self) -> None:
        with mock.patch.object(personal, "complete", return_value=completion()) as complete:
            result = personal.answer_about_document(QUESTION)
        self.assertTrue(result.ok)
        complete.assert_called_once()
        self.assertNotIn("tools", complete.call_args.kwargs)
        self.assertEqual(complete.call_args.args[0][-1]["content"], QUESTION)

    def test_provider_failure_is_reported(self) -> None:
        with mock.patch.object(personal, "complete", side_effect=personal.ProviderError("down")):
            self.assertFalse(personal.answer_about_document(QUESTION).ok)


class PersonalNodeTests(unittest.TestCase):
    def run_node(self, value, reply):
        with mock.patch.object(nodes, "FaqRepository") as faq, mock.patch(
            "packages.chains.providers.is_configured", return_value=True
        ), mock.patch.object(personal, "complete", reply), mock.patch.object(
            personal.PersonalAgent, "run"
        ) as agent:
            nodes.personal_agent(value, mock.Mock())
        return faq, agent

    def test_document_questions_skip_the_agent_and_the_faq_backlog(self) -> None:
        value = state(QUESTION)
        faq, agent = self.run_node(value, mock.Mock(return_value=completion()))
        agent.assert_not_called()
        faq.return_value.record_unmatched.assert_not_called()
        self.assertEqual([b.text for b in value.draft.answer_blocks], ["Your HbA1c is 5.4%."])
        self.assertEqual(value.candidates.cache_hits, [])  # nothing for the entailment call

    def test_a_failed_reply_says_so(self) -> None:
        value = state(QUESTION)
        self.run_node(value, mock.Mock(side_effect=personal.ProviderError("down")))
        self.assertEqual(value.flags.degraded_sources, ["model_provider"])
        self.assertIn("couldn't reach", value.draft.answer_blocks[0].text)


if __name__ == "__main__":
    unittest.main()
