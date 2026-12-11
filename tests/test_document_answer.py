"""A question about an uploaded document takes one model call, not an agent loop."""

import unittest
from unittest import mock

from packages.chains import personal
from packages.orchestrator import nodes

QUESTION = "User uploaded document text:\nHbA1c 5.4%\n\nQuestion: summarise this report"


def completion(text: str = "Your HbA1c is 5.4%.") -> mock.Mock:
    # tool_calls=[] matches the real Completion dataclass's default — a bare
    # Mock() auto-vivifies the attribute instead of returning the falsy
    # empty-list a real "no tool calls" completion has.
    return mock.Mock(text=text, to_cost=mock.Mock(return_value="cost"), tool_calls=[])


def state(message: str) -> mock.Mock:
    value = mock.Mock()
    value.input.text = message
    value.context = None
    value.flags.degraded_sources = []
    value.telemetry.token_costs = []
    value.candidates.cache_hits = []
    return value


def tool_call_completion(name: str, arguments: str = "{}", text: str = "") -> mock.Mock:
    return mock.Mock(
        text=text,
        to_cost=mock.Mock(return_value="cost"),
        tool_calls=[{"id": "call_1", "function": {"name": name, "arguments": arguments}}],
    )


class FakeToolset:
    """A minimal double for HealthToolset — records what it was asked to run."""

    def __init__(self) -> None:
        self.call_log: list[str] = []
        self.executed: list[tuple[str, dict]] = []

    def execute(self, name: str, args: dict) -> dict:
        self.call_log.append(name)
        self.executed.append((name, args))
        return {"saved": args}


class AnswerAboutDocumentTests(unittest.TestCase):
    def test_exactly_one_call_without_tools_when_no_toolset_given(self) -> None:
        with mock.patch.object(personal, "complete", return_value=completion()) as complete:
            result = personal.answer_about_document(QUESTION)
        self.assertTrue(result.ok)
        complete.assert_called_once()
        self.assertNotIn("tools", complete.call_args.kwargs)
        self.assertEqual(complete.call_args.args[0][-1]["content"], QUESTION)

    def test_todays_date_is_in_the_system_message(self) -> None:
        # The bug this guards: the model previously had no real clock fact
        # and guessed the current date, wrongly flagging a same-day report
        # as "in the future".
        with mock.patch.object(personal, "complete", return_value=completion()) as complete:
            personal.answer_about_document(QUESTION)
        system_content = complete.call_args.args[0][0]["content"]
        self.assertIn(f"Today's date is {personal.date.today().isoformat()}", system_content)

    def test_only_write_tools_are_offered_when_a_toolset_is_given(self) -> None:
        toolset = FakeToolset()
        with mock.patch.object(personal, "complete", return_value=completion()) as complete:
            personal.answer_about_document(QUESTION, toolset=toolset)
        offered = {s["function"]["name"] for s in complete.call_args.kwargs["tools"]}
        self.assertEqual(
            offered,
            {"save_lab_biomarkers", "save_lifestyle_factor", "save_vitals", "confirm_pending_write"},
        )

    def test_a_requested_save_actually_calls_the_tool(self) -> None:
        toolset = FakeToolset()
        first = tool_call_completion("save_lab_biomarkers", '{"albumin_value": 4.3, "albumin_unit": "g/dL"}')
        second = completion("Saved your albumin reading.")
        with mock.patch.object(personal, "complete", side_effect=[first, second]) as complete:
            result = personal.answer_about_document("please save this report", toolset=toolset)
        self.assertTrue(result.ok)
        self.assertEqual(result.text, "Saved your albumin reading.")
        self.assertEqual(toolset.executed, [("save_lab_biomarkers", {"albumin_value": 4.3, "albumin_unit": "g/dL"})])
        self.assertEqual(result.tools_used, ["save_lab_biomarkers"])
        self.assertEqual(complete.call_count, 2)  # bounded: one tool round, then one final reply

    def test_no_tool_call_means_a_single_completion_even_with_a_toolset(self) -> None:
        toolset = FakeToolset()
        with mock.patch.object(personal, "complete", return_value=completion()) as complete:
            personal.answer_about_document(QUESTION, toolset=toolset)
        complete.assert_called_once()
        self.assertEqual(toolset.executed, [])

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
