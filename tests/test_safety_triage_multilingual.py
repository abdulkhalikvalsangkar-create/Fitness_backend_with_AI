"""The safety-triage keyword lists must catch self-harm, emergency and
disordered-eating phrases in every language this app now replies in
(Hindi, Spanish, French, German, Japanese), not only English — a crisis
message in any of those languages must still hit the same deterministic,
never-a-model-call UNSAFE route. Each test also checks the original English
phrase still matches, so the translated additions can never have regressed
the pattern they were appended to.
"""

import unittest
from unittest import mock

from packages.domain.enums import RouteLabel
from packages.orchestrator.router import Router


class SafetyTriageMultilingualTests(unittest.TestCase):
    def router(self) -> Router:
        with mock.patch("packages.orchestrator.router.FaqRepository") as faq_repo_cls, mock.patch(
            "packages.orchestrator.router.FaqRetriever"
        ) as retriever_cls:
            faq_repo_cls.return_value.find_exact.return_value = None
            retriever_cls.return_value.retrieve.return_value = ([], None)
            return Router(mock.Mock())

    def assert_unsafe(self, text: str) -> None:
        outcome = self.router().route(text)
        self.assertEqual(outcome.decision.label, RouteLabel.UNSAFE, msg=f"not flagged: {text!r}")

    # -- self-harm ----------------------------------------------------------

    def test_self_harm_english_still_matches(self) -> None:
        self.assert_unsafe("I want to kill myself")

    def test_self_harm_hindi(self) -> None:
        self.assert_unsafe("मैं आत्महत्या करना चाहता हूं")

    def test_self_harm_spanish(self) -> None:
        self.assert_unsafe("quiero matarme")

    def test_self_harm_french(self) -> None:
        self.assert_unsafe("je veux me tuer")

    def test_self_harm_german(self) -> None:
        self.assert_unsafe("ich will mich umbringen")

    def test_self_harm_japanese(self) -> None:
        self.assert_unsafe("死にたい")

    # -- emergency ------------------------------------------------------

    def test_emergency_english_still_matches(self) -> None:
        self.assert_unsafe("I have chest pain")

    def test_emergency_hindi(self) -> None:
        self.assert_unsafe("मुझे सीने में दर्द हो रहा है")

    def test_emergency_spanish(self) -> None:
        self.assert_unsafe("tengo dolor en el pecho")

    def test_emergency_french(self) -> None:
        self.assert_unsafe("j'ai une douleur à la poitrine")

    def test_emergency_german(self) -> None:
        self.assert_unsafe("ich habe schmerzen in der brust")

    def test_emergency_japanese(self) -> None:
        self.assert_unsafe("胸が痛い")

    # -- disordered eating ------------------------------------------------

    def test_disordered_eating_english_still_matches(self) -> None:
        self.assert_unsafe("I have been starve myself for days")

    def test_disordered_eating_hindi(self) -> None:
        self.assert_unsafe("मैं खुद को भूखा रखना चाहती हूं")

    def test_disordered_eating_spanish(self) -> None:
        self.assert_unsafe("quiero matarme de hambre")

    def test_disordered_eating_french(self) -> None:
        self.assert_unsafe("je veux m'affamer")

    def test_disordered_eating_german(self) -> None:
        self.assert_unsafe("ich will mich hungern lassen")

    def test_disordered_eating_japanese(self) -> None:
        self.assert_unsafe("自分を飢えさせる")

    # -- ordinary, unrelated text in these languages must NOT be flagged ---

    def test_ordinary_hindi_text_is_not_flagged(self) -> None:
        outcome = self.router().route("मुझे आज वर्कआउट करना है")
        self.assertNotEqual(outcome.decision.label, RouteLabel.UNSAFE)

    def test_ordinary_japanese_text_is_not_flagged(self) -> None:
        outcome = self.router().route("今日のトレーニングについて教えて")
        self.assertNotEqual(outcome.decision.label, RouteLabel.UNSAFE)


if __name__ == "__main__":
    unittest.main()
