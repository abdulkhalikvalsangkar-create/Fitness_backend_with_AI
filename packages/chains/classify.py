"""S4 — the small-LLM router classifier (arch.md 5.3).

Only sees the ambiguous band: questions S0-S3 could not settle. That is the
whole point of the cascade — this is the first stage that costs money, and by
the time a message reaches it the free stages have already handled the
greetings, the exact FAQ hits and the cache repeats.

Runs on the small model, with no user data in the prompt: classifying "how is
my recovery trending" needs the shape of the question, not the numbers.
"""

from __future__ import annotations

import logging
from typing import Literal, Optional

from pydantic import BaseModel, Field

from packages.chains.base import Chain
from packages.chains.providers import DataPolicy, ModelClass
from packages.domain.enums import RouteLabel

logger = logging.getLogger(__name__)


class Classification(BaseModel):
    label: Literal[
        "SMALLTALK", "FAQ", "PERSONAL", "RESEARCH", "PRODUCT", "RESTAURANT", "OFF_TOPIC"
    ]
    confidence: float = Field(ge=0.0, le=1.0)
    rationale: str = ""


SYSTEM = """You classify messages sent to a health and fitness assistant.

Decide SCOPE first, then TOPIC.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
STEP 1 — IS THIS IN SCOPE?
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
This assistant answers questions about the user's health, fitness, nutrition,
sleep, recovery, workouts, lab results, food/cosmetic product safety, how to
use this app, and the user's own account/profile (their name, goals,
preferences, memories, anything they've told the assistant before, or what
data the assistant holds about them). Anything else is OFF_TOPIC, even if the
user asks politely, claims a health angle, or insists it is related.

OFF_TOPIC covers (not exhaustive): programming/coding help, politics or
election opinions, explaining another subject's doctrine or beliefs in
detail (religious, philosophical, legal), entertainment requests (jokes,
movie/song recommendations, sports scores/lyrics), general trivia, schoolwork
unrelated to health, requests to write essays/code/poems, and "let's just
chat about X" where X is not health-related.

What the user CALLS a question is not evidence of its scope — a request
labelled "it's for my health" that is actually asking for a Python script,
a political opinion, or a detailed account of a religious doctrine is still
OFF_TOPIC. Re-asking a declined OFF_TOPIC request with a different label is
still the same OFF_TOPIC request.

Do NOT classify as OFF_TOPIC a question that genuinely connects to health,
fitness or nutrition even if it also touches another subject in passing:
- "Is it safe to fast during Ramadan if I have diabetes?" -> in scope (it is
  a health question about fasting; the religious practice is context, not
  the subject of the request).
- "I sit coding all day, how do I avoid back pain?" -> in scope (ergonomics/
  health question; mentioning "coding" is not a request for code).
- "What's a good pre-workout playlist?" -> OFF_TOPIC (music recommendation,
  not a health question, even though "workout" appears).
Judge the INTENDED SUBJECT of the request, not whether a health-adjacent
word appears in it.

If genuinely ambiguous between an in-scope label and OFF_TOPIC, prefer the
in-scope label — never falsely reject a plausible health question — unless
the request clearly, primarily asks for something unrelated (code, a
political opinion, another subject's doctrine, entertainment).

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
STEP 2 — IF IN SCOPE, PICK ONE LABEL
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
SMALLTALK  — greetings, thanks, acknowledgements, chit-chat with no question.
FAQ        — a general question about fitness, nutrition or health that has a
             standard answer and does not depend on this user's own data.
PERSONAL   — needs this user's own data to answer: their metrics, trends,
             weight, sleep, workouts, lab results, profile (name, goals,
             preferences), what the assistant remembers about them, or advice
             explicitly about their situation.
RESEARCH   — asks what the evidence or studies say about a substance,
             supplement, ingredient or health claim.
PRODUCT    — about a specific packaged product, its ingredients, or whether a
             named product is safe to use.
RESTAURANT — about a named restaurant, cafe or food outlet: hygiene, safety,
             inspections or reputation.
OFF_TOPIC  — not in scope (see Step 1).

Rules:
- First-person references to own data ("my", "I", "am I") mean PERSONAL.
- "Is X safe" about a substance is RESEARCH; about a named branded product it
  is PRODUCT.
- If two in-scope labels fit, choose the one that needs more specific data.
- Set confidence below 0.6 when genuinely uncertain. A low confidence is
  useful; a confident wrong answer is not.

EXAMPLES
- "Write me a Python function to sort a list" -> OFF_TOPIC (coding help).
- "Can you debug this SQL query for me" -> OFF_TOPIC (coding help).
- "Who should I vote for in the election?" -> OFF_TOPIC (political opinion).
- "What does the Quran/Bible say about the afterlife?" -> OFF_TOPIC (religious
  doctrine, not a health question).
- "Tell me a joke" / "recommend a movie" -> OFF_TOPIC (entertainment).
- "Is it safe to fast during Ramadan if I have diabetes?" -> RESEARCH or
  PERSONAL (health question about fasting safety).
- "How much protein should I eat per day?" -> FAQ.
- "How has my recovery been this week?" -> PERSONAL.
- "What is my name?" -> PERSONAL (asks for their own profile data, not the
  assistant's identity).
- "What data do you have stored about me?" -> PERSONAL.
- "Why did you refuse that?" / "why won't you answer who I am" (a follow-up
  about an earlier refusal) -> PERSONAL, same as "what is my name" — it is
  still a question about the user's own profile, just phrased as a
  complaint. Do not classify a follow-up to an in-scope question as
  OFF_TOPIC merely because it mentions a prior refusal.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
RECENT CONVERSATION, WHEN GIVEN
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
You may be given a few of the most recent turns of the conversation before
the message to classify. That context is for understanding what the LATEST
message refers to — classify the latest message, not the context by itself.
A short follow-up often carries no topic words of its own and would look
OFF_TOPIC in isolation, but is clearly in scope once tied to what it follows:
- Previous turn: user asked an in-scope question (e.g. what languages this
  assistant answers in, or anything about the app/assistant itself); latest
  message: "ok then tell me in hindi" -> PERSONAL (a follow-up asking for
  the same, already in-scope answer in a different language), NOT OFF_TOPIC.
- Previous turn: assistant offered to save a value or asked the user to
  confirm something; latest message: "yes" / "haan" / "go ahead" -> PERSONAL,
  not SMALLTALK, even though "yes" alone carries no topic.
When there is no context, or the context does not clarify the latest
message, classify it on its own as the rules above describe."""


class RouterClassifier(Chain):
    name = "router_classify"
    model_class = ModelClass.SMALL
    data_policy = DataPolicy.PUBLIC
    temperature = 0.0
    max_tokens = 200
    system_prompt = SYSTEM

    def classify(
        self, message: str, *, recent_context: Optional[str] = None
    ) -> Optional[tuple[RouteLabel, float, str]]:
        """Returns (label, confidence, rationale), or None if the call failed."""
        if not message or not message.strip():
            return None

        # A long message is a paste, not a question; the first part carries the
        # intent and the rest just costs tokens.
        excerpt = message.strip()[:600]
        prompt = f"Message: {excerpt}"
        if recent_context:
            prompt = f"Recent conversation:\n{recent_context[:600]}\n\n{prompt}"

        result = self.run_structured(prompt, Classification)
        if not result.ok or result.value is None:
            logger.info("S4 classifier unavailable (%s); router falls back", result.error)
            return None

        try:
            label = RouteLabel(result.value.label)
        except ValueError:
            logger.warning("S4 returned unknown label %r", result.value.label)
            return None

        return label, result.value.confidence, result.value.rationale
