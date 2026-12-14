"""Reintroduces the "list N things" cap-with-continuation behaviour, this
time designed around two things that must not break:

1. A pending save confirmation takes priority. A bare "yes" after the
   assistant staged a write must always mean "confirm", never "continue the
   list" — so the batching instruction is suppressed entirely whenever
   has_pending_confirmation is true (packages/chains/personal.py), the same
   way the original attempt at this feature worked before it was reverted.
2. Continuation rides on the conversation-history wiring already built for
   the router/language-detector fix (state.history -> PersonalAgent.run's
   `history` param) rather than a new dedicated state table — the model
   sees its own earlier numbered reply in context and is told to continue
   from there, not restart at 1.
"""

import unittest
from unittest import mock

from packages.chains import personal
from packages.orchestrator import nodes


def completion(text: str = "1. First.\n2. Second.") -> mock.Mock:
    return mock.Mock(text=text, to_cost=mock.Mock(return_value="cost"), tool_calls=[])


class FakeToolset:
    call_log: list[str] = []

    def execute(self, name, args):
        return {}


class LongListInstructionPromptTests(unittest.TestCase):
    def test_batching_instruction_present_when_nothing_pending(self) -> None:
        with mock.patch.object(personal, "complete", return_value=completion()) as complete:
            personal.PersonalAgent(FakeToolset()).run("list 50 benefits of sleep")
        system = complete.call_args.args[0][0]["content"]
        self.assertIn(f"{personal.LIST_BATCH_SIZE}", system)
        self.assertIn("continue", system.lower())

    def test_batching_instruction_is_suppressed_when_confirmation_is_pending(self) -> None:
        with mock.patch.object(personal, "complete", return_value=completion()) as complete:
            personal.PersonalAgent(FakeToolset()).run(
                "list 50 benefits of sleep", has_pending_confirmation=True
            )
        system = complete.call_args.args[0][0]["content"]
        self.assertNotIn(personal._LONG_LIST_INSTRUCTION, system)
        self.assertIn("awaiting the user's confirmation", system)

    def test_pending_note_says_bare_yes_is_not_a_continuation_request(self) -> None:
        with mock.patch.object(personal, "complete", return_value=completion()) as complete:
            personal.PersonalAgent(FakeToolset()).run("yes", has_pending_confirmation=True)
        system = complete.call_args.args[0][0]["content"]
        self.assertIn('"yes"', system)
        self.assertIn("confirmation reply", system)


class NarrowTriggerScopeTests(unittest.TestCase):
    """The batching/continuation reflex must only fire for an explicit
    "give me N things" request -- never just because an ordinary answer
    (e.g. the values extracted from an uploaded report) happens to come out
    as a short numbered list."""

    def test_instruction_explicitly_excludes_naturally_occurring_short_lists(self) -> None:
        self.assertIn("reporting the lab values you found", personal._LONG_LIST_INSTRUCTION)
        self.assertIn("never cap it and never add", personal._LONG_LIST_INSTRUCTION)

    def test_document_system_never_carries_the_batching_instruction(self) -> None:
        # A report's extracted parameters (however many there are) go
        # through DOCUMENT_SYSTEM, which must never see this instruction at
        # all -- structurally impossible to over-trigger there.
        self.assertNotIn(personal._LONG_LIST_INSTRUCTION, personal.DOCUMENT_SYSTEM)

    def test_narrow_trigger_requires_an_explicit_count_or_every(self) -> None:
        self.assertIn("explicitly asks for a specific count", personal._LONG_LIST_INSTRUCTION)


class MultilingualContinuationAndConfirmationTests(unittest.TestCase):
    def test_long_list_instruction_is_not_english_only(self) -> None:
        self.assertIn("in any language", personal._LONG_LIST_INSTRUCTION.lower())
        self.assertIn("Hindi", personal._LONG_LIST_INSTRUCTION)

    def test_pending_note_treats_continue_and_more_as_confirmation_words_too(self) -> None:
        self.assertIn('"continue"', personal._PENDING_CONFIRMATION_LIST_NOTE)
        self.assertIn('"more"', personal._PENDING_CONFIRMATION_LIST_NOTE)

    def test_pending_note_accepts_non_english_affirmatives(self) -> None:
        for word in ("हाँ", "sí", "oui", "ja", "はい"):
            self.assertIn(word, personal._PENDING_CONFIRMATION_LIST_NOTE)

    def test_main_confirm_instruction_states_any_language_counts(self) -> None:
        self.assertIn("ANY of the languages you support", personal.SYSTEM)
        for word in ("हाँ", "sí", "oui", "ja", "はい"):
            self.assertIn(word, personal.SYSTEM)

    def test_document_confirm_instruction_states_any_language_counts(self) -> None:
        for word in ("हाँ", "sí", "oui", "ja", "はい"):
            self.assertIn(word, personal.DOCUMENT_SYSTEM)


class PersonalAgentNodeWiringTests(unittest.TestCase):
    def test_node_forwards_has_pending_confirmation_to_the_agent(self) -> None:
        value = mock.Mock()
        value.input.text = "give me more"
        value.route.label.value = "PERSONAL"
        value.context = None
        value.flags.reply_language = "English"
        value.flags.has_pending_confirmation = True
        value.history = []
        value.candidates.cache_hits = []
        with mock.patch.object(nodes, "FaqRepository"), mock.patch(
            "packages.chains.providers.is_configured", return_value=True
        ), mock.patch(
            "packages.orchestrator.nodes.ConversationRepository"
        ) as conv_repo, mock.patch.object(
            personal.PersonalAgent, "run", return_value=mock.Mock(ok=True, text="ok", completions=[], tools_used=[])
        ) as run_mock, mock.patch.object(
            nodes, "JobRepository"
        ):
            conv_repo.return_value.get_summary.return_value = None
            nodes.personal_agent(value, mock.Mock())
        self.assertTrue(run_mock.call_args.kwargs["has_pending_confirmation"])


if __name__ == "__main__":
    unittest.main()
