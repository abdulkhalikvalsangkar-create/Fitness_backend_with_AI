"""Bounded list requests ("list 25 foods") cap at BOUNDED_LIST_BATCH_MAX
per turn, and a bare "give me more" continues the SAME numbered list
(11, 12, 13...) instead of the model restarting from 1 — the exact bug
observed live: a "give me more" after a 25-item list produced a brand new
list starting at 1 again.
"""

import unittest
from unittest import mock

from packages.chains.personal import (
    BOUNDED_LIST_BATCH_MAX,
    PersonalAgent,
    bounded_list_instruction,
    is_bare_list_continuation,
)


def user(text):
    return {"role": "user", "content": text}


def assistant(text):
    return {"role": "assistant", "content": text}


class BareContinuationDetectionTests(unittest.TestCase):
    def test_recognises_common_bare_phrases(self) -> None:
        for phrase in ["yes", "more", "give me more", "continue", "go on", "Give Me More"]:
            self.assertTrue(is_bare_list_continuation(phrase), phrase)

    def test_does_not_misfire_on_real_content_questions(self) -> None:
        for phrase in [
            "can you explain point 3 in more detail?",
            "is there a more detailed view of my sleep?",
            "what's the next step after this?",
        ]:
            self.assertFalse(is_bare_list_continuation(phrase), phrase)


class RequestedCountExtractionTests(unittest.TestCase):
    def test_no_instruction_for_an_ordinary_question(self) -> None:
        self.assertIsNone(bounded_list_instruction("what's my resting heart rate?", []))

    def test_no_instruction_for_a_bare_number_with_no_list_keyword(self) -> None:
        self.assertIsNone(bounded_list_instruction("day 25 of my plan", []))

    def test_fresh_request_under_the_batch_max_completes_in_one_turn(self) -> None:
        # Asking for 5 things needs no batching, but the instruction still
        # fires — it also carries the one-item-per-line formatting rule,
        # useful at any list length, and is harmless here since the whole
        # request fits in a single turn regardless.
        note = bounded_list_instruction("list 5 foods for muscle gain", [])
        self.assertIsNotNone(note)
        self.assertIn("items 1 through 5", note)
        self.assertIn("completes the full 5 requested", note)


class FreshBoundedListTests(unittest.TestCase):
    def test_a_large_fresh_request_is_capped_at_the_batch_max(self) -> None:
        note = bounded_list_instruction("can u list 25 types of food that can help my nutrition", [])
        self.assertIsNotNone(note)
        self.assertIn(f"items 1 through {BOUNDED_LIST_BATCH_MAX}", note)
        self.assertIn("25 items in total", note)
        self.assertIn("remaining 15", note)

    def test_a_request_exactly_at_the_batch_max_completes_in_one_turn(self) -> None:
        note = bounded_list_instruction("list 10 benefits of sleep", [])
        self.assertIn("completes the full 10 requested", note)


class ContinuationTests(unittest.TestCase):
    def test_continuation_resumes_after_the_highest_delivered_item(self) -> None:
        history = [
            user("can u list 25 types of food that can help me to improve my nutrition"),
            assistant("1. Chicken breast\n2. Eggs\n3. Greek yoghurt\n...\n10. Lean beef\n"
                       "11. Spinach 12. Broccoli 13. Bitter gourd 14. Okra 15. Bell peppers "
                       "16. Tomatoes 17. Cauliflower"),
        ]
        note = bounded_list_instruction("give me more", history)
        self.assertIsNotNone(note)
        self.assertIn("items 18 through", note)
        self.assertIn("Never restart numbering at 1", note)

    def test_continuation_finds_the_original_count_several_turns_back(self) -> None:
        history = [
            user("list 13 benefits of early sleep"),
            assistant("1. Better focus\n2. Lower stress\n3. Steadier mood\n4. Fewer headaches\n"
                      "5. Better recovery\n6. Improved immunity\n7. Stable appetite\n8. Better skin\n"
                      "9. Lower blood pressure\n10. More energy"),
            user("ok"),
            assistant("Want the remaining 3?"),
        ]
        note = bounded_list_instruction("yes please", history)
        self.assertIsNotNone(note)
        self.assertIn("13 items in total", note)
        self.assertIn("items 11 through 13", note)
        self.assertIn("completes the full 13 requested", note)

    def test_continuation_after_everything_already_delivered_says_so(self) -> None:
        history = [
            user("list 10 benefits of water"),
            assistant("1. a\n2. b\n3. c\n4. d\n5. e\n6. f\n7. g\n8. h\n9. i\n10. j"),
        ]
        note = bounded_list_instruction("more", history)
        self.assertIn("all 10 items", note)
        self.assertIn("already been given", note)

    def test_no_prior_list_in_history_means_no_bounded_instruction(self) -> None:
        # A bare "yes" with nothing list-like behind it is not a list
        # continuation at all -- leave it to the model to answer normally.
        history = [user("how am I doing on protein today?"), assistant("You're at 80g so far.")]
        self.assertIsNone(bounded_list_instruction("yes", history))


class PendingConfirmationTakesPriorityTests(unittest.TestCase):
    """"Yes" is both a listed continuation phrase AND the word that confirms
    a staged write. A pending confirmation must suppress the bounded-list
    instruction entirely, or the model gets two competing readings of the
    same reply and could continue a list while never calling
    confirm_pending_write."""

    def test_bounded_list_instruction_is_skipped_when_a_confirmation_is_pending(self) -> None:
        history = [
            {"role": "user", "content": "list 25 types of food that can help my nutrition"},
            {"role": "assistant", "content": "1. Chicken\n...\n10. Beef\n11. Spinach 12. Broccoli"},
        ]
        toolset = mock.Mock()
        toolset.call_log = []
        with mock.patch("packages.chains.personal.complete") as complete:
            complete.return_value = mock.Mock(text="Done.", tool_calls=[])
            PersonalAgent(toolset).run(
                "yes", history=history, has_pending_confirmation=True
            )
        system_content = complete.call_args.args[0][0]["content"]
        self.assertNotIn("BOUNDED LIST", system_content)

    def test_bounded_list_instruction_fires_normally_without_a_pending_confirmation(self) -> None:
        history = [
            {"role": "user", "content": "list 25 types of food that can help my nutrition"},
            {"role": "assistant", "content": "1. Chicken\n...\n10. Beef\n11. Spinach 12. Broccoli"},
        ]
        toolset = mock.Mock()
        toolset.call_log = []
        with mock.patch("packages.chains.personal.complete") as complete:
            complete.return_value = mock.Mock(text="Done.", tool_calls=[])
            PersonalAgent(toolset).run(
                "yes", history=history, has_pending_confirmation=False
            )
        system_content = complete.call_args.args[0][0]["content"]
        self.assertIn("BOUNDED LIST", system_content)


if __name__ == "__main__":
    unittest.main()
