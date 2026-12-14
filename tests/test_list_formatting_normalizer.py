"""Real bug from a deployed screenshot: asked for a 50-item list, the model
gave items 1-10 one per line, then ran 11-50 together as dense paragraphs
under bold headers ("**Recovery & physical performance** 11. Faster muscle
repair overnight. 12. Higher testosterone..."). The model had completed its
full answer (no token truncation) and the system prompt already said to
keep formatting consistent -- the model just didn't reliably follow it.

guard_out()'s _normalize_list_formatting is a deterministic fix: it finds
any run of at least 3 consecutive integers (N, N+1, N+2, ...) each followed
by ". " and forces each onto its own line, regardless of what the model did.
"""

import unittest
from unittest import mock

from packages.domain.enums import BlockType
from packages.orchestrator.nodes import _normalize_list_formatting, _renumber_crammed_list


class RenumberCrammedListTests(unittest.TestCase):
    def test_crammed_run_is_split_one_per_line(self) -> None:
        text = "11. Faster muscle repair. 12. Higher testosterone. 13. Better glycogen replenishment."
        result = _renumber_crammed_list(text)
        self.assertEqual(
            result,
            "11. Faster muscle repair.\n12. Higher testosterone.\n13. Better glycogen replenishment.",
        )

    def test_header_immediately_before_the_list_gets_its_own_line(self) -> None:
        text = "**Recovery** 11. Faster repair. 12. Higher testosterone. 13. Better glycogen."
        result = _renumber_crammed_list(text)
        self.assertEqual(
            result,
            "**Recovery**\n11. Faster repair.\n12. Higher testosterone.\n13. Better glycogen.",
        )

    def test_already_one_per_line_is_left_alone(self) -> None:
        text = "1. First item.\n2. Second item.\n3. Third item."
        self.assertEqual(_renumber_crammed_list(text), text)

    def test_decimal_numbers_are_never_touched(self) -> None:
        text = "Cortisol dropped by up to 7.5 mg, and recovery improved by 2.3 percent overall."
        self.assertEqual(_renumber_crammed_list(text), text)

    def test_two_coincidental_sequential_numbers_in_prose_are_left_alone(self) -> None:
        # Only a genuine run of >= 3 counts; 2 isolated numbers that happen
        # to be consecutive is not evidence of a real list.
        text = "Day 4. Day 5. you should start noticing a difference."
        self.assertEqual(_renumber_crammed_list(text), text)

    def test_short_lists_under_the_minimum_run_are_left_alone(self) -> None:
        text = "There are two options: 1. Rest more. 2. Eat better."
        self.assertEqual(_renumber_crammed_list(text), text)

    def test_two_separate_runs_are_both_fixed(self) -> None:
        text = "11. One. 12. Two. 13. Three. Some prose in between. 21. Four. 22. Five. 23. Six."
        result = _renumber_crammed_list(text)
        self.assertIn("11. One.\n12. Two.\n13. Three.", result)
        self.assertIn("21. Four.\n22. Five.\n23. Six.", result)

    def test_the_real_screenshot_example(self) -> None:
        text = (
            "9. Better thyroid and metabolic hormone timing.\n"
            "10. Reduced risk of long-term metabolic syndrome.\n\n"
            "**Recovery & physical performance** 11. Faster muscle repair overnight. "
            "12. Higher testosterone and growth hormone output. 13. Better glycogen replenishment."
        )
        result = _renumber_crammed_list(text)
        self.assertIn(
            "**Recovery & physical performance**\n11. Faster muscle repair overnight.\n"
            "12. Higher testosterone and growth hormone output.\n13. Better glycogen replenishment.",
            result,
        )
        # Already-correct items 9 and 10 are untouched, no duplicate newlines.
        self.assertTrue(result.startswith("9. Better thyroid and metabolic hormone timing.\n"))


class NormalizeListFormattingStateTests(unittest.TestCase):
    def test_applies_to_every_text_block_in_the_payload(self) -> None:
        state = mock.Mock()
        block = mock.Mock(type=BlockType.TEXT, text="11. One. 12. Two. 13. Three.")
        state.payload.blocks = [block]
        _normalize_list_formatting(state)
        self.assertEqual(block.text, "11. One.\n12. Two.\n13. Three.")

    def test_non_text_blocks_are_left_alone(self) -> None:
        state = mock.Mock()
        block = mock.Mock(type=BlockType.METRIC_CARD, text=None)
        state.payload.blocks = [block]
        _normalize_list_formatting(state)  # must not raise
        self.assertIsNone(block.text)

    def test_no_payload_is_a_no_op(self) -> None:
        state = mock.Mock(payload=None)
        _normalize_list_formatting(state)  # must not raise


if __name__ == "__main__":
    unittest.main()
