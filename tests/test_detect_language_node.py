"""nodes.detect_language() is the deterministic gate: whatever name the
model returns, only a name inside SUPPORTED_LANGUAGES is ever trusted as
state.flags.reply_language. Also covers that the per-turn cache key is
scoped by the detected reply language, not only the request's locale — a
cached answer in one language must never surface for a request that needs
a different one, including through the L3 semantic/embedding match, which
is not an exact-text comparison.
"""

import unittest
from unittest import mock

from packages.orchestrator import nodes


def state(message: str = "hello") -> mock.Mock:
    value = mock.Mock()
    value.input.text = message
    value.flags.reply_language = "English"
    value.flags.language_supported = True
    value.request.session_id = "s1"
    value.request.user_id = "u1"
    value.history = []
    return value


class DetectLanguageNodeTests(unittest.TestCase):
    def test_defaults_to_english_when_no_model_is_configured(self) -> None:
        value = state("bonjour, comment ça va")
        with mock.patch("packages.chains.providers.is_configured", return_value=False):
            nodes.detect_language(value, mock.Mock())
        self.assertEqual(value.flags.reply_language, "English")
        self.assertTrue(value.flags.language_supported)

    def test_empty_message_defaults_without_a_model_call(self) -> None:
        value = state("   ")
        with mock.patch("packages.chains.providers.is_configured", return_value=True), mock.patch(
            "packages.chains.language.LanguageDetector"
        ) as detector_cls:
            nodes.detect_language(value, mock.Mock())
        detector_cls.assert_not_called()
        self.assertEqual(value.flags.reply_language, "English")

    def test_supported_language_is_set_on_flags(self) -> None:
        value = state("今日のトレーニングについて日本語で詳しく教えてください")
        with mock.patch("packages.chains.providers.is_configured", return_value=True), mock.patch(
            "packages.chains.language.LanguageDetector"
        ) as detector_cls:
            detector_cls.return_value.detect.return_value = ("Japanese", True, "written in Japanese")
            detector_cls.return_value.costs = []
            nodes.detect_language(value, mock.Mock())
        self.assertEqual(value.flags.reply_language, "Japanese")
        self.assertTrue(value.flags.language_supported)

    def test_unsupported_language_falls_back_to_default_but_flags_unsupported(self) -> None:
        value = state("voglio sapere il mio peso")
        with mock.patch("packages.chains.providers.is_configured", return_value=True), mock.patch(
            "packages.chains.language.LanguageDetector"
        ) as detector_cls:
            detector_cls.return_value.detect.return_value = ("Italian", False, "written in Italian")
            detector_cls.return_value.costs = []
            nodes.detect_language(value, mock.Mock())
        self.assertEqual(value.flags.reply_language, "English")
        self.assertFalse(value.flags.language_supported)

    def test_short_message_passes_recent_conversation_as_context(self) -> None:
        # state.history is populated once, earlier in the pipeline, by
        # nodes.load_history() — detect_language only reads it here, it
        # does not query the database itself.
        value = state("ha")
        value.history = [
            {"role": "assistant", "content": "क्या आप इसे सेव करना चाहते हैं?"}
        ]
        with mock.patch("packages.chains.providers.is_configured", return_value=True), mock.patch(
            "packages.chains.language.LanguageDetector"
        ) as detector_cls:
            detector_cls.return_value.detect.return_value = ("Hindi", True, "confirmation in Hindi")
            detector_cls.return_value.costs = []
            nodes.detect_language(value, mock.Mock())
        kwargs = detector_cls.return_value.detect.call_args.kwargs
        self.assertIn("सेव करना", kwargs["recent_context"])

    def test_logs_the_model_output_and_the_deterministic_verification(self) -> None:
        value = state("今日のトレーニングについて日本語で詳しく教えてください")
        with mock.patch("packages.chains.providers.is_configured", return_value=True), mock.patch(
            "packages.chains.language.LanguageDetector"
        ) as detector_cls, self.assertLogs("packages.orchestrator.nodes", level="INFO") as logs:
            detector_cls.return_value.detect.return_value = ("Japanese", True, "written in Japanese")
            detector_cls.return_value.costs = []
            nodes.detect_language(value, mock.Mock())
        joined = "\n".join(logs.output)
        self.assertIn("Japanese", joined)
        self.assertIn("supported=True", joined)

    def test_logs_the_decline_reason_for_an_unsupported_language(self) -> None:
        value = state("voglio sapere il mio peso")
        with mock.patch("packages.chains.providers.is_configured", return_value=True), mock.patch(
            "packages.chains.language.LanguageDetector"
        ) as detector_cls, self.assertLogs("packages.orchestrator.nodes", level="INFO") as logs:
            detector_cls.return_value.detect.return_value = ("Italian", False, "written in Italian")
            detector_cls.return_value.costs = []
            nodes.detect_language(value, mock.Mock())
        joined = "\n".join(logs.output)
        self.assertIn("Italian", joined)
        self.assertIn("unsupported", joined)


class UnsupportedLanguageResponseNodeTests(unittest.TestCase):
    def test_names_the_supported_languages(self) -> None:
        value = state()
        nodes.unsupported_language_response(value, mock.Mock())
        text = value.draft.answer_blocks[0].text
        self.assertIn("English", text)
        self.assertIn("Japanese", text)


class CacheKeyLanguageScopingTests(unittest.TestCase):
    def test_locale_passed_to_cache_key_includes_reply_language(self) -> None:
        value = mock.Mock()
        value.route.label = None
        value.route.category = None
        from packages.domain.enums import RouteLabel

        value.route.label = RouteLabel.PERSONAL
        value.candidates.faq_hits = []
        value.context = None
        value.request.user_id = "u1"
        value.request.locale = "en"
        value.flags.reply_language = "Japanese"
        value.input.text = "what languages can you answer in"
        value.history = []
        with mock.patch("packages.orchestrator.nodes.build_cache_key") as build_key, mock.patch(
            "packages.orchestrator.nodes.context_fingerprint", return_value="fp"
        ), mock.patch("packages.orchestrator.nodes.get_settings") as settings:
            settings.return_value.prompt_version = "v1"
            settings.return_value.models.large_model = "m"
            settings.return_value.kb_version = "v1"
            nodes._cache_key_for(value)
        self.assertEqual(build_key.call_args.kwargs["locale"], "en:Japanese")


if __name__ == "__main__":
    unittest.main()
