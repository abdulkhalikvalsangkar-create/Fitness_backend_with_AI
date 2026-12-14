"""The backend, not the client, is responsible for conversational memory.

Real bug this guards: a user asked "what languages can you answer in?",
got an answer, then said "ok then tell me in hindi". That follow-up carries
no topic words of its own, and the router's S4 classifier — which only
ever saw the bare current message — had nothing to tie it to, so it fell
through to OFF_TOPIC. nodes.load_history() fetches this session's recent
turns once, early in the pipeline, and threads them into the router's S4
classifier and the language detector's own short-message handling, so a
context-free follow-up is still understood in light of what it follows —
no change needed on the client/app side.

Pure small talk ("hi", "thanks", "bye") deliberately stays memoryless —
see CasualReplyStaysMemorylessTests — because a bare greeting needs no
context to answer, and the backend data store already issues a `LIMIT 6`
indexed query per turn regardless; there is no reason to also widen the
one small-talk model call's prompt for a case that never needs it.
"""

import unittest
from unittest import mock

from packages.chains import classify, personal
from packages.orchestrator import nodes


def completion(text: str = "Hey! Good to see you.") -> mock.Mock:
    return mock.Mock(text=text, to_cost=mock.Mock(return_value="cost"), tool_calls=[])


class LoadHistoryNodeTests(unittest.TestCase):
    def test_fetches_recent_turns_once_and_stores_on_state(self) -> None:
        value = mock.Mock()
        value.request.session_id = "s1"
        value.request.user_id = "u1"
        repo = mock.Mock()
        repo.recent_turns.return_value = [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "hello!"},
        ]
        with mock.patch("packages.orchestrator.nodes.ConversationRepository", return_value=repo):
            nodes.load_history(value, mock.Mock())
        repo.recent_turns.assert_called_once_with("s1", "u1", limit=6)
        self.assertEqual(value.history, [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello!"}])


class FormatRecentContextTests(unittest.TestCase):
    def test_none_when_history_is_empty(self) -> None:
        self.assertIsNone(nodes._format_recent_context([]))
        self.assertIsNone(nodes._format_recent_context(None))

    def test_renders_role_content_lines_within_the_limit(self) -> None:
        history = [
            {"role": "user", "content": "one"},
            {"role": "assistant", "content": "two"},
            {"role": "user", "content": "three"},
        ]
        rendered = nodes._format_recent_context(history, limit=2)
        self.assertEqual(rendered, "assistant: two\nuser: three")

    def test_skips_turns_with_no_content(self) -> None:
        history = [{"role": "user", "content": ""}, {"role": "assistant", "content": "hi"}]
        self.assertEqual(nodes._format_recent_context(history), "assistant: hi")


class RouteNodeHistoryWiringTests(unittest.TestCase):
    def test_route_passes_recent_context_to_the_router(self) -> None:
        value = mock.Mock()
        value.history = [
            {"role": "user", "content": "what languages can you answer in"},
            {"role": "assistant", "content": "English, Hindi, Spanish, French, German, Japanese."},
        ]
        value.input.text = "ok then tell me in hindi"
        value.input.attachments = []
        value.input.scan_type = None
        value.flags.safety_flags = []
        with mock.patch(
            "packages.storage.repositories.pending_write.PendingWriteRepository"
        ) as pwr, mock.patch("packages.orchestrator.nodes.Router") as router_cls:
            pwr.return_value.has_pending.return_value = False
            nodes.route(value, mock.Mock())
        kwargs = router_cls.return_value.route.call_args.kwargs
        self.assertIn("what languages can you answer in", kwargs["recent_context"])


class RouterClassifierRecentContextTests(unittest.TestCase):
    def test_recent_context_is_included_in_the_prompt(self) -> None:
        clf = classify.RouterClassifier()
        with mock.patch.object(
            clf,
            "run_structured",
            return_value=mock.Mock(
                ok=True,
                value=classify.Classification(label="PERSONAL", confidence=0.9, rationale="follow-up"),
            ),
        ) as run_structured:
            clf.classify("ok then tell me in hindi", recent_context="user: what languages can you answer in")
        prompt = run_structured.call_args.args[0]
        self.assertIn("what languages can you answer in", prompt)
        self.assertIn("ok then tell me in hindi", prompt)

    def test_no_recent_context_still_works(self) -> None:
        clf = classify.RouterClassifier()
        with mock.patch.object(
            clf,
            "run_structured",
            return_value=mock.Mock(
                ok=True,
                value=classify.Classification(label="SMALLTALK", confidence=0.9, rationale="greeting"),
            ),
        ) as run_structured:
            clf.classify("hi")
        prompt = run_structured.call_args.args[0]
        self.assertNotIn("Recent conversation", prompt)


class CasualReplyStaysMemorylessTests(unittest.TestCase):
    """A bare "hi"/"thanks"/"bye" needs no conversational memory — only the
    router's S4 classifier and the full personal agent earn that cost."""

    def test_casual_reply_has_no_history_parameter(self) -> None:
        self.assertNotIn("history", personal.casual_reply.__code__.co_varnames)

    def test_only_the_system_and_the_one_message_are_sent(self) -> None:
        with mock.patch.object(personal, "complete", return_value=completion()) as complete:
            personal.casual_reply("Abdul", "thanks!")
        messages = complete.call_args.args[0]
        self.assertEqual(len(messages), 2)
        self.assertEqual(messages[0]["role"], "system")
        self.assertEqual(messages[1], {"role": "user", "content": "thanks!"})

    def test_template_reply_does_not_pass_history(self) -> None:
        value = mock.Mock()
        value.input.text = "thanks"
        value.context.profile.display_name = "Abdul"
        value.flags.degraded_sources = []
        value.flags.reply_language = "English"
        value.telemetry.token_costs = []
        with mock.patch("packages.chains.providers.is_configured", return_value=True), mock.patch(
            "packages.chains.personal.casual_reply",
            return_value=mock.Mock(ok=True, text="No worries!", completions=[]),
        ) as casual_reply_mock:
            nodes.template_reply(value, mock.Mock())
        self.assertNotIn("history", casual_reply_mock.call_args.kwargs)


if __name__ == "__main__":
    unittest.main()
