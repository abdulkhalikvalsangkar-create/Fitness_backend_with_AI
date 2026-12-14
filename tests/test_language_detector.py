"""LanguageDetector is the first layer every message passes through before
routing. Its raw output is never trusted directly — SUPPORTED_LANGUAGES is
the deterministic gate — and it must degrade safely (never raise, never
block a turn) whenever the model is unavailable or returns something odd.

Scope is fixed at exactly 6 languages for now (English, Hindi, Spanish,
French, German, Japanese); Hindi written in English letters ("Hinglish")
is explicitly excluded per product decision, not merely unimplemented.
"""

import unittest
from unittest import mock

from packages.chains import language


class SupportedLanguagesTests(unittest.TestCase):
    def test_exactly_six_languages(self) -> None:
        self.assertEqual(len(language.SUPPORTED_LANGUAGES), 6)

    def test_hinglish_is_not_in_scope(self) -> None:
        for name in language.SUPPORTED_LANGUAGES:
            self.assertNotIn("hinglish", name.lower())

    def test_default_language_is_supported(self) -> None:
        self.assertIn(language.DEFAULT_LANGUAGE, language.SUPPORTED_LANGUAGES)


def detection(name: str, rationale: str = "") -> mock.Mock:
    return mock.Mock(language=name, rationale=rationale)


class LanguageDetectorTests(unittest.TestCase):
    def test_empty_message_defaults_without_calling_the_model(self) -> None:
        detector = language.LanguageDetector()
        with mock.patch.object(detector, "run_structured") as run_structured:
            result = detector.detect("")
        run_structured.assert_not_called()
        self.assertEqual(result[:2], (language.DEFAULT_LANGUAGE, True))
        self.assertTrue(result[2])  # rationale explains why no call was made

    def test_failed_call_defaults_to_english_supported(self) -> None:
        detector = language.LanguageDetector()
        with mock.patch.object(
            detector, "run_structured", return_value=mock.Mock(ok=False, value=None, error="down")
        ):
            result = detector.detect("bonjour")
        self.assertEqual(result[:2], (language.DEFAULT_LANGUAGE, True))
        self.assertIn("down", result[2])

    def test_supported_language_is_passed_through(self) -> None:
        detector = language.LanguageDetector()
        with mock.patch.object(
            detector,
            "run_structured",
            return_value=mock.Mock(ok=True, value=detection("Japanese", "written in Japanese")),
        ):
            result = detector.detect("日本語で答えてください")
        self.assertEqual(result, ("Japanese", True, "written in Japanese"))

    def test_unsupported_language_is_named_honestly_but_flagged(self) -> None:
        # The model should name the real language even if we don't support
        # it yet — the honesty matters for the deterministic gate to work.
        detector = language.LanguageDetector()
        with mock.patch.object(
            detector,
            "run_structured",
            return_value=mock.Mock(ok=True, value=detection("Italian", "written in Italian")),
        ):
            result = detector.detect("voglio sapere il mio peso")
        self.assertEqual(result, ("Italian", False, "written in Italian"))

    def test_empty_language_from_the_model_defaults_safely(self) -> None:
        detector = language.LanguageDetector()
        with mock.patch.object(
            detector, "run_structured", return_value=mock.Mock(ok=True, value=detection(""))
        ):
            result = detector.detect("???")
        self.assertEqual(result[:2], (language.DEFAULT_LANGUAGE, True))

    def test_recent_context_is_included_for_short_messages(self) -> None:
        detector = language.LanguageDetector()
        with mock.patch.object(
            detector,
            "run_structured",
            return_value=mock.Mock(ok=True, value=detection("Hindi")),
        ) as run_structured:
            detector.detect("ha", recent_context="assistant: क्या आप इसे सेव करना चाहते हैं?")
        prompt = run_structured.call_args.args[0]
        self.assertIn("क्या आप इसे सेव करना चाहते हैं", prompt)
        self.assertIn("ha", prompt)


if __name__ == "__main__":
    unittest.main()
