"""Real bug from a deployed log: the user asked "what is my WBC count" --
a plain read. The agent correctly called get_latest_labs and answered with
the value already on file, but then also offered to save it and asked for
confirmation, as if the user had just stated a brand-new value.

The root cause: SYSTEM's save-offer instruction said "if the user mentions
... a value," and a number the AGENT ITSELF quotes back (from a tool it
just called) technically appears "in the conversation" too, so the model
conflated reporting a saved value with the user stating a new one. The
fix narrows the instruction to values the user themselves typed, and says
explicitly that answering a read-only question is not a save trigger.
"""

import unittest

from packages.chains import personal


class SaveOfferIsForUserStatedValuesOnlyTests(unittest.TestCase):
    def test_system_prompt_restricts_the_offer_to_user_typed_values(self) -> None:
        self.assertIn("USER THEMSELVES TYPES", personal.SYSTEM)

    def test_system_prompt_explicitly_excludes_tool_fetched_values(self) -> None:
        self.assertIn("get_latest_labs", personal.SYSTEM)
        self.assertIn("because nothing changed", personal.SYSTEM)

    def test_system_prompt_gives_a_plain_read_example(self) -> None:
        self.assertIn("what is my WBC count", personal.SYSTEM)

    def test_system_prompt_suggests_a_lightweight_update_invite_instead(self) -> None:
        self.assertIn("newer reading", personal.SYSTEM)


if __name__ == "__main__":
    unittest.main()
