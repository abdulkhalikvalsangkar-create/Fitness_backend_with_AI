"""SMALLTALK ("hi", "thanks", "bye"...) now gets a short, varied,
model-written reply instead of one fixed string — but falls back to the old
fixed line if no model is configured or the call fails, so this path can
never go silent. Also covers the cache-scoping fix: a smalltalk reply
carries the user's own name, so it must be cached per-user, never globally.
"""

import unittest
from unittest import mock

from packages.chains import personal
from packages.domain.enums import RouteLabel
from packages.orchestrator import nodes


def completion(text: str = "Hey! How's training going?") -> mock.Mock:
    return mock.Mock(text=text, to_cost=mock.Mock(return_value="cost"), tool_calls=[])


def state(message: str = "hi", display_name: str = "Abdul Khalik") -> mock.Mock:
    value = mock.Mock()
    value.input.text = message
    value.context.profile.display_name = display_name
    value.flags.degraded_sources = []
    value.flags.reply_language = "English"
    value.telemetry.token_costs = []
    value.history = []
    return value


class CasualReplyChainTests(unittest.TestCase):
    def test_uses_the_small_model_class_not_the_large_one(self) -> None:
        with mock.patch.object(personal, "complete", return_value=completion()) as complete:
            personal.casual_reply("Abdul", "hi")
        self.assertEqual(complete.call_args.kwargs["model_class"], personal.ModelClass.SMALL)

    def test_includes_the_first_name_when_given(self) -> None:
        with mock.patch.object(personal, "complete", return_value=completion()) as complete:
            personal.casual_reply("Abdul", "hi")
        system_content = complete.call_args.args[0][0]["content"]
        self.assertIn("Abdul", system_content)

    def test_provider_failure_is_reported_not_raised(self) -> None:
        with mock.patch.object(personal, "complete", side_effect=personal.ProviderError("down")):
            result = personal.casual_reply(None, "hi")
        self.assertFalse(result.ok)


class TemplateReplyNodeTests(unittest.TestCase):
    def test_model_written_reply_is_used_when_configured(self) -> None:
        value = state("hi")
        with mock.patch("packages.chains.providers.is_configured", return_value=True), mock.patch.object(
            personal, "complete", return_value=completion("Hey Abdul, good to see you!")
        ):
            nodes.template_reply(value, mock.Mock())
        self.assertEqual(
            [b.text for b in value.draft.answer_blocks], ["Hey Abdul, good to see you!"]
        )

    def test_falls_back_to_the_fixed_line_when_no_model_is_configured(self) -> None:
        value = state("hi")
        with mock.patch("packages.chains.providers.is_configured", return_value=False):
            nodes.template_reply(value, mock.Mock())
        self.assertIn("Hi Abdul", value.draft.answer_blocks[0].text)
        self.assertIn("training", value.draft.answer_blocks[0].text)

    def test_falls_back_to_the_fixed_line_when_the_call_fails(self) -> None:
        value = state("hi")
        with mock.patch("packages.chains.providers.is_configured", return_value=True), mock.patch.object(
            personal, "complete", side_effect=personal.ProviderError("down")
        ):
            nodes.template_reply(value, mock.Mock())
        self.assertIn("Hi Abdul", value.draft.answer_blocks[0].text)
        self.assertEqual(value.flags.degraded_sources, ["model_provider"])

    def test_no_name_on_file_still_works(self) -> None:
        value = state("hi", display_name=None)
        with mock.patch("packages.chains.providers.is_configured", return_value=False):
            nodes.template_reply(value, mock.Mock())
        self.assertTrue(value.draft.answer_blocks[0].text.startswith("Hi —"))


class SmalltalkCacheScopingTests(unittest.TestCase):
    def test_smalltalk_is_scoped_per_user_not_global(self) -> None:
        # A smalltalk reply carries the user's own name, so caching it
        # globally would leak one user's name into another user's "hi".
        value = mock.Mock()
        value.route.label = RouteLabel.SMALLTALK
        value.route.category = None
        value.candidates.faq_hits = []
        value.context = None
        value.request.user_id = "u1"
        value.request.locale = "en"
        value.input.text = "hi"
        with mock.patch("packages.orchestrator.nodes.build_cache_key") as build_key, mock.patch(
            "packages.orchestrator.nodes.context_fingerprint", return_value="fp"
        ), mock.patch("packages.orchestrator.nodes.get_settings") as settings:
            settings.return_value.prompt_version = "v1"
            settings.return_value.models.large_model = "m"
            settings.return_value.kb_version = "v1"
            nodes._cache_key_for(value)
        self.assertEqual(build_key.call_args.kwargs["scope"], "u1")


if __name__ == "__main__":
    unittest.main()
