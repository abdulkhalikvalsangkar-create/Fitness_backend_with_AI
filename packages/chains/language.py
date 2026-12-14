"""Language detector — the first layer every incoming chat message passes
through, before routing.

Runs on the small model and outputs one language name. That name is never
trusted on its own: the caller (packages/orchestrator/nodes.py) runs it
through SUPPORTED_LANGUAGES, a plain Python membership check, before using
it for anything. The model can get a name wrong or invent one; the
deterministic check is what decides whether the reply actually proceeds in
that language.

SUPPORTED_LANGUAGES is deliberately a short, flat list. Adding a language
later means adding one more name here — nothing else about this module's
shape should need to change. Hindi written in English letters ("Hinglish")
is explicitly out of scope for now; it is not a supported language and the
detector is not asked to recognise it as one.
"""

from __future__ import annotations

import logging
from typing import Optional

from pydantic import BaseModel

from packages.chains.base import Chain
from packages.chains.providers import DataPolicy, ModelClass

logger = logging.getLogger(__name__)

SUPPORTED_LANGUAGES: tuple[str, ...] = (
    "English",
    "Hindi",
    "Spanish",
    "French",
    "German",
    "Japanese",
)
DEFAULT_LANGUAGE = "English"


class LanguageDetection(BaseModel):
    language: str
    rationale: str = ""


SYSTEM = """You detect the language a reply to this message should be written in.

You are given the user's latest message, and may also be given a few of the
most recent turns of the conversation for context.

Output exactly one language name (its common English name, e.g. "Spanish",
"Japanese") — the SINGLE language the reply should use.

Normally that is just the language the message itself is written in. But:
- If the message explicitly asks for the reply in a different language than
  it is written in (e.g. a message in English saying "answer in Japanese",
  or "reply in Hindi please"), output the REQUESTED language, not the
  language the message happens to be written in.
- If the message is in Hindi written in Devanagari script, output "Hindi".
- If the message is very short or ambiguous on its own (e.g. "yes", "ok",
  "haan", a single word) and you were given recent conversation context,
  use that context to judge which language the ongoing conversation is in,
  rather than guessing from the short message alone.
- Name the language HONESTLY, even if it is not one of the languages this
  assistant currently supports. Do not force an unsupported language into
  a supported one just to pick something familiar — a downstream check
  decides what happens next; your only job is to name the language
  accurately.

Output just the language name and a brief one-sentence rationale. Do not
answer the user's message itself."""


class LanguageDetector(Chain):
    name = "language_detect"
    model_class = ModelClass.SMALL
    data_policy = DataPolicy.PUBLIC
    temperature = 0.0
    max_tokens = 100
    system_prompt = SYSTEM

    def detect(
        self, message: str, *, recent_context: Optional[str] = None
    ) -> tuple[str, bool, str]:
        """Returns (language_name, is_supported, rationale).

        Degrades safely to (DEFAULT_LANGUAGE, True, "...") on an empty
        message, a failed call, or any other inability to decide — the same
        posture as RouteClassifier.classify(): a detector that cannot be
        trusted should fall back to the safe default, not block the turn.

        The rationale is surfaced (not just logged here) so the caller can
        log the model's raw output and the deterministic verification against
        SUPPORTED_LANGUAGES together, as one visible step per turn.
        """
        if not message or not message.strip():
            return DEFAULT_LANGUAGE, True, "empty message, no detection needed"

        excerpt = message.strip()[:600]
        prompt = f"Message: {excerpt}"
        if recent_context:
            prompt = f"Recent conversation:\n{recent_context[:800]}\n\n{prompt}"

        result = self.run_structured(prompt, LanguageDetection)
        if not result.ok or result.value is None:
            logger.info("language detector unavailable (%s); defaulting", result.error)
            return DEFAULT_LANGUAGE, True, f"detector call failed: {result.error}"

        language = (result.value.language or "").strip()
        rationale = result.value.rationale or ""
        if not language:
            return DEFAULT_LANGUAGE, True, "model returned no language; defaulting"

        is_supported = language in SUPPORTED_LANGUAGES
        return language, is_supported, rationale
